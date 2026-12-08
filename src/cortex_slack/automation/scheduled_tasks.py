"""Owner-configured daily storage work, admitted to the existing session queue.

No C2C impersonation, recovering Ledger, extra task database, or Slack sender.
"""
from cortex.paths import setting as host_setting

import sys as _entry_sys
from pathlib import Path as _EntryPath
if __name__=='__main__' and not __package__:
    _entry_sys.path.insert(0,str(_EntryPath(__file__).resolve().parents[2]))
    from cortex.runtime.cli_entry import run
    run('cortex_slack.automation.scheduled_tasks')
import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from zoneinfo import ZoneInfo

from cortex import paths
from cortex.atomic_config import write_json
from cortex.config_guard import check_file, config_lock, require_service_user
from cortex_slack.ops.incident_config_guard import configuration_health
from cortex_slack.runtime_paths import RUNTIME_ROOT
from cortex_slack.state import SCHEDULE_EVENT_PREFIX as PREFIX

VERSION = '2026-10-29-storage-schedule-v1'
IMPLEMENTATION_VERSION = '2026-11-15-storage-schedule-v5-allocation-proof'
SENDER = 'slack-schedule-service'
SERVICE = 'storage-governance-scheduler'
MARKER = host_setting('CORTEX_SCHEDULE_MARKER', '# cortex-storage-governance-v1')
FIELDS = ('conversation', 'channel', 'reply_thread', 'sender', 'body', 'message_ts')
# Deployments can keep the heartbeat and lock outside the monitored data volume.
STATE = Path(paths.setting('CORTEX_GOVERNANCE_STATE_DIR',
                           paths.resolve_state_dir() / 'storage-governance'))
# Existing authoritative round records, not a new completion ledger.
GOVERNANCE_RECORDS = Path(paths.setting('CORTEX_GOVERNANCE_RECORDS',
                                        paths.resolve_state_dir() / 'storage-governance/records'))


def readonly(runtime):
    from cortex_slack.state import connect
    return connect(Path(runtime)/'state.sqlite3')


def validate(job, cfg):
    if (job.get('version') != VERSION or job.get('id') != 'storage-governance'
            or (job.get('team'), job.get('owner')) != (cfg['team_id'], cfg['owner_user_id'])
            or type(job.get('enabled')) is not bool):
        raise ValueError('scheduled owner, identity or version mismatch')
    if not re.fullmatch(r'[CG][A-Z0-9]+', job['channel']) or not re.fullmatch(r'\d+\.\d+', job['thread']):
        raise ValueError('scheduled destination must be an explicit thread')
    datetime.strptime(job['time'], '%H:%M'); datetime.strptime(job['start_day'], '%Y-%m-%d')
    ZoneInfo(job['timezone'])
    if not job['body'].strip() or not job['owner_source'].startswith(job['team'] + ':'):
        raise ValueError('schedule body and owner source required')
    return job


def settings(runtime=RUNTIME_ROOT):
    path = Path(runtime) / 'scheduled-tasks/settings.json'
    if not path.exists(): return None
    check_file(path, require_service_user(path.parent))
    cfg = json.loads((Path(runtime) / 'config.json').read_text())
    return validate(json.loads(path.read_text()), cfg)


def verify_source(job, db):
    table = _task_view(db, 'task_sources')
    row = db.execute(f'select channel,message_ts,sender from {table} where event_id=?', (job['source_event_id'],)).fetchone()
    if not row or (row['sender'] != job['owner'] or
            ':'.join((job['team'], row['channel'], row['message_ts'])) != job['owner_source']):
        raise ValueError('original owner authorization source not verified')


def _read_view(db, name, fallback):
    # Original-only deployments use their existing tables.
    return name if db.execute('select 1 from sqlite_temp_master where type=? and name=?',
                              ('view', name)).fetchone() else fallback


def _task_view(db, name='scheduled_task_projection'):
    return _read_view(db, name, 'tasks')


def _anchor_view(db):
    return _read_view(db, 'scheduled_anchor_projection', 'history_anchors')


def slot(job, now):
    local = datetime.fromtimestamp(now, ZoneInfo(job['timezone']))
    h, m = map(int, job['time'].split(':'))
    due = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if local < due: due -= timedelta(days=1)
    return due


def event(job, day):
    return PREFIX + job['id'] + ':' + day


