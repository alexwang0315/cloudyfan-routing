import { atom, read, update } from 'claude-code'
import type { EngineInterface, PluginOptions, Register } from 'claude-code'

import type { Controls, LastTask, MonitorState, Pending, QueryPrefs, QueryResult, QueryRole } from '../types'
import { DEFINITION } from './definition'
import { DEMO_CLIENTS, demoClientToken, percent, toView, viewLines } from './query'
import type { DemoClient } from './query'

const PANE = 'mrc-controls'
const controls = atom({ plugin: 'mrc-controls', key: 'controls' } as const, {} as Controls, { shape: 'controls-1' })
const pending = atom({ plugin: 'mrc-controls', key: 'pending' } as const, null as Pending | null)
const last = atom({ plugin: 'mrc-controls', key: 'last' } as const, null as LastTask | null)
const monitor = atom({ plugin: 'mrc-controls', key: 'monitor' } as const, { state: 'unknown' } as MonitorState)
const queryPrefs = atom({ plugin: 'mrc-controls', key: 'queryPrefs' } as const, { tab: 'controls', role: 'client', client: 'agent' } as QueryPrefs)
const query = atom({ plugin: 'mrc-controls', key: 'query' } as const, null as QueryResult)

type Field = keyof typeof DEFINITION.fields
const FIELDS = ['risk', 'route', 'setting', 'escalation', 'max_usd'] as const satisfies readonly Field[]

// 18767 is the MR60 radar tunnel in the root launch.json; 18768–18776 are other previews.
const DEFAULT_MONITOR_PORT = 18777
// The legacy demo is the Monitor mode whose client tokens are public, so the client side can be queried too.
const PREVIEW_DATA = 'runtime/mrc-controls-demo'

export function tags(c: Controls): string[] {
  const out: string[] = []
  for (const field of FIELDS) {
    const value = c[field]
    if (value === undefined) continue
    const spec = DEFINITION.fields[field]
    const tag = Object.entries(spec.tags).find(([, v]) => v === value)?.[0]
    if (tag !== undefined) out.push(tag)
    else if ('tag_with_argument' in spec) out.push(`${spec.tag_with_argument} ${value}`)
  }
  return out
}

export function signals(text: string): string[] {
  const lowered = text.toLowerCase()
  return DEFINITION.risk_checklist
    .filter(item => item.keywords.some(k => lowered.includes(k.toLowerCase())))
    .map(item => item.label)
}

export function statusText(c: Controls, task: LastTask | null): string {
  const risk = c.risk === 'high' ? '高風險' : '一般風險'
  const route = c.route === undefined ? '自動分流' : DEFINITION.fields.route.values[c.route]
  const parts = [risk, route, `模型 ${c.setting ?? '自動'}`, c.escalation === 'off' ? '不升級' : '自動升級',
    `上限 ${c.max_usd === undefined ? '無' : 'US$' + c.max_usd}`]
  const head = `MRC｜${parts.join('／')}`
  if (task === null) return head
  return `${head}｜${task.line}${task.total === null ? '' : '｜' + task.total}`
}

export function applyWords(c: Controls, words: string[]): Controls | string {
  const byLabel: Record<string, Field> = Object.fromEntries(FIELDS.map(f => [DEFINITION.fields[f].label, f]))
  const [label, word] = words
  const field = label === undefined ? undefined : byLabel[label]
  if (field === undefined || word === undefined || words.length !== 2) {
    return '用法：/mrc 風險 高｜/mrc 路徑 二｜/mrc 模型 sonnet-xhigh｜/mrc 升級 關｜/mrc 上限 0.5（「自動」「無」「開」改回預設）｜/mrc monitor［檢查｜啟動｜開啟｜停止］'
  }
  const spec = DEFINITION.fields[field]
  const next: Controls = { ...c }
  const known = (spec.words as Record<string, string | null>)[word]
  if (known === null) {
    delete next[field]
    return next
  }
  if (known !== undefined) {
    ;(next as Record<string, string>)[field] = known
    return next
  }
  if (field === 'max_usd' && /^(0|[1-9][0-9]{0,5})(\.[0-9]{1,6})?$/.test(word) && Number(word) > 0) {
    return { ...next, max_usd: word }
  }
  if (field === 'setting' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(word)) {
    return { ...next, setting: word }
  }
  return `${spec.command.slice(1)} 不接受「${word}」`
}

