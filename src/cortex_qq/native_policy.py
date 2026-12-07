"""Session-only native transport settings for the existing public QQ boundary."""
from urllib.parse import urlsplit
import json
import os
from pathlib import Path
import tomllib


from cortex.paths import resolve_state_dir


def _safe_resolve(candidate):
    try:
        return Path(candidate).resolve()
    except OSError:
        return Path(candidate)


def _is_same_or_under(path, parent):
    return path == parent or path.is_relative_to(parent)


def _public_filesystem_permissions(config, binding, root, home):
    """Deny cross-group workspaces, raw SQLite stores, and gateway DBs while preserving ws/codex_home/runtime-checkout."""
    ws = _safe_resolve(binding.workspace)
    home_resolved = _safe_resolve(home)
    group_id = str(getattr(binding, 'group_id', '') or '')
    denied = set()
    traversal_only = set()
    write_roots = {ws, home_resolved}
    public_root = resolve_state_dir(root) / 'public'
    own_group_root = public_root / group_id
    if group_id and public_root.is_dir():
        for sibling in public_root.iterdir():
            if _safe_resolve(sibling) != _safe_resolve(own_group_root):
                denied.add(_safe_resolve(sibling))

    def deny_path(candidate):
        if not candidate:
            return
        # Mask the target once. Feeding both a symlink alias and its target
        # to bwrap can make the second mount fail after the first masks it.
        target = Path(candidate).resolve()
        if not any(_is_same_or_under(path, target) for path in write_roots):
            denied.add(target)

    state = resolve_state_dir(root)
    for root_path in map(Path, [state / 'workspaces', state / 'controller-state',
                                *(root or {}).get('qq_sealed_roots', [])]):
        if not root_path.is_dir():
            continue
        sealed = root_path.resolve()
        if sealed in write_roots:
            continue
        denied.add(sealed)
        # A writable descendant can reopen under a masked root. Mark its
        # intermediate parents too, so bwrap creates traversal-only stubs
        # rather than enumerable directories at those paths.
        for path in write_roots:
            if path.is_relative_to(sealed):
                traversal_only.update(parent for parent in path.parents
                                      if parent.is_relative_to(sealed))

    def deny_sqlite(db_candidate):
        if not db_candidate:
            return
        base = str(db_candidate)
        for suffix in ('', '-wal', '-shm'):
            deny_path(base + suffix)

    # Host infrastructure directories that never contain runtime-checkout or ws.
    for host_dir in [Path.home() / '.config',
                     *(state / name for name in ('gateway-state', 'observations', 'provider-state',
                                                  'recovery', 'instances', 'attachments')),
                     *(root or {}).get('qq_private_roots', [])]:
        if Path(host_dir).exists():
            deny_path(host_dir)

    # Preserve own group's downloads (.qq-attachments) while hiding sibling groups' downloads.
    download_roots = {state / 'downloads', *map(Path, (root or {}).get('qq_download_roots', []))}
    mount = getattr(config, 'attachment_storage_mount', None) if config else None
    if mount:
        download_roots.add(Path(mount) / 'downloads')
    for dl_root in download_roots:
        if not dl_root.is_dir():
            continue
        own_dl = _safe_resolve(dl_root / group_id) if group_id else None
        try:
            for entry in dl_root.iterdir():
                resolved_entry = _safe_resolve(entry)
                if own_dl is not None and resolved_entry == own_dl:
                    continue
                deny_path(entry)
        except OSError:
            pass

    # Hide sibling controller-work-data subdirs (except cortex, handled per-entry to keep runtime-checkout).
    work_data_root = Path((root or {}).get('qq_work_data_root') or state / 'controller-work-data')
    if work_data_root.is_dir():
        try:
            for entry in work_data_root.iterdir():
                if entry.name == 'cortex':
                    continue
                deny_path(entry)
        except OSError:
            pass

    from cortex.plugin_support import CENTER, PLUGIN_BIN

    # Mask the launcher root even before its first sync: an existing native
    # session must not acquire a host launcher tree when it appears later.
    deny_path(PLUGIN_BIN)
    deny_path(CENTER)
    deny_path(state / 'service-ingress')

    # Config-derived DBs, sibling bindings, media, and Cortex data stores.
    cortex_dirs = {_safe_resolve(state)}
    default_cortex = work_data_root / 'cortex'
    if default_cortex.is_dir():
        cortex_dirs.add(_safe_resolve(default_cortex))
    if isinstance(root, dict) and root.get('state_dir'):
        cortex_dirs.add(_safe_resolve(root['state_dir']))

    if config is not None:
        deny_sqlite(getattr(config, 'db_path', None))
        db_parent = Path(config.db_path).parent if getattr(config, 'db_path', None) else None
        if db_parent is not None:
            resolved_parent = _safe_resolve(db_parent)
            if _is_same_or_under(home_resolved, resolved_parent) and not _is_same_or_under(ws, resolved_parent):
                if resolved_parent.is_dir():
                    try:
                        for entry in resolved_parent.iterdir():
                            if _is_same_or_under(home_resolved, _safe_resolve(entry)):
                                continue
                            deny_path(entry)
                    except OSError:
                        pass
            else:
                deny_path(db_parent)

        cortex_db = getattr(config, 'cortex_db', None)
        if cortex_db:
            deny_sqlite(cortex_db)
            cortex_dirs.add(_safe_resolve(Path(cortex_db).parent))

        for attr in ('cortex_artifact_dir', 'cortex_media_dir', 'media_root', 'controller_messaging_file'):
            deny_path(getattr(config, attr, None))

        for gid, other in (getattr(config, 'bindings', None) or {}).items():
            if str(gid) != group_id:
                deny_path(getattr(other, 'workspace', None))
                deny_path(getattr(other, 'codex_home', None))

    # Deny Cortex internal files/dirs + all other groups declared in routes.json while keeping runtime-checkout readable.
    for cortex_dir in sorted(cortex_dirs):
        for name in (
            'core.sqlite3', 'core.sqlite3-wal', 'core.sqlite3-shm',
            'input-queue.sqlite3', 'input-queue.sqlite3-wal', 'input-queue.sqlite3-shm',
            'operational-audit.sqlite3', 'routes.json', 'profile-preferences.json',
            'config.json', 'last-good-generation.json', 'onebot.token',
            'artifacts', 'inbound-media', 'launches', 'companion-credentials',
            'archived-supervisor-confs', 'bootstrap', 'qq-router-work', 'state.db', 'cortex.sqlite3',
        ):
            deny_path(cortex_dir / name)
        if cortex_dir.is_dir():
            try:
                for entry in cortex_dir.iterdir():
                    if entry.name == 'runtime-checkout':
                        continue
                    deny_path(entry)
            except OSError:
                pass
        routes_file = cortex_dir / 'routes.json'
        if routes_file.is_file():
            try:
                routes_payload = json.loads(routes_file.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                routes_payload = {}
            for gid, entry in ((routes_payload.get('platforms', {}).get('qq') or routes_payload.get('qq', {})).get('groups') or {}).items():
                if str(gid) == group_id or not isinstance(entry, dict):
                    continue
                for key in ('workspace', 'codex_home', 'agy_home'):
                    deny_path(entry.get(key))
                for db_key in ('db_path', 'archive_source'):
                    deny_sqlite(entry.get(db_key))
                subcfg = entry.get('configuration') if isinstance(entry.get('configuration'), dict) else {}
                for cfg_key in ('media_root', 'cortex_artifact_dir', 'cortex_media_dir', 'controller_messaging_file'):
                    deny_path(subcfg.get(cfg_key))
            for ch_id, entry in ((routes_payload.get('platforms', {}).get('slack') or routes_payload.get('slack', {})).get('channels') or {}).items():
                if not isinstance(entry, dict):
                    continue
                for key in ('workspace', 'codex_home'):
                    deny_path(entry.get(key))
                deny_sqlite(entry.get('db_path'))

    none_paths = sorted(denied | traversal_only, key=lambda p: (len(p.parts), p))
    kept_none = []
    for candidate in none_paths:
        # A mask above a reopened directory does not cover another deny
        # inside it (e.g. a SQLite store inside the workspace).
        if candidate not in traversal_only and any(
            candidate.is_relative_to(ancestor) and not any(
                path.is_relative_to(ancestor) and candidate.is_relative_to(path)
                for path in write_roots
            )
            for ancestor in kept_none
        ):
            continue
        kept_none.append(candidate)

    result = {':root': 'read'}
    for path in kept_none:
        result[str(path)] = 'none'
    result[str(ws)] = 'write'
    projection_root = ws / '.cortex'
    if ws.is_dir():
        projection_root.mkdir(exist_ok=True)
        if projection_root.is_symlink() or not projection_root.is_dir():
            raise ValueError('Invalid workspace plugin index root')
    elif projection_root.is_symlink() or projection_root.exists():
        raise ValueError('Invalid workspace plugin index root')
    result[str(projection_root)] = 'read'
    if any(_is_same_or_under(home_resolved, ancestor) for ancestor in kept_none):
        result[str(home_resolved)] = 'write'
    return result


def public_codex(config,binding,root,*,codex_home=None):
    from cortex_harness.permissions import discover_host_self_ips
    profile='qq-public-'+binding.group_id
    api=root.get('api_base_url','http://127.0.0.1:18184')
    parsed=urlsplit(api)
    endpoint=str(parsed.hostname)+(':'+str(parsed.port) if parsed.port else '')
    domains={'*':'allow','100.100.100.200':'deny'}
    if binding.service_ingress:
        domains[binding.service_ingress.host]='allow'
    else:
        domains[endpoint]='allow'
    allowed_local_hosts={str(binding.service_ingress.host).strip().lower()} if binding.service_ingress else {str(parsed.hostname or '').strip().lower()}
    for self_ip in sorted(discover_host_self_ips()):
        if self_ip.lower() not in allowed_local_hosts:
            domains[self_ip]='deny'
    home=Path(codex_home or os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    filesystem=_public_filesystem_permissions(config,binding,root,home)
    overrides={'project_root_markers':[],'web_search':'live','features.network_proxy':True,
        'default_permissions':profile,
        'permissions.'+profile+'.filesystem':filesystem,
        'permissions.'+profile+'.network.enabled':True,
        'permissions.'+profile+'.network.domains':domains}
    # Disable actual retired Controller transports, including configured
    # aliases. Adding enabled=false for an absent server creates an invalid
    # transport object in Codex 0.164.0, so only existing entries are changed.
    path=home/'config.toml'
    metadata=tomllib.loads(path.read_text()) if path.exists() else {}
    for name,server in metadata.get('mcp_servers',{}).items():
        if any(any(namespace in str(argument) for namespace in ('qq_agent_controller', 'cortex_qq')) and '.mcp_stdio' in str(argument) for argument in server.get('args',[])):
            overrides['mcp_servers.'+json.dumps(name)+'.enabled']=False
    if binding.service_ingress and binding.service_ingress.requires_local_binding:
        overrides['permissions.'+profile+'.network.allow_local_binding']=True
    def toml(value):
        if isinstance(value,dict):return '{'+','.join(json.dumps(str(k))+'='+toml(v) for k,v in value.items())+'}'
        if isinstance(value,bool):return 'true' if value else 'false'
        return json.dumps(value)
    result={'codex_permission_profile':profile,'codex_raw_args':[arg for key,value in overrides.items() for arg in ('-c',key+'='+toml(value))]}
    if binding.service_ingress:
        result['codex_task_mcp']=True
    return result


def without_controller_mcp(arguments):
    """Remove only the actual retired Controller registrations, not other tools."""
    import re
    retired=set();arguments=list(arguments or [])
    for index,argument in enumerate(arguments[:-1]):
        if argument!='-c':continue
        entry=arguments[index+1]
        if any(namespace in entry for namespace in ('qq_agent_controller', 'cortex_qq')) and '.mcp_stdio' in entry:
            match=re.match(r'(mcp_servers\.(?:"[^"]+"|[^.]+))\.',entry)
            if match:retired.add(match[1]+'.')
    result=[];index=0
    while index<len(arguments):
        if arguments[index]=='-c' and index+1<len(arguments) and any(arguments[index+1].startswith(prefix) for prefix in retired):index+=2;continue
        result.append(arguments[index]);index+=1
    return result


def prepare_private(cfg):
    cfg['codex_raw_args']=without_controller_mcp(cfg.get('codex_raw_args'))
    # Existing private workspace-write bindings keep their filesystem boundary.
    # The new task HTTP transport needs networking; this is a capability for
    # the accepted task, not authority for unrelated network operations.
    if cfg.get('sandbox')=='workspace-write':
        cfg['codex_overrides']={**cfg.get('codex_overrides',{}),'sandbox_workspace_write.network_access':True}
    return cfg


def _retired_controller_mcp(spec):
    """The Controller's own retired stdio transports are not workspace tools."""
    return any(any(namespace in str(arg) for namespace in ('qq_agent_controller', 'cortex_qq'))
               and '.mcp_stdio' in str(arg) for arg in spec.get('args', []))


def configured_mcp_servers(*roots):
    """Read every usable stdio MCP declaration from these `.agents` roots.

    One reader serves both native backends: AGY consumes the names as permission
    grants and DSH mounts the same declarations over ACP `mcpServers`.
    """
    servers = {}
    for root in roots:
        path = Path(root) / 'mcp_config.json'
        if not path.is_file():
            continue
        # A malformed workspace configuration stays a loud failure: silently
        # dropping it would remove an existing backend's whole tool surface.
        payload = json.loads(path.read_text())
        for name, spec in (payload.get('mcpServers') or {}).items():
            if not isinstance(spec, dict) or not spec.get('command') or _retired_controller_mcp(spec):
                continue
            if str(name) in servers:
                continue
            env = spec.get('env') or {}
            servers[str(name)] = {
                'name': str(name),
                'command': str(spec['command']),
                'args': [str(arg) for arg in (spec.get('args') or ())],
                'env': {str(k): '' if v is None else str(v) for k, v in env.items()} if isinstance(env, dict) else {},
            }
    return servers


def dsh_public_fence(config, binding, root, *, codex_home=None):
    """Sealed roots for a public DSH session, from the one public filesystem policy."""
    home = Path(codex_home or os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    permissions = _public_filesystem_permissions(config, binding, root, home)
    deny = [key for key, mode in permissions.items() if key != ':root' and mode == 'none']
    allow = [key for key, mode in permissions.items() if key != ':root' and mode in {'read', 'write'}]
    def order(path):
        return (len(Path(path).parts), path)
    return {'deny': sorted(deny, key=order), 'allow': sorted(allow, key=order)}


def agy_capabilities(config,binding):
    """Reuse actual configured MCP/project grants without rewriting their files."""
    import re
    roots=[Path(binding.workspace)/'.agents']
    if config.agy and config.agy.home:roots.append(Path(config.agy.home)/'.gemini/config')
    specs=configured_mcp_servers(*roots);servers=set(specs);hosts=set()
    allow_public_urls=bool(getattr(binding,'is_public',False))
    explicitly_denied_public=False
    if config.agy and config.agy.home and config.agy.project_id:
        project_dirs=[Path(config.agy.home)/'.gemini/config/projects',Path(config.agy.home)/'.gemini/antigravity-cli/projects']
        for proj_dir in project_dirs:
            if not proj_dir.is_dir():continue
            for path in proj_dir.glob('*.json'):
                value=json.loads(path.read_text())
                if config.agy.project_id not in {value.get('id'),value.get('name')}:continue
                grants=value.get('permissionGrants',{}).get('permissionGrants',{})
                for rule in grants.get('deny',[]):
                    if str(rule).strip() in {'read_url(*)','read_url_content(*)'}:
                        explicitly_denied_public=True
                for rule in grants.get('allow',[]):
                    rule_str=str(rule).strip()
                    if rule_str in {'read_url(*)','read_url_content(*)'}:
                        allow_public_urls=True
                        continue
                    match=re.fullmatch(r'read_url\(([^*]+)\)',rule_str)
                    if match:
                        uri=match[1];hosts.add(urlsplit(uri).hostname if '://' in uri else uri.split('/')[0].split(':')[0])
    if binding.service_ingress:hosts.add(binding.service_ingress.host)
    readable_dirs: list[str] = []
    storage_mount = getattr(config, 'attachment_storage_mount', None)
    group_id = getattr(binding, 'group_id', None)
    if storage_mount and group_id:
        try:
            readable_dirs.append(str((Path(storage_mount) / 'downloads' / str(group_id)).resolve()))
        except OSError:
            pass
    result={'agy_allowed_mcp_servers':sorted(servers),'agy_allowed_url_hosts':sorted(h for h in hosts if h),
            'native_mcp_servers':[specs[name] for name in sorted(specs)]}
    if readable_dirs:
        result['agy_readable_directories'] = sorted(set(readable_dirs))
    if allow_public_urls and not explicitly_denied_public:result['agy_allow_public_urls']=True
    return result
