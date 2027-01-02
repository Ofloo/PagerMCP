import asyncio
import hashlib
import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from pager_mcp import __build__, __version__
from pager_mcp.client import fix_session_file_ownership, get_current_session_key
from pager_mcp.server import build_app
from pager_mcp.storage import MailboxStore


def test_mailbox_rejects_when_full():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 1)
    token = "00000000-0000-0000-0000-000000000000"
    assert store.enqueue(token, {"message": "one"})
    assert store.enqueue(token, {"message": "two"}) is None
    assert len(store.pending(token)) == 1


def test_pop_removes_oldest():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    token = "00000000-0000-0000-0000-000000000001"
    store.enqueue(token, {"message": "one"})
    assert store.pop(token).payload["message"] == "one"
    assert store.pop(token) is None


def test_remove_by_id_keeps_others():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    token = "00000000-0000-0000-0000-000000000003"
    first = store.enqueue(token, {"message": "one"})
    second = store.enqueue(token, {"message": "two"})
    store.remove(first.id)
    remaining = store.pending(token)
    assert [page.id for page in remaining] == [second.id]
    assert store.pop(token).id == second.id
    assert store.pop(token) is None


def test_remove_by_id_sqlite(tmp_path):
    store = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128)
    token = "00000000-0000-0000-0000-000000000004"
    first = store.enqueue(token, {"message": "one"})
    second = store.enqueue(token, {"message": "two"})
    store.remove(first.id)
    remaining = store.pending(token)
    assert [page.id for page in remaining] == [second.id]


async def _wait_payload(client, token):
    resp = await client.get(f"/mailboxes/{token}/wait")
    assert resp.status == 200
    return await resp.json()


async def _ack(client, token, page_id):
    return await client.post(f"/mailboxes/{token}/ack", json={"id": page_id})


