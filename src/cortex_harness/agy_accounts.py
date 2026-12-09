"""Alternate AGY login states (other Google accounts) usable as quota failover.

AGY 的登录态是 ``$HOME/.gemini/antigravity-cli/antigravity-oauth-token`` 一份文件，
CLI 本身没有账号切换能力。多账号因此靠“每个账号一份隔离 HOME”实现：本模块只负责
读取账号登记表，并把非当前账号暴露成 FallbackHarness 的一条候选路由。

登记表由工作区 ``bin/agy-account`` 维护，结构::

    {"accounts": {"primary": {"home": "...", "email": "..."},
                  "account-2": {"home": "...", "email": "..."}}}

``home`` 是该账号隔离 HOME 的根；其 token 位于
``<home>/.gemini/antigravity-cli/antigravity-oauth-token``。
"""
from __future__ import annotations
from cortex.paths import setting as deployment_setting
from cortex import paths

from pathlib import Path
import shutil

from azimuthd_tools.agy_account_paths import (
    ACCOUNT_ID, account_token, private_account_home, public_account_home,
    public_accounts_root, read_accounts, valid_account_id,
)

DEFAULT_REGISTRY = str(paths.resolve_state_dir() / 'google/agy-accounts/accounts.json')
def registry_path(cfg=None) -> Path:
    explicit = (cfg or {}).get('agy_accounts_file') or deployment_setting('CORTEX_AGY_ACCOUNTS_FILE')
    return Path(explicit) if explicit else Path(DEFAULT_REGISTRY)


def load_accounts(cfg=None, *, exclude_home=None) -> list:
    return read_accounts(registry_path(cfg), exclude_home=exclude_home)


# 这些配置决定“同一个群在备用账号上看到的能力”与主账号一致：MCP 服务器、
# 权限/信任工作区、hooks 与内置插件目录。会话、token、日志、缓存仍各自独立。
MIRRORED_CONFIG = (
    '.gemini/config/mcp_config.json',
    '.gemini/antigravity-cli/settings.json',
    '.gemini/antigravity-cli/hooks.json',
    '.gemini/antigravity-cli/builtin',
)


def materialized_home(account: dict, primary_home, *, public=False) -> Path:
    """Return this account's HOME for one primary home, seeding it on first use.

    每个主 HOME（通常是一个群）在备用账号下都有独立的镜像 HOME：token 指向该
    账号，配置项软链到主 HOME，因此 MCP/权限/hooks 与主账号完全一致，而会话、
    日志与缓存不会跨群或跨账号混在一起。
    """
    primary = Path(primary_home).expanduser()
    if public:
        return _materialize_public_home(account, primary)
    home = private_account_home(account, primary)
    token_dir = home / '.gemini/antigravity-cli'
    token_dir.mkdir(parents=True, exist_ok=True)
    token = token_dir / 'antigravity-oauth-token'
    source_token = account_token(account['home'])
    if not token.exists() and source_token.is_file():
        token.symlink_to(source_token)
    for relative in MIRRORED_CONFIG:
        source = primary / relative
        target = home / relative
        if source.exists() and not target.exists() and not target.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source, target_is_directory=source.is_dir())
    return home


def _materialize_public_home(account, primary):
    from .cold_home import _locked, require_private_native_paths
    from cortex.files import atomic_write_bytes

    home = public_account_home(primary, account['id'])
    cli = '.gemini/antigravity-cli'
    project_dirs = ('.gemini/config/projects', f'{cli}/projects')
    root = home.parent
    require_private_native_paths(root)
    with _locked(root / '.init.lock'):
        require_private_native_paths(
            home, '.gemini/config', cli, f'{cli}/brain', f'{cli}/conversations',
            *project_dirs, *MIRRORED_CONFIG)
        for directory in (home, home / '.gemini', home / cli):
            directory.mkdir(mode=0o700, exist_ok=True)
        token = account_token(home)
        source_token = account_token(account['home'])
        if not token.exists() and not token.is_symlink() and source_token.is_file():
            token.symlink_to(source_token)
        # Seed only public-group configuration. Keep project metadata and
        # mutable native state separate; never import the registry account HOME.
        for relative in MIRRORED_CONFIG:
            source, target = primary / relative, home / relative
            if source.exists() and source.resolve().is_relative_to(primary) and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if source.is_dir():
                    # CLI owns and can refresh its built-ins in the new HOME.
                    continue
                atomic_write_bytes(target, source.read_bytes(), mode=0o600)
        for relative in project_dirs:
            for source in (primary / relative).glob('*.json'):
                if not source.is_file() or not source.resolve().is_relative_to(primary):
                    continue
                target = home / relative / source.name
                if not target.exists() and not target.is_symlink():
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    atomic_write_bytes(target, source.read_bytes(), mode=0o600)
    return home
