import { expect, test } from '@playwright/test'

test('task selection carries its batch and disables old choices', async ({ page }) => {
  const queries: string[] = []
  await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'task-fixture'))
  await page.route('**/test-api/**', async route => {
    const path = new URL(route.request().url()).pathname.replace('/test-api', '')
    if (path === '/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', role: 'user', is_active: true } })
    if (path !== '/agent/query') return route.abort()
    const input = route.request().postDataJSON()
    queries.push(input.query)
    const pending = queries.length === 1
    return route.fulfill({ json: {
      success: !pending, user_id: 'owner', session_id: input.session_id, intent: 'evaluate_task',
      target_endpoint: '/agent/query', parser_source: 'rule', context_used: true, parsed: {}, warnings: [],
      message: pending ? '请确认任务' : '已评估深圳湾',
      agent_runtime: { status: pending ? 'needs_clarification' : 'completed', mode: 'loop' },
      fallback: pending ? { page: '/tasks', task_choices: { batch: '123456789abc', items: [
        { id: 'a', title: '巡检一', location: '深圳湾', date: '2027-02-01', start: '08:00', end: '10:00' },
      ] } } : null,
    } })
  })
  await page.goto('/agent')
  await page.locator('textarea').first().fill('重评深圳巡检任务')
  await page.getByRole('button', { name: '发送请求' }).click()
  const task = page.getByRole('button', { name: /巡检一/ })
  await expect(page.getByRole('link', { name: '打开任务单' })).toHaveAttribute('href', '/tasks')
  await task.click()
  await expect(page.getByText('已评估深圳湾').first()).toBeVisible()
  await expect(task).toBeDisabled()
  expect(queries).toEqual(['重评深圳巡检任务', '第1个任务#123456789abc'])
})