@pytest.mark.asyncio
async def test_wait_then_ack_removes_page(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "10")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        waiter = asyncio.create_task(_wait_payload(client, token))
        await asyncio.sleep(0.05)
        accepted = await client.post("/notify", json={"uuid": token, "message": "hello"})
        assert accepted.status == 202
        page_id = (await accepted.json())["id"]
        delivered = await waiter
        assert delivered["id"] == page_id
        assert delivered["message"] == "hello"
        # at-least-once: the page is still queued until it is acknowledged
        pending = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert [m["id"] for m in pending["messages"]] == [page_id]
        assert (await _ack(client, token, page_id)).status == 200
        pending = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert pending["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_wait_without_ack_returns_same_page(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "10")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        accepted = await client.post("/notify", json={"uuid": token, "message": "retry-me"})
        page_id = (await accepted.json())["id"]
        first = await _wait_payload(client, token)
        second = await _wait_payload(client, token)
        assert first["id"] == page_id
        assert second["id"] == page_id  # redelivered because it was never acked
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_disconnected_waiter_does_not_consume_page(monkeypatch):
    """A client that drops mid-wait must not swallow a page the server later delivers."""
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "10")
    app = build_app()
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(
            f"GET /mailboxes/{token}/wait HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode()
        )
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        await asyncio.sleep(0.2)
        accepted = await client.post("/notify", json={"uuid": token, "message": "survivor"})
        page_id = (await accepted.json())["id"]
        pending = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert [m["id"] for m in pending["messages"]] == [page_id]
        delivered = await _wait_payload(client, token)
        assert delivered["id"] == page_id
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_notify_wakes_all_waiters_without_consuming(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "10")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        waiters = [asyncio.create_task(_wait_payload(client, token)) for _ in range(2)]
        await asyncio.sleep(0.05)
        accepted = await client.post("/notify", json={"uuid": token, "message": "fanout"})
        page_id = (await accepted.json())["id"]
        delivered = await asyncio.gather(*waiters)
        assert [page["id"] for page in delivered] == [page_id, page_id]
        await _ack(client, token, page_id)
        pending = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert pending["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_wait_timeout_seconds_returns_408(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.get(f"/mailboxes/{token}/wait?timeout_seconds=0.05")
        assert resp.status == 408
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_wait_timeout_rejects_bad_value(monkeypatch):
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.get(f"/mailboxes/{token}/wait?timeout_seconds=abc")
        assert resp.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_version_endpoint():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/version")
        assert resp.status == 200
        data = await resp.json()
        assert data["version"] == __version__
        assert data["version"].count(".") == 2  # geldige semver, versie-onafhankelijk
        assert data["build"] == __build__
        assert "hostname" in data
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_root_serves_readme_as_html():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/")
        assert resp.status == 200
        assert "text/html" in resp.headers["Content-Type"]
        body = await resp.text()
        assert "<h1>PagerMCP</h1>" in body
        assert "When to use PagerMCP" in body
        assert "<style>" in body
        assert "<table>" in body
        # fenced blocks must render as code, never leak literal fences
        assert "```" not in body
        assert 'class="language-bash"' in body
        assert "max-age=3600" in resp.headers["Cache-Control"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_rfc_endpoint_serves_rfc_as_plain_text():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/rfc")
        assert resp.status == 200
        assert "text/plain" in resp.headers["Content-Type"]
        assert "RFC-0001: Pager Protocol" in await resp.text()
        assert "max-age=3600" in resp.headers["Cache-Control"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_privacy_endpoint_serves_privacy_as_plain_text():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/privacy")
        assert resp.status == 200
        assert "text/plain" in resp.headers["Content-Type"]
        body = await resp.text()
        assert "Privacy" in body
        assert "logt standaard niets" in body
        assert "<uuid>" in body
        assert "max-age=3600" in resp.headers["Cache-Control"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_sample_endpoint_serves_pager_sh():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/sample/pager.sh")
        assert resp.status == 200
        assert "application/x-sh" in resp.headers["Content-Type"]
        body = await resp.text()
        assert "PAGER_URL" in body
        assert "max-age=3600" in resp.headers["Cache-Control"]
        listing = await client.get("/sample/")
        assert listing.status == 404
        missing = await client.get("/sample/missing.sh")
        assert missing.status == 404
    finally:
        await client.close()


def test_pager_script_is_generic():
    content = (Path(__file__).parent.parent / "sample" / "pager.sh").read_text(encoding="utf-8")
    assert "10.13.17.60" not in content
    assert "truenas-fbsd15" not in content
    assert "1ce7c04b" not in content
    assert "${PAGER_URL:-https://pager.ofloo.io}" in content
    assert "--dry-run" in content
    assert "--tail" in content
    assert "--session" in content
    assert '"exit_code":$exit_code' in content


def test_pager_script_reports_own_failures():
    content = (Path(__file__).parent.parent / "sample" / "pager.sh").read_text(encoding="utf-8")
    assert "trap 'on_exit' EXIT" in content
    assert "trap 'on_term' TERM" in content
    assert "trap 'on_int' INT" in content
    assert "pager.sh terminated by SIGTERM" in content
    assert "pager.sh interrupted by SIGINT" in content
    assert "unknown argument" in content
    assert "NOTIFIED=1" in content
    assert "print_help()" in content
    assert "cannot write log" in content
    assert 'mkdir -p "$(dirname "$LOG")"' in content
    assert "fallback_log=$(mktemp" in content


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_pager_script_syntax(shell):
    script = str(Path(__file__).parent.parent / "sample" / "pager.sh")
    result = subprocess.run([shell, "-n", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_pager_script_help_prints_header():
    script = str(Path(__file__).parent.parent / "sample" / "pager.sh")
    result = subprocess.run(["sh", script, "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "Modes:" in result.stdout
    assert "--run" in result.stdout
    assert "--dry-run" in result.stdout


def test_session_key_and_ownership(tmp_path, monkeypatch):
    path = tmp_path / ".pager_session"
    token = "00000000-0000-0000-0000-000000000002"
    path.write_text(token + "\n", encoding="utf-8")
    monkeypatch.setenv("PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("PAGER_UID", str(os.getuid()))
    monkeypatch.setenv("PAGER_GID", str(os.getgid()))
    assert get_current_session_key() == token
    assert path.stat().st_mode & 0o777 == 0o600
    assert (path.stat().st_uid, path.stat().st_gid) == (os.getuid(), os.getgid())


@pytest.mark.asyncio
async def test_wait_max_age_skips_stale_page(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "0.05")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post("/notify", json={"uuid": token, "message": "stale"})
        fresh = await client.get(f"/mailboxes/{token}/wait?max_age_seconds=60")
        data = await fresh.json()
        assert data["message"] == "stale"
        assert "age_seconds" in data
        assert data["age_seconds"] < 60
        await _ack(client, token, data["id"])
        pending = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert pending["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_wait_max_age_expired_page_is_skipped(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "0.05")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post("/notify", json={"uuid": token, "message": "old"})
        # max_age_seconds=0 marks the page stale: the waiter skips (and drops) it
        resp = await client.get(f"/mailboxes/{token}/wait?max_age_seconds=0")
        assert resp.status == 408
        pending = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert pending["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_wait_max_age_rejects_bad_value(monkeypatch):
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "0.05")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.get(f"/mailboxes/{token}/wait?max_age_seconds=abc")
        assert resp.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_connection_cap_wait_and_settings(monkeypatch):
    monkeypatch.setenv("MAX_CONNECTIONS_PER_MAILBOX", "2")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        assert settings["connections"]["max_per_mailbox"] == 2
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        t1 = asyncio.create_task(client.get(f"/mailboxes/{token}/wait?timeout_seconds=5"))
        t2 = asyncio.create_task(client.get(f"/mailboxes/{token}/wait?timeout_seconds=5"))
        await asyncio.sleep(0.3)
        third = await client.get(f"/mailboxes/{token}/wait?timeout_seconds=1")
        assert third.status == 429
        # cap is per mailbox: another mailbox is unaffected
        other = (await (await client.post("/mailboxes")).json())["uuid"]
        other_resp = await client.get(f"/mailboxes/{other}/wait?timeout_seconds=0.2")
        assert other_resp.status == 408
        # delivering a page releases the waiters, after which new ones are accepted
        await client.post("/notify", json={"uuid": token, "message": "x"})
        r1 = await asyncio.wait_for(t1, 2)
        r2 = await asyncio.wait_for(t2, 2)
        assert r1.status == 200 and r2.status == 200
        fourth = await client.get(f"/mailboxes/{token}/wait?timeout_seconds=0.2")
        assert fourth.status == 200  # the unacked page is delivered again
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_connection_cap_sse(monkeypatch):
    monkeypatch.setenv("MAX_CONNECTIONS_PER_MAILBOX", "1")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        stream = await client.get(f"/mailboxes/{token}/events")
        assert stream.status == 200
        second = await client.get(f"/mailboxes/{token}/events")
        assert second.status == 429
        second.close()
        stream.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_events_stream_pushes_page(monkeypatch):
    monkeypatch.setenv("SSE_KEEPALIVE_SECONDS", "30")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.get(f"/mailboxes/{token}/events")
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/event-stream")
        await client.post("/notify", json={"uuid": token, "message": "pushed"})
        found = False
        for _ in range(6):
            frame = await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
            if b"pushed" in frame:
                found = True
                break
        assert found
        resp.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_events_replays_backlog_on_connect(monkeypatch):
    monkeypatch.setenv("SSE_KEEPALIVE_SECONDS", "30")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post("/notify", json={"uuid": token, "message": "backlog"})
        resp = await client.get(f"/mailboxes/{token}/events")
        found = False
        for _ in range(6):
            frame = await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
            if b"backlog" in frame:
                found = True
                break
        assert found
        resp.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_events_sends_keepalive(monkeypatch):
    monkeypatch.setenv("SSE_KEEPALIVE_SECONDS", "0.1")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.get(f"/mailboxes/{token}/events")
        found = False
        for _ in range(6):
            frame = await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
            if frame.startswith(b": keepalive"):
                found = True
                break
        assert found
        resp.close()
    finally:
        await client.close()


def test_subscription_lease_expires_and_renews():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128, subscription_ttl=30 * 86400, max_subscriptions=16)
    token = "00000000-0000-0000-0000-000000000009"
    sub = store.add_subscription(token, "unifiedpush", "https://example.test/hook", None)
    assert sub is not None
    assert sub.expires > time.time()
    assert [s.id for s in store.subscriptions_for(token)] == [sub.id]
    # past the 30-day lease it is no longer active (push off)
    assert store.subscriptions_for(token, now=time.time() + 31 * 86400) == []
    renewed = store.renew_subscription(token, sub.id)
    assert renewed is not None and renewed.renewed >= sub.renewed
    assert store.subscriptions_for(token, now=time.time() + 1) != []
    assert store.remove_subscription(token, sub.id) is True
    assert store.subscriptions_for(token) == []


def test_subscription_cap_and_sqlite(tmp_path):
    token = "00000000-0000-0000-0000-00000000000a"
    memory = MailboxStore(None, 30 * 86400, 7 * 86400, 128, subscription_ttl=30 * 86400, max_subscriptions=1)
    assert memory.add_subscription(token, "unifiedpush", "https://a.test/hook", None)
    assert memory.add_subscription(token, "unifiedpush", "https://b.test/hook", None) is None
    disk = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128, subscription_ttl=30 * 86400, max_subscriptions=16)
    first = disk.add_subscription(token, "unifiedpush", "https://a.test/hook", {"p256dh": "x"})
    second = disk.add_subscription(token, "webpush", "https://b.test/hook", None)
    assert {s.id for s in disk.subscriptions_for(token)} == {first.id, second.id}
    assert disk.remove_subscriptions(token, channel="unifiedpush") == 1
    assert [s.id for s in disk.subscriptions_for(token)] == [second.id]
    assert disk.remove_subscriptions(token) == 1
    assert disk.subscriptions_for(token) == []


@pytest.mark.asyncio
async def test_notify_sends_data_only_trigger_to_subscription(monkeypatch):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "127.0.0.1")
    received = []

    async def hook(request):
        received.append(await request.json())
        return web.json_response({"ok": True})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/hook", hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        endpoint = f"http://127.0.0.1:{receiver.server.port}/hook"
        created = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
        assert created.status == 201
        subscription = await created.json()
        listed = await (await client.get(f"/mailboxes/{token}/subscriptions")).json()
        assert [s["id"] for s in listed["subscriptions"]] == [subscription["id"]]
        # the endpoint/token is a secret and is never listed
        assert "endpoint" not in listed["subscriptions"][0]
        await client.post("/notify", json={"uuid": token, "message": "boom", "secret": "classified"})
        await asyncio.sleep(0.4)
        assert received and received[0]["type"] == "page"
        assert "mailbox" not in received[0]  # hash-only: no raw UUID on the wire
        # rotating hash alongside the raw mailbox (sha256("<uuid>:<unix-hour>"),
        # tolerant of an hour tick mid-test)
        hour = int(time.time() // 3600)
        candidates = {hashlib.sha256(f"{token}:{h}".encode()).hexdigest() for h in (hour, hour - 1)}
        assert received[0]["mailbox_hash"] in candidates
        assert received[0]["mailbox_hash"] != token
        # data-only: the trigger never carries message content
        assert "message" not in received[0] and "secret" not in received[0]
        assert (await client.delete(f"/mailboxes/{token}/subscriptions/{subscription['id']}")).status == 200
        received.clear()
        await client.post("/notify", json={"uuid": token, "message": "again"})
        await asyncio.sleep(0.4)
        assert received == []
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_subscription_validation(monkeypatch):
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        bad = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": "ftp://nope"})
        assert bad.status == 400
        missing = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush"})
        assert missing.status == 400
        unknown = await client.post(f"/mailboxes/{token}/subscriptions", json={"id": "does-not-exist"})
        assert unknown.status == 404
    finally:
        await client.close()


def test_subscription_warning_before_expiry():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128, subscription_ttl=2 * 86400, max_subscriptions=16)
    token = "00000000-0000-0000-0000-00000000000b"
    sub = store.add_subscription(token, "unifiedpush", "https://e.test/hook", None)
    # lease (2d) is inside the 3-day warning window
    assert [s.id for s in store.subscriptions_nearing_expiry(time.time(), 3 * 86400)] == [sub.id]
    store.mark_warned(sub.id)
    assert store.subscriptions_nearing_expiry(time.time(), 3 * 86400) == []
    store.renew_subscription(token, sub.id)
    assert [s.id for s in store.subscriptions_nearing_expiry(time.time(), 3 * 86400)] == [sub.id]


@pytest.mark.asyncio
async def test_subscription_expiry_warning_reaches_endpoint(monkeypatch):
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "127.0.0.1")
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "1")
    monkeypatch.setenv("SUBSCRIPTION_TTL_DAYS", "0.01")
    monkeypatch.setenv("SUBSCRIPTION_WARN_DAYS", "1")
    received = []

    async def hook(request):
        received.append(await request.json())
        return web.json_response({"ok": True})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/hook", hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        endpoint = f"http://127.0.0.1:{receiver.server.port}/hook"
        await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
        for _ in range(30):
            await asyncio.sleep(0.2)
            if any(item.get("type") == "warning" for item in received):
                break
        assert any(item.get("type") == "warning" and item.get("reason") == "subscription-expiring" for item in received)
        # warnings identify the mailbox both raw (compat) and hashed (rotating)
        warning = next(item for item in received if item.get("type") == "warning")
        assert "mailbox" not in warning
        hour = int(time.time() // 3600)
        candidates = {hashlib.sha256(f"{token}:{h}".encode()).hexdigest() for h in (hour, hour - 1)}
        assert warning["mailbox_hash"] in candidates
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_settings_endpoint_exposes_client_relevant_config(monkeypatch):
    monkeypatch.setenv("MESSAGE_TTL_DAYS", "3")
    monkeypatch.setenv("MAILBOX_TTL_DAYS", "10")
    monkeypatch.setenv("MAX_MESSAGES_PER_MAILBOX", "50")
    monkeypatch.setenv("SUBSCRIPTION_TTL_DAYS", "7")
    monkeypatch.setenv("SUBSCRIPTION_WARN_DAYS", "2")
    monkeypatch.setenv("WAIT_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("SSE_KEEPALIVE_SECONDS", "20")
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "1800")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/settings")
        assert resp.status == 200
        data = await resp.json()
        assert data["version"] == __version__ and data["build"] == __build__
        assert data["limits"]["max_messages_per_mailbox"] == 50
        assert data["retention"]["message_ttl_seconds"] == 3 * 86400
        assert data["retention"]["mailbox_ttl_seconds"] == 10 * 86400
        assert data["wait"]["timeout_seconds"] == 90
        assert data["sse"]["keepalive_seconds"] == 20
        assert data["subscriptions"]["lease_seconds"] == 7 * 86400
        assert data["subscriptions"]["warn_seconds"] == 2 * 86400
        assert "unifiedpush" in data["subscriptions"]["channels"]
        assert data["cleanup_interval_seconds"] == 1800
        # fresh server time for client clock-offset alignment (rotating hashes)
        assert isinstance(data["server_time"], int)
        assert abs(data["server_time"] - int(time.time())) < 60
        # never leak secrets
        assert "secret" not in str(data).lower()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_mailbox_status_reports_push_state(monkeypatch):
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "e.test")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        status = await (await client.get(f"/mailboxes/{token}/status")).json()
        assert status["mailbox"] == token
        assert status["messages"] == 0
        assert status["push"]["enabled"] is False
        assert status["push"]["next_expiry"] is None
        await client.post("/notify", json={"uuid": token, "message": "hi"})
        await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": "https://e.test/hook"})
        status = await (await client.get(f"/mailboxes/{token}/status")).json()
        assert status["messages"] == 1
        assert status["push"]["enabled"] is True
        assert status["push"]["subscriptions"] == 1
        assert status["push"]["channels"] == ["unifiedpush"]
        assert status["push"]["next_expiry"] > time.time()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ntfy_channel_publishes_content_free_wakeup(monkeypatch):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    received = []

    async def hook(request):
        received.append({"topic": request.match_info["topic"], "title": request.headers.get("Title"), "body": await request.text()})
        return web.json_response({"ok": True})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/{topic}", hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    base = f"http://127.0.0.1:{receiver.server.port}"
    monkeypatch.setenv("NTFY_URL", base)
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "ntfy", "topic": "pager-test"})
        assert created.status == 201
        settings = await (await client.get("/settings")).json()
        assert "ntfy" in settings["subscriptions"]["channels"]
        assert settings["subscriptions"]["ntfy_url"] == base
        listed = await (await client.get(f"/mailboxes/{token}/subscriptions")).json()
        assert "pager-test" not in json.dumps(listed)
        await client.post("/notify", json={"uuid": token, "message": "secret-content"})
        await asyncio.sleep(0.4)
        assert received and received[0]["topic"] == "pager-test"
        assert received[0]["title"] == "PagerMCP"
        # hash-only: the body carries the rotating hash, never the UUID
        assert token not in received[0]["body"]
        assert "mailbox_hash:" in received[0]["body"]
        # data-only: the wake-up never carries the message content
        assert "secret-content" not in received[0]["body"]
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_ntfy_channel_requires_config(monkeypatch):
    monkeypatch.delenv("NTFY_URL", raising=False)
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "ntfy", "topic": "x"})
        assert resp.status == 400
    finally:
        await client.close()


def _fcm_service_account(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    path = tmp_path / "fcm.json"
    path.write_text(json.dumps({"client_email": "svc@test.iam.gserviceaccount.com", "private_key": pem, "project_id": "testproj"}))
    return path


@pytest.mark.asyncio
async def test_fcm_channel_sends_data_only(monkeypatch, tmp_path):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    sent = []
    token_calls = []

    async def token_hook(request):
        token_calls.append(await request.post())
        return web.json_response({"access_token": "test-access", "expires_in": 3600})

    async def send_hook(request):
        sent.append(await request.json())
        return web.json_response({"name": "projects/testproj/messages/1"})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/token", token_hook), web.post("/v1/projects/{tail:.*}", send_hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    base = f"http://127.0.0.1:{receiver.server.port}"
    monkeypatch.setenv("FCM_CREDENTIALS", str(_fcm_service_account(tmp_path)))
    monkeypatch.setenv("FCM_PROJECT_ID", "testproj")
    monkeypatch.setenv("FCM_BASE_URL", base)
    monkeypatch.setenv("FCM_TOKEN_URL", f"{base}/token")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "fcm", "token": "device-token-1234567890"})
        assert created.status == 201
        settings = await (await client.get("/settings")).json()
        assert "fcm" in settings["subscriptions"]["channels"]
        assert settings["subscriptions"]["fcm_enabled"] is True
        listed = await (await client.get(f"/mailboxes/{token}/subscriptions")).json()
        assert "device-token-1234567890" not in json.dumps(listed)
        await client.post("/notify", json={"uuid": token, "message": "secret-content"})
        await asyncio.sleep(0.5)
        assert token_calls and token_calls[0]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        assert sent
        message = sent[0]["message"]
        assert message["token"] == "device-token-1234567890"
        assert message["android"]["priority"] == "high"
        assert message["data"]["type"] == "page"
        assert "mailbox" not in message["data"]
        assert message["data"]["mailbox_hash"]
        # data-only by default: the wake-up never carries the message content
        assert "secret-content" not in json.dumps(sent[0])
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_fcm_invalid_token_removes_subscription(monkeypatch, tmp_path):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")

    async def token_hook(request):
        return web.json_response({"access_token": "test-access", "expires_in": 3600})

    async def send_hook(request):
        return web.json_response({"error": {"status": "INVALID_ARGUMENT"}}, status=400)

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/token", token_hook), web.post("/v1/projects/{tail:.*}", send_hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    base = f"http://127.0.0.1:{receiver.server.port}"
    monkeypatch.setenv("FCM_CREDENTIALS", str(_fcm_service_account(tmp_path)))
    monkeypatch.setenv("FCM_PROJECT_ID", "testproj")
    monkeypatch.setenv("FCM_BASE_URL", base)
    monkeypatch.setenv("FCM_TOKEN_URL", f"{base}/token")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "fcm", "token": "device-token-1234567890"})
        await client.post("/notify", json={"uuid": token, "message": "x"})
        await asyncio.sleep(0.5)
        listed = await (await client.get(f"/mailboxes/{token}/subscriptions")).json()
        assert listed["subscriptions"] == []
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_fcm_token_can_be_overwritten_but_not_read(monkeypatch, tmp_path):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    sent = []

    async def token_hook(request):
        return web.json_response({"access_token": "test-access", "expires_in": 3600})

    async def send_hook(request):
        sent.append(await request.json())
        return web.json_response({"name": "ok"})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/token", token_hook), web.post("/v1/projects/{tail:.*}", send_hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    base = f"http://127.0.0.1:{receiver.server.port}"
    monkeypatch.setenv("FCM_CREDENTIALS", str(_fcm_service_account(tmp_path)))
    monkeypatch.setenv("FCM_PROJECT_ID", "testproj")
    monkeypatch.setenv("FCM_BASE_URL", base)
    monkeypatch.setenv("FCM_TOKEN_URL", f"{base}/token")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        mailbox = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{mailbox}/subscriptions", json={"channel": "fcm", "token": "device-token-OLD-000000"})
        subscription = await created.json()
        # overwrite the token via the id (write-only), never reading it back
        rotated = await client.post(f"/mailboxes/{mailbox}/subscriptions", json={"id": subscription["id"], "channel": "fcm", "token": "device-token-NEW-999999"})
        assert rotated.status == 200
        await client.post("/notify", json={"uuid": mailbox, "message": "x"})
        await asyncio.sleep(0.5)
        assert sent and sent[-1]["message"]["token"] == "device-token-NEW-999999"
        # an empty value only renews; it must not clobber the stored token
        renewed = await client.post(f"/mailboxes/{mailbox}/subscriptions", json={"id": subscription["id"], "channel": "fcm", "token": ""})
        assert renewed.status == 200
        sent.clear()
        await client.post("/notify", json={"uuid": mailbox, "message": "y"})
        await asyncio.sleep(0.5)
        assert sent and sent[-1]["message"]["token"] == "device-token-NEW-999999"
        listed = await (await client.get(f"/mailboxes/{mailbox}/subscriptions")).json()
        blob = json.dumps(listed)
        assert subscription["id"] in blob
        assert "device-token-OLD-000000" not in blob and "device-token-NEW-999999" not in blob
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_fcm_channel_requires_config(monkeypatch):
    monkeypatch.delenv("FCM_CREDENTIALS", raising=False)
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "fcm", "token": "device-token-1234567890"})
        assert resp.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_webclient_mode_retains_ack_until_new_message(monkeypatch):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        enabled = await client.post(f"/mailboxes/{token}/mode", json={"webclient": True})
        assert enabled.status == 200
        body = await enabled.json()
        assert body["webclient"] is True and body["expires"] > time.time()

        accepted = await client.post("/notify", json={"uuid": token, "message": "first"})
        page_id = (await accepted.json())["id"]
        delivered = await (await client.get(f"/mailboxes/{token}/wait?timeout_seconds=3")).json()
        assert delivered["id"] == page_id and delivered["acked"] is False

        acked = await (await client.post(f"/mailboxes/{token}/ack", json={"id": page_id})).json()
        assert acked["acked"] is True and acked["retained"] is True

        messages = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["id"] for m in messages] == [page_id]
        assert messages[0]["acked"] is True

        # a retained (acked) page is never redelivered by /wait
        again = await client.get(f"/mailboxes/{token}/wait?timeout_seconds=0.05")
        assert again.status == 408

        # a new message is queued normally; the retained (read) copy stays until
        # the queue is full, then the oldest read message is evicted
        await client.post("/notify", json={"uuid": token, "message": "second"})
        messages = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["message"] for m in messages] == ["first", "second"]
        assert [m["acked"] for m in messages] == [True, False]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_webclient_mode_disable_drops_retained(monkeypatch):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post(f"/mailboxes/{token}/mode", json={"webclient": True})
        accepted = await client.post("/notify", json={"uuid": token, "message": "keep"})
        page_id = (await accepted.json())["id"]
        await client.post(f"/mailboxes/{token}/ack", json={"id": page_id})
        assert len((await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]) == 1
        disabled = await client.post(f"/mailboxes/{token}/mode", json={"webclient": False})
        assert (await disabled.json())["webclient"] is False
        assert (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_webclient_mode_evicts_oldest_read_when_full(monkeypatch):
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("MAX_MESSAGES_PER_MAILBOX", "2")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post(f"/mailboxes/{token}/mode", json={"webclient": True})
        first = await (await client.post("/notify", json={"uuid": token, "message": "a"})).json()
        await client.post(f"/mailboxes/{token}/ack", json={"id": first["id"]})
        assert (await client.post("/notify", json={"uuid": token, "message": "b"})).status == 202
        # queue is full (a=read, b=unread): a new message evicts the oldest read one
        assert (await client.post("/notify", json={"uuid": token, "message": "c"})).status == 202
        messages = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["message"] for m in messages] == ["b", "c"]
        assert all(m["acked"] is False for m in messages)
    finally:
        await client.close()


def test_webclient_mode_lease_expiry_drops_retained():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    token = "00000000-0000-0000-0000-00000000000c"
    page = store.enqueue(token, {"message": "x"})
    store.set_webclient(token, time.time() + 0.05)
    store.retain(token, page.id)
    assert store.pending(token)[0].acked is True
    time.sleep(0.1)
    store.purge()
    assert store.pending(token) == []
    assert store.webclient_active(token) is False


@pytest.mark.asyncio
async def test_messages_order_query(monkeypatch):
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        await client.post("/notify", json={"uuid": token, "message": "one"})
        await asyncio.sleep(0.02)
        await client.post("/notify", json={"uuid": token, "message": "two"})
        oldest = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        newest = (await (await client.get(f"/mailboxes/{token}/messages?order=newest")).json())["messages"]
        assert [m["message"] for m in oldest] == ["one", "two"]
        assert [m["message"] for m in newest] == ["two", "one"]
        # the queue itself stays FIFO: /wait returns the oldest
        delivered = await (await client.get(f"/mailboxes/{token}/wait?timeout_seconds=2")).json()
        assert delivered["message"] == "one"
        bad = await client.get(f"/mailboxes/{token}/messages?order=sideways")
        assert bad.status == 400
    finally:
        await client.close()