export function monitorCandidates(cwd: string, configured: string): string[] {
  if (configured !== '') return [configured.replace(/\/+$/, '')]
  const out: string[] = []
  let dir = cwd.replace(/\/+$/, '')
  for (let i = 0; i < 8 && dir !== ''; i++) {
    if (dir.endsWith('/cloudyfan-monitor')) out.push(dir)
    out.push(`${dir}/cloudyfan-monitor`)
    dir = dir.slice(0, dir.lastIndexOf('/'))
  }
  return out
}

export function monitorText(m: MonitorState, port: number): string {
  switch (m.state) {
    case 'up': return `Monitor 執行中（127.0.0.1:${port}${m.startedHere ? '，由這個 mod 啟動' : ''}）${m.detail ? '：' + m.detail : ''}`
    case 'down': return `Monitor 沒在執行${m.detail ? '：' + m.detail : ''}`
    case 'starting': return 'Monitor 啟動中…'
    case 'checking': return '檢查 Monitor 中…'
    case 'failed': return `Monitor 無法使用：${m.detail ?? '原因不明'}`
    default: return 'Monitor 還沒檢查'
  }
}

function contextBlock(c: Controls): string {
  return (
    'mrc-controls（mod）：使用者在 MRC 控制面板上設定了這題的控制，等同在訊息開頭加上這些單題標記：' +
    tags(c).join(' ') +
    '。照 mrc-controls skill 的規則把它們併入這題的 overrides。'
  )
}

async function refresh($: EngineInterface) {
  const c = await read($, controls)
  $.ui.status(c.enabled ? statusText(c, await read($, last)) : undefined)
}

function monitorPort(options: PluginOptions): number {
  const port = options.monitor_port
  return typeof port === 'number' && Number.isInteger(port) && port > 0 && port < 65536 ? port : DEFAULT_MONITOR_PORT
}

async function probe($: EngineInterface, port: number): Promise<boolean> {
  try {
    return (await $.http.fetch(`http://127.0.0.1:${port}/`)).ok
  } catch {
    return false
  }
}

// The preview runs on its own session (setsid), so it outlives a button press and a mod reload;
// preview.pid in its data folder is how this mod finds, and only ever stops, the one it started.
const START_SH = `set -e
mkdir -p "$3"; chmod 700 "$3"; cd "$1"
/usr/bin/perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or exit 127' ./scripts/preview --port "$2" --data "$3" --legacy-demo </dev/null >"$3/preview.log" 2>&1 &
echo $! > "$3/preview.pid"`
const OURS_SH = `pid=$(cat "$1/preview.pid" 2>/dev/null) || exit 1
case "$(ps -p "$pid" -o command= 2>/dev/null)" in *cloudyfan_monitor*) echo "$pid" ;; *) exit 1 ;; esac`

async function run($: EngineInterface, argv: readonly string[]) {
  try {
    return await $.process.run(argv)
  } catch {
    return null
  }
}

async function sh($: EngineInterface, script: string, ...args: string[]) {
  return run($, ['/bin/sh', '-c', script, 'sh', ...args])
}

async function ourPreview($: EngineInterface, data: string | null): Promise<string | null> {
  if (data === null) return null
  const found = await sh($, OURS_SH, data)
  return found?.exitCode === 0 ? found.stdout.trim() : null
}

async function previewData($: EngineInterface, options: PluginOptions): Promise<string | null> {
  const root = await findMonitorRoot($, options)
  return root === null ? null : `${root}/${PREVIEW_DATA}`
}