def identity(job, day):
    body = ('Owner已配置的每日存储治理任务；这是定时器唤醒，不是新的owner消息或C2C。\n'
            f"原始授权：{job['owner_source']}；每日时隙：{day} {job['time']} {job['timezone']}。\n"
            '仅继承仍适用的原始授权和本轮最新profile；不扩大服务、删除或发布权限。\n'
            '漏过的旧时隙不重做历史回收；按当前真实对象核查并报告覆盖缺口。\n\n' + job['body'])
    return (f"{job['team']}:{job['channel']}:{job['thread']}", job['channel'], job['thread'], SENDER, body, '')


def bind_task(task, cfg, runtime=RUNTIME_ROOT):
    task = dict(task); task.pop('_scheduled_system_input', None)
    if not task['event_id'].startswith(PREFIX):
        if task['sender'] == SENDER: raise ValueError('unverified scheduled sender')
        return task
    job = settings(runtime)
    if not job or not job['enabled']: raise ValueError('schedule disabled or absent')
    validate(job, cfg)
    day = task['event_id'].removeprefix(PREFIX + job['id'] + ':')
    datetime.strptime(day, '%Y-%m-%d')
    if task['event_id'] != event(job, day) or day < job['start_day']:
        raise ValueError('scheduled slot mismatch')
    with closing(readonly(runtime)) as db:
        verify_source(job, db)
        row = db.execute(f'select * from {_task_view(db)} where event_id=?', (task['event_id'],)).fetchone()
    expected = identity(job, day)
    if (not row or tuple(row[k] for k in FIELDS) != expected or tuple(task[k] for k in FIELDS) != expected
            or day > slot(job, row['created']).date().isoformat()):
        raise ValueError('scheduled task identity not verified')
    return {**task, '_scheduled_system_input': True}


def latest(db, job):
    metadata = _task_view(db, 'scheduled_task_metadata')
    row = db.execute(f'select event_id,status,created from {metadata} where event_id like ? order by created desc limit 1',
                     (PREFIX + job['id'] + ':%',)).fetchone()
    if not row: return None
    result = dict(row)
    anchor = db.execute(f'select reply_ts,confirmed_at from {_anchor_view(db)} where event_id=?',
                        (row['event_id'],)).fetchone()
    result['final_delivery'] = dict(anchor) if anchor else None
    result['reclaim_outcome'] = 'inspect_actual_report_and_artifacts'
    return result


def object_allocation_proof(totals, ledger):
    """Reconcile the existing batch measurements, including retained objects.

    Gross exited allocation need not equal the measured object delta: aliases
    or cache shells can remain. Batch before/after measurements include those
    costs and any unchanged shared source. Archive allocation is charged once,
    separately, as in the existing governance ledger.
    """
    gross, archive, net = totals
    batches = ledger.get('batches')
    if not isinstance(batches, list) or not batches:
        raise ValueError('business_ledger_mismatch')
    before = after = 0
    for batch in batches:
        values = [batch['allocated_before'], batch['allocated_after']]
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError('business_accounting_invalid')
        before += values[0]
        after += values[1]
    retained = gross - archive - net
    if before - after - archive != net or not 0 <= retained <= after:
        raise ValueError('business_accounting_invalid')
    return {'allocated_before': before, 'allocated_after': after,
            'retained_or_replacement_allocated': retained}


