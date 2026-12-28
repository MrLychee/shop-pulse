/**
 * Pinduoduo (mms.pinduoduo.com/mms-chat/search) chat collector.
 * Ported from cs-qc-workbench@e658146f backend/app/pdd_downloader.py.
 */

import { pathToFileURL } from 'node:url'
import {
  EXIT_AUTH_FAILED,
  EXIT_BIT_UNAVAILABLE,
  EXIT_MANUAL_LOGIN,
  EXIT_MANUAL_VERIFY,
  EXIT_OK,
  appendUniqueMessages,
  attemptPlaywrightLogin,
  closeBitProfileIfOwned,
  extractImageUrls,
  loadChromium,
  loadManifest,
  looksLikeCaptcha,
  looksLikeLogin,
  openBitProfile,
  readAdapterEnv,
  readExistingMessageKeys,
  readStdinCredentials,
  saveManifest,
  sleepJitter,
  stableMsgId,
  toChinaIso,
  writeSummary,
} from '../common.mjs'

const HOME_URL = 'https://mms.pinduoduo.com/mms-chat/search?msfrom=mms_sidenav'
const CONVERSATION_PATH = '/latitude/search/message/getMessagesUsers'
const MESSAGE_PATH = '/latitude/search/message/getMessages'

function pick(obj, ...keys) {
  for (const k of keys) {
    if (obj && obj[k] !== undefined && obj[k] !== null && obj[k] !== '') return obj[k]
  }
  return ''
}

export function normalizePddMessage(message, conversation, userInfo, shopName) {
  const convId = String(pick(conversation, 'convId', 'conversationId', 'uid', 'id')).trim()
  const rawContent = String(pick(message, 'content', 'msgContent', 'text', 'body')).trim()
  const msgType = String(pick(message, 'type', 'contentType', 'msgType'))
  let content = rawContent
  if (msgType === '41' && content && !content.startsWith('[')) content = `[系统] ${content}`

  let rawRole = 'unknown'
  if (msgType === '41') rawRole = 'system'
  else if (message?.direction === false) rawRole = 'buyer'
  else if (message?.direction === true) rawRole = 'agent'

  const buyerNick = String(pick(userInfo, 'nickname', 'nick', 'userNick') || pick(conversation, 'nickname', 'nick', 'userNick') || '').trim()
  const buyerKey = String(pick(userInfo, 'uid', 'userId') || pick(conversation, 'uid', 'userId', 'buyerId') || '').trim()
  const agentNick = String(pick(message, 'csname', 'senderName', 'senderNick', 'fromName') || shopName || '').trim()
  const sender = rawRole === 'buyer' ? buyerNick : agentNick
  const { iso, ms } = toChinaIso(pick(message, 'ts', 'sendTime', 'msgTime', 'time', 'timestamp', 'createdAt'))
  const rawMsgId = String(pick(message, 'msgId', 'messageId', 'id', 'mid', 'uuid')).trim()
  const msgId = rawMsgId || stableMsgId(convId, ms, sender, content)
  const imgs = extractImageUrls(content)
  const contentType = rawRole === 'system' ? 'system' : imgs.length > 0 ? 'image' : 'text'

  return {
    conversation_id: convId,
    buyer_key: buyerKey,
    buyer_nick: buyerNick,
    agent_nick: rawRole === 'agent' ? agentNick : '',
    msg_id: msgId,
    send_time: iso,
    send_ts_ms: ms,
    sender,
    raw_role: rawRole,
    content_type: contentType,
    content,
    display_text: contentType === 'image' ? '[图片]' : content,
    image_urls: imgs,
    raw_payload: {
      type: msgType,
      direction: message?.direction ?? null,
      quick_reply: pick(message, 'quickReply', 'quick_reply', 'isQuickReply'),
    },
  }
}

async function dismissOverlay(page) {
  for (const label of ['知道了', '我知道了', '跳过', '关闭']) {
    const btn = page.getByRole('button', { name: label }).first()
    if (await btn.isVisible({ timeout: 300 }).catch(() => false)) {
      await btn.click().catch(() => {})
    }
  }
  // Hide floating PDD order-alert toast that can sit directly over the date-range picker
  await page
    .evaluate(() => {
      for (const sel of ['#umd_kits_home_entry', '[class*="MsgList_"]', '[class*="MsgItem_"]']) {
        for (const el of document.querySelectorAll(sel)) {
          el.style.pointerEvents = 'none'
          el.style.display = 'none'
        }
      }
    })
    .catch(() => {})
}

