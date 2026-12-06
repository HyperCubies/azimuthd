"""Register domain principals before enabling the corresponding publishers."""
import argparse
import json
import os
from pathlib import Path
import secrets
import tempfile

from ..atomic_config import write_json
from ..config_guard import check_file, config_lock, require_service_user
from ..service_auth import service_table


def registrations(credential_dir):
    path = Path(__file__).resolve().parents[3] / 'scripts' / 'site-event-services.json'
    if not path.is_file():
        raise ValueError('No deployment event enrollment file is installed')
    return {name: {**spec, 'credential_file': str(credential_dir / (name + '.token'))}
            for name, spec in json.loads(path.read_text()).items()}



def configure(config, directory):
    effective = service_table(config)
    if 'infra-incidents' not in effective:
        raise ValueError('the existing infra-incidents principal must already be registered')
    services = service_table(config, mutable=True)
    for service, patch in registrations(directory).items():
        old = effective.get(service, {})
        if old.get('credential') or old.get('credential_file', patch['credential_file']) != patch['credential_file']:
            raise ValueError(f'{service}: refusing to rotate an existing credential')
        services[service] = {**old, **patch}
        if 'restricted_c2c' in patch:
            scope = old.get('restricted_c2c') or patch['restricted_c2c']
            if not scope['channels'] and old.get('patrol_channel'):
                scope = {**scope, 'channels': [old['patrol_channel']]}
            services[service]['restricted_c2c'] = scope
    incident = effective['infra-incidents']
    services['infra-incidents'] = {**incident, 'events': {**incident.get('events', {}),
        'incident.actionable': {'via': ['dispatch', 'emit']}}}
    return config


def ensure_credential(path, uid):
    try:
        meta = check_file(path, uid)
    except FileNotFoundError:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.event-credential-') as out:
            out.write(secrets.token_urlsafe(48) + '\n')
            out.flush()
            os.fsync(out.fileno())
            try:
                os.link(out.name, path)
            except FileExistsError:
                pass
        meta = check_file(path, uid)
    if meta.st_mode & 0o077 or not path.read_text().strip():
        raise ValueError(f'{path.name}: expected a nonempty credential readable only by the service account')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--credential-dir', type=Path, help='Defaults to companion-credentials beside the config')
    parser.add_argument('--apply', action='store_true', help='Install credentials and update config; never deploys or restarts')
    args = parser.parse_args(argv)
    config_path = args.config.resolve()
    directory = (args.credential_dir or config_path.parent / 'companion-credentials').resolve()
    def read():
        return json.loads(config_path.read_text())
    if args.apply:
        with config_lock(config_path):
            uid = require_service_user(config_path.parent)
            check_file(config_path, uid)
            previous = read()
            result = configure(read(), directory)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            require_service_user(directory)
            for name in registrations(directory):
                ensure_credential(directory / (name + '.token'), uid)
            # Only authorizes the private scheduler callback, not a Companion.
            ensure_credential(directory / 'scheduler-tick.token', uid)
            if result != previous:
                write_json(config_path, result)
    else:
        result = configure(read(), directory)
    print(json.dumps({
        'applied': args.apply, 'config': str(config_path),
        'services': {service: {k: v for k, v in service_table(result)[service].items()
                               if k in ('credential_file', 'operations','events','wakeup_kinds','wakeup_prefixes')}
                     for service in registrations(directory)},
        'infra-incidents': {'events': service_table(result)['infra-incidents']['events']['incident.actionable']},
    }, ensure_ascii=False))
    return 0