async function checkMonitor($: EngineInterface, options: PluginOptions): Promise<MonitorState> {
  await update($, monitor, (m): MonitorState => ({ ...m, state: 'checking' }))
  const port = monitorPort(options)
  const up = await probe($, port)
  const mine = (await ourPreview($, await previewData($, options))) !== null
  const next: MonitorState = up
    ? { state: 'up', startedHere: mine }
    : mine
      ? { state: 'starting', startedHere: true }
      : { state: 'down', detail: '按「啟動預覽」開一個本機示範服務' }
  await update($, monitor, () => next)
  return next
}

async function findMonitorRoot($: EngineInterface, options: PluginOptions): Promise<string | null> {
  const configured = typeof options.monitor_root === 'string' ? options.monitor_root.trim() : ''
  const cwd = await $.session.cwd().catch(() => '')
  for (const dir of monitorCandidates(cwd, configured)) {
    const found = await run($, ['test', '-x', `${dir}/scripts/preview`])
    if (found?.exitCode === 0) return dir
  }
  return null
}

async function startMonitor($: EngineInterface, options: PluginOptions): Promise<MonitorState> {
  const port = monitorPort(options)
  const url = `http://127.0.0.1:${port}/`
  if (await probe($, port)) return openFromCommand($, options, url)
  const root = await findMonitorRoot($, options)
  if (root === null) {
    const failed: MonitorState = { state: 'failed', detail: '找不到 cloudyfan-monitor 資料夾，請在 /config 設定 mrc-controls 的 monitor_root' }
    await update($, monitor, () => failed)
    return failed
  }
  await update($, monitor, () => ({ state: 'starting' }))
  // Monitor's identity store refuses a data folder others can read, so the preview gets its own 0700 one.
  const data = `${root}/${PREVIEW_DATA}`
  if ((await ourPreview($, data)) === null) {
    const started = await sh($, START_SH, root, String(port), data)
    if (started?.exitCode !== 0) {
      const failed: MonitorState = { state: 'failed', detail: `預覽無法啟動：${(started?.stderr ?? '').trim().slice(-160) || '原因不明'}` }
      await update($, monitor, () => failed)
      return failed
    }
  }
  for (let i = 0; i < 40; i++) {
    await $.clock.sleep(500)
    if (await probe($, port)) {
      const problem = await openMonitor($, url)
      const up: MonitorState = { state: 'up', startedHere: true, ...(problem === null ? {} : { detail: problem }) }
      await update($, monitor, () => up)
      return up
    }
    if ((await ourPreview($, data)) === null) break
  }
  const log = await sh($, 'tail -n 2 "$1/preview.log"', data)
  const lastLine = (log?.stdout ?? '').trim().split('\n').pop()?.slice(0, 160) ?? ''
  if ((await ourPreview($, data)) !== null) await stopPreview($, data)
  const failed: MonitorState = { state: 'failed', detail: lastLine ? `預覽沒有起來；${lastLine}` : '20 秒內沒有回應，已停止預覽' }
  await update($, monitor, () => failed)
  return failed
}

// A remote surface (the desktop app) draws a non-https Link as plain text, so the page opens in the default browser.
async function openMonitor($: EngineInterface, url: string): Promise<string | null> {
  const opened = await run($, ['/usr/bin/open', url])
  return opened?.exitCode === 0 ? null : `無法打開瀏覽器；請自己開啟 ${url}`
}

async function stopPreview($: EngineInterface, data: string): Promise<boolean> {
  const stopped = await sh($, `${OURS_SH.replace('echo "$pid"', 'kill "$pid"')}\nrm -f "$1/preview.pid"`, data)
  return stopped?.exitCode === 0
}

async function stopMonitor($: EngineInterface, options: PluginOptions): Promise<MonitorState> {
  const data = await previewData($, options)
  const stopped = data !== null && (await ourPreview($, data)) !== null && (await stopPreview($, data))
  const m: MonitorState = stopped
    ? { state: 'down', detail: '預覽已停止' }
    : { state: 'down', detail: '這個 mod 沒有啟動中的預覽；別處開的 Monitor 要在原處關閉' }
  await update($, monitor, () => m)
  return m
}

async function openFromCommand($: EngineInterface, options: PluginOptions, url: string): Promise<MonitorState> {
  const m = await checkMonitor($, options)
  if (m.state !== 'up') return m
  const problem = await openMonitor($, url)
  return problem === null ? m : { ...m, detail: problem }
}

