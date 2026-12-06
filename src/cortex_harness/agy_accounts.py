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

import hashlib
import json
import os
from pathlib import Path

DEFAULT_REGISTRY = str(paths.resolve_state_dir() / 'google/agy-accounts/accounts.json')


def registry_path(cfg=None) -> Path:
    explicit = (cfg or {}).get('agy_accounts_file') or deployment_setting('CORTEX_AGY_ACCOUNTS_FILE')
    return Path(explicit) if explicit else Path(DEFAULT_REGISTRY)


def account_token(home) -> Path:
    return Path(home) / '.gemini/antigravity-cli/antigravity-oauth-token'


def load_accounts(cfg=None, *, exclude_home=None) -> list:
    """Return signed-in alternate accounts, excluding the one already in use."""
    path = registry_path(cfg)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    accounts = data.get('accounts') if isinstance(data, dict) else None
    if not isinstance(accounts, dict):
        return []
    excluded = Path(exclude_home).expanduser().resolve() if exclude_home else None
    found = []
    for account_id, entry in sorted(accounts.items()):
        if not isinstance(entry, dict) or entry.get('enabled') is False:
            continue
        if entry.get('primary') is True:
            # 主账号已经通过会话自带的 HOME 在使用，不再作为“备用”重复加入。
            continue
        home = entry.get('home')
        if not home:
            continue
        token = account_token(home)
        if excluded is not None and Path(home).expanduser().resolve() == excluded:
            continue
        if not token.is_file():
            continue
        found.append({'id': str(account_id), 'home': str(Path(home).expanduser()),
                      'email': str(entry.get('email') or '')})
    return found


# 这些配置决定“同一个群在备用账号上看到的能力”与主账号一致：MCP 服务器、
# 权限/信任工作区、hooks 与内置插件目录。会话、token、日志、缓存仍各自独立。
MIRRORED_CONFIG = (
    '.gemini/config/mcp_config.json',
    '.gemini/antigravity-cli/settings.json',
    '.gemini/antigravity-cli/hooks.json',
    '.gemini/antigravity-cli/builtin',
)


def materialized_home(account: dict, primary_home) -> Path:
    """Return this account's HOME for one primary home, seeding it on first use.

    每个主 HOME（通常是一个群）在备用账号下都有独立的镜像 HOME：token 指向该
    账号，配置项软链到主 HOME，因此 MCP/权限/hooks 与主账号完全一致，而会话、
    日志与缓存不会跨群或跨账号混在一起。
    """
    primary = Path(primary_home).expanduser()
    digest = hashlib.sha1(str(primary.resolve()).encode('utf-8')).hexdigest()[:12]
    home = Path(account['home']).expanduser() / 'homes' / digest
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