def business_proof(row, day, records=None):
    """Cross-check existing governance accounting with the delivered report.

    This checks the requested result, not prose length, keywords or a positive
    reclaim threshold. Zero-reclaim rounds use the same evidence, without a
    positive-batch requirement. Deletion safety remains evidenced by the audit.
    """
    root = Path(records) if records is not None else GOVERNANCE_RECORDS
    suffix = day.replace('-', '')
    record_path = root / f'scheduled-round-{suffix}.json'
    proof = {'verified': False, 'event_id': row['event_id'], 'record': str(record_path)}
    try:
        record = json.loads(record_path.read_text())
        if record.get('event_id') != row['event_id']:
            raise ValueError('business_record_identity_mismatch')
        reclaim = record['reclaim']
        names = ('gross_allocated_released', 'archive_allocated', 'net_object_released')
        totals = [reclaim[key] for key in names]
        if any(type(value) is not int for value in totals) or any(value < 0 for value in totals[:2]):
            raise ValueError('business_accounting_invalid')
        gross, archive, net = totals
        if not (record.get('disk') or record.get('status')):
            raise ValueError('business_accounting_invalid')
        allocation = None  # A zero-reclaim round need not invent a batch ledger.
        if any(totals):
            ledger = json.loads((root / f'reclaim-batches-{suffix}.json').read_text())
            if any(type(ledger[key]) is not int or ledger[key] != reclaim[key] for key in names):
                raise ValueError('business_ledger_mismatch')
            allocation = object_allocation_proof(totals, ledger)
        accounting = record.get('accounting')
        if accounting is not None:
            # New producers correctly report bounds when a pre-round document
            # baseline was not measured. Normalize that evidence, not demand a
            # fictitious exact value or one historical JSON layout.
            material = accounting['new_data_material_allocated']
            growth = accounting['taskbook_actual_growth']
            growth_upper = accounting['taskbook_growth_upper_bound']
            directory_upper = accounting.get('data_directory_growth_upper_bound', 0)
            lower = accounting['data_net_release_lower_bound']
            upper = accounting['data_net_release_upper_bound']
            amounts = [material, growth_upper, directory_upper, lower, upper]
            if (any(type(value) is not int for value in amounts)
                    or material < 0 or growth_upper < 0 or directory_upper < 0
                    or (growth is not None and (type(growth) is not int or not 0 <= growth <= growth_upper))
                    or lower != net - material - growth_upper - directory_upper
                    or upper != net - material - (growth if growth is not None else 0)):
                raise ValueError('business_material_accounting_invalid')
        else:
            overhead, lower = record['artifact_allocated'], record['net_disk_release']
            upper = lower
            if (type(overhead) is not int or overhead < 0 or type(lower) is not int
                    or net - overhead != lower):
                raise ValueError('business_material_accounting_invalid')
        # The owner requires byte accounting in the Slack body. Check actual
        # amounts, allowing commas/underscores, instead of guessing progress by
        # Chinese keywords or imposing an arbitrary report-size threshold.
        numbers = {int(part.replace(',', '').replace('_', '')) for part in
                   re.findall(r'(?<![\d.,_])[+-]?(?:\d{1,3}(?:[,_]\d{3})+|\d+)(?![\d.,_])',
                              row['result'].replace('\u2212', '-'))}
        if not set([*totals, lower]) <= numbers:
            raise ValueError('business_report_accounting_missing')
        proof.update(verified=True, totals=dict(zip(names, totals)),
                     object_allocation=allocation,
                     data_net_release_bounds={'lower': lower, 'upper': upper})
    except FileNotFoundError:
        proof['reason'] = 'business_record_or_ledger_missing'
    except OSError as exc:
        proof.update(reason='business_record_unreadable', error_type=type(exc).__name__)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        proof['reason'] = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('business_') else 'business_record_invalid'
    return proof


def delivery_proof(db, job, now, *, records=None, event_id=None, _source_verified=False):
    """Recheck a real completed scheduled run and its complete final receipt.

    The timestamp is the actual delivery confirmation, not this read. A later
    fault must not be cleared by rereading an older successful run. This checks
    scheduling/execution/report delivery plus existing business accounting, not
    the safety of individual reclaims. Transport and business evidence differ.
    """
    # Select from metadata first: loading every past report on every minute
    # tick grows with retention. Only the chosen identity needs its body/receipt.
    prefix = PREFIX + job['id'] + ':%'
    predicate, args = ('event_id like ?', (prefix,)) if event_id is None else (
        'event_id=? and event_id like ?', (event_id, prefix))
    metadata = _task_view(db, 'scheduled_task_metadata')
    chosen = db.execute(f"select event_id from {metadata} where status='completed' and " + predicate
                        + ' order by created desc limit 1', args).fetchone()
    if not chosen:
        return {'verified': False, 'reason': 'completed_delivery_not_observed'}
    row = db.execute(f"select * from {_task_view(db)} where event_id=? and status='completed' order by created desc limit 1",
                     (chosen[0],)).fetchone()
    if not row:
        return {'verified': False, 'reason': 'completed_delivery_not_observed'}
    anchor = db.execute(f'select reply_ts,confirmed_at from {_anchor_view(db)} where event_id=?',
                        (row['event_id'],)).fetchone()
    row = dict(row) | (dict(anchor) if anchor else {'reply_ts':None, 'confirmed_at':None})
    day = row['event_id'].removeprefix(PREFIX + job['id'] + ':')
    try:
        datetime.strptime(day, '%Y-%m-%d')
        valid = (row['event_id'] == event(job, day) and day >= job['start_day']
                 and day == slot(job, row['created']).date().isoformat()
                 and tuple(row[k] for k in FIELDS) == identity(job, day)
                 and isinstance(row['result'], str) and bool(row['result'].strip())
                 and isinstance(row['reply_ts'], str) and bool(re.fullmatch(r'\d+\.\d+', row['reply_ts']))
                 and type(row['confirmed_at']) in (int, float) and math.isfinite(row['confirmed_at'])
                 and row['created'] <= row['confirmed_at'] <= now + 60)
    except (ValueError, TypeError, OverflowError):
        valid = False
    if not valid:
        return {'verified': False, 'reason': 'completed_delivery_identity_invalid'}
    if not _source_verified:
        verify_source(job, db)
    business = business_proof(row, day, records)
    return {**business, 'delivery_verified': True,
            'event_id': row['event_id'], 'created_at': row['created'],
            'reply_ts': row['reply_ts'], 'evidence_at': row['confirmed_at'],
            'result_characters': len(row['result'])}


