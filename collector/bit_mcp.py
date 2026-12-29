"""Native Streamable HTTP client for BitBrowser MCP (`http://127.0.0.1:54345/mcp`).

Allows any user to drop their local BitBrowser MCP API Key (`x-api-key`) into
the Collector Console (stored strictly locally in 0600 `secrets.local.json`)
and unlock:
- Browser profile listing, live open status & CDP ports
- Automatic stuck-window recovery (`browser-state-reset`)
- Safe cache clearing preserving extensions (`browser-cache-clear-except-extensions`)
- Pre-flight / post-failure proxy diagnostics (`utils-proxy-check`)
- One-click window grid tiling for manual verification (`utils-windowbounds-flexible`)
- BitBrowser Cloud Phone lifecycle & ADB bridge (`phone-list/open/shutdown/adb-*`)

Follows BitBrowser MCP pacing rules:
- `phone-*` tools: <= 1 req/s
- All other tools: <= 5 req/s
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import CollectorConfig, SecretsStore

_PHONE_MIN_INTERVAL = 1.10
_GENERAL_MIN_INTERVAL = 0.24
_HOST_PORT_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}\b")
_DOMAIN_PORT_RE = re.compile(r"\b[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}:\d{2,5}\b")

# Process-global per-(url, bucket) pacing so concurrent requests / multiple
# BitMcpClient instances never breach BitBrowser's 5 req/s (general) or 1 req/s (phone) limits.
_PACE_REGISTRY_LOCK = threading.Lock()
_PACE_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_PACE_LAST_TS: dict[tuple[str, str], float] = {}
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _urlopen(req: urllib.request.Request, *, timeout: float):
    if _is_loopback_url(req.full_url):
        return _NO_PROXY_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _pace_global(url: str, *, is_phone: bool) -> None:
    bucket = "phone" if is_phone else "general"
    key = (url, bucket)
    min_interval = _PHONE_MIN_INTERVAL if is_phone else _GENERAL_MIN_INTERVAL
    with _PACE_REGISTRY_LOCK:
        lock = _PACE_LOCKS.setdefault(key, threading.Lock())
    with lock:
        last = _PACE_LAST_TS.get(key, 0.0)
        gap = min_interval - (time.monotonic() - last)
        if gap > 0:
            time.sleep(gap)
        _PACE_LAST_TS[key] = time.monotonic()


class BitMcpError(RuntimeError):
    """Raised when BitBrowser MCP transport or JSON-RPC call fails."""


def resolve_mcp_url(bit_api_url: str, bit_mcp_url: str = "") -> str:
    custom = (bit_mcp_url or "").strip()
    if custom:
        return custom.rstrip("/")
    base = (bit_api_url or "http://127.0.0.1:54345").strip().rstrip("/")
    if base.endswith("/mcp"):
        return base
    return f"{base}/mcp"


def resolve_mcp_api_key(secrets: SecretsStore | None = None) -> tuple[str, str]:
    """Return (api_key, source) checking local 0600 secrets first, then env."""
    if secrets and (secrets.bit_mcp_api_key or "").strip():
        return secrets.bit_mcp_api_key.strip(), "local"
    env_key = os.getenv("BITBROWSER_MCP_API_KEY", "").strip()
    if env_key:
        return env_key, "env"
    return "", ""


def _parse_mcp_payload(raw_bytes: bytes, content_type: str) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        raise BitMcpError("BitBrowser MCP 返回空响应")
    ct = (content_type or "").lower()
    if "text/event-stream" in ct or text.startswith("event:") or "\ndata:" in text or text.startswith("data:"):
        last_obj: dict[str, Any] | None = None
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("data:"):
                payload = s[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    last_obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
        if last_obj is not None:
            return last_obj
        raise BitMcpError(f"无法解析 MCP SSE 响应: {text[:160]}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise BitMcpError(f"无法解析 MCP JSON 响应: {text[:160]}") from exc


def _extract_adb_target(adb_info: Any) -> str:
    """Best-effort extraction of `host:port` from provider-specific `phone-adb-info` data."""
    if isinstance(adb_info, dict):
        # Direct host + port fields
        host = str(
            adb_info.get("host")
            or adb_info.get("ip")
            or adb_info.get("adbHost")
            or adb_info.get("adbIp")
            or ""
        ).strip()
        port = str(
            adb_info.get("port")
            or adb_info.get("adbPort")
            or ""
        ).strip()
        if host and port:
            return f"{host}:{port}"
        for key in ("adbAddress", "address", "adbConnect", "connect", "command", "adbCommand", "url"):
            val = adb_info.get(key)
            if isinstance(val, str) and val.strip():
                found = _extract_adb_target(val)
                if found:
                    return found
        for val in adb_info.values():
            found = _extract_adb_target(val)
            if found:
                return found
    elif isinstance(adb_info, list):
        for item in adb_info:
            found = _extract_adb_target(item)
            if found:
                return found
    elif isinstance(adb_info, str):
        m = _HOST_PORT_RE.search(adb_info)
        if m:
            return m.group(0)
        m2 = _DOMAIN_PORT_RE.search(adb_info)
        if m2:
            return m2.group(0)
    return ""


class BitMcpClient:
    """Thread-safe, rate-limited Streamable HTTP client for BitBrowser MCP."""

    def __init__(self, url: str, api_key: str, *, timeout: float = 15.0) -> None:
        self.url = url.strip().rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        self._id_lock = threading.Lock()
        self._req_id = 0
        self._session_id: str | None = None

    @classmethod
    def from_config(
        cls,
        cfg: CollectorConfig,
        secrets: SecretsStore | None = None,
        *,
        api_key_override: str = "",
        url_override: str = "",
    ) -> BitMcpClient | None:
        key = (api_key_override or "").strip()
        if not key:
            key, _ = resolve_mcp_api_key(secrets)
        if not key:
            return None
        url = resolve_mcp_url(cfg.bit_api_url, url_override or cfg.bit_mcp_url)
        return cls(url=url, api_key=key)

    def _next_id(self) -> int:
        with self._id_lock:
            self._req_id += 1
            return self._req_id

    def _pace(self, *, is_phone: bool) -> None:
        _pace_global(self.url, is_phone=is_phone)

    def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        is_phone: bool = False,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            self._pace(is_phone=is_phone)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": method,
                "params": params if params is not None else {},
            }
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "x-api-key": self.api_key,
            }
            if self._session_id:
                headers["mcp-session-id"] = self._session_id
            req = urllib.request.Request(
                self.url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with _urlopen(req, timeout=timeout or self.timeout) as resp:
                    sid = resp.headers.get("mcp-session-id")
                    if sid:
                        self._session_id = sid.strip()
                    raw = resp.read()
                    ct = resp.headers.get("Content-Type") or ""
            except urllib.error.HTTPError as exc:
                body_preview = ""
                try:
                    body_preview = exc.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                if exc.code in (401, 403):
                    raise BitMcpError("BitBrowser MCP 鉴权失败（x-api-key 无效或未开启 MCP 权限）") from exc
                if exc.code == 429 and attempt < max_retries:
                    time.sleep((1.2 if is_phone else 0.55) * (attempt + 1))
                    continue
                raise BitMcpError(f"BitBrowser MCP HTTP {exc.code}: {body_preview or exc.reason}") from exc
            except urllib.error.URLError as exc:
                last_exc = exc
                if attempt < max_retries and isinstance(exc.reason, (ConnectionResetError, TimeoutError)):
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise BitMcpError(f"无法连接 BitBrowser MCP ({self.url}): {exc.reason}") from exc
            except Exception as exc:
                last_exc = exc
                if attempt < max_retries and "RemoteDisconnected" in type(exc).__name__:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise BitMcpError(f"BitBrowser MCP 请求异常: {exc}") from exc

            msg = _parse_mcp_payload(raw, ct)
            if "error" in msg and msg["error"]:
                err = msg["error"]
                err_code = err.get("code") if isinstance(err, dict) else None
                detail = err.get("message") if isinstance(err, dict) else str(err)
                if (err_code == -32029 or "频繁" in str(detail) or "frequent" in str(detail).lower()) and attempt < max_retries:
                    time.sleep((1.2 if is_phone else 0.55) * (attempt + 1))
                    continue
                raise BitMcpError(f"BitBrowser MCP RPC 错误: {detail}")
            return msg.get("result") or {}
        raise BitMcpError(f"BitBrowser MCP 请求重试后仍失败: {last_exc}")

    def ping(self) -> dict[str, Any]:
        """Verify connectivity, API key auth, and tool catalog."""
        try:
            init_res = self._rpc(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "shop-collector", "version": "1.0.0"},
                },
                timeout=6.0,
            )
            tools_res = self._rpc("tools/list", {}, timeout=6.0)
            tools = tools_res.get("tools") or []
            tool_names = [str(t.get("name") or "") for t in tools if isinstance(t, dict)]
            info = init_res.get("serverInfo") or {}
            return {
                "ok": True,
                "url": self.url,
                "server_name": str(info.get("name") or "bitbrowser-mcp-server"),
                "version": str(info.get("version") or ""),
                "tool_count": len(tool_names),
                "has_phone_tools": any(n.startswith("phone-") for n in tool_names),
                "has_proxy_check": "utils-proxy-check" in tool_names,
                "has_window_arrange": "utils-windowbounds-flexible" in tool_names,
            }
        except Exception as exc:
            return {"ok": False, "url": self.url, "error": str(exc)}

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Invoke a BitBrowser MCP tool and unpack `{success, data, msg}`."""
        res = self._rpc(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
            is_phone=name.startswith("phone-"),
        )
        structured = res.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        # Fallback: parse first JSON text block from content[]
        for item in res.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = str(item.get("text") or "").strip()
                if txt.startswith("{"):
                    try:
                        parsed = json.loads(txt)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        pass
                if res.get("isError"):
                    return {"success": False, "msg": txt[:240]}
        if res.get("isError"):
            return {"success": False, "msg": f"工具 {name} 执行失败"}
        return {"success": True, "data": res}

    # --- Browser environment operations ---

    def list_browsers(self, *, page_size: int = 100, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(max_pages):
            out = self.call_tool("browser-list", {"page": page, "pageSize": page_size}, timeout=8.0)
            if not out.get("success"):
                if page == 0:
                    raise BitMcpError(str(out.get("msg") or "browser-list 调用失败"))
                break
            data = out.get("data") or {}
            batch = data.get("list") if isinstance(data, dict) else []
            if not isinstance(batch, list):
                break
            for item in batch:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("id") or "")
                if pid and pid in seen:
                    continue
                if pid:
                    seen.add(pid)
                items.append(item)
            if len(batch) < page_size:
                break
        return items

    def find_browser_by_seq(self, seq: int) -> dict[str, Any] | None:
        out = self.call_tool("browser-list", {"page": 0, "pageSize": 20, "seq": int(seq)}, timeout=8.0)
        if not out.get("success"):
            return None
        batch = (out.get("data") or {}).get("list") or []
        for item in batch:
            if isinstance(item, dict) and int(item.get("seq", -1)) == int(seq):
                return item
        return batch[0] if batch and isinstance(batch[0], dict) else None

    def opened_browser_ids(self) -> set[str]:
        out = self.call_tool("browser-opened-ids", {}, timeout=6.0)
        if not out.get("success"):
            return set()
        data = out.get("data")
        if isinstance(data, list):
            return {str(x) for x in data if x}
        if isinstance(data, dict):
            return {str(k) for k, v in data.items() if v}
        return set()

    def browser_ports(self) -> dict[str, Any]:
        out = self.call_tool("browser-ports", {}, timeout=6.0)
        if out.get("success") and isinstance(out.get("data"), dict):
            return out["data"]
        return {}

    def browser_detail(self, profile_id: str) -> dict[str, Any]:
        out = self.call_tool("browser-detail", {"id": profile_id}, timeout=8.0)
        if not out.get("success"):
            raise BitMcpError(str(out.get("msg") or "读取窗口详情失败"))
        data = out.get("data")
        return data if isinstance(data, dict) else {}

    def reset_browser_state(self, profile_id: str) -> dict[str, Any]:
        out = self.call_tool("browser-state-reset", {"id": profile_id}, timeout=8.0)
        return {
            "ok": bool(out.get("success")),
            "message": str(out.get("msg") or ("窗口状态已重置" if out.get("success") else "重置失败")),
        }

    def clear_browser_cache(self, profile_ids: list[str]) -> dict[str, Any]:
        ids = [str(x).strip() for x in profile_ids if str(x).strip()]
        if not ids:
            return {"ok": False, "message": "缺少窗口 ID"}
        out = self.call_tool("browser-cache-clear-except-extensions", {"ids": ids}, timeout=15.0)
        return {
            "ok": bool(out.get("success")),
            "message": str(out.get("msg") or ("缓存已清理（已保留扩展）" if out.get("success") else "清理缓存失败")),
        }

    def arrange_windows(self, seq_list: list[int] | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if seq_list:
            args["seqlist"] = [int(s) for s in seq_list if int(s) > 0]
        out = self.call_tool("utils-windowbounds-flexible", args, timeout=8.0)
        return {
            "ok": bool(out.get("success")),
            "message": str(out.get("msg") or ("窗口已自动网格平铺" if out.get("success") else "窗口排布失败")),
        }

    def check_profile_proxy(self, profile_id: str) -> dict[str, Any]:
        detail = self.browser_detail(profile_id)
        proxy_type = str(detail.get("proxyType") or "noproxy").strip().lower()
        host = str(detail.get("host") or "").strip()
        port = detail.get("port")
        if not proxy_type or proxy_type == "noproxy" or not host:
            return {
                "ok": True,
                "direct": True,
                "proxy_type": "noproxy",
                "message": "该窗口使用本机直连（未配置独立代理）",
            }
        args: dict[str, Any] = {
            "host": host,
            "port": int(port) if str(port or "").isdigit() else port,
            "proxyType": proxy_type,
        }
        user = str(detail.get("proxyUserName") or "").strip()
        pwd = str(detail.get("proxyPassword") or "").strip()
        if user:
            args["proxyUserName"] = user
        if pwd:
            args["proxyPassword"] = pwd
        out = self.call_tool("utils-proxy-check", args, timeout=15.0)
        data = out.get("data") if isinstance(out.get("data"), dict) else {}
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        ip = str(inner.get("ip") or data.get("ip") or "").strip()
        region = " ".join(
            str(x).strip()
            for x in (
                inner.get("countryName") or inner.get("countryCode"),
                inner.get("stateProv") or inner.get("region"),
                inner.get("city"),
            )
            if x
        ).strip()
        passed = bool(out.get("success")) and (data.get("success", True) is not False)
        return {
            "ok": passed,
            "direct": False,
            "proxy_type": proxy_type,
            "host": host,
            "port": port,
            "ip": ip,
            "region": region,
            "message": (
                f"代理正常 · 出口 IP {ip}" + (f" ({region})" if region else "")
                if passed and ip
                else (
                    "代理连通正常"
                    if passed
                    else str(out.get("msg") or data.get("msg") or "代理检测失败，请检查代理节点或到期状态")
                )
            ),
        }

    # --- Cloud Phone + ADB operations ---

    def list_phones(self, *, page_size: int = 100) -> list[dict[str, Any]]:
        out = self.call_tool("phone-list", {"page": 0, "pageSize": page_size}, timeout=10.0)
        if not out.get("success"):
            raise BitMcpError(str(out.get("msg") or "读取云手机列表失败"))
        data = out.get("data") or {}
        raw_list = data.get("list") if isinstance(data, dict) else []
        if not isinstance(raw_list, list):
            return []
        result: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "")
            if not pid:
                continue
            result.append(
                {
                    "id": pid,
                    "seq": item.get("seq"),
                    "name": str(item.get("name") or f"云手机 #{item.get('seq') or pid[:6]}"),
                    "remark": str(item.get("remark") or ""),
                    "status": item.get("status"),
                    "running": bool(item.get("isOpen") or item.get("status") in (1, 2, "running", "online")),
                    "adb_enabled": bool(item.get("adb") or item.get("adbOpen") or item.get("enableAdb")),
                    "region": str(item.get("region") or item.get("country") or ""),
                }
            )
        return result

    def open_phone(self, phone_id: str) -> dict[str, Any]:
        out = self.call_tool("phone-open", {"id": phone_id}, timeout=20.0)
        return {
            "ok": bool(out.get("success")),
            "data": out.get("data"),
            "message": str(out.get("msg") or ("云手机已启动" if out.get("success") else "云手机启动失败")),
        }

    def shutdown_phone(self, phone_id: str) -> dict[str, Any]:
        out = self.call_tool("phone-shutdown", {"id": phone_id}, timeout=20.0)
        return {
            "ok": bool(out.get("success")),
            "message": str(out.get("msg") or ("云手机已关机释放" if out.get("success") else "云手机关机失败")),
        }

    def suspend_phone(self, phone_id: str) -> dict[str, Any]:
        out = self.call_tool("phone-suspend", {"id": phone_id}, timeout=15.0)
        return {
            "ok": bool(out.get("success")),
            "message": str(out.get("msg") or ("云手机已挂起" if out.get("success") else "云手机挂起失败")),
        }

    def enable_phone_adb(self, phone_ids: list[str]) -> dict[str, Any]:
        out = self.call_tool("phone-adb-enable", {"ids": phone_ids}, timeout=15.0)
        return {
            "ok": bool(out.get("success")),
            "data": out.get("data"),
            "message": str(out.get("msg") or ("ADB 已开启" if out.get("success") else "ADB 开启失败")),
        }

    def get_phone_adb_info(self, phone_id: str) -> dict[str, Any]:
        out = self.call_tool("phone-adb-info", {"id": phone_id}, timeout=15.0)
        if not out.get("success"):
            return {"ok": False, "message": str(out.get("msg") or "获取云手机 ADB 信息失败"), "data": {}}
        data = out.get("data")
        target = _extract_adb_target(data)
        return {"ok": True, "target": target, "data": data, "message": "已获取云手机 ADB 连接信息"}

    def connect_cloud_phone_adb(
        self,
        phone_id: str,
        *,
        adb_bin: str = "adb",
        wait_seconds: float = 4.0,
    ) -> dict[str, Any]:
        """Start cloud phone, enable ADB, fetch connection info, and run `adb connect`."""
        opened = self.open_phone(phone_id)
        if not opened["ok"]:
            return {"ok": False, "serial": "", "message": f"启动云手机失败：{opened['message']}"}
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        enabled = self.enable_phone_adb([phone_id])
        if not enabled["ok"]:
            return {"ok": False, "serial": "", "message": f"开启云手机 ADB 失败：{enabled['message']}"}
        info = self.get_phone_adb_info(phone_id)
        if not info["ok"]:
            return {"ok": False, "serial": "", "message": info["message"]}
        target = str(info.get("target") or "").strip()
        if not target:
            return {
                "ok": False,
                "serial": "",
                "message": "云手机已开机且开启 ADB，但未解析出标准 host:port（该云手机供应商可能需要前置隧道命令）",
            }
        try:
            proc = subprocess.run(
                [adb_bin, "connect", target],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            out_txt = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
            connected = proc.returncode == 0 and ("connected" in out_txt.lower() or "already" in out_txt.lower())
            return {
                "ok": connected,
                "serial": target if connected else "",
                "target": target,
                "message": f"云手机 ADB 已连接 ({target})" if connected else f"adb connect 失败: {out_txt[:160]}",
            }
        except FileNotFoundError:
            return {"ok": False, "serial": "", "target": target, "message": "本机未找到 adb 命令，请先安装 Android Platform Tools"}
        except Exception as exc:
            return {"ok": False, "serial": "", "target": target, "message": f"连接云手机 ADB 异常: {exc}"}
