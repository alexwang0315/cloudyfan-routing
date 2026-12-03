export type Controls = {
  enabled?: boolean
  risk?: 'normal' | 'high'
  route?: 'path1' | 'path2'
  setting?: string
  escalation?: 'off'
  max_usd?: string
}
export type Pending = { text: string; labels: string[] }
export type LastTask = { line: string; total: string | null }
export type MonitorState = {
  state: 'unknown' | 'checking' | 'up' | 'down' | 'starting' | 'failed'
  detail?: string
  startedHere?: boolean
}

export type QueryRole = 'admin' | 'client'
export type QueryPrefs = { tab: 'controls' | 'query'; role: QueryRole; client: string }
export type QueryTask = {
  run: string
  client: string
  mode: string
  status: string
  passed: boolean
  escalated: boolean
  model: string
  usd: string | null
  created: number
}
export type QueryView = {
  role: QueryRole
  client: string | null
  demo: boolean
  fetchedAt: number
  summary: {
    tasks: number
    passed: number
    failed: number
    inProgress: number
    escalated: number
    firstRate: number
    finalRate: number
    usd: string | null
  }
  clients: { id: string; label: string; completed: number; usd: string | null }[]
  tasks: QueryTask[]
  balance: { balance: string | null; charges: string | null } | null
}
export type QueryResult = { view: QueryView } | { error: string } | null

declare module 'claude-code' {
  interface PluginState {
    'mrc-controls': {
      controls: Shaped<Controls>
      pending: Pending | null
      last: LastTask | null
      monitor: MonitorState
      queryPrefs: QueryPrefs
      query: QueryResult
    }
  }
}