async function selectDateOnPage(page, businessDay) {
  await dismissOverlay(page)
  const rangeInput = page.locator('input[placeholder*="开始时间"], input[class*="RPR_input_"]').first()
  if (await rangeInput.isVisible({ timeout: 2000 }).catch(() => false)) {
    const expected = `${businessDay} ~ ${businessDay}`
    const current = (await rangeInput.inputValue().catch(() => '')).trim()
    if (current === expected) return true

    const targetMonthLabel = `${Number(businessDay.slice(5, 7))}月`
    const dayNum = String(Number(businessDay.slice(-2)))

    // Ensure the Beast RangePicker dropdown is open
    if ((await page.locator('td[class*="RPR_tdDay_"]').count()) === 0) {
      await rangeInput.click({ force: true })
      await sleepJitter(350, 550)
    }

    // Pick the exact cell inside the target month panel (excludes out-of-month & disabled cells)
    // and fall back to prev-month navigation if target month is not currently rendered.
    let picked = false
    for (let attempt = 0; attempt < 4; attempt += 1) {
      const targetIdx = await page.evaluate(
        ({ monthLabel, dayStr }) => {
          const allTds = Array.from(document.querySelectorAll('td[class*="RPR_tdDay_"]'))
          if (!allTds.length) return -1
          // Locate each calendar table and pair it with its month header text
          const tables = Array.from(document.querySelectorAll('table')).filter((t) =>
            t.querySelector('td[class*="RPR_tdDay_"]'),
          )
          for (const tbl of tables) {
            let panel = tbl.parentElement
            let matchedMonth = false
            for (let up = 0; up < 4 && panel; up += 1) {
              const hdrText = (panel.innerText || '').slice(0, 80)
              if (hdrText.includes(monthLabel)) {
                matchedMonth = true
                break
              }
              panel = panel.parentElement
            }
            if (!matchedMonth && tables.length > 1) continue
            const cell = Array.from(tbl.querySelectorAll('td[class*="RPR_tdDay_"]')).find((td) => {
              const cls = String(td.className || '')
              if (/RPR_disabled_|RPR_outOfMonth_/.test(cls)) return false
              return (td.innerText || '').trim() === dayStr
            })
            if (cell) return allTds.indexOf(cell)
          }
          return -1
        },
        { monthLabel: targetMonthLabel, dayStr: dayNum },
      )

      if (targetIdx >= 0) {
        const target = page.locator('td[class*="RPR_tdDay_"]').nth(targetIdx)
        await target.click()
        await sleepJitter(240, 420)
        await target.click()
        await sleepJitter(300, 500)
        picked = true
        break
      }

      // Click previous-month icon inside the picker popover if target month is earlier
      const prevBtn = page
        .locator('[class*="PP_dropdown_"] [data-testid="beast-core-icon-left"], [class*="RPR_"] [class*="prev"], [class*="PP_dropdown_"] i[class*="left"]')
        .first()
      if (await prevBtn.isVisible({ timeout: 500 }).catch(() => false)) {
        await prevBtn.click().catch(() => {})
        await sleepJitter(300, 500)
      } else {
        break
      }
    }

    if (!picked) return false

    // PDD Beast RangePicker REQUIRES clicking its primary "确认" button; otherwise
    // clicking "查询" outside the dropdown cancels the selection and reverts to the 7-day default!
    const confirmBtn = page
      .locator('[class*="PP_dropdown_"] button, [class*="PT_dropdown_"] button')
      .filter({ hasText: /^\s*(确认|确定)\s*$/ })
      .first()
    if (await confirmBtn.isVisible({ timeout: 1500 }).catch(() => false)) {
      await confirmBtn.click()
      await sleepJitter(350, 550)
    }

    const after = (await rangeInput.inputValue().catch(() => '')).trim()
    return after === expected
  }

  const inputs = page.locator('input[placeholder*="开始日期"], input[placeholder*="日期"], .ant-picker-input input, .beast-datepicker-input')
  const count = await inputs.count()
  if (count >= 1) {
    for (const idx of [0, 1]) {
      if (idx >= count) break
      const input = inputs.nth(idx)
      if (!(await input.isVisible({ timeout: 1000 }).catch(() => false))) continue
      await input.click().catch(() => {})
      await input.fill(businessDay).catch(() => {})
      await input.press('Enter').catch(() => {})
      await sleepJitter(250, 450)
    }
  }
  const rangeText = await page.evaluate(() => {
    const vals = Array.from(document.querySelectorAll('input')).map((el) => el.value || '').filter(Boolean)
    return vals.join(' ')
  })
  return rangeText.includes(businessDay)
}

