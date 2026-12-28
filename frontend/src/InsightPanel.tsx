import { useContext, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  Activity,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  RefreshCw,
  Sparkles,
} from 'lucide-react'
import { effectiveAppRole, readCsrfToken, redirectToLogin, useAuth } from './auth'
import { cash, fmt, type View } from './model'
import { PageContext } from './routes'
import { useDash } from './ui'

export type InsightModule = 'stores' | 'products' | 'ads' | 'refunds' | 'reputation' | 'tasks'

export const INSIGHT_MODULE_BY_PATH: Record<string, InsightModule> = {
  '/stores': 'stores',
  '/products': 'products',
  '/ads': 'ads',
  '/refunds': 'refunds',
  '/reputation': 'reputation',
  '/tasks': 'tasks',
}

type InsightTone = 'negative' | 'warning' | 'positive' | 'neutral'

interface InsightTarget {
  type: string
  key?: string | number
  tab?: number
  url?: string
}

interface InsightCard {
  card_id?: string
  kind: InsightTone
  title: string
  metric: string
  detail: string
  target: InsightTarget | null
}

interface InsightBreakdownItem {
  label: string
  count: number
  amount?: number | null
  tone: InsightTone
}

interface InsightChatSignal {
  theme: string
  count: number
  shops?: string[]
  chats_url: string
}

interface InsightAction {
  action_id?: string
  priority: 'P0' | 'P1' | 'P2'
  text: string
  target: InsightTarget | null
}

interface InsightAiBlock {
  status: 'ready' | 'generating' | 'unavailable'
  configured?: boolean
  model: string
  updated_at: string
  verdict: string
  findings: InsightCard[]
  priorities: InsightAction[]
}

interface InsightResponse {
  module: InsightModule
  day: string
  mode: string
  scope_label: string
  headline: string
  cards: InsightCard[]
  breakdown: {
    title: string
    items: InsightBreakdownItem[]
    stop_loss_saving?: number
  }
  chat_signals: InsightChatSignal[]
  actions: InsightAction[]
  ai: InsightAiBlock
}

const COLLAPSE_KEY = 'shop-monitor.insight.collapsed'
const POLL_INTERVAL_MS = 2500
const MAX_POLLS = 6

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSE_KEY) === '1'
  } catch {
    return false
  }
}

function saveCollapsed(value: boolean) {
  try {
    localStorage.setItem(COLLAPSE_KEY, value ? '1' : '0')
  } catch {
    /* Ignore storage errors in restricted browsing contexts. */
  }
}

function formatBreakdownAmount(module: InsightModule, item: InsightBreakdownItem): string {
  if (item.amount == null || item.amount <= 0) return ''
  if (module === 'products' && item.label.includes('漏水')) {
    return `${fmt(item.amount, 0)} UV`
  }
  return cash(item.amount)
}

