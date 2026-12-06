"""Exercise the installed adapter contract across real loopback HTTP and WS."""
import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import replace
import io
import json
from pathlib import Path
import re
import socket
import stat
from types import SimpleNamespace
import wave

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
import httpx
import pytest
import uvicorn

from cortex.routes import validate_routes_payload
from cortex_qq.configuration import parse_route
from cortex_qq.local_gateway import Settings, create_app, main
from cortex_qq.local_gateway_media import GatewayError, Media, origin, http_url, voice_wav
from cortex_qq.local_gateway_store import Inbox
from cortex_qq.media import MediaAdapter
from cortex_qq.provider import QQGateway

BOT, GROUP, OTHER = 100000001, 100000011, 100000012
ONEBOT_AUTH = "Bearer bridge-fixture"
GATEWAY_AUTH = {"Authorization": "Bearer gateway-fixture"}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jv1cAAAAASUVORK5CYII=")


def wav():
    output = io.BytesIO()
    with wave.open(output, "wb") as file:
        file.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        file.writeframes(bytes(960))
    return output.getvalue()


async def wait_for(async_fn):
    async with asyncio.timeout(5):
        while not await async_fn():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def serve(app_factory):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app_factory(url), access_log=False, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def ready():
            if task.done():
                task.result()
                raise RuntimeError("loopback server exited before startup")
            return server.started

        try:
            await wait_for(ready)
            yield url
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 6)


def event(mid, message, group=GROUP):
    return {"post_type": "message", "message_type": "group", "self_id": BOT,
            "group_id": group, "message_id": mid, "time": 1700000000,
            "user_id": 100000003, "sender": {"nickname": "fixture", "role": "admin"}, "message": message}


