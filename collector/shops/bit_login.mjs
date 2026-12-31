/**
 * Shared BitBrowser connection & standard username/password form re-login helper.
 *
 * STRICT SAFETY RULE:
 * - Only fills standard username/password login forms when a session has expired.
 * - NEVER attempts to solve, click through, wait out, or bypass CAPTCHAs,
 *   sliders, SMS codes, QR verifications, or anti-bot risk challenges.
 * - On any verification challenge, immediately returns { status: 'needs_manual_verify' }.
 */

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { setTimeout as wait } from 'node:timers/promises'

export const EXIT_OK = 0
export const EXIT_MANUAL_VERIFY = 10
export const EXIT_AUTH_FAILED = 11
export const EXIT_BIT_UNAVAILABLE = 12
export const EXIT_MANUAL_LOGIN = 13

const CAPTCHA_OR_2FA_RE =
  /滑块|拖动|安全验证|请完成验证|图形验证码|短信验证码|获取验证码|手机验证|扫码登录|扫码验证|二次验证|身份验证|风险检测|人机验证|captcha|verify/i

// Post-submit verification check: excludes bare "扫码登录" which permanently appears
// as a corner tooltip ("扫码登录更便捷") on Taobao/Tmall's normal password login form.
// QR-only challenges after submit are still caught when no password input remains.
const POST_CAPTCHA_OR_2FA_RE =
  /滑块|拖动|安全验证|请完成验证|图形验证码|短信验证码|获取验证码|手机验证|扫码验证|请.*扫码|扫一扫验证|二次验证|身份验证|风险检测|人机验证|captcha|verify/i

const AUTH_ERROR_RE =
  /账号或密码错误|用户名或密码错误|密码错误|密码不正确|账号不存在|账号已被锁定|账号异常|登录失败/i

/**
 * Read single-use credentials JSON from stdin (never passed via argv or env).
 */
export function readStdinCredentials() {
  try {
    if (process.stdin.isTTY) return null
    const raw = fs.readFileSync(0, 'utf8').trim()
    if (!raw) return null
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && (parsed.account || parsed.password)) {
      return { account: String(parsed.account || ''), password: String(parsed.password || '') }
    }
  } catch {}
  return null
}

/**
 * Resolve BitBrowser local API and open/find CDP debugging port by bit_seq.
 *
 * Follows official BitBrowser Local API spec:
 * - POST /health check before operations
 * - POST /browser/list with exact `seq` (avoids 100-item pageSize cap)
 * - POST /browser/pids/alive + /browser/ports to confirm real live process
 * - POST /browser/open with `queue: true` & `ignoreDefaultUrls: true`
 * - Automatic /browser/closing/reset recovery when a dead window is stuck in closing/opening state
 * - Returns `openedByUs: true` when this call launched a previously closed window
 */
function bitHeaders(apiKey = '') {
  const key = String(apiKey || process.env.BIT_API_KEY || process.env.BITBROWSER_MCP_API_KEY || '').trim()
  return key ? { 'Content-Type': 'application/json', 'x-api-key': key } : { 'Content-Type': 'application/json' }
}

/**
 * Recover a live local Chromium CDP port from BitBrowser's profile `DevToolsActivePort`
 * when BitBrowser Desktop was restarted while browser windows remained open (causing
 * `/browser/ports` to forget the running window and `/browser/open` to fail on profile lock).
 * Verifies the exact `/devtools/browser/<uuid>` path against `/json/version` so stale or
 * unrelated ports can never match.
 */