def _admission_gate(db, ident, expected):
    table = _task_view(db)
    old = db.execute(f'SELECT * FROM {table} WHERE event_id=?', (ident,)).fetchone()
    if old is None and table != 'tasks':
        # An unusual historical input can be outside the indexed namespace.
        # Check the complete projection before admitting a new slot.
        old = db.execute('SELECT * FROM tasks WHERE event_id=?', (ident,)).fetchone()
    if old:
        if tuple(old[k] for k in FIELDS) != expected:
            raise ValueError('scheduled existing identity mismatch')
        return {'admission':'already_submitted'}
    busy = db.execute("SELECT event_id FROM tasks WHERE conversation=? AND status IN ('queued','running','ready','waiting') LIMIT 1",
                      (expected[0],)).fetchone()
    return {'admission':'waiting_for_active_thread', 'active_event':busy[0]} if busy else None


def admit(job, runtime, now, reader=None):
    from cortex_slack.state import writer
    due = slot(job, now); day = due.date().isoformat(); ident = event(job, day)
    with ExitStack() as stack:
        ledger = None
        if reader is None:
            # Preserve standalone admission's ability to initialize Core.
            ledger = writer(runtime)
            reader = (stack.enter_context(closing(ledger)).db if ledger is not None
                      else stack.enter_context(closing(readonly(runtime))))
        db = reader
        verify_source(job, db)
        result = {'slot': day, 'due_at': due.timestamp(), 'next_at': (due + timedelta(days=1)).isoformat(),
                  'latest_job': latest(db, job)}
        if not job['enabled'] or day < job['start_day']:
            return result | {'admission': 'not_due'}
        expected = identity(job, day)
        if status := _admission_gate(db, ident, expected):
            return result | status

        # On the minute path, only a potentially new slot needs a writer or
        # the routing table. Recheck under the existing admission transaction.
        if ledger is None and (ledger := writer(runtime)) is not None:
            stack.enter_context(closing(ledger))
        if ledger is not None:
            db = ledger.db
            with ledger.core.tx():
                verify_source(job, db)
                if status := _admission_gate(db, ident, expected):
                    return result | status
                ledger.admit_task(
                    dict(zip(FIELDS, expected)) | {'event_id': ident, 'created': now, 'origin': 'scheduled',
                                                  'scheduled_for': due.timestamp()},
                    execution_key=PREFIX + job['id'],
                    reset_idle_context=True,
                )
                ledger.audit('schedule.task_queued', {'event_id': ident, 'source': job['owner_source'],
                                                     'slot': day, 'version': VERSION})
                return result | {'admission': 'queued', 'event_id': ident}

        db = stack.enter_context(closing(sqlite3.connect(Path(runtime) / 'state.sqlite3', timeout=10)))
        db.row_factory = sqlite3.Row
        db.execute('begin immediate')
        verify_source(job, db)
        if status := _admission_gate(db, ident, expected):
            return result | status
        from cortex_slack.history.store import record_ingress
        db.execute('''insert into tasks(event_id,conversation,channel,reply_thread,sender,body,status,created,result,error,message_ts)
                      values(?,?,?,?,?,?,'queued',?,null,null,?)''', (ident, *expected[:5], now, expected[5]))
        record_ingress(db, ident, expected[4], 'thread', job['thread'])
        db.execute('insert into audit(at,kind,payload) values(?,?,?)', (now, 'schedule.task_queued',
            json.dumps({'event_id': ident, 'source': job['owner_source'], 'slot': day, 'version': VERSION})))
        db.commit()
        return result | {'admission': 'queued', 'event_id': ident, 'latest_job': latest(db, job)}


