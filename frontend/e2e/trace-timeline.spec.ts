import { expect, test } from '@playwright/test'
import type { Page, Route } from '@playwright/test'

async function openHistory(page: Page, delayFirst = false) {
  let held: Route | undefined
  const conversation = (id: string) => ({
    conversation_id: id, query: `记录${id}`, message: `摘要${id}`, success: true, context_used: false,
    intent: 'evaluate', parser_source: 'rule', created_at: '2026-12-01T00:00:00Z', parsed: {},
    response: { agent_runtime: { trace_id: `trace-${id}`, mode: 'loop', status: 'completed' } },
  })
  const trace = (id: string) => ({
    trace_id: `trace-${id}`, run_id: `run-${id}`, event_count: 1,
    events: [{ id: 1, trace_id: `trace-${id}`, run_id: `run-${id}`, event_type: 'final_response',
      message: `执行详情${id}`, metadata: {}, occurred_at: '2026-12-01T00:00:00Z', created_at: '2026-12-01T00:00:01Z' }],
  })
  await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'isolated-trace-browser-test'))
  await page.route('**/test-api/**', async (route) => {
    const path = new URL(route.request().url()).pathname.replace('/test-api', '')
    if (path === '/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', role: 'user', is_active: true } })
    if (path === '/agent/conversations') return route.fulfill({ json: { items: ['A', 'B'].map(conversation), total: 2, page: 1, page_size: 10 } })
    if (path.startsWith('/agent/conversations/')) return route.fulfill({ json: conversation(path.split('/').at(-1)!) })
    if (path === '/agent/traces/trace-A' && delayFirst) {
      held = route
      return
    }
    if (path.startsWith('/agent/traces/')) return route.fulfill({ json: trace(path.endsWith('A') ? 'A' : 'B') })
    return route.abort()
  })
  await page.goto('/history')
  await page.getByRole('button', { name: /记录A/ }).click()
  await page.getByRole('button', { name: 'trace_id: trace-A', exact: true }).click()
  return { releaseFirst: async () => held?.fulfill({ json: trace('A') }), held: () => held }
}

test('switching trace identity clears the previous timeline', async ({ page }) => {
  await openHistory(page)
  await expect(page.getByText('执行详情A', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: /记录B/ }).click()
  await expect(page.getByRole('button', { name: 'trace_id: trace-B', exact: true })).toBeVisible()
  await expect(page.getByText('执行详情A', { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'trace_id: trace-B', exact: true }).click()
  await expect(page.getByText('执行详情B', { exact: true })).toBeVisible()
})

test('a late previous trace cannot replace the selected trace', async ({ page }) => {
  const api = await openHistory(page, true)
  await expect.poll(() => Boolean(api.held())).toBe(true)
  await page.getByRole('button', { name: /记录B/ }).click()
  await page.getByRole('button', { name: 'trace_id: trace-B', exact: true }).click()
  await expect(page.getByText('执行详情B', { exact: true })).toBeVisible()
  const oldResponse = page.waitForResponse('**/agent/traces/trace-A')
  await api.releaseFirst()
  await oldResponse
  await expect(page.getByText('执行详情B', { exact: true })).toBeVisible()
  await expect(page.getByText('执行详情A', { exact: true })).toHaveCount(0)
})
