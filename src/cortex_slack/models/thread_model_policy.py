"""Channel defaults for future threads, without changing existing native sessions.

The policy lock serializes choices. A short SQLite write reservation during a
default change separates already-admitted threads from future admissions. No
native process, network call or transcript copy is made under either lock.
"""
from cortex import paths
import asyncio
import json
from pathlib import Path
import subprocess
import time

from cortex.atomic_config import write_json
from cortex.config_guard import config_lock
from cortex_slack.models.harness_selection import apply_channel_model, selection, MODEL_NAME
from cortex_slack.commands import parse
from cortex.model_selection import CLAUDE_MODEL_NAME, SUPPORTED_HARNESSES, model_matches, model_shorthands
from cortex_harness.availability import default_agy_model
from cortex_slack.model_presentation import shorthand_note, model_not_found

VERSION = '2026-11-03-thread-model-shorthand-v2'


def command(body):
    value = parse(body)
    return value if value is not None and value.name in ('m', 'model') else None


def path_for(ledger):
    database = ledger.db.execute('pragma database_list').fetchone()[2]
    if not database:
        raise ValueError('thread model policy requires a persistent ledger')
    return Path(database).parent / 'thread-model-policy.json'


def load(path):
    if not path.exists():
        return {'version': 1, 'channels': {}, 'bindings': {}}
    value = json.loads(path.read_text())
    if (value.get('version') != 1 or not isinstance(value.get('channels'), dict)
            or not isinstance(value.get('bindings'), dict)):
        raise ValueError('invalid thread model policy')
    for route in [*value['bindings'].values(), *value['channels'].values()]:
        if route is not None and (not isinstance(route, dict) or
                route.get('backend') not in SUPPORTED_HARNESSES or
                not isinstance(route.get('model'), str) or
                not (CLAUDE_MODEL_NAME if route['backend'] == 'claude' else MODEL_NAME).fullmatch(route['model'])):
            raise ValueError('invalid thread model choice')
    return value


def key_for(cfg, channel):
    return cfg['team_id'] + ':' + channel


def is_thread(cfg, conversation):
    parts = conversation.split(':')
    return (len(parts) in (3, 5) and parts[0] == cfg['team_id'] and
            parts[2] not in ('main', 'thread-command') and
            (len(parts) == 3 or parts[3] == 'daily'))


def binding_key(conversation):
    # Rotation changes the native session, not the age of the Slack thread.
    return ':'.join(conversation.split(':')[:3])


def explicit(cfg, conversation):
    path = Path(cfg['workspace']) / '.slack-harness.json'
    if path.exists() and conversation in json.loads(path.read_text()).get('conversations', {}):
        return selection(cfg, conversation)
    return None


def complete(cfg, route):
    route = dict(route)
    if route['backend'] == 'codex':
        route.setdefault('model', cfg.get('model', 'gpt-6.1-sol'))
        if cfg.get('effort'):
            route.setdefault('effort', cfg['effort'])
    elif route['backend'] == 'dsh':
        route.setdefault('model', 'deepseek-flash')
    else:
        route.setdefault('model', default_agy_model(cfg))
    return route


def baseline(cfg, conversation):
    cfg = apply_channel_model({**cfg, 'session_key': conversation})
    return complete(cfg, selection(cfg, conversation))


def pin(cfg, ledger, conversation):
    """Return a durable choice only for channels that use this feature."""
    if not is_thread(cfg, conversation):
        return None
    path = path_for(ledger)
    if not path.exists():
        return None
    channel = conversation.split(':')[1]
    key = key_for(cfg, channel)
    bound = binding_key(conversation)
    with config_lock(path):
        data = load(path)
        if key not in data['channels']:
            return None
        chosen = explicit(cfg, conversation)
        if chosen is not None:
            chosen = complete(apply_channel_model({**cfg, 'session_key': conversation}), chosen)
        else:
            chosen = (data['bindings'].get(bound) or data['channels'][key]
                      or baseline(cfg, conversation))
        if data['bindings'].get(bound) != chosen:
            data['bindings'][bound] = chosen
            write_json(path, data)
        return dict(chosen)


def settings_for(cfg, ledger, conversation):
    route = pin(cfg, ledger, conversation)
    if route is None:
        return cfg
    result = {**cfg, '_thread_model_route': route}
    if route['backend'] == 'codex':
        result['model'] = route['model']
        if 'effort' in route:
            result['effort'] = route['effort']
    return result


