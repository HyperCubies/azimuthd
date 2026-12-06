"""Source-scoped QQ state in Core, with original read-only historical fallback.

Connection-local views are READ surfaces only. Every mutation targets the
source-qualified Core entity table directly, preserving SQLite rowcount and
conflict semantics. No AuditStore, task copy, or old-source writes are used.
"""
from contextlib import closing,contextmanager
from importlib.resources import files
import json
from pathlib import Path
import re
import sqlite3
import time
from .pr_store import PRStore
from .business_migration import ensure_schedule_model_choice_column
from .schedule_store import ScheduleStore
from .task_view import install as install_tasks

SCHEMA=files('cortex_qq').joinpath('business_schema.sql').read_text()
TABLES=tuple(re.findall(r'CREATE TABLE IF NOT EXISTS qq_(\w+)',SCHEMA))
SCHEDULE_VIEWS=('scheduled_tasks','scheduled_taskbooks','scheduled_runs')

def quote(name):return '"'+name.replace('"','""')+'"'

class BusinessStore(PRStore,ScheduleStore):
    def __init__(self,core_path,origin_source,*,original=None,admission_open=None,readonly=False):
        self.path=Path(core_path);self.origin=str(origin_source)
        self.original=Path(original or origin_source)
        self.admission_open=admission_open or (lambda:True)
        self.readonly=readonly

    def connect(self):
        return self._connect_views()

    def _connect_views(self, tables=None, *, readonly=False):
        readonly=readonly or self.readonly
        db=sqlite3.connect(self.path.resolve().as_uri()+('?mode=ro' if readonly else ''),uri=True,timeout=15,isolation_level=None);db.row_factory=sqlite3.Row
        db.create_function('qq_origin',0,lambda:self.origin,deterministic=True)
        if tables == ():
            return db
        if not readonly:
            ensure_schedule_model_choice_column(db)
        original_tables=set()
        if self.original.is_file() and self.original.resolve()!=self.path.resolve():
            db.execute('ATTACH DATABASE ? AS original',(self.original.resolve().as_uri()+'?mode=ro',))
            original_tables={r[0] for r in db.execute("SELECT name FROM original.sqlite_master WHERE type='table'")}
        for table in TABLES if tables is None else tables:
            info=list(db.execute('PRAGMA main.table_info('+quote('qq_'+table)+')'))
            columns=[r[1] for r in info if r[1]!='origin_source'];keys=[r[1] for r in info if r[5] and r[1]!='origin_source']
            projection=','.join('current.'+quote(col) for col in columns)
            query='SELECT '+projection+' FROM main.'+quote('qq_'+table)+' AS current WHERE current.origin_source=qq_origin()'
            # A historical heartbeat never proves current execution liveness.
            if table in original_tables and table!='pr_worker_liveness':
                old_columns={r[1] for r in db.execute('PRAGMA original.table_info('+quote(table)+')')}
                old_projection=','.join('archived.'+quote(col) if col in old_columns else 'NULL AS '+quote(col) for col in columns)
                match=' AND '.join('current.'+quote(key)+'=archived.'+quote(key) for key in keys)
                query+=' UNION ALL SELECT '+old_projection+' FROM original.'+quote(table)+' AS archived WHERE NOT EXISTS (SELECT 1 FROM main.'+quote('qq_'+table)+' AS current WHERE current.origin_source=qq_origin() AND '+match+')'
            db.execute('CREATE TEMP VIEW '+quote(table)+' AS '+query)
        if tables is None:
            install_tasks(db,original_tables)
            from .voice import install_view
            install_view(db,original_tables)
        return db

    @contextmanager
    def _schedule_connect(self, tables=SCHEDULE_VIEWS, *, readonly=False):
        # Regular scheduler polling doesn't need the task/voice/PR projections.
        # Keep exactly the same schedule overlay as the full business reader.
        with closing(self._connect_views(tables, readonly=readonly)) as db, db:
            yield db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            try:yield db;db.commit()
            except BaseException:db.rollback();raise

    @contextmanager
    def _connect(self):
        # Retained domain methods use the standard SQLite connection context:
        # explicit BEGIN IMMEDIATE for CAS, implicit transaction otherwise.
        with closing(self.connect()) as db:
            db.isolation_level=''
            with db:yield db

    @staticmethod
    def lookup(db,table,key):
        row=db.execute('SELECT * FROM '+quote(table)+' WHERE '+' AND '.join(quote(k)+'=?' for k in key),tuple(key.values())).fetchone()
        return dict(row) if row else None

    def get(self,table,**key):
        with closing(self.connect()) as db:return self.lookup(db,table,key)

    def rows(self,table,*,where='',parameters=(),order=''):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute('SELECT * FROM '+quote(table)+(' WHERE '+where if where else '')+(' ORDER BY '+order if order else ''),parameters)]

    def insert(self,db,table,row,*,ignore=False):
        fields=['origin_source',*row]
        cursor=db.execute('INSERT '+('OR IGNORE ' if ignore else '')+'INTO main.'+quote('qq_'+table)+'('+','.join(quote(k) for k in fields)+') VALUES('+','.join('?' for _ in fields)+')',[self.origin,*row.values()])
        return cursor.rowcount

    def seed(self,db,table,key):
        """Copy a historical row only when a current mutation consumes it."""
        present=db.execute('SELECT 1 FROM main.'+quote('qq_'+table)+' WHERE origin_source=? AND '+' AND '.join(quote(k)+'=?' for k in key),[self.origin,*key.values()]).fetchone()
        if present:return
        old=self.lookup(db,table,key)
        if old:self.insert(db,table,old,ignore=True)

    def link_scheduled_run_task(self,run_id,task_id,*,db=None):
        if db is None:
            with self.transaction() as writer:
                self.seed(writer,'scheduled_runs',{'run_id':run_id})
                return self.link_scheduled_run_task(run_id,task_id,db=writer)
        # Native-host startup already imports unresolved runs into main.
        return db.execute("UPDATE main.qq_scheduled_runs SET execution_task_id=?,queued_at=? WHERE origin_source=? AND run_id=? AND state='queued' AND (execution_task_id IS NULL OR execution_task_id=?)",(task_id,time.time(),self.origin,run_id,task_id)).rowcount==1

    def reserve_pr_notice(self,*,notice_key,job_key,kind,detail):
        with self.transaction() as db:
            if self.lookup(db,'pr_notices',{'notice_key':notice_key}):return False
            now=time.time()
            return self.insert(db,'pr_notices',{'notice_key':notice_key,'job_key':job_key,'kind':kind,'status':'sending','detail_json':json.dumps(detail,ensure_ascii=False),'created_at':now,'updated_at':now},ignore=True)==1

    def finish_pr_notice(self,notice_key,*,status,message_id=None):
        if status not in {'confirmed','failed','unknown'}:raise ValueError('invalid PR notice status')
        with self.transaction() as db:
            self.seed(db,'pr_notices',{'notice_key':notice_key})
            db.execute('UPDATE main.qq_pr_notices SET status=?,message_id=?,updated_at=? WHERE origin_source=? AND notice_key=?',(status,message_id,time.time(),self.origin,notice_key))

    def get_task(self,task_id):return self.get('tasks',task_id=task_id)
    def get_trigger_task(self,provider,event_id):return self.get('tasks',trigger_provider=provider,trigger_event_id=event_id)
    def unfinished_tasks(self,group_id):
        return self.rows('tasks',where="group_id=? AND state IN ('queued','running')",parameters=(str(group_id),),order='received_at,task_id')

    def event(self,event,raw,**identity):
        # Runtime diagnostics use the service journal, not a second task/event DB.
        import logging
        logging.getLogger('cortex.qq.business').info('%s %s',event,json.dumps({**identity,'detail':raw},ensure_ascii=False))

    def pause_schedule_for_run(self,run_id,*,error,now=None):
        timestamp=time.time() if now is None else float(now)
        with self.transaction() as db:
            run=self.lookup(db,'scheduled_runs',{'run_id':run_id})
            if not run or run['state'] not in {'queued','running'}:return False
            self.seed(db,'scheduled_runs',{'run_id':run_id})
            self.seed(db,'scheduled_tasks',{'plan_id':run['plan_id']})
            db.execute("UPDATE main.qq_scheduled_runs SET state='failed',outcome='failed',error_json=?,completed_at=? WHERE origin_source=? AND run_id=?",
                       (json.dumps(error,ensure_ascii=False),timestamp,self.origin,run_id))
            db.execute("UPDATE main.qq_scheduled_tasks SET state='paused',updated_at=? WHERE origin_source=? AND plan_id=?",(timestamp,self.origin,run['plan_id']))
            # Preparation/admission failure may retire an unstarted input. A
            # running native task still follows the Core cancellation protocol.
            db.execute("UPDATE main.inbox SET state='failed',error=? WHERE state IN ('preparing','queued','staged') AND (item_id=? OR item_id IN (SELECT dest_id FROM main.imports WHERE source=? AND kind='input' AND source_id=?))",
                       (json.dumps(error,ensure_ascii=False),run['execution_task_id'],self.origin,run['execution_task_id']))
            from cortex.scheduling import NoticeTarget, ScheduleNotice
            plan=self.lookup(db,'scheduled_tasks',{'plan_id':run['plan_id']})
            book=self.lookup(db,'scheduled_taskbooks',{'plan_id':run['plan_id'],'version':run['taskbook_version']})
            self.persist_schedule_notice(db,ScheduleNotice(
                kind='permission_paused',run_id=run_id,title=book['title'],
                target=NoticeTarget(str(plan['group_id']),str(plan['creator_id']),str(book['confirmed_message_id'])),
            ))
            return True