async function getJson($: EngineInterface, url: string, token?: string): Promise<unknown> {
  const response = await $.http.fetch(url, token === undefined ? undefined : { headers: { Authorization: `Bearer ${token}` } })
  if (!response.ok) {
    let code = `HTTP ${response.status}`
    try {
      const error = (JSON.parse(response.text) as { error?: { code?: string } | string }).error
      code = (typeof error === 'string' ? error : error?.code) ?? code
    } catch {}
    throw new Error(code)
  }
  return JSON.parse(response.text) as unknown
}

const QUERY_ERRORS: Record<string, string> = {
  endpoint_not_supported: '這個 Monitor 不是示範模式；正式模式要另外設定管理端或客戶端權杖',
  unauthorized: '示範權杖被拒：這個 Monitor 不是舊版示範模式。請在「控制」分頁停止預覽，再按「啟動預覽」重開',
}

/** Admin reads /monitor/snapshot; a client reads only its own /v1/monitor and /v1/billing. Demo tokens only. */
async function runQuery($: EngineInterface, port: number, prefs: QueryPrefs): Promise<QueryResult> {
  const base = `http://127.0.0.1:${port}`
  try {
    const session = (await getJson($, `${base}/demo/session`)) as { demo?: unknown; token?: unknown }
    if (session.demo !== true || typeof session.token !== 'string') return { error: QUERY_ERRORS.endpoint_not_supported! }
    const now = Date.now()
    if (prefs.role === 'admin') {
      return { view: toView('admin', null, await getJson($, `${base}/monitor/snapshot`, session.token), null, now) }
    }
    const client = (prefs.client in DEMO_CLIENTS ? prefs.client : 'agent') as DemoClient
    const token = demoClientToken(client)
    const [snapshot, billing] = await Promise.all([getJson($, `${base}/v1/monitor`, token), getJson($, `${base}/v1/billing`, token)])
    return { view: toView('client', client, snapshot, billing, now) }
  } catch (error) {
    const code = error instanceof Error ? error.message : String(error)
    return { error: QUERY_ERRORS[code] ?? (code.includes('fetch') || code.includes('ECONNREFUSED') || code === 'HTTP 0'
      ? 'Monitor 沒在執行；先到「控制」分頁按「啟動預覽」'
      : `查詢失敗：${code.slice(0, 120)}`) }
  }
}

async function refreshQuery($: EngineInterface, port: number): Promise<QueryResult> {
  const result = await runQuery($, port, await read($, queryPrefs))
  await update($, query, () => result)
  return result
}

function clockText(ms: number): string {
  const d = new Date(ms)
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map(n => String(n).padStart(2, '0')).join(':')
}

const CLIENT_SETTINGS_NOTE =
  '這是這段對話面板現在的設定，下一題送出時才生效；已送出的題目以送出當時凍結的覆寫為準（Monitor 顯示每題設定另案處理中）。'

export function clientSettingsLine(c: Controls): string {
  return `目前的 MRC 控制設定：${c.enabled ? statusText(c, null).replace(/^MRC｜/, '') : '已關閉（送題不帶覆寫）'}`
}

const ROLE_WORDS: Record<string, QueryRole> = { 管理端: 'admin', admin: 'admin', 客戶端: 'client', client: 'client' }

const RISK_COLOR = { high: 'warning', normal: 'success' } as const

