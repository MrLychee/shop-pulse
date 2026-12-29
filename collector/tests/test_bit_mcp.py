"""Tests for BitBrowser Streamable HTTP MCP client and local Collector Console MCP APIs."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from collector.bit_mcp import BitMcpClient, BitMcpError, _extract_adb_target, resolve_mcp_url
from collector.config import CollectorConfig, SecretsStore, load_secrets, save_config, save_secrets
from collector.scheduler import CollectorEngine
from collector.web_ui import create_console_server


def _start_mock_mcp_server(expected_key: str = "test-bit-mcp-key"):
    calls: list[dict[str, Any]] = []

    class MockMcpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if self.path != "/mcp":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("x-api-key") != expected_key:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body.get("method")
            params = body.get("params") or {}
            calls.append({"method": method, "params": params})
            req_id = body.get("id", 1)

            result: dict[str, Any] = {}
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "bitbrowser-mcp-server", "version": "1.0.0"},
                }
            elif method == "tools/list":
                result = {
                    "tools": [
                        {"name": "browser-list"},
                        {"name": "browser-opened-ids"},
                        {"name": "browser-state-reset"},
                        {"name": "browser-cache-clear-except-extensions"},
                        {"name": "utils-proxy-check"},
                        {"name": "utils-windowbounds-flexible"},
                        {"name": "phone-list"},
                        {"name": "phone-open"},
                        {"name": "phone-adb-enable"},
                        {"name": "phone-adb-info"},
                        {"name": "phone-shutdown"},
                    ]
                }
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                if name == "browser-list":
                    result = {
                        "structuredContent": {
                            "success": True,
                            "data": {
                                "list": [
                                    {
                                        "id": "a" * 32,
                                        "seq": 1,
                                        "name": "示例店铺-01",
                                        "proxyType": "socks5",
                                        "host": "198.51.100.10",
                                        "port": 1080,
                                    }
                                ]
                            },
                        }
                    }
                elif name == "browser-opened-ids":
                    result = {"structuredContent": {"success": True, "data": ["a" * 32]}}
                elif name == "browser-detail":
                    result = {
                        "structuredContent": {
                            "success": True,
                            "data": {
                                "id": args.get("id"),
                                "proxyType": "socks5",
                                "host": "198.51.100.10",
                                "port": 1080,
                                "proxyUserName": "u1",
                                "proxyPassword": "secret-proxy-password",
                            },
                        }
                    }
                elif name == "utils-proxy-check":
                    result = {
                        "structuredContent": {
                            "success": True,
                            "data": {
                                "success": True,
                                "data": {"ip": "203.0.113.42", "countryName": "中国", "city": "杭州"},
                            },
                        }
                    }
                elif name == "browser-state-reset":
                    result = {"structuredContent": {"success": True, "msg": "ok"}}
                elif name == "browser-cache-clear-except-extensions":
                    result = {"structuredContent": {"success": True, "msg": "cleared"}}
                elif name == "utils-windowbounds-flexible":
                    result = {"structuredContent": {"success": True, "msg": "arranged"}}
                elif name == "phone-list":
                    result = {
                        "structuredContent": {
                            "success": True,
                            "data": {
                                "list": [
                                    {"id": "p" * 32, "seq": 1, "name": "行业云手机-01", "status": 0}
                                ]
                            },
                        }
                    }
                elif name in ("phone-open", "phone-adb-enable", "phone-shutdown"):
                    result = {"structuredContent": {"success": True, "msg": "ok"}}
                elif name == "phone-adb-info":
                    result = {
                        "structuredContent": {
                            "success": True,
                            "data": {"adbConnect": "adb connect 203.0.113.88:5555"},
                        }
                    }
                else:
                    result = {"structuredContent": {"success": False, "msg": f"unknown {name}"}}

            sse = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': result}, ensure_ascii=False)}\n\n"
            raw = sse.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockMcpHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1], calls


def _req(base: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Origin": base}
    if data is not None:
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(r, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_resolve_mcp_url_and_extract_adb_target():
    assert resolve_mcp_url("http://127.0.0.1:54345") == "http://127.0.0.1:54345/mcp"
    assert resolve_mcp_url("http://127.0.0.1:54345/mcp") == "http://127.0.0.1:54345/mcp"
    assert resolve_mcp_url("http://127.0.0.1:54345", "http://127.0.0.1:9999/mcp/") == "http://127.0.0.1:9999/mcp"
    assert _extract_adb_target({"adbConnect": "adb connect 203.0.113.88:5555"}) == "203.0.113.88:5555"
    assert _extract_adb_target({"host": "10.0.0.5", "port": 5556}) == "10.0.0.5:5556"


def test_bit_mcp_client_end_to_end_and_auth_failure():
    srv, port, _calls = _start_mock_mcp_server("valid-key-12345")
    try:
        # Bad key fails cleanly
        bad = BitMcpClient(f"http://127.0.0.1:{port}/mcp", "wrong-key")
        ping_bad = bad.ping()
        assert ping_bad["ok"] is False
        assert "鉴权失败" in ping_bad["error"]

        # Valid key succeeds for all core operations
        client = BitMcpClient(f"http://127.0.0.1:{port}/mcp", "valid-key-12345")
        ping = client.ping()
        assert ping["ok"] is True
        assert ping["tool_count"] == 11
        assert ping["has_phone_tools"] is True

        browsers = client.list_browsers()
        assert len(browsers) == 1
        assert browsers[0]["seq"] == 1
        assert client.opened_browser_ids() == {"a" * 32}

        proxy_res = client.check_profile_proxy("a" * 32)
        assert proxy_res["ok"] is True
        assert proxy_res["ip"] == "203.0.113.42"
        assert "secret-proxy-password" not in json.dumps(proxy_res)

        assert client.reset_browser_state("a" * 32)["ok"] is True
        assert client.clear_browser_cache(["a" * 32])["ok"] is True
        assert client.arrange_windows([1])["ok"] is True

        phones = client.list_phones()
        assert len(phones) == 1
        assert phones[0]["id"] == "p" * 32
    finally:
        srv.shutdown()


def test_web_ui_bit_mcp_settings_profiles_and_actions(tmp_path: Path):
    mcp_srv, mcp_port, _calls = _start_mock_mcp_server("demo-mcp-secret-key")
    cfg_path = tmp_path / "config.json"
    sec_path = tmp_path / "secrets.local.json"
    cfg = CollectorConfig(bit_api_url=f"http://127.0.0.1:{mcp_port}")
    save_config(cfg_path, cfg)
    save_secrets(sec_path, SecretsStore())

    engine = CollectorEngine(config_path=cfg_path, secrets_path=sec_path, runtime_dir=tmp_path / "rt")
    ui_srv = create_console_server(engine, host="127.0.0.1", port=0)
    ui_port = ui_srv.server_address[1]
    base = f"http://127.0.0.1:{ui_port}"
    t = threading.Thread(target=ui_srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. Save MCP key via /api/settings (stored 0600 in secrets.local.json, masked in /api/state)
        code, res = _req(
            base,
            "PUT",
            "/api/settings",
            {"bit_api_url": f"http://127.0.0.1:{mcp_port}", "bit_mcp_api_key": "demo-mcp-secret-key"},
        )
        assert code == 200 and res["ok"] is True
        assert load_secrets(sec_path).bit_mcp_api_key == "demo-mcp-secret-key"

        code, state = _req(base, "GET", "/api/state")
        assert code == 200
        assert state["secrets_masked"]["has_bit_mcp_key"] is True
        assert "demo-mcp-secret-key" not in json.dumps(state)

        # 2. Test MCP endpoint
        code, test_res = _req(base, "POST", "/api/bit/mcp/test", {})
        assert code == 200 and test_res["ok"] is True and test_res["tool_count"] == 11

        # 3. /api/bit/profiles seamlessly uses MCP
        code, prof = _req(base, "GET", "/api/bit/profiles")
        assert code == 200 and prof["ok"] is True and prof["via_mcp"] is True
        assert prof["profiles"][0]["seq"] == 1
        assert prof["profiles"][0]["running"] is True

        # 4. Proxy check, reset-state, clear-cache, arrange-windows, and cloud phones list
        code, pr = _req(base, "POST", "/api/bit/mcp/check-proxy", {"bit_seq": 1})
        assert code == 200 and pr["ok"] is True and pr["ip"] == "203.0.113.42"
        code, rr = _req(base, "POST", "/api/bit/mcp/reset-state", {"bit_seq": 1})
        assert code == 200 and rr["ok"] is True
        code, cr = _req(base, "POST", "/api/bit/mcp/clear-cache", {"bit_seq": 1})
        assert code == 200 and cr["ok"] is True
        code, ar = _req(base, "POST", "/api/bit/mcp/arrange-windows", {})
        assert code == 200 and ar["ok"] is True
        code, ph = _req(base, "GET", "/api/bit/mcp/phones")
        assert code == 200 and ph["ok"] is True and len(ph["phones"]) == 1
    finally:
        ui_srv.shutdown()
        mcp_srv.shutdown()


def test_bit_mcp_retries_429_rate_limit():
    """Verify BitMcpClient transparently recovers from HTTP 429 rate-limit bursts."""
    attempts = {"n": 0}

    class Flaky429Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            attempts["n"] += 1
            if attempts["n"] == 1:
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"jsonrpc":"2.0","error":{"code":-32029,"message":"too frequent"}}')
                return
            raw = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id", 1),
                    "result": {"structuredContent": {"success": True, "data": ["a" * 32]}},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Flaky429Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = BitMcpClient(f"http://127.0.0.1:{srv.server_address[1]}/mcp", "k")
        ids = client.opened_browser_ids()
        assert ids == {"a" * 32}
        assert attempts["n"] == 2
    finally:
        srv.shutdown()
