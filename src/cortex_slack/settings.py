"""Resolve the same portable Slack settings in the source and business hosts."""
import json
import os
from pathlib import Path

from cortex.config_guard import check_file
from cortex.credentials import credentials


def config_path(provider):
    path = provider.get('config_file') or provider.get('legacy_config')
    if not path:
        raise ValueError('Slack configuration missing; run azimuthctl init --platform slack')
    return Path(path)


def preflight(root):
    path = config_path(root.get('providers', {}).get('slack', {}))
    cfg = json.loads(path.read_text())
    if cfg.get('team_id') == 'local' or cfg.get('owner_user_id') == 'owner':
        raise ValueError('Slack setup requires --team-id and --owner-user-id')
    for key in ('team_id', 'bot_user_id', 'channel_id', 'owner_user_id', 'credential_file'):
        if not cfg.get(key) or str(cfg[key]).startswith('REPLACE_'):
            raise ValueError(f'Slack {key} missing; supply the corresponding azimuthctl init option')
    if check_file(cfg['credential_file'], os.geteuid()).st_mode & 0o077:
        raise ValueError('Slack credential file must be readable only by the service account (mode 0600)')
    keys = credentials(cfg['credential_file'])
    for key in ('SLACK_BOT_TOKEN', 'SLACK_APP_TOKEN'):
        if not keys.get(key):
            raise ValueError(f'Slack credential file is missing {key}')
    return path
