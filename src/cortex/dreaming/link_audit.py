from __future__ import annotations

from .deployment import setting

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys

LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
DEFAULT_SCAN_ROOTS = setting("link_scan_roots")


def list_docs(repo: Path, docs_subdir: str = "docs") -> list[dict]:
    docs_dir = repo / docs_subdir
    if not docs_dir.is_dir():
        return []
    out = []
    for p in sorted(docs_dir.glob("*.md"), key=lambda x: x.lstat().st_mtime):
        if p.is_symlink():
            out.append({
                "name": p.name,
                "symlink_to": str(p.readlink()),
                "exists": p.exists(),
            })
            continue
        st = p.stat()
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        out.append({
            "name": p.name,
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "bytes": st.st_size,
            "lines": len(lines),
            "title": (lines[0] if lines else "")[:80],
        })
    return out


def check_links(
    repo: Path,
    index_files: list[str],
    scan_roots: tuple[str, ...],
    maxdepth: int,
    *,
    all_docs: bool = False,
) -> dict:
    broken_md: list[str] = []
    unindexed_docs: list[str] = []
    checked_md = 0

    targets: list[Path] = []
    seen_targets: set[Path] = set()
    for rel in index_files:
        doc = repo / rel
        if doc.is_file() and doc not in seen_targets:
            targets.append(doc)
            seen_targets.add(doc)

    if all_docs:
        docs_dir = repo / "docs"
        readme_index = docs_dir / "README.md"
        readme_text = readme_index.read_text(encoding="utf-8", errors="replace") if readme_index.is_file() else ""
        if docs_dir.is_dir():
            indexed_corpus = [readme_text]
            for sub_idx in sorted(docs_dir.glob("*/index.md")):
                rel_sub = sub_idx.relative_to(docs_dir).as_posix()
                if rel_sub in readme_text:
                    indexed_corpus.append(sub_idx.read_text(encoding="utf-8", errors="replace"))
            combined_index_text = "\n".join(indexed_corpus)
            for d in sorted(docs_dir.rglob("*.md")):
                if d not in seen_targets:
                    targets.append(d)
                    seen_targets.add(d)
                rel_doc = d.relative_to(docs_dir).as_posix()
                if readme_text and rel_doc != "README.md" and not rel_doc.endswith("/README.md"):
                    if rel_doc not in combined_index_text and d.name not in combined_index_text:
                        unindexed_docs.append(f"docs/{rel_doc}")
        tools_dir = repo / "tools"
        if tools_dir.is_dir():
            for pat in ("*/README.md", "*/PLUGIN.md"):
                for td in sorted(tools_dir.glob(pat)):
                    if td not in seen_targets:
                        targets.append(td)
                        seen_targets.add(td)

    for doc in targets:
        rel_label = doc.relative_to(repo).as_posix()
        raw_txt = doc.read_text(encoding="utf-8", errors="replace")
        clean_txt = INLINE_CODE_RE.sub("", FENCE_RE.sub("", raw_txt))
        for m in LINK_RE.finditer(clean_txt):
            tgt = m.group(2).strip()
            if tgt.startswith(("http://", "https://", "#", "mailto:", "conversation://", "app://", "repo://")):
                continue
            tgt_clean = tgt.split("#", 1)[0].strip()
            if tgt_clean.startswith("file://"):
                tgt_clean = tgt_clean[len("file://") :]
            if not tgt_clean or "<" in tgt_clean or "{" in tgt_clean:
                continue
            checked_md += 1
            p = Path(tgt_clean)
            if not p.is_absolute():
                p = doc.parent / p
            if not p.exists():
                broken_md.append(f"{rel_label} -> {tgt}")

    roots = [r for r in scan_roots if Path(r).exists()]
    pattern = f"*{repo.name}*"
    doc_syms: list[str] = []
    broken_syms: list[str] = []
    if roots:
        cp_docs = subprocess.run(
            ["find", *roots, "-maxdepth", str(maxdepth), "-type", "l", "-lname", f"*{repo}/docs/*", "-printf", "%p -> %l\n"],
            capture_output=True,
            text=True,
            check=False,
        )
        doc_syms = [ln for ln in cp_docs.stdout.splitlines() if ln.strip()]
        cp_broken = subprocess.run(
            ["find", *roots, "-maxdepth", str(maxdepth), "-xtype", "l", "-lname", pattern, "-printf", "%p -> %l\n"],
            capture_output=True,
            text=True,
            check=False,
        )
        broken_syms = [ln for ln in cp_broken.stdout.splitlines() if ln.strip()]

    return {
        "repo": str(repo),
        "checked_markdown_links": checked_md,
        "broken_markdown_links": broken_md,
        "unindexed_docs": unindexed_docs,
        "external_doc_symlinks": doc_syms,
        "broken_symlinks": broken_syms,
        "ok": not broken_md and not broken_syms and not unindexed_docs,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="只读盘点 docs/*.md 实况 mtime/体量/标题并校验索引 Markdown 链接与跨工作区软链完整性。"
    )
    ap.add_argument("--repo", default=setting("link_audit_repo"), help="目标仓库根目录（默认部署配置）")
    ap.add_argument("--index", action="append", default=None, help="需校验本地链接的 Markdown 相对路径（可重复；默认 docs/README.md、docs/infra-incidents.md、README.md）")
    ap.add_argument("--all-docs", action="store_true", help="扩展扫描全仓 docs/**/*.md、tools/*/{README,PLUGIN}.md 的本地死链及未入 docs/README.md 索引的孤儿文档")
    ap.add_argument("--list-docs", action="store_true", help="一并按 mtime 升序输出 docs/*.md 清单")
    ap.add_argument("--maxdepth", type=int, default=4, help="跨工作区软链 find 最大深度（默认 4，防遍历深层数据目录）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    index_files = args.index or ["docs/README.md", "docs/infra-incidents.md", "README.md"]
    report = check_links(repo, index_files, DEFAULT_SCAN_ROOTS, args.maxdepth, all_docs=args.all_docs)
    if args.list_docs:
        report["docs"] = list_docs(repo)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if args.list_docs:
            for d in report.get("docs", []):
                if "symlink_to" in d:
                    print(f"SYMLINK | {d['name']} -> {d['symlink_to']} (exists={d['exists']})")
                else:
                    print(f"{d['mtime']} | {d['bytes']:6d}B | {d['lines']:4d}L | {d['name']} | {d['title']}")
            print("---")
        print(
            f"repo={report['repo']} ok={report['ok']} "
            f"checked_md_links={report['checked_markdown_links']} "
            f"broken_md={len(report['broken_markdown_links'])} "
            f"unindexed_docs={len(report['unindexed_docs'])} "
            f"external_doc_syms={len(report['external_doc_symlinks'])} "
            f"broken_syms={len(report['broken_symlinks'])}"
        )
        for s in report["external_doc_symlinks"]:
            print(f"  doc_symlink: {s}")
        for u in report["unindexed_docs"]:
            print(f"  UNINDEXED_DOC: {u}")
        for b in report["broken_markdown_links"]:
            print(f"  BROKEN_MD: {b}")
        for b in report["broken_symlinks"]:
            print(f"  BROKEN_SYM: {b}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