@pytest.mark.asyncio
async def test_real_loopback_onebot_gateway_restart_and_media(tmp_path):
    mock = FastAPI()
    calls, ws_tokens = [], []
    events = asyncio.Queue()
    directory = tmp_path / "bridge-cache"
    directory.mkdir()
    clip = directory / "clip.wav"
    clip.write_bytes(wav())
    image = directory / "image.png"
    image.write_bytes(PNG)
    outside = tmp_path / "outside.wav"
    outside.write_bytes(wav())
    (directory / "symlink.wav").symlink_to(outside)
    too_big = directory / "too-big.wav"
    too_big.write_bytes(bytes(4097))
    paths = {
        "voice.silk": str(clip), "large.silk": str(too_big), "escape.silk": str(outside),
        "link.silk": str(directory / "symlink.wav"), "evil.silk": "http://192.0.2.1/denied",
        "invalid.silk": "file:///etc/denied", "url.silk": "/blob", "redirect.silk": "/redirect",
        "stream.silk": "/stream",
    }
    mock_base = ""

    @mock.websocket("/events")
    async def ws(conn: WebSocket):
        ws_tokens.append(conn.headers.get("Authorization"))
        if ws_tokens[-1] != ONEBOT_AUTH:
            await conn.close()
            return
        await conn.accept()
        receiver = asyncio.create_task(conn.receive())
        try:
            while True:
                emitted = asyncio.create_task(events.get())
                done, _ = await asyncio.wait((receiver, emitted), return_when=asyncio.FIRST_COMPLETED)
                if receiver in done:
                    emitted.cancel()
                    await asyncio.gather(emitted, return_exceptions=True)
                    break
                await conn.send_json(emitted.result())
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)

    @mock.get("/blob")
    async def blob(request: Request):
        assert "Authorization" not in request.headers
        return Response(wav(), media_type="audio/wav")

    @mock.get("/redirect")
    async def redirect():
        return RedirectResponse(mock_base + "/blob")

    @mock.get("/stream")
    async def stream():
        async def chunks():
            for _ in range(8):
                yield bytes(1024)
        return StreamingResponse(chunks())

    @mock.post("/{action}")
    async def onebot(action: str, request: Request):
        if request.headers.get("Authorization") != ONEBOT_AUTH:
            return JSONResponse({"status": "failed"}, status_code=401)
        body = await request.json()
        calls.append((action, body))
        if action == "get_group_list":
            data = [{"group_id": GROUP, "group_name": "fixture"}, {"group_id": OTHER, "group_name": "discovered"}]
        elif action == "send_group_msg":
            if body["message"][0]["data"].get("text") == "reject":
                return {"status": "failed", "retcode": 100, "data": None}
            if body["message"][0]["data"].get("text") == "ambiguous":
                return {"status": "ok", "retcode": 0, "data": {}}
            data = {"message_id": -800}
        elif action == "get_record":
            assert body["out_format"] == "wav"
            result = paths[body["file"]]
            data = {"file": mock_base + result if result in {"/blob", "/redirect", "/stream"} else result}
        elif action == "get_image":
            assert body == {"file": "image.png"}
            data = {"file": str(image)}
        else:
            pytest.fail(f"unexpected OneBot action {action}")
        return {"status": "ok", "retcode": 0, "data": data}

    async with serve(lambda _: mock) as mock_base:
        config = tmp_path / "config.json"
        bridge_token = tmp_path / "onebot.token"
        bridge_token.write_text("bridge-fixture\n")
        gateway_token = tmp_path / "gateway.token"
        gateway_token.write_text("gateway-fixture\n")
        (tmp_path / "routes.json").write_text(json.dumps({"platforms": {"qq": {"groups": {
            str(GROUP): {"scope": "private", "workspace": str(tmp_path)},
        }}}}))
        config.write_text(json.dumps({"providers": {"qq": {
            "bot_user_id": str(BOT), "onebot_token_file": "onebot.token",
            "local_gateway": {"onebot_http_url": mock_base, "onebot_ws_url": f"ws{mock_base[4:]}/events",
                              "token_file": "gateway.token", "media_roots": ["bridge-cache"],
                              "media_origins": [mock_base]},
        }}}))
        cfg = Settings.load(config)
        assert (cfg.host, cfg.port, cfg.base_url) == ("127.0.0.1", 9088, "http://127.0.0.1:9088")
        assert cfg.data_dir == tmp_path / "qq-gateway"
        cfg = replace(cfg, media_limit=4096)

        def gateway(url):
            return create_app(replace(cfg, base_url=url))

        async with serve(gateway) as url, httpx.AsyncClient(base_url=url, trust_env=False) as http:
            assert (await http.get("/health")).json()["status"] == "ok"
            assert (await http.get("/api/groups")).status_code == 401
            assert (await http.get("/health", headers={"Host": "untrusted.invalid"})).status_code == 400
            assert (await http.get("/api/groups", headers=GATEWAY_AUTH)).json()["groups"][str(OTHER)]["group_name"] == "discovered"
            http.headers.update(GATEWAY_AUTH)
            assert (await http.get("/api/inbound/channels")).json()["channels"] == [str(GROUP)]
            await events.put(event(999, "unbound", OTHER))
            await events.put(event(-10, "previous"))
            await events.put(event(-11, f"[CQ:reply,id=-10][CQ:at,qq={BOT}] hello &amp; world"))
            await events.put(event(-11, "duplicate ignored"))
            start = asyncio.get_running_loop().time()
            qq = QQGateway(url, client=http, headers=GATEWAY_AUTH)
            await qq.reliable_subscribe("mentions", GROUP, "lane", modes=["at"], actors=[str(BOT)])
            first = await qq.reliable_poll("mentions", 3)
            assert asyncio.get_running_loop().time() - start < 3
            assert first["status"] == "event" and first["message"]["message_id"] == "-11"
            assert first["message"]["metadata"]["parts"] == [
                {"type": "reply", "id": "-10"}, {"type": "at", "qq": str(BOT)},
                {"type": "text", "text": "hello & world"},
            ]
            assert (await qq.message_by_id(OTHER, 999)) is None
            receipt = await qq.send_canonical_group(GROUP, [
                {"type": "reply", "message_id": "-11"}, {"type": "at", "qq": "100000003"},
                {"type": "text", "text": "answer"}, {"type": "image_base64", "data": base64.b64encode(PNG).decode()},
                {"type": "record", "data": {"file": "base64://" + base64.b64encode(wav()).decode()}},
            ])
            assert receipt["message_id"] == -800 and receipt["target"] == {"type": "group", "id": GROUP}
            action, send_payload = calls[-1]
            assert action == "send_group_msg"
            assert [p["type"] for p in send_payload["message"]] == ["reply", "at", "text", "image", "record"]
            assert send_payload["message"][0]["data"] == {"id": "-11"}
            for text, want in (("reject", "failed"), ("ambiguous", "unknown")):
                response = await http.post("/api/outbound/send", json={"target": {"type": "group", "id": GROUP}, "message": text})
                assert response.json()["outcome"] == want
            assert len([1 for action, _ in calls if action == "send_group_msg"]) == 3

            for i, name in enumerate(paths, 20):
                await events.put(event(i, [{"type": "record", "data": {"file": name}}]))
            await events.put(event(100, [{"type": "image", "data": {"file": "image.png"}}]))

            async def image_recorded():
                return await qq.message_by_id(GROUP, 100)
            await wait_for(image_recorded)
            assert (await image_recorded())["metadata"]["parts"] == [{"type": "image_url"}]
            async def voice(mid):
                return await http.post("/api/controller-bridge/voice", json={
                    "group_id": GROUP, "source_message_id": mid, "media_index": 1})
            good = await voice(20)
            assert (good.status_code, good.headers["content-type"], good.content) == (200, "audio/wav", wav())
            checks = [(21, 413, "media_too_large"), (22, 403, "media_path_not_allowed"),
                      (23, 403, "media_path_not_allowed"), (24, 403, "media_url_not_allowed"),
                      (25, 403, "media_url_not_allowed"), (27, 502, "media_fetch_failed"), (28, 413, "media_too_large")]
            for mid, status, code in checks:
                response = await voice(mid)
                assert (response.status_code, response.json()["detail"]) == (status, code)
            assert (await voice(26)).content == wav()
            assert (await http.post("/api/controller-bridge/voice", json={
                "group_id": OTHER, "source_message_id": 20, "media_index": 1})).status_code == 404
            resolved = await http.post("/api/controller-bridge/attachments/resolve", json={
                "group_id": GROUP, "source_message_id": 100, "attachment_index": 1,
                "kind": "image", "url": "http://192.0.2.1/ignored",
            })
            image_url = resolved.json()["url"]
            async with httpx.AsyncClient(trust_env=False) as bare:
                image_response = await bare.get(image_url)
                assert (image_response.status_code, image_response.content) == (200, PNG)
                assert (await bare.get(image_url.replace("message_id=100", "message_id=101"))).status_code == 401
            adapter = MediaAdapter("qq", tmp_path / "consumer-media", qq=qq)
            session = SimpleNamespace(config={}, target=SimpleNamespace(channel=str(GROUP)))
            try:
                for mid, data in ((100, PNG), (20, wav())):
                    ref, = await adapter.references(session, str(mid))
                    downloaded = await adapter.materialize(session, ref)
                    assert Path(downloaded.path).read_bytes() == data
            finally:
                await adapter.close()
            assert (await voice(20)).status_code == 200
            context = await qq.controller_context(GROUP, -11, before=1)
            assert context["reply"]["message"]["message_id"] == "-10"
            assert len(ws_tokens) == 1 and ws_tokens[0] == ONEBOT_AUTH

        async with serve(gateway) as url, httpx.AsyncClient(base_url=url, headers=GATEWAY_AUTH, trust_env=False) as http:
            qq = QQGateway(url, client=http, headers=GATEWAY_AUTH)
            await qq.reliable_subscribe("mentions", GROUP, "lane", modes=["at"], actors=[str(BOT)])
            assert await qq.reliable_poll("mentions", 0) == first
            pos = first["position"]
            assert (await http.post("/api/reliable/ack", json={"consumer_id": "mentions", "position": pos,
                                                            "message_id": "-10"})).status_code == 409
            assert await qq.reliable_ack("mentions", pos, "-11") == await qq.reliable_ack("mentions", pos, "-11")
            assert (await qq.reliable_poll("mentions", 0))["status"] == "timeout"
            checkpoint = await http.post("/api/reliable/checkpoint", json={
                "consumer_ids": ["mentions"], "expected_positions": {"mentions": pos}})
            assert checkpoint.json() == {"status": "ok", "positions": {"mentions": pos}}
            original = {"chat_id": GROUP, "message_id": 102, "content": "archived"}
            assert (await http.post("/api/inbound/archive", json=original)).json()["archive_only"] is True
            await qq.reliable_subscribe("second", GROUP, "independent")
            seen = []
            while (polled := await qq.reliable_poll("second", 0))["status"] == "event":
                seen.append(polled["message"]["message_id"])
                await qq.reliable_ack("second", polled["position"], seen[-1])
            assert seen == ["-10", "-11", *map(str, range(20, 29)), "100"]
            assert (await qq.message_by_id(GROUP, 102))["content"] == "archived"
            assert (await http.post("/api/inbound/record", json={**original, "content": "live"})).json()["status"] == "recorded"
            assert (await qq.reliable_poll("second", 0))["message"]["message_id"] == "102"
        assert stat.S_IMODE(cfg.data_dir.stat().st_mode) == 0o700
        db_path = cfg.data_dir / "gateway.sqlite3"
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        with Inbox(cfg.data_dir).db() as db:
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_cli_help_and_explicit_bind(tmp_path, capsys):
    with pytest.raises(SystemExit) as caught:
        main(["--help"])
    assert caught.value.code == 0 and "--config" in capsys.readouterr().out
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"providers": {"qq": {"local_gateway": {"host": "0.0.0.0"}}}}))
    with pytest.raises(ValueError, match="require.*token_file"):
        Settings.load(config)