export default function InsightPanel({
  module,
  open,
}: {
  module: InsightModule
  open: (v?: View) => void
}) {
  const { r } = useDash()
  const pageCtx = useContext(PageContext)
  const { user } = useAuth()
  const navigate = useNavigate()

  const platform = pageCtx?.params.get('platform') || ''
  const team = r.mode === 'demo' ? pageCtx?.params.get('team') || '' : ''
  const queryKey = `${r.mode}|${r.day}|${module}|${platform}|${team}`

  const [collapsed, setCollapsed] = useState<boolean>(readCollapsed)
  const [entry, setEntry] = useState<{ key: string; data: InsightResponse } | null>(null)
  const [error, setError] = useState('')
  const [pollStopped, setPollStopped] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [refreshHint, setRefreshHint] = useState('')

  const activeKeyRef = useRef(queryKey)
  const pollTimerRef = useRef<number | undefined>(undefined)
  const refreshCtrlRef = useRef<AbortController | null>(null)

  activeKeyRef.current = queryKey
  const data = entry?.key === queryKey ? entry.data : null

  useEffect(() => {
    let cancelled = false
    let activeCtrl: AbortController | null = null
    let polls = 0

    const clearTimer = () => {
      if (pollTimerRef.current !== undefined) {
        window.clearTimeout(pollTimerRef.current)
        pollTimerRef.current = undefined
      }
    }

    // Abort any refresh request tied to the previous module/day/filter.
    refreshCtrlRef.current?.abort()
    refreshCtrlRef.current = null
    setRefreshing(false)
    setRefreshHint('')
    setPollStopped(false)
    setError('')

    const fetchInsights = async () => {
      activeCtrl?.abort()
      const ctrl = new AbortController()
      activeCtrl = ctrl
      const qs = new URLSearchParams({ module })
      if (platform) qs.set('platform', platform)
      if (team) qs.set('team', team)
      const url = `/api/${encodeURIComponent(r.mode)}/${encodeURIComponent(r.day)}/insights?${qs}`
      try {
        const res = await fetch(url, { signal: ctrl.signal })
        if (cancelled || ctrl.signal.aborted) return
        if (res.status === 401) {
          redirectToLogin()
          return
        }
        if (!res.ok) {
          const errBody = await res.json().catch(() => null)
          throw new Error(errBody?.detail || `HTTP ${res.status}`)
        }
        const payload: InsightResponse = await res.json()
        if (cancelled || ctrl.signal.aborted) return
        setEntry({ key: queryKey, data: payload })
        setError('')
        if (payload.ai.status === 'generating') {
          if (polls < MAX_POLLS) {
            polls += 1
            setPollStopped(false)
            clearTimer()
            pollTimerRef.current = window.setTimeout(() => {
              if (!cancelled) void fetchInsights()
            }, POLL_INTERVAL_MS)
          } else {
            setPollStopped(true)
          }
        } else {
          setPollStopped(false)
        }
      } catch (e: unknown) {
        if (cancelled || ctrl.signal.aborted) return
        if (e instanceof Error && e.name === 'AbortError') return
        setPollStopped(true)
        setError(e instanceof Error ? e.message : '加载研判失败')
      }
    }

    void fetchInsights()

    return () => {
      cancelled = true
      clearTimer()
      activeCtrl?.abort()
      refreshCtrlRef.current?.abort()
      refreshCtrlRef.current = null
    }
  }, [queryKey, r.mode, r.day, module, platform, team])

  const toggleCollapsed = () => {
    setCollapsed((prev) => {
      const next = !prev
      saveCollapsed(next)
      return next
    })
  }

  const goTarget = (target: InsightTarget | null | undefined) => {
    if (!target) return
    if (target.type === 'chats') {
      if (target.url && target.url.startsWith('/chats')) navigate(target.url)
      return
    }
    open({ type: target.type, key: target.key, tab: target.tab })
  }

  const isViewer = user != null && effectiveAppRole(user, 'shop_monitor') === 'viewer'
  const canRefresh =
    data != null &&
    r.mode === 'real' &&
    (data.ai.configured ?? data.ai.status !== 'unavailable') &&
    !isViewer

  const handleRefresh = async () => {
    if (!canRefresh || refreshing) return
    if (pollTimerRef.current !== undefined) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = undefined
    }
    refreshCtrlRef.current?.abort()
    const ctrl = new AbortController()
    refreshCtrlRef.current = ctrl
    const reqKey = queryKey
    setRefreshing(true)
    setRefreshHint('')
    try {
      const csrf = readCsrfToken('shop_monitor')
      const headers: Record<string, string> = { 'Content-Type': 'application/json' }
      if (csrf) headers['X-CSRFToken'] = csrf
      const res = await fetch(
        `/api/${encodeURIComponent(r.mode)}/${encodeURIComponent(r.day)}/insights/refresh`,
        {
          method: 'POST',
          headers,
          signal: ctrl.signal,
          body: JSON.stringify({ module, platform, team }),
        },
      )
      if (ctrl.signal.aborted || activeKeyRef.current !== reqKey) return
      if (res.status === 401) {
        redirectToLogin()
        return
      }
      if (!res.ok) {
        const errBody = await res.json().catch(() => null)
        throw new Error(errBody?.detail || `刷新失败 (${res.status})`)
      }
      const payload: InsightResponse = await res.json()
      if (ctrl.signal.aborted || activeKeyRef.current !== reqKey) return
      setEntry({ key: reqKey, data: payload })
      setPollStopped(payload.ai.status === 'generating')
    } catch (e: unknown) {
      if (ctrl.signal.aborted || activeKeyRef.current !== reqKey) return
      if (e instanceof Error && e.name === 'AbortError') return
      setRefreshHint(e instanceof Error ? e.message : '刷新失败')
    } finally {
      if (activeKeyRef.current === reqKey && refreshCtrlRef.current === ctrl) {
        refreshCtrlRef.current = null
        setRefreshing(false)
      }
    }
  }

  if (error && !data) {
    return (
      <section className="insightPanel isError" data-module={module} aria-label="经营研判">
        <div className="insightHead">
          <span className="insightBadge tone-neutral">
            <Activity size={12} />
            实时归因
          </span>
          <span className="insightHeadline mutedText">研判摘要暂不可用（{error}）</span>
        </div>
      </section>
    )
  }

  if (!data) {
    return (
      <section
        className={'insightPanel isLoading' + (collapsed ? ' isCollapsed' : '')}
        data-module={module}
        data-ai-status="loading"
        aria-label="经营研判"
      >
        <div className="insightHead">
          <span className="insightBadge tone-neutral">
            <Activity size={12} />
            实时归因
          </span>
          <span className="insightSkeleton" aria-hidden="true" />
          <div className="insightTools">
            <button
              type="button"
              className="insightToolBtn insightToggle"
              aria-expanded={!collapsed}
              onClick={toggleCollapsed}
            >
              {collapsed ? <ChevronDown size={13} /> : <ChevronUp size={13} />}
              {collapsed ? '展开' : '收起'}
            </button>
          </div>
        </div>
      </section>
    )
  }

  const aiStatus = data.ai.status
  const aiReady = aiStatus === 'ready'
  const isGenerating = aiStatus === 'generating' && !pollStopped
  const genTimedOut = aiStatus === 'generating' && pollStopped
  const headline = (aiReady && data.ai.verdict) || data.headline
  const cards = (aiReady && data.ai.findings.length > 0 ? data.ai.findings : data.cards).slice(0, 3)
  const actions = (
    aiReady && data.ai.priorities.length > 0 ? data.ai.priorities : data.actions
  ).slice(0, 3)
  const breakdownItems = data.breakdown?.items || []
  const breakdownTotal = breakdownItems.reduce((sum, item) => sum + Math.max(0, item.count), 0)
  const stopLossSaving = data.breakdown?.stop_loss_saving ?? 0
  const signals = (data.chat_signals || [])
    .filter((sig) => typeof sig.chats_url === 'string' && sig.chats_url.startsWith('/chats'))
    .slice(0, 3)

  const badgeTitle =
    aiReady && (data.ai.model || data.ai.updated_at)
      ? [data.ai.model, data.ai.updated_at ? data.ai.updated_at.slice(0, 16).replace('T', ' ') : '']
          .filter(Boolean)
          .join(' · ')
      : undefined

  return (
    <section
      className={'insightPanel' + (collapsed ? ' isCollapsed' : '')}
      data-module={module}
      data-ai-status={aiStatus}
      aria-label="经营研判"
    >
      <div className="insightHead">
        <span
          className={
            'insightBadge ' +
            (aiReady ? 'tone-ready' : isGenerating ? 'tone-generating' : 'tone-neutral')
          }
          title={badgeTitle}
        >
          {aiReady ? (
            <>
              <Sparkles size={12} />
              AI 经营研判
            </>
          ) : isGenerating ? (
            <>
              <span className="insightPulse" aria-hidden="true" />
              AI 研判中…
            </>
          ) : genTimedOut ? (
            <>
              <Activity size={12} />
              AI 超时·可重试
            </>
          ) : (
            <>
              <Activity size={12} />
              实时归因
            </>
          )}
        </span>
        <p className="insightHeadline" title={headline}>
          {headline}
        </p>
        <div className="insightTools">
          {signals.length > 0 && (
            <div className="insightSignals" aria-label="关联客服痛点">
              {signals.map((sig) => (
                <button
                  key={sig.theme}
                  type="button"
                  className="insightPill"
                  title={
                    sig.shops?.length
                      ? `${sig.theme}（${sig.count} 通）：${sig.shops.join('、')}`
                      : `${sig.theme}（${sig.count} 通）`
                  }
                  onClick={() => {
                    if (sig.chats_url.startsWith('/chats')) navigate(sig.chats_url)
                  }}
                >
                  <span>{sig.theme}</span>
                  <b>{sig.count}</b>
                </button>
              ))}
            </div>
          )}
          {refreshHint && (
            <span className="insightRefreshHint" title={refreshHint}>
              {refreshHint}
            </span>
          )}
          {canRefresh && (
            <button
              type="button"
              className="insightToolBtn"
              disabled={refreshing || isGenerating}
              onClick={handleRefresh}
            >
              <RefreshCw size={12} className={refreshing ? 'insightSpin' : ''} />
              {refreshing ? '研判中' : '重新研判'}
            </button>
          )}
          <button
            type="button"
            className="insightToolBtn insightToggle"
            aria-expanded={!collapsed}
            onClick={toggleCollapsed}
          >
            {collapsed ? <ChevronDown size={13} /> : <ChevronUp size={13} />}
            {collapsed ? '展开' : '收起'}
          </button>
        </div>
      </div>

      {!collapsed && (
        <div className="insightBody">
          <div className="insightFindings">
            {cards.map((card, i) => {
              const clickable = card.target != null
              const inner = (
                <>
                  <div className="insightCardTop">
                    <span className={'insightDot tone-' + card.kind} aria-hidden="true" />
                    <strong className="insightCardTitle" title={card.title}>
                      {card.title}
                    </strong>
                    {card.metric && (
                      <span className={'insightMetric tone-' + card.kind}>{card.metric}</span>
                    )}
                    {clickable && <ChevronRight size={12} className="insightCardArrow" />}
                  </div>
                  <p className="insightCardDetail" title={card.detail}>
                    {card.detail}
                  </p>
                </>
              )
              return clickable ? (
                <button
                  key={card.card_id || `${card.title}-${i}`}
                  type="button"
                  className={'insightCard isClickable kind-' + card.kind}
                  onClick={() => goTarget(card.target)}
                >
                  {inner}
                </button>
              ) : (
                <div
                  key={card.card_id || `${card.title}-${i}`}
                  className={'insightCard kind-' + card.kind}
                >
                  {inner}
                </div>
              )
            })}
          </div>

          <div className="insightSide">
            <div className="insightActions">
              {actions.map((act, i) => {
                const clickable = act.target != null
                const prioCls = act.priority.toLowerCase()
                const inner = (
                  <>
                    <span className={'insightPrio ' + prioCls}>{act.priority}</span>
                    <span className="insightActionText" title={act.text}>
                      {act.text}
                    </span>
                    {clickable && <ChevronRight size={12} className="insightActionArrow" />}
                  </>
                )
                return clickable ? (
                  <button
                    key={act.action_id || `${act.priority}-${i}`}
                    type="button"
                    className="insightActionRow isClickable"
                    onClick={() => goTarget(act.target)}
                  >
                    {inner}
                  </button>
                ) : (
                  <div
                    key={act.action_id || `${act.priority}-${i}`}
                    className="insightActionRow"
                  >
                    {inner}
                  </div>
                )
              })}
            </div>

            {breakdownItems.length > 0 && (
              <div className="insightBreakdown" aria-label={data.breakdown.title}>
                {breakdownTotal > 0 && (
                  <div className="insightBarTrack" aria-hidden="true">
                    {breakdownItems
                      .filter((it) => it.count > 0)
                      .map((it) => (
                        <i
                          key={it.label}
                          className={'seg-' + it.tone}
                          style={{ width: `${(100 * it.count) / breakdownTotal}%` }}
                        />
                      ))}
                  </div>
                )}
                <div className="insightBarLegend">
                  {breakdownItems.map((it) => {
                    const extra = formatBreakdownAmount(module, it)
                    return (
                      <span
                        key={it.label}
                        className="insightLegItem"
                        title={extra ? `${it.label}：${it.count}（${extra}）` : `${it.label}：${it.count}`}
                      >
                        <i className={'insightDot tone-' + it.tone} aria-hidden="true" />
                        {it.label} <b>{it.count}</b>
                      </span>
                    )
                  })}
                  {stopLossSaving > 0 && (
                    <span className="insightSavingTag">可止损 {cash(stopLossSaving)}</span>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
