"""Minimal pinned daemon launcher; deployment CLI is not a runtime dependency."""
import asyncio
import importlib
import json
from pathlib import Path

from .generation import Checkout, GenerationImage


# Real launch modules, shared by the launcher and dependency analysis.
SERVICES = {
    'message': 'cortex.service:serve',
    'workers': 'cortex.service_workers:workers',
    'slack': 'cortex_slack.service:run',
    'qq-private': 'cortex_qq.native_host:run_private',
    'qq-public': 'cortex_qq.native_host:run_public',
    'activity': 'cortex_qq.proactive:run_activity_service',
}


def load_config(path):
    config = json.loads(Path(path).read_text())
    config['_config_path'] = str(Path(path).absolute())
    if not config.get('checkout'):
        from .installed import package_version
        config['_loaded_generation'] = {'package_version': package_version()}
        return config
    checkout = Checkout(config['checkout'], config['state_dir'])
    with checkout.locked():
        image = GenerationImage.capture(checkout).install()
        config['_loaded_generation'] = {'git_commit': image.generation,
            'worktree_dirty': bool(checkout.git('status', '--porcelain').stdout)}
    return config


def unit_entries(unit, config=None):
    name = unit.removeprefix('cortex-').removesuffix('.service')
    if name in {'qq-listener','slack-listener'}:
        return ('cortex_input.daemon', 'cortex_' + name.removesuffix('-listener') + '.listener')
    if name == 'router':
        return ('cortex_router.daemon',)
    if name == 'slack-schedule':
        return ('cortex.runtime.daemon','cortex_slack.automation.schedule_service')
    entrypoint=(config or {}).get('entrypoints',{}).get(name) or SERVICES.get(name)
    if not entrypoint:
        return ()  # An external auxiliary unit may own its own entrypoint.
    entries = ['cortex.runtime.daemon', entrypoint.partition(':')[0]]
    if name == 'message':
        for provider in (config or {}).get('providers', {}).values():
            entries.extend(provider[key].partition(':')[0] for key in ('factory', 'binding_factory') if key in provider)
    return tuple(entries)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('service', choices=SERVICES)
    parser.add_argument('--config', required=True)
    parser.add_argument('--host-config')
    args = parser.parse_args()
    config = load_config(args.config)
    entrypoint=config.get('entrypoints',{}).get(args.service) or SERVICES[args.service]
    module, _, symbol = entrypoint.partition(':')
    function = getattr(importlib.import_module(module), symbol)
    kwargs = {'host_config': Path(args.host_config)} if args.host_config else {}
    asyncio.run(function(config, **kwargs))


if __name__ == '__main__':
    main()
