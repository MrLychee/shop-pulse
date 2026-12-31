"""Regression tests for BitBrowser human-paced auto-login, Tmall/PDD/Douyin fixes, and circuit breaker."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from collector.config import CollectorConfig, ShopConfig
from collector.scheduler import CollectorEngine

ROOT = Path(__file__).resolve().parents[2]
BIT_LOGIN_MJS = ROOT / "collector" / "shops" / "bit_login.mjs"
TMALL_COLLECT_MJS = ROOT / "collector" / "shops" / "adapters" / "tmall" / "collect.mjs"
DOUYIN_COLLECT_MJS = ROOT / "collector" / "shops" / "adapters" / "douyin" / "collect.mjs"
PDD_BROWSER_MJS = ROOT / "collector" / "shops" / "adapters" / "pdd" / "browser.mjs"
CDP_NETWORK_MJS = ROOT / "collector" / "shops" / "cdp_network.mjs"
CHAT_COMMON_MJS = ROOT / "collector" / "chats" / "adapters" / "common.mjs"
PDD_CHAT_MJS = ROOT / "collector" / "chats" / "adapters" / "pdd" / "collect.mjs"


def _run_node_attempt(script: str) -> dict:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_js_syntax_valid():
    for path in (
        BIT_LOGIN_MJS,
        TMALL_COLLECT_MJS,
        DOUYIN_COLLECT_MJS,
        PDD_BROWSER_MJS,
        CDP_NETWORK_MJS,
        CHAT_COMMON_MJS,
        PDD_CHAT_MJS,
    ):
        proc = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_cdp_network_ignores_passive_nocaptcha_sdk_but_halts_on_real_captcha():
    script = f"""
import {{ CdpNetworkTap }} from {json.dumps(CDP_NETWORK_MJS.as_uri())};
const tap = new CdpNetworkTap(async () => ({{}}));
tap.onEvent('Network.responseReceived', {{
  requestId: '1',
  type: 'Document',
  response: {{
    status: 200,
    mimeType: 'text/html',
    url: 'https://lf-c-flwb.bytetos.com/obj/rc-verifycenter/rmc-nocaptcha/1.0.0.54/index.html',
  }},
}});
const afterNoCaptcha = tap.getRiskSignal();

tap.onEvent('Network.responseReceived', {{
  requestId: '2',
  type: 'XHR',
  response: {{
    status: 200,
    mimeType: 'application/json',
    url: 'https://verify.snssdk.com/captcha/get?aid=123',
  }},
}});
const afterRealCaptcha = tap.getRiskSignal();
console.log(JSON.stringify({{ afterNoCaptcha, afterRealCaptcha }}));
"""
    res = _run_node_attempt(script)
    assert res["afterNoCaptcha"] is None
    assert res["afterRealCaptcha"] is not None
    assert "风控/验证" in res["afterRealCaptcha"]["reason"]


def test_tmall_login_url_regex_matches_loginmyseller():
    src = TMALL_COLLECT_MJS.read_text(encoding="utf-8")
    m = re.search(r"const LOGIN_URL_RE\s*=\s*/((?:\\/|[^/])+)/i", src)
    assert m, "LOGIN_URL_RE should be defined in tmall/collect.mjs"
    pattern = re.compile(m.group(1).replace(r"\/", "/"), re.IGNORECASE)

    assert pattern.search("https://loginmyseller.taobao.com/?redirect_url=https%3A%2F%2Fmyseller.taobao.com%2F")
    assert pattern.search("https://havanalogin.taobao.com/mini_login.htm")
    assert pattern.search("https://login.taobao.com/member/login.jhtml")
    assert pattern.search("https://passport.taobao.com/")
    assert not pattern.search("https://myseller.taobao.com/home.htm/QnworkbenchHome/")
    assert not pattern.search("https://sycm.taobao.com/portal/home.htm")
    assert "c.auxData?.isDefault!==false" in src


def _mock_eval_script(post_steps_js: str) -> str:
    return f"""
