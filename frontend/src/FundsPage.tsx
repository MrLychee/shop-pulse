import { useEffect, useMemo, useState } from 'react'
import { Button, Input, Result, Select, Spin, Table, Tag, Tooltip } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  CalendarDays,
  ChevronRight,
  Lock,
  RefreshCw,
  Search,
  Wallet,
  X,
} from 'lucide-react'
import { FoldButton, Sidebar } from './Sidebar'
import { UserMenu } from './UserMenu'
import { useAuth, redirectToLogin } from './auth'
import { Logo } from './ui'
import brand from './brand.json'
import type { Filters } from './routes'

async function fetchJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, { credentials: 'same-origin', signal })
  if (res.status === 401) {
    redirectToLogin()
    throw new Error('请先登录')
  }
  const text = await res.text()
  let parsed: any = null
  try {
    parsed = text ? JSON.parse(text) : null
  } catch {}
  if (!res.ok) {
    throw new Error(parsed?.detail || `请求失败 (${res.status})`)
  }
  return parsed as T
}

interface FundsStoreRow {
  shop_key: string
  shop_name: string
  platform: string
  team: string
  day: string
  account_type: string
  withdrawable: number | null
  account_balance: number | null
  frozen: number | null
  withdrawing: number | null
  deposit: number | null
  marketing_withdrawable: number | null
  delta_withdrawable: number | null
  status: 'ok' | 'no_permission' | 'unavailable' | 'error' | 'not_collected'
  note: string
  captured_at: string
  count_30d: number
  amount_30d: number
  last_withdrawal_at: string
}

interface FundsOverviewResponse {
  day: string
  available_days: string[]
  platform: string
  summary: {
    withdrawable: number
    account_balance: number
    frozen: number
    withdrawing: number
    deposit: number
    marketing_withdrawable: number
    covered_shops: number
    no_permission_shops: number
    total_shops: number
  }
  stores: FundsStoreRow[]
  trend: { day: string; withdrawable: number; frozen: number; deposit: number; covered_shops: number }[]
}

interface WithdrawalRow {
  id: number
  shop_key: string
  platform: string
  shop_name: string
  requested_at: string
  completed_at: string
  amount: number
  status: string
  account_type: string
  bank_account_masked: string
  reference_no: string
  note: string
  updated_at: string
}

interface WithdrawalsResponse {
  days: number
  summary: {
    total_records: number
    withdrawn_30d: number
    count_30d: number
    withdrawing_count: number
  }
  items: WithdrawalRow[]
}

const fmtYuan = (v: number | null | undefined) =>
  v == null || Number.isNaN(v)
    ? '—'
    : '¥' + v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

