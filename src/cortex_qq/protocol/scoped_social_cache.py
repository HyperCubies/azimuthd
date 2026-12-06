"""Lease-bound social ledger CLI: bounded file access, no ambient maintenance."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from cortex.paths import deployment_workspace
from cortex.plugins.client import file_path
from .social_cache import MAX_IMAGE_CACHE_BYTES, SocialCache, build_cli_parser, run_cache_args


READ = frozenset({"query", "lookup", "query-media", "status"})
WRITE = frozenset({"mark-pushed", "mark-rejected", "record-media"})


class ScopedSocialCache(SocialCache):
    def __init__(self, workspace, *, write, gateway_db=None, group_id=None):
        super().__init__(workspace, gateway_db=gateway_db, group_id=group_id)
        self.write = write
        self.ledger_rel = self.ledger_dir.relative_to(self.workspace)

    @contextmanager
    def locked(self):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        fd = os.open(self.workspace, flags)
        lock = None
        try:
            for part in self.ledger_rel.parts:
                if self.write:
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass
                try:
                    nxt = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    yield []
                    return
                os.close(fd)
                fd = nxt
            mode = os.O_RDWR | os.O_CREAT if self.write else os.O_RDONLY
            try:
                lock = os.open(self.lock_path.name, mode | os.O_NOFOLLOW | os.O_NONBLOCK,
                               0o600, dir_fd=fd)
            except FileNotFoundError:
                # A read need not create scaffolding; atomic ledger records are
                # valid even if no writer has initialized the lock yet.
                pass
            if lock is not None:
                info = os.fstat(lock)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Invalid ledger lock")
                fcntl.flock(lock, fcntl.LOCK_EX if self.write else fcntl.LOCK_SH)
            yield self._read_rows_unlocked()
        finally:
            if lock is not None:
                os.close(lock)
            os.close(fd)

    @staticmethod
    def _read_jsonl_unlocked(path, required_keys):
        try:
            with file_path(path) as handle:
                rows = []
                for raw in handle:
                    try:
                        row = json.loads(raw)
                    except (UnicodeError, ValueError):
                        continue
                    if isinstance(row, dict) and all(row.get(key) for key in required_keys):
                        rows.append(row)
                return rows
        except FileNotFoundError:
            return []

    def _write_jsonl_unlocked(self, path, rows):
        if not self.write:
            raise PermissionError("This cache command is read-only")
        with file_path(path, "wb") as handle:
            for row in rows:
                handle.write((json.dumps(row, ensure_ascii=False) + "\n").encode())

    def _detail_file(self, relative):
        path = Path(relative)
        if len(path.parts) != 2 or path.parts[0] != "items" or path.suffix != ".json":
            raise ValueError("Invalid cached detail reference")
        return file_path(self.ledger_rel / path)

    def _detail_exists(self, relative):
        try:
            with self._detail_file(relative):
                return True
        except (OSError, ValueError, TypeError):
            return False

    def _read_detail_text(self, relative, *, errors="strict"):
        with self._detail_file(relative) as handle:
            return handle.read().decode("utf-8", errors=errors)

    def _read_subjects(self):
        with file_path("memory/profiles/subjects.json") as handle:
            return handle.read().decode("utf-8")

    def status(self, **_):
        with self.locked() as rows:
            return {
                "ledger_total": len(rows),
                "media_captions_total": len(self._read_media_captions_unlocked()),
                "pushed": sum(1 for row in rows if row.get("pushed")),
                "rejected": sum(1 for row in rows if row.get("rejected") and not row.get("pushed")),
            }


def main(argv=None):
    args = build_cli_parser(scoped=True).parse_args(argv)
    root = os.environ.get("CORTEX_PLUGIN_WORKSPACE")
    identity = os.environ.get("CORTEX_CALLER_CONTROLLER")
    if (
        not root
        or not identity
        or not identity.startswith("qq:")
        or not os.environ.get("CORTEX_TASK_TOKEN")
    ):
        print("工具不可用于当前会话", file=sys.stderr)
        return 2
    if args.command not in READ | WRITE:
        return 2
    workspace = Path(root)
    defaults = deployment_workspace("qq_social_cache_workspaces", workspace)
    group_id = identity.removeprefix("qq:")
    configured_group = str(defaults.get("group_id") or "").strip()
    if not group_id or not configured_group or configured_group != group_id:
        print("工具不可用于当前会话", file=sys.stderr)
        return 2
    args.no_reconcile = True
    try:
        if args.command == "record-media" and args.file_path:
            with file_path(args.file_path) as handle:
                if os.fstat(handle.fileno()).st_size > MAX_IMAGE_CACHE_BYTES:
                    raise ValueError("Image too large for the existing cache")
                args.sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
            args.file_path = ""
        cache = ScopedSocialCache(workspace, write=args.command in WRITE,
                                  gateway_db=defaults.get("gateway_db"), group_id=group_id)
        result = run_cache_args(cache, args)
    except (OSError, TypeError, ValueError):
        print("无法读取工作区内有效的缓存台账或媒体文件", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0
