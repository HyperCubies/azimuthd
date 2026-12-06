"""PR business persistence, source-qualified in the shared Core database."""
from dataclasses import dataclass
import json
import time


def encode(value):return json.dumps(value,ensure_ascii=False,separators=(',',':'))

@dataclass(frozen=True)
class PREffectClaim:
    action: str
    response: dict | None = None


class PRStore:
    @staticmethod
    def pr_job_key(repository,pr_number,head_sha):return f'{repository}#{int(pr_number)}@{head_sha}'

    @staticmethod
    def _decode_pr_job(row):
        if row is None:return None
        data=dict(row);data['data']=json.loads(data.pop('data_json') or '{}');return data

    def get_pr_job(self,job_key):return self._decode_pr_job(self.get('pr_jobs',job_key=job_key))

    def pr_jobs(self,*,pr_number=None):
        return [self._decode_pr_job(row) for row in self.rows('pr_jobs',
            where='pr_number=?' if pr_number is not None else '',
            parameters=(int(pr_number),) if pr_number is not None else (),order='created_at,job_key')]

    def discover_pr_job(self,*,repository,pr_number,head_sha,head_ref,base_ref,data=None,now=None):
        key=self.pr_job_key(repository,pr_number,head_sha);timestamp=time.time() if now is None else float(now)
        with self.transaction() as db:
            current=self.lookup(db,'pr_jobs',{'job_key':key})
            if current is None:
                self.insert(db,'pr_jobs',dict(job_key=key,repository=repository,pr_number=int(pr_number),head_sha=head_sha,
                    head_ref=head_ref,base_ref=base_ref,state='discovered',data_json=encode(data or {}),created_at=timestamp,updated_at=timestamp))
            return self._decode_pr_job(self.lookup(db,'pr_jobs',{'job_key':key}))

    def update_pr_job(self,job_key,*,state,data=None,repair_count=None,platform_failure_count=None,next_attempt_at=None,now=None):
        if state not in {'discovered','running','waiting_retry','waiting_decision','blocked_technical','repaired','superseded','merged'}:
            raise ValueError('invalid PR job state: '+state)
        with self.transaction() as db:
            self.seed(db,'pr_jobs',{'job_key':job_key})
            current=self._decode_pr_job(self.lookup(db,'pr_jobs',{'job_key':job_key}))
            if current is None:raise KeyError(job_key)
            merged={**current['data'],**(data or {})}
            db.execute('''UPDATE main.qq_pr_jobs SET state=?,repair_count=?,platform_failure_count=?,
                next_attempt_at=?,data_json=?,updated_at=? WHERE origin_source=? AND job_key=?''',
                (state,current['repair_count'] if repair_count is None else int(repair_count),
                 current['platform_failure_count'] if platform_failure_count is None else int(platform_failure_count),
                 next_attempt_at,encode(merged),time.time() if now is None else float(now),self.origin,job_key))

    def claim_pr_effect(self,*,effect_key,job_key,kind,request):
        with self.transaction() as db:
            row=self.lookup(db,'pr_effects',{'effect_key':effect_key})
            if row is None:
                now=time.time();self.insert(db,'pr_effects',dict(effect_key=effect_key,job_key=job_key,kind=kind,
                    status='sending',request_json=encode(request),created_at=now,updated_at=now))
                return PREffectClaim('send')
            response=json.loads(row['response_json']) if row['response_json'] else None
            status=row['status']
            if status=='failed':
                self.seed(db,'pr_effects',{'effect_key':effect_key})
                db.execute("UPDATE main.qq_pr_effects SET status='sending',attempts=attempts+1,request_json=?,updated_at=? WHERE origin_source=? AND effect_key=?",
                           (encode(request),time.time(),self.origin,effect_key))
                return PREffectClaim('send')
            return PREffectClaim('reconcile' if status in {'sending','unknown'} else status,response)

    def finish_pr_effect(self,effect_key,*,status,response):
        if status not in {'confirmed','failed','unknown'}:raise ValueError('invalid PR effect status')
        with self.transaction() as db:
            self.seed(db,'pr_effects',{'effect_key':effect_key})
            db.execute('UPDATE main.qq_pr_effects SET status=?,response_json=?,updated_at=? WHERE origin_source=? AND effect_key=?',
                       (status,encode(response),time.time(),self.origin,effect_key))

    def get_pr_effect(self,effect_key):return self.get('pr_effects',effect_key=effect_key)
    def pr_effects(self,job_key):return self.rows('pr_effects',where='job_key=?',parameters=(job_key,),order='created_at,effect_key')
    def pr_notices(self,job_key):return self.rows('pr_notices',where='job_key=?',parameters=(job_key,),order='created_at,notice_key')

    def set_pr_worker_liveness(self,*,worker_id,state,generation,error=None,now=None):
        now=time.time() if now is None else float(now)
        with self.transaction() as db:
            db.execute('''INSERT INTO main.qq_pr_worker_liveness(origin_source,worker_id,state,generation,heartbeat_at,last_error_json,updated_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(origin_source,worker_id) DO UPDATE SET state=excluded.state,generation=excluded.generation,
                heartbeat_at=excluded.heartbeat_at,last_error_json=excluded.last_error_json,updated_at=excluded.updated_at''',
                (self.origin,worker_id,state,int(generation),now,encode(error) if error else None,now))

    def get_pr_worker_liveness(self,worker_id='pr-worker'):return self.get('pr_worker_liveness',worker_id=worker_id)

    def associate_pr_continuation(self,*,job_key,repository,pr_number,expected_head,expected_previous_task_id,
                                  task_id,source_event_id,request_task_id,group_id,expected_main):
        with self.transaction() as db:
            row=self.lookup(db,'pr_jobs',{'job_key':job_key})
            if row is None or (row['repository'],row['pr_number'],row['head_sha'])!=(repository,pr_number,expected_head):
                raise ValueError('PR continuation job changed')
            data=json.loads(row['data_json']);history=data.get('resume_history',[])
            existing=next((entry for entry in history if entry['source_event_id']==source_event_id),None)
            if existing:
                if existing['task_id']!=task_id:raise ValueError('PR continuation event points to another task')
                return dict(status='resumed',task_id=task_id,duplicate=True)
            if data.get('ordinary_task_id')!=expected_previous_task_id:raise ValueError('PR producer association changed')
            old=self.lookup(db,'tasks',{'task_id':expected_previous_task_id})
            new=self.lookup(db,'tasks',{'task_id':task_id})
            request=self.lookup(db,'tasks',{'task_id':request_task_id})
            if not old or old['state'] not in {'completed','failed','interrupted','ignored'}:raise ValueError('previous PR producer is not terminal')
            if (old['group_id'],old['agent'])!=(group_id,'codex'):raise ValueError('previous PR producer is outside the configured group')
            if not request or (request['group_id'],request['agent'],request['state'])!=(group_id,'codex','running'):
                raise PermissionError('resume request task is no longer active')
            if not new or (new['group_id'],new['agent'],new['origin'],new['sender_id'],new['trigger_provider'],new['trigger_event_id'])!=(group_id,'codex','source:pr','external:pr','pr',source_event_id):
                raise ValueError('continuation must be the actual admitted PR source task')
            if new['state'] not in {'queued','running'}:raise ValueError('admitted PR continuation is already terminal')
            metadata=json.loads(new['inbound_json']).get('metadata',{})
            if (metadata.get('pr_job_key'),metadata.get('repository'),metadata.get('pr_number'),metadata.get('resumed_from_task_id'),metadata.get('expected_main'))!=(job_key,repository,pr_number,expected_previous_task_id,expected_main):
                raise ValueError('admitted PR continuation context does not match')
            if db.execute('''SELECT 1 FROM pr_effects e JOIN pr_jobs j ON j.job_key=e.job_key
                WHERE j.repository=? AND j.pr_number=? AND e.status IN ('sending','unknown') LIMIT 1''',(repository,pr_number)).fetchone():
                raise ValueError('prior PR write requires reconciliation before resume')
            if db.execute("SELECT 1 FROM tasks WHERE group_id=? AND task_id NOT IN (?,?) AND state IN ('queued','running') LIMIT 1",(group_id,task_id,request_task_id)).fetchone():
                raise PermissionError('another ordinary task is active during resume')
            self.seed(db,'pr_jobs',{'job_key':job_key})
            data['resume_history']=[*history,dict(source_event_id=source_event_id,task_id=task_id,previous_task_id=expected_previous_task_id,request_task_id=request_task_id,expected_main=expected_main)]
            data['ordinary_task_id']=task_id
            db.execute("UPDATE main.qq_pr_jobs SET state='running',data_json=?,updated_at=? WHERE origin_source=? AND job_key=?",(encode(data),time.time(),self.origin,job_key))
            return dict(status='resumed',task_id=task_id,duplicate=False)