const fmtDelta = (v: number | null | undefined) => {
  if (v == null || Math.abs(v) < 0.01) return null
  const sign = v > 0 ? '+' : '-'
  const abs = Math.abs(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return (
    <span
      style={{
        fontSize: 11,
        marginLeft: 6,
        color: v > 0 ? '#0d7a6f' : '#c05621',
        fontVariantNumeric: 'tabular-nums',
      }}
    >
      {sign}¥{abs}
    </span>
  )
}

const statusBadge = (status: FundsStoreRow['status']) => {
  if (status === 'ok') return <Tag color="success">已采集</Tag>
  if (status === 'no_permission') return <Tag color="warning">未开通权限</Tag>
  if (status === 'not_collected') return <Tag>暂未采集</Tag>
  return <Tag color="error">采集异常</Tag>
}

const withdrawalStatusTag = (status: string) => {
  if (!status) return <Tag>—</Tag>
  if (/成功|已到账|已完成/.test(status)) return <Tag color="success">{status}</Tag>
  if (/失败|退回|拒绝/.test(status)) return <Tag color="error">{status}</Tag>
  if (/处理中|提现中|受理中/.test(status)) return <Tag color="processing">{status}</Tag>
  return <Tag>{status}</Tag>
}

const cachedByUser = new Map<string, { overview: FundsOverviewResponse; withdrawals: WithdrawalsResponse }>()

export default function FundsPage({
  expanded,
  toggle,
  filters,
}: {
  expanded: boolean
  toggle: () => void
  filters: Filters
}) {
  const { config: authConfig, user: authUser } = useAuth()
  const allowed = !authConfig?.auth_enabled || authUser?.role === 'admin'
  const userKey = authUser?.local_user_ref ?? '__anon__'
  const initial = cachedByUser.get(userKey)

  const [day, setDay] = useState<string>(initial?.overview.day ?? '')
  const [platform, setPlatform] = useState<string>('')
  const [search, setSearch] = useState<string>('')
  const [selectedShop, setSelectedShop] = useState<string>('')
  const [wdStatus, setWdStatus] = useState<string>('')
  const [overview, setOverview] = useState<FundsOverviewResponse | null>(initial?.overview ?? null)
  const [withdrawals, setWithdrawals] = useState<WithdrawalsResponse | null>(initial?.withdrawals ?? null)
  const [loading, setLoading] = useState<boolean>(!initial)
  const [error, setError] = useState<string>('')
  const [tick, setTick] = useState(0)

  useEffect(() => {
    if (!allowed) return
    const controller = new AbortController()
    setError('')
    setLoading((prev) => prev || !overview)
    const ovParams = new URLSearchParams()
    if (day) ovParams.set('day', day)
    if (platform) ovParams.set('platform', platform)
    const wdParams = new URLSearchParams({ days: '90', limit: '200' })
    if (platform) wdParams.set('platform', platform)
    if (selectedShop) wdParams.set('shop_key', selectedShop)
    if (wdStatus) wdParams.set('status', wdStatus)

    Promise.all([
      fetchJson<FundsOverviewResponse>(
        '/api/funds/overview' + (ovParams.size ? '?' + ovParams : ''),
        controller.signal,
      ),
      fetchJson<WithdrawalsResponse>('/api/funds/withdrawals?' + wdParams, controller.signal),
    ])
      .then(([ov, wd]) => {
        if (controller.signal.aborted) return
        setOverview(ov)
        setWithdrawals(wd)
        if (!day && !platform && !selectedShop && !wdStatus) {
          cachedByUser.set(userKey, { overview: ov, withdrawals: wd })
        }
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : String(e))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [allowed, day, platform, selectedShop, wdStatus, tick, userKey])

  const filteredStores = useMemo(() => {
    const rows = overview?.stores ?? []
    const q = search.trim().toLowerCase()
    if (!q) return rows
    return rows.filter(
      (r) =>
        r.shop_name.toLowerCase().includes(q) ||
        r.platform.toLowerCase().includes(q) ||
        r.note.toLowerCase().includes(q),
    )
  }, [overview, search])

  const selectedStoreObj = useMemo(
    () => (overview?.stores ?? []).find((s) => s.shop_key === selectedShop) ?? null,
    [overview, selectedShop],
  )

  const storeCols: ColumnsType<FundsStoreRow> = [
    {
      title: '店铺',
      dataIndex: 'shop_name',
      key: 'shop_name',
      width: 220,
      render: (_, r) => (
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <Logo name={r.platform} />
          <div>
            <div style={{ fontWeight: 600, color: '#17323c' }}>{r.shop_name}</div>
            {r.account_type && (
              <div style={{ fontSize: 11, color: '#64748b' }}>{r.account_type}</div>
            )}
          </div>
        </div>
      ),
    },
    {
      title: '平台',
      dataIndex: 'platform',
      key: 'platform',
      width: 78,
    },
    {
      title: '可提现余额',
      dataIndex: 'withdrawable',
      key: 'withdrawable',
      align: 'right',
      width: 170,
      sorter: (a, b) => (a.withdrawable ?? -1) - (b.withdrawable ?? -1),
      render: (_, r) => (
        <div style={{ fontVariantNumeric: 'tabular-nums' }}>
          <strong style={{ color: r.status === 'ok' ? '#00736e' : '#94a3b8', fontSize: 14 }}>
            {fmtYuan(r.withdrawable)}
          </strong>
          {fmtDelta(r.delta_withdrawable)}
        </div>
      ),
    },
    {
      title: '账户总额',
      dataIndex: 'account_balance',
      key: 'account_balance',
      align: 'right',
      width: 125,
      render: (v) => <span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtYuan(v)}</span>,
    },
    {
      title: '冻结 / 受限',
      dataIndex: 'frozen',
      key: 'frozen',
      align: 'right',
      width: 118,
      render: (v) => (
        <span style={{ fontVariantNumeric: 'tabular-nums', color: v && v > 0 ? '#c05621' : '#64748b' }}>
          {fmtYuan(v)}
        </span>
      ),
    },
    {
      title: '提现中',
      dataIndex: 'withdrawing',
      key: 'withdrawing',
      align: 'right',
      width: 105,
      render: (v) => <span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtYuan(v)}</span>,
    },
    {
      title: '保证金',
      dataIndex: 'deposit',
      key: 'deposit',
      align: 'right',
      width: 115,
      render: (v) => <span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtYuan(v)}</span>,
    },
    {
      title: '近30日提现',
      key: 'wd30',
      align: 'right',
      width: 135,
      render: (_, r) =>
        r.count_30d > 0 ? (
          <span style={{ fontVariantNumeric: 'tabular-nums' }}>
            {fmtYuan(r.amount_30d)}
            <span style={{ fontSize: 11, color: '#64748b', marginLeft: 4 }}>({r.count_30d}笔)</span>
          </span>
        ) : (
          <span style={{ color: '#94a3b8' }}>—</span>
        ),
    },
    {
      title: '采集状态与口径',
      key: 'status',
      width: 230,
      render: (_, r) => (
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          {statusBadge(r.status)}
          {r.note && (
            <Tooltip title={r.note}>
              <span
                style={{
                  fontSize: 12,
                  color: '#64748b',
                  maxWidth: 150,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                  display: 'inline-block',
                }}
              >
                {r.note}
              </span>
            </Tooltip>
          )}
        </div>
      ),
    },
  ]

  const wdCols: ColumnsType<WithdrawalRow> = [
    {
      title: '提现时间',
      dataIndex: 'requested_at',
      key: 'requested_at',
      width: 168,
      render: (v) => <span style={{ fontVariantNumeric: 'tabular-nums' }}>{v || '—'}</span>,
    },
    {
      title: '店铺',
      dataIndex: 'shop_name',
      key: 'shop_name',
      width: 190,
      render: (_, r) => (
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <Logo name={r.platform} />
          <span>{r.shop_name}</span>
        </div>
      ),
    },
    {
      title: '资金账户',
      dataIndex: 'account_type',
      key: 'account_type',
      width: 110,
      render: (v) => v || '—',
    },
    {
      title: '提现金额',
      dataIndex: 'amount',
      key: 'amount',
      align: 'right',
      width: 125,
      render: (v) => (
        <strong style={{ fontVariantNumeric: 'tabular-nums', color: '#17323c' }}>{fmtYuan(v)}</strong>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 125,
      render: (v) => withdrawalStatusTag(v),
    },
    {
      title: '收款账户',
      dataIndex: 'bank_account_masked',
      key: 'bank_account_masked',
      width: 210,
      render: (v) => <span style={{ color: '#475569' }}>{v || '—'}</span>,
    },
    {
      title: '完成时间 / 单号',
      key: 'meta',
      width: 185,
      render: (_, r) => (
        <div style={{ fontSize: 12, color: '#64748b', fontVariantNumeric: 'tabular-nums' }}>
          {r.completed_at && <div>{r.completed_at}</div>}
          {r.reference_no && <div>单号 {r.reference_no}</div>}
          {!r.completed_at && !r.reference_no && '—'}
        </div>
      ),
    },
  ]

  const sum = overview?.summary

  return (
    <>
      <header>
        <FoldButton expanded={expanded} toggle={toggle} />
        <img src={brand.mark} width="28" alt="" />
        <b>ShopPulse</b>
        <i />
        店铺监控 <ChevronRight /> 资金管理 <div className="spacer" />
        {overview && overview.available_days.length > 0 && (
          <Select
            size="small"
            aria-label="选择资金快照日期"
            value={day || overview.day}
            popupMatchSelectWidth={false}
            prefix={<CalendarDays size={14} />}
            options={overview.available_days.map((d, idx) => ({
              value: d,
              label: d + (idx === 0 ? ' · 最新' : ''),
            }))}
            onChange={(val) => setDay(val)}
          />
        )}
        <Select
          size="small"
          aria-label="按平台筛选"
          value={platform}
          style={{ width: 108 }}
          options={[
            { value: '', label: '全部平台' },
            { value: '拼多多', label: '拼多多' },
            { value: '天猫', label: '天猫' },
            { value: '抖音', label: '抖音' },
          ]}
          onChange={(val) => {
            setPlatform(val)
            setSelectedShop('')
          }}
        />
        <Button
          size="small"
          icon={<RefreshCw size={13} />}
          loading={loading}
          onClick={() => setTick((t) => t + 1)}
        >
          刷新
        </Button>
        <i />
        <UserMenu scope="shop_monitor" />
      </header>
      <Sidebar expanded={expanded} filters={filters} type="funds" />
      <main className="pageFrame" style={{ overflowY: 'auto' }}>
        <div style={{ padding: '18px 22px 32px', maxWidth: 1480, width: '100%' }}>
          {!allowed ? (
            <Result
              status="403"
              icon={<Lock size={44} color="#008480" />}
              title="资金管理仅限管理员查看"
              subTitle="店铺可提现余额与提现流水属于敏感财务数据，请使用管理员账号访问。"
            />
          ) : error && !overview ? (
            <Result
              status="warning"
              title="资金数据加载失败"
              subTitle={error}
              extra={<Button onClick={() => setTick((t) => t + 1)}>重试</Button>}
            />
          ) : !overview ? (
            <div className="center" style={{ minHeight: 320 }}>
              <Spin size="large" />
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
              {/* KPI Summary Strip */}
              <div
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(4, minmax(0, 1fr))',
                  gap: 12,
                }}
              >
                <div
                  style={{
                    background: 'linear-gradient(135deg, #f0faf9 0%, #ffffff 70%)',
                    border: '1px solid #b8e1dd',
                    borderRadius: 10,
                    padding: '14px 16px',
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', color: '#0f5f5a', fontSize: 12.5, fontWeight: 500 }}>
                    <span>全盘可提现合计</span>
                    <Wallet size={15} />
                  </div>
                  <div style={{ fontSize: 24, fontWeight: 700, color: '#006b66', marginTop: 6, fontVariantNumeric: 'tabular-nums' }}>
                    {fmtYuan(sum?.withdrawable ?? 0)}
                  </div>
                  <div style={{ fontSize: 12, color: '#475569', marginTop: 4 }}>
                    已覆盖 <b>{sum?.covered_shops ?? 0}</b> / {sum?.total_shops ?? 0} 店
                    {(sum?.no_permission_shops ?? 0) > 0 && ` · ${sum?.no_permission_shops} 店待开权限`}
                  </div>
                </div>

                <div style={{ background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: '14px 16px' }}>
                  <div style={{ color: '#475569', fontSize: 12.5, fontWeight: 500 }}>冻结 / 受限资金</div>
                  <div style={{ fontSize: 22, fontWeight: 700, color: '#c05621', marginTop: 6, fontVariantNumeric: 'tabular-nums' }}>
                    {fmtYuan(sum?.frozen ?? 0)}
                  </div>
                  <div style={{ fontSize: 12, color: '#64748b', marginTop: 4 }}>
                    账户总余额 {fmtYuan(sum?.account_balance ?? 0)}
                  </div>
                </div>

                <div style={{ background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: '14px 16px' }}>
                  <div style={{ color: '#475569', fontSize: 12.5, fontWeight: 500 }}>提现中金额</div>
                  <div style={{ fontSize: 22, fontWeight: 700, color: '#1e3a5f', marginTop: 6, fontVariantNumeric: 'tabular-nums' }}>
                    {fmtYuan(sum?.withdrawing ?? 0)}
                  </div>
                  <div style={{ fontSize: 12, color: '#64748b', marginTop: 4 }}>
                    近30日已提现 {fmtYuan(withdrawals?.summary.withdrawn_30d ?? 0)}（{withdrawals?.summary.count_30d ?? 0} 笔）
                  </div>
                </div>

                <div style={{ background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: '14px 16px' }}>
                  <div style={{ color: '#475569', fontSize: 12.5, fontWeight: 500 }}>保证金合计</div>
                  <div style={{ fontSize: 22, fontWeight: 700, color: '#17323c', marginTop: 6, fontVariantNumeric: 'tabular-nums' }}>
                    {fmtYuan(sum?.deposit ?? 0)}
                  </div>
                  <div style={{ fontSize: 12, color: '#64748b', marginTop: 4 }}>
                    含店铺保证金与活动保证金（只读快照）
                  </div>
                </div>
              </div>

              {/* Per-Store Funds Breakdown */}
              <section style={{ background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: '14px 16px' }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, gap: 12, flexWrap: 'wrap' }}>
                  <div>
                    <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, color: '#17323c' }}>各店资金明细</h2>
                    <span style={{ fontSize: 12, color: '#64748b' }}>
                      点击任意店铺行可联动筛选下方提现记录；天猫仅含千牛聚合结算账户（不含支付宝余额）
                    </span>
                  </div>
                  <Input
                    allowClear
                    size="small"
                    placeholder="搜索店铺名 / 备注"
                    prefix={<Search size={13} color="#94a3b8" />}
                    style={{ width: 220 }}
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                  />
                </div>
                <Table<FundsStoreRow>
                  size="small"
                  rowKey="shop_key"
                  columns={storeCols}
                  dataSource={filteredStores}
                  pagination={false}
                  scroll={{ x: 1120 }}
                  onRow={(record) => ({
                    onClick: () =>
                      setSelectedShop((cur) => (cur === record.shop_key ? '' : record.shop_key)),
                    style: {
                      cursor: 'pointer',
                      background:
                        selectedShop === record.shop_key ? '#f0faf9' : undefined,
                    },
                  })}
                />
              </section>

              {/* Withdrawal Ledger */}
              <section style={{ background: '#fff', border: '1px solid #e2e8f0', borderRadius: 10, padding: '14px 16px' }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12, gap: 12, flexWrap: 'wrap' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                    <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, color: '#17323c' }}>
                      提现记录流水（近 90 天）
                    </h2>
                    {selectedStoreObj && (
                      <Tag
                        color="cyan"
                        closable
                        closeIcon={<X size={12} />}
                        onClose={() => setSelectedShop('')}
                      >
                        当前店铺：{selectedStoreObj.shop_name}
                      </Tag>
                    )}
                    <span style={{ fontSize: 12, color: '#64748b' }}>
                      共 {withdrawals?.summary.total_records ?? 0} 条 · 近30日合计 {fmtYuan(withdrawals?.summary.withdrawn_30d ?? 0)}
                    </span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Select
                      size="small"
                      aria-label="按店铺筛选提现流水"
                      value={selectedShop}
                      style={{ width: 200 }}
                      options={[
                        { value: '', label: '全部店铺' },
                        ...(overview?.stores ?? []).map((s) => ({
                          value: s.shop_key,
                          label: `${s.platform} · ${s.shop_name}`,
                        })),
                      ]}
                      onChange={(val) => setSelectedShop(val)}
                    />
                    <Select
                      size="small"
                      aria-label="按提现状态筛选"
                      value={wdStatus}
                      style={{ width: 120 }}
                      options={[
                        { value: '', label: '全部状态' },
                        { value: '成功', label: '提现成功' },
                        { value: '处理中', label: '处理中' },
                        { value: '失败', label: '失败/退回' },
                      ]}
                      onChange={(val) => setWdStatus(val)}
                    />
                  </div>
                </div>
                <Table<WithdrawalRow>
                  size="small"
                  rowKey="id"
                  columns={wdCols}
                  dataSource={withdrawals?.items ?? []}
                  pagination={{ pageSize: 15, showSizeChanger: false, showTotal: (t) => `共 ${t} 条记录` }}
                  locale={{ emptyText: '暂无提现记录（采集器完成新一轮采集后自动累计）' }}
                  scroll={{ x: 1020 }}
                />
              </section>
            </div>
          )}
        </div>
      </main>
    </>
  )
}
