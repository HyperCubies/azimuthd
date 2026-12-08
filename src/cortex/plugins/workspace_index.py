"""One-way workspace projection; the generated Markdown is not authorization."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import mkdtemp

from .host_registry import controller_ids, effective_plugins, tier_from_config, uses_shared_launcher


def workspace_routes(path, only=None):
    routes = json.loads(Path(path).read_bytes())
    platforms = routes.get('platforms') or routes
    workspaces = {}

    def add(platform, channel, row, defaults):
        if not row.get('enabled', True):
            return
        binding = ((row.get('configuration') or {}).get('bindings') or {}).get(channel, {})
        raw = row.get('workspace') or binding.get('workspace') or defaults.get('workspace')
        if not raw:
            raise ValueError(f'{platform} controller without a workspace')
        workspace = Path(raw).resolve()
        if only is not None and workspace != only:
            return
        controller = controller_ids([f'{platform}:{channel}'])[0] if channel else None
        cfg = {**defaults, **row}
        tier = cfg.get('access') or binding.get('access') or (
            'public' if cfg.get('scope') == 'public' else tier_from_config(cfg)
        )
        if tier not in ('public', 'semi_public', 'private'):
            raise ValueError('Unknown workspace route access level')
        workspaces.setdefault(workspace, set()).add((controller, tier))

    for platform, table in [('qq', 'groups'), ('slack', 'channels')]:
        defaults = routes.get('defaults', {}).get(platform, {})
        for channel, row in (platforms.get(platform, {}).get(table) or {}).items():
            add(platform, channel, row, defaults)
    fallback = platforms.get('slack', {}).get('default_workspace')
    if isinstance(fallback, dict):
        add('slack', None, fallback, routes.get('defaults', {}).get('slack', {}))
    return workspaces


def workspace_catalog(plugins, identities, policy):
    sets = []
    for controller, tier in sorted(identities, key=lambda x: (x[0] or '', x[1])):
        if controller is None:
            # Catch-all route: admit only commands surviving every explicit
            # policy and declaration as well as the anonymous route default.
            relevant = set(policy.get('controllers', {}))
            for plugin in plugins:
                relevant.update(plugin.get('denied_controllers', []))
            relevant.add('slack:CDEFAULT')  # canonical placeholder for base tier
            sets.extend(effective_plugins(plugins, controller_id=key, tier=tier, policy=policy)
                        for key in sorted(relevant))
        else:
            sets.append(effective_plugins(plugins, controller_id=controller, tier=tier, policy=policy))
    if not sets:
        return []
    source = {p['name']: p for p in plugins}
    result = {p['name']: p for p in sets[0]}
    for others in sets[1:]:
        names = {p['name']: p for p in others}
        for key in tuple(result):
            other = names.get(key)
            if other is None:
                del result[key]
                continue
            current = result[key]
            current['operations'] = {name: op for name, op in current['operations'].items()
                                     if name in other['operations']}
            operation_cmds = {op['command'] for op in source[key].get('operations', {}).values()}
            common = {c['bin'] for c in other['commands']}
            visibility = {op['command'] for op in current['operations'].values()}
            current['commands'] = [cmd for cmd in current['commands'] if cmd['bin'] in common and
                                   (cmd['bin'] not in operation_cmds or cmd['bin'] in visibility)]
            if not current['commands']:
                del result[key]
    return list(result.values())


def cards(plugins, identities, policy):
    visible = workspace_catalog(plugins, identities, policy)
    originals = {p["name"]: p for p in plugins}
    sand = any(tier == 'public' for _, tier in identities)
    private_names = set()
    if sand:
        accessible = {p['name'] for p in visible}
        for plugin in plugins:
            if plugin['name'] not in accessible:
                private_names.add(plugin['name'])
                private_names.update(name for cmd in plugin['commands'] for name in (cmd['bin'], *cmd['aliases']))
    hidden = re.compile(r'(?<![\w-])(?:' + '|'.join(map(re.escape, sorted(private_names))) + r')(?![\w-])') if private_names else None

    def unsafe(value):
        return '/home/' in value or '/srv/' in value or hidden is not None and hidden.search(value)

    def text(value):
        return value.replace('|', r'\|').replace('\n', ' ')

    index = ['# 可用工具插件', '', '| 命令 | 别名 | 插件 | 分类 | 关键词 | 摘要 | 详卡 |',
             '|---|---|---|---|---|---|---|']
    docs = {}
    index.append('| azimuth-task | cortex-task | 原生任务命令 | 会话协作 | '
                 '帮助、历史、媒体、投递状态、help、history、status | '
                 '当前会话任务 API；受限沙盒优先用 cortex_task.help / request | |')
    if (any((identity or '').startswith('slack:') for identity, _ in identities)
            and all(tier == 'private' for _, tier in identities)):
        # These are existing native Task API clients, not new plugin grants.
        index.append('| azimuthctl、cortex-handoff | | 原生任务命令 | 会话协作 | '
                     'watch、唤醒、memory、内存、lead-handoff、phase_cut、主导帖、接棒、上下文水位、阶段清零 | '
                     '当前轮次任务控制；Slack 接棒或清零时保留在途 watch | [context-controls.md](context-controls.md) |')
        docs['context-controls.md'] = (
            '# 主导帖接棒与阶段清零\n\n'
            '- `azimuthctl watch list`：只读查看当前会话的唤醒；`azimuthctl --help` 查看完整语法。\n'
            '- `azimuthctl context status`：查看输入水位、同帖老化、快照与在途 watch。\n'
            '- 私域 Slack 跨大阶段：`cortex-handoff lead --title "下一阶段" --brief-file phase.md '
            '--request-key phase-2`。简报只放目标、产物路径、冻结约束与在途项；'
            '用返回的 delivery ID 查实际送达。旧地址的 C2C 自动接棒，旧帖的人类回复收到跳转链接。\n'
            '- QQ 或确需留原帖：`azimuthctl context reset --mode phase_cut --deliverables /path/to/artifact '
            '--next-step "启动下一阶段"`。下一模型轮清除旧阶段历史，保留在途 watch。\n'
            '- 同阶段小收口继续用 `azimuthctl context reset --mode task_close`。'
            '原有 worker `cortex-handoff --from ...` 命令不变。\n'
        )
    for plugin in visible:
        name = plugin['name']
        commands = plugin['commands']
        operations = plugin['operations']
        category = plugin.get('category', '')
        summary = '；'.join(c['summary'] for c in commands)
        if unsafe(category) or unsafe(summary):
            raise ValueError(f'Index metadata contains a nonportable or unauthorized reference: {name}')
        keywords = '、'.join(k for k in plugin.get('keywords', []) if not unsafe(k))
        command = '、'.join(c['bin'] for c in commands)
        aliases = '、'.join(a for c in commands for a in c['aliases'])
        index.append('| ' + ' | '.join(map(text, (command, aliases, name, category, keywords,
                                                  summary, f'[{name}.md]({name}.md)'))) + ' |')
        lines = [f'# {name}', '', summary, '', f'关键词：{keywords}', '']
        for cmd in commands:
            variants = [op for op in operations.values() if op['command'] == cmd['bin']] or [{}]
            for op in variants:
                argv = [op['subcommand']] if op else []
                if op.get('summary') and not unsafe(op['summary']):
                    lines.append(op['summary'])
                argv.append('--help')
                if sand or not uses_shared_launcher(originals[name], policy):
                    lines.append(f'- `cortex_task.plugin(command={json.dumps(cmd["bin"])}, args={json.dumps(argv)})`')
                else:
                    lines.append(f'- `{cmd["bin"]} {" ".join(argv)}`')
        if plugin.get('doc') and not operations:
            detail = (Path(plugin['directory']) / plugin['doc']).read_text(encoding='utf-8').strip()
            if not unsafe(detail):
                lines.extend(['', detail])
        docs[name + '.md'] = '\n'.join(lines) + '\n'
    return {'INDEX.md': '\n'.join(index) + '\n', **docs}


def exclude_git(workspace):
    result = subprocess.run(['git', '-C', str(workspace), 'rev-parse', '--path-format=absolute',
                             '--show-toplevel', '--git-path', 'info/exclude'], text=True, capture_output=True,
                            env={**os.environ, 'LC_ALL': 'C'})
    if result.returncode:
        if result.stderr.startswith('fatal: not a git repository'):
            return  # Not inside a valid Git checkout (or leftover stale .git dir).
        raise ValueError(f'Could not locate Git excludes for {workspace}: {result.stderr.strip()}')
    lines = result.stdout.splitlines()
    if len(lines) != 2:
        raise ValueError(f'Could not locate Git excludes for {workspace}: unexpected rev-parse output')
    toplevel, path = Path(lines[0]).resolve(), Path(lines[1])
    rel = Path(workspace).resolve().relative_to(toplevel)
    pattern = '.cortex/' if rel == Path('.') else f'/{rel.as_posix()}/.cortex/'
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text() if path.is_file() else ''
    existing_lines = existing.splitlines()
    if pattern not in existing_lines and '.cortex/' not in existing_lines:
        with path.open('a') as handle:
            if existing and not existing.endswith('\n'):
                handle.write('\n')
            handle.write(pattern + '\n')


def publish(workspace, files, *, exchange):
    parent = workspace / '.cortex'
    dest = parent / 'plugins'
    if parent.is_symlink() or dest.is_symlink() or not workspace.is_dir():
        raise ValueError(f'Unsafe workspace projection destination: {workspace}')
    parent.mkdir(exist_ok=True)
    if dest.exists() and (not dest.is_dir() or any(p.is_symlink() or not p.is_file() for p in dest.iterdir())):
        raise ValueError(f'Unexpected contents in managed projection: {dest}')
    exclude_git(workspace)
    stage = Path(mkdtemp(prefix='.plugin-stage-', dir=parent))
    try:
        for filename, data in files.items():
            path = stage / filename
            path.write_text(data, encoding='utf-8')
            path.chmod(0o444)
        stage.chmod(0o555)
        if dest.exists():
            exchange(stage, dest)
        else:
            stage.rename(dest)
    finally:
        if stage.exists():
            stage.chmod(0o755)
            shutil.rmtree(stage)