export const register: Register = (on, options) => {
  const port = monitorPort(options)
  const url = `http://127.0.0.1:${port}/`

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'mrc',
      description: 'MRC 控制：開啟面板、設定 風險／路徑／模型／升級／上限、檢查與啟動 Monitor，或查詢管理端／客戶端資料',
      argumentHint: '[風險 高｜路徑 二｜模型 <設定>｜升級 關｜上限 0.5｜monitor 檢查／啟動／開啟／停止｜查詢 管理端／客戶端 agent]',
    })
    await refresh($)
    return next(e)
  })

  on('command.run', { command: 'mrc' }, async ($, e) => {
    const words = e.args.trim().split(/\s+/).filter(Boolean)
    if (words.length === 0) {
      await update($, controls, c => ({ ...c, enabled: true }))
      await $.ui.open({ id: PANE, title: 'MRC 控制' })
      await refresh($)
      void checkMonitor($, options)
      return { text: 'MRC 控制已開啟。' }
    }
    if (words[0]?.toLowerCase() === 'monitor') {
      const action = words[1] ?? '檢查'
      const m =
        action === '啟動' ? await startMonitor($, options)
        : action === '開啟' ? await openFromCommand($, options, url)
        : action === '停止' ? await stopMonitor($, options)
        : action === '檢查' ? await checkMonitor($, options)
        : null
      if (m === null) return { text: '用法：/mrc monitor［檢查｜啟動｜開啟｜停止］' }
      return { text: m.state === 'up' ? `${monitorText(m, port)}：${url}` : monitorText(m, port) }
    }
    if (words[0] === '查詢') {
      const role = words[1] === undefined ? undefined : ROLE_WORDS[words[1]]
      const client = words[2]
      if ((words[1] !== undefined && role === undefined) || (client !== undefined && !(client in DEMO_CLIENTS))) {
        return { text: '用法：/mrc 查詢［管理端｜客戶端 studio｜agent｜batch］' }
      }
      await update($, queryPrefs, (p): QueryPrefs => ({ ...p, ...(role ? { role } : {}), ...(client ? { client } : {}) }))
      const result = await refreshQuery($, port)
      if (result === null) return { text: '還沒有查詢結果。' }
      if ('error' in result) return { text: result.error }
      const lines = viewLines(result.view)
      if (result.view.role === 'client') lines.splice(1, 0, clientSettingsLine(await read($, controls)))
      return { text: lines.join('\n') }
    }
    const result = applyWords(await read($, controls), words)
    if (typeof result === 'string') return { text: result }
    await update($, controls, () => ({ ...result, enabled: true }))
    await refresh($)
    return { text: statusText(result, null) }
  })

  on('prompt.submit', async ($, e, next) => {
    const c = await read($, controls)
    if (e.command || !c.enabled) return next(e)
    const labels = signals(e.text)
    const hasRisk = c.risk !== undefined || /#(高風險|一般風險)/.test(e.text)
    if (labels.length > 0 && !hasRisk) {
      await update($, pending, () => ({ text: e.text, labels }))
      $.ui.invalidate('ui.render')
      return { drop: `MRC：這題可能是高風險（${labels.join('、')}）。請在輸入框上方選擇要不要改用高風險模式。` }
    }
    return tags(c).length === 0 ? next(e) : next({ ...e, context: [...(e.context ?? []), contextBlock(c)] })
  })

  on('tool.call', { tool: 'Bash' }, async ($, e, next) => {
    const ran = await next(e)
    if (ran.deny !== undefined || ran.isError || !e.command.includes('cloudyfan_jev.controls report')) return ran
    const lines = ran.result.stdout.split('\n')
    const line = lines.find(l => l.startsWith('本題：'))
    if (line !== undefined) {
      const total = lines.find(l => l.startsWith('累計：')) ?? null
      await update($, last, () => ({ line, total }))
      await refresh($)
    }
    return ran
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const held = await read($, pending)
    if (held === null) return next(e)
    const { Box, Button, Text } = $.ui.resolve(e)
    const c = await read($, controls)
    const send = async (risk: 'high' | 'normal') => {
      await update($, pending, () => null)
      const prefix = tags({ ...c, risk }).join(' ')
      await $.prompt.submit({ text: `${prefix} ${held.text}`, asUser: true })
    }
    const cancel = async () => {
      await update($, pending, () => null)
      await $.prompt.fill({ text: held.text })
    }
    return (
      <Box flexDirection="column" borderStyle="round" borderColor="warning" paddingX={1} gap="xs">
        <Box gap="sm">
          <Text color="warning" bold>⚠ MRC：這題可能是高風險</Text>
          {held.labels.map(label => (
            <Text key={label} color="warning">［{label}］</Text>
          ))}
        </Box>
        <Text color="subtle">{DEFINITION.high_risk_note}</Text>
        <Box gap="sm">
          <Button key="high" variant="primary" label="改用高風險送出" onPress={() => send('high')} />
          <Button key="normal" variant="secondary" label="維持一般送出" onPress={() => send('normal')} />
          <Button key="cancel" variant="secondary" dimColor label="取消，放回輸入框" onPress={cancel} />
        </Box>
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Text } = $.ui.resolve(e)
    const c = await read($, controls)
    const task = await read($, last)
    const m = await read($, monitor)
    const set = (patch: Partial<Controls>, clear?: keyof Controls) => async () => {
      await update($, controls, old => {
        const next = { ...old, ...patch }
        if (clear !== undefined) delete next[clear]
        return next
      })
      await refresh($)
    }
    const row = (label: string, color: string, options: [string, boolean, () => Promise<void>][]) => (
      <Box key={label} gap="sm" alignItems="center" flexWrap="wrap">
        <Box width={8}>
          <Text color={color} bold>{label}</Text>
        </Box>
        {options.map(([text, isOn, onPress]) => (
          <Button
            key={text}
            variant={isOn ? 'primary' : 'secondary'}
            dimColor={!isOn}
            label={isOn ? `✓ ${text}` : text}
            onPress={onPress}
          />
        ))}
      </Box>
    )
    const chip = (key: string, text: string, color: string) => (
      <Text key={key} color={color} bold>
        ▍{text}
      </Text>
    )
    const risk = c.risk === 'high' ? 'high' : 'normal'
    const monitorColor =
      m.state === 'up' ? 'success' : m.state === 'failed' ? 'error' : m.state === 'down' ? 'warning' : 'subtle'
    const prefs = await read($, queryPrefs)
    const settingChips = (
      <Box gap="sm" flexWrap="wrap">
        {chip('risk', c.risk === 'high' ? '高風險' : '一般風險', RISK_COLOR[risk])}
        {chip('route', c.route === undefined ? '自動分流' : DEFINITION.fields.route.values[c.route], 'suggestion')}
        {chip('model', `模型 ${c.setting ?? '自動'}`, 'permission')}
        {chip('esc', c.escalation === 'off' ? '不升級' : '自動升級', 'planMode')}
        {chip('cap', `上限 ${c.max_usd === undefined ? '無' : 'US$' + c.max_usd}`, 'claude')}
      </Box>
    )
    const result = await read($, query)
    const setPrefs = (patch: Partial<QueryPrefs>, refetch: boolean) => async () => {
      await update($, queryPrefs, (old): QueryPrefs => ({ ...old, ...patch }))
      if (refetch) void refreshQuery($, port)
    }
    const tab = (id: QueryPrefs['tab'], label: string) => (
      <Button key={id} variant={prefs.tab === id ? 'primary' : 'secondary'} dimColor={prefs.tab !== id}
        label={label} onPress={setPrefs({ tab: id }, id === 'query' && result === null)} />
    )
    const controlsBody = (
      <Box flexDirection="column" gap="sm">
          {settingChips}

          <Box flexDirection="column" borderStyle="round" borderColor="claude" paddingX={1} gap="xs">
            {row('MRC', 'claude', [
              ['開', c.enabled === true, set({ enabled: true })],
              ['關', c.enabled !== true, set({ enabled: false })],
            ])}
            {row('風險', RISK_COLOR[risk], [
              ['一般', c.risk !== 'high', set({}, 'risk')],
              ['高', c.risk === 'high', set({ risk: 'high' })],
            ])}
            {row('路徑', 'suggestion', [
              ['自動分流', c.route === undefined, set({}, 'route')],
              ['路徑一', c.route === 'path1', set({ route: 'path1' })],
              ['路徑二', c.route === 'path2', set({ route: 'path2' })],
            ])}
            {row('模型', 'permission', [
              ['自動', c.setting === undefined, set({}, 'setting')],
              ...DEFINITION.suggested_settings.map(
                (s): [string, boolean, () => Promise<void>] => [s, c.setting === s, set({ setting: s })],
              ),
            ])}
            {row('升級', 'planMode', [
              ['自動', c.escalation === undefined, set({}, 'escalation')],
              ['不升級', c.escalation === 'off', set({ escalation: 'off' })],
            ])}
            {row('花費上限', 'claude', [
              ['無', c.max_usd === undefined, set({}, 'max_usd')],
              ...DEFINITION.max_usd_presets.map(
                (v): [string, boolean, () => Promise<void>] => [`US$${v}`, c.max_usd === v, set({ max_usd: v })],
              ),
            ])}
          </Box>

          <Box flexDirection="column" borderStyle="round" borderColor={monitorColor} paddingX={1} gap="xs">
            <Box gap="sm" alignItems="center">
              <Text color="suggestion" bold>Monitor</Text>
              <Text color={monitorColor}>● {monitorText(m, port)}</Text>
            </Box>
            <Box gap="sm" alignItems="center" flexWrap="wrap">
              <Button key="check" variant="secondary" label="檢查" onPress={async () => void checkMonitor($, options)} />
              {m.state === 'up' ? (
                <Button key="open" variant="primary" label="開啟 Monitor ↗" onPress={async () => {
                  void openMonitor($, url).then(problem =>
                    problem === null ? undefined : update($, monitor, (old): MonitorState => ({ ...old, detail: problem })))
                }} />
              ) : (
                <Button key="start" variant="primary" label="啟動預覽" onPress={async () => void startMonitor($, options)} />
              )}
              {m.startedHere ? (
                <Button key="stop" variant="secondary" dimColor label="停止預覽" onPress={async () => void stopMonitor($, options)} />
              ) : null}
            </Box>
            {m.state === 'up' ? <Text color="subtle">網址：{url}</Text> : null}
            <Text color="subtle" dimColor>預覽是本機示範服務：上游是模擬的，不呼叫真實模型、不花錢。</Text>
          </Box>

          <Box flexDirection="column" borderStyle="round" borderColor={task === null ? 'subtle' : 'success'} paddingX={1}>
            <Text color="success" bold>上一題</Text>
            <Text color={task === null ? 'subtle' : 'text'}>{task === null ? '還沒有送出的題目。' : task.line}</Text>
            {task?.total ? <Text color="subtle">{task.total}</Text> : null}
          </Box>

          <Text color="subtle" dimColor>面板只組出覆寫；池外模型、超過契約上限的金額，MRC 一樣會拒絕。</Text>
      </Box>
    )
    const view = result !== null && 'view' in result ? result.view : null
    const queryBody = (
      <Box flexDirection="column" gap="sm">
        <Box flexDirection="column" borderStyle="round" borderColor="suggestion" paddingX={1} gap="xs">
          {row('身分', 'suggestion', [
            ['管理端', prefs.role === 'admin', setPrefs({ role: 'admin' }, true)],
            ['客戶端', prefs.role === 'client', setPrefs({ role: 'client' }, true)],
          ])}
          {prefs.role === 'client'
            ? row('客戶', 'permission', (Object.keys(DEMO_CLIENTS) as DemoClient[]).map(
                (id): [string, boolean, () => Promise<void>] => [DEMO_CLIENTS[id], prefs.client === id, setPrefs({ client: id }, true)],
              ))
            : null}
          <Box gap="sm" alignItems="center">
            <Button key="refresh" variant="primary" label="重新查詢" onPress={async () => void refreshQuery($, port)} />
            <Text color="subtle">{view === null ? '' : `查詢時間 ${clockText(view.fetchedAt)}`}</Text>
          </Box>
        </Box>

        {prefs.role === 'client' ? (
          <Box flexDirection="column" borderStyle="round" borderColor="planMode" paddingX={1} gap="xs">
            <Box gap="sm" alignItems="center">
              <Text color="planMode" bold>目前的 MRC 控制設定</Text>
              <Text color={c.enabled ? 'success' : 'subtle'}>{c.enabled ? '● 啟用中' : '○ 已關閉（送題不帶覆寫）'}</Text>
            </Box>
            {settingChips}
            <Text color="subtle" dimColor>{CLIENT_SETTINGS_NOTE}</Text>
          </Box>
        ) : null}
        {result === null ? <Text color="subtle">按「重新查詢」讀取 Monitor 的資料。</Text> : null}
        {result !== null && 'error' in result ? (
          <Box borderStyle="round" borderColor="error" paddingX={1}>
            <Text color="error">✗ {result.error}</Text>
          </Box>
        ) : null}

        {view !== null ? (
          <Box flexDirection="column" gap="sm">
            <Box flexDirection="column" borderStyle="round" borderColor="claude" paddingX={1} gap="xs">
              <Text color="claude" bold>
                {view.role === 'admin' ? '管理端：全部客戶' : `客戶端：${DEMO_CLIENTS[view.client as DemoClient] ?? view.client}（只看得到自己的題）`}
              </Text>
              <Box gap="sm" flexWrap="wrap">
                {chip('tasks', `${view.summary.tasks} 題`, 'claude')}
                {chip('passed', `通過 ${view.summary.passed}`, 'success')}
                {chip('failed', `失敗 ${view.summary.failed}`, view.summary.failed > 0 ? 'error' : 'subtle')}
                {chip('esc', `升級 ${view.summary.escalated}`, 'warning')}
                {chip('first', `首答 ${percent(view.summary.firstRate)}`, 'planMode')}
                {chip('final', `最終 ${percent(view.summary.finalRate)}`, 'success')}
                {chip('usd', `US$${view.summary.usd ?? '?'}`, 'permission')}
              </Box>
              {view.balance !== null ? (
                <Text color="subtle">帳本：餘額 US${view.balance.balance ?? '?'}，已扣 US${view.balance.charges ?? '?'}</Text>
              ) : null}
            </Box>

            {view.role === 'admin' ? (
              <Box flexDirection="column" borderStyle="round" borderColor="permission" paddingX={1}>
                <Text color="permission" bold>各客戶</Text>
                {view.clients.map(cl => (
                  <Box key={cl.id} gap="sm">
                    <Box width={16}><Text bold>{cl.label}</Text></Box>
                    <Text color="claude">{cl.completed} 題</Text>
                    <Text color="permission">US${cl.usd ?? '?'}</Text>
                  </Box>
                ))}
              </Box>
            ) : null}

            <Box flexDirection="column" borderStyle="round" borderColor="success" paddingX={1}>
              <Text color="success" bold>最近的題目</Text>
              {view.tasks.length === 0 ? <Text color="subtle">沒有題目。</Text> : null}
              {view.tasks.map(t => (
                <Box key={t.run} gap="sm" flexWrap="wrap">
                  <Text color={t.passed ? 'success' : 'error'} bold>{t.passed ? '✓' : '✗'}</Text>
                  <Text bold>{t.run}</Text>
                  <Text color="suggestion">{t.mode}</Text>
                  <Text color={t.escalated ? 'warning' : 'planMode'}>{t.model}</Text>
                  <Text color="permission">US${t.usd ?? '?'}</Text>
                  {view.role === 'admin' ? <Text color="subtle">{t.client}</Text> : null}
                </Box>
              ))}
            </Box>
          </Box>
        ) : null}

        <Text color="subtle" dimColor>示範資料：模型（example/*）與費用都是 Monitor 示範模式合成的，只用公開示範權杖。</Text>
      </Box>
    )
    return (
      <Box flexDirection="column" gap="sm" paddingX={1}>
        <Box justifyContent="space-between" alignItems="center">
          <Text color="claude" bold size="heading">◆ MRC 控制</Text>
          <Text color={c.enabled ? 'success' : 'subtle'} bold>{c.enabled ? '● 啟用中' : '○ 已關閉'}</Text>
        </Box>
        <Box gap="sm">
          {tab('controls', '控制')}
          {tab('query', '查詢')}
        </Box>
        {prefs.tab === 'query' ? queryBody : controlsBody}
      </Box>
    )
  })
}