async function readPddTotalPages(page) {
  return await page
    .evaluate(() => {
      const pager = document.querySelector('li[class*="PGT_simplePager_"]')
      const title = pager?.getAttribute('title') || ''
      const m1 = title.match(/\d+\s*\/\s*(\d+)/)
      if (m1) return Number(m1[1]) || 1
      const txt = (pager?.innerText || '').trim()
      const m2 = txt.match(/[\/／]\s*(\d+)/)
      return m2 ? Number(m2[1]) || 1 : 1
    })
    .catch(() => 1)
}

async function main() {
  const { businessDay, outputDir, shopConfig, batchSize } = readAdapterEnv()
  const manifest = loadManifest(outputDir, {
    shopKey: shopConfig.shop_key,
    platform: 'pdd',
    businessDay,
  })
  const seenKeys = readExistingMessageKeys(outputDir)
  manifest.message_count = seenKeys.size
  const completedSet = new Set(manifest.completed_cids)

  const credentials = readStdinCredentials()
  let browser
  let profile
  try {
    profile = await openBitProfile({
      bitApiUrl: shopConfig.bit_api_url,
      bitSeq: shopConfig.bit_seq,
      bitName: shopConfig.bit_name,
      autoOpen: shopConfig.auto_open_window !== false,
    })
    const chromium = loadChromium()
    browser = await chromium.connectOverCDP(`http://127.0.0.1:${profile.port}`)
    const context = browser.contexts()[0]
    if (!context) throw Object.assign(new Error('未找到拼多多浏览器上下文'), { code: EXIT_MANUAL_LOGIN })

    let page = context.pages().find((p) => p.url().includes('mms.pinduoduo.com'))
    if (!page) {
      page = await context.newPage()
      await page.goto(HOME_URL, { waitUntil: 'domcontentloaded', timeout: 30000 })
    } else if (!page.url().includes('mms-chat/search')) {
      await page.goto(HOME_URL, { waitUntil: 'domcontentloaded', timeout: 30000 })
    } else {
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 }).catch(() => {})
    }
    await sleepJitter(1400, 2000)

    if (looksLikeLogin(page.url()) && !page.url().includes('mms-chat')) {
      // First try navigating once again in case cookies are still valid
      await page.goto(HOME_URL, { waitUntil: 'domcontentloaded', timeout: 30000 }).catch(() => {})
      await sleepJitter(1400, 2000)
    }
    if (looksLikeLogin(page.url()) && !page.url().includes('mms-chat')) {
      await attemptPlaywrightLogin(page, 'pdd', credentials, { targetUrl: HOME_URL })
    }
    if (looksLikeLogin(page.url()) && !page.url().includes('mms-chat')) {
      throw Object.assign(new Error('拼多多自动重登后仍停留在登录页，请人工处理'), { code: EXIT_MANUAL_VERIFY })
    }
    const bodyText = await page.evaluate(() => document.body?.innerText?.slice(0, 1200) || '').catch(() => '')
    if (looksLikeCaptcha(bodyText)) {
      throw Object.assign(new Error('拼多多页面检测到安全验证/弹窗，请人工处理'), { code: EXIT_MANUAL_VERIFY })
    }

    await dismissOverlay(page)
    await page.getByRole('button', { name: '查询' }).waitFor({ timeout: 15000 })

    const dateOk = await selectDateOnPage(page, businessDay)
    if (!dateOk) {
      // Proceed only if the user already has the date selected or report clear reason
      throw new Error(`拼多多页面未能切换到日期 ${businessDay}，请确认该日期在平台保留期内`)
    }

    const [firstListRes] = await Promise.all([
      page.waitForResponse((res) => res.url().includes(CONVERSATION_PATH), { timeout: 30000 }),
      page.getByRole('button', { name: '查询' }).click(),
    ])
    let listPayload = await firstListRes.json().catch(() => ({}))
    let listResult = listPayload?.result || listPayload?.data || listPayload || {}
    let conversations = Array.isArray(listResult.convUsers) ? listResult.convUsers : []

    if (conversations.length === 0) {
      manifest.source_conversation_count = 0
      manifest.status = 'empty_unverified'
      manifest.incomplete_reason = '拼多多查询返回零会话，建议人工核对日期与登录态'
      saveManifest(outputDir, manifest)
      writeSummary(outputDir, { status: manifest.status, message: manifest.incomplete_reason })
      process.exitCode = EXIT_OK
      return
    }

    await sleepJitter(300, 500)
    const totalPages = Math.min(40, Math.max(1, await readPddTotalPages(page)))
    const pageSize = conversations.length || 25
    const seenConvIds = new Set()
    let processedInBatch = 0
    let addedMessages = 0
    let hasMorePending = false
    let pageIdx = 1

    while (pageIdx <= totalPages) {
      const rows = page.locator('div.user-item')
      for (let i = 0; i < conversations.length; i += 1) {
        const conv = conversations[i]
        const convId = String(pick(conv, 'convId', 'conversationId', 'uid', 'id')).trim()
        if (!convId) continue
        seenConvIds.add(convId)
        if (completedSet.has(convId)) continue
        if (processedInBatch >= batchSize) {
          hasMorePending = true
          break
        }

        if (i >= (await rows.count())) {
          throw new Error('拼多多页面会话列表行数与接口结果不一致，请刷新重试')
        }

        const [msgRes] = await Promise.all([
          page.waitForResponse((res) => res.url().includes(MESSAGE_PATH), { timeout: 30000 }),
          rows.nth(i).click(),
        ])
        const msgPayload = await msgRes.json().catch(() => ({}))
        const msgResult = msgPayload?.result || msgPayload?.data || msgPayload || {}
        const contentList = Array.isArray(msgResult.contentList) ? msgResult.contentList : []
        const userInfo = msgResult.userInfo && typeof msgResult.userInfo === 'object' ? msgResult.userInfo : {}

        const normalized = contentList
          .filter((m) => m && typeof m === 'object')
          .map((m) => normalizePddMessage(m, conv, userInfo, shopConfig.name))
          .filter((m) => m.conversation_id && m.msg_id && m.content)

        addedMessages += appendUniqueMessages(outputDir, normalized, seenKeys)
        completedSet.add(convId)
        processedInBatch += 1

        manifest.completed_cids = Array.from(completedSet)
        manifest.message_count = seenKeys.size
        saveManifest(outputDir, manifest)

        if (processedInBatch < batchSize && i < conversations.length - 1) {
          await sleepJitter(1800, 3200)
        }
      }

      if (hasMorePending) break

      // Advance to the next page when Beast pagination next button is enabled
      const nextBtn = page
        .locator('li[data-testid="beast-core-pagination-next"]:not([class*="PGT_disabled_"])')
        .first()
      if (pageIdx >= totalPages || !(await nextBtn.isVisible({ timeout: 800 }).catch(() => false))) {
        break
      }

      await sleepJitter(1400, 2400)
      const [nextListRes] = await Promise.all([
        page.waitForResponse((res) => res.url().includes(CONVERSATION_PATH), { timeout: 30000 }),
        nextBtn.click(),
      ])
      listPayload = await nextListRes.json().catch(() => ({}))
      listResult = listPayload?.result || listPayload?.data || listPayload || {}
      conversations = Array.isArray(listResult.convUsers) ? listResult.convUsers : []
      if (conversations.length === 0) break
      pageIdx += 1
      await sleepJitter(350, 600)
    }

    const totalCount = hasMorePending
      ? Math.max(seenConvIds.size, Math.max(completedSet.size, (totalPages - 1) * pageSize + 1))
      : Math.max(seenConvIds.size, completedSet.size)
    const remaining = hasMorePending ? Math.max(1, totalCount - completedSet.size) : 0
    manifest.source_conversation_count = totalCount
    manifest.status = hasMorePending ? 'partial' : 'completed'
    manifest.incomplete_reason = hasMorePending ? `分批采集中，剩余约 ${remaining} 通待下轮续采` : ''
    saveManifest(outputDir, manifest)
    writeSummary(outputDir, {
      status: manifest.status,
      source_conversation_count: totalCount,
      completed_conversations: completedSet.size,
      remaining_conversations: remaining,
      message_count: seenKeys.size,
      added_messages: addedMessages,
      message: manifest.incomplete_reason || `拼多多采集完成：${completedSet.size} 通 / ${seenKeys.size} 条消息`,
    })
    process.exitCode = EXIT_OK
  } catch (err) {
    const code = Number(err?.code) || 1
    const msg = String(err?.message || err)
    manifest.status =
      code === EXIT_MANUAL_VERIFY || code === EXIT_MANUAL_LOGIN || code === EXIT_AUTH_FAILED
        ? 'awaiting_verification'
        : 'error'
    manifest.incomplete_reason = msg
    manifest.completed_cids = Array.from(completedSet)
    manifest.message_count = seenKeys.size
    saveManifest(outputDir, manifest)
    writeSummary(outputDir, { status: manifest.status, message: msg })
    console.error(msg)
    process.exitCode = [EXIT_MANUAL_VERIFY, EXIT_AUTH_FAILED, EXIT_BIT_UNAVAILABLE, EXIT_MANUAL_LOGIN].includes(code)
      ? code
      : 1
  } finally {
    await browser?.close().catch(() => {})
    await closeBitProfileIfOwned({ bitApiUrl: shopConfig.bit_api_url, profile })
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main()
}
