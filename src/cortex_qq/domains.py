"""Native schedule/PR orchestration over Core and read-only source references."""
from cortex.egress import Egress
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import time

from cortex.contracts import Part,Session,Target
from cortex.scheduling import ScheduleCoordinator, DispatchResult
from cortex.source_events import admit
from cortex.task_trigger import taskbook_message
from cortex_qq.protocol.scheduling import QQScheduleAdapter
from .business_store import BusinessStore


class SourceDomain:
    def __init__(self,host,origin,config):
        self.host,self.origin,self.config=host,str(origin),config
        self.store=BusinessStore(host.core.path,self.origin,admission_open=lambda:not host.stopping)
        self.schedules=ScheduleCoordinator(self.store,dispatcher=self,notices=self,poll_interval_seconds=config.schedule_poll_interval_seconds)
        self.pr=None;self.pr_task=None
        self.behavior={}
        from cortex_qq.protocol.group_behavior import GroupBehaviorStore, GroupCandidateStore, GroupMemoryReader, GroupPublicationClient
        from cortex_qq.protocol.workspace_tuning import WorkspaceTuningStore
        if config.group_behavior:
            group=config.group_behavior
            if group.role=='frontstage':self.behavior['group_behavior_store']=GroupBehaviorStore(group.state_root)
            else:self.behavior.update(group_candidate_store=GroupCandidateStore(group.state_root),group_memory_reader=GroupMemoryReader(group.memory_root),
                group_publication_client=GroupPublicationClient(group.publication_base_url))
        if config.workspace_tuning:
            wt=config.workspace_tuning;binding=config.bindings[wt.group_id]
            self.behavior['workspace_tuning_store']=WorkspaceTuningStore(wt.state_root,binding.workspace/'AGENTS.md',
                start=wt.block_start,end=wt.block_end,admission_manifest=wt.admission_manifest)

        if config.pr_workflow:
            from cortex_qq.pr.ordinary import OrdinaryPRWorker
            binding=config.bindings[config.pr_workflow.group_id]
            self.pr=OrdinaryPRWorker(config.pr_workflow,store=self.store,workspace=binding.workspace,
                authorized_senders=binding.authorized_senders or config.authorized_senders,
                submit=self.submit_pr,announce=self.announce,reconcile_announcement=self.reconcile_announcement)

    async def start(self):
        if getattr(self.host,'stopping',False):return
        if not getattr(self.host,'root',{}).get('unified_scheduler'):
            await self.schedules.start()
        if self.pr and (self.pr_task is None or self.pr_task.done()):self.pr_task=asyncio.create_task(self.pr.run(),name='qq-pr:'+self.pr.config.repository)

    async def stop(self):
        await self.schedules.stop()
        if self.pr_task:
            self.pr.stopping.set();await asyncio.gather(self.pr_task,return_exceptions=True);self.pr_task=None

    async def dispatch(self,wakeup):
        if getattr(self.host,'stopping',False):
            return DispatchResult.deferred()
        target=wakeup.target;runtime=self.host.runtimes.get(target.scope_id)
        if runtime is None:return DispatchResult.denied({'error_kind':'ScheduledPermissionUnavailable','error':'execution route is unavailable'})
        binding=runtime.config.bindings[target.scope_id]
        if (binding.is_public and not binding.schedules_enabled
                or not binding.accepts_sender(target.principal_id,runtime.config.authorized_senders)):
            return DispatchResult.denied({'error_kind':'ScheduledPermissionUnavailable','error':'execution route or creator permission is unavailable'})
        key='scheduled:'+self.origin+':'+wakeup.run_id
        context={'origin':'scheduled','provider':'calendar','event_id':wakeup.run_id,'origin_source':self.origin,
                 'scheduled_run_id':wakeup.run_id,'taskbook_ref':wakeup.plan_id,
                 'source_message_id':target.source_ref,'allow_silent':wakeup.execution_model=='ordinary_silent',
                 'metadata':{'plan_id':wakeup.plan_id,'scheduled_for':wakeup.scheduled_for,'source_ref':target.source_ref}}
        with self.host.core.tx():
            # A run linked by the old owner continues in that exact Inbox,
            # even if an imported task used a different input kind/identity.
            run=self.host.core.db.execute(
                "SELECT state,execution_task_id FROM qq_scheduled_runs WHERE origin_source=? AND run_id=?",
                (self.origin,wakeup.run_id),
            ).fetchone()
            if run is None or run['state']!='queued':
                return DispatchResult.deferred()
            if run['execution_task_id']:
                return DispatchResult.accepted()
            choice = dict(wakeup.model_choice) if wakeup.model_choice else None
            if runtime.route.get('session_mode')=='per_request':
                from dataclasses import replace
                session=runtime.ingress.session(key,source_context=context)
                if not self.host.core.active_turn(session.session_id):
                    if choice is not None:
                        from cortex.model_selection import apply_choice
                        session=apply_choice(replace(session,config={**session.config,'session_choice':choice,'scheduled_isolated':True}),choice)
                    else:
                        session=replace(session,config={**session.config,'scheduled_isolated':True})
                    self.host.core.put_session(session,default_mode=session.config.get('input_mode','steer'))
                    session=self.host.core.session(session.session_id)
            else:
                from dataclasses import replace
                from .bindings import build_subthread_session
                session=build_subthread_session(
                    self.host.core,
                    runtime.route,
                    runtime.config,
                    self.host.root,
                    f'sched-{wakeup.plan_id}',
                    model_choice=choice,
                    clear_model_choice=(choice is None),
                    title=wakeup.title,
                    source_context=context,
                )
                has_pending=self.host.core.db.execute(
                    "SELECT 1 FROM inbox WHERE session_id=? AND source_key!=? AND state IN ('preparing','queued','staged','processing') LIMIT 1",
                    (session.session_id,key)).fetchone() is not None
                same_inflight=self.host.core.db.execute(
                    "SELECT 1 FROM inbox WHERE session_id=? AND source_key=? LIMIT 1",
                    (session.session_id,key)).fetchone() is not None
                if not self.host.core.active_turn(session.session_id) and not has_pending and not same_inflight:
                    clean_cfg={
                        **session.config,
                        'native_sessions':{},
                        'scheduled_isolated':True,
                        'context_epoch_at':time.time(),
                    }
                    clean_cfg.pop('context_snapshot',None)
                    clean_cfg.pop('context_rebuild_request',None)
                    mode_row=self.host.core.db.execute('SELECT default_mode FROM sessions WHERE session_id=?',(session.session_id,)).fetchone()
                    self.host.core.put_session(replace(session,native_session_id=None,config=clean_cfg),
                        default_mode=mode_row[0] if mode_row else clean_cfg.get('input_mode','steer'))
                    session=self.host.core.session(session.session_id)
            item=admit(self.host.core,session.session_id,key,
                (Part('text',text=taskbook_message(wakeup.body,source_description='此前确认的计划任务书')),),
                source='qq.schedule',event_type='time.schedule.due',
                scope=Target('qq',target.scope_id),subject=wakeup.plan_id,
                occurred_at=wakeup.scheduled_for,
                payload={'run_id':wakeup.run_id,'plan_id':wakeup.plan_id,'scheduled_for':wakeup.scheduled_for},
                kind='automatic',legacy_kind='provider',actor='cortex:qq_schedule',
                target=session.target,source_context={**context,'schedule_principal':target.principal_id})
            if not self.store.link_scheduled_run_task(wakeup.run_id,item,db=self.host.core.db):
                raise RuntimeError('scheduled run lost its reserved Inbox link')
        self.host.watch(item)
        return DispatchResult.accepted()

    def notice_session(self,group):
        runtime=self.host.runtimes[str(group)];binding=runtime.config.bindings[str(group)]
        sid='qq:'+str(group)+':service-notifications'
        state_dir=Path(self.host.root.get('state_dir',binding.workspace))
        session=Session(sid,Target('qq',str(group)),str(binding.workspace),binding.agent,None,
            {'public':binding.is_public,'ephemeral':True,'presentation_only':True,'native_binding_authority':'cortex',
             'renderer_url':binding.markdown_service_url or self.host.root.get('renderer_url'),
             'artifact_dir':str(state_dir/'artifacts'/sid.replace('/','_'))})
        self.host.core.put_session(session);return session

    async def send(self,notice):
        scope=str(notice.target.scope_id)
        runtime=self.host.runtimes.get(scope)
        binding=runtime.config.bindings[scope] if runtime is not None else None
        if binding is not None and (binding.is_public or binding.is_semi_public):
            # Scheduler diagnostics name plans and failure causes. Public and
            # semi-public groups have an audience beyond the plan creator, so
            # keep the notice in the service journal instead of the group.
            self.store.event('schedule.notice_suppressed_public',
                {'run_id':notice.run_id,'kind':notice.kind,'group_id':scope})
            return
        message,_=QQScheduleAdapter._render(notice)
        session=self.notice_session(scope)
        Egress(self.host.core).send(session.session_id,'schedule-notice:'+self.origin+':'+notice.run_id+':'+notice.kind,
            session.target,(Part('text',text=message),))

    async def submit_pr(self,payload):
        runtime=self.host.runtimes[str(payload['group_id'])]
        result=await runtime.ingress.submit(payload,origin_source=self.origin)
        self.host.watch(result['task_id']);return result

    def _announcement_effect(self,group,message):
        candidates=self.store.rows('pr_effects',where="kind='poster_announcement' AND json_extract(request_json,'$.target_group_id')=? AND json_extract(request_json,'$.message')=?",
            parameters=(str(group),message),order='created_at DESC')
        # Older JSON may have a numeric group id. SQLite comparisons retain
        # type, so compare its explicit textual target in that case too.
        if not candidates:candidates=[row for row in self.store.rows('pr_effects',where="kind='poster_announcement'",order='created_at DESC')
            if str(json.loads(row['request_json']).get('target_group_id'))==str(group) and json.loads(row['request_json']).get('message')==message]
        if not candidates:raise ValueError('PR announcement has no prepared effect')
        return candidates[0]

    @staticmethod
    def receipt(core,delivery_id,group):
        delivery=core.delivery(delivery_id)
        if delivery['state']!='delivered':return None
        for row in core.db.execute('SELECT receipt FROM delivery_parts WHERE delivery_id=? ORDER BY ordinal',(delivery_id,)):
            receipt=json.loads(row[0]);mid=receipt.get('message_id') or next((p.get('message_id') for p in receipt.get('messages',[]) if p.get('message_id')),None)
            if mid:return {'status':'ok','outcome':'confirmed','message_id':str(mid),'target_group_id':str(group),'delivery_id':delivery_id}
        return None

    async def announce(self,task_id,message):
        group=str(self.pr.config.release_announcement_group_id)
        effect=self._announcement_effect(group,message);session=self.notice_session(group)
        delivery=Egress(self.host.core).send(session.session_id,'pr-effect:'+self.origin+':'+effect['effect_key'],session.target,(Part('text',text=message),))
        deadline=time.monotonic()+120
        while time.monotonic()<deadline:
            receipt=self.receipt(self.host.core,delivery,group)
            if receipt:return receipt
            row=self.host.core.delivery(delivery)
            if row['state']=='delivery_failed':break
            await asyncio.sleep(.5)
        return {'status':'pending','outcome':'unknown','delivery_id':delivery,'target_group_id':group}

    async def reconcile_announcement(self,group,message,since):
        effect=self._announcement_effect(group,message)
        row=self.host.core.db.execute('SELECT delivery_id FROM deliveries WHERE request_key=?',('pr-effect:'+self.origin+':'+effect['effect_key'],)).fetchone()
        if row:
            observed=self.receipt(self.host.core,row[0],group)
            if observed:return observed
        runtime=self.host.runtimes.get(str(group))
        if not runtime:return None
        cursor=None
        while True:
            page=await runtime.gateway.history_page(str(group),cursor=cursor,limit=100)
            for record in page['messages']:
                if str(record.get('sender_id'))!=str(runtime.config.bot_qq_id):continue
                metadata=record.get('metadata') or {}
                if isinstance(metadata,str):metadata=json.loads(metadata)
                try:
                    if float(record.get('timestamp') or 0)<max(0,since-60):continue
                except (TypeError,ValueError):pass
                visible=metadata.get('visible_text')
                if (visible if isinstance(visible,str) else str(record.get('content',record.get('text',''))))==message:
                    return {'status':'ok','outcome':'confirmed','message_id':str(record['message_id']),'target_group_id':str(group)}
            stamps=[]
            for record in page['messages']:
                try:stamps.append(float(record.get('timestamp') or 0))
                except (TypeError,ValueError):pass
            if stamps and min(stamps)<since:return None
            if not page.get('next_cursor'):return None
            cursor=page['next_cursor']
