import { expect, test } from 'claude-code/testing'
import type { On } from 'claude-code'

import { applyWords, clientSettingsLine, monitorCandidates, monitorText, signals, statusText, tags } from '../hooks/register'
import { toView, viewLines } from '../hooks/query'

test('the panel settings become the same tags the skill reads', async () => {
  expect(tags({ risk: 'high', route: 'path2', escalation: 'off', max_usd: '0.50', setting: 'sonnet-xhigh' })).toEqual([
    '#高風險',
    '#路徑二',
    '#模型 sonnet-xhigh',
    '#不升級',
    '#上限 0.50',
  ])
  expect(tags({ enabled: true })).toEqual([])
})

test('/mrc words set and clear one control', async () => {
  expect(applyWords({}, ['風險', '高'])).toEqual({ risk: 'high' })
  expect(applyWords({ risk: 'high', route: 'path2' }, ['路徑', '自動'])).toEqual({ risk: 'high' })
  expect(applyWords({}, ['上限', '0.5'])).toEqual({ max_usd: '0.5' })
  expect(typeof applyWords({}, ['上限', '-1'])).toBe('string')
  expect(typeof applyWords({}, ['顏色', '紅'])).toBe('string')
})

test('risk checklist and status line', async () => {
  expect(signals('明天對外發布新聞稿給客戶')).toEqual(['對外發布', '牽涉客戶'])
  expect(signals('把 1 加 1')).toEqual([])
  expect(statusText({ risk: 'high' }, { line: '本題：開放題／x／高風險／約 US$0.11', total: null })).toBe(
    'MRC｜高風險／自動分流／模型 自動／自動升級／上限 無｜本題：開放題／x／高風險／約 US$0.11',
  )
})

test('Monitor is looked for upward from the session folder, or at the configured path', async () => {
  expect(monitorCandidates('/a/b/cloudyfan-mrc', '')).toEqual([
    '/a/b/cloudyfan-mrc/cloudyfan-monitor',
    '/a/b/cloudyfan-monitor',
    '/a/cloudyfan-monitor',
  ])
  expect(monitorCandidates('/x/cloudyfan-monitor', '')[0]).toBe('/x/cloudyfan-monitor')
  expect(monitorCandidates('/a/b', '/opt/cloudyfan-monitor/')).toEqual(['/opt/cloudyfan-monitor'])
  expect(monitorText({ state: 'up', startedHere: true }, 18777)).toBe('Monitor 執行中（127.0.0.1:18777，由這個 mod 啟動）')
  expect(monitorText({ state: 'down' }, 18777)).toBe('Monitor 沒在執行')
})

test('/mrc monitor reports a Monitor that is not running', async ($, on) => {
  await engine(on)
  on('http.fetch', () => {
    throw new Error('connection refused')
  })
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const out = await $.command.run(mrc('monitor'))
  expect('text' in out && out.text).toContain('Monitor 沒在執行')
  const bad = await $.command.run(mrc('monitor 重開'))
  expect('text' in bad && bad.text).toContain('用法')
})

const COMPOSER = { kind: 'composer' } as const
const mrc = (args: string) => ({ command: 'mrc', args, origin: COMPOSER, presentation: { isFullscreen: false, columns: 80 } })
const typed = (text: string) => ({ text, wait: false, origin: COMPOSER })

