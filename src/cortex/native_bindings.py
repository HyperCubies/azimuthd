"""Native identity remains shared with retained peripheral consumers."""
from contextlib import closing
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
import time
from urllib.parse import quote


@asynccontextmanager
async def admission(session):
    if (session.target.platform!='slack' or not session.config.get('legacy_source')
            or not session.config.get('legacy_session')):
        yield;return
    directory=Path(session.config['legacy_source']).parent/'worker-locks'
    directory.mkdir(exist_ok=True)
    from .media import file_lock
    async with file_lock(directory/('cortex-owner-'+quote(session.config['legacy_session'],safe='')+'.lock')):
        yield


def pid_alive(pid, birth):
    try:
        fields=Path('/proc',str(pid),'stat').read_text().rsplit(')',1)[1].split()
        return fields[0]!='Z' and str(birth)==fields[19]
    except (OSError,TypeError):return False


def before_turn(session):
    """An old live owner finishes first; its last native binding is then reused."""
    if session.config.get('native_binding_authority')=='cortex':return False,session
    if session.config.get('ephemeral'):
        return False,replace(session,native_session_id=None)
    path=session.config.get('legacy_source')
    old=session.config.get('legacy_session')
    if not path or not old:return False,session
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        if session.target.platform=='slack':
            rows=db.execute("SELECT * FROM execution_workers WHERE conversation=? AND state NOT IN ('exited')",(old,)).fetchall()
            for row in rows:
                owner=pid_alive(row['pid'],row['birth']) if row['pid'] else row['state']=='starting' and time.time()-row['heartbeat']<30
                native=pid_alive(row['native_pid'],row['native_birth']) if row['native_pid'] else False
                if (owner and row['current_event']) or (row['state']=='lost' and native):return True,session
            if session.harness=='codex':
                row=db.execute('SELECT thread_id FROM sessions WHERE conversation=?',(old,)).fetchone()
            else:
                exists=db.execute("SELECT 1 FROM sqlite_master WHERE name='harness_sessions'").fetchone()
                row=db.execute('SELECT native_id FROM harness_sessions WHERE conversation=? AND harness=?',(old,session.harness)).fetchone() if exists else None
        else:
            group,_,section=old.partition(':')
            row=db.execute('SELECT current_physical_id FROM logical_sessions WHERE group_id=? AND section_id=?',(group,section)).fetchone()
        return False,replace(session,native_session_id=row[0]) if row else session


def project(session):
    if session.config.get('ephemeral'):
        return
    path=session.config.get('legacy_source');old=session.config.get('legacy_session')
    if not path or not old or not session.native_session_id:return
    with closing(sqlite3.connect(path,timeout=5)) as db:
        if session.target.platform=='slack':
            if session.harness=='codex':
                db.execute('INSERT INTO sessions VALUES(?,?) ON CONFLICT(conversation) DO UPDATE SET thread_id=excluded.thread_id',(old,session.native_session_id))
            else:
                db.execute('CREATE TABLE IF NOT EXISTS harness_sessions(conversation TEXT,harness TEXT,native_id TEXT,workspace TEXT,PRIMARY KEY(conversation,harness))')
                db.execute('INSERT INTO harness_sessions(conversation,harness,native_id,workspace) VALUES(?,?,?,?) ON CONFLICT(conversation,harness) DO UPDATE SET native_id=excluded.native_id,workspace=excluded.workspace',(old,session.harness,session.native_session_id,session.workspace))
        else:
            group,_,section=old.partition(':')
            db.execute('UPDATE logical_sessions SET current_physical_id=?,updated_at=? WHERE group_id=? AND section_id=?',
                       (session.native_session_id,time.time(),group,section))
        db.commit()


def binding_environment(environment,*,codex_home=None):
    from cortex_harness.common import clean_persisted_environment
    env=clean_persisted_environment(dict(environment or {}),drop_default_path=True)
    home=codex_home or env.get('CODEX_HOME')
    if home:env['CODEX_HOME']=str(home)
    return env,home


def assemble_session(session_id,target,workspace,harness,native_session_id,config,*,existing=None,state_dir=None):
    from .contracts import Session,CortexError
    config=dict(config)
    if existing is not None:
        if Path(existing.workspace).resolve()!=Path(workspace).resolve():
            raise CortexError('workspace_binding_mismatch',session_id,category='routing')
        workspace=existing.workspace
        old_home=existing.config.get('codex_home');home=config.get('codex_home')
        if old_home and home and Path(old_home).resolve()!=Path(home).resolve():
            raise CortexError('home_binding_mismatch',session_id,category='routing')
    env,home=binding_environment(config.get('environment'),codex_home=config.get('codex_home'))
    if env:config['environment']=env
    if home:config['codex_home']=str(home)
    if state_dir:config.setdefault('artifact_dir',str(Path(state_dir)/'artifacts'/session_id.replace('/','_')))
    return Session(session_id,target,str(workspace),harness,native_session_id,config)
