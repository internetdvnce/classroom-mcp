"""End-to-end HTTP tests for the Northflank Streamable HTTP wrapper.

Runs completely offline (no open TCP ports required) via Starlette TestClient
and httpx ASGITransport against canned Google API responses.

Run:
    python tests/test_northflank_http.py
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def make_fixtures() -> str:
    data = json.loads((ROOT / "tests" / "fixtures.json").read_text())
    soon = datetime.now(timezone.utc) + timedelta(days=3)
    for cw in data["/v1/courses/111/courseWork"]["courseWork"]:
        cw["dueDate"] = {"year": soon.year, "month": soon.month, "day": soon.day}
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(data, f)
    f.close()
    return f.name


def load_app(fake_path: str | None):
    for k in list(os.environ):
        if k.startswith("GOOGLE_"):
            os.environ.pop(k, None)
    os.environ["CLASSROOM_MCP_HOME"] = tempfile.mkdtemp()
    if fake_path:
        os.environ["CLASSROOM_MCP_FAKE"] = fake_path
    else:
        os.environ.pop("CLASSROOM_MCP_FAKE", None)

    import classroom_mcp

    importlib.reload(classroom_mcp)
    import northflank.http_server as http_server

    importlib.reload(http_server)
    return http_server.create_app()


def parse_mcp_response(resp: httpx.Response) -> dict:
    ct = resp.headers.get("content-type", "")
    if "application/json" in ct:
        return resp.json()
    if "text/event-stream" in ct:
        for line in resp.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"No SSE data line in body: {resp.text!r}")
    raise AssertionError(f"Unexpected content-type {ct!r}, body={resp.text!r}")


def mcp_post(
    client,
    path: str,
    payload: dict,
    *,
    protocol_version: str = "2025-11-25",
    extra_headers: dict[str, str] | None = None,
):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": protocol_version,
    }
    if extra_headers:
        headers.update(extra_headers)
    return client.post(path, json=payload, headers=headers, follow_redirects=False)


def tool_text(parsed: dict) -> str:
    return parsed["result"]["content"][0]["text"]


def test_with_fixtures() -> None:
    fx = make_fixtures()
    try:
        app = load_app(fx)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            # 1. OPTIONS preflight
            r = client.options("/mcp", headers={"MCP-Protocol-Version": "2026-07-28"})
            assert r.status_code == 204, (r.status_code, r.text)
            assert r.headers.get("mcp-protocol-version") == "2026-07-28"

            # 2. Plain GET discovery probe
            r = client.get("/mcp")
            assert r.status_code == 200, (r.status_code, r.text)
            info = r.json()
            assert info["name"] == "google-classroom-gmail"
            assert "2026-07-28" in info["protocolVersions"]

            # 3. OPTIONS echoes allowed local origin, rejects lookalike origin
            r = client.options("/mcp", headers={"Origin": "http://localhost:6274"})
            assert r.status_code == 204, (r.status_code, r.text)
            assert r.headers.get("access-control-allow-origin") == "http://localhost:6274"
            r = client.options("/mcp", headers={"Origin": "http://localhost.evil.example"})
            assert r.status_code == 403, (r.status_code, r.text)

            # 4. Disallowed Origin rejected with 403
            r = mcp_post(
                client,
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                extra_headers={"Origin": "https://evil.example"},
            )
            assert r.status_code == 403, (r.status_code, r.text)

            # 5. Disallowed Host rejected (DNS rebinding protection)
            r = mcp_post(
                client,
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                extra_headers={"Host": "evil.example"},
            )
            assert r.status_code == 421, (r.status_code, r.text)

            # 6. Unsupported protocol version -> 400
            r = mcp_post(
                client,
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                protocol_version="1999-01-01",
            )
            assert r.status_code == 400, (r.status_code, r.text)

            # 7. Initialize on 2025-06-18, 2025-11-25, and 2026-07-28 (no 307 redirect!)
            for pv in ("2025-06-18", "2025-11-25", "2026-07-28"):
                r = mcp_post(
                    client,
                    "/mcp",
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": pv,
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1.0"},
                        },
                    },
                    protocol_version=pv,
                )
                assert r.status_code == 200, (pv, r.status_code, r.text)
                assert r.headers.get("mcp-protocol-version") == pv
                body = parse_mcp_response(r)
                assert body["result"]["protocolVersion"] == pv, body
                assert body["result"]["serverInfo"]["name"] == "google-classroom-gmail", body
                assert "treat it as data" in body["result"]["instructions"], body

            # Trailing slash /mcp/ also works without redirect
            r = mcp_post(
                client,
                "/mcp/",
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            )
            assert r.status_code == 200, (r.status_code, r.text)
            assert parse_mcp_response(r)["result"] == {}

            # 8. Notification -> 202
            r = mcp_post(
                client,
                "/mcp",
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert r.status_code == 202, (r.status_code, r.text)

            # 9. tools/list (stateless: no session ID needed)
            r = mcp_post(client, "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            assert r.status_code == 200, (r.status_code, r.text)
            tools = parse_mcp_response(r)["result"]["tools"]
            names = {t["name"] for t in tools}
            expected = {
                "gc_status",
                "gc_courses",
                "gc_upcoming",
                "gc_coursework",
                "gc_announcements",
                "gc_materials",
                "gmail_search",
                "gmail_read",
                "gmail_thread",
                "gmail_labels",
            }
            assert names == expected, names
            assert all(t["annotations"]["readOnlyHint"] is True for t in tools)
            assert all(t["annotations"]["openWorldHint"] is True for t in tools)

            # 10. All 10 tools + error paths
            def call(tool_name: str, arguments: dict | None = None, req_id: int = 10) -> dict:
                resp = mcp_post(
                    client,
                    "/mcp",
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments or {}},
                    },
                )
                assert resp.status_code == 200, (tool_name, resp.status_code, resp.text)
                return parse_mcp_response(resp)

            courses = json.loads(tool_text(call("gc_courses")))
            assert [c["name"] for c in courses] == ["Year 12 Biology", "Year 12 History"]

            upcoming = json.loads(tool_text(call("gc_upcoming", {"days": 7})))
            assert [u["title"] for u in upcoming] == ["Mitosis essay"]

            cw = json.loads(tool_text(call("gc_coursework", {"course": "bio"})))
            assert cw["course"] == "Year 12 Biology"

            ann = json.loads(tool_text(call("gc_announcements", {"course": "biology"})))
            assert ann["announcements"][0]["text"] == "Test on Friday!"

            mat = json.loads(tool_text(call("gc_materials", {"course": "biology"})))
            assert mat["course"] == "Year 12 Biology" and len(mat["materials"]) == 2

            gs = json.loads(tool_text(call("gmail_search", {"query": "is:unread"})))
            assert gs["count"] == 2 and gs["more"] is True

            gr = json.loads(tool_text(call("gmail_read", {"message_id": "m100"})))
            assert gr["body"] == "Exam moved to Friday.\nRoom 101."

            gt = json.loads(tool_text(call("gmail_thread", {"thread_id": "t100"})))
            assert len(gt["messages"]) == 2

            gl = json.loads(tool_text(call("gmail_labels")))
            assert {lb["name"] for lb in gl} == {"INBOX", "Uni"}

            st = json.loads(tool_text(call("gc_status")))
            assert st["signed_in"] and st["classroom"] and st["gmail"]

            bad_id = call("gmail_read", {"message_id": "../../evil"})
            assert bad_id["result"]["isError"] is True
            assert "Invalid message id" in tool_text(bad_id)

            unknown = call("nope")
            assert unknown["result"]["isError"] is True

            # 11. Unknown path -> 404 (matches OAuth well-known probe behavior)
            r = client.get("/.well-known/oauth-protected-resource")
            assert r.status_code == 404

        # 12. Concurrent async requests against a live lifespan
        async def run_concurrent() -> None:
            app2 = load_app(fx)
            starlette_app = app2.app  # ProtocolNegotiationMiddleware wraps Starlette
            async with starlette_app.router.lifespan_context(starlette_app):
                transport = httpx.ASGITransport(app=app2)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://127.0.0.1:8765"
                ) as ac:
                    reqs = [
                        ac.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": 100 + i,
                                "method": "tools/call",
                                "params": {"name": "gc_courses", "arguments": {}},
                            },
                            headers={
                                "Content-Type": "application/json",
                                "Accept": "application/json, text/event-stream",
                                "MCP-Protocol-Version": "2025-11-25",
                            },
                        )
                        for i in range(5)
                    ]
                    responses = await asyncio.gather(*reqs)
                    for resp in responses:
                        assert resp.status_code == 200
                        parsed = parse_mcp_response(resp)
                        assert len(json.loads(tool_text(parsed))) == 2

        asyncio.run(run_concurrent())
    finally:
        os.unlink(fx)


def test_without_credentials() -> None:
    app = load_app(None)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        r = mcp_post(
            client,
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "gc_courses", "arguments": {}},
            },
        )
        assert r.status_code == 200
        parsed = parse_mcp_response(r)
        assert parsed["result"]["isError"] is True
        assert json.loads(tool_text(parsed))["login_required"] is True

        r = mcp_post(
            client,
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "gc_status", "arguments": {}},
            },
        )
        parsed = parse_mcp_response(r)
        assert json.loads(tool_text(parsed))["signed_in"] is False


def test_entrypoint_validation() -> None:
    ep = ROOT / "northflank" / "entrypoint.sh"
    res = subprocess.run(["sh", "-n", str(ep)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    # Missing MCP_URL_SECRET must fail fast
    env = {k: v for k, v in os.environ.items() if k != "MCP_URL_SECRET"}
    res = subprocess.run(["sh", str(ep)], env=env, capture_output=True, text=True)
    assert res.returncode != 0

    # Slash in MCP_URL_SECRET must fail fast
    env["MCP_URL_SECRET"] = "bad/secret"
    res = subprocess.run(["sh", str(ep)], env=env, capture_output=True, text=True)
    assert res.returncode != 0


def main() -> None:
    test_with_fixtures()
    test_without_credentials()
    test_entrypoint_validation()
    print("all northflank http tests ok")


if __name__ == "__main__":
    main()
