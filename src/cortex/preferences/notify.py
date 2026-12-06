"""Durable, best-effort delivery of committed preference revisions (no model calls)."""
from cortex.paths import setting as deployment_setting
from cortex import paths
from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from cortex.files import atomic_write_json
from cortex.service_client import DEFAULT_CONFIG, ServiceClient
from .storage import config_lock

STATE_PATH = Path(DEFAULT_CONFIG).with_name('learning-feed-notify.json')
LEGACY_FEED = Path(deployment_setting('SLACK_PROJECT_DATA', str(paths.resolve_state_dir() / 'slack'))
                   ) / 'preference-learning/feed-state.sqlite3'
FEED_TARGET = {'platform': 'slack', 'channel': deployment_setting('CORTEX_FEED_CHANNEL')}
SERVICE = 'preferences-notify'
ZONE = ZoneInfo('Asia/Shanghai')
LOG = logging.getLogger(__name__)


def destination(config_path=DEFAULT_CONFIG):
    """A single atomic host config enables the new log; old hosts stay compatible."""
    channel = _state(Path(config_path)).get('preference_log_channel')
    return ({'platform': 'slack', 'channel': channel}, True) if channel else (FEED_TARGET, False)


def enabled(path, notify=None):
    if notify is not None:
        return notify
    from .cold_ledger import DEFAULT_PREFS_PATH
    return bool(destination()[0]["channel"]) and Path(path).resolve() == DEFAULT_PREFS_PATH.resolve()


def render_diff(before, after, *, rollback=True):
    def cards(value):
        return {
            'global': value['global'],
            **{f'tag:{k}': v['blocks'] for k, v in value['tags'].items()},
            **{f'channel:{k}': v for k, v in value['channels'].items()},
        }

    old, new = cards(before), cards(after)
    changes = {'新增': [], '修改': [], '删除': []}
    for layer in sorted(old.keys() | new.keys()):
        prior = {card['id']: card for card in old.get(layer, [])}
        current = {card['id']: card for card in new.get(layer, [])}
        for card_id in sorted(prior.keys() | current.keys()):
            action = ('新增' if card_id not in prior else '删除' if card_id not in current
                      else '修改' if prior[card_id] != current[card_id] else None)
            if action:
                changes[action].append(f'`{layer} / {card_id}`')
        if prior == current and old.get(layer) != new.get(layer):
            changes['修改'].append(f'`{layer}` 卡片顺序')
    for section in ('profiles', 'tags'):
        for key in sorted(before[section].keys() | after[section].keys()):
            previous, current = before[section].get(key), after[section].get(key)
            if section == 'tags':
                previous = previous and previous['priority']
                current = current and current['priority']
            if previous != current:
                action = '新增' if previous is None else '删除' if current is None else '修改'
                changes[action].append(f'`{section} / {key}`（配置）')
    lines = [f"**偏好变更 · rev {before['revision']} → {after['revision']}**"]
    lines += [f"- {action}：{'、'.join(items)}" for action, items in changes.items() if items]
    if len(lines) == 1:
        lines.append('- 偏好来源账本已更新；热卡无变动。')
    if rollback:
        lines.append(f"回滚：`pref-dream rollback --to-revision {before['revision']}`")
    return '\n'.join(lines)


