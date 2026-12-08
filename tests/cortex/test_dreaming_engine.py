import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess

import pytest

from cortex.cli import main
from cortex.contracts import Session, Target
from cortex.dreaming.dispatcher import CallableRunner
from cortex.dreaming.engine import DreamEngine
from cortex.dreaming.probes import PROBES
from cortex.dreaming.schema import DreamConfig, DreamJobSpec
from cortex.events.sdk import EventClient, DREAM_RUN_COMPLETED
from cortex.store import Store


def history(root, **options):
    path = root / "messages.jsonl"
    path.touch()
    return DreamJobSpec(id="mem", template="group_memory", path=path, **options)


def test_gate_dispatch_rollback_events(tmp_path):
    job = history(tmp_path, cooldown_seconds=60, max_runs_per_day=1)
    calls, clock = [], [100]
    config = DreamConfig(jobs=[job], event_db=tmp_path / "core.db")
    engine = DreamEngine(
        config,
        tmp_path / "state",
        runner=CallableRunner(calls.append),
        clock=lambda: clock[0],
    )
    with closing(Store(config.event_db)) as store:
        store.put_session(Session("worker", Target("slack", "group"), str(tmp_path)))
        EventClient(store=store, session_id="worker").subscribe(
            {"type": DREAM_RUN_COMPLETED}
        )
    assert engine.run("mem")["reason"] == "no_delta" and calls == []
    job.path.write_text('{"text":"A"}\n{"text":')
    assert engine.run("mem", dry_run=True)["request"]["items"] == [{"text": "A"}]
    first = engine.run("mem")
    assert (
        first["status"] == "completed"
        and Path(first["report_path"]).with_suffix(".md").is_file()
    )
    with closing(Store(config.event_db)) as store:
        assert DREAM_RUN_COMPLETED in store.take_box("worker").items[0].parts[0].text
    with job.path.open("a") as f:
        f.write('"B"}\n')
    assert engine.run("mem")["reason"] == "cooldown"
    clock[0] += 61
    assert engine.run("mem")["reason"] == "daily_quota"
    second = engine.run("mem", force=True)
    assert calls[0]["session"] != calls[1]["session"] and calls[1]["items"] == [
        {"text": "B"}
    ]
    engine.rollback("mem", second["run_id"])
    assert engine.plan("mem")["count"] == 1
    with pytest.raises(ValueError):
        engine.rollback("mem", second["run_id"])


