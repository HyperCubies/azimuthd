"""Standalone container composition without managed daemon sidecars."""
from contextlib import closing

from ..api import create_app
from ..configuration import open_store, session_bindings
from ..egress import Delivery
from ..onboarding import _read, config_path
from ..service import media_reader_from, providers_from_config


def main():
    import uvicorn

    path = config_path()
    cfg = _read(path)
    cfg['_config_path'] = str(path)
    with closing(open_store(cfg)) as store:
        bindings = session_bindings(cfg, store)
        try:
            providers = providers_from_config(cfg)
            for provider in providers.values():
                if hasattr(provider, 'route_table'):
                    provider.route_table = bindings.routes
            delivery = Delivery(store, providers, session_bindings=bindings, state_dir=cfg.get('state_dir'))
            app = create_app(store, delivery, session_bindings=bindings, route_table=bindings.routes,
                             media_reader=media_reader_from(providers), service_config=cfg)
            uvicorn.run(app, host=cfg.get('host', '127.0.0.1'), port=cfg.get('port', 18184))
        finally:
            bindings.close()


if __name__ == '__main__':
    main()
