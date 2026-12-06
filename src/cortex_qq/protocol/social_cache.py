"""Unified workspace social cache, visited/pushed ledger, and safe staging GC."""
from __future__ import annotations

from cortex.paths import setting as deployment_setting
import argparse
import base64
from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Sequence
from zoneinfo import ZoneInfo

NOTE_PLATFORM = deployment_setting('QQ_SOCIAL_NOTE_PLATFORM', 'notes')
NOTE_DOMAIN = deployment_setting('QQ_SOCIAL_NOTE_DOMAIN', 'notes.example')
NOTE_SOURCE_URL = f'https://www.{NOTE_DOMAIN}/explore/'
ZONE = ZoneInfo("Asia/Shanghai")

SEARCH_CACHE_TTL_SECONDS = 1800  # 30 minutes
DETAIL_CACHE_TTL_SECONDS = 86400  # 24 hours
BILI_DETAIL_CACHE_TTL_SECONDS = 21600  # 6 hours
CURATED_TTL_DAYS = 7
LEDGER_RETENTION_DAYS = 90
MEDIA_CAPTION_RETENTION_DAYS = 90
MAX_LEDGER_ENTRIES = 2000
MAX_MEDIA_CAPTIONS = 5000
MAX_ITEM_FILES = 200
MAX_SEARCH_FILES = 100
MAX_IMAGE_CACHE_BYTES = 30 * 1024 * 1024
STAGING_MAX_AGE_SECONDS = 86400
RECONCILE_THROTTLE_SECONDS = 5.0
GC_THROTTLE_SECONDS = 1800.0

_LINE_PREFIX_RE = r"(?:[ \t]*(?:>|[-*+]|\d+[.)])[ \t]+)*"
_BOLD_OPT = r"(?:[*_`]{1,3})?"
_XHS_NOTE_BLOCK_RE = re.compile(
    rf"^{_LINE_PREFIX_RE}{_BOLD_OPT}标题{_BOLD_OPT}[：:]{_BOLD_OPT}[ \t]*(?P<title>[^\n]+?)[ \t]*\n+"
    rf"(?:[ \t]*\n)*{_LINE_PREFIX_RE}{_BOLD_OPT}作者{_BOLD_OPT}[：:]{_BOLD_OPT}[ \t]*(?P<author>[^\n]+)",
    re.MULTILINE,
)
_XHS_EXPLORE_URL_RE = re.compile(re.escape(NOTE_DOMAIN) + r"/explore/([0-9A-Za-z]{16,32})")
_BILI_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_EXTERNAL_URL_RE = re.compile(r"https?://[^\s<>\"'）】\]]+")
_BOLD_ENTITY_RE = re.compile(r"\*\*([^\n*]{2,36})\*\*")
_QUOTED_ENTITY_RE = re.compile(r"[「《【]([^」》】\n]{2,32})[」》】]")
_SHOP_HINT_RE = re.compile(
    r"(?:淘宝|天猫|京东|拼多多)?(?:老牌正统店|旗舰店|专门店|原创洋装|原创设计|大码女装|假发)?\s*"
    r"(?:搜|看|去)\s*[“\"「]?([^\s，。,；：（）()“”\"」\n]{2,24})[”\"」]?"
)
_NUMBERED_ITEM_RE = re.compile(r"(?:^|\n)\s*[1-9]\s*[)）.、]\s*([^\n]{2,60})")
_FACT_CHECK_HINT_RE = re.compile(r"(?:确实说过|不是谣言|辟谣|进行了调查|核实|查证|没有查到|实际情况|属实|假消息)")
_SHOP_REC_HINT_RE = re.compile(r"(?:淘宝|天猫|京东|专门店|旗舰店|洋装|套装|预算|现货|推荐|自搭|备选|价格|元|¥)")

_LEAKED_ADDR_CLAUSE_RE = re.compile(
    r"(?:(?:顶部|底部|页面)?地址栏|快递单|寄件|收件|收货人|详细)?"
    r"(?:露出|显示|包含|暴露)?(?:部分)?(?:收货|寄件|家庭|详细)?地址"
    r"(?:[：:]\s*|[“\"'])\s*[^”\"'\n，。,)]+(?:[”\"']|(?=[，。,)\n]|$))"
)
_LEAKED_PHONE_LABEL_RE = re.compile(r"(?:手机(?:号|号码)?|电话|联系方式|Tel)[：:\s]*(\+?86[-\s]?)?1[3-9]\d{9}")
_LEAKED_BARE_MOBILE_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\+?86[-\s]?)?1[3-9]\d{9}(?![A-Za-z0-9_])")
_LEAKED_ORDER_RE = re.compile(
    r"(?:订单(?:编号|号)?|交易(?:单号|号)?|快递(?:单号|号)?|运单(?:单号|号)?|商户单号|Order\s*(?:ID|No\.?))[：:\s#]*[A-Za-z0-9_-]{8,}",
    re.IGNORECASE,
)
_CAPTION_SOURCE_PRIORITY = {"live": 3, "dreaming": 3, "manual": 3, "reply_inferred": 1}
_EXCLUDED_IMAGE_DIR_PARTS = frozenset({"potato-cat", "memes", ".qq-image-delivery"})
_SOCIAL_IMAGE_DIR_MARKERS = ("/.social-image-cache/", "/.qq-derived/published-services/", "/.qq-derived/service-cache/")


from cortex.files import (
    atomic_write_bytes as _atomic_bytes,
    atomic_write_json as _atomic_json,
    sniff_image_mime_bytes,
)


def _strip_md_decorators(value: str | None, *, is_author: bool = False) -> str:
    text = str(value or "").strip()
    prev = None
    while text and text != prev:
        prev = text
        text = text.strip().strip("*_`~").strip()
        if len(text) >= 2 and (
            (text.startswith("《") and text.endswith("》"))
            or (text.startswith("「") and text.endswith("」"))
        ):
            text = text[1:-1].strip()
    if is_author and text.startswith("@"):
        text = text.lstrip("@").strip()
    return text


def _norm_text(value: str | None, *, is_author: bool = False) -> str:
    cleaned = _strip_md_decorators(value, is_author=is_author)
    return re.sub(r"\s+", " ", cleaned).casefold()


def normalize_author_title(author: str | None, title: str | None) -> str:
    na = _norm_text(author, is_author=True)
    nt = _norm_text(title, is_author=False)
    if not na or not nt:
        return ""
    return f"{na}||{nt}"


def format_cst(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), ZONE).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError, TypeError):
        return None


def _decode_xhs_ref(token: str, kind: str) -> dict[str, Any] | None:
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        raw = token.strip()
        payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("platform") != NOTE_PLATFORM or payload.get("kind") != kind:
        return None
    return payload


def decode_xhs_feed_ref(feed_ref: str) -> dict[str, str] | None:
    payload = _decode_xhs_ref(feed_ref, "feed")
    feed_id = str((payload or {}).get("feed_id") or "").strip()
    if not payload or not feed_id:
        return None
    return {"feed_id": feed_id, "xsec_token": str(payload.get("xsec_token") or "").strip()}


def decode_xhs_image_ref(image_ref: str) -> str | None:
    payload = _decode_xhs_ref(image_ref, "image")
    url = str((payload or {}).get("source_url") or "").strip()
    return url or None


def normalize_bili_target(target: str) -> tuple[str, str | None]:
    text = str(target or "").strip()
    m_bv = _BILI_BVID_RE.search(text)
    if m_bv:
        bvid = m_bv.group(1)
        return f"bili:{bvid}", bvid
    m_av = re.search(r"\bav(\d+)\b", text, re.IGNORECASE)
    if m_av:
        return f"bili:av{m_av.group(1)}", None
    if text.isdigit():
        return f"bili:av{text}", None
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"bili:url-{digest}", None


def _safe_item_filename(item_key: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", item_key).strip("._-")[:64] or "item"
    digest = hashlib.sha256(item_key.encode("utf-8")).hexdigest()[:10]
    return f"{slug}_{digest}.json"


_MIME_TO_IMAGE_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
}


def _sniff_image_ext(data: bytes, content_type: str = "") -> str:
    ext = _MIME_TO_IMAGE_EXT.get(sniff_image_mime_bytes(data[:32]))
    if ext:
        return ext
    ctype = (content_type or "").lower()
    for token, mapped in (("png", "png"), ("jpeg", "jpg"), ("jpg", "jpg"), ("webp", "webp"), ("gif", "gif")):
        if token in ctype:
            return mapped
    return "bin"


def _opened_inodes() -> set[tuple[int, int]]:
    result: set[tuple[int, int]] = set()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return result
    for proc in proc_root.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            for fd in (proc / "fd").iterdir():
                try:
                    st = fd.stat()
                    result.add((st.st_dev, st.st_ino))
                except OSError:
                    continue
        except OSError:
            continue
    return result