async def _p2p_post(client, token, p2p_id, message="m", expires_in=3600.0):
    body = {"p2p": True, "p2p_id": p2p_id, "p2p_expires_at": time.time() + expires_in, "message": message}
    return await client.post("/notify", headers={"Authorization": f"Bearer {token}"}, json=body)


@pytest.mark.asyncio
async def test_p2p_disabled_rejects(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "false")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await _p2p_post(client, token, str(uuid.uuid4()))
        assert resp.status == 403
        assert (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_repeated_post_is_duplicate(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        p2p_id = str(uuid.uuid4())
        first = await _p2p_post(client, token, p2p_id, "hello")
        assert first.status == 200
        d1 = await first.json()
        assert d1["duplicate"] is False
        second = await _p2p_post(client, token, p2p_id, "hello")
        assert second.status == 200
        d2 = await second.json()
        assert d2["duplicate"] is True and d2["id"] == d1["id"]
        messages = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["id"] for m in messages] == [d1["id"]]
        # the delivered message keeps the p2p id so the client can dedupe too
        assert messages[0]["p2p_id"] == p2p_id
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_same_id_different_payload_conflicts(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        p2p_id = str(uuid.uuid4())
        assert (await _p2p_post(client, token, p2p_id, "one")).status == 200
        conflict = await _p2p_post(client, token, p2p_id, "two")
        assert conflict.status == 409
        messages = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert len(messages) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_expired_is_rejected_and_stored_nowhere(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        p2p_id = str(uuid.uuid4())
        resp = await _p2p_post(client, token, p2p_id, "old", expires_in=-60)
        assert resp.status == 410
        assert (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"] == []
        # a later (valid) post with the same id is new, proving nothing was cached
        ok = await _p2p_post(client, token, p2p_id, "old")
        assert (await ok.json())["duplicate"] is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_expiry_beyond_max_age_rejected(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("P2P_MAX_MESSAGE_AGE_SECONDS", "100")
    monkeypatch.setenv("MESSAGE_TTL_DAYS", "7")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await _p2p_post(client, token, str(uuid.uuid4()), expires_in=500)
        assert resp.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_invalid_id_rejected(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        resp = await _p2p_post(client, token, "not-a-uuid")
        assert resp.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_ack_keeps_dedupe_entry(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        p2p_id = str(uuid.uuid4())
        first = await (await _p2p_post(client, token, p2p_id, "keep")).json()
        await client.post(f"/mailboxes/{token}/ack", json={"id": first["id"]})
        assert (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"] == []
        # late duplicate after the message was acked is still recognised
        again = await (await _p2p_post(client, token, p2p_id, "keep")).json()
        assert again["duplicate"] is True and again["id"] == first["id"]
        assert (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_concurrent_identical_posts_create_one_message(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        p2p_id = str(uuid.uuid4())
        responses = await asyncio.gather(_p2p_post(client, token, p2p_id), _p2p_post(client, token, p2p_id))
        bodies = [await r.json() for r in responses]
        assert sorted(b["duplicate"] for b in bodies) == [False, True]
        assert bodies[0]["id"] == bodies[1]["id"]
        messages = (await (await client.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert len(messages) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_p2p_flag_required_for_dedupe(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        p2p_id = str(uuid.uuid4())
        # normal notify that happens to carry a p2p_id but no p2p flag: no cache
        normal = await client.post("/notify", headers={"Authorization": f"Bearer {token}"}, json={"message": "a", "p2p_id": p2p_id})
        assert normal.status == 202
        p2p = await _p2p_post(client, token, p2p_id, "a")
        assert (await p2p.json())["duplicate"] is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_settings_reports_p2p(monkeypatch):
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "true")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("P2P_DEDUPE_MAX_ENTRIES", "42")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        data = await (await client.get("/settings")).json()
        assert data["p2p"]["enabled"] is True
        assert data["p2p"]["max_entries"] == 42
        assert data["p2p"]["dedupe_ttl_seconds"] > 0
        assert data["p2p"]["max_message_age_seconds"] > 0
    finally:
        await client.close()


def test_p2p_cache_persists_across_restart(tmp_path):
    token = "00000000-0000-0000-0000-00000000000d"
    expires = time.time() + 3600
    store = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128, 0, 16, 1000, 10)
    status, page = store.p2p_enqueue(token, "p2p-1", {"message": "a"}, "hash", expires)
    assert status == "new"
    # a fresh store on the same DATA_DIR still remembers the id
    restarted = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128, 0, 16, 1000, 10)
    status, message_id = restarted.p2p_enqueue(token, "p2p-1", {"message": "a"}, "hash", expires)
    assert status == "duplicate" and message_id == page.id


def test_p2p_cache_capacity_evicts_oldest():
    token = "00000000-0000-0000-0000-00000000000e"
    expires = time.time() + 3600
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128, 0, 16, 10, 1)
    assert store.p2p_enqueue(token, "id-1", {"message": "1"}, "h1", expires)[0] == "new"
    # per-mailbox cap is 1: adding id-2 evicts id-1
    assert store.p2p_enqueue(token, "id-2", {"message": "2"}, "h2", expires)[0] == "new"
    # id-1 was evicted, so it is new again (and evicts id-2)
    assert store.p2p_enqueue(token, "id-1", {"message": "1"}, "h1", expires)[0] == "new"


@pytest.mark.asyncio
async def test_subscription_blocks_non_public_endpoints_by_default():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        for endpoint in [
            "http://127.0.0.1:9/hook",
            "http://localhost:9/hook",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.10/hook",
            "http://10.0.0.5/hook",
            "http://172.16.0.1/hook",
            "http://[::1]:9/hook",
            "http://0.0.0.0/hook",
            "http://100.64.0.1/hook",
            "http://100.127.255.255/hook",
            "http://192.0.2.1/hook",
            "http://198.51.100.1/hook",
            "http://203.0.113.1/hook",
            "http://198.18.0.1/hook",
            "http://[::ffff:127.0.0.1]/hook",
            "http://224.0.0.1/hook",
            "http://255.255.255.255/hook",
            "http://[ff02::1]/hook",
        ]:
            resp = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
            assert resp.status == 400, endpoint
        # public addresses are fine without any DNS lookup (100.128.x is outside CGNAT)
        for endpoint in ["https://93.184.215.14/hook", "http://100.128.0.1/hook"]:
            ok = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
            assert ok.status == 201, endpoint
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_subscription_allowlist_exempts_host_and_cidr(monkeypatch):
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "up.internal.example, 10.13.40.0/24")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        allowed_host = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": "https://up.internal.example/hook"})
        assert allowed_host.status == 201
        allowed_net = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": "http://10.13.40.50/hook"})
        assert allowed_net.status == 201
        other_private = await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": "http://10.0.0.5/hook"})
        assert other_private.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_push_trigger_never_follows_redirects(monkeypatch):
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "127.0.0.1")
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    followed = []

    async def redirect_hook(request):
        raise web.HTTPFound(location=f"http://127.0.0.1:{request.url.port}/landed")

    async def landed(request):
        followed.append(await request.json())
        return web.json_response({"ok": True})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/hook", redirect_hook), web.post("/landed", landed)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        endpoint = f"http://127.0.0.1:{receiver.server.port}/hook"
        await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
        await client.post("/notify", json={"uuid": token, "message": "redirect test"})
        await asyncio.sleep(0.5)
        assert followed == []
    finally:
        await client.close()
        await receiver.close()


def test_drop_privileges_defaults_to_nobody(tmp_path, monkeypatch):
    from pager_mcp import server as srv

    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "setgroups", lambda g: calls.append(("setgroups", g)))
    monkeypatch.setattr(os, "setgid", lambda g: calls.append(("setgid", g)))
    monkeypatch.setattr(os, "setuid", lambda u: calls.append(("setuid", u)))
    monkeypatch.setattr(os, "chown", lambda p, u, g: calls.append(("chown", str(p), u, g)))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("PAGER_UID", raising=False)
    monkeypatch.delenv("PAGER_GID", raising=False)
    monkeypatch.delenv("PAGER_LOG_FILE", raising=False)
    srv.drop_privileges()
    assert ("setuid", 65534) in calls
    assert ("setgid", 65534) in calls
    assert calls.index(("setgid", 65534)) < calls.index(("setuid", 65534))
    assert ("chown", str(tmp_path), 65534, 65534) in calls


def test_drop_privileges_noop_when_unprivileged(monkeypatch):
    from pager_mcp import server as srv

    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    def boom(*a):
        raise AssertionError("must not be called when already unprivileged")

    monkeypatch.setattr(os, "setuid", boom)
    monkeypatch.setattr(os, "setgid", boom)
    srv.drop_privileges()


def test_client_parse_message_skips_malformed_lines():
    from pager_mcp.client import parse_message

    assert parse_message('{"id": 1, "method": "initialize"}') == {"id": 1, "method": "initialize"}
    assert parse_message("not json at all") is None
    assert parse_message('{"broken": ') is None
    assert parse_message("[1, 2, 3]") is None
    assert parse_message("42") is None


def test_session_file_ownership_does_not_follow_symlinks(tmp_path, monkeypatch):
    if os.geteuid() != 0:
        pytest.skip("chown to another uid requires root")
    from pager_mcp.client import fix_session_file_ownership

    target = tmp_path / "target"
    target.write_text("x")
    link = tmp_path / ".pager_session"
    link.symlink_to(target)
    monkeypatch.setenv("PAGER_UID", "65534")
    monkeypatch.setenv("PAGER_GID", "65534")
    fix_session_file_ownership(link)
    assert target.stat().st_uid != 65534  # the target is untouched
    assert os.lstat(link).st_uid == 65534  # only the link itself changed


def test_pager_sh_json_escape_handles_control_chars():
    script = 'eval "$(sed -n \'/^json_escape()/,/^}/p\' sample/pager.sh)"; json_escape "$1"'
    arg = 'a\tb\rc\x01d"e\\f'
    out = subprocess.run(["sh", "-c", script, "sh", arg], capture_output=True, text=True)
    assert out.returncode == 0
    result = out.stdout
    assert "\t" not in result and "\r" not in result and "\x01" not in result
    assert "a bcd" in result
    assert '\\"' in result


def test_pager_sh_session_file_must_contain_uuid(tmp_path):
    good = tmp_path / "good"
    good.write_text("550e8400-e29b-41d4-a716-446655440000\n")
    bad = tmp_path / "bad"
    bad.write_text("not-a-uuid\n")
    wrong_len = tmp_path / "wrong-len"
    wrong_len.write_text("8f4812af-ffe1-484f-b73f-314a3e01b0063\n")  # 37 chars
    extract = (
        "eval \"$(sed -n '/^UUID_PATTERN=/p;/^UUID_ERROR=/p;"
        "/^is_uuid()/,/^}/p;/^looks_like_uuid()/,/^}/p;"
        "/^uuid_shape_error()/,/^}/p;/^resolve_uuid()/,/^}/p' sample/pager.sh)\"; "
        "SESSION=\"$1\"; resolve_uuid && exit 0; echo \"$UUID_ERROR\"; exit 1"
    )
    ok = subprocess.run(["sh", "-c", extract, "sh", str(good)])
    assert ok.returncode == 0
    bad_result = subprocess.run(["sh", "-c", extract, "sh", str(bad)], capture_output=True, text=True)
    assert bad_result.returncode != 0
    assert "invalid UUID" in bad_result.stdout
    wrong_result = subprocess.run(["sh", "-c", extract, "sh", str(wrong_len)], capture_output=True, text=True)
    assert wrong_result.returncode != 0
    assert "got 37 characters, expected 36" in wrong_result.stdout


@pytest.mark.asyncio
async def test_settings_can_hide_ntfy_url(monkeypatch):
    monkeypatch.setenv("NTFY_URL", "https://ntfy.internal.example")
    monkeypatch.setenv("SETTINGS_HIDE_NTFY_URL", "1")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        data = await (await client.get("/settings")).json()
        assert "ntfy_url" not in data["subscriptions"]
        assert "ntfy" in data["subscriptions"]["channels"]
    finally:
        await client.close()


def test_purge_indexes_exist(tmp_path):
    store = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128)
    names = {row[1] for row in store.db.execute("SELECT type, name FROM sqlite_master WHERE type='index'")}
    assert "pages_created_idx" in names
    assert "push_subscriptions_expires_idx" in names


@pytest.mark.asyncio
async def test_root_readme_is_rendered_once(monkeypatch):
    import pager_mcp.server as srv

    calls = []
    real = srv.markdown.markdown

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(srv.markdown, "markdown", counting)
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        r1 = await client.get("/")
        r2 = await client.get("/")
        assert r1.status == 200 and r2.status == 200
        assert (await r1.text()) == (await r2.text())
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_mailbox_hash_can_be_disabled_and_period_configurable(monkeypatch):
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "127.0.0.1")
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("MAILBOX_HASH_ENABLED", "0")
    monkeypatch.setenv("MAILBOX_HASH_PERIOD_SECONDS", "1800")
    received = []

    async def hook(request):
        received.append(await request.json())
        return web.json_response({"ok": True})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/hook", hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        assert settings["subscriptions"]["identity"] == "uuid"
        assert settings["subscriptions"]["identity_period_seconds"] == 1800
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        endpoint = f"http://127.0.0.1:{receiver.server.port}/hook"
        await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
        await client.post("/notify", json={"uuid": token, "message": "no hash"})
        await asyncio.sleep(0.4)
        assert received and received[0]["mailbox"] == token
        assert "mailbox_hash" not in received[0]
    finally:
        await client.close()
        await receiver.close()


@pytest.mark.asyncio
async def test_mailbox_hash_custom_period_and_settings(monkeypatch):
    monkeypatch.setenv("PUSH_ENDPOINT_ALLOWLIST", "127.0.0.1")
    monkeypatch.setenv("CLEANUP_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("MAILBOX_HASH_PERIOD_SECONDS", "1800")
    received = []

    async def hook(request):
        received.append(await request.json())
        return web.json_response({"ok": True})

    receiver_app = web.Application()
    receiver_app.add_routes([web.post("/hook", hook)])
    receiver = TestClient(TestServer(receiver_app))
    await receiver.start_server()
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        assert settings["subscriptions"]["identity"] == "hash"
        assert settings["subscriptions"]["identity_period_seconds"] == 1800
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        endpoint = f"http://127.0.0.1:{receiver.server.port}/hook"
        await client.post(f"/mailboxes/{token}/subscriptions", json={"channel": "unifiedpush", "endpoint": endpoint})
        await client.post("/notify", json={"uuid": token, "message": "half hour"})
        await asyncio.sleep(0.4)
        period = int(time.time() // 1800)
        candidates = {hashlib.sha256(f"{token}:{p}".encode()).hexdigest() for p in (period, period - 1)}
        assert received and received[0]["mailbox_hash"] in candidates
    finally:
        await client.close()
        await receiver.close()


import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

GPG_AVAILABLE = shutil.which("gpg") is not None
requires_gpg = pytest.mark.skipif(not GPG_AVAILABLE, reason="gpg is not installed")


def gpg_encrypt(armored_public_key: str, plaintext: str, home: Path) -> str:
    home.mkdir(exist_ok=True)
    home.chmod(0o700)
    subprocess.run(["gpg", "--homedir", str(home), "--batch", "--import"], input=armored_public_key.encode(), capture_output=True, check=True)
    result = subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--yes", "--armor", "--encrypt", "--trust-model", "always", "--recipient", "PagerMCP"],
        input=plaintext.encode(),
        capture_output=True,
        check=True,
    )
    return result.stdout.decode()


@requires_gpg
@pytest.mark.asyncio
async def test_p2p_gpg_settings_and_encrypted_uuid_flow(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        p2p = settings["p2p"]
        assert p2p["gpg_enabled"] is True
        assert "BEGIN PGP PUBLIC KEY BLOCK" in p2p["public_key"]
        assert p2p["key_id"]

        token = (await (await client.post("/mailboxes")).json())["uuid"]
        armored = gpg_encrypt(p2p["public_key"], token, tmp_path / "client-gnupg")
        # the wire format is ciphertext, never the UUID itself
        assert armored != token and token not in armored
        import re as _re
        assert not _re.match(r"^[0-9a-f-]{36}$", armored.strip())

        expires = int(time.time()) + 3600
        p2p_id = str(uuid.uuid4())
        first = await client.post("/notify", json={"p2p": True, "p2p_id": p2p_id, "p2p_expires_at": expires, "mailbox_encrypted": armored, "key_id": p2p["key_id"], "message": "secret"})
        assert first.status == 200
        assert (await first.json())["duplicate"] is False
        # the server decrypted and routed to the right mailbox
        messages = await (await client.get(f"/mailboxes/{token}/messages")).json()
        assert len(messages["messages"]) == 1
        # dedupe still works on the decrypted mailbox
        second = await client.post("/notify", json={"p2p": True, "p2p_id": p2p_id, "p2p_expires_at": expires, "mailbox_encrypted": armored, "key_id": p2p["key_id"], "message": "secret"})
        assert (await second.json())["duplicate"] is True
    finally:
        await client.close()


@requires_gpg
@pytest.mark.asyncio
async def test_p2p_plain_uuid_rejected_and_bad_ciphertext_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        plain = await client.post("/notify", json={"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "uuid": token, "message": "x"})
        assert plain.status == 400
        bad = await client.post("/notify", json={"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "mailbox_encrypted": "not-a-gpg-message"})
        assert bad.status == 400
        missing = await client.post("/notify", json={"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "message": "x"})
        assert missing.status == 400
    finally:
        await client.close()


@requires_gpg
@pytest.mark.asyncio
async def test_p2p_plain_uuid_allowed_when_gpg_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        assert settings["p2p"]["gpg_enabled"] is False
        assert settings["p2p"]["public_key"] is None
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        response = await client.post("/notify", json={"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "uuid": token, "message": "x"})
        assert response.status == 200
    finally:
        await client.close()


@requires_gpg
def test_gpg_key_renews_near_expiry_and_old_key_still_decrypts(tmp_path):
    from pager_mcp.gpgkeys import GpgKeyring

    home = tmp_path / "gnupg"
    home.mkdir()
    home.chmod(0o700)
    subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--yes", "--gen-key"],
        input=b"%no-protection\nKey-Type: RSA\nKey-Length: 2048\nName-Real: PagerMCP\nExpire-Date: 1d\n%commit\n",
        capture_output=True,
        check=True,
    )
    old_public = subprocess.run(["gpg", "--homedir", str(home), "--armor", "--export", "PagerMCP"], capture_output=True, check=True).stdout.decode()

    ring = GpgKeyring(str(tmp_path))
    ring.home = home
    ring.ensure()  # key expires within the renewal window -> a second key is made
    pub_records = subprocess.run(["gpg", "--homedir", str(home), "--list-keys", "--with-colons"], capture_output=True, check=True).stdout.decode()
    assert sum(1 for line in pub_records.splitlines() if line.startswith("pub:")) == 2
    assert ring.public_key() != old_public  # the newest key is advertised now

    # a message encrypted to the OLD key still decrypts during the overlap
    armored = gpg_encrypt(old_public, "550e8400-e29b-41d4-a716-446655440000", tmp_path / "client2")
    assert ring.decrypt(armored) == "550e8400-e29b-41d4-a716-446655440000"

    # the legacy public key placeholder exposes the previous keypair
    assert ring.legacy_public_key() == old_public
    assert ring.legacy_key_id() is not None and ring.legacy_key_id() != ring.key_id()


@pytest.mark.asyncio
async def test_doc_endpoint_serves_self_contained_documentation():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/doc")
        assert resp.status == 200
        assert "text/html" in resp.headers["Content-Type"]
        body = await resp.text()
        assert "PagerMCP" in body
        assert "mailbox_hash" in body
        assert "mailbox_encrypted" in body
        assert "identity_period_seconds" in body
        # fully self-contained: inline stylesheet, no external resources
        assert "<style>" in body
        assert "<link" not in body
        assert "cdn." not in body
        assert "https://cdn" not in body
    finally:
        await client.close()


def test_gpg_binary_resolves_even_without_path(monkeypatch):
    from pager_mcp import gpgkeys

    monkeypatch.setattr(gpgkeys.shutil, "which", lambda _: None)
    resolved = gpgkeys._gpg_binary()
    assert resolved is not None and os.path.exists(resolved)


def _mesh_pair(monkeypatch, port_a=18881, port_b=18882):
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_a = build_app()
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", url_a)
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=port_a))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=port_b))
    return a, b, url_a, url_b


@pytest.mark.asyncio
async def test_mesh_redirects_unknown_mailbox_to_owner_and_creates_otherwise(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    a, b, url_a, url_b = _mesh_pair(monkeypatch)
    await a.start_server()
    await b.start_server()
    try:
        token = (await (await a.post("/mailboxes")).json())["uuid"]
        resp = await b.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"].startswith(url_a)
        followed = await a.get(f"/mailboxes/{token}/messages")
        assert followed.status == 200
        # unknown everywhere: no redirect, it is simply created locally
        fresh = str(uuid.uuid4())
        resp2 = await b.get(f"/mailboxes/{fresh}/messages", allow_redirects=False)
        assert resp2.status == 200
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_mesh_blacklisted_peer_gets_403(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("PAGER_PEER_BLACKLIST", "127.0.0.1")
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18889")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.post("/mesh/query", json={"kind": "mailbox", "hash": "x", "query_id": str(uuid.uuid4()), "hops": 1})
        assert resp.status == 403
    finally:
        await client.close()


def test_mesh_rate_limit_blacklists_abusive_peer():
    from pager_mcp.mesh import Mesh

    mesh = Mesh("", "", "http://x", max_qpm=2)
    assert mesh.note_query("10.0.0.9") is True
    assert mesh.note_query("10.0.0.9") is True
    assert mesh.note_query("10.0.0.9") is False  # over the limit -> blacklisted
    assert mesh.is_blacklisted("10.0.0.9") is True


@requires_gpg
@pytest.mark.asyncio
async def test_mesh_unknown_fingerprint_redirects_to_key_owner(monkeypatch, tmp_path):
    port_a, port_b = 18883, 18884
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("P2P_GPG_ENABLED", "1")
    monkeypatch.setenv("PAGER_PUBLIC_URL", f"http://127.0.0.1:{port_a}")
    monkeypatch.setenv("PAGER_PEERS", f"http://127.0.0.1:{port_b}")
    app_a = build_app()
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "b"))
    monkeypatch.setenv("PAGER_PUBLIC_URL", f"http://127.0.0.1:{port_b}")
    monkeypatch.setenv("PAGER_PEERS", f"http://127.0.0.1:{port_a}")
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=port_a))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=port_b))
    await a.start_server()
    await b.start_server()
    try:
        settings_a = await (await a.get("/settings")).json()
        fingerprint = settings_a["p2p"]["key_id"]
        token = (await (await a.post("/mailboxes")).json())["uuid"]
        armored = gpg_encrypt(settings_a["p2p"]["public_key"], token, tmp_path / "client")
        # peering first: B's WHO HAS for that mailbox also exchanges fingerprints
        peek = await b.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert peek.status == 302
        # B does not own that key -> it must 302 to A (the fingerprint owner),
        # now via the peering-exchanged fingerprint mapping (no extra lookup)
        payload = {"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "mailbox_encrypted": armored, "key_id": fingerprint, "message": "x"}
        resp = await b.post("/notify", json=payload, allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"].startswith(f"http://127.0.0.1:{port_a}")
        # reposting to the owning instance works
        accepted = await a.post("/notify", json=payload)
        assert accepted.status == 200
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_mesh_hop_limit_is_enforced(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18889")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        assert settings["mesh"]["max_hops"] == 3
        base = {"fingerprint": "deadbeef", "query_id": str(uuid.uuid4())}
        over = await client.post("/mesh/query", json={**base, "hops": 99})
        assert over.status == 403
        exhausted = await client.post("/mesh/query", json={**base, "query_id": str(uuid.uuid4()), "hops": 0})
        assert exhausted.status == 403
        desync = await client.post("/mesh/query", json={**base, "query_id": str(uuid.uuid4()), "hops": 3, "started": 2})
        assert desync.status == 403  # remaining can never exceed started
        assert (await desync.json())["error"] == "hops not in sync"
        # a peer with a different hop budget is clamped to ours (mixed budgets work)
        other_budget = await client.post("/mesh/query", json={**base, "query_id": str(uuid.uuid4()), "hops": 5, "started": 5})
        assert other_budget.status == 200
        fine = await client.post("/mesh/query", json={**base, "query_id": str(uuid.uuid4()), "hops": 3, "started": 3})
        assert fine.status == 200
    finally:
        await client.close()


@requires_gpg
def test_gpg_newkey_env_rotates_and_prunes_legacy_after_two_message_ttls(tmp_path, monkeypatch):
    from pager_mcp.gpgkeys import GpgKeyring

    ring = GpgKeyring(str(tmp_path))
    ring.ensure()
    first_public = ring.public_key()
    first_id = ring.key_id()

    monkeypatch.setenv("P2P_GPG_NEWKEY", "1")
    ring.ensure()  # a new keypair; the first becomes legacy
    assert ring.key_id() != first_id
    assert ring.legacy_public_key() == first_public
    assert ring.legacy_key_id() == first_id
    # both keys decrypt during the legacy window
    armored = gpg_encrypt(first_public, "550e8400-e29b-41d4-a716-446655440000", tmp_path / "client")
    assert ring.decrypt(armored) == "550e8400-e29b-41d4-a716-446655440000"

    monkeypatch.delenv("P2P_GPG_NEWKEY")
    # after 2x the message TTL the legacy key is obsolete and gets pruned
    future = time.time() + 14 * 86400 + 3600
    monkeypatch.setattr(time, "time", lambda: future)
    ring.ensure()
    assert ring.legacy_public_key() is None
    assert len(ring._public_keypairs()) == 1


@pytest.mark.asyncio
async def test_pager_sh_fork_and_timer():
    received = []

    async def notify_hook(request):
        received.append(await request.json())
        return web.json_response({"accepted": True, "id": "x"})

    app = web.Application()
    app.add_routes([web.post("/notify", notify_hook)])
    receiver = TestClient(TestServer(app))
    await receiver.start_server()
    try:
        env = dict(os.environ, PAGER_URL=f"http://127.0.0.1:{receiver.server.port}")
        start = time.time()
        proc = subprocess.run(
            ["sample/pager.sh", "--fork", "--notify", "--timer", "1", "--message", "wekker", "--session", str(uuid.uuid4()), "--job-id", "fork-timer"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        assert proc.returncode == 0
        assert time.time() - start < 1  # --fork returns immediately
        for _ in range(40):  # poll instead of a fixed sleep (no timing flake)
            if received:
                break
            await asyncio.sleep(0.2)
        assert received and received[0]["message"] == "wekker"
        assert received[0]["JOB_ID"] == "fork-timer"
    finally:
        await receiver.close()


@pytest.mark.asyncio
async def test_invite_link_matches_pagerapp_contact_format(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        scanner_box = str(uuid.uuid4())
        created = await client.post(f"/mailboxes/{token}/invite", json={"u2": scanner_box, "n": "Of loo", "i": "sender-1", "ttl_seconds": 3600, "chat": True})
        assert created.status == 201
        data = await created.json()
        assert data["slug"] and data["url"].endswith("/invite/" + data["slug"])
        uri = data["uri"]
        assert uri.startswith("pagerapp://contact?")
        assert f"u1={token}" in uri
        assert f"u2={scanner_box}" in uri
        assert "s=" in uri
        assert "n=Of+loo" in uri or "n=Of%20loo" in uri
        assert "i=sender-1" in uri

        resolved = await client.get(f"/invite/{data['slug']}")
        assert resolved.status == 200
        resolved_data = await resolved.json()
        assert resolved_data["uri"] == uri
        assert resolved_data["u1"] == token and resolved_data["u2"] == scanner_box

        redirect = await client.get(f"/invite/{data['slug']}?redirect=1", allow_redirects=False)
        assert redirect.status == 302
        assert redirect.headers["Location"] == uri

        qr = await client.get(f"/invite/{data['slug']}/qr")
        assert qr.status == 200
        assert qr.headers["Content-Type"].startswith("image/svg+xml")
        assert b"<svg" in await qr.read()

        missing = await client.get("/invite/niets-bestaat")
        assert missing.status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_invite_plain_pager_address_without_chat_flag(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{token}/invite", json={})
        data = await created.json()
        assert data["uri"] == token  # a plain pager address, no pagerapp scheme
        resolved = await (await client.get(f"/invite/{data['slug']}")).json()
        assert resolved["uri"] == token and resolved["u1"] == token
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_invite_expires(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{token}/invite", json={"ttl_seconds": 60})
        slug = (await created.json())["slug"]
        future = time.time() + 3600
        monkeypatch.setattr(time, "time", lambda: future)
        expired = await client.get(f"/invite/{slug}")
        assert expired.status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_invite_creates_second_mailbox_and_self_destructs_on_first_ack(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{token}/invite", json={"chat": True})
        data = await created.json()
        u2 = data["u2"] if "u2" in data else None
        # the URI carries a fresh, different second mailbox
        import re as _re
        m = _re.search(r"u2=([0-9a-f-]{36})", data["uri"])
        assert m, data["uri"]
        u2 = m.group(1)
        assert u2 != token
        uuid.UUID(u2)  # valid UUID
        # the scanner's mailbox really exists and can be used
        s, d = req = None, None
        msgs = await (await client.get(f"/mailboxes/{u2}/messages")).json()
        assert msgs["messages"] == []
        # before any use the invite resolves
        assert (await client.get(f"/invite/{data['slug']}")).status == 200
        # the first ack in one of the two mailboxes deletes the invite at once
        await client.post("/notify", json={"uuid": u2, "message": "test"})
        page_id = (await (await client.get(f"/mailboxes/{u2}/messages")).json())["messages"][0]["id"]
        await client.post(f"/mailboxes/{u2}/ack", json={"id": page_id})
        assert (await client.get(f"/invite/{data['slug']}")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_invite_uses_forwarded_proto_for_public_https(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        created = await client.post(f"/mailboxes/{token}/invite", json={"chat": True}, headers={"X-Forwarded-Proto": "https"})
        data = await created.json()
        assert data["url"].startswith("https://")
        assert "s=https%3A%2F%2F" in data["uri"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_settings_reports_invites_config(monkeypatch):
    monkeypatch.setenv("INVITE_TTL_SECONDS", "3600")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        data = await (await client.get("/settings")).json()
        assert data["invites"]["ttl_seconds"] == 3600
        assert data["invites"]["scheme"] == "pagerapp"
    finally:
        await client.close()


@requires_gpg
@pytest.mark.asyncio
async def test_mesh_redirect_uses_public_instance_url_not_configured_peer_url(monkeypatch, tmp_path):
    port_a, port_b = 18885, 18886
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("P2P_GPG_ENABLED", "1")
    monkeypatch.setenv("PAGER_PUBLIC_URL", f"http://127.0.0.1:{port_a}")
    monkeypatch.setenv("PAGER_PEERS", f"http://127.0.0.1:{port_b}")
    app_a = build_app()
    # B's public instance URL is different from the base URL A peers with.
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "b"))
    monkeypatch.setenv("PAGER_PUBLIC_URL", "https://public-b.example")
    monkeypatch.setenv("PAGER_PEERS", f"http://127.0.0.1:{port_a}")
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=port_a))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=port_b))
    await a.start_server()
    await b.start_server()
    try:
        settings_b = await (await b.get("/settings")).json()
        fp_b = settings_b["p2p"]["key_id"]
        token = (await (await b.post("/mailboxes")).json())["uuid"]
        # peering: A's WHO HAS for that mailbox also teaches A B's public instance URL
        peek = await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert peek.status == 302
        armored = gpg_encrypt(settings_b["p2p"]["public_key"], token, tmp_path / "client")
        payload = {"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "mailbox_encrypted": armored, "key_id": fp_b, "message": "x"}
        resp = await a.post("/notify", json=payload, allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"] == "https://public-b.example/notify"
    finally:
        await a.close()
        await b.close()


@requires_gpg
@pytest.mark.asyncio
async def test_mesh_not_found_does_not_pollute_fingerprint_mapping(monkeypatch, tmp_path):
    port_a, port_b = 18889, 18890
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("P2P_GPG_ENABLED", "1")
    monkeypatch.setenv("PAGER_PUBLIC_URL", f"http://127.0.0.1:{port_a}")
    monkeypatch.setenv("PAGER_PEERS", f"http://127.0.0.1:{port_b}")
    app_a = build_app()
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "b"))
    monkeypatch.setenv("PAGER_PUBLIC_URL", "https://public-b.example")
    monkeypatch.setenv("PAGER_PEERS", f"http://127.0.0.1:{port_a}")
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=port_a))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=port_b))
    await a.start_server()
    await b.start_server()
    try:
        # a query for a mailbox nobody owns -> B answers not-found
        fresh = str(uuid.uuid4())
        resp = await a.get(f"/mailboxes/{fresh}/messages", allow_redirects=False)
        assert resp.status == 200
        # a p2p post with B's fingerprint must still end up at B's PUBLIC URL,
        # not at the internal peer URL (which a not-found response would have mapped)
        settings_b = await (await b.get("/settings")).json()
        fp_b = settings_b["p2p"]["key_id"]
        armored = gpg_encrypt(settings_b["p2p"]["public_key"], fresh, tmp_path / "client")
        payload = {"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "mailbox_encrypted": armored, "key_id": fp_b, "message": "x"}
        resp = await a.post("/notify", json=payload, allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"] == "https://public-b.example/notify"
    finally:
        await a.close()
        await b.close()


@requires_gpg
@pytest.mark.asyncio
async def test_mesh_multi_hop_redirects_per_hop(monkeypatch, tmp_path):
    # chain A <-> B <-> C (only neighbours are peers)
    port_a, port_b, port_c = 18891, 18892, 18893
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    url_c = f"http://127.0.0.1:{port_c}"
    monkeypatch.setenv("P2P_DEDUPE_ENABLED", "1")
    monkeypatch.setenv("P2P_GPG_ENABLED", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_a = build_app()
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "b"))
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", f"{url_a},{url_c}")
    app_b = build_app()
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_c)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_c = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=port_a))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=port_b))
    c = TestClient(TestServer(app_c, host="127.0.0.1", port=port_c))
    await a.start_server()
    await b.start_server()
    await c.start_server()
    try:
        settings_c = await (await c.get("/settings")).json()
        fp_c = settings_c["p2p"]["key_id"]
        token = (await (await c.post("/mailboxes")).json())["uuid"]
        armored = gpg_encrypt(settings_c["p2p"]["public_key"], token, tmp_path / "client")
        payload = {"p2p": True, "p2p_id": str(uuid.uuid4()), "p2p_expires_at": int(time.time()) + 3600, "mailbox_encrypted": armored, "key_id": fp_c, "message": "x"}
        # A must point to B (the next hop), NOT directly to C
        resp = await a.post("/notify", json=payload, allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"] == url_b + "/notify"
        # posting to B then points to C
        resp_b = await b.post("/notify", json=payload, allow_redirects=False)
        assert resp_b.status == 302
        assert resp_b.headers["Location"] == url_c + "/notify"
    finally:
        await a.close()
        await b.close()
        await c.close()


@pytest.mark.asyncio
async def test_move_mailbox_migrates_state_and_tombstones_source(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    url_a = "http://127.0.0.1:18891"
    url_b = "http://127.0.0.1:18892"
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_a = build_app()
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", url_a)
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=18891))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=18892))
    await a.start_server()
    await b.start_server()
    try:
        token = (await (await a.post("/mailboxes")).json())["uuid"]
        await a.post("/notify", json={"uuid": token, "message": "move me"})
        resp = await a.post(f"/mailboxes/{token}/move", json={"to": url_b})
        assert resp.status == 200, await resp.text()
        # latecomers on the source get a 302 to the new owner (no duplicate creation)
        after = await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert after.status == 302 and after.headers["Location"].startswith(url_b)
        # the destination has the mailbox with the message
        msgs = await (await b.get(f"/mailboxes/{token}/messages")).json()
        assert len(msgs["messages"]) == 1 and msgs["messages"][0]["message"] == "move me"
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_burst_reconciliation_oldest_created_at_wins(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:9")
    url_a = "http://127.0.0.1:18891"
    url_b = "http://127.0.0.1:18892"
    token = str(uuid.uuid4())

    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    app_a = build_app()
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=18891))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=18892))
    await a.start_server()
    await b.start_server()
    try:
        # split-brain: dezelfde mailbox ontstaat lokaal op beide (geen peers)
        resp = await a.get(f"/mailboxes/{token}/messages")
        assert resp.status == 200
        await asyncio.sleep(0.01)  # A is aantoonbaar ouder
        resp = await b.get(f"/mailboxes/{token}/messages")
        assert resp.status == 200
        # B heeft een bericht in de duplicaat
        await b.post("/notify", json={"uuid": token, "message": "van B"})

        # herstel: B ziet A's burst-inventaris (alleen hashes, geen UUIDs)
        inv = await (await a.get("/mesh/burst")).json()
        assert inv["mailboxes"], "A moet zijn burst-mailbox in de inventaris hebben"
        assert all("hash" in m and "token" not in m for m in inv["mailboxes"])
        resp = await b.post("/mesh/burst", json={"mailboxes": inv["mailboxes"]})
        assert resp.status == 200

        # de oudste created_at wint: B is tombstone en verwijst naar A
        after = await b.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert after.status == 302
        assert after.headers["Location"].startswith(url_a)
        # A heeft de gemergde inhoud van B (geen berichtverlies)
        msgs = await (await a.get(f"/mailboxes/{token}/messages")).json()
        assert any(m["message"] == "van B" for m in msgs["messages"]), msgs
        # B's burst is opgeruimd, A's burst blijft (A is de winnaar, geen tombstone)
        assert (await (await b.get("/mesh/burst")).json())["mailboxes"] == []
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_mesh_query_answers_with_nonempty_burst_inventory(monkeypatch):
    # Regressie: een peer met een niet-lege burst-inventaris moet gewoon
    # antwoorden. _ask_peers verwees eerder naar een niet-bestaande naam
    # (reconcile) zodra de inventaris niet leeg was, waardoor elke query stil
    # faalde en de 302-roaming brak.
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    url_a = "http://127.0.0.1:18893"
    url_b = "http://127.0.0.1:18894"

    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:9")
    app_a = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=18893))

    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", url_a)
    app_b = build_app()
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=18894))

    await a.start_server()
    await b.start_server()
    try:
        # A krijgt een burst-mailbox (onbekend, peers onbereikbaar)
        burst = str(uuid.uuid4())
        assert (await a.get(f"/mailboxes/{burst}/messages")).status == 200
        inv = await (await a.get("/mesh/burst")).json()
        assert inv["mailboxes"], "A moet een niet-lege burst-inventaris hebben"

        # A heeft ook een gewone mailbox; B moet daarnaar redirecten
        owned = (await (await a.post("/mailboxes")).json())["uuid"]
        resp = await b.get(f"/mailboxes/{owned}/messages", allow_redirects=False)
        assert resp.status == 302, resp
        assert resp.headers["Location"].startswith(url_a)
    finally:
        await a.close()
        await b.close()


