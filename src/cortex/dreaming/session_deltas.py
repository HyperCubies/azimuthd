from __future__ import annotations

from .deployment import setting

from collections import defaultdict
from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import time

CORE_DB = Path(setting("core_db"))
MATERIAL_DB = Path(setting("material_db"))
SLACKCTL = Path(setting("slack_metadata_cli"))
EXCLUDED_CHANNELS = frozenset(setting("excluded_channels"))
OWNER_SLACK = setting("owner_slack")
OWNER_QQ = setting("owner_qq")  # Cortex continuity default, overridden by configured QQ owner
PROJECT_LIMIT = 25
CORRECTION = re.compile(r"不是|而是|不要|别再|纠正|改成|以后|应该|以后都|\bactually\b|\binstead\b", re.I)

CHANNEL_PROJECTS = setting("channel_projects")
PATH_PROJECTS = setting("path_projects")


def read_slack_channel_visibility() -> dict[str, bool]:
    """Read native metadata separately: Core Slack sessions omit config.public."""
    cp = subprocess.run([str(SLACKCTL), "list"], capture_output=True, text=True, timeout=20, check=True)
    payload = json.loads(cp.stdout)
    if not payload.get("ok") or "private" not in payload.get("visible_types", []):
        raise RuntimeError("Slack private-channel visibility unavailable")
    return {entry["id"]: entry["is_private"] for entry in payload["channels"]
            if isinstance(entry.get("is_private"), bool)}


def _read_only(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.4)
    db.row_factory = sqlite3.Row
    return db


def count_pending_materials(path: Path = MATERIAL_DB) -> int:
    if not path.is_file():
        return 0
    with closing(_read_only(path)) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preference_materials'").fetchone()
        return db.execute("SELECT count(*) FROM preference_materials WHERE status='pending'").fetchone()[0] if table else 0


def _project(workspace: str, channel: str) -> str:
    if channel in CHANNEL_PROJECTS:
        return CHANNEL_PROJECTS[channel]
    for prefix, name in PATH_PROJECTS.items():
        if prefix + "/" in workspace.rstrip("/") + "/":
            return name
    return setting("unclassified_project")


def _preview(parts: str) -> str:
    return " ".join(" ".join(part["text"].split())[:240] for part in json.loads(parts)
                    if part.get("kind") == "text" and isinstance(part.get("text"), str))[:240]


def _private(row: sqlite3.Row, visibility: dict[str, bool] | None) -> bool:
    channel, platform, public = row["channel"], row["platform"], row["public"]
    if public or row["semi_public"] or not channel or channel in EXCLUDED_CHANNELS:
        return False
    if platform == "slack":
        return visibility.get(channel) is True if visibility is not None else public == 0
    return platform == "qq" and public == 0


def _owner(row: sqlite3.Row) -> str:
    if row["platform"] == "slack":
        return row["owner"] or OWNER_SLACK
    owner = str(row["owner"] or "")
    return owner if owner.isdigit() else OWNER_QQ


_SESSION_FIELDS = """
    json_extract(s.data,'$.target.platform') AS platform,
    json_extract(s.data,'$.target.channel') AS channel,
    json_extract(s.data,'$.workspace') AS workspace,
    json_extract(s.data,'$.config.public') AS public,
    json_extract(s.data,'$.config.semi_public') AS semi_public,
    coalesce(json_extract(s.data,'$.config.qq_owner_user_id'),
             json_extract(s.data,'$.config.owner_user_id')) AS owner
"""
_PERSISTENT_SESSION = """
    s.session_id NOT LIKE 'companion:%' AND NOT coalesce(json_extract(s.data,'$.config.ephemeral'),0)
"""


def _persistent_input() -> str:
    return (f"i.kind='user' AND i.state='completed' AND t.state='completed' "
            f"AND {_PERSISTENT_SESSION}")