def test_documented_routes_and_cross_links(tmp_path):
    docs = Path(__file__).resolve().parents[2] / "docs"
    examples = []
    for doc, other in (("qq-adapter.md", "qq-adapter.zh.md"), ("qq-adapter.zh.md", "qq-adapter.md")):
        content = (docs / doc).read_text(encoding="utf-8")
        assert f"]({other})" in content
        config, routes = (json.loads(raw) for raw in re.findall(r"```json\n(.*?)\n```", content, re.S))
        route = validate_routes_payload(routes)["qq"]["groups"][str(GROUP)]
        parsed = parse_route(route, {"db_path": str(tmp_path / "core.db"), "state_dir": str(tmp_path)})
        assert parsed.qqbot_base_url == config["providers"]["qq"]["base_url"]
        assert parsed.napcat_base_url is None
        assert parsed.reliable_consumer_ids[str(GROUP)] == route["reliable_consumer_id"]
        examples.append((config, routes))
    assert examples[0] == examples[1]


async def test_dns_cannot_send_media_requests_to_private_addresses(monkeypatch):
    async def private_resolution(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", private_resolution)

    def never(_request):
        pytest.fail("private DNS result reached the HTTP transport")
    async with httpx.AsyncClient(transport=httpx.MockTransport(never), trust_env=False) as http:
        media = Media(http, (), {origin(http_url("http://media.invalid"))}, 1000, 1)
        with pytest.raises(GatewayError, match="media_url_not_allowed"):
            await media.read("http://media.invalid/voice.wav")


async def test_silk_dependency_missing_has_explicit_error(tmp_path, monkeypatch):
    monkeypatch.setattr("cortex_qq.local_gateway_media.importlib.util.find_spec", lambda _: None)
    with pytest.raises(GatewayError, match="silk_decoder_unavailable"):
        await voice_wav(b"\x02#!SILK_V3", 4096, 1, tmp_path)


async def test_optional_pilk_decodes_real_silk_to_pcm_wav(tmp_path):
    pilk = pytest.importorskip("pilk")
    pcm, silk = tmp_path / "sample.pcm", tmp_path / "sample.silk"
    pcm.write_bytes(bytes(2880))
    pilk.encode(str(pcm), str(silk), pcm_rate=24000, tencent=True)
    output = await voice_wav(silk.read_bytes(), 16000, 5, tmp_path)
    with wave.open(io.BytesIO(output), "rb") as decoded:
        assert (decoded.getframerate(), decoded.getsampwidth(), decoded.getnchannels()) == (24000, 2, 1)
        assert decoded.getnframes() > 0
