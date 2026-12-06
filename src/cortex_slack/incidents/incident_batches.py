"""Count-based escalation using references to the existing incident journal."""
import hashlib
import json
import time
import uuid

THRESHOLD = 5
WINDOW_SECONDS = 600
UPDATE_SECONDS = 300


def install(db):
    db.executescript('''
        create table if not exists incident_batches(
          case_id text primary key, team text not null, group_key text not null,
          notified_at real not null, signature text not null, revision integer not null);
        create table if not exists incident_batch_members(
          event_id text primary key, batch_id text not null);
        create index if not exists incident_batch_members_batch on incident_batch_members(batch_id);
    ''')


def members(db, case_id):
    return db.execute('''select e.*,s.case_id,c.root_ts from incident_batch_members m
        join events e on e.id=m.event_id join sources s on s.event=e.id
        join cases c on c.id=s.case_id where m.batch_id=? order by e.created,e.id''', (case_id,)).fetchall()


def summary(db, case_id):
    rows = members(db, case_id)
    components = set()
    total = unresolved = pending = 0
    for row in rows:
        p = json.loads(row['payload'])
        count = p.get('occurrences', 1)
        components.add(p.get('component', 'slack-audio'))
        total += count
        if row['state'] != 'recovered':
            pending += 1
            unresolved += count
    return {'episodes': len(rows), 'failures': total, 'unresolved_episodes': pending,
            'unresolved_failures': unresolved, 'components': sorted(components)}


def describe(store, case_id, policy):
    batch = store.db.execute('select * from incident_batches where case_id=?', (case_id,)).fetchone()
    stats = summary(store.db, case_id)
    rows = members(store.db, case_id)
    links = []
    for row in rows[:8]:
        p = json.loads(row['payload'])
        url = (f"https://app.slack.com/archives/{policy['channel']}/p{row['root_ts'].replace('.', '')}"
               if row['root_ts'] else
               f"https://app.slack.com/archives/{p['channel']}/p{p['message_ts'].replace('.', '')}")
        links.append(f"- [{p.get('component', 'slack-audio')}]({url})：{row['state']}，"
                     f"{p.get('occurrences', 1)}次；记录 `{row['id']}`；"
                     f"具体问题：{json.dumps(p.get('diagnostic', {}), ensure_ascii=False)}")
    return (f"故障组 `{batch['group_key']}`：{stats['failures']}次已确认失败，"
            f"{stats['episodes']}个独立episode，{len(stats['components'])}个组件；"
            f"仍未恢复{stats['unresolved_failures']}次／{stats['unresolved_episodes']}个episode。\n\n"
            '这是数量关联，不代表已证明共同根因。成员保留原事故和恢复条件；'
            '没有新告警、低模型或其他认证域成功均不是全部恢复证据。\n\n' + '\n'.join(links) +
            f"\n来源预览{min(8, len(rows))}/{len(rows)}；完整成员在原journal的"
            f"incident_batch_members（batch_id={case_id}）关联events/sources/cases中，"
            '使用SQLite mode=ro查询，不初始化生产Ledger。')