def test_access_log_masks_uuid(tmp_path, monkeypatch):
    from pager_mcp.server import configure_access_log
    import logging

    log = tmp_path / "pager.log"
    monkeypatch.setenv("PAGER_LOG_FILE", str(log))
    monkeypatch.setenv("PAGER_LOG_RETENTION_DAYS", "1")
    logger = configure_access_log()
    assert logger is not None
    assert isinstance(logger.handlers[0], logging.Handler)
    import io
    from datetime import datetime

    record = logging.LogRecord("aiohttp.access", logging.INFO, "x", 0, '10.0.0.1 - - [05/Nov/2026] "GET /mailboxes/550e8400-e29b-41d4-a716-446655440000/wait HTTP/1.1" 200 0.1', (), None)
    line = logger.handlers[0].format(record)
    assert "550e8400-e29b-41d4-a716-446655440000" not in line
    assert "<uuid>" in line
    logger.handlers[0].close()
    logger.removeHandler(logger.handlers[0])


def test_access_log_off_by_default(monkeypatch):
    from pager_mcp.server import configure_access_log

    monkeypatch.delenv("PAGER_LOG_FILE", raising=False)
    assert configure_access_log() is None


def test_pager_plugin_source_contract():
    plugin_path = Path("plugins/pager.js")
    assert plugin_path.exists()
    content = plugin_path.read_text(encoding="utf-8")
    assert "export const PagerPlugin" in content
    assert 'const DEFAULT_PAGER_URL = "https://pager.ofloo.io"' in content
    assert "PAGER_URL" in content
    assert "Pager Plugin loaded for" in content
    assert '"experimental.chat.system.transform"' in content
    assert "Do not manually call wait_for_event" in content
    assert "/mailboxes/" in content
    assert "/wait" in content
    assert "DEFAULT_MAX_AGE_MS" in content
    assert "max_age_seconds" in content
    assert "STALE" in content


