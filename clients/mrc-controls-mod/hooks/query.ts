import type { QueryRole, QueryTask, QueryView } from '../types'

// Monitor's legacy demo publishes these on purpose; they are used only after /demo/session says demo: true.
export const DEMO_CLIENTS = { studio: 'Studio 工作台', agent: 'Agent / SDK', batch: 'Batch 批次任務' } as const
export type DemoClient = keyof typeof DEMO_CLIENTS
export const demoClientToken = (client: DemoClient) => `local-demo-${client}-client-token-not-real`

export const MODE_LABELS: Record<string, string> = {
  advisor_first: '路徑二：顧問先答',
  cloudyfan: 'CloudyFan MRC',
  cloudyfan_plus: '路徑一加強版',
  fixed_high: '全大模型優先',
  low_first: '全便宜模型優先',
  open_source_first: '全開源模型優先',
}

type Raw = Record<string, unknown>
const obj = (v: unknown): Raw => (v !== null && typeof v === 'object' && !Array.isArray(v) ? (v as Raw) : {})
const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : [])
const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
const str = (v: unknown): string | null => (typeof v === 'string' ? v : null)

function task(raw: unknown): QueryTask {
  const t = obj(raw)
  const path = arr(t.path).map(obj)
  const final = path.at(-1)
  return {
    run: str(t.run) ?? '?',
    client: str(t.client) ?? '?',
    mode: MODE_LABELS[str(t.mode) ?? ''] ?? str(t.mode) ?? '?',
    status: str(t.status) ?? '?',
    passed: t.final_pass === true,
    escalated: path.length > 1,
    model: final === undefined ? '—' : `${str(final.tier) ?? '?'}：${arr(final.models).map(str).filter(Boolean).join('、') || '?'}`,
    usd: str(t.known_api_usd),
    created: num(t.created),
  }
}

/** One Monitor answer (admin /monitor/snapshot or client /v1/monitor, plus /v1/billing) as the panel shows it. */
export function toView(role: QueryRole, client: string | null, snapshot: unknown, billing: unknown, fetchedAt: number): QueryView {
  const s = obj(snapshot)
  const summary = obj(s.summary)
  const tasks = arr(s.tasks).map(task).sort((a, b) => b.created - a.created).slice(0, 8)
  const clients = role === 'admin'
    ? arr(s.clients).map(obj).map(c => {
        const stats = obj(c.stats)
        return { id: str(c.id) ?? '?', label: str(c.label) ?? str(c.id) ?? '?', completed: num(stats.completed), usd: str(stats.known_api_usd) }
      })
    : []
  const account = arr(obj(billing).clients).map(obj).find(c => c.id === client)
  return {
    role,
    client,
    demo: s.demo === true,
    fetchedAt,
    summary: {
      tasks: num(summary.tasks),
      passed: num(summary.passed),
      failed: num(summary.failed),
      inProgress: num(summary.in_progress),
      escalated: num(summary.escalated),
      firstRate: num(summary.first_rate),
      finalRate: num(summary.final_rate),
      usd: str(summary.known_api_usd),
    },
    clients,
    tasks,
    balance: account === undefined ? null : { balance: str(account.balance_usd), charges: str(account.charges_usd) },
  }
}

export const percent = (rate: number) => `${Math.round(rate * 100)}%`

/** The same view as a few chat lines, for `/mrc 查詢`. */
export function viewLines(v: QueryView): string[] {
  const who = v.role === 'admin' ? '管理端（全部客戶）' : `客戶端 ${DEMO_CLIENTS[v.client as DemoClient] ?? v.client}`
  const s = v.summary
  const lines = [
    `${who}${v.demo ? '｜示範資料' : ''}：${s.tasks} 題，通過 ${s.passed}、失敗 ${s.failed}、進行中 ${s.inProgress}；首答通過 ${percent(s.firstRate)}、最終 ${percent(s.finalRate)}；升級 ${s.escalated} 題；花費 US$${s.usd ?? '?'}`,
  ]
  if (v.role === 'admin') lines.push('各客戶：' + v.clients.map(c => `${c.label} ${c.completed} 題 US$${c.usd ?? '?'}`).join('｜'))
  if (v.balance !== null) lines.push(`帳本：餘額 US$${v.balance.balance ?? '?'}、已扣 US$${v.balance.charges ?? '?'}`)
  for (const t of v.tasks.slice(0, 5)) lines.push(`・${t.run} ${t.passed ? '✓' : '✗'} ${t.mode}｜${t.model}｜US$${t.usd ?? '?'}${v.role === 'admin' ? '｜' + t.client : ''}`)
  return lines
}