import {{ attemptPasswordLogin }} from {json.dumps(BIT_LOGIN_MJS.as_uri())};
const events = [];
const inputDriver = {{
  async clickRect(rect) {{ events.push({{ op: 'click', x: rect.x, y: rect.y }}); }},
  async pressBackspace() {{ events.push({{ op: 'backspace' }}); }},
  async typeChar(ch) {{ events.push({{ op: 'char', ch }}); }},
}};
let postIdx = 0;
const postSteps = {post_steps_js};
const evalFn = async (fn, ...args) => {{
  const src = fn.toString();
  if (src.includes('hasPwdInput') && !src.includes('location.href')) {{
    return {{ text: '扫码登录更便捷\\n密码登录短信登录\\n登录', hasPwdInput: true }};
  }}
  if (src.includes('userRect') && src.includes('passRect')) {{
    return {{
      found: true,
      userRect: {{ x: 100, y: 200, width: 240, height: 36, valLen: 0 }},
      passRect: {{ x: 100, y: 260, width: 240, height: 36, valLen: 0 }},
    }};
  }}
  if (src.includes('agreeSelectors') && src.includes('!el.checked')) {{
    return null;
  }}
  if (src.includes('submitTexts') && src.includes('scrollIntoView')) {{
    return {{ x: 100, y: 330, width: 240, height: 42 }};
  }}
  if (src.includes('location.href')) {{
    const step = postSteps[Math.min(postIdx, postSteps.length - 1)];
    postIdx += 1;
    if (step.throwError) throw new Error(step.throwError);
    return step;
  }}
  return null;
}};
const res = await attemptPasswordLogin(
  evalFn,
  'tmall',
  {{ account: 'seller:sub', password: 'secret' }},
  {{ inputDriver, humanTiming: false, initialWaitMs: 5, postSubmitIntervalMs: 5, postSubmitTimeoutMs: 200 }}
);
console.log(JSON.stringify({{ ...res, events, postIdx }}));
"""


def test_human_paced_typing_and_slow_taobao_redirect():
    script = _mock_eval_script(
        """[
          {
            url: 'https://havanalogin.taobao.com/mini_login.htm?appName=taobao',
            text: '扫码登录更便捷\\n密码登录短信登录\\n登录',
            hasPwdInput: true,
          },
          { throwError: 'Execution context was destroyed, most likely because of a navigation' },
          {
            url: 'https://myseller.taobao.com/home.htm/QnworkbenchHome/',
            text: '天猫商家中心\\n示例品牌旗舰店',
            hasPwdInput: false,
          },
        ]"""
    )
    res = _run_node_attempt(script)
    assert res["status"] == "ok"
    typed_chars = [e["ch"] for e in res["events"] if e["op"] == "char"]
    assert typed_chars == list("seller:sub") + list("secret")
    assert all(len(c) == 1 for c in typed_chars)
    clicks = [e for e in res["events"] if e["op"] == "click"]
    # Clicked account input, password input, and submit button in order
    assert [(c["x"], c["y"]) for c in clicks] == [(100, 200), (100, 260), (100, 330)]


def test_post_submit_halts_immediately_on_slider_captcha():
    script = _mock_eval_script(
        """[
          {
            url: 'https://havanalogin.taobao.com/mini_login.htm',
            text: '请拖动滑块完成安全验证',
            hasPwdInput: true,
          }
        ]"""
    )
    res = _run_node_attempt(script)
    assert res["status"] == "needs_manual_verify"
    assert res["postIdx"] == 1


def test_post_submit_halts_on_qr_only_challenge():
    script = _mock_eval_script(
        """[
          {
            url: 'https://loginmyseller.taobao.com/verify',
            text: '为了您的账号安全，请使用扫码登录',
            hasPwdInput: false,
          }
        ]"""
    )
    res = _run_node_attempt(script)
    assert res["status"] == "needs_manual_verify"


def test_post_submit_halts_on_wrong_password():
    script = _mock_eval_script(
        """[
          {
            url: 'https://havanalogin.taobao.com/mini_login.htm',
            text: '账号或密码错误，请重新输入',
            hasPwdInput: true,
          }
        ]"""
    )
    res = _run_node_attempt(script)
    assert res["status"] == "auth_failed"


def test_cached_auth_hold_does_not_trip_sibling_shops(tmp_path):
    cfg = CollectorConfig(
        shops=[
            ShopConfig(
                shop_key="douyin:a",
                platform="douyin",
                name="抖店A",
                bit_seq=9,
                credential_ref="douyin_9",
                enabled=True,
            ),
            ShopConfig(
                shop_key="douyin:b",
                platform="douyin",
                name="抖店B",
                bit_seq=10,
                credential_ref="douyin_10",
                enabled=True,
            ),
        ]
    )
    cfg.schedule.max_concurrency = 1
    cfg.schedule.shop_stagger_seconds = 0
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False), encoding="utf-8")

    called: list[str] = []

    def fake_exec(shop_item, day, force=False):
        called.append(shop_item.shop_key)
        if shop_item.shop_key == "douyin:a":
            return {
                "shop_key": shop_item.shop_key,
                "state": "待人工验证",
                "uploaded": False,
                "skipped": True,
                "cached_hold": True,
                "message": "登录态待人工处理，已跳过本轮",
            }
        return {"shop_key": shop_item.shop_key, "state": "完整", "uploaded": True, "message": "已上传"}

    engine = CollectorEngine(
        config_path=cfg_path,
        secrets_path=tmp_path / "secrets.json",
        runtime_dir=tmp_path / "runtime",
        shop_executor=fake_exec,
    )
    res = engine.run_once(run_shops=True, run_industry=False, day="2026-12-26", manual=False)
    assert res["ok"] is True
    assert called == ["douyin:a", "douyin:b"]
    by_key = {s["shop_key"]: s for s in res["shops"]}
    assert by_key["douyin:b"]["state"] == "完整"


def test_open_bit_profile_forwards_x_api_key_header():
    """Verify bit_login.mjs forwards BIT_API_KEY as x-api-key on /health and /browser/* calls."""
    import os
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen_headers: list[tuple[str, str | None]] = []

    class FakeBitHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            seen_headers.append((self.path, self.headers.get("x-api-key")))
            if self.headers.get("x-api-key") != "test-local-token":
                body = json.dumps({"success": False, "msg": "header.x-api-key验证失败"}).encode("utf-8")
            elif self.path == "/health":
                body = json.dumps({"success": True}).encode("utf-8")
            elif self.path == "/browser/list":
                body = json.dumps({"success": True, "data": {"list": [{"id": "pid1", "seq": 1, "name": "Demo"}]}}).encode("utf-8")
            elif self.path == "/browser/pids/alive":
                body = json.dumps({"success": True, "data": {"pid1": 12345}}).encode("utf-8")
            elif self.path == "/browser/ports":
                body = json.dumps({"success": True, "data": {"pid1": "9222"}}).encode("utf-8")
            else:
                body = json.dumps({"success": True, "data": {}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeBitHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        script = (
            f"import {{ openBitProfile }} from {json.dumps(str(BIT_LOGIN_MJS))};\n"
            f"const p = await openBitProfile({{ bitApiUrl: 'http://127.0.0.1:{port}', bitSeq: 1, autoOpen: false }});\n"
            "console.log(JSON.stringify(p));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            env={**os.environ, "BIT_API_KEY": "test-local-token"},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        assert parsed["port"] == 9222
        assert seen_headers and all(k == "test-local-token" for _, k in seen_headers)
    finally:
        srv.shutdown()


def test_open_bit_profile_recovers_orphaned_cdp_port_from_devtools_file(tmp_path):
    """When BitBrowser forgets an already-open Chrome window after restart, recover CDP port via DevToolsActivePort."""
    import os
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    ws_path = "/devtools/browser/11111111-2222-3333-4444-555555555555"
    open_called = []

    class FakeCdpHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/json/version":
                cdp_port = self.server.server_address[1]
                body = json.dumps(
                    {"webSocketDebuggerUrl": f"ws://127.0.0.1:{cdp_port}{ws_path}"}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    class FakeBitHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            if self.path == "/health":
                body = json.dumps({"success": True}).encode("utf-8")
            elif self.path == "/browser/list":
                body = json.dumps({"success": True, "data": {"list": [{"id": "orphan1", "seq": 1, "name": "Demo"}]}}).encode("utf-8")
            elif self.path == "/browser/pids/alive":
                body = json.dumps({"success": True, "data": {}}).encode("utf-8")
            elif self.path == "/browser/ports":
                body = json.dumps({"success": True, "data": {}}).encode("utf-8")
            elif self.path == "/browser/open":
                open_called.append(True)
                body = json.dumps({"success": False, "msg": "打开窗口失败"}).encode("utf-8")
            else:
                body = json.dumps({"success": True, "data": {}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    cdp_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeCdpHandler)
    bit_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeBitHandler)
    cdp_port = cdp_srv.server_address[1]
    bit_port = bit_srv.server_address[1]
    threading.Thread(target=cdp_srv.serve_forever, daemon=True).start()
    threading.Thread(target=bit_srv.serve_forever, daemon=True).start()

    prof_dir = tmp_path / "orphan1"
    prof_dir.mkdir(parents=True)
    (prof_dir / "DevToolsActivePort").write_text(f"{cdp_port}\n{ws_path}\n", encoding="utf-8")

    try:
        script = (
            f"import {{ openBitProfile }} from {json.dumps(str(BIT_LOGIN_MJS))};\n"
            f"const p = await openBitProfile({{ bitApiUrl: 'http://127.0.0.1:{bit_port}', bitSeq: 1, autoOpen: true }});\n"
            "console.log(JSON.stringify(p));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            env={**os.environ, "BIT_CACHE_DIR": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        assert parsed["port"] == cdp_port
        assert parsed["openedByUs"] is False
        assert open_called == []
    finally:
        cdp_srv.shutdown()
        bit_srv.shutdown()


def test_tiled_window_negative_y_email_tab_falls_back_to_dom_click_and_focus():
    """On tiled small windows where Douyin's email tab and email input sit at negative y,
    attemptPasswordLogin must fall back to DOM click/focus instead of clicking off-screen."""
    script = f"""
import {{ attemptPasswordLogin }} from {json.dumps(str(BIT_LOGIN_MJS))};
const events = [];
let onEmailTab = false;
const inputDriver = {{
  async clickRect(rect) {{ events.push({{ op: 'click', x: rect.x, y: rect.y }}); }},
  async typeChar(ch) {{ events.push({{ op: 'char', ch }}); }},
  async pressBackspace() {{ events.push({{ op: 'bs' }}); }},
}};
const evalFn = async (fn, ...args) => {{
  const src = String(fn);
  if (src.includes('hasPwdInput') && !src.includes('location.href')) {{
    return {{ text: '手机登录\\n邮箱登录\\n发送验证码\\n登录', hasPwdInput: false }};
  }}
  if (src.includes('.account-center-switch-button') && src.includes('scrollIntoView')) {{
    return {{ x: 359, y: -72, width: 45, height: 22, vw: 688, vh: 350 }};
  }}
  if (src.includes('.account-center-switch-button') && src.includes('tab.click()')) {{
    onEmailTab = true;
    events.push({{ op: 'domTabClick' }});
    return true;
  }}
  if (src.includes('userRect') && src.includes('passRect')) {{
    if (!onEmailTab) return {{ found: false }};
    return {{
      found: true,
      userRect: {{ x: 221, y: -28, width: 246, height: 29, vw: 688, vh: 350, valLen: 0 }},
      passRect: {{ x: 221, y: 11, width: 246, height: 29, vw: 688, vh: 350, valLen: 0 }},
    }};
  }}
  if (src.includes('el.focus()') && src.includes('el.click()') && !src.includes('HTMLInputElement')) {{
    events.push({{ op: 'domFocus', selectors: args[0] }});
    return true;
  }}
  if (src.includes('!el.checked') && src.includes('getBoundingClientRect')) {{
    return null;
  }}
  if (src.includes('submitTexts') && src.includes('scrollIntoView')) {{
    return {{ x: 221, y: 58, width: 246, height: 28, vw: 688, vh: 350 }};
  }}
  if (src.includes('location.href') && src.includes('hasPwdInput')) {{
    return {{ url: 'https://fxg.jinritemai.com/ffa/mshop/homepage/index', text: '抖店工作台', hasPwdInput: false }};
  }}
  return null;
}};
const res = await attemptPasswordLogin(
  evalFn,
  'douyin',
  {{ account: 'demo@example.com', password: 'pw' }},
  {{ inputDriver, humanTiming: false, initialWaitMs: 5, postSubmitIntervalMs: 5, postSubmitTimeoutMs: 100 }}
);
console.log(JSON.stringify({{ ...res, events }}));
"""
    res = _run_node_attempt(script)
    assert res["status"] == "ok", res
    assert any(e["op"] == "domTabClick" for e in res["events"])
    assert any(e["op"] == "domFocus" for e in res["events"])
    # Negative-Y elements must NEVER be sent to CDP clickRect
    clicks = [e for e in res["events"] if e["op"] == "click"]
    assert all(c["y"] > 0 for c in clicks), clicks
    assert [(c["x"], c["y"]) for c in clicks] == [(221, 11), (221, 58)]
    typed = "".join(e["ch"] for e in res["events"] if e["op"] == "char")
    assert typed == "demo@example.com" + "pw"


def test_cdp_input_driver_maps_punctuation_vk_codes_without_delete_collision():
    """Verify '.' sends VK_OEM_PERIOD (190) instead of ASCII 46 (VK_DELETE), and '@', '-', '_' map accurately."""
    script = f"""
import {{ createCdpInputDriver }} from {json.dumps(str(BIT_LOGIN_MJS))};
const calls = [];
const driver = createCdpInputDriver(async (method, params) => {{
  calls.push({{ method, params }});
}});
for (const ch of 'a.b@qq.com!#$%-_') {{
  await driver.typeChar(ch);
}}
console.log(JSON.stringify(calls));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    calls = json.loads(proc.stdout.strip().splitlines()[-1])
    key_downs = [c["params"] for c in calls if c["params"].get("type") == "rawKeyDown"]
    by_key = {k["key"]: k for k in key_downs}
    assert by_key["."]["windowsVirtualKeyCode"] == 190
    assert by_key["."]["code"] == "Period"
    assert by_key["@"]["windowsVirtualKeyCode"] == 50
    assert by_key["@"]["modifiers"] == 8
    assert by_key["-"]["windowsVirtualKeyCode"] == 189
    assert by_key["_"]["windowsVirtualKeyCode"] == 189
    assert by_key["_"]["modifiers"] == 8
    # None of the ASCII punctuation chars may ever collide with VK_PRIOR(33)..VK_DELETE(46)
    for k in key_downs:
        if not k["key"].isalnum() and k["key"] != " ":
            assert not (33 <= k["windowsVirtualKeyCode"] <= 47), k


def test_select_douyin_shop_uses_cdp_mousedown_click():
    """Douyin's index_roleItem binds React onMouseDown, so selectDouyinShop must use inputDriver.clickRect."""
    script = f"""
import {{ selectDouyinShop }} from {json.dumps(str(BIT_LOGIN_MJS))};
const clicked = [];
let selected = false;
const inputDriver = {{
  async clickRect(rect) {{ clicked.push(rect); selected = true; }},
}};
const evalFn = async (fn) => {{
  const src = String(fn);
  if (src.includes('index_roleItem') && src.includes('rectOf')) {{
    return {{
      onPicker: true,
      found: true,
      matched: '示例抖店旗舰店',
      available: ['示例抖店旗舰店'],
      rect: {{ x: 828, y: 353, width: 346, height: 86, vw: 1300, vh: 773 }},
    }};
  }}
  if (src.includes('hasVerifyIframe')) {{
    return {{
      url: selected ? 'https://fxg.jinritemai.com/ffa/mshop/homepage/index' : 'https://fxg.jinritemai.com/login/common',
      text: selected ? '抖店首页' : '请选择店铺',
      hasVerifyIframe: false,
    }};
  }}
  return null;
}};
const res = await selectDouyinShop(evalFn, '示例抖店旗舰店', {{
  inputDriver,
  initialSelectWaitMs: 5,
  postSelectIntervalMs: 5,
  postSelectTimeoutMs: 100,
}});
console.log(JSON.stringify({{ ...res, clicked }}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    assert parsed["status"] == "ok", parsed
    assert len(parsed["clicked"]) == 1
    assert parsed["clicked"][0]["x"] == 828 and parsed["clicked"][0]["y"] == 353