def collect_session_deltas(
    *, mode: str, since_ts: float, now: float | None = None, project: str | None = None,
    project_cursors: dict[str, float] | None = None, slack_visibility: dict[str, bool] | None = None,
    db_path: Path = CORE_DB, offset: int = 0, all_sessions_for: str | None = None,
) -> dict:
    """Read one bounded Core snapshot. The caller supplies native Slack visibility when available."""
    if mode not in {"preference", "project"} or offset < 0:
        raise ValueError("Expected preference/project mode and a nonnegative offset")
    now = time.time() if now is None else now
    project_cursors = project_cursors or {}
    start = min(since_ts, *project_cursors.values()) if project_cursors else since_ts
    if not all(math.isfinite(v) for v in (start, since_ts, now, *project_cursors.values())) or start > now:
        raise ValueError("Invalid Dreaming cursor window")
    groups: dict[str, list] = defaultdict(list)
    preference: list[dict] = []
    with closing(_read_only(db_path)) as db:
        db.execute("BEGIN")
        if mode == "preference":
            # One paging axis: Inbox creation time. Turn completion is a
            # qualification, not a second timestamp window.
            pending_rows = db.execute(f"""
                SELECT i.created,i.actor,{_SESSION_FIELDS}
                  FROM inbox i JOIN sessions s USING(session_id)
                  LEFT JOIN turns t ON t.turn_id=i.turn_id AND t.session_id=i.session_id
                 WHERE i.kind='user'
                   AND (i.state IN ('preparing','queued','staged','processing','unknown')
                        OR (i.state='completed' AND t.state IN ('running','presenting')))
                   AND i.created>? AND i.created<=? AND {_PERSISTENT_SESSION}
                 ORDER BY i.created
            """, (since_ts, now))
            for pending in pending_rows:
                if _private(pending, slack_visibility) and pending["actor"] == _owner(pending):
                    now = math.nextafter(pending["created"], -math.inf)
                    break

            owners = defaultdict(list)
            for row in db.execute(f"""
                SELECT i.session_id,i.item_id,i.created,i.actor,i.turn_id,i.parts,{_SESSION_FIELDS}
                  FROM inbox i JOIN sessions s USING(session_id)
                  JOIN turns t ON t.turn_id=i.turn_id AND t.session_id=i.session_id
                 WHERE {_persistent_input()} AND i.created>? AND i.created<=?
                 ORDER BY i.created DESC,i.item_id
            """, (since_ts, now)):
                if _private(row, slack_visibility) and row["actor"] == _owner(row):
                    owners[row["session_id"]].append(row)
            for sid, inputs in owners.items():
                newest = inputs[0]
                snippets = [_preview(row["parts"]) for row in inputs]
                preference.append(dict(
                    session_id=sid, platform=newest["platform"], channel=newest["channel"],
                    workspace=newest["workspace"] or "", latest_ts=newest["created"],
                    owner_turns=len({row["turn_id"] for row in inputs}),
                    owner_input_ids=[row["item_id"] for row in inputs],
                    sample_inputs=[text for text in snippets if text][:3],
                    correction_hint=any(CORRECTION.search(text) for text in snippets),
                ))
            return {"max_ts": now, "total_count": len(preference), "sessions": preference}
        recent = db.execute(f"""
            SELECT t.session_id, count(*) AS completed_turns, max(t.finished) AS latest_ts,
                   {_SESSION_FIELDS}
              FROM turns t JOIN sessions s USING(session_id)
             WHERE t.state='completed' AND t.finished>? AND t.finished<=?
               AND {_PERSISTENT_SESSION}
             GROUP BY t.session_id ORDER BY latest_ts DESC, t.session_id
        """, (start, now)).fetchall()
        for row in recent:
            sid, platform, channel = (row[k] for k in ("session_id", "platform", "channel"))
            if not _private(row, slack_visibility):
                continue
            workspace = row["workspace"] or ""
            item = dict(session_id=sid, platform=platform, channel=channel, workspace=workspace,
                        latest_ts=row["latest_ts"])
            group = _project(workspace, channel)
            if project and project != group:
                continue
            lower = project_cursors.get(group, since_ts)
            if row["latest_ts"] <= lower:
                continue
            base = """
                FROM inbox i JOIN turns t ON t.turn_id=i.turn_id AND t.session_id=i.session_id
               WHERE i.session_id=? AND i.state='completed' AND i.kind='user'
                 AND t.state='completed' AND t.finished>? AND t.finished<=?
            """
            completed_count = row["completed_turns"] if lower == start else db.execute(
                "SELECT count(*) FROM turns WHERE session_id=? AND state='completed' AND finished>? AND finished<=?",
                (sid, lower, now)).fetchone()[0]
            first = db.execute("SELECT i.parts " + base + " ORDER BY i.created, i.item_id LIMIT 1",
                               (sid, lower, now)).fetchone()
            groups[group].append({**item, "completed_turns": completed_count,
                                  "first_prompt": _preview(first["parts"]) if first else ""})
    def pack(rows: list) -> dict:
        return {"max_ts": now, "total_count": len(rows), "sessions": rows[offset:offset+PROJECT_LIMIT]}
    if project:
        return pack(groups[project])
    return {"max_ts": now, "projects": {name: ({**pack(rows), "sessions": rows} if name == all_sessions_for
                                               else pack(rows)) for name, rows in groups.items()}}