async function probeOrphanedBitCdpPort(baseApi, profileId) {
  if (!profileId || !/^https?:\/\/(127\.0\.0\.1|localhost)(:\d+)?(\/|$)/i.test(baseApi)) return null
  const dirs = []
  if (process.env.BIT_CACHE_DIR) dirs.push(process.env.BIT_CACHE_DIR)
  const home = os.homedir()
  if (process.platform === 'darwin') {
    dirs.push(path.join(home, 'Library', 'Application Support', 'BitBrowser', 'BrowserCache'))
  } else if (process.platform === 'win32') {
    if (process.env.APPDATA) dirs.push(path.join(process.env.APPDATA, 'BitBrowser', 'BrowserCache'))
    if (process.env.LOCALAPPDATA) dirs.push(path.join(process.env.LOCALAPPDATA, 'BitBrowser', 'BrowserCache'))
  } else {
    dirs.push(path.join(home, '.config', 'BitBrowser', 'BrowserCache'))
  }
  for (const dir of dirs) {
    const dtFile = path.join(dir, String(profileId), 'DevToolsActivePort')
    let raw = ''
    try {
      raw = fs.readFileSync(dtFile, 'utf8')
    } catch {
      continue
    }
    const [portStr, wsPath] = raw.split(/\r?\n/).map((s) => s.trim())
    const port = Number(portStr)
    if (!Number.isInteger(port) || port < 1024 || port > 65535 || !wsPath || !wsPath.startsWith('/devtools/browser/')) {
      continue
    }
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/version`, { signal: AbortSignal.timeout(1500) })
      if (!res.ok) continue
      const ver = await res.json().catch(() => null)
      if (String(ver?.webSocketDebuggerUrl || '').endsWith(wsPath)) {
        return port
      }
    } catch {}
  }
  return null
}

export async function checkBitHealth(bitApiUrl = 'http://127.0.0.1:54345', bitApiKey = '') {
  try {
    const res = await fetch(`${bitApiUrl.replace(/\/$/, '')}/health`, {
      method: 'POST',
      headers: bitHeaders(bitApiKey),
      body: '{}',
      signal: AbortSignal.timeout(5000),
    })
    const data = await res.json()
    return Boolean(data?.success)
  } catch {
    return false
  }
}

export async function openBitProfile({
  bitApiUrl = 'http://127.0.0.1:54345',
  bitApiKey = '',
  bitSeq,
  bitName = '',
  autoOpen = true,
  ignoreDefaultUrls = true,
}) {
  const baseApi = bitApiUrl.replace(/\/$/, '')
  const headers = bitHeaders(bitApiKey)
  const healthy = await checkBitHealth(baseApi, bitApiKey)
  if (!healthy) {
    throw Object.assign(new Error('BitBrowser 客户端未启动或本地接口不可用（/health 失败）'), {
      code: EXIT_BIT_UNAVAILABLE,
    })
  }

  let lastCallTs = 0
  const rawApi = async (route, body = {}) => {
    const isRateLimit = (res, data) =>
      res?.status === 429 || /频率|frequent|too many/i.test(String(data?.msg || ''))
    for (let attempt = 0; attempt < 3; attempt++) {
      const waitMs = 240 - (Date.now() - lastCallTs)
      if (waitMs > 0) await wait(waitMs)
      lastCallTs = Date.now()
      const res = await fetch(`${baseApi}/browser/${route}`, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(30000),
      })
      const data = await res.json().catch(() => ({ success: false, msg: `HTTP ${res.status}` }))
      if (!data?.success && isRateLimit(res, data) && attempt < 2) {
        await wait((attempt + 1) * 1400)
        continue
      }
      return data
    }
    return { success: false, msg: 'BitBrowser 接口请求过于频繁' }
  }
  const api = async (route, body = {}) => {
    const data = await rawApi(route, body)
    if (!data?.success) {
      throw Object.assign(new Error(`BitBrowser 接口失败: ${route}${data?.msg ? ` (${data.msg})` : ''}`), {
        code: EXIT_BIT_UNAVAILABLE,
      })
    }
    return data.data
  }

  // Use exact `seq` filter so lookups work even when there are >100 profiles
  const listRes = await api('list', { page: 0, pageSize: 20, seq: Number(bitSeq) })
  let matches = (listRes?.list || []).filter((p) => Number(p.seq) === Number(bitSeq))
  if (matches.length > 1 && bitName) {
    matches = matches.filter((p) => p.name === bitName)
  }
  if (matches.length !== 1) {
    throw Object.assign(
      new Error(`未找到唯一 BitBrowser ${bitSeq} 号窗口${bitName ? `(${bitName})` : ''}`),
      { code: EXIT_BIT_UNAVAILABLE },
    )
  }
  const profile = matches[0]

  // Check both live PIDs and debugging ports sequentially (respecting BitBrowser 5 req/s cap)
  const aliveMap = await rawApi('pids/alive', { ids: [profile.id] })
    .then((r) => (r?.success ? r.data || {} : {}))
    .catch(() => ({}))
  const ports = await api('ports')
  const isAlive = Boolean(aliveMap && aliveMap[profile.id])
  let port = isAlive && ports ? ports[profile.id] : null
  let openedByUs = false

  if (!port) {
    port = await probeOrphanedBitCdpPort(baseApi, profile.id)
  }

  if (!port) {
    if (!autoOpen) {
      throw Object.assign(new Error(`BitBrowser ${bitSeq} 号窗口未开启（已配置不自动拉起）`), {
        code: EXIT_BIT_UNAVAILABLE,
      })
    }
    const openBody = { id: profile.id, queue: true, ignoreDefaultUrls: Boolean(ignoreDefaultUrls) }
    await wait(350)
    let openRes = await rawApi('open', openBody)
    if (!openRes?.success && /打开中|关闭中|opening|closing/i.test(String(openRes?.msg || ''))) {
      // Confirm no live process exists before resetting stale closing state per BitBrowser docs
      const checkAlive = await rawApi('pids/alive', { ids: [profile.id] }).catch(() => null)
      if (!checkAlive?.data?.[profile.id]) {
        await rawApi('closing/reset', { id: profile.id }).catch(() => null)
        await wait(1500)
        openRes = await rawApi('open', openBody)
      }
    }
    if (!openRes?.success) {
      throw Object.assign(
        new Error(`BitBrowser ${bitSeq} 号窗口打开失败${openRes?.msg ? `: ${openRes.msg}` : ''}`),
        { code: EXIT_BIT_UNAVAILABLE },
      )
    }
    const opened = openRes.data
    port = opened?.http ? String(opened.http).split(':').pop() : null
    openedByUs = true
  }
  if (!port || !Number.isInteger(Number(port))) {
    throw Object.assign(new Error(`BitBrowser ${bitSeq} 号调试端口不可用`), { code: EXIT_BIT_UNAVAILABLE })
  }
  return { id: profile.id, seq: Number(profile.seq), name: profile.name, port: Number(port), openedByUs }
}

/**
 * Close a BitBrowser window ONLY if it was auto-opened by this collector run.
 * Waits >=5s per official BitBrowser docs so the Chromium process exits cleanly before reuse.
 */
export async function closeBitProfileIfOwned({
  bitApiUrl = 'http://127.0.0.1:54345',
  bitApiKey = '',
  profile,
  cooldownMs = 5200,
}) {
  if (!profile?.openedByUs || !profile?.id) return false
  const baseApi = bitApiUrl.replace(/\/$/, '')
  try {
    await fetch(`${baseApi}/browser/close`, {
      method: 'POST',
      headers: bitHeaders(bitApiKey),
      body: JSON.stringify({ id: profile.id }),
      signal: AbortSignal.timeout(15000),
    })
    if (cooldownMs > 0) await wait(cooldownMs)
    return true
  } catch {
    return false
  }
}

const LOGIN_SELECTORS = {
  pdd: {
    tabTexts: ['账号登录', '密码登录'],
    userSelectors: ['input[placeholder*="账号"]', 'input[placeholder*="手机"]', 'input[type="text"]'],
    passSelectors: ['input[type="password"]'],
    submitTexts: ['登录'],
    agreeSelectors: ['input[type="checkbox"]'],
  },
  tmall: {
    tabTexts: ['密码登录', '账号密码登录'],
    userSelectors: ['#fm-login-id', 'input[name="fm-login-id"]', 'input[placeholder*="账号"]', 'input[type="text"]'],
    passSelectors: ['#fm-login-password', 'input[name="fm-login-password"]', 'input[type="password"]'],
    submitTexts: ['登录', '登 录'],
    agreeSelectors: ['input[type="checkbox"]'],
  },
  douyin: {
    tabTexts: ['邮箱登录', '密码登录', '账号密码登录'],
    userSelectors: ['input[name="email"]', 'input[placeholder*="邮箱"]', 'input[type="email"]', 'input[placeholder*="手机号"]', 'input[placeholder*="账号"]', 'input[type="text"]'],
    passSelectors: ['input[type="password"]', 'input[placeholder*="密码"]'],
    submitTexts: ['登录'],
    agreeSelectors: ['input[type="checkbox"]'],
  },
  jd: {
    tabTexts: ['密码登录', '账户登录'],
    userSelectors: ['#loginname', 'input[name="loginname"]', 'input[type="text"]'],
    passSelectors: ['#nloginpwd', 'input[name="nloginpwd"]', 'input[type="password"]'],
    submitTexts: ['登录', '登 录'],
    agreeSelectors: ['input[type="checkbox"]'],
  },
}

function isRectInViewport(r) {
  if (!r || r.width <= 0 || r.height <= 0) return false
  const cx = r.x + r.width * 0.5
  const cy = r.y + r.height * 0.5
  const vw = Number(r.vw) || Infinity
  const vh = Number(r.vh) || Infinity
  return cx >= 1 && cy >= 1 && cx <= vw - 1 && cy <= vh - 1
}

/**
 * On Douyin's `fxg.jinritemai.com/login/common` "请选择店铺" screen, match and select
 * the exact shop card (`index_roleItem` -> `index_introName`) by `targetShopName`.
 * Note: Douyin's `index_roleItem` binds React `onMouseDown` (not `onClick`), so we must
 * dispatch real CDP mousePressed/mouseReleased (or synthetic mousedown+mouseup+click).
 */
export async function selectDouyinShop(evalFn, targetShopName, options = {}) {
  const target = String(targetShopName || '').trim()
  const inputDriver = options?.inputDriver || null
  if (!target) {
    return { status: 'needs_manual_verify', message: '抖店进入「请选择店铺」页面但未配置目标平台店铺名称' }
  }
  const pick = await evalFn((expected) => {
    const body = document.body?.innerText || ''
    if (!body.includes('请选择店铺')) return { onPicker: false }
    const norm = (s) => String(s || '').replace(/\s+/g, '').trim()
    const want = norm(expected)
    const rectOf = (el) => {
      el.scrollIntoView({ block: 'center' })
      const r = el.getBoundingClientRect()
      return { x: r.x, y: r.y, width: r.width, height: r.height, vw: window.innerWidth, vh: window.innerHeight }
    }
    const cards = [...document.querySelectorAll('div[class*="index_roleItem"]')]
    const available = []
    for (const card of cards) {
      const nameEl = card.querySelector('div[class*="index_introName"]')
      const title = (nameEl?.innerText || '').trim()
      if (title) available.push(title)
      if (title && norm(title) === want) {
        return { onPicker: true, found: true, matched: title, available, rect: rectOf(card) }
      }
    }
    // Fallback if Douyin renames CSS module class: match exact text node inside clickable ancestor
    for (const el of document.querySelectorAll('*')) {
      if (el.children.length) continue
      const t = (el.innerText || '').trim()
      if (t && norm(t) === want) {
        let cur = el
        for (let i = 0; i < 4 && cur; i++) {
          if (getComputedStyle(cur).cursor === 'pointer') {
            return { onPicker: true, found: true, matched: t, available, rect: rectOf(cur) }
          }
          cur = cur.parentElement
        }
      }
    }
    return { onPicker: true, found: false, available }
  }, target)

  if (!pick?.onPicker) return { status: 'not_picker', message: '' }
  if (!pick.found) {
    const names = (pick.available || []).join('、') || '无'
    return {
      status: 'needs_manual_verify',
      message: `抖店「请选择店铺」列表未找到「${target}」（当前可选：${names}）`,
    }
  }

  if (inputDriver?.clickRect && isRectInViewport(pick.rect)) {
    await inputDriver.clickRect(pick.rect)
  } else {
    // Dispatch mousedown/mouseup/click because Douyin's index_roleItem listens to React onMouseDown
    await evalFn((expected) => {
      const norm = (s) => String(s || '').replace(/\s+/g, '').trim()
      const want = norm(expected)
      const trigger = (el) => {
        el.scrollIntoView({ block: 'center' })
        const r = el.getBoundingClientRect()
        const init = {
          bubbles: true,
          cancelable: true,
          view: window,
          button: 0,
          buttons: 1,
          clientX: r.left + r.width / 2,
          clientY: r.top + r.height / 2,
        }
        el.dispatchEvent(new PointerEvent('pointerdown', init))
        el.dispatchEvent(new MouseEvent('mousedown', init))
        el.dispatchEvent(new PointerEvent('pointerup', { ...init, buttons: 0 }))
        el.dispatchEvent(new MouseEvent('mouseup', { ...init, buttons: 0 }))
        el.click()
      }
      for (const card of document.querySelectorAll('div[class*="index_roleItem"]')) {
        const title = (card.querySelector('div[class*="index_introName"]')?.innerText || '').trim()
        if (title && norm(title) === want) {
          trigger(card)
          return true
        }
      }
      for (const el of document.querySelectorAll('*')) {
        if (el.children.length) continue
        if (norm(el.innerText || '') === want) {
          let cur = el
          for (let i = 0; i < 4 && cur; i++) {
            if (getComputedStyle(cur).cursor === 'pointer') {
              trigger(cur)
              return true
            }
            cur = cur.parentElement
          }
        }
      }
      return false
    }, target)
  }

  const pollMs = Number(options?.postSelectTimeoutMs) || 10000
  const stepMs = Number(options?.postSelectIntervalMs) || 800
  const initWait = Number(options?.initialSelectWaitMs) ?? 1800
  if (initWait > 0) await wait(initWait)

  const deadline = Date.now() + Math.max(0, pollMs - initWait)
  let after = null
  while (true) {
    try {
      after = await evalFn(() => ({
        url: location.href,
        text: (document.body?.innerText || '').slice(0, 1200),
        hasVerifyIframe: [...document.querySelectorAll('iframe')].some((f) => {
          const r = f.getBoundingClientRect()
          return r.width > 0 && r.height > 0 && /verifycenter|captcha|baxia|punish|sec\.taobao/i.test(String(f.src || ''))
        }),
      }))
    } catch {
      if (Date.now() < deadline) {
        await wait(stepMs)
        continue
      }
      return { status: 'needs_manual_verify', message: `选择店铺「${target}」后页面跳转异常，请人工确认` }
    }
    if (
      after?.hasVerifyIframe ||
      CAPTCHA_OR_2FA_RE.test(after?.text || '') ||
      /captcha|verify|punish/i.test(after?.url || '')
    ) {
      return { status: 'needs_manual_verify', message: '选择抖店店铺后触发验证，请在 Bit 窗口人工完成' }
    }
    if (after?.url && !/\/login\b|passport/i.test(after.url)) {
      return { status: 'ok', message: `已自动选择抖店店铺「${pick.matched}」` }
    }
    if (Date.now() >= deadline) {
      return { status: 'needs_manual_verify', message: `已点击店铺「${target}」但仍停留在登录页，请人工确认` }
    }
    await wait(stepMs)
  }
}

function randBetween(lo, hi) {
  const min = Math.max(0, Number(lo) || 0)
  const max = Math.max(min, Number(hi) || min)
  return min + Math.floor(Math.random() * (max - min + 1))
}

const US_PUNCT_VK = {
  ')': [48, 'Digit0', 8],
  '!': [49, 'Digit1', 8],
  '@': [50, 'Digit2', 8],
  '#': [51, 'Digit3', 8],
  '$': [52, 'Digit4', 8],
  '%': [53, 'Digit5', 8],
  '^': [54, 'Digit6', 8],
  '&': [55, 'Digit7', 8],
  '*': [56, 'Digit8', 8],
  '(': [57, 'Digit9', 8],
  ';': [186, 'Semicolon', 0],
  ':': [186, 'Semicolon', 8],
  '=': [187, 'Equal', 0],
  '+': [187, 'Equal', 8],
  ',': [188, 'Comma', 0],
  '<': [188, 'Comma', 8],
  '-': [189, 'Minus', 0],
  '_': [189, 'Minus', 8],
  '.': [190, 'Period', 0],
  '>': [190, 'Period', 8],
  '/': [191, 'Slash', 0],
  '?': [191, 'Slash', 8],
  '`': [192, 'Backquote', 0],
  '~': [192, 'Backquote', 8],
  '[': [219, 'BracketLeft', 0],
  '{': [219, 'BracketLeft', 8],
  '\\': [220, 'Backslash', 0],
  '|': [220, 'Backslash', 8],
  ']': [221, 'BracketRight', 0],
  '}': [221, 'BracketRight', 8],
  "'": [222, 'Quote', 0],
  '"': [222, 'Quote', 8],
}

function resolveUsKeySpec(ch) {
  if (ch >= 'a' && ch <= 'z') {
    const u = ch.toUpperCase()
    return { vk: u.charCodeAt(0), code: `Key${u}`, modifiers: 0 }
  }
  if (ch >= 'A' && ch <= 'Z') {
    return { vk: ch.charCodeAt(0), code: `Key${ch}`, modifiers: 8 }
  }
  if (ch >= '0' && ch <= '9') {
    return { vk: ch.charCodeAt(0), code: `Digit${ch}`, modifiers: 0 }
  }
  if (ch === ' ') {
    return { vk: 32, code: 'Space', modifiers: 0 }
  }
  const punct = US_PUNCT_VK[ch]
  if (punct) {
    return { vk: punct[0], code: punct[1], modifiers: punct[2] }
  }
  return null
}

/**
 * Create a native CDP input driver (isTrusted: true mouse move/click & char-by-char keyboard typing)
 * so account/password re-login behaves like a real human rather than instant value injection.
 */
export function createCdpInputDriver(cdpCall, { getFrameOffset = null } = {}) {
  let curX = randBetween(180, 420)
  let curY = randBetween(140, 320)

  const moveSmooth = async (tx, ty) => {
    const steps = randBetween(6, 11)
    const sx = curX
    const sy = curY
    for (let i = 1; i <= steps; i++) {
      const t = i / steps
      const ease = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2
      const jitterX = i < steps ? randBetween(-2, 2) : 0
      const jitterY = i < steps ? randBetween(-2, 2) : 0
      const x = Math.round(sx + (tx - sx) * ease + jitterX)
      const y = Math.round(sy + (ty - sy) * ease + jitterY)
      await cdpCall('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y })
      await wait(randBetween(16, 42))
    }
    curX = tx
    curY = ty
  }

  return {
    async clickRect(rect) {
      const off = getFrameOffset ? (await getFrameOffset().catch(() => null)) || { x: 0, y: 0 } : { x: 0, y: 0 }
      const tx = Math.round(off.x + rect.x + rect.width * (0.28 + Math.random() * 0.44))
      const ty = Math.round(off.y + rect.y + rect.height * (0.3 + Math.random() * 0.4))
      await moveSmooth(tx, ty)
      await wait(randBetween(60, 140))
      await cdpCall('Input.dispatchMouseEvent', {
        type: 'mousePressed',
        x: tx,
        y: ty,
        button: 'left',
        clickCount: 1,
      })
      await wait(randBetween(45, 105))
      await cdpCall('Input.dispatchMouseEvent', {
        type: 'mouseReleased',
        x: tx,
        y: ty,
        button: 'left',
        clickCount: 1,
      })
    },
    async pressBackspace() {
      await cdpCall('Input.dispatchKeyEvent', {
        type: 'rawKeyDown',
        key: 'Backspace',
        code: 'Backspace',
        windowsVirtualKeyCode: 8,
        nativeVirtualKeyCode: 8,
      })
      await wait(randBetween(25, 60))
      await cdpCall('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: 'Backspace',
        code: 'Backspace',
        windowsVirtualKeyCode: 8,
        nativeVirtualKeyCode: 8,
      })
    },
    async typeChar(ch) {
      const spec = resolveUsKeySpec(ch)
      if (spec) {
        await cdpCall('Input.dispatchKeyEvent', {
          type: 'rawKeyDown',
          key: ch,
          code: spec.code,
          modifiers: spec.modifiers,
          windowsVirtualKeyCode: spec.vk,
          nativeVirtualKeyCode: spec.vk,
        })
        await cdpCall('Input.dispatchKeyEvent', {
          type: 'char',
          text: ch,
          unmodifiedText: ch,
          key: ch,
          code: spec.code,
          modifiers: spec.modifiers,
        })
        await wait(randBetween(18, 52))
        await cdpCall('Input.dispatchKeyEvent', {
          type: 'keyUp',
          key: ch,
          code: spec.code,
          modifiers: spec.modifiers,
          windowsVirtualKeyCode: spec.vk,
          nativeVirtualKeyCode: spec.vk,
        })
      } else {
        await cdpCall('Input.insertText', { text: ch })
      }
    },
  }
}

/**
 * Execute standard username/password form fill with human-paced typing & mouse interaction.
 * Returns { status: 'ok' | 'needs_manual_verify' | 'auth_failed' | 'needs_manual_login', message: string }.
 */
export async function attemptPasswordLogin(evalFn, platform, credentials, options = {}) {
  const targetShopName = options?.targetShopName || ''
  const inputDriver = options?.inputDriver || null
  const humanTiming = options?.humanTiming !== false
  const pause = async (lo, hi) => {
    if (!humanTiming) return
    await wait(randBetween(lo, hi))
  }

  // 0. Douyin may already be on the post-login "请选择店铺" screen
  if (platform === 'douyin' && targetShopName) {
    const picked = await selectDouyinShop(evalFn, targetShopName, { inputDriver })
    if (picked.status !== 'not_picker') return picked
  }

  if (!credentials?.account || !credentials?.password) {
    return { status: 'needs_manual_login', message: '登录已失效且未绑定本地账号密码，请先在采集器控制台录入或人工登录' }
  }
  const baseSpec = LOGIN_SELECTORS[platform] || LOGIN_SELECTORS.tmall
  const spec = {
    ...baseSpec,
    tabTexts:
      platform === 'douyin' && !String(credentials.account).includes('@')
        ? ['密码登录', '账号密码登录', '邮箱登录']
        : baseSpec.tabTexts,
  }

  // 1. Check if already blocked by CAPTCHA / SMS / QR before touching form
  const pre = await evalFn(() => ({
    text: (document.body?.innerText || '').slice(0, 1200),
    hasPwdInput: [...document.querySelectorAll('input[type="password"]')].some((el) => {
      const r = el.getBoundingClientRect()
      return r.width > 0 && r.height > 0
    }),
  }))
  const preText = String(pre?.text || '')
  const hasPasswordOption = Boolean(pre?.hasPwdInput) || spec.tabTexts.some((t) => preText.includes(t))
  if (CAPTCHA_OR_2FA_RE.test(preText) && !hasPasswordOption) {
    return { status: 'needs_manual_verify', message: '登录页要求滑块/短信/扫码验证，请人工在 Bit 窗口完成' }
  }

  // Natural initial viewing pause before interacting with the login form
  await pause(650, 1250)

  // 2a. Switch to email/password tab ONLY if password input is not already visible
  if (!pre?.hasPwdInput) {
    const tabRect = await evalFn((tabTexts) => {
      const visible = (el) => {
        if (!el) return false
        const r = el.getBoundingClientRect()
        return r.width > 0 && r.height > 0
      }
      for (const tabText of tabTexts) {
        const tab = [...document.querySelectorAll('.account-center-switch-button,a,button,span,div')].find(
          (el) => el.children.length <= 2 && visible(el) && el.innerText.trim() === tabText,
        )
        if (tab) {
          tab.scrollIntoView({ block: 'center' })
          const r = tab.getBoundingClientRect()
          return { x: r.x, y: r.y, width: r.width, height: r.height, vw: window.innerWidth, vh: window.innerHeight }
        }
      }
      return null
    }, spec.tabTexts)

    if (tabRect) {
      let switchedViaCdp = false
      if (inputDriver?.clickRect && isRectInViewport(tabRect)) {
        await inputDriver.clickRect(tabRect)
        await pause(450, 750)
        const hasPwdNow = await evalFn(() =>
          [...document.querySelectorAll('input[type="password"]')].some((el) => {
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }),
        )
        switchedViaCdp = Boolean(hasPwdNow)
      }
      if (!switchedViaCdp) {
        await evalFn((tabTexts) => {
          const visible = (el) => {
            if (!el) return false
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }
          for (const tabText of tabTexts) {
            const tab = [...document.querySelectorAll('.account-center-switch-button,a,button,span,div')].find(
              (el) => el.children.length <= 2 && visible(el) && el.innerText.trim() === tabText,
            )
            if (tab) {
              tab.click()
              return true
            }
          }
          return false
        }, spec.tabTexts)
        await pause(600, 1050)
      }
    }
  }

  // 2b. Locate account & password inputs and submit button before typing
  const formMeta = await evalFn((s) => {
    const visible = (el) => {
      if (!el) return false
      const r = el.getBoundingClientRect()
      return r.width > 0 && r.height > 0
    }
    const pickRect = (el) => {
      if (!el) return null
      el.scrollIntoView({ block: 'center' })
      const r = el.getBoundingClientRect()
      return {
        x: r.x,
        y: r.y,
        width: r.width,
        height: r.height,
        vw: window.innerWidth,
        vh: window.innerHeight,
        valLen: (el.value || '').length,
      }
    }
    let userEl = null
    for (const sel of s.userSelectors) {
      const cand = [...document.querySelectorAll(sel)].find(visible)
      if (cand) {
        userEl = cand
        break
      }
    }
    let passEl = null
    for (const sel of s.passSelectors) {
      const cand = [...document.querySelectorAll(sel)].find(visible)
      if (cand) {
        passEl = cand
        break
      }
    }
    const btn = [...document.querySelectorAll('button,input[type="submit"],a')].find((el) => {
      if (!visible(el)) return false
      const t = (el.innerText || el.value || '').replace(/\s+/g, '')
      return s.submitTexts.some((x) => t === x.replace(/\s+/g, ''))
    })
    if (!userEl || !passEl || !btn) return { found: false }
    return {
      found: true,
      userRect: pickRect(userEl),
      passRect: pickRect(passEl),
    }
  }, spec)

  if (!formMeta?.found) {
    return { status: 'needs_manual_verify', message: '未找到标准账密表单（可能需要扫码或短信登录），请人工处理' }
  }

  // Helper to human-type a field character-by-character (real trusted key events via inputDriver,
  // or char-by-char DOM keydown/input/keyup fallback when no native inputDriver is passed)
  const typeIntoField = async (fieldKind, selectors, rect, text, charDelayLo, charDelayHi) => {
    const chars = Array.from(String(text))
    if (inputDriver?.clickRect && inputDriver?.typeChar) {
      if (isRectInViewport(rect)) {
        await inputDriver.clickRect(rect)
      } else {
        // Clipped/tiled window (e.g. negative y): focus via DOM so CDP keystrokes still land inside the input
        await evalFn((sels) => {
          const visible = (el) => {
            if (!el) return false
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }
          for (const sel of sels) {
            const el = [...document.querySelectorAll(sel)].find(visible)
            if (el) {
              el.focus()
              el.click()
              return true
            }
          }
          return false
        }, selectors)
      }
      await pause(180, 360)
      if (rect.valLen > 0) {
        await evalFn((sels) => {
          const visible = (el) => {
            if (!el) return false
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }
          for (const sel of sels) {
            const el = [...document.querySelectorAll(sel)].find(visible)
            if (el) {
              el.focus()
              el.select?.()
              return true
            }
          }
          return false
        }, selectors)
        await pause(100, 220)
        if (inputDriver.pressBackspace) {
          await inputDriver.pressBackspace()
          await pause(180, 340)
        }
        // Guarantee React/controlled input is completely empty before re-typing
        await evalFn((sels) => {
          const visible = (el) => {
            if (!el) return false
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }
          for (const sel of sels) {
            const el = [...document.querySelectorAll(sel)].find(visible)
            if (el && el.value) {
              el.focus()
              const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
              proto?.set?.call(el, '')
              el.dispatchEvent(new Event('input', { bubbles: true }))
              return true
            }
          }
          return false
        }, selectors)
      }
      let burst = randBetween(4, 7)
      for (let i = 0; i < chars.length; i++) {
        await inputDriver.typeChar(chars[i])
        if (i < chars.length - 1) {
          burst -= 1
          if (burst <= 0) {
            await pause(Math.round(charDelayHi * 1.15), Math.round(charDelayHi * 1.85))
            burst = randBetween(4, 7)
          } else {
            await pause(charDelayLo, charDelayHi)
          }
        }
      }
      // Verify typed value matches expected text (guards against autofill or focus loss)
      await evalFn(
        (sels, expected) => {
          const visible = (el) => {
            if (!el) return false
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }
          for (const sel of sels) {
            const el = [...document.querySelectorAll(sel)].find(visible)
            if (el) {
              if (el.value !== expected) {
                const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
                proto?.set?.call(el, expected)
                el.dispatchEvent(new Event('input', { bubbles: true }))
                el.dispatchEvent(new Event('change', { bubbles: true }))
              }
              return true
            }
          }
          return false
        },
        selectors,
        String(text),
      )
      return true
    }

    // Fallback: still character-by-character with realistic key events & per-char delays (never instant paste)
    await evalFn((sels) => {
      const visible = (el) => {
        if (!el) return false
        const r = el.getBoundingClientRect()
        return r.width > 0 && r.height > 0
      }
      for (const sel of sels) {
        const el = [...document.querySelectorAll(sel)].find(visible)
        if (el) {
          el.focus()
          el.click()
          const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
          proto?.set?.call(el, '')
          el.dispatchEvent(new Event('input', { bubbles: true }))
          return true
        }
      }
      return false
    }, selectors)
    await pause(160, 320)

    let accText = ''
    let burst = randBetween(4, 7)
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i]
      accText += ch
      await evalFn(
        (sels, nextVal, key) => {
          const visible = (el) => {
            if (!el) return false
            const r = el.getBoundingClientRect()
            return r.width > 0 && r.height > 0
          }
          for (const sel of sels) {
            const el = [...document.querySelectorAll(sel)].find(visible)
            if (el) {
              el.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }))
              const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
              proto?.set?.call(el, nextVal)
              el.dispatchEvent(new Event('input', { bubbles: true }))
              el.dispatchEvent(new KeyboardEvent('keyup', { key, bubbles: true }))
              return true
            }
          }
          return false
        },
        selectors,
        accText,
        ch,
      )
      if (i < chars.length - 1) {
        burst -= 1
        if (burst <= 0) {
          await pause(Math.round(charDelayHi * 1.15), Math.round(charDelayHi * 1.85))
          burst = randBetween(4, 7)
        } else {
          await pause(charDelayLo, charDelayHi)
        }
      }
    }
    await evalFn((sels) => {
      const visible = (el) => {
        if (!el) return false
        const r = el.getBoundingClientRect()
        return r.width > 0 && r.height > 0
      }
      for (const sel of sels) {
        const el = [...document.querySelectorAll(sel)].find(visible)
        if (el) {
          el.dispatchEvent(new Event('change', { bubbles: true }))
          return true
        }
      }
      return false
    }, selectors)
    return Boolean(fieldKind)
  }

  // Type account name like a human, pause naturally, then type password
  await typeIntoField('account', spec.userSelectors, formMeta.userRect, credentials.account, 75, 185)
  await pause(550, 1100)
  await typeIntoField('password', spec.passSelectors, formMeta.passRect, credentials.password, 85, 205)
  await pause(450, 850)

  // Tick unchecked agreement checkbox(es) if present
  const agreeRect = await evalFn((agreeSelectors) => {
    const visible = (el) => {
      if (!el) return false
      const r = el.getBoundingClientRect()
      return r.width > 0 && r.height > 0
    }
    for (const sel of agreeSelectors) {
      const box = [...document.querySelectorAll(sel)].find((el) => visible(el) && !el.checked)
      if (box) {
        const r = box.getBoundingClientRect()
        return { x: r.x, y: r.y, width: r.width, height: r.height, vw: window.innerWidth, vh: window.innerHeight }
      }
    }
    return null
  }, spec.agreeSelectors)

  if (agreeRect) {
    let tickedViaCdp = false
    if (inputDriver?.clickRect && isRectInViewport(agreeRect)) {
      await inputDriver.clickRect(agreeRect)
      await pause(180, 320)
      tickedViaCdp = await evalFn((agreeSelectors) => {
        const visible = (el) => {
          if (!el) return false
          const r = el.getBoundingClientRect()
          return r.width > 0 && r.height > 0
        }
        return !agreeSelectors.some((sel) =>
          [...document.querySelectorAll(sel)].some((el) => visible(el) && !el.checked),
        )
      }, spec.agreeSelectors)
    }
    if (!tickedViaCdp) {
      await evalFn((agreeSelectors) => {
        const visible = (el) => {
          if (!el) return false
          const r = el.getBoundingClientRect()
          return r.width > 0 && r.height > 0
        }
        for (const sel of agreeSelectors) {
          const box = [...document.querySelectorAll(sel)].find((el) => visible(el) && !el.checked)
          if (box) {
            box.click()
            return true
          }
        }
        return false
      }, spec.agreeSelectors)
    }
    await pause(350, 680)
  }

  // Natural pause before clicking submit button
  await pause(550, 1150)

  const submitRect = await evalFn((submitTexts) => {
    const visible = (el) => {
      if (!el) return false
      const r = el.getBoundingClientRect()
      return r.width > 0 && r.height > 0
    }
    const btn = [...document.querySelectorAll('button,input[type="submit"],a')].find((el) => {
      if (!visible(el)) return false
      const t = (el.innerText || el.value || '').replace(/\s+/g, '')
      return submitTexts.some((x) => t === x.replace(/\s+/g, ''))
    })
    if (!btn) return null
    btn.scrollIntoView({ block: 'center' })
    const r = btn.getBoundingClientRect()
    return { x: r.x, y: r.y, width: r.width, height: r.height, vw: window.innerWidth, vh: window.innerHeight }
  }, spec.submitTexts)

  if (!submitRect) {
    return { status: 'needs_manual_verify', message: '未找到登录提交按钮，请人工处理' }
  }
  if (inputDriver?.clickRect && isRectInViewport(submitRect)) {
    await inputDriver.clickRect(submitRect)
  } else {
    await evalFn((submitTexts) => {
      const visible = (el) => {
        if (!el) return false
        const r = el.getBoundingClientRect()
        return r.width > 0 && r.height > 0
      }
      const btn = [...document.querySelectorAll('button,input[type="submit"],a')].find((el) => {
        if (!visible(el)) return false
        const t = (el.innerText || el.value || '').replace(/\s+/g, '')
        return submitTexts.some((x) => t === x.replace(/\s+/g, ''))
      })
      btn?.click()
      return Boolean(btn)
    }, spec.submitTexts)
  }

  // 3. Poll briefly for post-submit navigation (Alibaba SSO redirects can take >4.5s),
  //    immediately halting on auth error or any real CAPTCHA/slider/SMS/QR challenge.
  const pollMs = Number(options?.postSubmitTimeoutMs) || 12000
  const pollStepMs = Number(options?.postSubmitIntervalMs) || 1000
  const initialWaitMs = Number(options?.initialWaitMs) || 2500
  if (initialWaitMs > 0) await wait(initialWaitMs)

  const deadline = Date.now() + Math.max(0, pollMs - initialWaitMs)
  let post = null
  while (true) {
    if (platform === 'douyin' && targetShopName) {
      try {
        const picked = await selectDouyinShop(evalFn, targetShopName, { inputDriver })
        if (picked.status !== 'not_picker') return picked
      } catch {}
    }

    try {
      post = await evalFn(() => ({
        url: location.href,
        text: (document.body?.innerText || '').slice(0, 1500),
        hasPwdInput: [...document.querySelectorAll('input[type="password"]')].some((el) => {
          const r = el.getBoundingClientRect()
          return r.width > 0 && r.height > 0
        }),
        hasVerifyIframe: [...document.querySelectorAll('iframe')].some((f) => {
          const r = f.getBoundingClientRect()
          return r.width > 0 && r.height > 0 && /verifycenter|captcha|baxia|punish|sec\.taobao/i.test(String(f.src || ''))
        }),
      }))
    } catch {
      // Transient execution-context-destroyed while top frame is navigating off login
      if (Date.now() < deadline) {
        await wait(pollStepMs)
        continue
      }
      return { status: 'needs_manual_verify', message: '提交登录后页面跳转异常，请人工在 Bit 窗口确认' }
    }

    const postUrl = String(post?.url || '')
    const postText = String(post?.text || '')
    const stillHasPwdInput = Boolean(post?.hasPwdInput)

    if (AUTH_ERROR_RE.test(postText)) {
      return { status: 'auth_failed', message: '账号或密码错误，已暂停自动重试，请在控制台核对密码' }
    }
    if (
      post?.hasVerifyIframe ||
      POST_CAPTCHA_OR_2FA_RE.test(postText) ||
      (/扫码登录/i.test(postText) && !stillHasPwdInput) ||
      /captcha|verify|punish/i.test(postUrl)
    ) {
      return { status: 'needs_manual_verify', message: '提交登录后触发滑块/短信/扫码验证，请在 Bit 窗口人工完成' }
    }
    if (postUrl && !/login|passport|havanalogin/i.test(postUrl)) {
      return { status: 'ok', message: '自动重登成功' }
    }
    if (Date.now() >= deadline) {
      return { status: 'needs_manual_verify', message: '提交后仍停留在登录页，请人工在 Bit 窗口确认' }
    }
    await wait(pollStepMs)
  }
}
