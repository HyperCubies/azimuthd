"""Native MCP transport for an already published public service ingress.

The AGY Linux network namespace cannot reach host loopback and its outbound
proxy rejects IP literals. Keep native shell isolation; translate documented
HTTP operations in this host-side MCP process instead.
"""
from __future__ import annotations

from cortex.paths import setting as deployment_setting
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Literal
import urllib.parse
from urllib.parse import urlsplit
from uuid import uuid4

from cortex.mcp_stdio import StdioMCP

from cortex.files import atomic_write_json
from cortex_qq.protocol.social_cache import (
    BILI_DETAIL_CACHE_TTL_SECONDS, NOTE_PLATFORM, NOTE_SOURCE_URL,
    DETAIL_CACHE_TTL_SECONDS,
    SEARCH_CACHE_TTL_SECONDS,
    SocialCache,
    decode_xhs_feed_ref,
    format_cst,
    normalize_bili_target,
)

mcp = StdioMCP("published-services")

DEFAULT_BILIBILI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]


def workspace_file(workspace: Path, value: str) -> Path:
    path = Path(value)
    path = (workspace / path).resolve() if not path.is_absolute() else path.resolve()
    if not path.is_relative_to(workspace.resolve()) or not path.is_file():
        raise ValueError("service input must be an existing workspace file")
    return path


def _strip_refresh_flag(mapping: dict | None) -> tuple[dict | None, bool]:
    if not isinstance(mapping, dict):
        return mapping, False
    refresh = bool(mapping.get("refresh"))
    if "refresh" not in mapping:
        return mapping, False
    cleaned = {k: v for k, v in mapping.items() if k != "refresh"}
    return cleaned, refresh


