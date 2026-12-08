"""Drain compact pending facts to the existing Center SDK, not a second audit DB."""
from __future__ import annotations
from cortex import paths

import asyncio
from contextlib import closing
from itertools import islice
import json
import logging
from pathlib import Path
import sys
import time

CENTER=paths.service_tools() / 'infra-incidents'

# One Center observation per Outbox incident generation and terminal code.
# A legacy acknowledgement for the same code already satisfies this predicate.
PENDING_OUTBOX_FAILURES = """
    FROM incidents i JOIN deliveries d ON d.delivery_id=substr(i.incident_key,10)
    WHERE i.incident_key LIKE 'delivery:%' AND i.resolved IS NULL
        AND d.state='delivery_failed'
        AND NOT EXISTS (SELECT 1 FROM json_each(i.public_refs) r WHERE r.key=i.code)
"""


class IncidentBridge:
    def __init__(self,store,client,*,workspace,center_store=None):
        self.store,self.client,self.workspace=store,client,str(Path(workspace).resolve())
        self.center_store=center_store
        self.stop=asyncio.Event();self.error=None;self.next_try=0;self.delay=1

    @classmethod
    def from_config(cls,store,config):
        database = config.get('incident_database')
        if not config.get('incident_reporting', bool(database)):
            return None
        if CENTER.is_dir() and str(CENTER) not in sys.path:
            sys.path.insert(0, str(CENTER))
        try:
            from infra_incidents_sdk import Client
            from engine.store import Store as CenterStore
        except ImportError:
            logging.getLogger(__name__).warning('Incident reporting disabled: optional incident SDK unavailable')
            return None
        return cls(store, Client(database), workspace=config.get('checkout') or config['state_dir'],
                   center_store=lambda: CenterStore(database))

    def recovery(self,row):
        evidence=json.loads(row['recovery']) if row['recovery'] else None
        if not evidence or not self.center_store:return False
        prefix='cortex:'+row['incident_key']+':'+str(row['first_seen'])+':'
        center=self.center_store()
        try:
            # Same Center business-recovery protocol used by its legacy SDK.
            # The task DB stores only the source reference, not copied episodes.
            refs=json.loads(row['public_refs'] or '{}')
            ids=list(dict.fromkeys(item for pair in refs.values() for item in pair))
            entity=json.dumps(['cortex',prefix],ensure_ascii=False,separators=(',',':'))
            saved={'service':'cortex','observation':prefix,'receipt':{
                    'job':row['incident_key'],'completed_at':row['resolved'],
                    'result_validated':True,'evidence_saved':True,**evidence},'raw_ids':ids,'checked_at':time.time()}
            with center.transaction():
                center.set_meta('recovery:'+entity,saved)
                if ids:
                    slots=','.join('?' for _ in ids)
                    issues=center.db.execute('SELECT DISTINCT issue_id FROM folded_episodes WHERE raw_id IN ('+slots+') AND issue_id IS NOT NULL',ids).fetchall()
                    for issue in issues:center.outbox('recovery_evidence',json.dumps([entity,issue[0]],separators=(',',':')),center.issue_channel(issue[0]))
            return True
        finally:center.close()

    async def once(self):
        if time.monotonic()<self.next_try:return False
        try:
            self.store.reconcile_incidents()
            candidates = self.store.db.execute(f"""
                SELECT s.sample_id,s.incident_key,s.detail,s.count,s.first_seen,s.last_seen,
                       i.first_seen AS incident_started,0 AS outbox
                FROM incident_samples s JOIN incidents i USING(incident_key)
                LEFT JOIN deliveries d ON s.incident_key LIKE 'delivery:%'
                    AND d.delivery_id=substr(s.incident_key,10)
                WHERE d.delivery_id IS NULL
                    AND (i.resolved IS NULL OR json_extract(s.detail,'$.report_after_recovery')=1)
                UNION ALL
                SELECT 'terminal',i.incident_key,i.detail,1,i.first_seen,i.last_seen,i.first_seen,1
                {PENDING_OUTBOX_FAILURES}
                ORDER BY first_seen
                """)
            # Materialize before awaiting or writing on the shared connection.
            with closing(candidates):
                rows = list(islice((row for row in candidates if row['outbox'] or
                                    self.store.incident_class(row['incident_key'])!='recovering'), 50))
            for row in rows:
                error=json.loads(row['detail']);kind=row['incident_key'].split(':',1)[0]
                observation=f"cortex:{row['incident_key']}:{row['incident_started']}:{row['sample_id']}"
                event={'service':'cortex','collector':'reported','check_kind':kind,'failure_code':error.get('code','internal'),
                       'observation':observation,'occurrences':row['count'],'observed_at':row['last_seen'],
                       'source_record':{'database':self.store.path,'incident_key':row['incident_key']},
                       'workspace':self.workspace,'reporter_path':__file__,'message':error.get('detail') or error.get('code'),
                       'snapshot':{'outcome':'failed','error':error,'evidence_path':self.store.path}}
                if kind in ('indicator','capability') and error.get('turn_id'):
                    event['source_record']['incident_key']='turn:'+error['turn_id']
                    event['snapshot']['origin_incident_key']=row['incident_key']
                elif kind=='indicator' and error.get('item_id'):
                    event['source_record']['incident_key']='ingress-media:'+error['item_id']
                    event['snapshot']['origin_incident_key']=row['incident_key']
                result=await asyncio.to_thread(self.client.emit,event)
                if result is None:raise RuntimeError('common incident intake disabled or did not accept event')
                with self.store.tx():
                    current=self.store.db.execute('SELECT public_refs,reported_details FROM incidents '
                        'WHERE incident_key=? AND first_seen=?',(row['incident_key'],row['incident_started'])).fetchone()
                    if current is None:
                        continue
                    refs=json.loads(current['public_refs'] or '{}')
                    code=error.get('code','internal');previous=refs.get(code,[result,result]);refs[code]=[previous[0],result]
                    if row['outbox']:
                        self.store.db.execute('UPDATE incidents SET public_refs=? WHERE incident_key=?',
                                              (json.dumps(refs),row['incident_key']))
                        continue
                    reported=json.loads(current['reported_details'] or '{}')
                    if len(reported)>=32 and row['detail'] not in reported:
                        reported.pop(next(iter(reported)))
                    reported[row['detail']]=row['sample_id']
                    self.store.db.execute('UPDATE incidents SET public_refs=?,reported_details=? WHERE incident_key=?',(json.dumps(refs),json.dumps(reported),row['incident_key']))
                    self.store.db.execute('DELETE FROM incident_samples WHERE sample_id=? AND count=?',(row['sample_id'],row['count']))
            with self.store.tx():
                self.store.db.execute("DELETE FROM incident_samples WHERE incident_key IN "
                                      "(SELECT incident_key FROM incidents WHERE resolved IS NOT NULL) "
                                      "AND coalesce(json_extract(detail,'$.report_after_recovery'),0)!=1")
                # Upgrade in place: legacy attempt rows are redundant with the
                # durable incident row, regardless of how many were reported.
                self.store.db.execute("""DELETE FROM incident_samples
                    WHERE incident_key LIKE 'delivery:%' AND EXISTS (
                        SELECT 1 FROM deliveries d WHERE d.delivery_id=substr(incident_key,10))""")
            for row in self.store.db.execute('SELECT * FROM incidents i WHERE resolved IS NOT NULL AND published_recovery IS NULL '
                                             'AND NOT EXISTS(SELECT 1 FROM incident_samples s WHERE s.incident_key=i.incident_key)').fetchall():
                if not row['public_refs'] or row['public_refs']=='{}':
                    # A locally recovered retry was never reported, so there is
                    # no public incident to close and no recovery record to keep.
                    with self.store.tx():
                        self.store.db.execute('DELETE FROM incidents WHERE incident_key=? AND resolved=?',(row['incident_key'],row['resolved']))
                    continue
                if await asyncio.to_thread(self.recovery,dict(row)):
                    self.store.db.execute('DELETE FROM incidents WHERE incident_key=? AND resolved=?',(row['incident_key'],row['resolved']))
            self.error=None;self.delay=1
            return bool(rows)
        except Exception as exc:
            # Keep source samples until acknowledged, and expose bridge health.
            self.error={'code':type(exc).__name__,'detail':str(exc)}
            self.next_try=time.monotonic()+self.delay;self.delay=min(60,self.delay*2)
            return False

    async def run(self):
        while not self.stop.is_set():
            await self.once()
            try:await asyncio.wait_for(self.stop.wait(),1)
            except TimeoutError:pass