def tick(runtime=RUNTIME_ROOT, state=STATE, now=None, cron=False):
    now = time.time() if now is None else now
    state = Path(state); state.mkdir(parents=True, exist_ok=True, mode=0o700)
    require_service_user(state)
    health_path = state / 'health.json'
    with config_lock(state / 'tick.json'):
        previous = json.loads(health_path.read_text()) if health_path.exists() else {}
        started = time.monotonic()
        attempt = {'started_at': now, 'stage': 'configuration_check',
                   'pid': os.getpid(), 'ppid': os.getppid()}
        # Keep the last completed heartbeat while work is in progress. A killed
        # tick leaves its stage visible without manufacturing fresh readiness.
        write_json(health_path, {**previous, 'version': IMPLEMENTATION_VERSION, 'attempt': attempt,
            'heartbeat': previous.get('heartbeat', 0),
            'scheduler_ready': previous.get('scheduler_ready', False),
            'execution_delivery_ready': previous.get('execution_delivery_ready', False)})
        health = {'version': IMPLEMENTATION_VERSION, 'heartbeat': now, 'scheduler_ready': False, 'execution_delivery_ready': False,
                  'cron_tick': now if cron else previous.get('cron_tick'), 'pid': os.getpid(), 'ppid': os.getppid(),
                  'business_success': 'not_inferred_from_task_status', 'last_error': None,
                  'attempt': attempt, 'timings': {},
                  'functional': {'verified': False, 'reason': 'current_tick_not_verified'}}
        job = None
        cfg = {}
        try:
            job = settings(runtime)
            if job is None: raise ValueError('schedule not configured')
            cfg = json.loads((Path(runtime) / 'config.json').read_text())
            configuration_health(cfg, Path(runtime))
            health['timings']['configuration_seconds'] = time.monotonic() - started
            attempt['stage'] = 'queue_admission'
            write_json(health_path, {**previous, 'version': IMPLEMENTATION_VERSION, 'attempt': attempt,
                'heartbeat': previous.get('heartbeat', 0),
                'scheduler_ready': previous.get('scheduler_ready', False),
                'execution_delivery_ready': previous.get('execution_delivery_ready', False),
                'timings': health['timings']})
            admission_started = time.monotonic()
            with closing(readonly(runtime)) as db:
                health.update(admit(job, runtime, now, db)); health['scheduler_ready'] = True
                health['timings']['admission_seconds'] = time.monotonic() - admission_started
                last = health['latest_job']
                if last and last['status'] in ('failed', 'interrupted'):
                    health['last_error'] = 'scheduled_execution_failed'
                elif last and last['status'] == 'completed' and not last['final_delivery']:
                    health['last_error'] = 'scheduled_delivery_unverified'
                else:
                    health['execution_delivery_ready'] = True
                    proof_started = time.monotonic()
                    # Admission already verified the same job's owner source
                    # in this tick. Standalone proof reads still verify it.
                    health['functional'] = delivery_proof(db, job, now, _source_verified=True)
                    health['timings']['delivery_proof_seconds'] = time.monotonic() - proof_started
            if health['last_error'] is None:
                proof = health['functional']
                if last and last['status'] in ('queued', 'running', 'ready', 'waiting'):
                    # Preserve the previous outcome without turning a normal
                    # in-flight audit into an outage or claiming business success.
                    health['functional'] = {'verified': False, 'ready': True,
                        'state': 'in_progress', 'event_id': last['event_id'], 'previous': proof}
                elif last and last['status'] == 'completed':
                    proof['ready'] = proof['verified']
                    proof['state'] = 'complete' if proof['verified'] else 'incomplete'
                    if not proof['verified']:
                        health['last_error'] = 'scheduled_business_incomplete'
                else:
                    proof.update(ready=True, state='waiting_first_result')
        except Exception as exc:
            health.update(last_error='scheduled_trigger_failed', error_type=type(exc).__name__,
                          failed_stage=attempt['stage'])
        pending = previous.get('pending_incident')
        fault = previous.get('fault')
        if health['last_error'] and job:
            if not fault or fault['error'] != health['last_error']:
                pending = {'name': SERVICE, 'source': job['owner_source'],
                    'observation': (health.get('latest_job') or {}).get('event_id') or 'schedule-trigger:' + str(int(now)),
                    'error': health['last_error'], 'observed_at': now, 'stage': 'schedule',
                    'component_version': IMPLEMENTATION_VERSION, 'outcome': 'failed', 'impact': 'delayed'}
                fault = {'error': health['last_error'], 'observation': pending['observation'], 'since': now}
        elif not pending:
            fault = None
        health['fault'] = fault
        health['pending_incident'] = pending
        if pending:
            attempt['stage'] = 'incident_intake'
            # Persist before attempting the common intake; a failed report is retried, not forgotten.
            write_json(health_path, health)
            try:
                from cortex_slack.incident_hooks import callback
                report_service = callback(cfg, 'report')
                if report_service:
                    report_service(**pending)
                    health['pending_incident'] = None
            except Exception as exc:
                health['incident_intake_error'] = type(exc).__name__
        attempt.update(stage='completed', elapsed_seconds=time.monotonic() - started)
        health['completed_at'] = now + attempt['elapsed_seconds']
        write_json(health_path, health)
        return health