def test_probe_git_and_buffer(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", repo], check=True)
    (repo / "a").write_text("hello")
    subprocess.run(["git", "-C", repo, "add", "a"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.email=t@example.org",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )
    project = DreamJobSpec(id="repo", template="project", path=repo)
    delta = PROBES["git"].inspect(project, {})
    assert delta.items[0]["path"] == "a"
    assert not PROBES["git"].inspect(project, delta.cursor).has_changes
    job = DreamJobSpec(id="pref", template="preference", path=tmp_path / "buffer.db")
    with closing(sqlite3.connect(job.path)) as db:
        db.execute("CREATE TABLE preference_materials(status TEXT, text TEXT)")
        db.executemany(
            "INSERT INTO preference_materials VALUES(?,?)",
            [("pending", "retain"), ("done", "old")],
        )
        db.commit()
    assert PROBES["buffer"].inspect(job, {}).items[0]["text"] == "retain"


def test_session_probe_active_and_worker_failure(tmp_path):
    path = tmp_path / "core.db"
    job = history(tmp_path, session_id="s", core_db=path)
    job.path.write_text("{}\n")

    def fail(request):
        raise ValueError("runner failed")

    engine = DreamEngine(
        DreamConfig(jobs=[job]), tmp_path / "state", runner=CallableRunner(fail)
    )
    with closing(Store(path)) as store:
        store.put_session(Session("s", Target("slack", "group"), str(tmp_path)))
        store.db.execute(
            "INSERT INTO turns(turn_id,session_id,box_id,state,started) VALUES('t','s','b','running',1)"
        )
        assert engine.run("mem", force=True)["reason"] == "active_turn"
        by_route = job.model_copy(
            update={
                "session_id": None,
                "target": {"platform": "slack", "channel": "group"},
            }
        )
        routed = DreamEngine(DreamConfig(jobs=[by_route]), tmp_path / "routed")
        assert routed.run("mem")["reason"] == "active_turn"
        store.db.execute("UPDATE turns SET finished=2,state='completed'")
    session = DreamJobSpec(id="s", template="preference", probe="session", path=path)
    assert PROBES["session"].inspect(session, {}).items[0]["turn_id"] == "t"
    result = engine.run("mem")
    assert result["status"] == "failed" and not engine.status("mem").get("cursor")


def test_config_cli_and_invalid_ids(tmp_path, capsys):
    config = tmp_path / "jobs.yaml"
    config.write_text(
        "jobs:\n  - id: group\n    template: group_memory\n    path: history.jsonl\n"
    )
    (tmp_path / "history.jsonl").write_text("{}\n")
    for args in [
        ("list",),
        ("plan", "group"),
        ("status",),
        ("run", "group", "--dry-run"),
    ]:
        main(
            [
                "dream",
                *args,
                "--config",
                str(config),
                "--state-dir",
                str(tmp_path / "state"),
                "--json",
            ]
        )
        assert json.loads(capsys.readouterr().out) is not None
    engine = DreamEngine(
        DreamConfig.load(config),
        tmp_path / "state",
        runner=CallableRunner(lambda r: "done"),
    )
    engine.run("group")
    main(
        [
            "dream",
            "rollback",
            "group",
            "--config",
            str(config),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
        ]
    )
    assert json.loads(capsys.readouterr().out)["cursor"] == {}
    with pytest.raises(ValueError):
        DreamJobSpec(id="../outside", template="project", path=tmp_path)


def test_http_dispatch_resumes_same_delivery_until_worker_finishes(
    tmp_path, monkeypatch
):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    seen = []

    class API(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers.get("X-Cortex-Task"), body))
            self.send_response(202)
            self.end_headers()
            self.wfile.write(b'{"delivery_id":"d"}')

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), API) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv("CORTEX_TASK_TOKEN", "fixture")
            monkeypatch.delenv("CORTEX_TASK_HTTP_PROXY", raising=False)
            core = tmp_path / "core.db"
            job = history(
                tmp_path,
                core_db=core,
                target={"platform": "slack", "channel": "example"},
                api_url=f"http://127.0.0.1:{server.server_port}",
            )
            job.path.write_text("{}\n")
            cfg = DreamConfig(jobs=[job])
            engine = DreamEngine(cfg, tmp_path / "state")
            with closing(Store(core)) as db:
                db.put_session(
                    Session("worker", Target("slack", "example"), str(tmp_path))
                )
                receipt = engine.run("mem")
                assert receipt["status"] == "pending"
                path, token, payload = seen[0]
                assert path == "/cortex/v1/send" and token == "fixture"
                assert payload["request_key"] == receipt["run_id"]
                request_file = tmp_path / "state" / "runs" / receipt["run_id"] / "request.json"
                assert json.loads(request_file.read_text())["items"] == [{}]
                assert str(request_file) in payload["parts"][0]["text"]
                assert payload["parts"][0]["kind"] == "markdown"
                assert (
                    payload["mode"] == "c2c" and payload["destination"] == "new_thread"
                )
                engine = DreamEngine(cfg, tmp_path / "state")
                assert engine.run("mem") == receipt and not engine.status("mem").get(
                    "cursor"
                )
                db.db.execute(
                    """INSERT INTO deliveries(delivery_id,source_session,request_key,target,
                  parts,mode,state,due,created,updated,target_item)
                  VALUES('d','worker','k','{}','[]','c2c','delivered',1,1,1,'i')"""
                )
                db.db.execute(
                    """INSERT INTO inbox(item_id,session_id,source_key,kind,mode,parts,state,
                    created,target,turn_id) VALUES('i','worker','k','c2c','queue','[]','completed',1,'{}','t')"""
                )
                db.db.execute(
                    """INSERT INTO turns(turn_id,session_id,box_id,state,started,finished)
                    VALUES('t','worker','box','completed',1,2)"""
                )
                assert engine.run("mem")["status"] == "completed"
                assert engine.status("mem")["cursor"]["offset"] == 3
                assert len(seen) == 1
        finally:
            server.shutdown()
            thread.join()


