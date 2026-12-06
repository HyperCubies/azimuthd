"""Small run-scoped query/decision tools shared by scheduled lanes."""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path

from ..files import atomic_write_json

MAINTENANCE_TOOLS = (
    "按需点读：cortex-code-view（代码符号与区段）、cortex-data-peek（结构化数据字段与样本）。\n"
    "长命令用 cortex-run-compact（保留完整日志、默认回传摘要）；数据库查询用 ro-sql（只读、按需投影）。"
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _cell(value):
    return str(value if value is not None else "").replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")


def tsv_page(rows, columns, *, offset=0, budget=8000, point_read=""):
    if not 0 <= offset <= len(rows) or budget < 512:
        raise ValueError("Invalid index offset or byte budget (minimum 512)")
    lines = ["\t".join(columns) + "\n"]
    used = len(lines[0].encode())
    end = offset
    for row in rows[offset:]:
        line = "\t".join(_cell(v) for v in row) + "\n"
        nbytes = len(line.encode())
        if used + nbytes > budget - 300:
            if end > offset:
                break
            # A compact ID remains selectable even when attributes are huge.
            line = _cell(row[0]) + "\t[long row; point-read by ID]\n"
            nbytes = len(line.encode())
        lines.append(line)
        end += 1
        used += nbytes
    return (f"# total={len(rows)} offset={offset} next_offset={end if end < len(rows) else '-'} "
            f"point_read={point_read}\n" + "".join(lines)).rstrip("\n")


def text_page(text, offset, budget):
    """Lossless UTF-8 paging over character offsets, with an explicit cursor."""
    if not 0 <= offset <= len(text) or budget < 512:
        raise ValueError("Invalid text offset or byte budget (minimum 512)")
    chunk = text[offset:].encode()[:budget].decode(errors="ignore")
    cursor = offset + len(chunk)
    return f"# total_chars={len(text)} offset={offset} next_offset={cursor if cursor < len(text) else '-'}\n{chunk}"


def add_page_args(parser, *, offset=True):
    if offset:
        parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--budget", type=int, default=8000)


def add_ledger_cli(sub):
    parser = sub.add_parser("workbench", help="Run-scoped decisions; does not advance business cursors")
    parser.add_argument("--file", type=Path, required=True, help="Run obs.json")
    parser.add_argument("action", choices=("record", "index", "get", "export"))
    parser.add_argument("--id")
    parser.add_argument("--status", choices=("pending", "done"))
    parser.add_argument("--evidence", action="append", help="References only, no copied source bodies")
    parser.add_argument("--decision")
    parser.add_argument("--todo")
    add_page_args(parser)


def _valid_entry(entry):
    return (
        isinstance(entry, dict) and entry.get("status") in ("pending", "done")
        and isinstance(entry.get("evidence"), list) and bool(entry["evidence"])
        and all(isinstance(ref, str) and ref.strip() for ref in entry["evidence"])
        and isinstance(entry.get("decision"), str) and bool(entry["decision"].strip())
        and (entry.get("todo") is None or isinstance(entry["todo"], str))
    )


def run_ledger(args):
    if args.file.name != "obs.json" or not args.file.is_file():
        raise ValueError("Expected an existing run obs.json")
    journal = args.file.with_name("workbench.json")
    read = lambda: read_json(journal) if journal.exists() else {}
    if args.action == "record":
        entry = {key: getattr(args, key) for key in ("status", "evidence", "decision", "todo")}
        if not args.id or not _valid_entry(entry):
            raise ValueError("Record requires id, status, evidence reference(s), and a decision")
        with journal.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = read()
            if data.get(args.id, {}).get("status") == "done" and data[args.id] != entry:
                raise ValueError("Completed entry is immutable; use a new decision ID for follow-up")
            data[args.id] = entry
            atomic_write_json(journal, data, mode=0o600)
        print("recorded", args.id)
        return
    data = read()
    if not isinstance(data, dict) or not all(_valid_entry(v) for v in data.values()):
        raise ValueError("Invalid workbench")
    if args.action == "export":
        print(json.dumps(data, ensure_ascii=False, sort_keys=True))
    elif args.action == "get":
        print(text_page(json.dumps(data[args.id], ensure_ascii=False, indent=2), args.offset, args.budget))
    else:
        rows = [(key, v["status"], v["evidence"][0]) for key, v in sorted(data.items())
                if args.status is None or args.status == v["status"]]
        print(tsv_page(rows, ("id", "status", "first_ref"), offset=args.offset, budget=args.budget,
                       point_read="workbench get --id ID"))