def _xhs_detail_variant(body: dict[str, Any]) -> str:
    opts = {
        "all": bool(body.get("load_all_comments")),
        "replies": bool(body.get("click_more_replies")),
        "max_items": body.get("max_comment_items"),
        "max_replies": body.get("max_replies_threshold"),
    }
    if not any(opts.values()):
        return "default"
    return "opts-" + hashlib.sha256(json.dumps(opts, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def _visit_cache_meta(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "hit": False,
        "item_key": row.get("item_key"),
        "visited": True,
        "pushed": bool(row.get("pushed")),
        "pushed_at_cst": format_cst(row.get("pushed_at")),
        "rejected": bool(row.get("rejected")),
        "skip_reason": row.get("skip_reason") or "",
    }


def _write_derived_response(workspace: Path, raw_bytes: bytes, content_type: str, http_status: int) -> dict[str, Any]:
    output = workspace / ".qq-derived" / "published-services" / (uuid4().hex + ".bin")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(raw_bytes)
    result: dict[str, Any] = {
        "status": "ok" if 200 <= http_status < 300 else "http_error",
        "http_status": http_status,
        "content_type": content_type,
        "file_path": str(output),
        "size_bytes": len(raw_bytes),
    }
    if "json" in content_type or content_type.startswith("text/"):
        if result["size_bytes"] <= 32000:
            text = raw_bytes.decode("utf-8", errors="replace")
            try:
                result["body"] = json.loads(text)
            except ValueError:
                result["body"] = text
    return result


def _service_prefix(variable: str) -> str | None:
    """Optional operator-provided prefix on the configured ingress, never another origin."""
    value = deployment_setting(variable, "").strip().rstrip("/")
    if not value:
        return None
    if not re.fullmatch(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", value):
        raise ValueError(f"{variable} must be an absolute service path prefix")
    return value


async def request_service(*, base_url: str, workspace: Path, path: str,
                          method: str = "GET", query: dict | None = None,
                          json_body: dict | list | None = None, form: dict | None = None,
                          files: dict[str, str] | None = None, body_path: str | None = None,
                          content_type: str | None = None, timeout_seconds: float = 90,
                          transport=None, headers: dict[str, str] | None = None,
                          core_db: Path | None = None, gateway_db: Path | None = None,
                          group_id: str | None = None) -> dict:
    parsed = urlsplit(path)
    if (not path.startswith("/") or path.startswith("//") or parsed.scheme
            or parsed.netloc or parsed.fragment or "\\" in path):
        raise ValueError("path must be relative to the published ingress")
    if sum(x is not None for x in [json_body, form, body_path]) > 1:
        raise ValueError("choose one HTTP body encoding")
    if files and (json_body is not None or body_path is not None):
        raise ValueError("multipart files require form fields")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    method_upper = method.upper()
    clean_query, q_refresh = _strip_refresh_flag(query)
    if isinstance(json_body, dict):
        clean_json_body, b_refresh = _strip_refresh_flag(json_body)
    else:
        clean_json_body, b_refresh = json_body, False
    refresh = q_refresh or b_refresh
    req_headers = dict(headers or {})
    has_range = any(str(k).lower() == "range" for k in req_headers)

    social = _service_prefix("QQ_SOCIAL_CACHE_PREFIX")
    norm_path = parsed.path
    is_xhs_search = method_upper == "POST" and social and norm_path == f"{social}/v1/{NOTE_PLATFORM}/search" and isinstance(clean_json_body, dict)
    is_xhs_detail = method_upper == "POST" and social and norm_path == f"{social}/v1/{NOTE_PLATFORM}/feeds/detail" and isinstance(clean_json_body, dict)
    is_xhs_image = method_upper == "GET" and social and norm_path.startswith(f"{social}/v1/{NOTE_PLATFORM}/images/") and not has_range
    is_xhs_cacheable = is_xhs_search or is_xhs_detail or is_xhs_image

    cache: SocialCache | None = None
    if social and norm_path.startswith(f"{social}/"):
        cache = _resolve_workspace_cache(workspace, core_db=core_db, gateway_db=gateway_db, group_id=group_id)
        if cache is not None and is_xhs_cacheable and not refresh:
            if is_xhs_search:
                keyword = str(clean_json_body.get("keyword") or "").strip()
                if keyword:
                    cached = cache.get_search(NOTE_PLATFORM, keyword, ttl_seconds=SEARCH_CACHE_TTL_SECONDS)
                    if cached is not None:
                        body_obj = cached["payload"]
                        raw_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
                        res = _write_derived_response(workspace, raw_bytes, "application/json", 200)
                        res["cache"] = {
                            "hit": True,
                            "cached_at_cst": format_cst(cached["cached_at"]),
                            **cache.annotate_items(NOTE_PLATFORM, body_obj.get("items") or ()),
                        }
                        cache.maybe_gc(keep_paths=(res["file_path"],))
                        return res
            elif is_xhs_detail:
                ref_info = decode_xhs_feed_ref(str(clean_json_body.get("feed_ref") or ""))
                if ref_info is not None:
                    variant = _xhs_detail_variant(clean_json_body)
                    cached = cache.get_detail(
                        f"xhs:{ref_info['feed_id']}",
                        variant=variant,
                        ttl_seconds=DETAIL_CACHE_TTL_SECONDS,
                    )
                    if cached is not None:
                        body_obj = cached["payload"]
                        image_refs = [
                            str(img["image_ref"])
                            for img in (body_obj.get("images") or ())
                            if isinstance(img, dict) and img.get("image_ref")
                        ]
                        if image_refs:
                            cache.register_image_refs(f"xhs:{ref_info['feed_id']}", image_refs)
                        raw_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
                        res = _write_derived_response(workspace, raw_bytes, "application/json", 200)
                        item_status = cache.check_item_status(
                            item_key=f"xhs:{ref_info['feed_id']}",
                            platform=NOTE_PLATFORM,
                            author=str(((body_obj.get("author") or {}).get("nickname")) or ""),
                            title=str(body_obj.get("title") or ""),
                        )
                        res["cache"] = {
                            "hit": True,
                            "cached_at_cst": format_cst(cached["cached_at"]),
                            **item_status,
                        }
                        cache.maybe_gc(keep_paths=(res["file_path"],))
                        return res
            elif is_xhs_image:
                image_ref = urllib.parse.unquote(norm_path.split(f"{social}/v1/{NOTE_PLATFORM}/images/", 1)[1])
                if image_ref:
                    cached_img = cache.get_image(image_ref, ttl_seconds=DETAIL_CACHE_TTL_SECONDS)
                    if cached_img is not None:
                        cache.link_image_ref(image_ref, cached_img["sha256"])
                        cache.maybe_gc(keep_paths=(cached_img["file_path"],))
                        return {
                            "status": "ok",
                            "http_status": 200,
                            "content_type": cached_img["content_type"],
                            "file_path": cached_img["file_path"],
                            "size_bytes": cached_img["size_bytes"],
                            "sha256": cached_img["sha256"],
                            "cache": {
                                "hit": True,
                                "cached_at_cst": format_cst(cached_img["cached_at"]),
                            },
                        }

    options: dict[str, Any] = {"params": clean_query, "headers": req_headers}
    with ExitStack() as stack:
        if clean_json_body is not None: options["json"] = clean_json_body
        if form is not None: options["data"] = form
        if body_path is not None:
            options["content"] = workspace_file(workspace, body_path).read_bytes()
        if content_type: options["headers"]["Content-Type"] = content_type
        if files:
            options["files"] = {key: (p.name, stack.enter_context(p.open("rb")))
                                for key, value in files.items()
                                for p in [workspace_file(workspace, value)]}
        import httpx
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(timeout_seconds, connect=5), transport=transport) as client:
            async with client.stream(method_upper, base_url.rstrip("/") + path, **options) as response:
                chunks: list[bytes] = []
                if is_xhs_image and response.is_success:
                    async for chunk in response.aiter_bytes():
                        chunks.append(chunk)
                    raw_img = b"".join(chunks)
                    ctype = response.headers.get("content-type", "application/octet-stream")
                    image_ref = urllib.parse.unquote(norm_path.split(f"{social}/v1/{NOTE_PLATFORM}/images/", 1)[1])
                    assert cache is not None
                    stored = cache.put_image(image_ref, raw_img, content_type=ctype)
                    cache.link_image_ref(image_ref, stored["sha256"])
                    cache.maybe_gc(keep_paths=(stored["file_path"],))
                    return {
                        "status": "ok",
                        "http_status": response.status_code,
                        "content_type": ctype,
                        "file_path": stored["file_path"],
                        "size_bytes": stored["size_bytes"],
                        "sha256": stored["sha256"],
                        "cache": {"hit": False},
                    }

                output = workspace / ".qq-derived" / "published-services" / (uuid4().hex + ".bin")
                output.parent.mkdir(parents=True, exist_ok=True)
                with output.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        handle.write(chunk)
                result = {"status": "ok" if response.is_success else "http_error",
                          "http_status": response.status_code,
                          "content_type": response.headers.get("content-type", ""),
                          "file_path": str(output), "size_bytes": output.stat().st_size}
        # Complete bytes remain available at file_path, including large JSON.
        parsed_body: Any = None
        if "json" in result["content_type"] or result["content_type"].startswith("text/"):
            raw_text = output.read_text(errors="replace")
            try:
                parsed_body = json.loads(raw_text)
            except ValueError:
                parsed_body = raw_text
            if result["size_bytes"] <= 32000:
                result["body"] = parsed_body

        if cache is not None and response.is_success and isinstance(parsed_body, dict):
            if is_xhs_search:
                keyword = str(clean_json_body.get("keyword") or "").strip()
                if keyword:
                    cache.put_search(NOTE_PLATFORM, keyword, parsed_body)
                    result["cache"] = {
                        "hit": False,
                        **cache.annotate_items(NOTE_PLATFORM, parsed_body.get("items") or ()),
                    }
            elif is_xhs_detail:
                ref_info = decode_xhs_feed_ref(str(clean_json_body.get("feed_ref") or ""))
                real_feed_id = str(parsed_body.get("feed_id") or (ref_info["feed_id"] if ref_info else "")).strip()
                if real_feed_id:
                    variant = _xhs_detail_variant(clean_json_body)
                    author_nick = str(((parsed_body.get("author") or {}).get("nickname")) or "").strip()
                    note_title = str(parsed_body.get("title") or "").strip()
                    desc = str(parsed_body.get("description") or "").strip()
                    excerpt = " ".join(desc.split())[:180]
                    image_refs = [
                        str(img["image_ref"])
                        for img in (parsed_body.get("images") or ())
                        if isinstance(img, dict) and img.get("image_ref")
                    ]
                    ref_hashes = cache.register_image_refs(f"xhs:{real_feed_id}", image_refs) if image_refs else []
                    cache_payload = dict(parsed_body)
                    if ref_hashes:
                        cache_payload["_image_ref_hashes"] = ref_hashes
                    row = cache.record_visit(
                        f"xhs:{real_feed_id}",
                        platform=NOTE_PLATFORM,
                        item_id=real_feed_id,
                        title=note_title,
                        author=author_nick,
                        source_url=str(parsed_body.get("source_url") or NOTE_SOURCE_URL + real_feed_id),
                        source_path="mcp",
                        note=excerpt,
                        detail_payload=cache_payload,
                        variant=variant,
                        detail_ttl_seconds=DETAIL_CACHE_TTL_SECONDS,
                    )
                    result["cache"] = _visit_cache_meta(row)
            cache.maybe_gc(keep_paths=(result["file_path"],))
        elif cache is not None:
            cache.maybe_gc(keep_paths=(result["file_path"],))
        return result


def _resolve_workspace_cache(
    workspace: Path | None,
    *,
    core_db: Path | None = None,
    gateway_db: Path | None = None,
    group_id: str | None = None,
) -> SocialCache | None:
    ws = workspace
    if ws is None:
        return None
    ws_path = Path(ws)
    # These defaults belong to the host-bound workspace, not all QQ callers.
    from cortex.paths import deployment_workspace
    defaults = deployment_workspace("qq_social_cache_workspaces", ws_path)
    if core_db is not None:
        eff_core: Path | None = Path(core_db)
    elif "QQ_AGENT_CORE_DB" in os.environ:
        raw_c = os.environ["QQ_AGENT_CORE_DB"].strip()
        eff_core = Path(raw_c) if raw_c else None
    else:
        eff_core = Path(defaults["core_db"]) if defaults.get("core_db") else None
    if gateway_db is not None:
        eff_gw: Path | None = Path(gateway_db)
    elif "QQ_AGENT_GATEWAY_DB" in os.environ:
        raw_g = os.environ["QQ_AGENT_GATEWAY_DB"].strip()
        eff_gw = Path(raw_g) if raw_g else None
    else:
        eff_gw = Path(defaults["gateway_db"]) if defaults.get("gateway_db") else None
    eff_group = group_id or os.environ.get("QQ_AGENT_BOUND_GROUP_ID") or defaults.get("group_id")
    return SocialCache(ws_path, core_db=eff_core, gateway_db=eff_gw, group_id=eff_group)


def _lookup_bili_alias(cache: SocialCache, raw_target: str) -> str | None:
    path = cache.service_cache_dir / "bili-aliases.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    entry = data.get(raw_target) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return None
    if time.time() - float(entry.get("cached_at") or 0) > DETAIL_CACHE_TTL_SECONDS:
        return None
    key = str(entry.get("item_key") or "").strip()
    return key or None


def _save_bili_alias(cache: SocialCache, raw_target: str, item_key: str) -> None:
    path = cache.service_cache_dir / "bili-aliases.json"
    cache.service_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    data[raw_target] = {"item_key": item_key, "cached_at": time.time()}
    if len(data) > 1000:
        for old_k in list(data.keys())[: len(data) - 1000]:
            data.pop(old_k, None)
    atomic_write_json(path, data, indent=None, mode=0o644)


def _load_bilibili_headers(state_path: Path | None = None) -> dict[str, str]:
    headers = {"User-Agent": DEFAULT_BILIBILI_UA, "Referer": "https://www.bilibili.com/"}
    configured = state_path or deployment_setting("BILIBILI_STATE_PATH")
    if not configured:
        return headers
    resolved = Path(configured)
    if resolved.is_file():
        data = json.loads(resolved.read_text(encoding="utf-8"))
        pairs = [
            f"{c['name']}={c['value']}"
            for c in data.get("cookies", [])
            if "bilibili.com" in c.get("domain", "") and "name" in c and "value" in c
        ]
        if pairs:
            headers["Cookie"] = "; ".join(pairs)
    return headers


async def _ensure_bilibili_ingress_published(
    base_url: str, *, transport=None
) -> None:
    prefix = _service_prefix("QQ_VIDEO_SERVICE_PREFIX")
    if not prefix:
        raise PermissionError("video service is not configured")
    import httpx
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=5.0, transport=transport
    ) as client:
        resp = await client.get(base_url.rstrip("/") + prefix + "/health")
    if not resp.is_success:
        raise PermissionError("video service is not published on this workspace ingress")


async def _resolve_bilibili_id(
    client: httpx.AsyncClient, target: str, headers: dict[str, str]
) -> tuple[str | None, int | None, str]:
    import httpx
    cleaned = target.strip()
    m_bv = re.search(r"(BV[0-9A-Za-z]{10})", cleaned)
    if m_bv:
        return m_bv.group(1), None, cleaned
    m_av = re.search(r"\bav(\d+)\b", cleaned, re.IGNORECASE)
    if m_av:
        return None, int(m_av.group(1)), cleaned
    if cleaned.isdigit():
        return None, int(cleaned), cleaned
    if cleaned.startswith(("http://", "https://")):
        cur_url = cleaned
        bare_headers = {"User-Agent": DEFAULT_BILIBILI_UA}
        visited = set()
        while cur_url not in visited:
            host = (urlsplit(cur_url).hostname or '').lower().rstrip('.')
            if not (host == 'b23.tv' or host == 'bilibili.com' or host.endswith('.bilibili.com')):
                raise ValueError('Bilibili targets must use bilibili.com or b23.tv')
            visited.add(cur_url)
            resp = await client.get(cur_url, headers=bare_headers, follow_redirects=False)
            if resp.is_error:
                resp.raise_for_status()
            loc = resp.headers.get("location")
            candidate = str(httpx.URL(cur_url).join(loc)) if loc else str(resp.url)
            m_bv = re.search(r"(BV[0-9A-Za-z]{10})", candidate)
            if m_bv:
                return m_bv.group(1), None, candidate
            m_av = re.search(r"/av(\d+)", candidate, re.IGNORECASE)
            if m_av:
                return None, int(m_av.group(1)), candidate
            if not loc or resp.status_code not in {301, 302, 303, 307, 308}:
                break
            cur_url = candidate
        raise ValueError(f"Could not extract BV/av ID from resolved URL: {cur_url}")
    raise ValueError(f"Unsupported Bilibili target: {cleaned}")


def _strip_em_tags(text: str | None) -> str:
    return re.sub(r"</?em[^>]*>", "", text or "")


async def fetch_bilibili_video_context(
    *,
    base_url: str,
    target: str,
    comment_pages: int = 1,
    max_sub_replies: int = 5,
    state_path: Path | None = None,
    timeout_seconds: float = 15.0,
    ingress_transport=None,
    api_transport=None,
    workspace: Path | None = None,
    refresh: bool = False,
    core_db: Path | None = None,
    group_id: str | None = None,
) -> dict:
    await _ensure_bilibili_ingress_published(base_url, transport=ingress_transport)
    headers = _load_bilibili_headers(state_path)
    pages = int(comment_pages)
    sub_limit = int(max_sub_replies)
    if pages < 0 or sub_limit < 0:
        raise ValueError('comment_pages and max_sub_replies must be nonnegative')

    cache = _resolve_workspace_cache(workspace, core_db=core_db, group_id=group_id)
    cleaned_target = target.strip()
    norm_key, parsed_bvid = normalize_bili_target(cleaned_target)
    variant = f"p{pages}-s{sub_limit}"
    if cache is not None and not refresh:
        lookup_key = norm_key
        if parsed_bvid is None and norm_key.startswith("bili:url-"):
            aliased = _lookup_bili_alias(cache, cleaned_target)
            if aliased:
                lookup_key = aliased
        cached = cache.get_detail(
            lookup_key,
            variant=variant,
            ttl_seconds=BILI_DETAIL_CACHE_TTL_SECONDS,
        )
        if cached is not None:
            out = dict(cached["payload"])
            status = cache.check_item_status(
                item_key=lookup_key,
                platform="bilibili",
                author=str(((out.get("owner") or {}).get("name")) or ""),
                title=str(out.get("title") or ""),
            )
            out["cache"] = {
                "hit": True,
                "cached_at_cst": format_cst(cached["cached_at"]),
                **status,
            }
            cache.maybe_gc()
            return out

    import httpx
    async with httpx.AsyncClient(
        trust_env=False, timeout=timeout_seconds, transport=api_transport
    ) as client:
        bvid, aid, resolved_url = await _resolve_bilibili_id(client, target, headers)
        params = {"bvid": bvid} if bvid else {"aid": aid}
        v_resp = (
            await client.get(
                "https://api.bilibili.com/x/web-interface/view",
                params=params,
                headers=headers,
            )
        ).json()
        if v_resp.get("code") != 0:
            raise RuntimeError(
                f"Bilibili view API error: {v_resp.get('code')} {v_resp.get('message')}"
            )
        v = v_resp.get("data") or {}
        aid = v.get("aid")
        bvid = v.get("bvid")

        tags_resp = (
            await client.get(
                "https://api.bilibili.com/x/tag/archive/tags",
                params={"aid": aid},
                headers=headers,
            )
        ).json()
        if tags_resp.get('code') != 0:
            raise RuntimeError(f"Bilibili tags API error: {tags_resp.get('code')} {tags_resp.get('message')}")
        tags = [
            t.get("tag_name")
            for t in (tags_resp.get("data") or [])
            if isinstance(t, dict) and t.get("tag_name")
        ]

        comments: list[dict] = []
        seen_rpid: set[int] = set()
        for page_idx in range(pages):
            r_resp = (
                await client.get(
                    "https://api.bilibili.com/x/v2/reply/main",
                    params={"next": page_idx, "type": 1, "oid": aid, "mode": 3},
                    headers=headers,
                )
            ).json()
            if r_resp.get('code') != 0:
                raise RuntimeError(f"Bilibili replies API error: {r_resp.get('code')} {r_resp.get('message')}")
            r_data = r_resp.get("data") or {}
            top_list = (r_data.get("top_replies") or []) if page_idx == 0 else []
            raw_list = [*top_list, *(r_data.get("replies") or [])]
            for rp in raw_list:
                if not isinstance(rp, dict):
                    continue
                rpid = rp.get("rpid")
                if rpid in seen_rpid:
                    continue
                if rpid is not None:
                    seen_rpid.add(rpid)
                subs = [
                    {
                        "user": (sub.get("member") or {}).get("uname"),
                        "like": sub.get("like"),
                        "message": (sub.get("content") or {}).get("message"),
                    }
                    for sub in (rp.get("replies") or [])[:sub_limit]
                    if isinstance(sub, dict)
                ]
                comments.append(
                    {
                        "rpid": rpid,
                        "is_top": rp in top_list,
                        "user": (rp.get("member") or {}).get("uname"),
                        "like": rp.get("like"),
                        "message": (rp.get("content") or {}).get("message"),
                        "sub_replies": subs,
                    }
                )

    owner = v.get("owner") or {}
    stat = v.get("stat") or {}
    res = {
        "status": "ok",
        "resolved_from": resolved_url,
        "bvid": bvid,
        "aid": aid,
        "title": v.get("title"),
        "desc": v.get("desc"),
        "duration": v.get("duration"),
        "owner": {"mid": owner.get("mid"), "name": owner.get("name")},
        "stat": {
            k: stat.get(k)
            for k in ("view", "danmaku", "reply", "favorite", "coin", "share", "like")
        },
        "tags": tags,
        "comments": comments,
    }
    if cache is not None:
        canonical_key = (
            f"bili:{bvid}"
            if bvid
            else (f"bili:av{aid}" if aid else norm_key)
        )
        if canonical_key != norm_key and cleaned_target.startswith(("http://", "https://")):
            _save_bili_alias(cache, cleaned_target, canonical_key)
        desc_excerpt = " ".join(str(v.get("desc") or "").split())[:180]
        row = cache.record_visit(
            canonical_key,
            platform="bilibili",
            item_id=str(bvid or aid or ""),
            title=str(v.get("title") or ""),
            author=str(owner.get("name") or ""),
            source_url=f"https://www.bilibili.com/video/{bvid}" if bvid else resolved_url,
            source_path="mcp",
            tags=[str(t) for t in tags if isinstance(t, str) and t][:10],
            note=desc_excerpt,
            detail_payload=res,
            variant=variant,
            detail_ttl_seconds=BILI_DETAIL_CACHE_TTL_SECONDS,
        )
        res["cache"] = _visit_cache_meta(row)
        cache.maybe_gc()
    return res


async def search_bilibili_video_items(
    *,
    base_url: str,
    keyword: str,
    page: int = 1,
    max_results: int = 10,
    state_path: Path | None = None,
    timeout_seconds: float = 15.0,
    ingress_transport=None,
    api_transport=None,
    workspace: Path | None = None,
    refresh: bool = False,
    core_db: Path | None = None,
    group_id: str | None = None,
) -> dict:
    await _ensure_bilibili_ingress_published(base_url, transport=ingress_transport)
    headers = _load_bilibili_headers(state_path)
    limit = int(max_results)
    page_num = int(page)
    if limit < 1 or page_num < 1:
        raise ValueError('page and max_results must be positive')

    cache = _resolve_workspace_cache(workspace, core_db=core_db, group_id=group_id)
    cleaned_kw = keyword.strip()
    search_key = f"{cleaned_kw}#p{page_num}#n{limit}"
    if cache is not None and not refresh and cleaned_kw:
        cached = cache.get_search("bilibili", search_key, ttl_seconds=SEARCH_CACHE_TTL_SECONDS)
        if cached is not None:
            out = dict(cached["payload"])
            out["cache"] = {
                "hit": True,
                "cached_at_cst": format_cst(cached["cached_at"]),
                **cache.annotate_items("bilibili", out.get("results") or ()),
            }
            cache.maybe_gc()
            return out
    import httpx
    async with httpx.AsyncClient(
        trust_env=False, timeout=timeout_seconds, transport=api_transport
    ) as client:
        nav = (
            await client.get("https://api.bilibili.com/x/web-interface/nav", headers=headers)
        ).json()
        wbi = (nav.get("data") or {}).get("wbi_img") or {}
        img_key = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".", 1)[0]
        sub_key = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".", 1)[0]
        raw_key = img_key + sub_key
        if len(raw_key) < 64:
            raise RuntimeError("Failed to obtain Bilibili WBI signing keys")
        mixin_key = "".join(raw_key[i] for i in _WBI_MIXIN_KEY_ENC_TAB)[:32]
        params = {
            "search_type": "video",
            "keyword": keyword.strip(),
            "page": page_num,
            "wts": int(time.time()),
        }
        filtered = {
            k: "".join(ch for ch in str(val) if ch not in "!'()*")
            for k, val in sorted(params.items())
        }
        query = urllib.parse.urlencode(filtered)
        w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        sr = (
            await client.get(
                f"https://api.bilibili.com/x/web-interface/wbi/search/type?{query}&w_rid={w_rid}",
                headers=headers,
            )
        ).json()
        if sr.get("code") != 0:
            raise RuntimeError(
                f"Bilibili search API error: {sr.get('code')} {sr.get('message')}"
            )
        items = []
        for item in ((sr.get("data") or {}).get("result") or [])[:limit]:
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "bvid": item.get("bvid"),
                    "aid": item.get("aid"),
                    "title": _strip_em_tags(item.get("title")),
                    "author": item.get("author"),
                    "mid": item.get("mid"),
                    "description": item.get("description"),
                    "tag": item.get("tag"),
                    "play": item.get("play"),
                    "video_review": item.get("video_review"),
                    "favorites": item.get("favorites"),
                    "duration": item.get("duration"),
                }
            )
    data = sr.get('data') or {}
    res = {"status": "ok", "keyword": cleaned_kw, "page": page_num, "results": items,
           "returned": len(items), "available_in_page": len(data.get('result') or []),
           "num_pages": data.get('numPages'), "num_results": data.get('numResults')}
    if cache is not None and cleaned_kw:
        cache.put_search("bilibili", search_key, res)
        res["cache"] = {
            "hit": False,
            **cache.annotate_items("bilibili", items),
        }
        cache.maybe_gc()
    return res