def existing(cfg, db, channel):
    """Only operational IDs; include historical queued/empty thread requests."""
    prefix = key_for(cfg, channel) + ':'
    tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
    names = set()
    for table in ('tasks', 'sessions', 'session_runtimes', 'harness_sessions'):
        if table in tables:
            names.update(r[0] for r in db.execute(
                f'select distinct conversation from {table} where conversation glob ?', (prefix + '*',)))
    if 'thread_requests' in tables:
        rows = db.execute('''select r.root_mode,r.root_ts,t.message_ts from thread_requests r
            join tasks t using(event_id) where t.channel=? and r.team=?
            and r.state in ('pending','prepared')''', (channel, cfg['team_id']))
        for mode, root, message in rows:
            root = root or (message if mode == 'message' else None)
            if root:
                names.add(prefix + root)
    return sorted(n for n in names if n and is_thread(cfg, n))


def change(cfg, ledger, channel, choice):
    """Atomic policy replacement; admission cannot straddle the old-thread scan."""
    path = path_for(ledger)
    db = ledger.db
    if db.in_transaction:
        raise RuntimeError('model default change requires an independent transaction')
    with config_lock(path):
        data = load(path)
        key = key_for(cfg, channel)
        old = data['channels'].get(key)
        before = old or baseline(cfg, key + ':new')
        db.execute('begin immediate')
        try:
            for conversation in existing(cfg, db, channel):
                bound = binding_key(conversation)
                if bound in data['bindings']:
                    continue
                route_cfg = cfg
                if db.execute("select 1 from sqlite_master where name='session_runtimes'").fetchone():
                    row = db.execute('select workspace,codex_home from session_runtimes where conversation=?',
                                     (conversation,)).fetchone()
                    if row:
                        route_cfg = {**cfg, 'workspace': row[0], 'codex_home': row[1]}
                custom = explicit(route_cfg, conversation)
                data['bindings'][bound] = (complete(route_cfg, custom) if custom is not None
                                                   else old or baseline(route_cfg, conversation))
            # Retain the channel marker after reset: existing bindings still apply.
            data['channels'][key] = choice
            write_json(path, data)
            if load(path) != data:
                raise RuntimeError('thread model policy readback mismatch')
        finally:
            db.rollback()  # No DB mutation; release the admission reservation.
    return before, choice or baseline(cfg, key + ':new')


def catalogs(cfg):
    """Reuse backend catalogs, never an invented model allowlist."""
    from cortex_slack.models.model_catalog_watch import fetch_catalog, DEFAULT_CODEX
    choices, notes = {}, []
    try:
        for item in fetch_catalog(Path(cfg.get('codex_executable', DEFAULT_CODEX))):
            efforts = [x['effort'] if isinstance(x, dict) else x
                       for x in item.get('supported_reasoning_levels') or []]
            effort = cfg.get('effort')
            if efforts and effort not in efforts:
                effort = item.get('default_reasoning_level')
            route = {'backend': 'codex', 'model': item['slug']}
            if effort:
                route['effort'] = effort
            choices[item['slug']] = route
    except Exception as exc:
        notes.append('Codex 目录读取失败：' + type(exc).__name__)
    try:
        chosen = selection(cfg, cfg['session_key'])
        executable = chosen.get('executable', paths.resolve_agy_executable()) if chosen['backend'] == 'agy' else paths.resolve_agy_executable()
        result = subprocess.run([executable, 'models'], capture_output=True, text=True,
                                check=True, timeout=30)
        count = 0
        for line in result.stdout.splitlines():
            name, sep, label = line.partition('\t')
            if sep and MODEL_NAME.fullmatch(name):
                choices[name] = {'backend': 'agy', 'model': name, 'executable': executable}
                count += 1
        if not count:
            raise ValueError('empty AGY model catalog')
    except Exception as exc:
        notes.append('AGY 目录读取失败：' + type(exc).__name__)
    try:
        from cortex_harness.gemini_api import catalog as gemini_catalog
        choices.update(gemini_catalog(cfg))
    except Exception as exc:
        notes.append('Gemini API 目录读取失败：' + type(exc).__name__)
    from cortex.model_selection import DSH_MODELS
    for name in DSH_MODELS:
        choices[name] = {'backend': 'dsh', 'model': name}
    return choices, notes