async function engine(on: On) {
  on('command.register', () => ({ value: { command: 'mrc' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('prompt.submit', (_, e) => ({ text: e.text, context: e.context }))
}

test('a risky prompt is held for the person to decide; a set risk passes with context', async ($, on) => {
  await engine(on)
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run(mrc(''))

  const held = await $.prompt.submit(typed('明天對外發布新聞稿'))
  expect('drop' in held && held.drop).toContain('對外發布')

  await $.command.run(mrc('風險 高'))
  const sent = await $.prompt.submit(typed('明天對外發布新聞稿'))
  expect('text' in sent && sent.context?.some(c => c.includes('#高風險'))).toBe(true)
})

test('with the controls off, prompts pass untouched', async ($, on) => {
  await engine(on)
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const sent = await $.prompt.submit(typed('刪除這個檔案'))
  expect('text' in sent && sent.text).toBe('刪除這個檔案')
  expect('text' in sent && (sent.context ?? []).length).toBe(0)
})

const TASK = (run: string, client: string, tiers: string[], pass = true) => ({
  run, client, mode: 'cloudyfan', status: 'passed', final_pass: pass, known_api_usd: '0.0012', created: Number(run.slice(-3)),
  path: tiers.map(tier => ({ tier, models: [`example/${tier}`], passed: true })),
})
const SNAPSHOT = (tasks: unknown[], clients: unknown[]) => ({
  demo: true, tasks, clients,
  summary: { tasks: tasks.length, passed: tasks.length, failed: 0, in_progress: 0, escalated: 1, first_rate: 0.5, final_rate: 1, known_api_usd: '0.0024' },
})

test('a Monitor snapshot becomes the query view the panel draws', async () => {
  const snapshot = SNAPSHOT([TASK('demo-001', 'agent', ['open_source']), TASK('demo-002', 'agent', ['open_source', 'mid'])],
    [{ id: 'agent', label: 'Agent / SDK', stats: { completed: 2, known_api_usd: '0.0024' } }])
  const view = toView('admin', null, snapshot, null, 0)
  expect(view.tasks.map(t => t.run)).toEqual(['demo-002', 'demo-001'])
  expect(view.tasks[0]?.escalated).toBe(true)
  expect(view.tasks[0]?.model).toBe('mid：example/mid')
  expect(view.clients).toEqual([{ id: 'agent', label: 'Agent / SDK', completed: 2, usd: '0.0024' }])
  expect(viewLines(view)[0]).toContain('管理端（全部客戶）｜示範資料：2 題')
  const mine = toView('client', 'agent', snapshot, { clients: [{ id: 'agent', balance_usd: '1', charges_usd: '0.5' }] }, 0)
  expect(mine.clients).toEqual([])
  expect(mine.balance).toEqual({ balance: '1', charges: '0.5' })
})

function fakeMonitor(on: On, seen: string[]) {
  const reply = (body: unknown, status = 200) => ({ value: { status, ok: status < 400, headers: {}, text: JSON.stringify(body) } })
  on('http.fetch', (_, e) => {
    const auth = e.init?.headers?.Authorization ?? ''
    seen.push(`${new URL(e.url).pathname} ${auth}`)
    const path = new URL(e.url).pathname
    if (path === '/demo/session') return reply({ demo: true, token: 'operator-demo' })
    if (path === '/monitor/snapshot') return auth === 'Bearer operator-demo'
      ? reply(SNAPSHOT([TASK('demo-001', 'agent', ['high']), TASK('demo-002', 'batch', ['high'])], []))
      : reply({ error: { code: 'unauthorized' } }, 401)
    if (path === '/v1/monitor') return reply(SNAPSHOT([TASK('demo-001', 'agent', ['high'])], []))
    if (path === '/v1/billing') return reply({ clients: [{ id: 'agent', balance_usd: '0', charges_usd: '0' }] })
    return reply({ error: { code: 'endpoint_not_supported' } }, 404)
  })
}

test('/mrc 查詢 reads everything as admin and only its own data as a client', async ($, on) => {
  await engine(on)
  const seen: string[] = []
  fakeMonitor(on, seen)
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const admin = await $.command.run(mrc('查詢 管理端'))
  expect('text' in admin && admin.text).toContain('管理端（全部客戶）｜示範資料：2 題')
  expect(seen).toContain('/monitor/snapshot Bearer operator-demo')
  const client = await $.command.run(mrc('查詢 客戶端 agent'))
  expect('text' in client && client.text).toContain('客戶端 Agent / SDK｜示範資料：1 題')
  expect(seen).toContain('/v1/monitor Bearer local-demo-agent-client-token-not-real')
  expect('text' in client && client.text).toContain('目前的 MRC 控制設定：已關閉')
  expect('text' in admin && admin.text).not.toContain('目前的 MRC 控制設定')
  expect(seen.filter(s => s.startsWith('/monitor/snapshot')).length).toBe(1)
  const bad = await $.command.run(mrc('查詢 老闆'))
  expect('text' in bad && bad.text).toContain('用法')
})

test('a client sees the panel settings it would send next', async () => {
  expect(clientSettingsLine({})).toBe('目前的 MRC 控制設定：已關閉（送題不帶覆寫）')
  expect(clientSettingsLine({ enabled: true, risk: 'high', escalation: 'off' })).toBe(
    '目前的 MRC 控制設定：高風險／自動分流／模型 自動／不升級／上限 無',
  )
})
