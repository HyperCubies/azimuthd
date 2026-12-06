"""Task-bound context controls and occupancy policy shared by API and runner."""
from __future__ import annotations

import asyncio
import json
from re import search, MULTILINE
import sqlite3
from pathlib import Path


CONTEXT_GUIDANCE = (
    'GET /cortex/v1/context/status (your context watermarks); after delivering a completed task, '
    'POST /cortex/v1/context/rebuild with {request_key,mode:"task_close",completed:[...],active:[...]} '
    'to schedule a reset for the next turn. Record conclusions and still-running work; do not poll. '
    'Use mode:"epoch" only for an intentional topic reset.'
)
WATERMARKS = dict(task_close_tokens=80_000, task_close_delta=35_000,
                  idle_tokens=120_000, busy_tokens=160_000, hint_tokens=100_000)
SLACK_WATERMARKS = {**WATERMARKS, 'idle_tokens': 160_000, 'busy_tokens': 200_000,
                   'hint_tokens': 120_000}
SLACK_TOPIC_GUIDANCE = ('Keep the same Slack thread for task_close; start a new one only '
                        'for a major phase/topic change or a saturated snapshot.')


def settings_for(session):
    explicit = session.config.get('context_rebuild') or {}
    if session.target.platform != 'slack':
        return explicit
    route = session.config.get('_context_rebuild_route') or {}
    defaults = route.get('settings') or {}
    if not defaults:
        return explicit
    merged = {**defaults, **explicit}
    # Precedence applies to tuning, never to a route or session veto.
    for key in ('enabled', 'staircase_enabled'):
        if defaults.get(key) is False or explicit.get(key) is False:
            merged[key] = False
    if defaults.get('strategy'):
        merged['strategy'] = defaults['strategy']
    if 'watermarks_by_family' in defaults and 'watermarks_by_family' in explicit:
        families = dict(defaults['watermarks_by_family'] or {})
        for family, overrides in (explicit['watermarks_by_family'] or {}).items():
            families[family] = {**families.get(family, {}), **overrides}
        merged['watermarks_by_family'] = families
    return merged


def with_slack_route(session, policy):
    from dataclasses import replace
    return replace(session, config={**session.config, '_context_rebuild_route': policy})


def is_context_exempt(session):
    from ..paths import setting

    sid, channel = str(session.session_id), str(session.target.channel)
    groups = setting('CORTEX_CONTEXT_EXEMPT_QQ_GROUPS', ())
    if isinstance(groups, str):
        groups = groups.split(',')
    if sid == 'qq:obs' or sid.startswith('qq:obs:'):
        return True
    for group in groups:
        if (sid == f'qq:{group}' or sid.startswith(f'qq:{group}:')
                or str(session.config.get('coordinator_qq_group')) == group
                or (session.target.platform == 'qq' and channel == group)):
            return True
    roots = setting('CORTEX_CONTEXT_EXEMPT_WORKSPACES', ())
    if isinstance(roots, str):
        roots = roots.split(',')
    return bool(session.workspace and any(
        Path(session.workspace).resolve().is_relative_to(Path(root).resolve()) for root in roots if root
    ))


def managed(session):
    settings = settings_for(session)
    return (not is_context_exempt(session) and settings.get('enabled', True)
            and not settings.get('strategy')
            and not session.config.get('observation'))


def qq_controls(session):
    return session.target.platform == 'qq' and managed(session)


def slack_controls(session):
    if session.target.platform != 'slack' or session.harness != 'agy':
        return False
    cfg = session.config
    route = cfg.get('_context_rebuild_route') or {}
    return (not route.get('excluded')
            and not route.get('disabled')
            and cfg.get('context_profile') != 'minimal'
            and route.get('context_profile') != 'minimal'
            and not any(cfg.get(key) or route.get(key)
                        for key in ('public', 'semi_public', 'observation', 'ephemeral'))
            and managed(session)
            and settings_for(session).get('staircase_enabled', True) is not False)


def context_controls(session):
    return qq_controls(session) or slack_controls(session)


def staircase(session):
    if session.target.platform == 'slack':
        return slack_controls(session)
    settings = settings_for(session)
    return managed(session) and settings.get('staircase_enabled', qq_controls(session) and session.harness == 'agy')


def threshold(session, key):
    from . import policy
    settings = settings_for(session)
    families = settings.get('watermarks_by_family') or {}
    family = policy(session)[0]
    defaults = SLACK_WATERMARKS if slack_controls(session) else WATERMARKS
    return int(settings.get(key, families.get(family, {}).get(key, defaults[key])))


def active_watches(store, session_id):
    return store.db.execute(
        "SELECT count(*) FROM wakeups WHERE session_id=? AND state='armed'", (session_id,),
    ).fetchone()[0]