def label(route):
    return f"{route['model']} ({route['backend']})" + (
        f"，推理强度 {route['effort']}" if route.get('effort') else '')


async def handle(cfg, ledger, task):
    parsed = command(task['body'])
    if parsed is None:
        return None
    body = parsed.body
    mutating = body not in ('', 'list')
    if mutating and task['sender'] != cfg.get('owner_user_id'):
        return '只有 owner 可以修改频道的新线程默认模型；`!m` 查看，`!m list` 列出可选模型。'
    if body and body != 'reset' and body != 'list' and not MODEL_NAME.fullmatch(body):
        return '用法：`!m` 查看；`!m list` 列表；`!m 模型ID或简写` 设置；`!m reset` 恢复继承。`!model` 等价。'
    try:
        if body and body != 'reset':
            choices, notes = await asyncio.to_thread(catalogs, cfg)
            if notes:
                report_failure(cfg, ledger, task, 'catalog')
            if body == 'list':
                aliases = model_shorthands(choices)
                return '\n'.join(['可选模型（完整 ID / 简写）：',
                                  *['- ' + label(v) + shorthand_note(aliases[k]) for k, v in choices.items()],
                                  *notes, '用 `!m 模型ID或简写` 设置；也支持唯一名称前缀，歧义时列出候选；仅以后新建线程采用。'])
            matches = model_matches(body, choices)
            if len(matches) != 1:
                return model_not_found(body, matches, notes)
            selected = choices[matches[0]]
        elif body == 'reset':
            selected = None
        if body:
            before, after = change(cfg, ledger, task['channel'], selected)
            return (f"已{'恢复继承' if selected is None else '设置'}本频道的新线程默认模型：\n"
                    f"{label(before)} → {label(after)}\n仅此后新建线程采用；已有线程和主频道会话不变。")
        data = load(path_for(ledger))
        key = key_for(cfg, task['channel'])
        default = data['channels'].get(key) or baseline(cfg, key + ':new')
        current = pin(cfg, ledger, task['conversation']) or baseline(cfg, task['conversation'])
        origin = '命令设置' if data['channels'].get(key) else '继承原频道/工作区配置'
        return (f"本频道新线程默认：{label(default)}（{origin}）\n"
                f"当前会话选择：{label(current)}\n"
                '仅新建线程跟随修改；运行中的临时故障降级另计。\n'
                '`!m list` 查看目录；`!m 模型ID或简写` 设置；`!m reset` 恢复继承。`!model` 等价。')
    except Exception:
        report_failure(cfg, ledger, task, 'policy')
        raise


def report_failure(cfg, ledger, task, stage):
    """Reuse the receiver's existing generic payload spool/retry loop.

    The historical directory name is public-access-pending, but its payload and
    flusher accept any registered service. Two coalescing slots retain the first
    pending policy/catalog failure without growing one file per failed command.
    """
    from cortex_slack.runtime_paths import RUNTIME_ROOT
    if path_for(ledger).parent.resolve() != RUNTIME_ROOT.resolve():
        return
    data = dict(name='slack-thread-models',
        source=':'.join((cfg['team_id'], task['channel'], task['message_ts'])),
        observation='thread-models:' + task['event_id'] + ':' + stage,
        error='thread_model_' + stage + '_failed', stage=stage,
        observed_at=time.time(), component_version=VERSION, impact='unavailable')
    try:
        path = RUNTIME_ROOT / 'public-access-pending' / ('thread-models-' + stage + '.json')
        path.parent.mkdir(exist_ok=True)
        with config_lock(path):
            if not path.exists():
                write_json(path, data)
        ledger.audit('thread_models.failure', {'event_id': task['event_id'], 'stage': stage})
        from cortex_slack.ops.channel_access import flush_reports
        flush_reports(root=RUNTIME_ROOT, audit=ledger.audit)
    except Exception as exc:
        ledger.audit('thread_models.incident_intake_failed', {'error': type(exc).__name__, 'stage': stage})


def legacy_choice(source,team,channel):
    if not source:return None
    source=Path(source)
    policy=(source if source.is_dir() else source.parent)/'thread-model-policy.json'
    if not policy.exists():return None
    value=json.loads(policy.read_text())
    if value.get('version')!=1 or not isinstance(value.get('channels'),dict):
        raise ValueError('invalid legacy thread model policy')
    return value['channels'].get(team+':'+channel)