@pytest.mark.skipif(shutil.which("node") is None, reason="Pager Plugin wake-up test requires Node.js; see README")
def test_pager_plugin_wakes_idle_session():
    subprocess.run(
        ["node", "--experimental-default-type=module", "--test", "tests/pager_plugin.test.mjs"],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=8,
    )


def test_plugin_acknowledges_and_scopes_sessions():
    content = Path("plugins/pager.js").read_text(encoding="utf-8")
    # at-least-once: acknowledge only after a successful hand-off
    assert "/ack" in content
    assert "page kept queued" in content
    # bounded long-poll instead of hanging into a proxy 504
    assert "timeout_seconds" in content
    assert "response.status === 408" in content
    # SSE push with automatic fallback to long-poll
    assert "/events" in content
    assert "text/event-stream" in content
    assert "getReader" in content
    assert "PAGER_TRANSPORT" in content
    assert "streamSse" in content
    assert "longPollOnce" in content
    # never deliver into another directory or a sub-agent session
    assert "parentID" in content
    assert "inDirectory" in content
    # self-provision the mailbox so delivery does not depend on the MCP client
    assert "ensureToken" in content
    assert "/mailboxes" in content
    # redelivered (at-least-once) pages must not prompt the session twice
    assert "deliveredIds" in content
    assert "rememberDelivered" in content


def test_client_waits_in_bounded_slices_and_acks():
    content = (Path(__file__).parent.parent / "pager_mcp" / "client.py").read_text(encoding="utf-8")
    assert "wait_for_page" in content
    assert "timeout_seconds" in content
    assert "/ack" in content
    assert "PAGER_MCP_WAIT_SECONDS" in content