def _readable_file(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        p = Path(path)
        return p.is_file() and os.access(p, os.R_OK)
    except OSError:
        return False


def _in_flight_state(core_db: Path | None, group_id: str | None) -> tuple[set[str], float | None]:
    pending_paths: set[str] = set()
    active_started: float | None = None
    if not _readable_file(core_db):
        return pending_paths, active_started
    try:
        uri = Path(core_db).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as con:
            con.execute("PRAGMA query_only=ON")
            for (raw_parts,) in con.execute(
                "SELECT parts FROM deliveries WHERE state NOT IN ('delivered','delivery_failed','cancelled')"
            ):
                for part in json.loads(raw_parts or "[]"):
                    if isinstance(part, dict) and part.get("path"):
                        p = Path(part["path"])
                        if p.is_absolute():
                            try:
                                pending_paths.add(str(p.resolve()))
                            except OSError:
                                pending_paths.add(str(p))
            if group_id:
                row = con.execute(
                    """
                    SELECT MIN(started) FROM turns
                    WHERE (session_id GLOB ? OR session_id GLOB 'qq:obs:*')
                      AND state IN ('running', 'presenting')
                    """,
                    (f"qq:{group_id}*",),
                ).fetchone()
                if row and row[0] is not None:
                    active_started = float(row[0])
    except Exception:
        pass
    return pending_paths, active_started


def _clean_directory_files(
    root: Path,
    *,
    max_age_seconds: float,
    max_bytes: int | None,
    pending_paths: set[str],
    active_cutoff: float | None,
    live_inodes: set[tuple[int, int]],
    now: float,
    keep_paths: set[str] = frozenset(),
    keep_inodes: set[tuple[int, int]] = frozenset(),
) -> dict[str, int]:
    stats = {"files_removed": 0, "bytes_freed": 0}
    if not root.is_dir() or root.is_symlink():
        return stats
    directories: list[Path] = []
    survivors: list[tuple[Path, os.stat_result]] = []
    for path in root.rglob("*"):
        try:
            if path.is_symlink():
                continue
            if path.is_dir():
                directories.append(path)
                continue
            if not path.is_file():
                continue
            resolved = str(path.resolve())
            if resolved in pending_paths or resolved in keep_paths:
                continue
            st = path.stat()
            ino = (st.st_dev, st.st_ino)
            if ino in live_inodes or ino in keep_inodes:
                continue
            if active_cutoff is not None and st.st_mtime >= active_cutoff:
                continue
            if now - st.st_mtime > max_age_seconds:
                path.unlink()
                stats["files_removed"] += 1
                stats["bytes_freed"] += st.st_size
            else:
                survivors.append((path, st))
        except FileNotFoundError:
            continue
        except OSError:
            continue

    if max_bytes is not None and max_bytes >= 0 and survivors:
        total = sum(st.st_size for _, st in survivors)
        if total > max_bytes:
            survivors.sort(key=lambda pair: pair[1].st_mtime)
            for path, st in survivors:
                if total <= max_bytes:
                    break
                try:
                    path.unlink()
                    total -= st.st_size
                    stats["files_removed"] += 1
                    stats["bytes_freed"] += st.st_size
                except OSError:
                    continue

    for d in sorted(directories, key=lambda p: -len(p.parts)):
        try:
            d.rmdir()
        except OSError:
            pass
    return stats


def enrichment_enabled(group_id: str | None) -> bool:
    return bool(group_id) and str(group_id) in deployment_setting("QQ_ENRICHMENT_GROUP_IDS", "").split()


def sanitize_cache_text(text: str | None) -> str:
    """Redact accidentally exposed shipping addresses, phone numbers, or order IDs before persisting."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _LEAKED_ADDR_CLAUSE_RE.sub("[地址隐私已省略]", cleaned)
    cleaned = _LEAKED_ORDER_RE.sub("[订单隐私已省略]", cleaned)
    cleaned = _LEAKED_PHONE_LABEL_RE.sub("[联系方式已省略]", cleaned)
    cleaned = _LEAKED_BARE_MOBILE_RE.sub("[联系方式已省略]", cleaned)
    return cleaned


def _is_image_part(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    ptype = str(part.get("type") or "").strip()
    pkind = str(part.get("kind") or "").strip()
    return (
        ptype in {"image", "image_url"}
        or pkind == "image"
        or (ptype == "attachment" and str(part.get("mime_type") or "").startswith("image/"))
    )


def resolve_parts_media_index(
    parts: Sequence[Any] | None,
    *,
    media_index: int | None = None,
    sha256: str = "",
    raw_segment_index: int | None = None,
    message_id: str = "",
) -> tuple[int, str]:
    """Resolve 1-based media_index aligned with `qq_view._own_media_tokens` and return `(media_index, sha256)`."""
    clean_mid = str(message_id or "").strip()
    want_sha = str(sha256 or "").strip().lower()
    media_counter = 0
    media_entries: list[tuple[int, int, str, bool]] = []  # (raw_idx, media_idx_1b, sha, is_image)

    for raw_idx, part in enumerate(parts or ()):
        if not isinstance(part, dict):
            continue
        src_mid = str(part.get("source_message_id") or "").strip()
        if clean_mid and src_mid and src_mid != clean_mid:
            continue
        ptype = str(part.get("type") or "").strip()
        pkind = str(part.get("kind") or "").strip()
        is_image = _is_image_part(part)
        is_voice = ptype in {"voice", "qq_record"} or pkind == "voice"
        is_other_media = pkind in {"file", "video"} or (ptype == "attachment" and bool(pkind))
        if not (is_image or is_voice or is_other_media):
            continue
        media_counter += 1
        eff_idx = max(1, int(part.get("media_index") or media_counter))
        p_sha = str(part.get("sha256") or "").strip().lower()
        media_entries.append((raw_idx, eff_idx, p_sha, is_image))

    if want_sha:
        for _, eff_idx, p_sha, _ in media_entries:
            if p_sha and p_sha == want_sha:
                return eff_idx, p_sha

    if raw_segment_index is not None:
        # 1) Exact match against raw 0-based part index (profile_dreaming._extract_db_image_parts)
        for raw_idx, eff_idx, p_sha, _ in media_entries:
            if raw_idx == int(raw_segment_index):
                return eff_idx, p_sha or want_sha
        # 2) Fallback: image-ordinal 0-based index when DB parts exclude non-image segments
        img_entries = [e for e in media_entries if e[3]]
        if 0 <= int(raw_segment_index) < len(img_entries):
            _, eff_idx, p_sha, _ = img_entries[int(raw_segment_index)]
            return eff_idx, p_sha or want_sha

    if media_index is not None:
        want_idx = max(1, int(media_index))
        for _, eff_idx, p_sha, _ in media_entries:
            if eff_idx == want_idx:
                return want_idx, p_sha or want_sha
        return want_idx, want_sha

    img_entries = [e for e in media_entries if e[3]]
    if len(img_entries) == 1:
        _, eff_idx, p_sha, _ = img_entries[0]
        return eff_idx, p_sha or want_sha

    if raw_segment_index is not None:
        return max(1, int(raw_segment_index) + 1), want_sha
    return 1, want_sha


def _extract_delivered_social_signals(
    text: str,
    parts: Sequence[dict[str, Any]],
    *,
    allow_working: bool = False,
) -> dict[str, Any]:
    raw_text = str(text or "")
    notes: list[dict[str, str]] = []
    for m in _XHS_NOTE_BLOCK_RE.finditer(raw_text):
        title = _strip_md_decorators(m.group("title"), is_author=False)
        author = _strip_md_decorators(m.group("author"), is_author=True)
        if title and author:
            notes.append({"title": title, "author": author})
    xhs_ids = list(dict.fromkeys(_XHS_EXPLORE_URL_RE.findall(raw_text)))
    bvids = list(dict.fromkeys(_BILI_BVID_RE.findall(raw_text)))
    external_urls = [
        u.rstrip(".,;:!?")
        for u in _EXTERNAL_URL_RE.findall(raw_text)
        if f"{NOTE_DOMAIN}/explore/" not in u and not _BILI_BVID_RE.search(u)
    ]
    external_urls = list(dict.fromkeys(external_urls))
    image_shas: list[str] = []
    social_only_shas: list[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        raw_path = str(p.get("path") or "").strip()
        sha = ""
        is_excluded = False
        is_social_dir = False
        if p.get("kind") in {"image", "file"} and raw_path:
            img_path = Path(raw_path)
            if any(part in _EXCLUDED_IMAGE_DIR_PARTS for part in img_path.parts):
                is_excluded = True
            else:
                norm_p = img_path.as_posix()
                is_social_dir = any(marker in norm_p for marker in _SOCIAL_IMAGE_DIR_MARKERS)
                try:
                    if img_path.is_file() and img_path.stat().st_size <= MAX_IMAGE_CACHE_BYTES:
                        sha = hashlib.sha256(img_path.read_bytes()).hexdigest().lower()
                except OSError:
                    sha = ""
        if not is_excluded and not sha and p.get("sha256") and isinstance(p["sha256"], str):
            sha = p["sha256"].strip().lower()
        if sha and not is_excluded:
            image_shas.append(sha)
            if is_social_dir:
                social_only_shas.append(sha)

    working_item = (
        _extract_working_signal(
            raw_text,
            external_urls=external_urls,
            has_social_only=bool(notes or xhs_ids or bvids) and not external_urls,
        )
        if allow_working
        else None
    )
    return {
        "xhs_notes": notes,
        "xhs_ids": xhs_ids,
        "bvids": bvids,
        "external_urls": external_urls if allow_working else [],
        "working_item": working_item,
        "image_sha256s": list(dict.fromkeys(image_shas)),
        "social_image_sha256s": list(dict.fromkeys(social_only_shas)),
    }


def _extract_working_signal(
    raw_text: str,
    *,
    external_urls: Sequence[str] = (),
    has_social_only: bool = False,
) -> dict[str, Any] | None:
    clean = sanitize_cache_text(raw_text)
    if clean.startswith("[reply]"):
        clean = clean[len("[reply]"):].strip()
    if not clean or len(clean) < 70 and not external_urls:
        return None
    if has_social_only and not external_urls and not _SHOP_REC_HINT_RE.search(clean):
        return None

    numbered = [re.sub(r"\s+", " ", m.strip()) for m in _NUMBERED_ITEM_RE.findall(clean)]
    bold_entities = [_strip_md_decorators(b) for b in _BOLD_ENTITY_RE.findall(clean)]
    quoted_entities = [q.strip() for q in _QUOTED_ENTITY_RE.findall(clean)]
    shop_entities = [s.strip() for s in _SHOP_HINT_RE.findall(clean)]
    has_fact_check = bool(_FACT_CHECK_HINT_RE.search(clean)) and len(clean) >= 90
    has_rec = bool(
        (len(numbered) >= 2 and len(clean) >= 120)
        or (_SHOP_REC_HINT_RE.search(clean) and (bold_entities or numbered or external_urls) and len(clean) >= 100)
    )
    if not (has_rec or has_fact_check or external_urls or (len(clean) >= 180 and (bold_entities or quoted_entities))):
        return None

    if has_rec:
        kind = "recommendation"
    elif has_fact_check:
        kind = "fact_check"
    elif external_urls:
        kind = "link"
    else:
        kind = "working_note"

    tags: list[str] = [kind]
    for candidate in [*bold_entities, *quoted_entities, *shop_entities]:
        tok = re.sub(r"\s+", " ", candidate).strip("，。,；：、 ")
        if 2 <= len(tok) <= 32 and tok not in tags:
            tags.append(tok)
        if len(tags) >= 16:
            break

    first_line = next((ln.strip() for ln in clean.splitlines() if ln.strip()), clean)
    first_line = _strip_md_decorators(first_line)
    title = (first_line[:78] + "…") if len(first_line) > 80 else first_line
    compact = re.sub(r"\s+", " ", clean).strip()
    if bold_entities and len(compact) > 260:
        lead = " / ".join(dict.fromkeys(bold_entities[:6]))
        note = f"[{kind}] {lead} | {compact[:220]}…"
    else:
        note = (compact[:318] + "…") if len(compact) > 320 else compact

    return {
        "kind": kind,
        "title": title,
        "source_url": external_urls[0] if external_urls else "",
        "tags": tags,
        "note": note,
        "full_text": clean,
        "urls": list(external_urls),
    }


def _extract_receipt_message_ids(receipt: dict[str, Any], fallback_item: Any = None) -> list[str]:
    from cortex_qq.protocol.identities import extract_receipt_message_ids

    return extract_receipt_message_ids(receipt, fallback_item=fallback_item, normalize=False)


_README_CONTENT = """# 社媒多级工作缓存与推送台账（Social Cache）

- `index.jsonl`：轻量元数据索引，区分 `visited`（已访问/已查证）、`pushed`（已实际发到群里）与 `rejected`（广告/新闻/已排除）。
- `media-captions.jsonl`：群图片语义图注索引（`90` 天 / `5,000` 条上限，写入前自动脱敏地址/单号/手机号；通过 `record_media` / `query_media` 读写）。
- `items/`：受 TTL（原始详情 24 小时、整理笔记最长 7 天）和容量上限（200 条）约束的工作缓存详情。
- 推荐使用规则：
  - **推荐 / 定时推送**：`mode="recommend"`，跳过 `pushed=true` 和 `rejected=true`，优先复用 `visited=true` 且尚未推送的候选。
  - **用户点名 / 索引旧内容**：`mode="lookup"`，直接命中缓存并满足用户需求，不因已发过而拒绝。
- 维护入口：`published-services` MCP 的 `social_cache` 工具；宿主机 / 沙箱支持脚本时可用 `.venv/bin/python .qq-tools/social_cache.py --help`。
"""


class SocialCache:
    """Unified workspace-scoped social read cache + visited/pushed ledger."""

    def __init__(
        self,
        workspace: Path,
        *,
        core_db: Path | None = None,
        gateway_db: Path | None = None,
        group_id: str | None = None,
    ) -> None:
        self.workspace = Path(workspace)
        self.core_db = Path(core_db) if core_db else None
        self.gateway_db = Path(gateway_db) if gateway_db else None
        self.group_id = str(group_id).strip() if group_id else None

        self.ledger_dir = self.workspace / "reference" / "social-cache"
        self.index_path = self.ledger_dir / "index.jsonl"
        self.media_captions_path = self.ledger_dir / "media-captions.jsonl"
        self.items_dir = self.ledger_dir / "items"
        self.readme_path = self.ledger_dir / "README.md"
        self.lock_path = self.ledger_dir / ".cache.lock"

        self.service_cache_dir = self.workspace / ".qq-derived" / "service-cache"
        self.searches_dir = self.service_cache_dir / "searches"
        self.images_dir = self.service_cache_dir / "images"
        self.state_path = self.service_cache_dir / "state.json"

        self.published_derived_dir = self.workspace / ".qq-derived" / "published-services"
        self.social_staging_dir = self.workspace / ".social-image-cache"

    def _ensure_ledger_layout(self) -> None:
        self.ledger_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        self.items_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        if not self.readme_path.exists():
            _atomic_bytes(self.readme_path, _README_CONTENT.encode("utf-8"), mode=0o644)
        if not self.index_path.exists():
            _atomic_bytes(self.index_path, b"", mode=0o644)

    @contextmanager
    def locked(self):
        self._ensure_ledger_layout()
        with self.lock_path.open("a", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            rows = self._read_rows_unlocked()
            yield rows

    @staticmethod
    def _read_jsonl_unlocked(path: Path, required_keys: tuple[str, ...]) -> list[dict[str, Any]]:
        if not _readable_file(path):
            return []
        rows: list[dict[str, Any]] = []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and all(obj.get(k) for k in required_keys):
                rows.append(obj)
        return rows

    @staticmethod
    def _write_jsonl_unlocked(path: Path, rows: Sequence[dict[str, Any]]) -> None:
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        _atomic_bytes(path, text.encode("utf-8"), mode=0o644)

    def _read_rows_unlocked(self) -> list[dict[str, Any]]:
        return self._read_jsonl_unlocked(self.index_path, ("item_key",))

    def _write_rows_unlocked(self, rows: list[dict[str, Any]]) -> None:
        self._write_jsonl_unlocked(self.index_path, rows)

    def _read_media_captions_unlocked(self) -> list[dict[str, Any]]:
        return self._read_jsonl_unlocked(self.media_captions_path, ("caption_key", "caption"))

    def _write_media_captions_unlocked(self, rows: list[dict[str, Any]]) -> None:
        self._write_jsonl_unlocked(self.media_captions_path, rows)

    def _read_subjects(self) -> str:
        return (self.workspace / "memory" / "profiles" / "subjects.json").read_text(encoding="utf-8")

    def _load_subject_names(self) -> dict[str, str]:
        try:
            data = json.loads(self._read_subjects())
        except Exception:
            return {}
        names: dict[str, str] = {}
        for subj in data.get("subjects") or ():
            if not isinstance(subj, dict):
                continue
            cname = str(subj.get("canonical_name") or "").strip()
            pqq = str(subj.get("primary_qq") or "").strip()
            if cname and pqq:
                names[pqq] = cname
            for acc in subj.get("accounts") or ():
                if isinstance(acc, dict) and acc.get("qq") and cname:
                    names[str(acc["qq"]).strip()] = cname
        return names

    def _load_sticker_shas(self) -> set[str]:
        shas: set[str] = set()
        for path, is_sticker_index in (
            (self.workspace / "memory" / "materials" / "media-hash-index.jsonl", False),
            (self.workspace / "reference" / "potato-cat" / "index.jsonl", True),
        ):
            if not _readable_file(path):
                continue
            try:
                for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    kind = str(obj.get("kind") or "").strip().lower()
                    if not is_sticker_index and kind == "meaningful_image":
                        continue
                    sha = str(obj.get("sha256") or "").strip().lower()
                    if sha:
                        shas.add(sha)
            except (OSError, ValueError):
                continue
        return shas

    def _resolve_gateway_message_meta(
        self,
        message_id: str,
        media_index: int | None = None,
        *,
        sha256: str = "",
        raw_segment_index: int | None = None,
        con: sqlite3.Connection | None = None,
        subject_names: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        mid = str(message_id or "").strip()
        if not mid or not self.group_id:
            return {}
        row = None
        if con is not None:
            try:
                row = con.execute(
                    "SELECT id, sender_id, sender_name, timestamp, metadata FROM messages "
                    "WHERE chat_id=? AND message_id=? ORDER BY id DESC LIMIT 1",
                    (self.group_id, mid),
                ).fetchone()
            except sqlite3.Error:
                return {}
        elif _readable_file(self.gateway_db):
            try:
                uri = self.gateway_db.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as local_con:
                    local_con.row_factory = sqlite3.Row
                    local_con.execute("PRAGMA query_only=ON")
                    row = local_con.execute(
                        "SELECT id, sender_id, sender_name, timestamp, metadata FROM messages "
                        "WHERE chat_id=? AND message_id=? ORDER BY id DESC LIMIT 1",
                        (self.group_id, mid),
                    ).fetchone()
            except sqlite3.Error:
                return {}
        if row is None:
            return {}
        meta: dict[str, Any] = {}
        try:
            parsed = json.loads(row["metadata"] or "{}")
            if isinstance(parsed, dict):
                meta = parsed
        except ValueError:
            pass
        parts = meta.get("parts") if isinstance(meta.get("parts"), list) else []
        resolved_idx, resolved_sha = resolve_parts_media_index(
            parts,
            media_index=media_index,
            sha256=sha256,
            raw_segment_index=raw_segment_index,
            message_id=mid,
        )
        sid = str(row["sender_id"] or "").strip()
        sname = str(row["sender_name"] or "").strip()
        if sid:
            names = subject_names if subject_names is not None else self._load_subject_names()
            sname = names.get(sid, sname)
        ts = float(row["timestamp"] or 0)
        if ts > 1e11:
            ts /= 1000.0
        return {
            "row_id": int(row["id"]),
            "sender_id": sid,
            "sender_name": sname,
            "timestamp": ts or None,
            "media_index": resolved_idx,
            "sha256": resolved_sha,
        }

    def _upsert_media_caption_unlocked(
        self,
        cap_rows: list[dict[str, Any]],
        *,
        caption: str,
        message_id: str = "",
        media_index: int = 1,
        row_id: int | None = None,
        sender_id: str = "",
        sender_name: str = "",
        timestamp: float | None = None,
        sha256: str = "",
        tags: Sequence[str] = (),
        source: str = "live",
        now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        clean_cap = sanitize_cache_text(caption)
        if not clean_cap:
            raise ValueError("caption must not be empty")
        clean_mid = str(message_id or "").strip()
        eff_idx = max(1, int(media_index or 1))
        clean_sha = str(sha256 or "").strip().lower()
        if clean_mid:
            caption_key = f"{clean_mid}:{eff_idx}"
        elif clean_sha:
            caption_key = f"sha:{clean_sha}"
        else:
            raise ValueError("message_id or sha256 is required")

        eff_source = str(source or "live").strip() or "live"
        new_prio = _CAPTION_SOURCE_PRIORITY.get(eff_source, 2)
        clean_tags = list(dict.fromkeys(str(t).strip() for t in tags if isinstance(t, str) and t.strip()))

        existing = next((r for r in cap_rows if r.get("caption_key") == caption_key), None)
        if existing is None and clean_mid and clean_sha:
            existing = next(
                (r for r in cap_rows if r.get("message_id") == clean_mid and r.get("sha256") == clean_sha),
                None,
            )
            if existing is not None and new_prio >= _CAPTION_SOURCE_PRIORITY.get(str(existing.get("source") or ""), 2):
                existing["caption_key"] = caption_key
                existing["media_index"] = eff_idx
        if existing is None and clean_mid and clean_sha:
            existing = next(
                (r for r in cap_rows if r.get("caption_key") == f"sha:{clean_sha}"),
                None,
            )
            if existing is not None:
                existing["caption_key"] = caption_key

        if existing is None:
            rec = {
                "caption_key": caption_key,
                "message_id": clean_mid,
                "media_index": eff_idx,
                "row_id": int(row_id) if row_id is not None else None,
                "sender_id": str(sender_id or "").strip(),
                "sender_name": str(sender_name or "").strip(),
                "timestamp": float(timestamp) if timestamp else cur,
                "sha256": clean_sha,
                "caption": clean_cap,
                "tags": clean_tags,
                "source": eff_source,
                "updated_at": cur,
            }
            cap_rows.append(rec)
            return rec

        old_prio = _CAPTION_SOURCE_PRIORITY.get(str(existing.get("source") or ""), 2)
        if new_prio >= old_prio:
            existing["caption"] = clean_cap
            existing["source"] = eff_source
            existing["updated_at"] = cur
            existing["caption_key"] = caption_key
            existing["media_index"] = eff_idx
        if clean_mid:
            existing["message_id"] = clean_mid
        if row_id is not None:
            existing["row_id"] = int(row_id)
        if sender_id and not existing.get("sender_id"):
            existing["sender_id"] = str(sender_id).strip()
        if sender_name and (not existing.get("sender_name") or new_prio >= old_prio):
            existing["sender_name"] = str(sender_name).strip()
        if timestamp:
            existing["timestamp"] = float(timestamp)
        if clean_sha and not existing.get("sha256"):
            existing["sha256"] = clean_sha
        if clean_tags:
            merged_tags = list(existing.get("tags") or [])
            for t in clean_tags:
                if t not in merged_tags:
                    merged_tags.append(t)
            existing["tags"] = merged_tags
        return existing

    def record_media_batch(
        self,
        entries: Sequence[dict[str, Any]],
        *,
        remove_sticker_shas: Sequence[str] = (),
        now: float | None = None,
    ) -> dict[str, Any]:
        drop_shas = {str(s or "").strip().lower() for s in remove_sticker_shas if str(s or "").strip()}
        if not entries and not drop_shas:
            return {"recorded": 0, "pruned": 0, "items": []}

        subj_names = self._load_subject_names()
        ws_root = self.workspace.resolve()
        resolved_entries: list[dict[str, Any]] = []
        con = None
        if entries and self.group_id and _readable_file(self.gateway_db):
            try:
                uri = self.gateway_db.resolve().as_uri() + "?mode=ro"
                con = sqlite3.connect(uri, uri=True, timeout=3.0)
                con.row_factory = sqlite3.Row
                con.execute("PRAGMA query_only=ON")
            except sqlite3.Error:
                con = None

        try:
            for item in entries:
                clean_mid = str(item.get("message_id") or "").strip()
                clean_sha = str(item.get("sha256") or "").strip().lower()
                file_path = str(item.get("file_path") or "").strip()
                if file_path and not clean_sha:
                    try:
                        cand = Path(file_path)
                        cand_abs = (ws_root / cand).resolve() if not cand.is_absolute() else cand.resolve()
                        if (
                            cand_abs.is_relative_to(ws_root)
                            and not cand.is_symlink()
                            and cand_abs.is_file()
                            and cand_abs.stat().st_size <= MAX_IMAGE_CACHE_BYTES
                        ):
                            clean_sha = hashlib.sha256(cand_abs.read_bytes()).hexdigest().lower()
                    except OSError:
                        pass
                raw_seg = item.get("raw_segment_index")
                explicit_idx = item.get("media_index")
                parts = item.get("parts")
                eff_idx: int
                parts_sha = ""
                if parts:
                    eff_idx, parts_sha = resolve_parts_media_index(
                        parts,
                        media_index=int(explicit_idx) if explicit_idx is not None else None,
                        sha256=clean_sha,
                        raw_segment_index=int(raw_seg) if raw_seg is not None else None,
                        message_id=clean_mid,
                    )
                else:
                    eff_idx = max(1, int(explicit_idx or 1))

                gw_meta = (
                    self._resolve_gateway_message_meta(
                        clean_mid,
                        media_index=None if parts else (int(explicit_idx) if explicit_idx is not None else None),
                        sha256=clean_sha or parts_sha,
                        raw_segment_index=int(raw_seg) if (not parts and raw_seg is not None) else None,
                        con=con,
                        subject_names=subj_names,
                    )
                    if clean_mid
                    else {}
                )
                if not parts and gw_meta.get("media_index"):
                    eff_idx = int(gw_meta["media_index"])
                elif not parts and explicit_idx is None and raw_seg is not None:
                    eff_idx = max(1, int(raw_seg) + 1)

                row_id_val = item.get("row_id")
                eff_row_id = int(row_id_val) if row_id_val is not None else gw_meta.get("row_id")
                eff_sid = str(item.get("sender_id") or gw_meta.get("sender_id") or "").strip()
                raw_sname = str(item.get("sender_name") or gw_meta.get("sender_name") or "").strip()
                eff_sname = subj_names.get(eff_sid, raw_sname) if eff_sid else raw_sname
                ts_val = item.get("timestamp")
                eff_ts = ts_val if ts_val is not None else gw_meta.get("timestamp")
                eff_sha = clean_sha or parts_sha or str(gw_meta.get("sha256") or "")
                resolved_entries.append(
                    {
                        "caption": str(item.get("caption") or ""),
                        "message_id": clean_mid,
                        "media_index": eff_idx,
                        "row_id": eff_row_id,
                        "sender_id": eff_sid,
                        "sender_name": eff_sname,
                        "timestamp": eff_ts,
                        "sha256": eff_sha,
                        "tags": item.get("tags") or (),
                        "source": str(item.get("source") or "live"),
                    }
                )
        finally:
            if con is not None:
                con.close()

        recorded_items: list[dict[str, Any]] = []
        pruned = 0
        with self.locked():
            cap_rows = self._read_media_captions_unlocked()
            if drop_shas:
                kept_rows = [
                    r
                    for r in cap_rows
                    if not (
                        str(r.get("source") or "") == "reply_inferred"
                        and str(r.get("sha256") or "").strip().lower() in drop_shas
                    )
                ]
                pruned = len(cap_rows) - len(kept_rows)
                cap_rows = kept_rows
            for entry in resolved_entries:
                rec = self._upsert_media_caption_unlocked(
                    cap_rows,
                    caption=entry["caption"],
                    message_id=entry["message_id"],
                    media_index=entry["media_index"],
                    row_id=entry["row_id"],
                    sender_id=entry["sender_id"],
                    sender_name=entry["sender_name"],
                    timestamp=entry["timestamp"],
                    sha256=entry["sha256"],
                    tags=entry["tags"],
                    source=entry["source"],
                    now=now,
                )
                out = dict(rec)
                out["timestamp_cst"] = format_cst(out.get("timestamp"))
                recorded_items.append(out)
            if resolved_entries or pruned:
                self._write_media_captions_unlocked(cap_rows)
        return {"recorded": len(recorded_items), "pruned": pruned, "items": recorded_items}

    def record_media(
        self,
        *,
        caption: str,
        message_id: str = "",
        media_index: int = 1,
        row_id: int | None = None,
        sender_id: str = "",
        sender_name: str = "",
        timestamp: float | None = None,
        sha256: str = "",
        file_path: str = "",
        tags: Sequence[str] = (),
        source: str = "live",
        now: float | None = None,
    ) -> dict[str, Any]:
        batch = self.record_media_batch(
            [
                {
                    "caption": caption,
                    "message_id": message_id,
                    "media_index": media_index,
                    "row_id": row_id,
                    "sender_id": sender_id,
                    "sender_name": sender_name,
                    "timestamp": timestamp,
                    "sha256": sha256,
                    "file_path": file_path,
                    "tags": tags,
                    "source": source,
                }
            ],
            now=now,
        )
        return batch["items"][0]

    def query_media(
        self,
        *,
        q: str = "",
        sender_id: str = "",
        message_id: str = "",
        days: float | None = None,
        limit: int = 20,
        reconcile: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        if reconcile:
            self._maybe_reconcile_throttled()
        cur = time.time() if now is None else float(now)
        cutoff = cur - float(days) * 86400 if days is not None else None
        tokens = [t.casefold() for t in q.split() if t.strip()]
        want_sid = str(sender_id or "").strip()
        want_mid = str(message_id or "").strip()

        with self.locked():
            cap_rows = self._read_media_captions_unlocked()
            matches: list[dict[str, Any]] = []
            for r in cap_rows:
                if want_sid and str(r.get("sender_id") or "") != want_sid:
                    continue
                if want_mid and str(r.get("message_id") or "") != want_mid:
                    continue
                ts = float(r.get("timestamp") or r.get("updated_at") or 0)
                if cutoff is not None and ts < cutoff:
                    continue
                if tokens:
                    hay = " ".join(
                        [
                            str(r.get("caption") or ""),
                            str(r.get("sender_name") or ""),
                            str(r.get("sender_id") or ""),
                            str(r.get("message_id") or ""),
                            str(r.get("sha256") or ""),
                            " ".join(str(t) for t in (r.get("tags") or ())),
                        ]
                    ).casefold()
                    if not all(tok in hay for tok in tokens):
                        continue
                item = dict(r)
                item["timestamp_cst"] = format_cst(r.get("timestamp"))
                item["updated_at_cst"] = format_cst(r.get("updated_at"))
                matches.append(item)
            matches.sort(key=lambda r: float(r.get("timestamp") or r.get("updated_at") or 0), reverse=True)
            eff_limit = max(1, min(int(limit or 20), 200))
            return {
                "mode": "media",
                "matches": matches[:eff_limit],
                "total_matches": len(matches),
            }

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_state(self, state: dict[str, Any]) -> None:
        self.service_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        _atomic_json(self.state_path, state, mode=0o644)

    # ------------------------------------------------------------------
    # Search transport cache (.qq-derived/service-cache/searches/)
    # ------------------------------------------------------------------
    def _search_cache_path(self, platform: str, query_key: str) -> Path:
        digest = hashlib.sha256(f"{platform}\0{query_key}".encode("utf-8")).hexdigest()
        return self.searches_dir / f"{digest}.json"

    def get_search(
        self,
        platform: str,
        query_key: str,
        *,
        ttl_seconds: float = SEARCH_CACHE_TTL_SECONDS,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        path = self._search_cache_path(platform, query_key)
        if not path.is_file():
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        cached_at = float(doc.get("cached_at") or 0)
        cur = time.time() if now is None else float(now)
        if cur - cached_at > ttl_seconds:
            return None
        payload = doc.get("payload")
        if not isinstance(payload, dict):
            return None
        return {"cached_at": cached_at, "payload": payload}

    def put_search(
        self,
        platform: str,
        query_key: str,
        payload: dict[str, Any],
        *,
        now: float | None = None,
    ) -> Path:
        self.searches_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        path = self._search_cache_path(platform, query_key)
        cur = time.time() if now is None else float(now)
        _atomic_json(
            path,
            {"cached_at": cur, "platform": platform, "query_key": query_key, "payload": payload},
            mode=0o644,
        )
        return path

    # ------------------------------------------------------------------
    # Image byte cache (.qq-derived/service-cache/images/)
    # ------------------------------------------------------------------
    def _image_cache_paths(self, image_ref: str) -> tuple[str, Path, Path]:
        digest = hashlib.sha256(image_ref.encode("utf-8")).hexdigest()
        return digest, self.images_dir / f"{digest}.bin", self.images_dir / f"{digest}.meta.json"

    def get_image(
        self,
        image_ref: str,
        *,
        ttl_seconds: float = DETAIL_CACHE_TTL_SECONDS,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        digest, bin_path, meta_path = self._image_cache_paths(image_ref)
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            cached_at = float(meta.get("cached_at") or 0)
            cur = time.time() if now is None else float(now)
            if cur - cached_at > ttl_seconds:
                return None
            ext = str(meta.get("ext") or "bin")
            derived_path = self._materialize_image_output(bin_path, digest, ext, now=cur)
            os.utime(bin_path, (cur, cur))
            return {
                "cached_at": cached_at,
                "content_type": str(meta.get("content_type") or "application/octet-stream"),
                "sha256": str(meta.get("sha256") or ""),
                "ext": ext,
                "size_bytes": bin_path.stat().st_size,
                "file_path": str(derived_path),
            }
        except Exception:
            return None

    def _materialize_image_output(
        self, cache_bin: Path, ref_digest: str, ext: str, *, now: float | None = None
    ) -> Path:
        self.published_derived_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        target = self.published_derived_dir / f"img-{ref_digest[:16]}.{ext}"
        if target.exists():
            try:
                cur = time.time() if now is None else float(now)
                os.utime(target, (cur, cur))
                return target
            except OSError:
                pass
        try:
            if target.exists():
                target.unlink()
            os.link(cache_bin, target)
        except OSError:
            _atomic_bytes(target, cache_bin.read_bytes(), mode=0o644)
        return target

    def put_image(
        self,
        image_ref: str,
        data: bytes,
        *,
        content_type: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        digest, bin_path, meta_path = self._image_cache_paths(image_ref)
        ext = _sniff_image_ext(data, content_type)
        content_sha = hashlib.sha256(data).hexdigest()
        if len(data) <= MAX_IMAGE_CACHE_BYTES:
            self.images_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
            _atomic_bytes(bin_path, data, mode=0o644)
            _atomic_json(
                meta_path,
                {
                    "cached_at": cur,
                    "content_type": content_type or "application/octet-stream",
                    "sha256": content_sha,
                    "ext": ext,
                    "size_bytes": len(data),
                },
                mode=0o644,
            )
            derived = self._materialize_image_output(bin_path, digest, ext, now=cur)
        else:
            self.published_derived_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
            derived = self.published_derived_dir / f"img-{digest[:16]}.{ext}"
            _atomic_bytes(derived, data, mode=0o644)
        return {
            "cached_at": cur,
            "content_type": content_type or "application/octet-stream",
            "sha256": content_sha,
            "ext": ext,
            "size_bytes": len(data),
            "file_path": str(derived),
        }

    # ------------------------------------------------------------------
    # Item detail cache (reference/social-cache/items/)
    # ------------------------------------------------------------------
    def get_detail(
        self,
        item_key: str,
        *,
        variant: str = "default",
        ttl_seconds: float = DETAIL_CACHE_TTL_SECONDS,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        item_path = self.items_dir / _safe_item_filename(item_key)
        if not item_path.is_file():
            return None
        try:
            doc = json.loads(item_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        cur = time.time() if now is None else float(now)
        variants = doc.get("variants")
        if not isinstance(variants, dict):
            return None
        entry = variants.get(variant)
        if not isinstance(entry, dict):
            return None
        cached_at = float(entry.get("cached_at") or 0)
        expires_at = float(entry.get("expires_at") or (cached_at + ttl_seconds))
        if cur > expires_at or (cur - cached_at > ttl_seconds):
            return None
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return None
        try:
            os.utime(item_path, (cur, cur))
        except OSError:
            pass
        return {"cached_at": cached_at, "expires_at": expires_at, "payload": payload}

    def _upsert_row(
        self,
        rows: list[dict[str, Any]],
        *,
        item_key: str,
        platform: str,
        item_id: str,
        title: str = "",
        author: str = "",
        source_url: str = "",
        source_path: str = "",
        tags: Sequence[str] = (),
        note: str = "",
        image_sha256s: Sequence[str] = (),
        visited: bool = True,
        pushed: bool | None = None,
        pushed_at: float | None = None,
        message_ids: Sequence[str] = (),
        rejected: bool | None = None,
        skip_reason: str | None = None,
        detail_rel_path: str | None = None,
        detail_expires_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        norm_at = normalize_author_title(author, title)
        existing = next((r for r in rows if r.get("item_key") == item_key), None)
        if existing is None and item_id:
            existing = next(
                (r for r in rows if r.get("platform") == platform and r.get("item_id") == item_id),
                None,
            )
        if existing is None and norm_at:
            # Upgrade legacy fingerprint row (`xhs:fp-...`) into canonical item_key when discovered
            prefix = {NOTE_PLATFORM: "xhs", "bilibili": "bili"}.get(platform, platform)
            fp_row = next(
                (
                    r
                    for r in rows
                    if r.get("platform") == platform
                    and r.get("norm_author_title") == norm_at
                    and (
                        str(r.get("item_key") or "").startswith(f"{prefix}:fp-")
                        or str(r.get("item_key") or "").startswith(f"{platform}:fp-")
                    )
                ),
                None,
            )
            if fp_row is not None:
                fp_row["item_key"] = item_key
                fp_row["item_id"] = item_id or fp_row.get("item_id") or ""
                existing = fp_row

        if existing is None:
            existing = {
                "item_key": item_key,
                "platform": platform,
                "item_id": item_id,
                "title": title,
                "author": author,
                "norm_author_title": norm_at,
                "source_url": source_url,
                "visited": bool(visited),
                "visited_at": cur,
                "last_seen_at": cur,
                "visit_sources": [source_path] if source_path else [],
                "pushed": False,
                "pushed_at": None,
                "pushed_count": 0,
                "pushed_message_ids": [],
                "rejected": False,
                "skip_reason": "",
                "tags": list(dict.fromkeys(t.strip() for t in tags if isinstance(t, str) and t.strip())),
                "note": note.strip(),
                "image_sha256s": list(dict.fromkeys(s.strip().lower() for s in image_sha256s if s)),
                "detail_file": detail_rel_path,
                "detail_expires_at": detail_expires_at,
            }
            rows.append(existing)
        else:
            if platform and not existing.get("platform"):
                existing["platform"] = platform
            if item_id and not existing.get("item_id"):
                existing["item_id"] = item_id
            if title and (not existing.get("title") or len(title) >= len(existing["title"])):
                existing["title"] = title
            if author and not existing.get("author"):
                existing["author"] = author
            new_norm = normalize_author_title(existing.get("author"), existing.get("title"))
            if new_norm:
                existing["norm_author_title"] = new_norm
            if source_url:
                existing["source_url"] = source_url
            if visited:
                existing["visited"] = True
                existing.setdefault("visited_at", cur)
            existing["last_seen_at"] = max(float(existing.get("last_seen_at") or 0), cur)
            sources = list(existing.get("visit_sources") or [])
            if source_path and source_path not in sources:
                sources.append(source_path)
            existing["visit_sources"] = sources
            if tags:
                merged_tags = list(existing.get("tags") or [])
                for t in tags:
                    cleaned = t.strip() if isinstance(t, str) else ""
                    if cleaned and cleaned not in merged_tags:
                        merged_tags.append(cleaned)
                existing["tags"] = merged_tags
            if note and note.strip():
                existing["note"] = note.strip()
            if image_sha256s:
                merged_shas = list(existing.get("image_sha256s") or [])
                for s in image_sha256s:
                    cs = str(s).strip().lower()
                    if cs and cs not in merged_shas:
                        merged_shas.append(cs)
                existing["image_sha256s"] = merged_shas
            if detail_rel_path:
                existing["detail_file"] = detail_rel_path
            if detail_expires_at is not None:
                existing["detail_expires_at"] = max(
                    float(existing.get("detail_expires_at") or 0),
                    float(detail_expires_at),
                )

        if pushed is True:
            existing["pushed"] = True
            existing["rejected"] = False
            ts = float(pushed_at if pushed_at is not None else cur)
            prev_ts = existing.get("pushed_at")
            existing["pushed_at"] = max(float(prev_ts), ts) if prev_ts else ts
            mids = list(existing.get("pushed_message_ids") or [])
            added_new_mid = False
            for mid in message_ids:
                sm = str(mid).strip()
                if sm and sm not in mids:
                    mids.append(sm)
                    added_new_mid = True
            existing["pushed_message_ids"] = mids
            if not existing.get("pushed_count"):
                existing["pushed_count"] = 1
            elif added_new_mid:
                existing["pushed_count"] = int(existing.get("pushed_count") or 0) + 1
        elif pushed is False and not existing.get("pushed"):
            existing["pushed"] = False

        if rejected is True and not existing.get("pushed"):
            existing["rejected"] = True
            if skip_reason is not None:
                existing["skip_reason"] = skip_reason.strip()
        elif rejected is False:
            existing["rejected"] = False
            if skip_reason is not None:
                existing["skip_reason"] = skip_reason.strip()

        return existing

    def record_visit(
        self,
        item_key: str,
        *,
        platform: str,
        item_id: str,
        title: str = "",
        author: str = "",
        source_url: str = "",
        source_path: str = "reply",
        tags: Sequence[str] = (),
        note: str = "",
        image_sha256s: Sequence[str] = (),
        detail_payload: dict[str, Any] | None = None,
        variant: str = "default",
        detail_ttl_seconds: float = DETAIL_CACHE_TTL_SECONDS,
        pushed: bool | None = None,
        message_ids: Sequence[str] = (),
        now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        max_ttl = CURATED_TTL_DAYS * 86400
        eff_ttl = min(max(60.0, float(detail_ttl_seconds)), float(max_ttl))
        expires_at = cur + eff_ttl if detail_payload is not None else None
        rel_path: str | None = None

        with self.locked() as rows:
            if detail_payload is not None:
                fname = _safe_item_filename(item_key)
                item_path = self.items_dir / fname
                rel_path = f"items/{fname}"
                existing_doc: dict[str, Any] = {}
                if item_path.is_file():
                    try:
                        loaded = json.loads(item_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            existing_doc = loaded
                    except Exception:
                        existing_doc = {}
                variants = existing_doc.get("variants")
                if not isinstance(variants, dict):
                    variants = {}
                variants[variant] = {
                    "cached_at": cur,
                    "expires_at": expires_at,
                    "payload": detail_payload,
                }
                doc = {
                    "item_key": item_key,
                    "platform": platform,
                    "item_id": item_id,
                    "title": title or existing_doc.get("title") or "",
                    "author": author or existing_doc.get("author") or "",
                    "source_url": source_url or existing_doc.get("source_url") or "",
                    "updated_at": cur,
                    "variants": variants,
                }
                _atomic_json(item_path, doc, mode=0o644)

            row = self._upsert_row(
                rows,
                item_key=item_key,
                platform=platform,
                item_id=item_id,
                title=title,
                author=author,
                source_url=source_url,
                source_path=source_path,
                tags=tags,
                note=note,
                image_sha256s=image_sha256s,
                visited=True,
                pushed=pushed,
                message_ids=message_ids,
                detail_rel_path=rel_path,
                detail_expires_at=expires_at,
                now=cur,
            )
            self._write_rows_unlocked(rows)
            return dict(row)

    def register_image_refs(self, item_key: str, image_refs: Sequence[str]) -> list[str]:
        ref_hashes = [
            hashlib.sha256(str(ref).encode("utf-8")).hexdigest()[:16]
            for ref in image_refs
            if str(ref or "").strip()
        ]
        if not ref_hashes or not item_key:
            return []
        map_path = self.service_cache_dir / "image-ref-map.json"
        self.service_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        try:
            cur = json.loads(map_path.read_text(encoding="utf-8")) if map_path.is_file() else {}
            if not isinstance(cur, dict):
                cur = {}
        except Exception:
            cur = {}
        for rh in ref_hashes:
            cur[rh] = item_key
        if len(cur) > 2000:
            for old_k in list(cur.keys())[: len(cur) - 2000]:
                cur.pop(old_k, None)
        _atomic_json(map_path, cur, mode=0o644)
        return ref_hashes

    def link_image_ref(self, image_ref: str, sha256: str) -> dict[str, Any] | None:
        if not image_ref or not sha256:
            return None
        map_path = self.service_cache_dir / "image-ref-map.json"
        if not map_path.is_file():
            return None
        try:
            cur = json.loads(map_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(cur, dict):
            return None
        ref_hash = hashlib.sha256(image_ref.encode("utf-8")).hexdigest()[:16]
        item_key = cur.get(ref_hash)
        if not item_key:
            return None
        return self.link_images_to_item(str(item_key), [sha256])

    def link_images_to_item(
        self,
        item_key: str,
        image_sha256s: Sequence[str],
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean = [str(s).strip().lower() for s in image_sha256s if str(s).strip()]
        if not clean:
            return None
        cur = time.time() if now is None else float(now)
        with self.locked() as rows:
            row = next((r for r in rows if r.get("item_key") == item_key), None)
            if row is None:
                return None
            shas = list(row.get("image_sha256s") or [])
            changed = False
            for s in clean:
                if s not in shas:
                    shas.append(s)
                    changed = True
            if changed:
                row["image_sha256s"] = shas
                row["last_seen_at"] = max(float(row.get("last_seen_at") or 0), cur)
                self._write_rows_unlocked(rows)
            return dict(row)

    def _record_ledger_mark(
        self, item_key: str, *, via: str = "manual", title: str = "", author: str = "",
        platform: str = "", item_id: str = "", source_url: str = "", tags: Sequence[str] = (),
        note: str = "", image_sha256s: Sequence[str] = (), pushed: bool | None = None,
        pushed_at: float | None = None, message_ids: Sequence[str] = (),
        rejected: bool | None = None, skip_reason: str | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        if ":" in item_key:
            prefix, rest = item_key.split(":", 1)
            platform = platform or {"xhs": NOTE_PLATFORM, "bili": "bilibili"}.get(prefix, prefix)
            item_id = item_id or rest
        with self.locked() as rows:
            row = self._upsert_row(
                rows, item_key=item_key, platform=platform or "curated", item_id=item_id or item_key,
                title=title, author=author, source_url=source_url, source_path=via, tags=tags,
                note=note, image_sha256s=image_sha256s, visited=True, pushed=pushed,
                pushed_at=cur if pushed and pushed_at is None else pushed_at,
                message_ids=message_ids, rejected=rejected, skip_reason=skip_reason, now=cur,
            )
            self._write_rows_unlocked(rows)
            return dict(row)

    def mark_pushed(
        self, item_key: str, *, message_ids: Sequence[str] = (), image_sha256s: Sequence[str] = (),
        via: str = "manual", title: str = "", author: str = "", platform: str = "", item_id: str = "",
        source_url: str = "", tags: Sequence[str] = (), note: str = "", now: float | None = None,
    ) -> dict[str, Any]:
        return self._record_ledger_mark(
            item_key, via=via, title=title, author=author, platform=platform, item_id=item_id,
            source_url=source_url, tags=tags, note=note, image_sha256s=image_sha256s,
            pushed=True, message_ids=message_ids, now=now,
        )

    def mark_rejected(
        self, item_key: str, *, skip_reason: str, title: str = "", author: str = "", platform: str = "",
        item_id: str = "", source_url: str = "", tags: Sequence[str] = (), note: str = "",
        via: str = "manual", now: float | None = None,
    ) -> dict[str, Any]:
        return self._record_ledger_mark(
            item_key, via=via, title=title, author=author, platform=platform, item_id=item_id,
            source_url=source_url, tags=tags, note=note, rejected=True, skip_reason=skip_reason, now=now,
        )

    # ------------------------------------------------------------------
    # Matching & annotation
    # ------------------------------------------------------------------
    @staticmethod
    def _build_lookup_maps(
        rows: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        by_key: dict[str, dict[str, Any]] = {}
        by_author_title: dict[tuple[str, str], dict[str, Any]] = {}
        by_sha: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            key = str(r.get("item_key") or "")
            if key:
                by_key[key] = r
            plat = str(r.get("platform") or "")
            norm_at = str(r.get("norm_author_title") or "")
            if plat and norm_at:
                prev = by_author_title.get((plat, norm_at))
                if prev is None or (r.get("pushed") and not prev.get("pushed")):
                    by_author_title[(plat, norm_at)] = r
            for sha in r.get("image_sha256s") or ():
                if sha:
                    by_sha.setdefault(str(sha).lower(), []).append(r)
        return by_key, by_author_title, by_sha

    @staticmethod
    def _match_row(
        by_key: dict[str, dict[str, Any]],
        by_author_title: dict[tuple[str, str], dict[str, Any]],
        *,
        platform: str,
        item_key: str,
        author: str = "",
        title: str = "",
    ) -> dict[str, Any] | None:
        row = by_key.get(item_key)
        if row is not None:
            return row
        norm_at = normalize_author_title(author, title)
        if norm_at:
            return by_author_title.get((platform, norm_at))
        return None

    def annotate_items(self, platform: str, items: Sequence[dict[str, Any]]) -> dict[str, Any]:
        self._maybe_reconcile_throttled()
        with self.locked() as rows:
            by_key, by_author_title, _ = self._build_lookup_maps(rows)
            already_pushed: list[dict[str, Any]] = []
            visited_unpushed: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []
            new_count = 0
            for it in items:
                if not isinstance(it, dict):
                    continue
                if platform == NOTE_PLATFORM:
                    item_id = str(it.get("feed_id") or "").strip()
                    item_key = f"xhs:{item_id}" if item_id else ""
                    author = str(((it.get("author") or {}).get("nickname") if isinstance(it.get("author"), dict) else it.get("author")) or "").strip()
                    title = str(it.get("title") or "").strip()
                else:
                    item_id = str(it.get("bvid") or it.get("item_id") or "").strip()
                    item_key = f"bili:{item_id}" if item_id else ""
                    author = str(it.get("author") or "").strip()
                    title = str(it.get("title") or "").strip()
                row = self._match_row(
                    by_key,
                    by_author_title,
                    platform=platform,
                    item_key=item_key,
                    author=author,
                    title=title,
                )
                if row is None:
                    new_count += 1
                    continue
                entry = {
                    "item_key": row.get("item_key"),
                    "item_id": item_id or row.get("item_id"),
                    "title": title or row.get("title"),
                    "author": author or row.get("author"),
                }
                if row.get("pushed"):
                    entry["pushed_at_cst"] = format_cst(row.get("pushed_at"))
                    already_pushed.append(entry)
                elif row.get("rejected"):
                    entry["skip_reason"] = row.get("skip_reason") or ""
                    rejected.append(entry)
                else:
                    entry["visited_at_cst"] = format_cst(row.get("visited_at"))
                    if row.get("note"):
                        entry["note"] = row["note"]
                    visited_unpushed.append(entry)
            return {
                "total": len(items),
                "already_pushed": already_pushed,
                "visited_unpushed": visited_unpushed,
                "rejected": rejected,
                "new_count": new_count,
            }

    def check_item_status(
        self,
        *,
        item_key: str,
        platform: str,
        author: str = "",
        title: str = "",
    ) -> dict[str, Any]:
        self._maybe_reconcile_throttled()
        with self.locked() as rows:
            by_key, by_author_title, _ = self._build_lookup_maps(rows)
            row = self._match_row(
                by_key,
                by_author_title,
                platform=platform,
                item_key=item_key,
                author=author,
                title=title,
            )
            if row is None:
                return {"visited": False, "pushed": False, "rejected": False}
            return {
                "item_key": row.get("item_key"),
                "visited": bool(row.get("visited")),
                "visited_at_cst": format_cst(row.get("visited_at")),
                "pushed": bool(row.get("pushed")),
                "pushed_at_cst": format_cst(row.get("pushed_at")),
                "pushed_count": int(row.get("pushed_count") or 0),
                "rejected": bool(row.get("rejected")),
                "skip_reason": row.get("skip_reason") or "",
                "note": row.get("note") or "",
            }

    # ------------------------------------------------------------------
    # Query & Lookup (user-facing recommendation vs indexing)
    # ------------------------------------------------------------------
    def _detail_exists(self, relative: str) -> bool:
        return (self.ledger_dir / relative).is_file()

    def _read_detail_text(self, relative: str, *, errors: str = "strict") -> str:
        path = self.ledger_dir / relative
        if not path.is_file():
            raise FileNotFoundError(relative)
        return path.read_text(encoding="utf-8", errors=errors)

    def _decorate_row(self, row: dict[str, Any], *, now: float) -> dict[str, Any]:
        out = dict(row)
        out["visited_at_cst"] = format_cst(row.get("visited_at"))
        out["pushed_at_cst"] = format_cst(row.get("pushed_at"))
        out["last_seen_at_cst"] = format_cst(row.get("last_seen_at"))
        rel = row.get("detail_file")
        exp = float(row.get("detail_expires_at") or 0)
        detail_valid = bool(rel and exp > now and self._detail_exists(rel))
        out["detail_cached"] = detail_valid
        if detail_valid and rel:
            out["detail_path"] = str((self.ledger_dir / rel))
        return out

    def query(
        self,
        *,
        q: str = "",
        platform: str | None = None,
        mode: str = "recommend",
        tags: Sequence[str] = (),
        limit: int = 30,
        reconcile: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        if mode not in {"recommend", "lookup", "all"}:
            raise ValueError("mode must be recommend, lookup, or all")
        if reconcile:
            self._maybe_reconcile_throttled()
        cur = time.time() if now is None else float(now)
        tokens = [t.casefold() for t in q.split() if t.strip()]
        want_tags = {t.strip().casefold() for t in tags if t.strip()}

        with self.locked() as rows:
            matched: list[dict[str, Any]] = []
            pushed_all: list[dict[str, Any]] = []
            rejected_all: list[dict[str, Any]] = []
            for r in rows:
                if platform and r.get("platform") != platform:
                    continue
                if mode == "recommend" and platform is None and r.get("platform") == "working":
                    continue
                row_tags = {str(t).casefold() for t in (r.get("tags") or ())}
                if want_tags and not (want_tags <= row_tags):
                    continue
                if tokens:
                    hay = " ".join(
                        [
                            str(r.get("item_key") or ""),
                            str(r.get("item_id") or ""),
                            str(r.get("title") or ""),
                            str(r.get("author") or ""),
                            str(r.get("note") or ""),
                            str(r.get("source_url") or ""),
                            " ".join(str(t) for t in (r.get("tags") or ())),
                        ]
                    ).casefold()
                    hit = all(tok in hay for tok in tokens)
                    if not hit and mode == "lookup" and r.get("detail_file"):
                        exp = float(r.get("detail_expires_at") or 0)
                        if exp > cur:
                            try:
                                dtext = self._read_detail_text(str(r["detail_file"]), errors="ignore").casefold()
                                hit = all(tok in dtext for tok in tokens)
                            except (OSError, ValueError):
                                hit = False
                    if not hit:
                        continue
                dec = self._decorate_row(r, now=cur)
                matched.append(dec)

            matched.sort(key=lambda r: float(r.get("last_seen_at") or 0), reverse=True)
            if mode == "recommend":
                for r in rows:
                    if platform and r.get("platform") != platform:
                        continue
                    if platform is None and r.get("platform") == "working":
                        continue
                    if r.get("pushed"):
                        pushed_all.append(
                            {
                                "item_key": r.get("item_key"),
                                "item_id": r.get("item_id"),
                                "title": r.get("title"),
                                "author": r.get("author"),
                                "pushed_at_cst": format_cst(r.get("pushed_at")),
                                "image_sha256s": r.get("image_sha256s") or [],
                            }
                        )
                    elif r.get("rejected"):
                        rejected_all.append(
                            {
                                "item_key": r.get("item_key"),
                                "item_id": r.get("item_id"),
                                "title": r.get("title"),
                                "skip_reason": r.get("skip_reason") or "",
                            }
                        )
                candidates = [
                    r for r in matched if not r.get("pushed") and not r.get("rejected")
                ][:limit]
                pushed_all.sort(
                    key=lambda r: str(r.get("pushed_at_cst") or ""),
                    reverse=True,
                )
                return {
                    "mode": "recommend",
                    "candidates": candidates,
                    "pushed_skip_list": pushed_all[: max(limit, 50)],
                    "rejected_skip_list": rejected_all[:limit],
                    "counts": {
                        "total_ledger": len(rows),
                        "unpushed_visited_candidates": len(
                            [r for r in matched if not r.get("pushed") and not r.get("rejected")]
                        ),
                        "pushed": len(pushed_all),
                        "rejected": len(rejected_all),
                    },
                }
            if mode == "lookup":
                return {
                    "mode": "lookup",
                    "matches": matched[:limit],
                    "total_matches": len(matched),
                }
            return {
                "mode": "all",
                "items": matched[:limit],
                "total_matches": len(matched),
            }

    def lookup(
        self,
        *,
        item_key: str = "",
        item_id: str = "",
        author: str = "",
        title: str = "",
        reconcile: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        if reconcile:
            self._maybe_reconcile_throttled()
        cur = time.time() if now is None else float(now)
        q_author = _norm_text(author, is_author=True)
        q_title = _norm_text(title, is_author=False)
        norm_at = normalize_author_title(author, title)
        with self.locked() as rows:
            found = None
            matches: list[dict[str, Any]] = []
            if item_key:
                found = next((r for r in rows if r.get("item_key") == item_key), None)
            if found is None and item_id:
                found = next((r for r in rows if r.get("item_id") == item_id), None)
            if found is None and norm_at:
                found = next((r for r in rows if r.get("norm_author_title") == norm_at), None)
            if found is None and (q_author or q_title):
                scored: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
                for r in rows:
                    ra = _norm_text(r.get("author"), is_author=True)
                    rt = _norm_text(r.get("title"), is_author=False)
                    if q_author and q_author not in ra:
                        continue
                    if q_title and q_title not in rt:
                        continue
                    exact = int((not q_author or ra == q_author) and (not q_title or rt == q_title))
                    pushed_score = 1 if r.get("pushed") else 0
                    ts = float(r.get("pushed_at") or r.get("last_seen_at") or 0)
                    scored.append(((exact, pushed_score, ts), r))
                scored.sort(key=lambda pair: pair[0], reverse=True)
                matches = [pair[1] for pair in scored]
                if matches:
                    found = matches[0]
            if found is None:
                return {"found": False}
            dec = self._decorate_row(found, now=cur)
            detail_payload = None
            if dec.get("detail_cached") and dec.get("detail_path"):
                try:
                    detail_payload = json.loads(self._read_detail_text(dec["detail_file"]))
                except Exception:
                    detail_payload = None
            out: dict[str, Any] = {"found": True, "item": dec, "detail": detail_payload}
            if len(matches) > 1:
                out["other_matches"] = [self._decorate_row(r, now=cur) for r in matches[1:10]]
            return out

    def status(self, *, reconcile: bool = True, now: float | None = None) -> dict[str, Any]:
        if reconcile:
            self._maybe_reconcile_throttled()
        cur = time.time() if now is None else float(now)
        with self.locked() as rows:
            cap_rows = self._read_media_captions_unlocked()
            pushed = sum(1 for r in rows if r.get("pushed"))
            rejected = sum(1 for r in rows if r.get("rejected") and not r.get("pushed"))
            visited_unpushed = sum(1 for r in rows if not r.get("pushed") and not r.get("rejected"))
            detail_files = list(self.items_dir.glob("*.json")) if self.items_dir.is_dir() else []
            search_files = list(self.searches_dir.glob("*.json")) if self.searches_dir.is_dir() else []
            pub_files = list(self.published_derived_dir.iterdir()) if self.published_derived_dir.is_dir() else []
            pub_bytes = sum(f.stat().st_size for f in pub_files if f.is_file() and not f.is_symlink())
            img_cache_files = list(self.images_dir.glob("*.bin")) if self.images_dir.is_dir() else []
            img_cache_bytes = sum(f.stat().st_size for f in img_cache_files if f.is_file())
            return {
                "workspace": str(self.workspace),
                "ledger_total": len(rows),
                "media_captions_total": len(cap_rows),
                "visited_unpushed": visited_unpushed,
                "pushed": pushed,
                "rejected": rejected,
                "active_detail_files": sum(
                    1
                    for r in rows
                    if r.get("detail_file") and float(r.get("detail_expires_at") or 0) > cur
                ),
                "detail_files_on_disk": len(detail_files),
                "search_files_on_disk": len(search_files),
                "published_services_files": len(pub_files),
                "published_services_bytes": pub_bytes,
                "image_cache_files": len(img_cache_files),
                "image_cache_bytes": img_cache_bytes,
            }

    # ------------------------------------------------------------------
    # Outbound reconciliation (core.sqlite3 deliveries + optional messages.db)
    # ------------------------------------------------------------------
    def _maybe_reconcile_throttled(self) -> None:
        if not self.group_id or (self.core_db is None and self.gateway_db is None):
            return
        state = self._read_state()
        last = float(state.get("last_reconcile_attempt_at") or 0)
        if time.time() - last < RECONCILE_THROTTLE_SECONDS:
            return
        self.reconcile_pushed(days=30, force=False)

    def _apply_delivered_signal(
        self,
        rows: list[dict[str, Any]],
        by_key: dict[str, dict[str, Any]],
        by_author_title: dict[tuple[str, str], dict[str, Any]],
        by_sha: dict[str, list[dict[str, Any]]],
        *,
        signals: dict[str, Any],
        when: float,
        message_ids: Sequence[str],
        via: str,
    ) -> int:
        matched = 0
        shas = signals["image_sha256s"]
        # Attach delivery image hashes onto a text note ONLY when there is a single
        # unambiguous social note/url in the delivery and the image came from a social dir.
        social_shas = signals.get("social_image_sha256s") or ()
        attach_shas: Sequence[str] = (
            social_shas if (len(signals["xhs_notes"]) + len(signals["xhs_ids"]) == 1) else ()
        )
        matched_keys_in_delivery: set[str] = set()

        def _refresh_maps(row: dict[str, Any]) -> None:
            by_key[str(row["item_key"])] = row
            matched_keys_in_delivery.add(str(row["item_key"]))
            nat = str(row.get("norm_author_title") or "")
            if nat and row.get("platform"):
                by_author_title[(str(row["platform"]), nat)] = row
            for s in row.get("image_sha256s") or ():
                lst = by_sha.setdefault(str(s).lower(), [])
                if row not in lst:
                    lst.append(row)

        for note in signals["xhs_notes"]:
            nat = normalize_author_title(note["author"], note["title"])
            existing = by_author_title.get((NOTE_PLATFORM, nat))
            if existing is not None:
                self._upsert_row(
                    rows,
                    item_key=str(existing["item_key"]),
                    platform=NOTE_PLATFORM,
                    item_id=str(existing.get("item_id") or ""),
                    title=note["title"],
                    author=note["author"],
                    source_path=via,
                    image_sha256s=attach_shas,
                    pushed=True,
                    pushed_at=when,
                    message_ids=message_ids,
                    now=when,
                )
                _refresh_maps(existing)
                matched += 1
            else:
                fp = hashlib.sha256(nat.encode("utf-8")).hexdigest()[:16]
                key = f"xhs:fp-{fp}"
                row = self._upsert_row(
                    rows,
                    item_key=key,
                    platform=NOTE_PLATFORM,
                    item_id=f"fp-{fp}",
                    title=note["title"],
                    author=note["author"],
                    source_path=via,
                    image_sha256s=attach_shas,
                    pushed=True,
                    pushed_at=when,
                    message_ids=message_ids,
                    now=when,
                )
                _refresh_maps(row)
                matched += 1

        for feed_id in signals["xhs_ids"]:
            key = f"xhs:{feed_id}"
            row = self._upsert_row(
                rows,
                item_key=key,
                platform=NOTE_PLATFORM,
                item_id=feed_id,
                source_url=NOTE_SOURCE_URL + feed_id,
                source_path=via,
                image_sha256s=attach_shas,
                pushed=True,
                pushed_at=when,
                message_ids=message_ids,
                now=when,
            )
            _refresh_maps(row)
            matched += 1

        for bvid in signals["bvids"]:
            key = f"bili:{bvid}"
            row = self._upsert_row(
                rows,
                item_key=key,
                platform="bilibili",
                item_id=bvid,
                source_url=f"https://www.bilibili.com/video/{bvid}",
                source_path=via,
                pushed=True,
                pushed_at=when,
                message_ids=message_ids,
                now=when,
            )
            _refresh_maps(row)
            matched += 1

        w = signals.get("working_item")
        if isinstance(w, dict):
            w_id = f"msg-{message_ids[0]}" if message_ids else f"fp-{hashlib.sha256(w['title'].encode('utf-8')).hexdigest()[:12]}"
            w_key = f"work:{w_id}"
            existing_w = by_key.get(w_key)
            fname = _safe_item_filename(w_key)
            item_path = self.items_dir / fname
            exp_at = when + CURATED_TTL_DAYS * 86400
            if existing_w is None or not existing_w.get("detail_file") or not item_path.is_file():
                _atomic_json(
                    item_path,
                    {
                        "item_key": w_key,
                        "platform": "working",
                        "item_id": w_id,
                        "title": w["title"],
                        "source_url": w["source_url"],
                        "updated_at": when,
                        "variants": {
                            "default": {
                                "cached_at": when,
                                "expires_at": exp_at,
                                "payload": {
                                    "kind": w["kind"],
                                    "title": w["title"],
                                    "tags": w["tags"],
                                    "urls": w["urls"],
                                    "text": w["full_text"],
                                },
                            }
                        },
                    },
                    mode=0o644,
                )
            row = self._upsert_row(
                rows,
                item_key=w_key,
                platform="working",
                item_id=w_id,
                title=w["title"],
                source_url=w["source_url"],
                source_path=via,
                tags=w["tags"],
                note=w["note"],
                pushed=True,
                pushed_at=when,
                message_ids=message_ids,
                detail_rel_path=f"items/{fname}",
                detail_expires_at=exp_at,
                now=when,
            )
            _refresh_maps(row)
            matched += 1

        # Match pre-registered note image hashes unconditionally so mixed batches
        # containing both text notes and separate pure-image notes reconcile both.
        if shas:
            for s in shas:
                for target_row in by_sha.get(s.lower(), ()):
                    tkey = str(target_row["item_key"])
                    if tkey in matched_keys_in_delivery:
                        continue
                    matched_keys_in_delivery.add(tkey)
                    self._upsert_row(
                        rows,
                        item_key=tkey,
                        platform=str(target_row.get("platform") or NOTE_PLATFORM),
                        item_id=str(target_row.get("item_id") or ""),
                        source_path=via,
                        pushed=True,
                        pushed_at=when,
                        message_ids=message_ids,
                        now=when,
                    )
                    matched += 1
        return matched

    def reconcile_pushed(
        self,
        *,
        core_db: Path | None = None,
        gateway_db: Path | None = None,
        group_id: str | None = None,
        days: float = 30,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        eff_core = Path(core_db) if core_db else self.core_db
        eff_gateway = Path(gateway_db) if gateway_db else self.gateway_db
        eff_group = str(group_id or self.group_id or "").strip()
        if not eff_group:
            return {"matched": 0, "skipped": "missing_group_id"}
        has_core = _readable_file(eff_core)
        has_gw = _readable_file(eff_gateway)
        if not has_core and not has_gw:
            return {"matched": 0, "skipped": "missing_db"}

        cur = time.time() if now is None else float(now)
        cutoff = cur - days * 86400
        state = self._read_state()
        core_since = cutoff if force else max(cutoff, float(state.get("last_core_updated") or 0) - 5.0)
        gw_since_id = 0 if force else int(state.get("last_gateway_id") or 0)
        allow_group_enrichment = enrichment_enabled(eff_group)

        max_core_updated = float(state.get("last_core_updated") or 0)
        max_gw_id = gw_since_id
        total_matched = 0

        with self.locked() as rows:
            by_key, by_author_title, by_sha = self._build_lookup_maps(rows)
            cap_rows = self._read_media_captions_unlocked() if allow_group_enrichment else []
            caps_dirty = False

            if has_core and eff_core is not None:
                try:
                    uri = eff_core.resolve().as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as con:
                        con.row_factory = sqlite3.Row
                        con.execute("PRAGMA query_only=ON")
                        q_rows = con.execute(
                            """
                            SELECT d.delivery_id, d.target_item, d.updated, d.parts, p.receipt
                            FROM deliveries d
                            LEFT JOIN delivery_parts p USING (delivery_id)
                            WHERE d.state='delivered' AND d.updated>=?
                              AND json_extract(d.target,'$.platform')='qq'
                              AND json_extract(d.target,'$.channel')=?
                              AND d.mode='display'
                            ORDER BY d.updated ASC
                            """,
                            (core_since, eff_group),
                        ).fetchall()
                        grouped_deliveries: dict[str, dict[str, Any]] = {}
                        for rec in q_rows:
                            did = str(rec["delivery_id"] or "")
                            bucket = grouped_deliveries.get(did)
                            if bucket is None:
                                bucket = {
                                    "target_item": rec["target_item"],
                                    "updated": float(rec["updated"] or 0),
                                    "parts_raw": rec["parts"] or "[]",
                                    "receipts": [],
                                }
                                grouped_deliveries[did] = bucket
                            if rec["receipt"]:
                                bucket["receipts"].append(rec["receipt"])
                        for bucket in grouped_deliveries.values():
                            upd = bucket["updated"]
                            if upd > max_core_updated:
                                max_core_updated = upd
                            parts = json.loads(bucket["parts_raw"])
                            if not isinstance(parts, list):
                                parts = []
                            text = "\n".join(
                                str(p.get("text") or "")
                                for p in parts
                                if isinstance(p, dict) and p.get("text")
                            )
                            signals = _extract_delivered_social_signals(
                                text, parts, allow_working=allow_group_enrichment
                            )
                            if not any(signals.values()):
                                continue
                            mids: list[str] = []
                            for raw_rec in bucket["receipts"]:
                                try:
                                    receipt = json.loads(raw_rec)
                                except Exception:
                                    receipt = {}
                                mids.extend(
                                    _extract_receipt_message_ids(
                                        receipt if isinstance(receipt, dict) else {},
                                        bucket["target_item"],
                                    )
                                )
                            if not mids and bucket["target_item"]:
                                mids = [str(bucket["target_item"])]
                            mids = list(dict.fromkeys(mids))
                            total_matched += self._apply_delivered_signal(
                                rows,
                                by_key,
                                by_author_title,
                                by_sha,
                                signals=signals,
                                when=upd or cur,
                                message_ids=mids,
                                via="reconcile_core",
                            )
                except sqlite3.Error:
                    pass

            if has_gw and eff_gateway is not None:
                try:
                    subj_names = self._load_subject_names() if allow_group_enrichment else {}
                    sticker_shas = self._load_sticker_shas() if allow_group_enrichment else set()
                    uri = eff_gateway.resolve().as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as con:
                        con.row_factory = sqlite3.Row
                        con.execute("PRAGMA query_only=ON")
                        msg_cols = {
                            str(col[1])
                            for col in con.execute("PRAGMA table_info(messages)").fetchall()
                        }
                        reply_sel = "reply_to" if "reply_to" in msg_cols else "NULL AS reply_to"
                        has_sender_cols = "sender_id" in msg_cols and "sender_name" in msg_cols
                        g_rows = con.execute(
                            f"""
                            SELECT id, message_id, {reply_sel}, timestamp, content, metadata
                            FROM messages
                            WHERE chat_id=? AND timestamp>=? AND id>?
                            ORDER BY id ASC
                            """,
                            (eff_group, cutoff, gw_since_id),
                        ).fetchall()
                        for rec in g_rows:
                            rid = int(rec["id"])
                            if rid > max_gw_id:
                                max_gw_id = rid
                            meta = json.loads(rec["metadata"] or "{}")
                            if not isinstance(meta, dict):
                                meta = {}
                            if meta.get("role") != "assistant" and meta.get("actor_kind") != "controller":
                                continue
                            content = str(rec["content"] or "")
                            parts: list[dict[str, Any]] = []
                            for p in meta.get("parts") or ():
                                if isinstance(p, dict) and p.get("sha256"):
                                    parts.append({"sha256": p["sha256"]})
                            signals = _extract_delivered_social_signals(
                                content, parts, allow_working=allow_group_enrichment
                            )
                            mids = [str(rec["message_id"])] if rec["message_id"] else []
                            ts = float(rec["timestamp"] or cur)
                            if ts > 1e11:
                                ts /= 1000.0
                            if any(signals.values()):
                                total_matched += self._apply_delivered_signal(
                                    rows,
                                    by_key,
                                    by_author_title,
                                    by_sha,
                                    signals=signals,
                                    when=ts,
                                    message_ids=mids,
                                    via="reconcile_gateway",
                                )

                            reply_to_mid = str(rec["reply_to"] or "").strip()
                            clean_reply = sanitize_cache_text(content.removeprefix("[reply]").strip())
                            if allow_group_enrichment and reply_to_mid and len(clean_reply) >= 25:
                                parent_cols = "id, sender_id, sender_name, timestamp, content, metadata" if has_sender_cols else "id, '' AS sender_id, '' AS sender_name, timestamp, content, metadata"
                                parent = con.execute(
                                    f"SELECT {parent_cols} FROM messages "
                                    "WHERE chat_id=? AND message_id=? ORDER BY id DESC LIMIT 1",
                                    (eff_group, reply_to_mid),
                                ).fetchone()
                                if parent is not None:
                                    try:
                                        pmeta = json.loads(parent["metadata"] or "{}")
                                    except ValueError:
                                        pmeta = {}
                                    if isinstance(pmeta, dict) and pmeta.get("role") != "assistant":
                                        raw_pparts = pmeta.get("parts") or ()
                                        img_parts = [
                                            p
                                            for p in raw_pparts
                                            if _is_image_part(p)
                                            and (not p.get("source_message_id") or str(p.get("source_message_id")) == reply_to_mid)
                                        ]
                                        if len(img_parts) == 1:
                                            p0 = img_parts[0]
                                            sub_type = p0.get("sub_type")
                                            summary = str(p0.get("summary") or "")
                                            emoji_id = str(p0.get("emoji_id") or "").strip()
                                            sha0 = str(p0.get("sha256") or "").strip().lower()
                                            is_sticker = (
                                                sub_type not in (0, None, "")
                                                or "动画表情" in summary
                                                or summary == "[表情]"
                                                or bool(emoji_id)
                                                or (bool(sha0) and sha0 in sticker_shas)
                                            )
                                            if not is_sticker:
                                                media_idx, _ = resolve_parts_media_index(
                                                    raw_pparts,
                                                    sha256=sha0,
                                                    message_id=reply_to_mid,
                                                )
                                                pts = float(parent["timestamp"] or ts)
                                                if pts > 1e11:
                                                    pts /= 1000.0
                                                compact_cap = re.sub(r"\s+", " ", clean_reply)[:180]
                                                self._upsert_media_caption_unlocked(
                                                    cap_rows,
                                                    caption=f"[按回复关联] {compact_cap}",
                                                    message_id=reply_to_mid,
                                                    media_index=media_idx,
                                                    row_id=int(parent["id"]),
                                                    sender_id=str(parent["sender_id"] or ""),
                                                    sender_name=subj_names.get(
                                                        str(parent["sender_id"] or ""),
                                                        str(parent["sender_name"] or ""),
                                                    ),
                                                    timestamp=pts,
                                                    sha256=sha0,
                                                    source="reply_inferred",
                                                    now=ts,
                                                )
                                                caps_dirty = True
                except sqlite3.Error:
                    pass

            if total_matched:
                self._write_rows_unlocked(rows)
            if caps_dirty:
                self._write_media_captions_unlocked(cap_rows)

        state["last_reconcile_attempt_at"] = cur
        if max_core_updated > float(state.get("last_core_updated") or 0):
            state["last_core_updated"] = max_core_updated
        if max_gw_id > int(state.get("last_gateway_id") or 0):
            state["last_gateway_id"] = max_gw_id
        self._write_state(state)
        return {"matched": total_matched, "last_core_updated": max_core_updated, "last_gateway_id": max_gw_id}

    # ------------------------------------------------------------------
    # Garbage collection & hygiene (items, searches, published-services, .social-image-cache)
    # ------------------------------------------------------------------
    def maybe_gc(
        self,
        *,
        now: float | None = None,
        keep_paths: Sequence[str | Path] = (),
    ) -> dict[str, Any] | None:
        cur = time.time() if now is None else float(now)
        state = self._read_state()
        last = float(state.get("last_gc_at") or 0)
        if cur - last < GC_THROTTLE_SECONDS:
            return None
        return self.gc(now=cur, keep_paths=keep_paths)

    def gc(
        self,
        *,
        max_age_seconds: float = STAGING_MAX_AGE_SECONDS,
        max_derived_bytes: int = MAX_IMAGE_CACHE_BYTES,
        ledger_retention_days: float = LEDGER_RETENTION_DAYS,
        max_ledger_entries: int = MAX_LEDGER_ENTRIES,
        max_item_files: int = MAX_ITEM_FILES,
        max_search_files: int = MAX_SEARCH_FILES,
        keep_paths: Sequence[str | Path] = (),
        now: float | None = None,
    ) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        pending_paths, active_cutoff = _in_flight_state(self.core_db, self.group_id)
        live_inodes = _opened_inodes()
        resolved_keep_paths: set[str] = set()
        keep_inodes: set[tuple[int, int]] = set()
        for kp in keep_paths:
            if not kp:
                continue
            try:
                rp = Path(kp).resolve()
                resolved_keep_paths.add(str(rp))
                if rp.exists():
                    st = rp.stat()
                    keep_inodes.add((st.st_dev, st.st_ino))
            except OSError:
                resolved_keep_paths.add(str(kp))

        ledger_evicted = 0
        item_files_removed = 0
        with self.locked() as rows:
            cutoff_ledger = cur - ledger_retention_days * 86400
            kept: list[dict[str, Any]] = []
            for r in rows:
                last_seen = float(r.get("last_seen_at") or r.get("visited_at") or 0)
                if last_seen < cutoff_ledger:
                    ledger_evicted += 1
                    continue
                exp = float(r.get("detail_expires_at") or 0)
                rel = r.get("detail_file")
                if rel and (exp <= cur or not (self.ledger_dir / str(rel)).is_file()):
                    r["detail_file"] = None
                    r["detail_expires_at"] = None
                kept.append(r)

            if len(kept) > max_ledger_entries:
                kept.sort(
                    key=lambda r: (
                        1 if (r.get("pushed") or r.get("rejected")) else 0,
                        float(r.get("pushed_at") or r.get("last_seen_at") or 0),
                        float(r.get("last_seen_at") or 0),
                    ),
                    reverse=True,
                )
                ledger_evicted += len(kept) - max_ledger_entries
                kept = kept[:max_ledger_entries]

            active_detail_names = {
                Path(str(r["detail_file"])).name for r in kept if r.get("detail_file")
            }
            if self.items_dir.is_dir():
                item_files = sorted(
                    [f for f in self.items_dir.glob("*.json") if f.is_file()],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                valid_kept: list[Path] = []
                for f in item_files:
                    expired = f.name not in active_detail_names
                    if not expired:
                        try:
                            doc = json.loads(f.read_text(encoding="utf-8"))
                            variants = doc.get("variants") or {}
                            if not any(
                                isinstance(v, dict) and float(v.get("expires_at") or 0) > cur
                                for v in variants.values()
                            ):
                                expired = True
                        except Exception:
                            expired = True
                    if expired or len(valid_kept) >= max_item_files:
                        try:
                            f.unlink()
                            item_files_removed += 1
                        except OSError:
                            pass
                    else:
                        valid_kept.append(f)

                kept_names = {f.name for f in valid_kept}
                for r in kept:
                    if r.get("detail_file") and Path(str(r["detail_file"])).name not in kept_names:
                        r["detail_file"] = None
                        r["detail_expires_at"] = None

            self._write_rows_unlocked(kept)

            cap_cutoff = cur - MEDIA_CAPTION_RETENTION_DAYS * 86400
            cap_rows = self._read_media_captions_unlocked()
            cap_kept = [
                c
                for c in cap_rows
                if float(c.get("timestamp") or c.get("updated_at") or 0) >= cap_cutoff
            ]
            captions_evicted = len(cap_rows) - len(cap_kept)
            if len(cap_kept) > MAX_MEDIA_CAPTIONS:
                cap_kept.sort(
                    key=lambda c: (
                        _CAPTION_SOURCE_PRIORITY.get(str(c.get("source") or ""), 2),
                        float(c.get("timestamp") or c.get("updated_at") or 0),
                    ),
                    reverse=True,
                )
                captions_evicted += len(cap_kept) - MAX_MEDIA_CAPTIONS
                cap_kept = cap_kept[:MAX_MEDIA_CAPTIONS]
            if captions_evicted or cap_kept != cap_rows:
                self._write_media_captions_unlocked(cap_kept)

        search_removed = 0
        if self.searches_dir.is_dir():
            sfiles = sorted(
                [f for f in self.searches_dir.glob("*.json") if f.is_file()],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            kept_searches = 0
            for f in sfiles:
                try:
                    age = cur - f.stat().st_mtime
                    if age > SEARCH_CACHE_TTL_SECONDS or kept_searches >= max_search_files:
                        f.unlink()
                        search_removed += 1
                    else:
                        kept_searches += 1
                except OSError:
                    continue

        pub_stats = _clean_directory_files(
            self.published_derived_dir,
            max_age_seconds=max_age_seconds,
            max_bytes=max_derived_bytes,
            pending_paths=pending_paths,
            active_cutoff=active_cutoff,
            live_inodes=live_inodes,
            now=cur,
            keep_paths=resolved_keep_paths,
            keep_inodes=keep_inodes,
        )
        img_cache_stats = _clean_directory_files(
            self.images_dir,
            max_age_seconds=max_age_seconds,
            max_bytes=max_derived_bytes,
            pending_paths=pending_paths,
            active_cutoff=active_cutoff,
            live_inodes=live_inodes,
            now=cur,
            keep_paths=resolved_keep_paths,
            keep_inodes=keep_inodes,
        )
        staging_stats = _clean_directory_files(
            self.social_staging_dir,
            max_age_seconds=max_age_seconds,
            max_bytes=None,
            pending_paths=pending_paths,
            active_cutoff=active_cutoff,
            live_inodes=live_inodes,
            now=cur,
            keep_paths=resolved_keep_paths,
            keep_inodes=keep_inodes,
        )

        state = self._read_state()
        state["last_gc_at"] = cur
        self._write_state(state)

        return {
            "ledger_evicted": ledger_evicted,
            "captions_evicted": captions_evicted,
            "item_files_removed": item_files_removed,
            "search_files_removed": search_removed,
            "published_services_cleaned": pub_stats,
            "image_cache_cleaned": img_cache_stats,
            "social_staging_cleaned": staging_stats,
            "active_turn_cutoff": active_cutoff,
        }


def build_cli_parser(*, scoped: bool = False) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Unified workspace social cache & visited/pushed ledger CLI."
    )
    if not scoped:
        p.add_argument("--workspace", type=Path, required=True, help="Target workspace root")
        p.add_argument("--core-db", type=Path, default=None, help="Optional Cortex core.sqlite3 path")
        p.add_argument("--gateway-db", type=Path, default=None, help="Optional gateway messages.db path")
        p.add_argument("--group-id", default=None, help="Bound QQ group ID for reconciliation")
    sub = p.add_subparsers(dest="command", required=True)

    p_st = sub.add_parser("status", help="Show social cache & ledger counts")
    p_st.add_argument("--no-reconcile", action="store_true")

    p_q = sub.add_parser("query", help="Query cache (recommend skips pushed; lookup hits everything)")
    p_q.add_argument("--q", default="", help="Space-separated search keywords")
    p_q.add_argument("--platform", default=None, help="Filter by platform")
    p_q.add_argument("--mode", choices=("recommend", "lookup", "all"), default="recommend")
    p_q.add_argument("--tag", action="append", default=[])
    p_q.add_argument("--limit", type=int, default=30)
    p_q.add_argument("--no-reconcile", action="store_true")

    p_lk = sub.add_parser("lookup", help="Exact lookup by item_key, item_id, or author+title")
    p_lk.add_argument("--item-key", default="")
    p_lk.add_argument("--item-id", default="")
    p_lk.add_argument("--author", default="")
    p_lk.add_argument("--title", default="")
    p_lk.add_argument("--no-reconcile", action="store_true")

    p_sv = sub.add_parser("save", help="Save a visited item or curated working research note")
    p_sv.add_argument("--item-key", required=True)
    p_sv.add_argument("--platform", default="")
    p_sv.add_argument("--item-id", default="")
    p_sv.add_argument("--title", default="")
    p_sv.add_argument("--author", default="")
    p_sv.add_argument("--source-url", default="")
    p_sv.add_argument("--source-path", default="reply")
    p_sv.add_argument("--tag", action="append", default=[])
    p_sv.add_argument("--note", default="")
    p_sv.add_argument("--detail-json", type=Path, default=None, help="Optional JSON file with full working payload")
    p_sv.add_argument("--ttl-days", type=float, default=CURATED_TTL_DAYS)
    p_sv.add_argument("--pushed", action="store_true")

    p_mp = sub.add_parser("mark-pushed", help="Mark an item as pushed to the group")
    p_mp.add_argument("--item-key", required=True)
    p_mp.add_argument("--message-id", action="append", default=[])
    p_mp.add_argument("--image-sha256", action="append", default=[])
    p_mp.add_argument("--via", default="manual")
    p_mp.add_argument("--title", default="")
    p_mp.add_argument("--author", default="")
    p_mp.add_argument("--platform", default="")
    p_mp.add_argument("--item-id", default="")
    p_mp.add_argument("--source-url", default="")
    p_mp.add_argument("--tag", action="append", default=[])
    p_mp.add_argument("--note", default="")

    p_mr = sub.add_parser("mark-rejected", help="Mark an item as rejected for recommendations")
    p_mr.add_argument("--item-key", required=True)
    p_mr.add_argument("--reason", required=True)
    p_mr.add_argument("--title", default="")
    p_mr.add_argument("--author", default="")
    p_mr.add_argument("--platform", default="")
    p_mr.add_argument("--item-id", default="")
    p_mr.add_argument("--source-url", default="")
    p_mr.add_argument("--tag", action="append", default=[])
    p_mr.add_argument("--note", default="")
    p_mr.add_argument("--via", default="manual")

    p_rc = sub.add_parser("reconcile", help="Reconcile pushed status from Core / gateway DB")
    p_rc.add_argument("--days", type=float, default=30)
    p_rc.add_argument("--force", action="store_true")

    p_gc = sub.add_parser("gc", help="Run TTL & capacity garbage collection")
    p_gc.add_argument("--max-age-seconds", type=float, default=STAGING_MAX_AGE_SECONDS)
    p_gc.add_argument("--max-derived-bytes", type=int, default=MAX_IMAGE_CACHE_BYTES)

    p_rm = sub.add_parser("record-media", help="Record a group image semantic caption into media-captions.jsonl")
    p_rm.add_argument("--caption", required=True)
    p_rm.add_argument("--message-id", default="")
    p_rm.add_argument("--media-index", type=int, default=1)
    p_rm.add_argument("--row-id", type=int, default=None)
    p_rm.add_argument("--sender-id", default="")
    p_rm.add_argument("--sender-name", default="")
    p_rm.add_argument("--timestamp", type=float, default=None)
    p_rm.add_argument("--sha256", default="")
    p_rm.add_argument("--file-path", default="")
    p_rm.add_argument("--tag", action="append", default=[])
    p_rm.add_argument("--source", default="live")

    p_qm = sub.add_parser("query-media", help="Search recorded group image semantic captions")
    p_qm.add_argument("--q", default="")
    p_qm.add_argument("--sender-id", default="")
    p_qm.add_argument("--message-id", default="")
    p_qm.add_argument("--days", type=float, default=None)
    p_qm.add_argument("--limit", type=int, default=20)
    p_qm.add_argument("--no-reconcile", action="store_true")
    if scoped:
        for command in ("save", "gc", "reconcile"):
            sub.choices.pop(command)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    cache = SocialCache(
        args.workspace,
        core_db=args.core_db,
        gateway_db=args.gateway_db,
        group_id=args.group_id,
    )
    print(json.dumps(run_cache_args(cache, args), ensure_ascii=False, indent=2))
    return 0


def run_cache_args(cache: SocialCache, args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "status":
        out = cache.status(reconcile=not args.no_reconcile)
    elif args.command == "query":
        out = cache.query(
            q=args.q,
            platform=args.platform,
            mode=args.mode,
            tags=args.tag,
            limit=args.limit,
            reconcile=not args.no_reconcile,
        )
    elif args.command == "lookup":
        out = cache.lookup(
            item_key=args.item_key,
            item_id=args.item_id,
            author=args.author,
            title=args.title,
            reconcile=not args.no_reconcile,
        )
    elif args.command == "save":
        detail_payload = None
        if args.detail_json:
            detail_payload = json.loads(args.detail_json.read_text(encoding="utf-8"))
        elif args.note:
            detail_payload = {"note": args.note, "title": args.title, "author": args.author, "source_url": args.source_url}
        eff_platform = args.platform or (
            "working" if enrichment_enabled(cache.group_id) and args.item_key.startswith("work:") else "curated"
        )
        out = cache.record_visit(
            args.item_key,
            platform=eff_platform,
            item_id=args.item_id or args.item_key,
            title=args.title,
            author=args.author,
            source_url=args.source_url,
            source_path=args.source_path,
            tags=args.tag,
            note=args.note,
            detail_payload=detail_payload,
            detail_ttl_seconds=max(60.0, float(args.ttl_days) * 86400),
            pushed=True if args.pushed else None,
        )
    elif args.command == "mark-pushed":
        out = cache.mark_pushed(
            args.item_key,
            message_ids=args.message_id,
            image_sha256s=args.image_sha256,
            via=args.via,
            title=args.title,
            author=args.author,
            platform=args.platform,
            item_id=args.item_id,
            source_url=args.source_url,
            tags=args.tag,
            note=args.note,
        )
    elif args.command == "mark-rejected":
        out = cache.mark_rejected(
            args.item_key,
            skip_reason=args.reason,
            title=args.title,
            author=args.author,
            platform=args.platform,
            item_id=args.item_id,
            source_url=args.source_url,
            tags=args.tag,
            note=args.note,
            via=args.via,
        )
    elif args.command == "reconcile":
        out = cache.reconcile_pushed(days=args.days, force=args.force)
    elif args.command == "gc":
        out = cache.gc(
            max_age_seconds=args.max_age_seconds,
            max_derived_bytes=args.max_derived_bytes,
        )
    elif args.command == "record-media":
        out = cache.record_media(
            caption=args.caption,
            message_id=args.message_id,
            media_index=args.media_index,
            row_id=args.row_id,
            sender_id=args.sender_id,
            sender_name=args.sender_name,
            timestamp=args.timestamp,
            sha256=args.sha256,
            file_path=args.file_path,
            tags=args.tag,
            source=args.source,
        )
    elif args.command == "query-media":
        out = cache.query_media(
            q=args.q,
            sender_id=args.sender_id,
            message_id=args.message_id,
            days=args.days,
            limit=args.limit,
            reconcile=not args.no_reconcile,
        )
    else:
        raise ValueError(f"Unsupported command: {args.command}")
    return out


if __name__ == "__main__":
    raise SystemExit(main())