def tick(store, cfg, policy, now=None):
    """One serialized transition; crashes cannot detach members from their root."""
    now = time.time() if now is None else now
    db = store.db
    with db:
        if not db.in_transaction:db.execute('begin immediate')
        rows = db.execute('''select e.*,s.case_id,m.batch_id from events e
            join sources s on s.event=e.id left join incident_batch_members m on m.event_id=e.id
            where coalesce(json_extract(e.payload,'$.component'),'')<>'infra-batch' ''').fetchall()
        groups = {}
        for row in rows:
            p = json.loads(row['payload'])
            if p['team'] != cfg['team_id']:
                continue
            group = p.get('incident_group') or p.get('component', 'slack-audio')
            groups.setdefault(group, []).append(row)
        # A retracted child recovery reopens the same aggregate; old receipts stay.
        for batch in db.execute('select b.*,c.state from incident_batches b join cases c on c.id=b.case_id').fetchall():
            if batch['state'] == 'recovered' and summary(db, batch['case_id'])['unresolved_episodes']:
                db.execute("update cases set state='open',updated=? where id=?", (now, batch['case_id']))
                db.execute("update events set state='reported' where id=?", ('batch:'+batch['case_id'],))
                revision = batch['revision'] + 1
                db.execute('update incident_batches set revision=? where case_id=?', (revision, batch['case_id']))
                store.enqueue(f"batch-reopened:{batch['case_id']}:{revision}", batch['case_id'],
                              policy['channel'], 'correction', '成员恢复证据被撤回，批量事故重新打开。')
        for group, candidates in groups.items():
            batch = db.execute('''select b.* from incident_batches b join cases c on c.id=b.case_id
                where b.team=? and b.group_key=? and c.state='open' order by c.created limit 1''',
                (cfg['team_id'], group)).fetchone()
            fresh = [r for r in candidates if not r['batch_id'] and
                     (r['state'] != 'recovered' or json.loads(r['payload']).get('observed_at',r['created']) >= now-WINDOW_SECONDS)]
            backlog = sum(json.loads(r['payload']).get('occurrences', 1) for r in fresh if r['state'] != 'recovered')
            burst = sum(now-WINDOW_SECONDS <= json.loads(r['payload']).get('observed_at',r['created']) <= now for r in fresh)
            if not batch and max(backlog, burst) < THRESHOLD:
                continue
            if not batch:
                case_id = uuid.uuid4().hex
                fingerprint = hashlib.sha256(json.dumps([cfg['team_id'], 'batch', group]).encode()).hexdigest()
                db.execute("insert into cases values(?,?,'open',null,?,?)", (case_id, fingerprint, now, now))
                team, channel, ts = policy['source'].split(':')
                payload = {'component': 'infra-batch', 'team': team, 'channel': channel,
                           'message_ts': ts, 'source_event': 'batch:'+case_id, 'observed_at': now,
                           'incident_group': group, 'outcome': 'degraded',
                           'diagnostic': {'stage': 'aggregation', 'error': 'failure_accumulation'}}
                db.execute("insert into events(id,payload,state,checks,due,created,checks_count) values(?,?,'reported','{}',?,?,3)",
                           ('batch:'+case_id, json.dumps(payload), now, now))
                db.execute('insert into sources values(?,?)', ('batch:'+case_id, case_id))
                db.execute('insert into incident_batches values(?,?,?,?,?,0)', (case_id, team, group, now, ''))
            else:
                case_id = batch['case_id']
            for row in fresh:
                db.execute('insert or ignore into incident_batch_members values(?,?)', (row['id'], case_id))
            stats = summary(db, case_id)
            signature = json.dumps(stats, sort_keys=True)
            if not batch:
                store.enqueue('root:'+case_id, case_id, policy['channel'], 'root',
                              f"批量事故：自动统一调查（阈值{THRESHOLD}）\n\n" + describe(store, case_id, policy))
                db.execute('update incident_batches set signature=? where case_id=?', (signature, case_id))
            elif signature != batch['signature'] and now-batch['notified_at'] >= UPDATE_SECONDS:
                revision = batch['revision']+1
                store.enqueue(f'batch-update:{case_id}:{revision}', case_id, policy['channel'], 'source',
                              '批量事故进展\n\n' + describe(store, case_id, policy))
                db.execute('update incident_batches set signature=?,notified_at=?,revision=? where case_id=?',
                           (signature, now, revision, case_id))
            if not stats['unresolved_episodes']:
                db.execute("update cases set state='recovered',updated=? where id=?", (now, case_id))
                db.execute("update events set state='recovered',checks=? where id=?",
                           (json.dumps({'recovered': True, 'all_members_verified': True, 'checked_at': now}), 'batch:'+case_id))
                revision = (batch['revision'] if batch else 0)+1
                store.enqueue(f'batch-recovery:{case_id}:{revision}', case_id, policy['channel'], 'recovery',
                              '批量事故全部成员已按原功能恢复条件核验。\n\n' + describe(store, case_id, policy))
                db.execute('update incident_batches set revision=? where case_id=?', (revision, case_id))
        db.execute("insert or replace into meta values('batch_checked_at',?)", (str(now),))


def parent(db, case_id):
    row = db.execute('''select m.batch_id from sources s join incident_batch_members m on m.event_id=s.event
        where s.case_id=? limit 1''', (case_id,)).fetchone()
    return row[0] if row else None


def health(db):
    if not db.execute("select 1 from sqlite_master where name='incident_batches'").fetchone():
        return {'available': False}
    at = db.execute("select value from meta where name='batch_checked_at'").fetchone()
    batches = []
    for row in db.execute('''select b.case_id,b.group_key,c.state,c.root_ts from incident_batches b
        join cases c on c.id=b.case_id order by c.created desc''').fetchall():
        batches.append({**dict(row), **summary(db, row['case_id'])})
    return {'available': True, 'threshold': THRESHOLD, 'window_seconds': WINDOW_SECONDS,
            'update_seconds': UPDATE_SECONDS, 'checked_at': float(at[0]) if at else None, 'batches': batches}