@mcp.tool()
async def request_published_service(
    path: str, method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET",
    query: dict | None = None, json_body: dict | list | None = None,
    form: dict | None = None, files: dict[str, str] | None = None,
    body_path: str | None = None, content_type: str | None = None,
    timeout_seconds: float = 90,
    raw: bool = False,
) -> str:
    """Call the current workspace's configured published-service HTTP ingress.

    Follow the installed service Skill's purpose and HTTP contract. Translate
    its curl/script URL to path (including its service prefix), query, json_body,
    URL-encoded form, multipart files (field -> workspace file), or body_path.
    Binary responses return file_path for further processing or delivery.
    Note service search/detail JSON is compact by default; raw=True preserves
    the original response and file_path.
    For the configured Note service search, feeds/detail, and images endpoints,
    read responses are transparently cached and annotated with visited/pushed
    ledger status; pass refresh=True inside query or json_body to bypass cache.
    This is HTTP transport, not shell execution or final QQ delivery. Publication
    supplies connectivity only; use the service only within the user's request.
    """
    result = await request_service(base_url=os.environ["QQ_AGENT_SERVICE_INGRESS_URL"],
        workspace=Path(os.environ["QQ_AGENT_PUBLIC_WORKSPACE"]), path=path, method=method,
        query=query, json_body=json_body, form=form, files=files, body_path=body_path,
        content_type=content_type, timeout_seconds=timeout_seconds)
    finish_mcp_response(result, path=path, method=method, raw=raw, inline_json=False)
    return json.dumps(result, ensure_ascii=False)


