import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { ArrowUpRight } from 'lucide-react'
import { Bar } from './Charts'
import { useDash, Tile, Link, Logo, Seg, refLabels, Change } from './ui'
import { useAuth } from './auth'
import {
  key,
  ads,
  pct,
  cash,
  fmt,
  phases,
  ratio,
  delta,
  issuesFor,
  short,
  opportunities,
  streaks,
  highTraffic,
  families,
  platforms,
  metric,
  mfmt,
  reasonList,
  total,
  items,
  shopOf,
} from './model'
import type { Report, Shop } from './model'
import { Metrics, Diagnostic, Trends, Stores } from './Highlights'
import { CompanyPnl, ChatQcSummaryTile, ShopQuadrant } from './BossPanels'

export interface ShopRefundAnomaly {
  s: Shop
  refund: number
  sales: number
  rate: number
  prevRate: number | null
  jump: number | null
}
export function shopRefundAnomalies(r: Report): ShopRefundAnomaly[] {
  return r.shops
    .flatMap((s) => {
      const refundSeries = s.series?.退款 || []
      const salesSeries = s.series?.成交 || []
      const refund = refundSeries.at(-1) ?? s.refund
      const sales = salesSeries.at(-1) ?? s.sales
      if (sales == null || sales < 200 || refund == null) return []
      const rate = refund / sales
      const prevRefund = refundSeries.length >= 2 ? refundSeries.at(-2) : null
      const prevSales = salesSeries.length >= 2 ? salesSeries.at(-2) : null
      const prevRate =
        prevRefund != null && prevSales != null && prevSales > 0 ? prevRefund / prevSales : null
      const jump = prevRate != null ? rate - prevRate : null
      if (rate >= 0.25 || (jump != null && jump >= 0.05)) {
        return [{ s, refund, sales, rate, prevRate, jump }]
      }
      return []
    })
    .sort((a, b) => (b.jump ?? 0) - (a.jump ?? 0) || b.rate - a.rate)
}
export const priorRoi = (s: Shop): number | null =>
  s.roiPrior != null ? Number(s.roiPrior) : null

export const adSet = (r: Report, n: number) =>
  ads(r).filter((x) => {
    if (x.id === 'tmall-total-ad' || x.id === 'douyin-total-ad') return false
    return n === 2
      ? x.net === 0
      : n === 5
        ? Number(x.net) > 0 && Number(x.net) < Number(x.cost)
        : n === 6
          ? Number(x.purchases) > 0
          : true
  })
export const adStores = (r: Report, n: number) =>
  r.shops
    .filter((s) => {
      if (!(Number(s.ad) > 0 && s.results?.roi != null)) return false
      if (n === 3) {
        const prior = priorRoi(s)
        return prior != null && Number(s.results.roi) < prior
      }
      if (n === 4) return Number(s.ad) > Number(s.budget)
      return true
    })
    .sort((a, b) => Number(a.results?.roi) - Number(b.results?.roi))