@pytest.mark.asyncio
async def test_move_notify_during_transfer_is_rejected(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    received = []

    async def slow_move(request):
        received.append(await request.json())
        await asyncio.sleep(0.5)
        return web.json_response({"moved": True})

    dest = web.Application()
    dest.router.add_post("/mesh/move", slow_move)
    dest_client = TestClient(TestServer(dest, host="127.0.0.1", port=18901))
    await dest_client.start_server()
    try:
        src = TestClient(TestServer(build_app(), host="127.0.0.1", port=18902))
        await src.start_server()
        try:
            token = (await (await src.post("/mailboxes")).json())["uuid"]
            await src.post("/notify", json={"uuid": token, "message": "before move"})
            move = asyncio.create_task(src.post(f"/mailboxes/{token}/move", json={"to": "http://127.0.0.1:18901"}))
            await asyncio.sleep(0.15)
            during = await src.post("/notify", json={"uuid": token, "message": "during move"})
            assert during.status == 503, during.status
            resp = await move
            assert resp.status == 200, resp.status
            assert len(received) == 1
            messages = [p["payload"].get("message") for p in received[0]["pages"]]
            assert messages == ["before move"], messages
            after = await src.get(f"/mailboxes/{token}/messages", allow_redirects=False)
            assert after.status == 302
        finally:
            await src.close()
    finally:
        await dest_client.close()


@pytest.mark.asyncio
async def test_move_retry_after_unconfirmed_is_idempotent(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    calls = []

    async def flaky_move(request):
        calls.append(await request.json())
        if len(calls) == 1:
            return web.json_response({"moved": False}, status=500)
        return web.json_response({"moved": True})

    dest = web.Application()
    dest.router.add_post("/mesh/move", flaky_move)
    dest_client = TestClient(TestServer(dest, host="127.0.0.1", port=18903))
    await dest_client.start_server()
    try:
        src = TestClient(TestServer(build_app(), host="127.0.0.1", port=18904))
        await src.start_server()
        try:
            token = (await (await src.post("/mailboxes")).json())["uuid"]
            await src.post("/notify", json={"uuid": token, "message": "keep me"})
            first = await src.post(f"/mailboxes/{token}/move", json={"to": "http://127.0.0.1:18903"})
            assert first.status == 502, first.status
            # The source kept the mailbox (no tombstone) and can retry.
            assert (await src.get(f"/mailboxes/{token}/messages", allow_redirects=False)).status == 200
            second = await src.post(f"/mailboxes/{token}/move", json={"to": "http://127.0.0.1:18903"})
            assert second.status == 200, second.status
            assert len(calls) == 2 and calls[0]["epoch"] == calls[1]["epoch"]
            assert (await src.get(f"/mailboxes/{token}/messages", allow_redirects=False)).status == 302
        finally:
            await src.close()
    finally:
        await dest_client.close()


@pytest.mark.asyncio
async def test_move_back_clears_tombstone_and_equal_epoch_is_idempotent(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    a = TestClient(TestServer(build_app(), host="127.0.0.1", port=18905))
    b = TestClient(TestServer(build_app(), host="127.0.0.1", port=18906))
    await a.start_server()
    await b.start_server()
    try:
        token = (await (await a.post("/mailboxes")).json())["uuid"]
        await a.post("/notify", json={"uuid": token, "message": "hello"})
        url_a, url_b = "http://127.0.0.1:18905", "http://127.0.0.1:18906"
        assert (await a.post(f"/mailboxes/{token}/move", json={"to": url_b})).status == 200
        assert (await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)).status == 302
        # A stale move (lower epoch) must not overwrite the tombstone.
        stale = {"uuid": token, "epoch": 0, "pages": [], "subscriptions": [], "modes": 0}
        assert (await a.post("/mesh/move", json=stale)).status == 409
        # Move back: the higher epoch must clear A's tombstone (no redirect loop).
        assert (await b.post(f"/mailboxes/{token}/move", json={"to": url_a})).status == 200
        back = await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert back.status == 200, back.status
        assert [m["message"] for m in (await back.json())["messages"]] == ["hello"]
        assert (await b.get(f"/mailboxes/{token}/messages", allow_redirects=False)).status == 302
        # Replaying the same epoch at the destination merges idempotently.
        same = {"uuid": token, "epoch": 2, "pages": [], "subscriptions": [], "modes": 0}
        assert (await a.post("/mesh/move", json=same)).status == 200
    finally:
        await a.close()
        await b.close()


def test_burst_marker_lives_mailbox_ttl():
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    now = time.time()
    young, old = str(uuid.uuid4()), str(uuid.uuid4())
    store.mark_burst(young, now - 8 * 86400)   # older than message TTL, younger than mailbox TTL
    store.mark_burst(old, now - 31 * 86400)    # older than mailbox TTL
    store.purge()
    tokens = {entry["token"] for entry in store.burst_inventory()}
    assert young in tokens
    assert old not in tokens


@pytest.mark.asyncio
async def test_hop_budget_mismatch_is_clamped(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("MESH_QUERY_HOPS", "5")
    client = TestClient(TestServer(build_app(), host="127.0.0.1", port=18907))
    await client.start_server()
    try:
        r = await client.post("/mesh/query", json={"fingerprint": "deadbeef", "query_id": str(uuid.uuid4()), "hops": 2, "started": 2})
        assert r.status == 200 and "error" not in await r.json()
        r = await client.post("/mesh/query", json={"fingerprint": "deadbeef", "query_id": str(uuid.uuid4()), "hops": 3, "started": 2})
        assert r.status == 403
        r = await client.post("/mesh/query", json={"fingerprint": "deadbeef", "query_id": str(uuid.uuid4()), "hops": 0})
        assert r.status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_unhealthy_peer_is_skipped():
    from pager_mcp.mesh import Mesh

    class Resp:
        status = 503
        async def json(self):
            return {}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    class Session:
        def __init__(self):
            self.calls = 0
        def post(self, *args, **kwargs):
            self.calls += 1
            return Resp()

    mesh = Mesh("http://127.0.0.1:9", "", "http://me")
    session = Session()
    body = {"query_id": str(uuid.uuid4()), "hash": "x", "hops": 1, "started": 5, "origin": "http://me"}
    assert await mesh._ask_peers(session, body, exclude=None) is None
    assert session.calls == 1
    assert mesh.is_unhealthy("http://127.0.0.1:9")
    # The unhealthy peer is skipped, so no second connection is attempted.
    assert await mesh._ask_peers(session, body, exclude=None) is None
    assert session.calls == 1


@pytest.mark.asyncio
async def test_burst_inventory_propagates_through_relay(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    token = str(uuid.uuid4())

    # C owns the mailbox as a burst (oldest copy).
    monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18912")
    monkeypatch.setenv("PAGER_PEERS", "")
    c_app = build_app()
    c_app["store"].touch(token)
    c_app["store"].enqueue(token, {"message": "from C"})
    c_app["store"].mark_burst(token, time.time() - 100)
    c = TestClient(TestServer(c_app, host="127.0.0.1", port=18912))

    # B is a relay to C.
    monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18911")
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18912")
    b = TestClient(TestServer(build_app(), host="127.0.0.1", port=18911))

    # A has a newer burst duplicate and peers only with B (two hops to C).
    monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18910")
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18911")
    a_app = build_app()
    a_app["store"].touch(token)
    a_app["store"].enqueue(token, {"message": "from A"})
    a_app["store"].mark_burst(token, time.time())
    a = TestClient(TestServer(a_app, host="127.0.0.1", port=18910))

    await c.start_server()
    await b.start_server()
    await a.start_server()
    try:
        r = await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert r.status == 302, r.status
        assert r.headers["Location"].startswith("http://127.0.0.1:18912")
        assert not a_app["store"].is_burst(token)
        assert not a_app["store"].has_mailbox(token)
        assert a_app["store"].moved_destination(token) == "http://127.0.0.1:18912"
        messages = [p.payload.get("message") for p in c_app["store"].pending(token)]
        assert "from A" in messages and "from C" in messages
    finally:
        await a.close()
        await b.close()
        await c.close()


@pytest.mark.asyncio
async def test_burst_duplicate_hands_over_to_owned_owner(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    token = str(uuid.uuid4())

    # B owns the mailbox (non-burst).
    monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18914")
    monkeypatch.setenv("PAGER_PEERS", "")
    b_app = build_app()
    b_app["store"].touch(token)
    b_app["store"].enqueue(token, {"message": "from B"})
    b = TestClient(TestServer(b_app, host="127.0.0.1", port=18914))

    # A has a burst duplicate with its own message and peers with B.
    monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18913")
    monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18914")
    a_app = build_app()
    a_app["store"].touch(token)
    a_app["store"].enqueue(token, {"message": "from A"})
    a_app["store"].mark_burst(token, time.time())
    a = TestClient(TestServer(a_app, host="127.0.0.1", port=18913))

    await b.start_server()
    await a.start_server()
    try:
        r = await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert r.status == 302, r.status
        assert r.headers["Location"].startswith("http://127.0.0.1:18914")
        assert not a_app["store"].is_burst(token)
        assert not a_app["store"].has_mailbox(token)
        messages = [p.payload.get("message") for p in b_app["store"].pending(token)]
        assert "from A" in messages and "from B" in messages
    finally:
        await a.close()
        await b.close()


def test_configured_peer_host_is_not_blacklisted():
    from pager_mcp.mesh import Mesh

    mesh = Mesh("http://10.13.40.10:18094", "", "http://me", max_qpm=2)
    # A configured peer's host (many leaves behind one NAT) is exempt.
    for _ in range(5):
        assert mesh.note_query("10.13.40.10") is True
    assert not mesh.is_blacklisted("10.13.40.10")
    # An unconfigured peer is still rate-limited.
    assert mesh.note_query("10.9.9.9") is True
    assert mesh.note_query("10.9.9.9") is True
    assert mesh.note_query("10.9.9.9") is False
    assert mesh.is_blacklisted("10.9.9.9")


@pytest.mark.asyncio
async def test_unknown_token_lookup_is_rate_limited(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    calls = {"n": 0}

    async def mesh_query(_):
        calls["n"] += 1
        return web.json_response({"found": False})

    peer = web.Application()
    peer.router.add_post("/mesh/query", mesh_query)
    peer_client = TestClient(TestServer(peer, host="127.0.0.1", port=18920))
    await peer_client.start_server()
    try:
        monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18920")
        monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18921")
        client = TestClient(TestServer(build_app(), host="127.0.0.1", port=18921))
        await client.start_server()
        try:
            token = str(uuid.uuid4())
            # The move endpoint does not create the mailbox, so both requests hit
            # the unknown-token path; the second must not query again.
            for _ in range(2):
                r = await client.post(f"/mailboxes/{token}/move", json={"to": "http://127.0.0.1:9"})
                assert r.status == 404, r.status
            assert calls["n"] == 1, calls["n"]
        finally:
            await client.close()
    finally:
        await peer_client.close()


@requires_gpg
@pytest.mark.asyncio
async def test_p2p_unknown_key_lookup_is_rate_limited(monkeypatch, tmp_path):
    calls = {"n": 0}

    async def mesh_query(_):
        calls["n"] += 1
        return web.json_response({"found": False})

    peer = web.Application()
    peer.router.add_post("/mesh/query", mesh_query)
    peer_client = TestClient(TestServer(peer, host="127.0.0.1", port=18922))
    await peer_client.start_server()
    try:
        monkeypatch.setenv("DATA_DIR", str(tmp_path))
        monkeypatch.setenv("PAGER_PEERS", "http://127.0.0.1:18922")
        monkeypatch.setenv("PAGER_PUBLIC_URL", "http://127.0.0.1:18923")
        client = TestClient(TestServer(build_app(), host="127.0.0.1", port=18923))
        await client.start_server()
        try:
            # The same unknown key_id is looked up once, then rate-limited.
            for _ in range(2):
                r = await client.post("/notify", json={"p2p": True, "mailbox_encrypted": "x", "key_id": "DEADBEEF"})
                assert r.status == 400, r.status
            assert calls["n"] == 1, calls["n"]
        finally:
            await client.close()
    finally:
        await peer_client.close()


def _stub_bin(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_stub = bin_dir / "ssh"
    ssh_stub.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$@\" > \"$STUB_ARGS\"\n"
        "echo 'remote output line1'\n"
        "echo 'remote output line2'\n"
        "exit \"${STUB_RC:-0}\"\n"
    )
    ssh_stub.chmod(0o755)
    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-d\" ]; then printf '%s' \"$2\" > \"$STUB_PAYLOAD\"; fi\n"
        "  shift\n"
        "done\n"
        "exit 0\n"
    )
    curl_stub.chmod(0o755)
    return bin_dir


def test_pager_sh_ssh_wraps_command_and_captures_output(tmp_path):
    from pathlib import Path

    bin_dir = _stub_bin(tmp_path)
    args_file = tmp_path / "args"
    payload_file = tmp_path / "payload"
    log_file = tmp_path / "log"
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        "STUB_ARGS": str(args_file),
        "STUB_PAYLOAD": str(payload_file),
        "STUB_RC": "3",
        "PAGER_URL": "http://stub",
    })
    result = subprocess.run(
        [
            "sh", "sample/pager.sh",
            "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006",
            "--ssh-host", "hostname", "--ssh-user", "root",
            "--ssh-key", "/key", "--ssh-port", "2222",
            "--ssh-opt", "StrictHostKeyChecking=accept-new",
            "--ssh-opt", "ConnectTimeout=5",
            "--run", 'echo "hello world"; exit 3',
            "--log", str(log_file), "--tail", "5",
            "--job-id", "j1", "--message", "remote done",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3, result.stderr
    args = args_file.read_text().splitlines()
    assert args[:12] == [
        "-o", "BatchMode=yes", "-l", "root", "-i", "/key", "-p", "2222",
        "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5",
    ]
    assert args[12:] == ["hostname", 'echo "hello world"; exit 3']
    payload = json.loads(payload_file.read_text())
    assert payload["JOB_ID"] == "j1"
    assert payload["status"] == "failed"
    assert payload["exit_code"] == 3
    assert payload["message"] == "remote done"
    assert payload["logs"] == "remote output line1 remote output line2"


@requires_gpg
def test_pager_sh_gpg_encrypts_page_body(tmp_path):
    from pathlib import Path

    gnupg_home = tmp_path / "gnupg"
    gnupg_home.mkdir()
    gnupg_home.chmod(0o700)
    gen_env = dict(os.environ, GNUPGHOME=str(gnupg_home))
    subprocess.run(
        ["gpg", "--batch", "--quiet", "--passphrase", "", "--quick-generate-key",
         "Pager Test <test@example.com>", "default", "default", "never"],
        env=gen_env, capture_output=True, check=True,
    )
    pub_file = tmp_path / "pub.asc"
    public = subprocess.run(
        ["gpg", "--homedir", str(gnupg_home), "--armor", "--export", "test@example.com"],
        capture_output=True, check=True,
    ).stdout.decode()
    pub_file.write_text(public)
    keyid = subprocess.run(
        ["gpg", "--homedir", str(gnupg_home), "--with-colons", "--list-keys", "test@example.com"],
        capture_output=True, text=True, check=True,
    ).stdout
    keyid = next(line.split(":")[4] for line in keyid.splitlines() if line.startswith("pub:"))

    def run_dry(args, extra_env=None):
        env = dict(os.environ, **(extra_env or {}))
        return subprocess.run(
            ["sh", "sample/pager.sh", "--notify", "--dry-run", "--session",
             "8f4812af-ffe1-484f-b73f-314a3e01b006", "--message", "geheim bericht",
             "--job-id", "t1", "--project", "P"] + args,
            cwd=Path(__file__).resolve().parent.parent,
            env=env, capture_output=True, text=True,
        )

    def decrypt(payload):
        return subprocess.run(
            ["gpg", "--homedir", str(gnupg_home), "--batch", "--decrypt"],
            input=payload["enc"].encode(), capture_output=True, check=True,
        ).stdout.decode()

    # key file and inline armored key both work; the metadata stays readable
    for args in (["--gpg", str(pub_file)], ["--gpg", public]):
        result = run_dry(args)
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert list(payload.keys()) == ["PROJECT", "JOB_ID", "status", "exit_code", "enc"]
        assert payload["JOB_ID"] == "t1" and payload["PROJECT"] == "P"
        assert decrypt(payload) == "geheim bericht"
    # keyring lookup
    result = run_dry(["--gpg", keyid], {"GNUPGHOME": str(gnupg_home)})
    assert result.returncode == 0, result.stderr
    assert decrypt(json.loads(result.stdout)) == "geheim bericht"
    # without --gpg the page stays plaintext
    plain = json.loads(run_dry([]).stdout)
    assert plain["message"] == "geheim bericht" and "enc" not in plain
    # a bad key fails instead of falling back to plaintext
    bad = run_dry(["--gpg", "0xDOESNOTEXIST"])
    assert bad.returncode != 0 and "gpg encryption failed" in bad.stderr

    # ssh + gpg: the encrypted body carries the message and the remote output
    bin_dir = _stub_bin(tmp_path)
    payload_file = tmp_path / "payload-ssh"
    log_file = tmp_path / "log-ssh"
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        "STUB_ARGS": str(tmp_path / "args-ssh"),
        "STUB_PAYLOAD": str(payload_file),
        "STUB_RC": "0",
        "PAGER_URL": "http://stub",
    })
    result = subprocess.run(
        [
            "sh", "sample/pager.sh",
            "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006",
            "--ssh-host", "hostname", "--run", "uname -a",
            "--log", str(log_file), "--tail", "5",
            "--gpg", str(pub_file), "--message", "remote result", "--job-id", "j2",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(payload_file.read_text())
    assert "message" not in payload and "logs" not in payload
    assert decrypt(payload) == "remote result\nremote output line1\nremote output line2"


# --- per-mailbox public-key cache (v0.20.0) --------------------------------


def _gen_pgp_keypair(tmp_path, name="Pager Key", email="key@example.com"):
    home = tmp_path / "gen-gnupg"
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--quiet", "--passphrase", "",
         "--quick-generate-key", f"{name} <{email}>", "default", "default", "never"],
        capture_output=True, check=True,
    )
    armor = subprocess.run(
        ["gpg", "--homedir", str(home), "--armor", "--export", email],
        capture_output=True, check=True,
    ).stdout.decode()
    cols = subprocess.run(
        ["gpg", "--homedir", str(home), "--with-colons", "--list-keys", email],
        capture_output=True, text=True, check=True,
    ).stdout
    fpr = next(line.split(":")[9] for line in cols.splitlines() if line.startswith("fpr:"))
    return home, armor, fpr


def test_mailbox_key_cache_is_short_lived_and_one_shot():
    token = "11111111-1111-1111-1111-111111111111"
    store = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    now = time.time()
    store.put_key(token, "ARMOR", "FPR", now, now + 259200)
    record = store.get_key(token)
    assert record == {"key": "ARMOR", "fingerprint": "FPR", "created_at": now, "expires_at": now + 259200}
    # one-shot handoff: the first fetch returns the key and removes it at once
    assert store.get_key(token, consume=True)["key"] == "ARMOR"
    assert store.get_key(token) is None
    assert store.get_key(token, consume=True) is None
    # an expired record is treated as absent and removed
    store.put_key(token, "OLD", "FPR", 0.0, 1.0)
    assert store.get_key(token) is None
    assert store.get_key(token, consume=True) is None
    # explicit deletion
    store.put_key(token, "ARMOR", "FPR", now, now + 3600)
    assert store.delete_key(token) is True
    assert store.delete_key(token) is False
    assert store.get_key(token) is None


def test_mailbox_key_cache_sqlite_persistence_purge_and_mailbox_delete(tmp_path):
    token = "22222222-2222-2222-2222-222222222222"
    store = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128)
    now = time.time()
    store.put_key(token, "ARMOR", "FPR", now, now + 3600)
    # survives a restart
    reopened = MailboxStore(str(tmp_path), 30 * 86400, 7 * 86400, 128)
    assert reopened.get_key(token)["fingerprint"] == "FPR"
    # purge drops expired keys
    reopened.put_key(token, "OLD", "FPR", now - 10, now - 5)
    reopened.purge()
    assert reopened.get_key(token) is None
    # deleting a mailbox removes its cached key too
    reopened.put_key(token, "ARMOR", "FPR", now, now + 3600)
    reopened.delete_mailbox(token)
    assert reopened.get_key(token) is None
    # inserting a new key replaces the previous one
    reopened.put_key(token, "A", "FPR-A", now, now + 3600)
    reopened.put_key(token, "B", "FPR-B", now, now + 3600)
    assert reopened.get_key(token)["fingerprint"] == "FPR-B"


def test_mailbox_key_cache_moves_with_the_mailbox():
    token = "33333333-3333-3333-3333-333333333333"
    now = time.time()
    source = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    source.touch(token)
    source.put_key(token, "ARMOR", "FPR", now, now + 3600)
    state = source.export_mailbox(token)
    assert state["key"]["fingerprint"] == "FPR"
    target = MailboxStore(None, 30 * 86400, 7 * 86400, 128)
    target.import_mailbox(state)
    assert target.get_key(token)["key"] == "ARMOR"
    # a merge never overwrites a newer local key with an older one
    older = dict(state, key={"key": "OLD", "fingerprint": "OLD", "created_at": now - 100, "expires_at": now + 3600})
    target.merge_import(older)
    assert target.get_key(token)["fingerprint"] == "FPR"
    # the source mailboxes only carry a key record; delete_mailbox drops it
    source.delete_mailbox(token)
    assert source.get_key(token) is None


@requires_gpg
@pytest.mark.asyncio
async def test_mailbox_key_endpoint_contract(monkeypatch, tmp_path):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    monkeypatch.setenv("KEY_TTL_DAYS", "3")
    monkeypatch.setenv("MESSAGE_TTL_DAYS", "7")
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        settings = await (await client.get("/settings")).json()
        assert settings["keys"]["ttl_seconds"] == 3 * 86400
        assert settings["keys"]["max_ttl_seconds"] == 3 * 86400
        assert settings["keys"]["max_bytes"] > 0
        _, armor, fpr = _gen_pgp_keypair(tmp_path)
        token = (await (await client.post("/mailboxes")).json())["uuid"]
        auth = {"Authorization": f"Bearer {token}"}
        wrong = {"Authorization": "Bearer " + str(uuid.uuid4())}
        # nothing published yet
        assert (await client.get(f"/mailboxes/{token}/key")).status == 404
        # a wrong Bearer token is refused
        assert (await client.put(f"/mailboxes/{token}/key", json={"key": armor}, headers=wrong)).status == 403
        # publish (the PagerAPP body: just the armored key, no ttl_seconds)
        before = time.time()
        put = await client.put(f"/mailboxes/{token}/key", json={"key": armor}, headers=auth)
        assert put.status == 200
        data = await put.json()
        assert data["fingerprint"] == fpr
        assert data["ttl_seconds"] == 3 * 86400
        assert abs(data["expires_at"] - (before + 3 * 86400)) < 60
        # public one-shot fetch: the key is handed out once, then consumed
        first = await client.get(f"/mailboxes/{token}/key")
        assert first.status == 200
        fetched = await first.json()
        assert fetched["fingerprint"] == fpr and "BEGIN PGP PUBLIC KEY BLOCK" in fetched["key"]
        assert fetched["ttl_seconds"] == 3 * 86400
        assert (await client.get(f"/mailboxes/{token}/key")).status == 404
        # republish with a long ttl: clamped to the server maximum
        put2 = await client.put(f"/mailboxes/{token}/key", json={"key": armor, "ttl_seconds": 99 * 86400}, headers=auth)
        assert put2.status == 200 and (await put2.json())["ttl_seconds"] == 3 * 86400
        # invalid, private, oversized keys and bad ttls are rejected
        assert (await client.put(f"/mailboxes/{token}/key", json={"key": "not a key"}, headers=auth)).status == 400
        assert (await client.put(f"/mailboxes/{token}/key", json={"key": "-----BEGIN PGP PRIVATE KEY BLOCK-----\nabc"}, headers=auth)).status == 400
        assert (await client.put(f"/mailboxes/{token}/key", json={"key": armor, "ttl_seconds": 0}, headers=auth)).status == 400
        assert (await client.put(f"/mailboxes/{token}/key", json={"key": armor, "ttl_seconds": "x"}, headers=auth)).status == 400
        assert (await client.put(f"/mailboxes/{token}/key", json={"key": "A" * 40000}, headers=auth)).status in (400, 413)
        assert (await client.put("/mailboxes/not-a-uuid/key", json={"key": armor}, headers={"Authorization": "Bearer not-a-uuid"})).status == 400
        # wrong bearer on delete is refused; right one deletes
        assert (await client.delete(f"/mailboxes/{token}/key", headers=wrong)).status == 403
        assert (await client.delete(f"/mailboxes/{token}/key", headers=auth)).status == 200
        assert (await client.get(f"/mailboxes/{token}/key")).status == 404
        # a key TTL longer than the message TTL is clamped to the message TTL
        monkeypatch.setenv("KEY_TTL_DAYS", "30")
        monkeypatch.setenv("MESSAGE_TTL_DAYS", "7")
        app2 = build_app()
        client2 = TestClient(TestServer(app2))
        await client2.start_server()
        try:
            settings2 = await (await client2.get("/settings")).json()
            assert settings2["keys"]["ttl_seconds"] == 7 * 86400
            assert settings2["keys"]["max_ttl_seconds"] == 7 * 86400
        finally:
            await client2.close()
    finally:
        await client.close()


def _stub_key_curl(tmp_path):
    bin_dir = tmp_path / "bin-key"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        "method=GET; out=\"\"; data=\"\"; url=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -X|--request) method=\"$2\"; shift 2 ;;\n"
        "    -o) out=\"$2\"; shift 2 ;;\n"
        "    --data) data=\"$2\"; shift 2 ;;\n"
        "    http://*|https://*) url=\"$1\"; shift ;;\n"
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        "printf '%s %s\\n' \"$method\" \"$url\" >> \"$STUB_CURL_LOG\"\n"
        "if [ \"$method\" = \"PUT\" ]; then\n"
        "  printf '%s' \"$data\" > \"$STUB_PUT_BODY\"\n"
        "  body=\"${STUB_PUT_RESP:-{}}\"\n"
        "  code=\"${STUB_PUT_CODE:-200}\"\n"
        "else\n"
        "  body=\"${STUB_GET_RESP:-{}}\"\n"
        "  code=\"${STUB_GET_CODE:-200}\"\n"
        "fi\n"
        "if [ -n \"$out\" ]; then printf '%s' \"$body\" > \"$out\"; else printf '%s' \"$body\"; fi\n"
        "printf '%s' \"$code\"\n"
        "exit 0\n"
    )
    curl.chmod(0o755)
    return bin_dir


@requires_gpg
def test_pager_sh_gpg_publish_sends_only_the_public_key(tmp_path):
    home, armor, fpr = _gen_pgp_keypair(tmp_path)
    bin_dir = _stub_key_curl(tmp_path)
    pub_file = tmp_path / "my.asc"
    pub_file.write_text(armor)
    secret = subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--armor", "--export-secret-keys", "key@example.com"],
        capture_output=True, check=True,
    ).stdout.decode()
    secret_file = tmp_path / "my-secret.asc"
    secret_file.write_text(secret)
    log = tmp_path / "curl.log"
    put_body = tmp_path / "put.json"

    def run(args, extra_env=None):
        env = dict(os.environ)
        env.update({
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "PAGER_URL": "http://stub",
            "STUB_CURL_LOG": str(log),
            "STUB_PUT_BODY": str(put_body),
            "STUB_PUT_RESP": json.dumps({"uuid": "x", "fingerprint": fpr, "ttl_seconds": 259200, "expires_at": 1798400000, "created_at": 1798140800}),
            "STUB_PUT_CODE": "200",
            "GNUPGHOME": str(tmp_path / "empty-gnupg"),
        })
        (tmp_path / "empty-gnupg").mkdir(exist_ok=True)
        (tmp_path / "empty-gnupg").chmod(0o700)
        env.update(extra_env or {})
        return subprocess.run(
            ["sh", "sample/pager.sh", "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006"] + args,
            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True,
        )

    # public key file: published inline, server default TTL (no ttl_seconds)
    result = run(["--gpg-publish", str(pub_file)])
    assert result.returncode == 0, result.stderr
    assert fpr in result.stdout and "ttl 259200 s" in result.stdout
    body = json.loads(put_body.read_text())
    assert "BEGIN PGP PUBLIC KEY BLOCK" in body["key"] and "PRIVATE KEY" not in body["key"]
    assert "ttl_seconds" not in body
    assert f"PUT http://stub/mailboxes/8f4812af-ffe1-484f-b73f-314a3e01b006/key" in log.read_text()
    # private key file: only the public part is ever uploaded
    result = run(["--gpg-publish", str(secret_file), "--gpg-ttl", "2"])
    assert result.returncode == 0, result.stderr
    body = json.loads(put_body.read_text())
    assert "BEGIN PGP PUBLIC KEY BLOCK" in body["key"] and "PRIVATE KEY" not in body["key"]
    assert body["ttl_seconds"] == 2 * 86400
    # inline armored key
    result = run(["--gpg-publish", armor])
    assert result.returncode == 0, result.stderr
    assert "BEGIN PGP PUBLIC KEY BLOCK" in json.loads(put_body.read_text())["key"]
    # keyring selector (exported from the local keyring)
    result = run(["--gpg-publish", "key@example.com"], {"GNUPGHOME": str(home)})
    assert result.returncode == 0, result.stderr
    assert "BEGIN PGP PUBLIC KEY BLOCK" in json.loads(put_body.read_text())["key"]
    # a server rejection is an error (and no plaintext key is sent anywhere)
    result = run(["--gpg-publish", str(pub_file)], {"STUB_PUT_CODE": "400", "STUB_PUT_RESP": "invalid key"})
    assert result.returncode != 0 and "HTTP 400" in result.stderr
    # bad inputs fail before any request
    assert run(["--gpg-publish", "no-such-key-id"]).returncode != 0
    assert run(["--gpg-publish", str(pub_file), "--gpg-ttl", "0"]).returncode != 0
    assert run(["--gpg-publish", str(pub_file), "--gpg-out", "x"]).returncode != 0
    assert run(["--gpg-fetch", "8f4812af-ffe1-484f-b73f-314a3e01b006", "--gpg-ttl", "2"]).returncode != 0