def finish_mcp_response(result, *, path, method, raw=False, inline_json=True):
    """Inline model-visible JSON without retaining a second response file."""
    from cortex_qq.protocol.social_projection import project_xhs_response

    prefix = _service_prefix("QQ_SOCIAL_CACHE_PREFIX") or '/social-access'
    compact_xhs = (not raw and method.upper() == 'POST' and result['status'] == 'ok'
                   and urlsplit(path).path in {
                       f'{prefix}/v1/{NOTE_PLATFORM}/search',
                       f'{prefix}/v1/{NOTE_PLATFORM}/feeds/detail',
                   })
    if 'json' in result['content_type'] and 'file_path' in result and (inline_json or compact_xhs):
        output = Path(result['file_path'])
        if 'body' not in result:
            result['body'] = json.loads(output.read_text())
        output.unlink()
        del result['file_path']
    if compact_xhs:
        project_xhs_response(result, path=path, method=method, prefix=prefix)


async def _run_ingress_json_tool(fn, **kwargs) -> str:
    ws_env = os.environ.get("QQ_AGENT_PUBLIC_WORKSPACE")
    result = await fn(
        base_url=os.environ["QQ_AGENT_SERVICE_INGRESS_URL"],
        workspace=Path(ws_env) if ws_env else None,
        **kwargs,
    )
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def inspect_bilibili_video(
    target: str,
    comment_pages: int = 1,
    max_sub_replies: int = 5,
    timeout_seconds: float = 15,
    refresh: bool = False,
) -> str:
    """Read Bilibili video metadata, tags, hot comments, and nested sub-replies.

    Accepts a BV ID, av ID, bilibili.com video URL, or b23.tv short URL (such as
    QQ mini-program cards). Prefer this over browser page reading when decoding
    in-group video context, UP主 niche slang, or comment-section punchlines.
    Results are cached for 6 hours and tracked in social-cache; pass refresh=True
    to force a live upstream fetch.
    """
    return await _run_ingress_json_tool(
        fetch_bilibili_video_context,
        target=target,
        comment_pages=comment_pages,
        max_sub_replies=max_sub_replies,
        timeout_seconds=timeout_seconds,
        refresh=refresh,
    )


