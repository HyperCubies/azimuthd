"""Bounded parallel map + single SQLite writer; atomic derived-index publication."""
from contextlib import contextmanager
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
import copy
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import time

from . import cli_projector as projector

INPUT_REVISION = 1


@contextmanager
def lock(path,exclusive=True,*,nonblocking=False):
    path=Path(path);path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with path.open('a') as f:
        os.chmod(path,0o600)
        fcntl.flock(f,(fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (fcntl.LOCK_NB if nonblocking else 0))
        try:yield
        finally:fcntl.flock(f,fcntl.LOCK_UN)


@contextmanager
def lease(path,write=False,*,nonblocking=False):
    """Readers remain independent of a rebuild; only publication is exclusive."""
    if write:
        with lock(str(path)+'.writer.lock',nonblocking=nonblocking):
            with lock(str(path)+'.access.lock',False,nonblocking=nonblocking):yield
    else:
        with lock(str(path)+'.access.lock',False,nonblocking=nonblocking):yield


def selected_row(e,p):
    if e.get('orphan_result') and e.get('status')=='ok' and p.preset!='audit-1600':return None
    projected=projector.project(e,p,for_index=True)
    if not projected:return None
    row={k:e.get(k) for k in ('line_no','byte_offset','byte_len','ts','step_index','item_index',
        'call_id','full_offset','full_len','output_offset','output_len','output_step',
        'output_full_offset','output_full_len','status','exit_code','output_bytes','pairing',
        'input_source','actor','is_owner','source_ref')}
    row.update(role=projected['role'],entry_type=e.get('entry_type',e['kind']),tool_name=e.get('tool_name',''),
               sampled=projected['sampled'],text=projected['text'])
    return row


def scan_projected(request):
    started=time.monotonic();p=projector.ProjectionPolicy.from_json(request['policy'])
    meta=request['meta'];metrics=dict(mapped=bool(meta.get('platform')))
    rows=[]
    for e in projector.scan_events(meta['path'],meta['engine'],p,request.get('start',0),request.get('line_no',0),
           request.get('pending'),metrics,request['stat']['st_size']):
        row=selected_row(e,p)
        if row:rows.append(row)
    stat=request['stat'];fullstat=request.get('fullstat')
    result_meta={**meta,'input_revision':INPUT_REVISION,'dev':stat['st_dev'],'ino':stat['st_ino'],'last_size':stat['st_size'],
       'last_mtime_ns':stat['st_mtime_ns'],'indexed_offset':metrics['indexed_offset'],'line_no':metrics['line_no'],
       'updated_at':time.time(),'full_cursor':metrics.get('full_cursor',0),'invalid_lines':metrics.get('invalid_lines',0),
       'session_kind':metrics.get('session_kind',request.get('session_kind','im' if meta.get('platform') else 'unmapped'))}
    for k,field in [('dev','st_dev'),('ino','st_ino'),('size','st_size'),('mtime_ns','st_mtime_ns')]:
        result_meta['full_'+k]=fullstat[field] if fullstat else None
    return dict(meta=result_meta,rows=rows,metrics=metrics,projection_seconds=time.monotonic()-started)


ROW_FIELDS=('file_id','line_no','byte_offset','byte_len','ts','step_index','item_index','entry_type','role','tool_name',
    'call_id','sampled','full_offset','full_len','output_offset','output_len','output_step','output_full_offset',
    'output_full_len','status','exit_code','output_bytes','pairing','input_source','actor','is_owner','source_ref')


def write_result(c,result):
    started=time.monotonic();meta=result['meta'];keys=list(meta)
    old=c.execute('SELECT file_id,invalid_lines FROM indexed_files WHERE path=?',(meta['path'],)).fetchone()
    if old:
        fid=old[0]
        c.execute('UPDATE indexed_files SET '+','.join(k+'=?' for k in keys)+' WHERE file_id=?',tuple(meta.values())+(fid,))
    else:
        fid=c.execute(f"INSERT INTO indexed_files({','.join(keys)}) VALUES({','.join('?' for _ in keys)})",tuple(meta.values())).lastrowid
    added=updated=0
    placeholders=','.join('?' for _ in ROW_FIELDS)
    # One SQL connection owns all DML; workers never open the index.
    if not old:
        start_id=c.execute('SELECT coalesce(max(entry_id),0) FROM trace_entries').fetchone()[0]+1
        entries=[];fts=[]
        for eid,row in enumerate(result['rows'],start_id):
            row['file_id']=fid
            entries.append((eid,)+tuple(row.get(k) for k in ROW_FIELDS));fts.append((eid,row['text']))
        c.executemany(f"INSERT INTO trace_entries(entry_id,{','.join(ROW_FIELDS)}) VALUES(?,{placeholders})",entries)
        c.executemany('INSERT INTO trace_fts(rowid,text) VALUES(?,?)',fts)
        return len(entries),0,time.monotonic()-started
    for row in result['rows']:
        row['file_id']=fid
        prior=c.execute('SELECT entry_id FROM trace_entries WHERE file_id=? AND byte_offset=? AND item_index=?',
                        (fid,row['byte_offset'],row['item_index'])).fetchone()
        values=tuple(row.get(k) for k in ROW_FIELDS)
        if prior:
            eid=prior[0];updated+=1
            c.execute('DELETE FROM trace_fts WHERE rowid=?',(eid,))
            c.execute('UPDATE trace_entries SET '+','.join(k+'=?' for k in ROW_FIELDS)+' WHERE entry_id=?',values+(eid,))
        else:
            eid=c.execute(f"INSERT INTO trace_entries({','.join(ROW_FIELDS)}) VALUES({placeholders})",values).lastrowid;added+=1
        c.execute('INSERT INTO trace_fts(rowid,text) VALUES(?,?)',(eid,row['text']))
    return added,updated,time.monotonic()-started


def file_stat(path):
    s=Path(path).stat()
    return {k:getattr(s,k) for k in ('st_dev','st_ino','st_size','st_mtime_ns')}


def request_for(meta,p,old=None,pending=None):
    stat=file_stat(meta['path']);full=Path(meta['path']).with_name('transcript_full.jsonl')
    fullstat=file_stat(full) if meta['engine']=='agy' and full.exists() else None
    # AGY compact args are serialized previews; use full, step-aligned facts.
    # Rescanning only a changed AGY file also closes ID-less native tool updates.
    start=old['indexed_offset'] if old and meta['engine']=='codex' else 0
    return dict(meta=meta,stat=stat,fullstat=fullstat,policy=p.json(),start=start,
                line_no=old['line_no'] if old and start else 0,pending=pending or {},
                session_kind=old['session_kind'] if old else 'im' if meta.get('platform') else 'unmapped')


def changed(old,req):
    if not old:return True
    stat=req['stat'];fs=req['fullstat']
    return old['last_size']!=stat['st_size'] or old['last_mtime_ns']!=stat['st_mtime_ns'] or \
        old['dev']!=stat['st_dev'] or old['ino']!=stat['st_ino'] or \
        bool(fs and (old['full_ino']!=fs['st_ino'] or old['full_size']!=fs['st_size'] or old['full_mtime_ns']!=fs['st_mtime_ns']))


def replaced(old,req):
    if not old:return False
    s=req['stat'];fs=req['fullstat']
    return req['meta']['engine']=='dsh' and changed(old,req) or old['dev']!=s['st_dev'] or old['ino']!=s['st_ino'] or s['st_size']<old['last_size'] or \
        s['st_size']==old['last_size'] and s['st_mtime_ns']!=old['last_mtime_ns'] or \
        bool(fs and old['full_ino'] is not None and (old['full_ino']!=fs['st_ino'] or fs['st_size']<old['full_size'] or
             fs['st_size']==old['full_size'] and fs['st_mtime_ns']!=old['full_mtime_ns']))


def refresh_inputs(c, store, old, policy):
    """Refresh old input FTS/provenance in place; keep existing entry IDs."""
    if old['input_revision'] >= INPUT_REVISION:
        return
    # Share the normal search-time projection so wrappers never become hits.
    for row in c.execute(store.SELECT+" WHERE f.file_id=? AND e.role='user'", (old['file_id'],)).fetchall():
        event = projector.event_at(row,policy)
        projected = projector.project(event,policy,for_index=True) if event else None
        if not projected:
            c.execute('DELETE FROM trace_entries WHERE entry_id=?',(row['entry_id'],))
            continue
        c.execute('DELETE FROM trace_fts WHERE rowid=?',(row['entry_id'],))
        c.execute('INSERT INTO trace_fts(rowid,text) VALUES(?,?)',(row['entry_id'],projected['text']))
        c.execute('UPDATE trace_entries SET input_source=?,actor=?,is_owner=?,source_ref=?,sampled=? WHERE entry_id=?',
                  (*(event.get(k) for k in ('input_source','actor','is_owner','source_ref')), projected['sampled'], row['entry_id']))
    c.execute('UPDATE indexed_files SET input_revision=? WHERE file_id=?',(INPUT_REVISION,old['file_id']))


def sync_v2(c,a,store):
    started=time.monotonic();p=projector.ProjectionPolicy.from_json(c.execute("SELECT value FROM settings WHERE key='projection_spec'").fetchone()[0])
    report=dict(files=0,changed=0,entries_added=0,entries_updated=0,bytes_read=0,invalid_lines=0,input_refreshed_files=0,
        removed_files=0,rebuilt_files=0,projection_seconds=0.,write_seconds=0.,jobs=1)
    filters=store.scope(a);c.execute('BEGIN IMMEDIATE')
    try:
        report['removed_files']=store.delete_missing(c,filters)
        cached={r['path']:dict(r) for r in c.execute('SELECT * FROM indexed_files')}
        for meta in store.discovered(a,cached):
            if not store.matches(meta,filters):continue
            report['files']+=1;old=cached.get(meta['path'])
            if meta['engine']=='dsh':
                # The newer preferred snapshot supersedes the earlier indexed path.
                report['removed_files']+=c.execute("DELETE FROM indexed_files WHERE engine='dsh' AND conversation_id=? AND path!=?",
                                                   (meta['conversation_id'],meta['path'])).rowcount
            try:req=request_for(meta,p,old)
            except FileNotFoundError:continue
            is_replaced=replaced(old,req) or bool(old and getattr(a,'rebuild',False))
            if is_replaced:
                c.execute('DELETE FROM indexed_files WHERE file_id=?',(old['file_id'],));old=None
                req=request_for(meta,p);report['rebuilt_files']+=1
            if old and old['input_revision']<INPUT_REVISION and (meta['engine']=='codex' or not changed(old,req)):
                refresh_inputs(c,store,old,p);report['input_refreshed_files']+=1
            if old and not changed(old,req):continue
            if old and meta['engine']=='codex':
                for r in c.execute(store.SELECT+" WHERE f.file_id=? AND e.status='running' AND e.call_id!=''",(old['file_id'],)):
                    e=projector.event_at(r,p)
                    if e:req['pending'][e['call_id']]=e
            result=scan_projected(req)
            if old and meta['engine']=='codex':result['meta']['invalid_lines']+=old['invalid_lines']
            if old and old['input_revision']<INPUT_REVISION and meta['engine']=='agy':
                current={(r['byte_offset'],r['item_index']) for r in result['rows'] if r['role']=='user'}
                c.executemany('DELETE FROM trace_entries WHERE entry_id=?',
                    [(r['entry_id'],) for r in c.execute(
                        "SELECT entry_id,byte_offset,item_index FROM trace_entries WHERE file_id=? AND role='user'",
                        (old['file_id'],)) if (r['byte_offset'],r['item_index']) not in current])
            added,updated,write=write_result(c,result)
            report['changed']+=1;report['entries_added']+=added;report['entries_updated']+=updated
            report['bytes_read']+=result['metrics'].get('bytes_read',0);report['invalid_lines']+=result['metrics'].get('invalid_lines',0)
            report['projection_seconds']+=result['projection_seconds'];report['write_seconds']+=write
        c.commit()
    except BaseException:c.rollback();raise
    report['seconds']=round(time.monotonic()-started,6)
    return report


def parallel_results(requests,jobs):
    if jobs==1:
        yield from map(scan_projected,requests);return
    # Bound outstanding per-file IR/projections; no all-corpus RAM accumulation.
    ctx=multiprocessing.get_context('spawn')
    with ProcessPoolExecutor(max_workers=jobs,mp_context=ctx) as pool:
        iterator=iter(requests);pending=set()
        for _ in range(jobs*2):
            req=next(iterator,None)
            if req is not None:pending.add(pool.submit(scan_projected,req))
        while pending:
            done,pending=wait(pending,return_when=FIRST_COMPLETED)
            for future in done:
                yield future.result()
                req=next(iterator,None)
                if req is not None:pending.add(pool.submit(scan_projected,req))


def atomic_rebuild(a,store,p):
    """Build separately, checkpoint/close both generations, then replace once."""
    target=Path(a.db);target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with lock(str(target)+'.rebuild.lock'):
        started=time.monotonic();tmp=target.with_name(target.name+f'.rebuild.{os.getpid()}')
        if tmp.exists():raise ValueError(f'task rebuild file already exists: {tmp}')
        c=None
        try:
            # Rebuild the existing corpus plus newly selected sources; policy is per DB.
            metas={}
            if target.exists() and not a.all:
                with store.ro(target) as old:
                    for r in old.execute('SELECT * FROM indexed_files'):
                        meta={k:r[k] for k in ('path','engine','profile','workspace','channel_id','platform','native_home','conversation_id','session_id','thread_ts') if k in r.keys()}
                        if Path(meta['path']).exists():metas[meta['path']]=meta
            for meta in store.discovered(a):
                if store.matches(meta,store.scope(a)):metas[meta['path']]=meta
            requests=[]
            for meta in metas.values():
                try:requests.append(request_for(meta,p))
                except FileNotFoundError:continue
            # Large files first improves end-of-map utilisation on uneven sessions.
            requests.sort(key=lambda r:r['stat']['st_size'],reverse=True)
            total=sum(r['stat']['st_size'] for r in requests)
            jobs=getattr(a,'jobs',None) or (min(os.cpu_count() or 1,4) if total>64*1024*1024 else 1)
            c=store.open_index(tmp,policy=p)
            report=dict(files=0,changed=0,entries_added=0,bytes_read=0,invalid_lines=0,removed_files=0,rebuilt_files=len(requests),
                jobs=jobs,worker_projection_seconds_sum=0.,projection_pipeline_seconds=0.,write_seconds=0.,fast_output_lines=0,
                fast_output_bytes=0,skipped_native_lines=0)
            c.execute('BEGIN IMMEDIATE');map_start=time.monotonic();last_worker=map_start
            for result in parallel_results(requests,jobs):
                last_worker=time.monotonic()
                add,_,seconds=write_result(c,result)
                report['files']+=1;report['changed']+=1;report['entries_added']+=add;report['write_seconds']+=seconds
                report['worker_projection_seconds_sum']+=result['projection_seconds']
                for key in ('bytes_read','invalid_lines','fast_output_lines','fast_output_bytes','skipped_native_lines'):
                    report[key]+=result['metrics'].get(key,0)
            report['projection_pipeline_seconds']=last_worker-map_start
            c.commit();finish=time.monotonic()
            store.mark_full_sync(c,a)
            if c.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('new index quick_check failed')
            if c.execute('PRAGMA foreign_key_check').fetchone():raise ValueError('new index foreign key check failed')
            c.execute("INSERT INTO trace_fts(trace_fts) VALUES('integrity-check')");c.commit()
            c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            c.execute('PRAGMA journal_mode=DELETE').fetchone();c.close();c=None
            report['validation_checkpoint_seconds']=time.monotonic()-finish
            pub=time.monotonic()
            with lock(str(target)+'.writer.lock'):
                with lock(str(target)+'.access.lock'):
                    if target.exists():
                        old=sqlite3.connect(target,timeout=30)
                        try:
                            old.execute('PRAGMA busy_timeout=30000')
                            checkpoint=old.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                            if checkpoint[0]:raise ValueError('old index reader is holding WAL; publication not performed')
                            # SQLite owns sidecar cleanup. Do not unlink a live WAL/SHM.
                            old.execute('PRAGMA journal_mode=DELETE').fetchone()
                            old.execute('BEGIN EXCLUSIVE')
                            os.replace(tmp,target)
                        finally:old.close()
                    else:os.replace(tmp,target)
            report['publication_seconds']=time.monotonic()-pub
            report['seconds']=time.monotonic()-started;report['atomic_replace']=True
            return report
        finally:
            if c:c.close()
            for path in (tmp,Path(str(tmp)+'-wal'),Path(str(tmp)+'-shm')):
                if path.exists():path.unlink()