@requires_gpg
def test_pager_sh_gpg_fetch_caches_one_shot_and_detects_key_change(tmp_path):
    home, armor, fpr = _gen_pgp_keypair(tmp_path, email="a@example.com")
    _, armor2, fpr2 = _gen_pgp_keypair(tmp_path / "second", email="b@example.com")
    bin_dir = _stub_key_curl(tmp_path)
    cache = tmp_path / "keys"
    fetch_uuid = "8f4812af-ffe1-484f-b73f-314a3e01b006"
    own_uuid = "71f9ba86-71ad-45a6-a8fe-75e68621b8af"
    now = time.time()
    resp = json.dumps({"uuid": fetch_uuid, "key": armor, "fingerprint": fpr, "created_at": now,
                       "expires_at": now + 3 * 86400, "ttl_seconds": 3 * 86400, "server_time": now})
    resp2 = json.dumps({"uuid": fetch_uuid, "key": armor2, "fingerprint": fpr2, "created_at": now,
                        "expires_at": now + 3 * 86400, "ttl_seconds": 3 * 86400, "server_time": now})

    def run(args, get_resp=resp, get_code="200"):
        env = dict(os.environ)
        env.update({
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "PAGER_URL": "http://stub",
            "PAGER_KEY_CACHE": str(cache),
            "STUB_CURL_LOG": str(tmp_path / "curl.log"),
            "STUB_PUT_BODY": str(tmp_path / "put.json"),
            "STUB_GET_RESP": get_resp,
            "STUB_GET_CODE": get_code,
        })
        return subprocess.run(
            ["sh", "sample/pager.sh"] + args,
            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True,
        )

    # fetch to a file: the server returns the key (consumed there), cache is filled
    out_file = tmp_path / "peer.asc"
    result = run(["--gpg-fetch", fetch_uuid, "--gpg-out", str(out_file)])
    assert result.returncode == 0, result.stderr
    assert "BEGIN PGP PUBLIC KEY BLOCK" in out_file.read_text()
    assert result.stdout == ""
    assert fpr in result.stderr and "from server" in result.stderr
    assert (cache / f"{fetch_uuid}.asc").exists() and (cache / f"{fetch_uuid}.meta").exists()
    assert ((cache / f"{fetch_uuid}.asc").stat().st_mode & 0o777) == 0o600
    assert f"fingerprint={fpr}" in (cache / f"{fetch_uuid}.meta").read_text()
    # stdout mode: the armored key on stdout, diagnostics on stderr
    result = run(["--gpg-fetch", fetch_uuid])
    assert result.returncode == 0, result.stderr
    assert "BEGIN PGP PUBLIC KEY BLOCK" in result.stdout and fpr in result.stderr
    # server 404 (already consumed): falls back to the still-valid cached key
    result = run(["--gpg-fetch", fetch_uuid], get_resp="", get_code="404")
    assert result.returncode == 0, result.stderr
    assert "BEGIN PGP PUBLIC KEY BLOCK" in result.stdout and "from cache" in result.stderr
    # old cached fingerprint -> a different key on the server is refused; the
    # one-shot GET already consumed it, so it is stashed as pending (the active
    # cache stays on the old fingerprint)
    result = run(["--gpg-fetch", fetch_uuid], get_resp=resp2, get_code="200")
    assert result.returncode != 0 and "changed" in result.stderr and "--force" in result.stderr
    assert fpr in (cache / f"{fetch_uuid}.meta").read_text()
    assert (cache / f"{fetch_uuid}.pending.asc").exists()
    # server now 404 (consumed): without --force the old cached key is still used
    result = run(["--gpg-fetch", fetch_uuid], get_resp="", get_code="404")
    assert result.returncode == 0 and fpr in result.stderr and "from cache" in result.stderr
    # --force accepts the pending changed key without needing a republish
    result = run(["--gpg-fetch", fetch_uuid, "--force"], get_resp="", get_code="404")
    assert result.returncode == 0, result.stderr
    assert fpr2 in (cache / f"{fetch_uuid}.meta").read_text() and "pending" in result.stderr
    assert not (cache / f"{fetch_uuid}.pending.asc").exists()
    # --force on a fresh 200 also accepts a changed key directly
    result = run(["--gpg-fetch", fetch_uuid, "--force"], get_resp=resp, get_code="200")
    assert result.returncode == 0, result.stderr
    assert fpr in (cache / f"{fetch_uuid}.meta").read_text()
    # expired cache and no server key -> clear error, no stale key used
    meta = cache / f"{fetch_uuid}.meta"
    meta.write_text(meta.read_text().replace(str(int(now + 3 * 86400)), str(int(now) - 10)))
    result = run(["--gpg-fetch", fetch_uuid], get_resp="", get_code="404")
    assert result.returncode != 0 and "expired" in result.stderr
    # unknown UUID: no server key and no cache
    result = run(["--gpg-fetch", "44444444-4444-4444-4444-444444444444"], get_resp="", get_code="404")
    assert result.returncode != 0 and "no key published" in result.stderr
    # malformed UUID is rejected locally
    result = run(["--gpg-fetch", "not-a-uuid"])
    assert result.returncode != 0 and "invalid UUID" in result.stderr

    # --gpg <uuid>: fetch fresh (consumed server side), encrypt, send
    meta.unlink(missing_ok=True)
    (cache / f"{fetch_uuid}.asc").unlink(missing_ok=True)
    result = run(["--notify", "--dry-run", "--session", own_uuid, "--gpg", fetch_uuid,
                  "--message", "geheim bericht", "--job-id", "k1"])
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert list(payload.keys()) == ["JOB_ID", "status", "exit_code", "enc"]
    assert fpr in result.stderr and "from server" in result.stderr
    plain = subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--decrypt"],
        input=payload["enc"].encode(), capture_output=True, check=True,
    ).stdout.decode()
    assert plain == "geheim bericht"
    # second send while the server has no key: uses the cached key (TTL valid)
    result = run(["--notify", "--dry-run", "--session", own_uuid, "--gpg", fetch_uuid,
                  "--message", "nogmaals", "--job-id", "k2"], get_resp="", get_code="404")
    assert result.returncode == 0, result.stderr
    assert "from cache" in result.stderr
    payload = json.loads(result.stdout)
    plain = subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--decrypt"],
        input=payload["enc"].encode(), capture_output=True, check=True,
    ).stdout.decode()
    assert plain == "nogmaals"