def _state(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def has_pending(state_path=None):
    """Cheap O(1) read check so Core maintenance skips thread/lock work when idle."""
    path = Path(state_path or STATE_PATH)
    if not path.is_file():
        return False
    try:
        return bool(_state(path).get('pending'))
    except (OSError, ValueError):
        return False


def enqueue_change(before, after, *, rollback=True, state_path=None, day=None):
    """Record only rendered diffs, not a second copy of preference text."""
    path = Path(state_path or STATE_PATH)
    day = day or datetime.now(ZONE).date().isoformat()
    with config_lock(path):
        state = _state(path)
        revision = after['revision']
        state.setdefault('pending', {}).setdefault(str(revision), {
            'day': day, 'text': render_diff(before, after, rollback=rollback),
        })
        atomic_write_json(path, state, mode=0o600)


def _legacy_thread(day, legacy_db):
    if not legacy_db.is_file():
        return None
    try:
        with closing(sqlite3.connect(legacy_db.resolve().as_uri() + '?mode=ro', uri=True, timeout=.25)) as db:
            row = db.execute('SELECT thread FROM feed_threads WHERE channel=? AND day=?',
                             (FEED_TARGET['channel'], day)).fetchone()
            return row[0] if row else None
    except sqlite3.Error:
        LOG.warning('Could not read legacy learning-feed root')
        return None


def _confirm(client, deadline, key, target, message):
    result = client.send(request_key=key, mode='display', target=target,
                         parts=[{'kind': 'markdown', 'text': message}], timeout=_left(deadline))
    delivery_id = result['delivery_id']
    if result['state'] == 'delivery_failed':
        client.request('POST', '/cortex/v1/retry/' + delivery_id, timeout=_left(deadline))
    return client.wait(delivery_id, timeout=_left(deadline))


def _left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('preference notification delivery budget elapsed')
    return left


def _client(config_path, *, token=None):
    # Tasks and the credential-backed service use the same narrowly scoped Core
    # producer for these keys, so an ambiguous POST is safe across task leases.
    if token:
        from cortex.service_client import api_base_url
        return ServiceClient(SERVICE, config_path=config_path, api_url=api_base_url(config_path),
                             credential=token, credential_header='X-Cortex-Task')
    return ServiceClient(SERVICE, config_path=config_path)


@contextmanager
def destination_cutover(state_path, db_path):
    """Hold the same sender and enqueue locks while changing destination.

    The caller must first settle uncertain sends against the original channel.
    A new revision enqueued after the cutover has never used the old target.
    """
    path = Path(state_path)
    db_path = Path(db_path)
    with path.with_suffix('.send.lock').open('a') as sender:
        try:
            fcntl.flock(sender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('preference notification sender active; settle before changing destination') from None
        with config_lock(path):
            if _state(path).get('pending'):
                raise RuntimeError('preference notifications pending; settle against the current destination before switching')
            if db_path.is_file():
                with closing(sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.25)) as db:
                    row = db.execute(
                        "SELECT 1 FROM deliveries WHERE source_session=? AND state!='delivered' LIMIT 1",
                        ('companion:' + SERVICE,),
                    ).fetchone()
                if row:
                    raise RuntimeError('preference Outbox has unresolved deliveries; settle before switching')
            yield


def notify_pending(*, state_path=None, legacy_db=None, config_path=DEFAULT_CONFIG,
                   timeout=8, client=None):
    """Retry persisted cards; acknowledgement means a confirmed Slack receipt."""
    path = Path(state_path or STATE_PATH)
    legacy_db = Path(legacy_db or LEGACY_FEED)
    try:
        if not path.exists():
            return False
        # Only one sender, but never hold the state or preference write lock on I/O.
        with path.with_suffix('.send.lock').open('a') as sender:
            try:
                fcntl.flock(sender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return _flush(path, legacy_db, config_path, timeout, client)
    except Exception as exc:
        LOG.warning('Preference notification still pending: %s', type(exc).__name__)
        return False


def _flush(path, legacy_db, config_path, timeout, client):
    deadline = time.monotonic() + timeout
    target, daily_log = destination(config_path)
    token = os.environ.get('CORTEX_TASK_TOKEN') if client is None else None

    def confirm(key, target, message):
        nonlocal token, client
        client = client or _client(config_path, token=token)
        try:
            return _confirm(client, deadline, key, target, message)
        except RuntimeError as exc:
            if not token or not any(f'HTTP {code}:' in str(exc) for code in (401, 403, 410)):
                raise
            token = None
            client = _client(config_path)
            return _confirm(client, deadline, key, target, message)

    while True:
        with config_lock(path):
            state = _state(path)
            pending = state.get('pending', {})
            if not pending:
                return True
            revision = min(pending, key=int)
            card = pending[revision]
            day = card['day']
            threads = (state.get('daily_logs', {}).get(target['channel'], {})
                       if daily_log else state.get('threads', {}))
            thread = threads.get(day)
        if not thread:
            thread = None if daily_log else _legacy_thread(day, legacy_db)
            if not thread:
                key = f'preference-log-root:{day}' if daily_log else f'learning-feed-root:{day}'
                title = f'偏好变更日志 ({day})' if daily_log else f'{day} · 偏好变更'
                receipt = confirm(key, target,
                                  f'**{title}**\n\n当天生效的偏好变更会追加到本线程（北京时间）。')
                thread = ServiceClient.message_id(receipt)
                if not thread:
                    raise ValueError('learning-feed root has no Slack coordinate')
            with config_lock(path):
                state = _state(path)
                threads = (state.setdefault('daily_logs', {}).setdefault(target['channel'], {})
                           if daily_log else state.setdefault('threads', {}))
                threads[day] = thread
                atomic_write_json(path, state, mode=0o600)
        confirm(f'pref-change:rev{revision}', {**target, 'thread': thread}, card['text'])
        with config_lock(path):
            state = _state(path)
            state['pending'].pop(revision, None)
            state['last_notified_revision'] = max(int(revision), state.get('last_notified_revision', 0))
            # Only today and days with queued cards can still receive a write.
            keep = {datetime.now(ZONE).date().isoformat(), day,
                    *(value['day'] for value in state['pending'].values())}
            threads = state.get('daily_logs', {}).get(target['channel'], {}) if daily_log else state.get('threads', {})
            for expired in threads.keys() - keep:
                del threads[expired]
            atomic_write_json(path, state, mode=0o600)


def committed_change(pref_path, before, after):
    """Publish a multi-ledger operation only after its work has completed."""
    if not enabled(pref_path) or before['revision'] == after['revision']:
        return
    try:
        enqueue_change(before, after)
        notify_pending()
    except Exception as exc:
        LOG.warning('Could not record preference notification: %s', type(exc).__name__)
