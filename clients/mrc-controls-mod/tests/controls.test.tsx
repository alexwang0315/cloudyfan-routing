import { expect, test } from 'claude-code/testing'
import type { On } from 'claude-code'

import { applyWords, monitorCandidates, monitorText, signals, statusText, tags } from '../hooks/register'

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
  expect(monitorText({ state: 'up', startedHere: true }, 18767)).toBe('Monitor 執行中（127.0.0.1:18767，由這個 mod 啟動）')
  expect(monitorText({ state: 'down' }, 18767)).toBe('Monitor 沒在執行')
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