@mcp.tool()
async def search_bilibili_videos(
    keyword: str,
    page: int = 1,
    max_results: int = 10,
    timeout_seconds: float = 15,
    refresh: bool = False,
) -> str:
    """Search Bilibili videos by keyword using the shared read-only session.

    Useful for verifying Bilibili/ACGN/ASMR/streamer subculture slang, creators,
    and video tags when general web search returns literal or noisy results.
    Reads one upstream page; max_results selects from that page. Use page to
    continue, and inspect available_in_page/num_pages/num_results for coverage.
    """
    return await _run_ingress_json_tool(
        search_bilibili_video_items,
        keyword=keyword,
        page=page,
        max_results=max_results,
        timeout_seconds=timeout_seconds,
        refresh=refresh,
    )


@mcp.tool()
def social_cache(
    action: Literal[
        "status",
        "query",
        "lookup",
        "save",
        "record_media",
        "query_media",
        "mark_pushed",
        "mark_rejected",
        "reconcile",
        "gc",
    ] = "query",
    q: str = "",
    platform: str | None = None,
    mode: Literal["recommend", "lookup", "all"] = "recommend",
    tags: list[str] | None = None,
    limit: int = 30,
    item_key: str = "",
    item_id: str = "",
    author: str = "",
    title: str = "",
    source_url: str = "",
    source_path: str = "mcp",
    note: str = "",
    reason: str = "",
    message_ids: list[str] | None = None,
    image_sha256s: list[str] | None = None,
    message_id: str = "",
    media_index: int = 1,
    caption: str = "",
    file_path: str = "",
    sender_id: str = "",
    ttl_days: float = 7,
    pushed: bool = False,
    days: float | None = None,
    force: bool = False,
    reconcile: bool = True,
) -> str:
    """Query and maintain the workspace's unified social, working, and media-caption cache.

    - action="query", mode="recommend": returns unpushed visited social candidates
      plus pushed_skip_list / rejected_skip_list (excludes general working items
      unless platform="working").
    - action="query", mode="lookup" or action="lookup": hits cached social items,
      recent recommendations, fact-checks, and working notes across all platforms.
    - action="save": explicitly persist a working research note or recommendation
      (e.g. platform="working", item_key="work:...", title=..., note=..., tags=[...]).
    - action="record_media": persist a 1-sentence visual caption for a meaningful
      non-sticker group image (message_id / file_path + caption, optional tags).
    - action="query_media": search recorded group image captions by q / sender_id /
      message_id / days.
    - action="mark_pushed" / "mark_rejected": record social delivery or exclusion.
    """
    ws = Path(os.environ["QQ_AGENT_PUBLIC_WORKSPACE"])
    cache = _resolve_workspace_cache(ws)
    assert cache is not None
    if action == "status":
        out = cache.status(reconcile=reconcile)
    elif action == "query":
        out = cache.query(
            q=q,
            platform=platform,
            mode=mode,
            tags=tags or (),
            limit=limit,
            reconcile=reconcile,
        )
    elif action == "lookup":
        out = cache.lookup(
            item_key=item_key,
            item_id=item_id,
            author=author,
            title=title,
            reconcile=reconcile,
        )
    elif action == "save":
        clean_key = item_key.strip()
        if not clean_key:
            raise ValueError("item_key is required for save")
        from cortex_qq.protocol.social_cache import enrichment_enabled

        eff_platform = platform or ("working" if enrichment_enabled(cache.group_id) and clean_key.startswith("work:") else "curated")
        detail_payload = {"note": note, "title": title, "author": author, "source_url": source_url} if note else None
        out = cache.record_visit(
            clean_key,
            platform=eff_platform,
            item_id=item_id or clean_key,
            title=title,
            author=author,
            source_url=source_url,
            source_path=source_path,
            tags=tags or (),
            note=note,
            detail_payload=detail_payload,
            detail_ttl_seconds=max(60.0, float(ttl_days) * 86400),
            pushed=True if pushed else None,
        )
    elif action == "record_media":
        out = cache.record_media(
            caption=caption,
            message_id=message_id,
            media_index=media_index,
            sender_id=sender_id,
            file_path=file_path,
            tags=tags or (),
            source="live",
        )
    elif action == "query_media":
        out = cache.query_media(
            q=q,
            sender_id=sender_id,
            message_id=message_id,
            days=days,
            limit=limit,
            reconcile=reconcile,
        )
    elif action == "mark_pushed":
        if not item_key.strip():
            raise ValueError("item_key is required for mark_pushed")
        out = cache.mark_pushed(
            item_key.strip(),
            message_ids=message_ids or (),
            image_sha256s=image_sha256s or (),
            via=source_path or "mcp",
            title=title,
            author=author,
            platform=platform or "",
            item_id=item_id,
            source_url=source_url,
            tags=tags or (),
            note=note,
        )
    elif action == "mark_rejected":
        if not item_key.strip() or not reason.strip():
            raise ValueError("item_key and reason are required for mark_rejected")
        out = cache.mark_rejected(
            item_key.strip(),
            skip_reason=reason,
            title=title,
            author=author,
            platform=platform or "",
            item_id=item_id,
            source_url=source_url,
            tags=tags or (),
            note=note,
            via=source_path or "mcp",
        )
    elif action == "reconcile":
        out = cache.reconcile_pushed(days=30 if days is None else days, force=force)
    elif action == "gc":
        out = cache.gc()
    else:
        raise ValueError(f"Unsupported social_cache action: {action}")
    return json.dumps(out, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="stdio")