@pytest.mark.asyncio
async def test_mesh_notify_redirects_to_owner_and_caches_the_owner(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    url_a = "http://127.0.0.1:18895"
    url_b = "http://127.0.0.1:18896"
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_a = build_app()
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", url_a)
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=18895))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=18896))
    await a.start_server()
    await b.start_server()
    try:
        token = (await (await a.post("/mailboxes")).json())["uuid"]
        # a plain notify for a mailbox owned by the peer answers 307 to the owner
        first = await b.post("/notify", json={"message": "hello"}, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False)
        assert first.status == 307, first.status
        assert first.headers["Location"] == url_a + "/notify"
        # nothing was stored locally on B (the mailbox was not created there)
        assert app_b["store"].pending(token) == []
        assert token not in app_b["store"].mailbox_tokens()
        # following the redirect delivers the message on the owner
        accepted = await a.post("/notify", json={"message": "hello"}, headers={"Authorization": f"Bearer {token}"})
        assert accepted.status in (200, 202)
        msgs = (await (await a.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["message"] for m in msgs] == ["hello"]
        # a second notify within the 60s lookup cooldown still redirects: the
        # owner URL is cached instead of creating a local duplicate
        second = await b.post("/notify", json={"message": "again"}, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False)
        assert second.status == 307
        assert second.headers["Location"] == url_a + "/notify"
        assert app_b["store"].pending(token) == []
        delivered = await a.post("/notify", json={"message": "again"}, headers={"Authorization": f"Bearer {token}"})
        assert delivered.status in (200, 202)
        msgs = (await (await a.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["message"] for m in msgs] == ["hello", "again"]
        # GET for the same foreign mailbox keeps redirecting too (cached owner)
        probe = await b.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert probe.status == 302 and probe.headers["Location"].startswith(url_a)
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_mesh_notify_unknown_mailbox_is_created_locally_and_marked_burst(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    url_a = "http://127.0.0.1:18897"
    url_b = "http://127.0.0.1:18898"
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_a = build_app()
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", url_a)
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=18897))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=18898))
    await a.start_server()
    await b.start_server()
    try:
        fresh = str(uuid.uuid4())
        resp = await b.post("/notify", json={"message": "local"}, headers={"Authorization": f"Bearer {fresh}"}, allow_redirects=False)
        assert resp.status == 202
        # the mailbox is created locally and marked burst (so the peers can
        # reconcile it later); the burst inventory is hash-only
        assert fresh in app_b["store"].mailbox_tokens()
        assert app_b["store"].is_burst(fresh)
        inventory = (await (await b.get("/mesh/burst")).json())["mailboxes"]
        assert len(inventory) >= 1
        assert fresh not in json.dumps(inventory)
        assert all("hash" in entry and "token" not in entry for entry in inventory)
        msgs = (await (await b.get(f"/mailboxes/{fresh}/messages")).json())["messages"]
        assert [m["message"] for m in msgs] == ["local"]
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_notify_to_moved_mailbox_redirects_to_new_owner(monkeypatch):
    monkeypatch.setenv("P2P_GPG_ENABLED", "0")
    url_a = "http://127.0.0.1:18899"
    url_b = "http://127.0.0.1:18900"
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_a)
    monkeypatch.setenv("PAGER_PEERS", url_b)
    app_a = build_app()
    monkeypatch.setenv("PAGER_PUBLIC_URL", url_b)
    monkeypatch.setenv("PAGER_PEERS", url_a)
    app_b = build_app()
    a = TestClient(TestServer(app_a, host="127.0.0.1", port=18899))
    b = TestClient(TestServer(app_b, host="127.0.0.1", port=18900))
    await a.start_server()
    await b.start_server()
    try:
        token = (await (await a.post("/mailboxes")).json())["uuid"]
        await a.post("/notify", json={"message": "before"}, headers={"Authorization": f"Bearer {token}"})
        moved = await a.post(f"/mailboxes/{token}/move", json={"to": url_b})
        assert moved.status == 200 and (await moved.json())["moved"] is True
        # a latecoming notify on the source gets a 307 to the new owner...
        late = await a.post("/notify", json={"message": "after"}, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False)
        assert late.status == 307, late.status
        assert late.headers["Location"] == url_b + "/notify"
        # ...and nothing is queued on the source
        assert app_a["store"].pending(token) == []
        # following the redirect delivers to the new owner (no message lost)
        delivered = await b.post("/notify", json={"message": "after"}, headers={"Authorization": f"Bearer {token}"})
        assert delivered.status in (200, 202)
        msgs = (await (await b.get(f"/mailboxes/{token}/messages")).json())["messages"]
        assert [m["message"] for m in msgs] == ["before", "after"]
        # repeated late notify still redirects (tombstone); GET still 302s
        late2 = await a.post("/notify", json={"message": "again"}, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False)
        assert late2.status == 307 and late2.headers["Location"] == url_b + "/notify"
        tomb = await a.get(f"/mailboxes/{token}/messages", allow_redirects=False)
        assert tomb.status == 302 and tomb.headers["Location"].startswith(url_b)
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_sample_endpoint_serves_pager_md_as_markdown():
    app = build_app()
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        resp = await client.get("/sample/pager.md")
        assert resp.status == 200
        assert "text/markdown" in resp.headers["Content-Type"]
        assert "max-age=3600" in resp.headers["Cache-Control"]
        body = await resp.text()
        assert "--env-file" in body and "--gpg-fetch" in body and "--gpg-publish" in body
        sh_resp = await client.get("/sample/pager.sh")
        assert "application/x-sh" in sh_resp.headers["Content-Type"]
        assert (await client.get("/sample/missing.md")).status == 404
    finally:
        await client.close()


def test_pager_sh_env_local_inherit_file_and_errors(tmp_path):
    bin_dir = _stub_bin(tmp_path)
    payload_file = tmp_path / "payload.json"
    log_file = tmp_path / "env.log"
    env_file = tmp_path / "deploy.env"
    env_file.write_bytes(b"# comment\nexport A=fromfile\r\n\nB=x y'\nC=a=b c\n")
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        "STUB_ARGS": str(tmp_path / "args"),
        "STUB_PAYLOAD": str(payload_file),
        "STUB_RC": "0",
        "PAGER_URL": "http://stub",
        "INHERITED_TOKEN": "tok with spaces'$x",
    })
    result = subprocess.run(
        [
            "sh", "sample/pager.sh",
            "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006",
            "--run", 'printf "%s|%s|%s|%s|%s" "$A" "$B" "$C" "$INHERITED_TOKEN" "$EXTRA"',
            "--env", "A=cmdline", "--env", "INHERITED_TOKEN",
            "--env-file", str(env_file), "--env", "EXTRA=extra val",
            "--log", str(log_file), "--tail", "5", "--message", "env test",
        ],
        cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(payload_file.read_text())
    # the later --env-file overrides the earlier --env; values stay literal
    assert payload["logs"] == "fromfile|x y'|a=b c|tok with spaces'$x|extra val"

    def run(args):
        return subprocess.run(
            ["sh", "sample/pager.sh", "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006"] + args,
            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True,
        )

    bad = run(["--run", "true", "--env", "1BAD=x"])
    assert bad.returncode != 0 and "invalid environment variable name" in bad.stderr
    bad = run(["--run", "true", "--env", "NO_SUCH_VAR_IN_ENV"])
    assert bad.returncode != 0 and "not set in the environment" in bad.stderr
    bad = run(["--run", "true", "--env-file", str(tmp_path / "missing.env")])
    assert bad.returncode != 0 and "cannot read" in bad.stderr
    badfile = tmp_path / "bad.env"
    badfile.write_text("OK=1\nnot a pair\n")
    bad = run(["--run", "true", "--env-file", str(badfile)])
    assert bad.returncode != 0 and f"{badfile}:2" in bad.stderr
    bad = run(["--notify", "--env", "A=1", "--message", "x"])
    assert bad.returncode != 0 and "require --run" in bad.stderr
    # precedence in argument order: a later --env overrides an earlier --env-file
    result = subprocess.run(
        ["sh", "sample/pager.sh", "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006",
         "--run", 'printf "%s" "$A"', "--env-file", str(env_file), "--env", "A=last",
         "--log", str(log_file), "--tail", "5", "--message", "x"],
        cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(payload_file.read_text())["logs"] == "last"


def test_pager_sh_env_over_ssh_quotes_values_and_keeps_plain_run_without_env(tmp_path):
    bin_dir = tmp_path / "bin-env-ssh"
    bin_dir.mkdir()
    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        "#!/bin/sh\nwhile [ $# -gt 0 ]; do if [ \"$1\" = \"-d\" ]; then printf '%s' \"$2\" > \"$STUB_PAYLOAD\"; fi; shift; done\nexit 0\n"
    )
    curl_stub.chmod(0o755)
    ssh_stub = bin_dir / "ssh"
    ssh_stub.write_text(
        "#!/bin/sh\n"
        "last=\"\"\n"
        "for a in \"$@\"; do last=\"$a\"; done\n"
        "printf '%s' \"$last\" > \"$STUB_ARGS\"\n"
        "exec sh -c \"$last\"\n"
    )
    ssh_stub.chmod(0o755)
    payload_file = tmp_path / "payload-ssh.json"
    log_file = tmp_path / "ssh.log"
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        "STUB_ARGS": str(tmp_path / "ssh-args"),
        "STUB_PAYLOAD": str(payload_file),
        "PAGER_URL": "http://stub",
    })

    def run(args):
        return subprocess.run(
            ["sh", "sample/pager.sh", "--session", "8f4812af-ffe1-484f-b73f-314a3e01b006",
             "--ssh-host", "myhost", "--log", str(log_file), "--tail", "5", "--message", "m"] + args,
            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True,
        )

    result = run(["--run", 'printf "%s|%s|%s" "$A" "$B" "done"', "--env", "A=1", "--env", "B=x y'q $z"])
    assert result.returncode == 0, result.stderr
    remote = (tmp_path / "ssh-args").read_text()
    assert remote == "env 'A=1' 'B=x y'\\''q $z' sh -c 'printf \"%s|%s|%s\" \"$A\" \"$B\" \"done\"'"
    assert json.loads(payload_file.read_text())["logs"] == "1|x y'q $z|done"
    # without --env the remote command is passed through unchanged
    result = run(["--run", "echo plain"])
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "ssh-args").read_text() == "echo plain"
    assert json.loads(payload_file.read_text())["logs"] == "plain"