def episode(store, session, *, before_turn=None):
    from . import ensure_schema
    ensure_schema(store)
    if not session.native_session_id:
        return [], []
    rows = store.db.execute(
        'SELECT turn_id,started,finished,context_decision FROM turns WHERE session_id=? AND native_session_id=? '
        'AND (? IS NULL OR turn_id!=?) ORDER BY started,rowid',
        (session.session_id, session.native_session_id, before_turn, before_turn),
    ).fetchall()
    return rows, [json.loads(row['context_decision'] or '{}') for row in rows]


def human_idle(store, session, rows, now):
    if not rows:
        return None
    # An idle-triggered episode opens a new window even if it was woken by
    # C2C; subsequent C2C turns in that same episode do not extend the window.
    anchor = rows[0]['started']
    observed = store.db.execute(
        "SELECT max(created) FROM inbox WHERE session_id=? AND kind='user' "
        "AND turn_id IS NOT NULL AND created>=? AND created<?",
        (session.session_id, anchor, now),
    ).fetchone()[0]
    return max(0, now - max(anchor, observed or anchor))


def latest_metrics(decisions):
    last, peak, compact = None, None, None
    for data in decisions:
        if data.get('turn_last_input_tokens') is not None:
            last = data['turn_last_input_tokens']
        if data.get('turn_peak_input_tokens') is not None:
            peak = max(peak or 0, data['turn_peak_input_tokens'])
        if data.get('native_compaction_count') is not None:
            compact = data['native_compaction_count']
    return last, peak, compact


async def status(store, session):
    from .report import native_usage
    rows, decisions = episode(store, session)
    last, peak, compact = latest_metrics(decisions)
    first, model = None, session.config.get('model')
    for d in reversed(decisions):
        model = model or next((a.get('model') for a in reversed(d.get('attempts', []))
                               if a.get('native_id') == session.native_session_id and a.get('model')), None)
    if session.native_session_id:
        try:
            calls = await asyncio.wait_for(asyncio.to_thread(
                native_usage, store.path, session.session_id, session.native_session_id,
                session=session,
            ), timeout=3)
        except (OSError, ValueError, ImportError, TimeoutError, sqlite3.Error):
            calls = []
        usage = [c['inp'] for c in calls if c.get('inp') is not None]
        if usage:
            first, last, peak = usage[0], usage[-1], max(peak or 0, max(usage))
            model = calls[-1].get('model') or model
    count = active_watches(store, session.session_id)
    metric_session = session
    if session.target.platform == 'slack' and model and not session.config.get('model'):
        from dataclasses import replace
        metric_session = replace(session, config={**session.config, 'model': model})
    limited = threshold(metric_session, 'busy_tokens' if count else 'idle_tokens')
    low = below_task_close(metric_session, last, first)
    action = 'none'
    if managed(session) and ((last is not None and last >= limited) or compact):
        action = 'reset_recommended'
    elif managed(session) and last is not None and not low:
        action = 'consider_task_close_reset'
    result = dict(session_id=session.session_id, harness=session.harness, model=model,
                input_tokens=last, peak_input_tokens=peak,
                turns_since_reset=sum(r['finished'] is not None for r in rows),
                active_watches_count=count,
                pending_rebuild=bool(session.config.get('context_rebuild_request')),
                recommended_action=action)
    if session.target.platform == 'slack':
        automatic = slack_controls(session)
        result.update(staircase_enabled=automatic,
                      watermark_tokens=limited if automatic else None,
                      hint_tokens=threshold(metric_session, 'hint_tokens') if automatic else None)
    return result, first


def below_task_close(session, last, first):
    return (last is not None and first is not None
            and last < threshold(session, 'task_close_tokens')
            and last - first < threshold(session, 'task_close_delta'))


def terminal_wakeup(item):
    notice = (item.source_context or {}).get('system_notice', '')
    if item.kind not in {'automatic', 'wakeup'} and not (
            item.kind == 'c2c' and item.actor == 'cortex:wakeup'):
        return False
    if notice in {'wakeup_bound_child_finished', 'wakeup_bound_unit_finished',
                  'wakeup_child_completed', 'wakeup_child_failed', 'wakeup_completed',
                  'wakeup_failed', 'wakeup_unit_completed', 'wakeup_unit_failed'}:
        return True
    return any(search(r'^\[Wakeup kind: [^\n]+? \| event: (?:bound_(?:child|unit)_finished|completed|failed|child_completed|child_failed|unit_completed|unit_failed) \|', p.text or '', flags=MULTILINE)
               for p in item.parts if p.kind in {'text', 'markdown'})


def add_hint(session, items, data):
    if not items or not context_controls(session):
        return tuple(items)
    last = (data or {}).get('context_input_tokens')
    terminal = any(terminal_wakeup(i) for i in items)
    if not terminal and (last is None or last < threshold(session, 'hint_tokens')):
        return tuple(items)
    from dataclasses import replace
    size = f'{last // 1000}k' if last is not None else 'unknown'
    hint = f'[ctx-hint] input={size}; watches={((data or {}).get("active_watches_count") or 0)}; task done → task_close.'
    item = items[-1]
    return (*items[:-1], replace(item, source_context={**item.source_context, '_context_tail_hint': hint}))
