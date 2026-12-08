import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'

async function openAgent(page: Page, status: 'consistent' | 'conflict' | 'unverified' | 'awaiting', actualPlace?: string) {
  const submissions: string[] = []
  await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'semantic-browser-fixture'))
  await page.route('**/test-api/**', async (route) => {
    const path = new URL(route.request().url()).pathname.replace('/test-api', '')
    if (path === '/auth/me') return route.fulfill({ json: { id: 'semantic-owner', username: 'owner', role: 'user', is_active: true } })
    if (path !== '/agent/query') return route.abort()
    submissions.push(route.request().postDataJSON().query)
    const awaiting = status === 'awaiting'
    const blocked = (status === 'conflict' && submissions.length === 1) || awaiting
    const current = awaiting ? 'unverified' : blocked ? 'conflict' : status === 'unverified' ? 'unverified' : 'consistent'
    return route.fulfill({ json: {
      success: !blocked, user_id: 'semantic-owner', session_id: 'semantic-browser', intent: 'evaluate',
      target_endpoint: '/cruise/evaluate', parser_source: 'llm', context_used: true,
      parsed: { ...(blocked ? {} : { location: '深圳' }), date: '2026-12-09', start_time: '14:00', end_time: '16:00', task_type: 'inspection' },
      message: blocked ? '地点需要核对，请重新明确。' : '已完成评估', warnings: [],
      agent_runtime: { status: blocked ? 'needs_clarification' : 'completed', mode: 'loop' },
      semantic_validation: {
        status: current, requires_clarification: blocked, reference_time: '2026-12-08T10:00:00+08:00',
        checks: [
          { field: 'location', value: blocked ? '广州' : '深圳', expected: awaiting ? null : '深圳', status: awaiting ? 'unverified' : blocked ? 'conflict' : 'consistent', source: 'rule', reason: awaiting ? 'awaiting_correction' : 'explicit_input', evidence: '深圳' },
          { field: 'date', value: '2026-12-09', expected: '2026-12-09', status: 'consistent', source: 'context', reason: 'inherited_field', evidence: '' },
          { field: 'start_time', value: '14:00', expected: current === 'unverified' ? null : '14:00', status: current === 'unverified' ? 'unverified' : 'consistent', source: 'rule', reason: current === 'unverified' ? 'rule_not_covered' : 'explicit_input', evidence: '' },
        ],
      },
      fallback: blocked ? { error_code: 'SEMANTIC_VALIDATION_REQUIRED', message: '地点需要核对' } : null,
      result: actualPlace ? { tool_results: { evaluate_flight_risk: { success: true, data: {
        request: { location: actualPlace, date: '2026-12-09', start_time: '14:00', end_time: '16:00', task_type: 'inspection' },
      } } } } : null,
    } })
  })
  await page.goto('/agent')
  return submissions
}

test('shows executed conditions and inherited values; editing does not send a request', async ({ page }) => {
  const submitted = await openAgent(page, 'consistent')
  await page.getByRole('button', { name: '发送请求', exact: true }).click()
  const panel = page.getByRole('region', { name: '本次理解的条件' })
  await expect(panel.getByText('本次实际使用的条件', { exact: true })).toBeVisible()
  await expect(panel.getByText('深圳', { exact: true })).toBeVisible()
  await expect(panel.getByText('巡检', { exact: true })).toBeVisible()
  await expect(panel.getByText('（继承条件）', { exact: true })).toBeVisible()
  await panel.getByRole('button', { name: '编辑原请求' }).click()
  await expect(page.getByRole('textbox', { name: '自然语言任务' })).toHaveValue(submitted[0])
  await expect(page.getByRole('textbox', { name: '自然语言任务' })).toBeFocused()
  expect(submitted).toHaveLength(1)
})

test('shows a blocked semantic conflict and accepts a separately submitted correction', async ({ page }) => {
  const submitted = await openAgent(page, 'conflict')
  await page.getByRole('button', { name: '发送请求', exact: true }).click()
  const panel = page.getByRole('region', { name: '本次理解的条件' })
  await expect(panel.getByText('待核对的条件（尚未执行）', { exact: true })).toBeVisible()
  await expect(panel.getByText(/模型为“广州”，规则识别为“深圳”/)).toBeVisible()
  await panel.getByRole('button', { name: '编辑原请求' }).click()
  await page.getByRole('textbox', { name: '自然语言任务' }).fill('地点是深圳，其他不变')
  await page.getByRole('button', { name: '发送请求', exact: true }).click()
  await expect(page.getByRole('region', { name: '本次理解的条件' }).first().getByText('本次实际使用的条件', { exact: true })).toBeVisible()
  expect(submitted).toHaveLength(2)
})

test('does not label uncovered conditions as verified and fits a mobile screen', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await openAgent(page, 'unverified')
  await page.getByRole('button', { name: '发送请求', exact: true }).click()
  const panel = page.getByRole('region', { name: '本次理解的条件' })
  await expect(panel.getByText('部分条件未验证', { exact: true })).toBeVisible()
  await expect(panel.getByText(/规则未覆盖，尚未验证/)).toBeVisible()
  const box = await panel.boundingBox()
  expect(box).not.toBeNull()
  expect(box!.x + box!.width).toBeLessThanOrEqual(391)
})

test('uses the business request rather than stale parsed fields for the executed summary', async ({ page }) => {
  await openAgent(page, 'consistent', '广州')
  await page.getByRole('button', { name: '发送请求', exact: true }).click()
  const panel = page.getByRole('region', { name: '本次理解的条件' })
  await expect(panel.getByText('广州', { exact: true })).toBeVisible()
  await expect(panel.getByText('深圳', { exact: true })).toHaveCount(0)
})

test('an unresolved condition stays blocked even when the overall status is unverified', async ({ page }) => {
  await openAgent(page, 'awaiting')
  await page.getByRole('button', { name: '发送请求', exact: true }).click()
  const panel = page.getByRole('region', { name: '本次理解的条件' })
  await expect(panel.getByText('待核对的条件（尚未执行）', { exact: true })).toBeVisible()
  await expect(panel.getByText(/请明确提供这个条件，不能仅回复确认或继续/)).toBeVisible()
})
