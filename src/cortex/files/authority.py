from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat

def birth(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


class FileError(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


class PlatformRejected(FileError):
    """The platform returned a definite refusal, not a lost write response."""


def task_alive(context):
    """Task lifetime is distinct from a particular execution worker's lease."""
    with closing(sqlite3.connect(Path(context['db_path']).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if context['platform'] == 'slack':
            row = db.execute('select status from tasks where event_id=? and conversation=?',
                             (context['task_id'], context['conversation'])).fetchone()
        else:
            row = db.execute('select state from tasks where task_id=?', (context['task_id'],)).fetchone()
    return row is not None and row[0] in ('queued', 'running')


def active(context, *, allow_queued=False):
    if context.get("birth") is None or birth(context["pid"]) != context["birth"]:
        raise FileError("task_owner_exited", 410)
    with closing(sqlite3.connect(Path(context["db_path"]).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if context["platform"] == "slack":
            row = db.execute("""select t.status,t.channel,t.reply_thread from tasks t
                join execution_workers w on w.current_event=t.event_id and w.conversation=t.conversation
                where t.event_id=? and t.conversation=? and w.pid=? and w.state='running'""",
                (context["task_id"], context["conversation"], context["pid"])).fetchone()
            valid = row is not None and row["status"] == "running"
            if valid:
                valid = (row["channel"] == context["default_target"]["channel"] and
                         (row["reply_thread"] or None) == context["default_target"].get("thread_ts"))
        else:
            row = db.execute("select state,group_id from tasks where task_id=?", (context["task_id"],)).fetchone()
            valid = row is not None and row["state"] in (("queued", "running") if allow_queued else ("running",))
            if valid:
                valid = str(row["group_id"]) == str(context["default_target"]["group_id"])
    if not valid:
        raise FileError("task_not_active", 410)


def input_usage(context):
    if not context.get("public"):
        return 0
    with closing(sqlite3.connect(Path(context["db_path"]).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        total = sum(db.execute(f"select coalesce(sum(bytes),0) from {table} where task_id=?",
                               (context["task_id"],)).fetchone()[0]
                    for table in ("downloaded_attachments", "downloaded_history_media"))
        for row in db.execute("select request_json from deliveries where task_id=? and kind='artifact' and status='delivered'",
                              (context["task_id"],)):
            total += max(0, int(json.loads(row[0]).get("bytes") or 0))
    return total


def authorize_target(context, target):
    if context.get("public") and (target.get("platform") != "qq" or
            str(target.get("group_id")) != str(context["default_target"]["group_id"])):
        raise FileError("public_cross_target_denied", 403)


@contextmanager
def source_file(context, value):
    raw = Path(value)
    if not value:
        raise FileError("file_path_required")
    workspace = Path(context["workspace"]).resolve()
    path = raw if raw.is_absolute() else workspace / raw
    fd = None
    try:
        if context.get("public"):
            # Walk from an open workspace fd: symlink/rename races cannot switch
            # any parent to a host path after the check.
            try:
                parts = path.relative_to(workspace).parts
            except ValueError:
                raise FileError("public_path_outside_workspace", 403) from None
            if not parts or any(part in ("..", ".") for part in parts):
                raise FileError("public_path_outside_workspace", 403)
            fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
            for index, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if index < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileError("regular_file_required")
        yield Path(f"/proc/self/fd/{fd}"), info.st_size, path.name
    except OSError as exc:
        raise FileError("file_unavailable:" + type(exc).__name__, 403) from None
    finally:
        if fd is not None:
            os.close(fd)