def test_bad_source_emits_failure_without_advancing(tmp_path):
    job = history(tmp_path)
    job.path.write_text("invalid json\n")
    cfg = DreamConfig(jobs=[job], event_db=tmp_path / "events.db")
    engine = DreamEngine(cfg, tmp_path / "state")
    result = engine.run(job.id)
    assert result["status"] == "failed"
    assert not engine.status(job.id).get("cursor")
    with closing(Store(cfg.event_db)) as store:
        assert (
            store.db.execute("SELECT type FROM events").fetchone()[0]
            == "dream.run.failed"
        )


def test_scheduled_session_probe_preserves_private_owner_and_pending_cursor(tmp_path):
    # Isolate the deployed settings from the generic engine and from other tests.
    db = tmp_path / "core.db"
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps({
        "version": 1, "core_db": str(db), "material_db": str(tmp_path / "material.db"),
        "slack_metadata_cli": "fixture-metadata", "excluded_channels": [],
        "owner_slack": "owner", "owner_qq": "123",
        "channel_projects": {"guest": "docs", "member": "docs", "team": "docs"},
        "path_projects": {}, "unclassified_project": "other",
    }))
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE sessions(session_id TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE turns(turn_id TEXT PRIMARY KEY, session_id TEXT, state TEXT, finished REAL);
            CREATE TABLE inbox(item_id TEXT PRIMARY KEY, session_id TEXT, turn_id TEXT,
                               state TEXT, kind TEXT, actor TEXT, parts TEXT, created REAL);
        """)
        for name, flags in [("guest", {"public": True}), ("member", {"semi_public": True}), ("team", {})]:
            data = {"target": {"platform": "slack", "channel": name}, "config": flags}
            conn.execute("INSERT INTO sessions VALUES (?,?)", (name, json.dumps(data)))
            conn.execute("INSERT INTO turns VALUES (?,?,?,?)", (name, name, "completed", 8))
            parts = json.dumps([{"kind": "text", "text": f"actually {name}"}])
            conn.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?)",
                         (name, name, name, "completed", "user", "owner", parts, 3))
        conn.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?)",
                     ("collaborator", "team", "team", "completed", "user", "non-owner", '[{"kind":"text","text":"not owner evidence"}]', 4))
        conn.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?)",
                     ("pending", "other", "b", "queued", "user", "owner", "[]", 5))
        conn.execute("INSERT INTO sessions VALUES (?,?)", ("other", json.dumps({
            "target": {"platform": "slack", "channel": "team"}, "config": {},
        })))
        conn.execute("INSERT INTO turns VALUES (?,?,?,?)", ("b", "other", "running", None))
        conn.commit()

    import sys

    call = """
import json, sqlite3, sys
from contextlib import closing
from cortex.dreaming.deployment import configure
configure(sys.argv[1])
from cortex.dreaming.session_deltas import collect_session_deltas
snapshot = collect_session_deltas(
    mode='preference', since_ts=2, now=10,
    slack_visibility={'guest': False, 'member': True, 'team': True},
)

with closing(sqlite3.connect(sys.argv[2])) as conn:
    conn.execute("UPDATE inbox SET state='completed' WHERE item_id='pending'")
    conn.execute("UPDATE turns SET state='completed',finished=12 WHERE turn_id='b'")
    conn.commit()
followup = collect_session_deltas(mode='preference', since_ts=snapshot['max_ts'], now=13,
                                 slack_visibility={'team': True})
print(json.dumps([snapshot, followup]))
"""
    data, followup = json.loads(subprocess.check_output([sys.executable, "-c", call, str(cfg), str(db)]))
    assert 4 < data["max_ts"] < 5
    assert data["total_count"] == 1
    assert data["sessions"][0]["sample_inputs"] == ["actually team"]
    assert data["sessions"][0]["correction_hint"]
    assert [row["owner_input_ids"] for row in data["sessions"]] == [["team"]]
    assert [row["owner_input_ids"] for row in followup["sessions"]] == [["pending"]]


def test_scheduled_prompt_templates_are_host_owned(tmp_path):
    import sys

    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps({
        "version": 1,
        "prompts": {
            "sample": "Hello {name} on {day}",
        },
    }))
    call = """
import json, sys
from cortex.dreaming.deployment import configure, render_prompt
configure(sys.argv[1])
ok = render_prompt("sample", name="demo", day="2026-12-02")
missing = False
try:
    render_prompt("missing_template")
except KeyError:
    missing = True
print(json.dumps({"ok": ok, "missing": missing}))
"""
    res = json.loads(subprocess.check_output([sys.executable, "-c", call, str(cfg)]))
    assert res == {"ok": "Hello demo on 2026-12-02", "missing": True}


def test_preference_replays_actual_admission_and_report_day_after_midnight(tmp_path):
    import sys
    call = """
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import json, sys
from cortex.dreaming import deployment
root = Path(sys.argv[1])
values = dict(timezone='Asia/Shanghai', excluded_channels=[], channel_projects={}, path_projects={},
              project_state_dir=str(root), preference_state=str(root/'pref.json'),
              preference_entry='pref-dream-tick')
deployment.setting = lambda key, default=str(root): values.get(key, default)
from cortex.dreaming import preference_cli as cli
zone = ZoneInfo('Asia/Shanghai')
now = datetime(2026, 12, 2, 23, 59, tzinfo=zone)
cli.now_sh = lambda: now
cli.read_slack_channel_visibility = lambda: {}
cli.scan_drift = lambda: []
cli.count_pending_materials = lambda: 0
cli.dreaming_quota_gate = lambda model: {'allowed': True}
cli.resolve_last_run_session = lambda state: None
cli.collect_session_deltas = lambda **kw: {'total_count': 1, 'max_ts': kw['now'],
    'sessions': [{'session_id': 'work', 'correction_hint': False, 'owner_input_ids': ['in-1']}]}
calls = []
def dispatch(**request):
    calls.append(request)
    if len(calls) == 1:
        raise TimeoutError('Core accepted, caller did not read acknowledgement')
    return {'delivery_id': 'same', 'delivery_state': 'delivered'}
cli.dispatch_dreaming_turn = dispatch
try:
    cli.tick(dry_run=False, force=False)
except TimeoutError:
    pass
else:
    raise AssertionError('fixture did not interrupt after admission')
now = datetime(2026, 12, 3, 0, 1, tzinfo=zone)
cli.collect_session_deltas = lambda **kw: (_ for _ in ()).throw(AssertionError('reconstructed'))
result = cli.tick(dry_run=False, force=False)
state = cli.load_state(now.timestamp())
assert calls[0] == calls[1] and '2026-12-02' in calls[1]['prompt']
assert result['delivery_id'] == 'same'
assert list(state['runs_by_day']) == ['2026-12-02']
assert not state.get('pending_dispatch')
"""
    subprocess.run([sys.executable, "-c", call, str(tmp_path)], check=True)


def test_git_probe_limits_subdirectory_to_its_own_tree(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, "-c", "user.name=Test",
                        "-c", "user.email=test@example.org", *args], check=True)

    git("init", "-q")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inside = workspace / "inside.txt"
    inside.write_text("first")
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    outside = sibling / "outside.txt"
    outside.write_text("first")
    git("add", ".")
    git("commit", "-qm", "initial")
    job = DreamJobSpec(id="subtree", template="workspace-tidy", path=workspace)
    initial = PROBES["git"].inspect(job, {})
    assert initial.has_changes and [item["path"] for item in initial.items] == ["inside.txt"]
    assert initial.items[0]["age_seconds"] is not None

    outside.write_text("second")
    git("commit", "-qam", "outside only")
    external = PROBES["git"].inspect(job, initial.cursor)
    assert not external.has_changes and external.items == []

    inside.write_text("second")
    git("commit", "-qam", "inside only")
    internal = PROBES["git"].inspect(job, initial.cursor)
    assert internal.has_changes and [item["path"] for item in internal.items] == ["inside.txt"]
    assert internal.items[0]["age_seconds"] is not None