function Ads() {
  const { r, go } = useDash(),
    [n, set] = useState(0),
    zero = adSet(r, 2),
    sum = total(zero.map((x) => x.cost))
  const prices = (
    n === 0 || n === 3
      ? adStores(r, n).map((s) => ({
          s,
          title: s.name,
          cost: s.ad,
          ratio: Number(s.results?.roi),
          prior: priorRoi(s),
          gid: '',
        }))
      : adSet(r, n).map((x) => ({
          s: x.s,
          title: short(x),
          cost: x.cost,
          ratio: ratio(x.net, x.cost),
          prior: null,
          gid: x.s.idx + '~' + x.id,
        }))
  ).slice(0, 3)
  const max = Math.max(1, ...prices.map((x) => Number(x.cost)))
  return (
    <Tile
      cls="adPanel"
      title="推广效率"
      tools={<Seg labels={['店铺', '商品', '无效', '下滑']} value={n} set={set} />}
      foot={['花费 / ROI', '花费 / 净 ROI', '花费 / 净 ROI', '花费 / ROI 变化'][n]}
      action={() => go('ads', undefined, n)}
    >
      <div className="noticeV">
        {sum ? (
          <>
            <b>{zero.length} 款</b>零净成交 · 花费 <b>{cash(sum)}</b>
          </>
        ) : (
          '暂无可核实的零净成交花费'
        )}
      </div>
      <div className="compactrows">
        {prices.map((x) => (
          <button
            key={x.gid || x.s.idx}
            className="adRank"
            onClick={() => (x.gid ? go('item', x.gid) : go('store', x.s.idx))}
          >
            <Logo name={x.s.p} />
            <span title={x.title}>{x.title}</span>
            <Bar color="#299d98" amount={(100 * Number(x.cost)) / max} />
            <b>{cash(x.cost)}</b>
            {n === 3 ? <Change value={delta(x.ratio, x.prior)} /> : <em>{fmt(x.ratio)}</em>}
          </button>
        ))}
        {!prices.length && <div className="emptyMsg">未取得对应明细</div>}
      </div>
    </Tile>
  )
}
export function refundProducts(r: Report, n: number) {
  return items(r)
    .filter((x) =>
      n === 3
        ? x.paidRefund != null &&
          x.value > 0 &&
          x.prevRate != null &&
          x.paidRefund / x.value - x.prevRate >= 0.08
        : Number(x.refund) > 0,
    )
    .sort((a, b) =>
      n === 3
        ? b.paidRefund! / b.value - b.prevRate! - (a.paidRefund! / a.value - a.prevRate!)
        : Number(b.refund) - Number(a.refund),
    )
}
function Returns() {
  const { r, go } = useDash(),
    hasReasons = reasonList(r).length > 0,
    [idx, setIdx] = useState(0),
    n = hasReasons ? idx : idx + 1,
    shops = r.shops.filter((x) => x.orderRefund != null)
  const labels = hasReasons ? refLabels : refLabels.slice(1)
  const rows =
    n === 0
      ? reasonList(r).map((x) => ({
          name: x.name,
          a: x.amount,
          id: x.i,
          fn: () => go('reason', x.i),
          rate: null,
        }))
      : n === 1
        ? r.shops
            .filter((x) => x.refund != null)
            .sort((a, b) => b.refund! - a.refund!)
            .map((x) => ({
              name: x.name,
              a: x.refund,
              id: x.idx,
              fn: () => go('store', x.idx),
              rate: null,
            }))
        : refundProducts(r, n).map((g) => ({
            name: short(g),
            a: g.refund,
            id: key(g),
            fn: () => go('item', key(g)),
            rate: n === 3 ? g.paidRefund! / g.value - g.prevRate! : null,
          }))
  const sum = total(rows.map((x) => x.a))
  return (
    <Tile
      cls="returnBox"
      title="退款分析"
      tools={<Seg labels={labels} value={idx} set={setIdx} />}
      foot={
        n === 3
          ? '支付日退款率上升 ≥ 8 个百分点'
          : '按退款日统计 · 金额及占比'
      }
      action={() => go('refund', undefined, n)}
    >
      <div className="callout">
        当日 <b>{cash(r.summary.refund)}</b> · {shops.length !== r.shops.length ? '已知 ' : ''}
        {fmt(total(shops.map((x) => x.orderRefund)), 0)} 单{' '}
        {shops.length !== r.shops.length ? '（' + shops.length + ' 店）' : ''}
      </div>
      <div className="returnRanks">
        {rows.slice(0, n ? 4 : 6).map((x) => (
          <button key={x.id} onClick={x.fn} className={'returnRank ' + (n ? 'returnStore' : '')}>
            <span title={x.name}>{x.name}</span>
            <Bar amount={(100 * Number(x.a)) / (rows[0].a || 1)} />
            <b>{cash(x.a)}</b>
            <em>{x.rate == null ? pct(ratio(x.a, sum)) : '+' + fmt(100 * x.rate, 1) + '点'}</em>
          </button>
        ))}
        {!rows.length && <div className="emptyMsg">暂无可核实明细</div>}
      </div>
    </Tile>
  )
}
export function MatrixTable({ n, full = false }: { n: number; full?: boolean }) {
  const { r, go } = useDash(),
    list = families(r),
    cols = platforms.map((p, j) => ({ p, j })).filter(({ p }) => r.shops.some((s) => s.p === p))
  if (!list.length) return <div className="emptyMsg">暂无跨平台同款映射</div>
  return (
    <table className="modelgrid">
      <thead>
        <tr>
          <th>公司款名</th>
          {cols.map((c) => (
            <th key={c.p}>{c.p}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {list.slice(0, full ? undefined : 4).map((g) => {
          const vals = cols.map((c) => metric(g.by[c.j], n)),
            best = vals.filter((x) => x != null).sort((a, b) => (n > 2 ? a - b : b - a))[0]
          return (
            <tr
              key={g.code}
              onClick={() => go('family', g.code)}
              tabIndex={0}
              onKeyDown={(e) => {
                if (e.key === 'Enter') go('family', g.code)
              }}
            >
              <td title={g.code}>
                {full ? g.code + ' ' : ''}
                {g.name}
              </td>
              {vals.map((v, i) => (
                <td
                  key={i}
                  className={v === best ? 'strongcell' : ''}
                  title={v == null ? '无匹配数据' : n ? mfmt(v, n) : cash(v)}
                >
                  {mfmt(v, n)}
                </td>
              ))}
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}
interface FundsOverviewLite {
  summary: {
    withdrawable: number
    frozen: number
    deposit: number
    covered_shops: number
    total_shops: number
  }
  stores: {
    shop_key: string
    shop_name: string
    platform: string
    withdrawable: number | null
    status: string
  }[]
}
interface WithdrawalsLite {
  summary: {
    total_records: number
    withdrawn_30d: number
    count_30d: number
  }
  items: {
    id: number
    shop_name: string
    platform: string
    requested_at: string
    amount: number
    status: string
    bank_account_masked: string
  }[]
}

function FundsTile({
  canViewFunds,
  overview,
  withdrawals,
}: {
  canViewFunds: boolean
  overview: FundsOverviewLite | null
  withdrawals: WithdrawalsLite | null
}) {
  const { r, go } = useDash()
  const navigate = useNavigate()
  const [n, set] = useState(0)

  // Non-admin or demo fallback: show top-selling real products instead of empty matrix
  if (!canViewFunds) {
    const top = items(r)
      .filter((g) => g.value > 0)
      .sort((a, b) => b.value - a.value)
      .slice(0, 4)
    const max = Math.max(1, ...top.map((g) => g.value))
    return (
      <Tile
        cls="adPanel"
        title="核心热销商品"
        foot="按昨日成交额排行"
        action={() => go('products', undefined, 3)}
        more="全部商品"
      >
        <div className="compactrows">
          {top.map((g) => (
            <button key={key(g)} className="adRank" onClick={() => go('item', key(g))}>
              <Logo name={g.s.p} />
              <span title={g.title}>{short(g)}</span>
              <Bar color="#008480" amount={(100 * g.value) / max} />
              <b>{cash(g.value)}</b>
              <em>{g.qty}件</em>
            </button>
          ))}
          {!top.length && <div className="emptyMsg">暂无商品成交明细</div>}
        </div>
      </Tile>
    )
  }

  const okStores = (overview?.stores ?? [])
    .filter((s) => s.status === 'ok' && s.withdrawable != null)
    .slice(0, 3)
  const maxBal = Math.max(1, ...okStores.map((s) => Number(s.withdrawable || 0)))
  const wdItems = (withdrawals?.items ?? []).slice(0, 3)
  const sum = overview?.summary
  const wdSum = withdrawals?.summary

  return (
    <Tile
      cls="adPanel"
      title="资金与提现"
      tools={<Seg labels={['余额', '提现']} value={n} set={set} />}
      foot={
        n === 0
          ? sum
            ? `冻结 ${cash(sum.frozen)} · 保证金 ${cash(sum.deposit)}`
            : '正在读取店铺资金'
          : wdSum
            ? `近30日已提现 ${cash(wdSum.withdrawn_30d)}（${wdSum.count_30d}笔）`
            : '近90日提现流水'
      }
      action={() => navigate('/funds')}
      more="资金管理"
    >
      <div className="noticeV">
        {sum && sum.covered_shops > 0 ? (
          <>
            可提现 <b>{cash(sum.withdrawable)}</b> · 已覆盖 <b>{sum.covered_shops}/{sum.total_shops}</b> 店
          </>
        ) : (
          '暂未采集资金快照'
        )}
      </div>
      <div className="compactrows">
        {n === 0 ? (
          okStores.length ? (
            okStores.map((s) => (
              <button key={s.shop_key} className="adRank" onClick={() => navigate('/funds')}>
                <Logo name={s.platform} />
                <span title={s.shop_name}>{s.shop_name}</span>
                <Bar color="#008480" amount={(100 * Number(s.withdrawable || 0)) / maxBal} />
                <b>{cash(s.withdrawable)}</b>
              </button>
            ))
          ) : (
            <div className="emptyMsg">暂无可提现余额快照</div>
          )
        ) : wdItems.length ? (
          wdItems.map((w) => (
            <button key={w.id} className="taskEntry" onClick={() => navigate('/funds')}>
              <Logo name={w.platform} />
              <span title={`${w.shop_name} · ${w.bank_account_masked}`}>
                {w.shop_name}
              </span>
              <em>{(w.requested_at || '').slice(5, 10)}</em>
              <b style={{ color: '#00736e', fontVariantNumeric: 'tabular-nums' }}>
                {cash(w.amount)}
              </b>
            </button>
          ))
        ) : (
          <div className="emptyMsg">暂无近期提现记录</div>
        )}
      </div>
    </Tile>
  )
}
function Work() {
  const { r, go } = useDash(),
    pending = issuesFor(r)
  return (
    <Tile
      cls="taskPanel"
      title="优先跟进"
      tools={<Link onClick={() => go('queue', 'all', -1)}>全部记录</Link>}
      foot="指派 · 处理 · 复查"
      action={() => go('queue')}
      more={'未关闭 ' + r.summary.open + ' 项'}
    >
      <div className="phaseRibbon">
        {phases.slice(0, 3).map((l, i) => (
          <button key={l} onClick={() => go('queue', 'all', i)}>
            {l} <b>{r.issues.filter((x) => x.phase === i).length}</b>
          </button>
        ))}
      </div>
      <div className="compactrows">
        {pending.map((x) => (
          <button key={x.id} className="taskEntry" onClick={() => go('issue', x.id)}>
            <Logo name={shopOf(r, x.shop).p} />
            <span title={x.label}>{x.label}</span>
            <em>{x.owner || '待指派'}</em>
            <b className={'priority ' + ['red', 'orange', 'green'][x.phase]}>{phases[x.phase]}</b>
          </button>
        ))}
        {!pending.length && <div className="emptyMsg">没有未关闭事项</div>}
      </div>
    </Tile>
  )
}
export default function Dashboard() {
  const { r, go } = useDash()
  const navigate = useNavigate()
  const { config: authConfig, user: authUser } = useAuth()
  const canViewFunds = r.mode === 'real' && (!authConfig?.auth_enabled || authUser?.role === 'admin')
  const [fundsOverview, setFundsOverview] = useState<FundsOverviewLite | null>(null)
  const [fundsWithdrawals, setFundsWithdrawals] = useState<WithdrawalsLite | null>(null)

  useEffect(() => {
    if (!canViewFunds) {
      setFundsOverview(null)
      setFundsWithdrawals(null)
      return
    }
    const c = new AbortController()
    Promise.all([
      fetch('/api/funds/overview', { credentials: 'same-origin', signal: c.signal }).then((res) =>
        res.ok ? res.json() : null,
      ),
      fetch('/api/funds/withdrawals?days=90&limit=10', {
        credentials: 'same-origin',
        signal: c.signal,
      }).then((res) => (res.ok ? res.json() : null)),
    ])
      .then(([ov, wd]: [FundsOverviewLite | null, WithdrawalsLite | null]) => {
        if (!c.signal.aborted) {
          setFundsOverview(ov)
          setFundsWithdrawals(wd)
        }
      })
      .catch(() => {})
    return () => c.abort()
  }, [canViewFunds, r.day])

  const wdCount = fundsWithdrawals?.summary?.total_records ?? 0
  const shortcuts: [string, string, () => void][] = [
    ...(canViewFunds
      ? ([
          [
            '提现流水',
            wdCount > 0 ? wdCount + ' 笔' : '资金管理',
            () => navigate('/funds'),
          ],
        ] as [string, string, () => void][])
      : []),
    ['流量漏斗', '成交归因', () => go('funnel')],
    ['增长机会', opportunities(r).length + ' 款', () => go('products', undefined, 1)],
    ['百人未成交', highTraffic(r).length + ' 款', () => go('products', undefined, 2)],
    ['核心商品', '贡献排行', () => go('products', undefined, 3)],
    ['持续恶化', streaks(r).length + ' 项', () => go('streak')],
    ['采集缺口', r.shops.filter((x) => x.state !== '完整').length + ' 家', () => go('health')],
  ]
  if (!r.summary.active)
    return (
      <div className="emptyMsg">
        没有可用数据。<Link onClick={() => go('health')}>查看采集缺口</Link>
      </div>
    )
  return (
    <>
      <Metrics />
      <div className="screenRow commandRow">
        <Diagnostic />
        <CompanyPnl />
        <ChatQcSummaryTile />
      </div>
      <div className="screenRow monitorRow">
        <Trends />
        <ShopQuadrant />
        <Stores />
      </div>
      <div className="screenRow responseRow">
        <Ads />
        <Returns />
        <FundsTile
          canViewFunds={canViewFunds}
          overview={fundsOverview}
          withdrawals={fundsWithdrawals}
        />
        <Work />
      </div>
      <div className="bottomStrip">
        {shortcuts.map(([title, value, fn]) => (
          <button key={title} className="shortcut" onClick={fn}>
            <span>{title}</span>
            <b>{value}</b>
            <ArrowUpRight size={14} />
          </button>
        ))}
      </div>
    </>
  )
}
