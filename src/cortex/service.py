"""Cortex process composition. Loading config never starts/restarts another service."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import time

from .api import create_app
from .contracts import session_from_dict
from .runtime.control import Control
from .egress import Delivery
from .store import Store


from .configuration import read_config, open_store, credentials


def __getattr__(name):
    if name in {'workers', 'worker_heartbeat'}:
        import importlib
        return getattr(importlib.import_module('cortex.service_workers'), name)
    raise AttributeError(name)


def providers_from_config(config):
    from .components import load
    return {platform:load(cfg['factory'])(cfg,config) for platform,cfg in config.get('providers',{}).items()}


def media_reader_from(providers):
    async def read(session,reference):
        provider=providers[session.target.platform]
        if hasattr(provider,'media_adapter'):
            return await provider.media_adapter.read(session.target,reference,session=session)
        return await provider.media(session.target,reference)
    return read


def activity_server(app,activity,*,before_stop=None,**settings):
    import logging, uvicorn
    log=logging.getLogger(__name__)
    class Server(uvicorn.Server):
        def handle_exit(self,sig,frame):
            if before_stop is None:
                activity.close();super().handle_exit(sig,frame)
            elif getattr(self,'drain_task',None) is None:
                async def drain():
                    try:
                        try:await before_stop()
                        except Exception:log.warning('before_stop failed during shutdown; continuing exit',exc_info=True)
                        activity.close()
                        # Keep the old listener healthy while already accepted
                        # uploads/long polls finish. Router has gated new traffic;
                        # its 30s recovery clock starts only after this drain.
                        await asyncio.gather(*tuple(self.server_state.tasks),return_exceptions=True)
                    finally:
                        activity.close()
                        super(Server,self).handle_exit(sig,frame)
                self.drain_task=asyncio.create_task(drain())
            elif self.drain_task.done():
                super().handle_exit(sig,frame)
    return Server(uvicorn.Config(app,**settings))


async def serve(config):
    from .logging_setup import configure_logging
    configure_logging('service')
    from cortex.egress.activity_auth import provision
    provision(config)
    from cortex.egress.surface_auth import provision as provision_surface
    provision_surface(config)
    store=open_store(config); providers=providers_from_config(config)
    from .egress.activity import ActivityHub
    activity=ActivityHub(live_turns=lambda:[tuple(r) for r in store.db.execute("SELECT session_id,turn_id FROM turns WHERE state='running'")])
    activity_task=asyncio.create_task(activity.run())
    host=config.get('host','127.0.0.1');port=config.get('port',18184)
    control=Control(store,config.get('control_backend_socket') or config.get('control_socket',str(Path(config['state_dir'])/'control.sock')),
                    api_base_url=config.get('api_base_url',f'http://{host}:{port}'),activity=activity,
                    router_pid_file=config.get('router_pid_file'))
    await control.start()
    from .extensions import ExtensionError, hook, require_component
    bridge, bridge_error = None, None
    enabled = config.get('incident_reporting', bool(config.get('incident_database')))
    try:
        module = require_component(config, 'core.incidents', required=enabled)
        if module:
            bridge = hook(module, 'core.incidents', 'create_bridge')(store, config)
    except ExtensionError as exc:
        bridge_error = str(exc)
    from .configuration import session_bindings
    bindings=session_bindings(config,store);route_table=bindings.routes
    for provider in providers.values():
        if hasattr(provider,'route_table'):
            provider.route_table=route_table
    from .live_policy import policy_from_config
    from .managed_actions import bound_actions_from_config
    live_policy = policy_from_config(config)
    delivery=Delivery(store,providers,live_policy=live_policy,bound_actions=bound_actions_from_config(config),session_bindings=bindings,renderer_url=config.get('renderer_url'),state_dir=config.get('state_dir'), max_attempts=config.get('outbox_max_attempts', 20))
    try:
        settings={'uds':config['message_http_socket']} if config.get('message_http_socket') else {'host':host,'port':port}
        from .service_auth import target_authorizer
        app=create_app(store,delivery,authorize=target_authorizer(config),incident_bridge=bridge,loaded_generation=config.get('_loaded_generation'),media_reader=media_reader_from(providers),session_bindings=bindings,route_table=route_table,activity=activity,service_config=config)
        app.state.incident_extension_error = bridge_error
        if config.get('message_http_socket'):
            from .runtime.sockets import LocalUnixTransport
            app.add_middleware(LocalUnixTransport)
        async def before_stop():
            # Keep HTTP/control serving while an old file upload/formatter
            # finishes. Only the short actual backend replacement is held.
            import logging
            log=logging.getLogger(__name__)
            drain=getattr(app.state,'drain_background',None)
            if drain:
                try:await drain()
                except Exception:log.warning('drain_background failed during shutdown; continuing router suspend',exc_info=True)
            try:
                from .runtime.sockets import suspend_router
                await suspend_router(config,'message')
            except Exception:
                log.warning('message router suspend failed during shutdown; continuing exit',exc_info=True)
        server=activity_server(app,activity,before_stop=before_stop,**settings,
                               log_level='info',log_config=None,access_log=False)
        if config.get('message_http_socket') or config.get('admin_port') is not None:
            from contextlib import ExitStack
            from .runtime.sockets import private_listener, tcp_listener
            with ExitStack() as stack:
                business = (private_listener(config['message_http_socket'])
                            if config.get('message_http_socket') else tcp_listener(host, port))
                sockets = [stack.enter_context(business)]
                if config.get('admin_port') is not None:
                    if not config.get('admin_token_file'):
                        raise ValueError('admin_port requires admin_token_file')
                    sockets.append(stack.enter_context(tcp_listener('127.0.0.1', int(config['admin_port']))))
                await server.serve(sockets=sockets)
        else:
            await server.serve()
    finally:
        activity_task.cancel();await asyncio.gather(activity_task,return_exceptions=True)
        await control.close()
        if bindings:bindings.close()
        for provider in providers.values():
            if hasattr(provider,'media_adapter'):await provider.media_adapter.close()
        store.close()