def configure(file, runtime=RUNTIME_ROOT):
    runtime = Path(runtime); require_service_user(runtime)
    cfg = json.loads((runtime / 'config.json').read_text()); configuration_health(cfg, runtime)
    job = validate(json.loads(Path(file).read_text()), cfg)
    with closing(readonly(runtime)) as db: verify_source(job, db)
    root = runtime / 'scheduled-tasks'; root.mkdir(mode=0o700, exist_ok=True)
    with config_lock(root / 'settings.json'): write_json(root / 'settings.json', job)
    if settings(runtime) != job: raise ValueError('schedule configuration readback mismatch')
    return job


def install_cron(script):
    require_service_user(Path(script).parent)
    import shlex
    line = ('* * * * * PYTHONDONTWRITEBYTECODE=1 /usr/bin/timeout --kill-after=5s 50s ' +
            shlex.quote(paths.resolve_python_executable()) + ' ' + shlex.quote(str(Path(script).resolve())) +
            ' tick --cron >/dev/null 2>&1 ' + MARKER)
    with config_lock(RUNTIME_ROOT / 'scheduled-tasks/cron.json'):
        old = subprocess.run(['crontab', '-l'], capture_output=True, text=True, timeout=10)
        if old.returncode not in (0, 1): raise RuntimeError('crontab unavailable')
        lines = [x for x in old.stdout.splitlines() if MARKER not in x]
        text = '\n'.join(lines + [line]) + '\n'
        subprocess.run(['crontab', '-'], input=text, text=True, check=True, timeout=10)
        actual = subprocess.run(['crontab', '-l'], capture_output=True, text=True, check=True, timeout=10).stdout
        if actual != text: raise RuntimeError('cron readback mismatch')
    return {'installed': line, 'other_entries_preserved': True}


def main():
    p = argparse.ArgumentParser(description=__doc__); sub = p.add_subparsers(dest='command', required=True)
    q = sub.add_parser('configure'); q.add_argument('--file', required=True)
    q = sub.add_parser('tick'); q.add_argument('--cron', action='store_true')
    q = sub.add_parser('install-cron'); q.add_argument('--script', required=True)
    q = sub.add_parser('proof', help='readonly transport/business check; never admits or replays a task')
    q.add_argument('--event-id'); q.add_argument('--records', type=Path)
    sub.add_parser('status')
    a = p.parse_args()
    if a.command == 'configure': result = configure(a.file)
    elif a.command == 'tick': result = tick(cron=a.cron)
    elif a.command == 'install-cron': result = install_cron(a.script)
    elif a.command == 'proof':
        with closing(readonly(RUNTIME_ROOT)) as db:
            result = delivery_proof(db, settings(), time.time(), records=a.records, event_id=a.event_id)
    else: result = json.loads((STATE / 'health.json').read_text())
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__': main()
