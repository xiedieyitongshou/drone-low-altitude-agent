import { expect, test } from '@playwright/test'

const window = {rank: 1, window_id: 'b-window', recommendation_id: 'alternative-batch', location: '广州', location_id: 'B',
  start_time: '2099-08-18T15:00:00+08:00', end_time: '2099-08-18T17:00:00+08:00', duration_hours: 2,
  overall_decision: '适飞', risk_score: 0, reasons: ['窗口内小时均为适飞'], hourly_assessment: []}
const recommendation = (finished = false, taskVersion?: number) => ({
  request: {location: '深圳', task_id: taskVersion ? 'search-task' : null, task_version: taskVersion},
  recommendation: {strategy: {min_window_hours: 2, sort_rules: []}, recommended_windows: finished ? [window] : [], total_candidates: finished ? 1 : 0},
  search: {search_id: 'one-search', search_revision: finished ? 4 : 2, flow_status: finished ? 'finished' : 'awaiting_permission',
    outcome: finished ? 'found_alternative' : 'needs_clarification', allow_location_change: finished ? true : null,
    candidate_locations: [], alternative_search_count: finished ? 1 : 0, expires_at: '2099-08-18T14:00:00Z'},
  requires_clarification: !finished, message: finished ? '已找到备选地点满足条件的窗口。' : '原地点无窗口，是否允许换地点？',
})

test('recommendation asks once, preserves search identity, and restores final location on refresh', async ({page}) => {
  const submissions: Array<{path: string; body: Record<string, unknown>; key?: string}> = []
  let current = recommendation()
  await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'isolated-search'))
  await page.route('**/test-api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname.replace('/test-api', '')
    if (path === '/auth/me') return route.fulfill({json: {id: 'search-owner', username: 'owner', role: 'user', is_active: true}})
    if (req.method() === 'GET') return route.fulfill({json: current})
    submissions.push({path, body: req.postDataJSON(), key: req.headers()['idempotency-key']})
    if (path.endsWith('/continue')) current = recommendation(true)
    return route.fulfill({json: current})
  })
  await page.goto('/recommend')
  await page.getByRole('button', {name: '生成推荐', exact: true}).click()
  const continuation = page.locator('section.result-section').filter({has: page.getByRole('button', {name: '继续本次推荐'})}).last()
  await continuation.getByRole('combobox').selectOption('true')
  await continuation.getByRole('textbox').fill('广州, 佛山')
  await continuation.getByRole('button', {name: '继续本次推荐'}).click()
  await expect(page.getByText('已找到备选地点满足条件的窗口。', {exact: true})).toBeVisible()
  await expect(page.getByRole('button', {name: '继续本次推荐'})).toHaveCount(0)
  expect(submissions).toHaveLength(2)
  expect(submissions[1].path).toBe('/cruise/recommend/search/one-search/continue')
  expect(submissions[1].body.candidate_locations).toEqual(['广州', '佛山'])
  expect(submissions.every(s => Boolean(s.key))).toBe(true)
  await page.reload()
  await expect(page.getByText(/广州：2099-08-18T15:00:00/).first()).toBeVisible()
  expect(submissions).toHaveLength(2)
})

test('task selection sends the final batch and window identities and displays the applied location', async ({page}) => {
  let task = {id: 'search-task', version: 5, user_id: 'search-owner', title: '备选窗口任务', status: 'draft', location: '深圳',
    date: '2099-08-18', start_time: '14:00', end_time: '18:00', task_type: 'inspection', candidate_locations: ['广州'],
    selected_window: null as Record<string, unknown> | null, latest_request_id: null, latest_trace_id: null,
    created_at: '2099-08-17T00:00:00Z', updated_at: '2099-08-17T00:00:00Z', profile_context: {},
    metadata: {} as Record<string, unknown>, conversation_ids: [], request_ids: [], trace_ids: []}
  let selection: Record<string, unknown> | null = null
  await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'isolated-search'))
  await page.route('**/test-api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname.replace('/test-api', '')
    if (path === '/auth/me') return route.fulfill({json: {id: 'search-owner', username: 'owner', role: 'user', is_active: true}})
    if (path === '/tasks' && req.method() === 'GET') return route.fulfill({json: {items: [task], total: 1, page: 1, page_size: 10}})
    if (path === '/tasks/search-task' && req.method() === 'GET') return route.fulfill({json: task})
    if (path.endsWith('/recommend')) {
      const result = recommendation(true, 8)
      task = {...task, version: 8, metadata: {latest_recommendation: result}}
      return route.fulfill({json: result})
    }
    if (path.endsWith('/select-window')) {
      selection = req.postDataJSON()
      task = {...task, location: '广州', version: 9, status: 'scheduled', selected_window: window}
      return route.fulfill({json: task})
    }
    return route.abort()
  })
  await page.goto('/tasks')
  await page.getByRole('button', {name: /备选窗口任务/}).click()
  await page.getByRole('button', {name: '推荐窗口', exact: true}).click()
  const card = page.locator('article.window-card').filter({hasText: '广州'})
  await expect(card).toBeVisible()
  await card.getByRole('button', {name: '选择', exact: true}).click()
  await expect.poll(() => selection).toEqual({rank: 1, expected_version: 8, search_id: 'one-search', recommendation_id: 'alternative-batch', window_id: 'b-window'})
  await expect(page.locator('.mission-detail-panel')).toContainText('广州')
})

for (const found of [true, false]) {
  test(`task comparison ${found ? 'returns a feasible window directly' : 'continues once with a new location'}`, async ({page}) => {
    let task = {id: 'search-task', version: 5, user_id: 'search-owner', title: '任务比选演示', status: 'draft', location: '深圳',
      min_window_hours: 2, risk_policy: 'suitable_only', date: '2099-08-18', start_time: '14:00', end_time: '18:00',
      task_type: 'inspection', candidate_locations: ['广州'], selected_window: null as Record<string, unknown> | null,
      latest_request_id: null, latest_trace_id: null, created_at: '2099-08-17T00:00:00Z', updated_at: '2099-08-17T00:00:00Z',
      profile_context: {}, metadata: {} as Record<string, unknown>, conversation_ids: [], request_ids: [], trace_ids: []}
    const comparison = {request: {}, comparisons: [
      {rank: 1, location: '广州', available: true, feasible: found, overall_decision: found ? '适飞' : '禁飞'},
      {rank: 2, location: '深圳', available: true, feasible: false, overall_decision: '禁飞'},
    ], top_k_locations: [], recommended_location: null}
    let compareCalls = 0, continueCalls = 0
    let selection: Record<string, unknown> | null = null
    await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'isolated-compare'))
    await page.route('**/test-api/**', async route => {
      const req = route.request(), path = new URL(req.url()).pathname.replace('/test-api', '')
      if (path === '/auth/me') return route.fulfill({json: {id: 'search-owner', username: 'owner', role: 'user', is_active: true}})
      if (path === '/tasks' && req.method() === 'GET') return route.fulfill({json: {items: [task], total: 1, page: 1, page_size: 10}})
      if (path === '/tasks/search-task' && req.method() === 'GET') return route.fulfill({json: task})
      if (path.endsWith('/compare')) {
        compareCalls++
        expect(req.postDataJSON()).toEqual({expected_version: 5, min_window_hours: 2})
        expect(req.headers()['idempotency-key']).toBeTruthy()
        const result = {...recommendation(found, 6), comparison,
          search: {...recommendation(found, 6).search, search_kind: 'comparison', primary_locations: ['深圳', '广州'], alternative_search_count: 0}}
        task = {...task, version: 6, metadata: {latest_recommendation: result}}
        return route.fulfill({json: result})
      }
      if (path.endsWith('/recommend/continue')) {
        continueCalls++
        expect(req.postDataJSON().candidate_locations).toEqual(['中山'])
        expect(req.postDataJSON().expected_version).toBe(6)
        const result = {...recommendation(true, 7), comparison,
          recommendation: {...recommendation(true, 7).recommendation, recommended_windows: [{...window, location: '中山'}]}}
        task = {...task, version: 7, metadata: {latest_recommendation: result}}
        return route.fulfill({json: result})
      }
      if (path.endsWith('/select-window')) {
        selection = req.postDataJSON()
        task = {...task, version: task.version+1, status: 'scheduled', location: found ? '广州' : '中山', selected_window: {...window, location: found ? '广州' : '中山'}}
        return route.fulfill({json: task})
      }
      return route.abort()
    })
    await page.goto('/tasks')
    await page.getByRole('button', {name: /任务比选演示/}).click()
    await page.getByRole('button', {name: '比选任务地点', exact: true}).click()
    await expect(page.getByRole('heading', {name: '首轮任务地点比选结果'})).toBeVisible()
    if (!found) {
      const continuation = page.locator('section.result-section').filter({has: page.getByRole('button', {name: '继续本次推荐'})}).last()
      await expect(continuation).toContainText('本轮已检查：深圳、广州')
      await continuation.getByRole('combobox').selectOption('true')
      await continuation.getByRole('textbox').fill('中山')
      await continuation.getByRole('button', {name: '继续本次推荐'}).click()
    } else {
      await expect(page.getByRole('button', {name: '继续本次推荐'})).toHaveCount(0)
    }
    const chosen = found ? '广州' : '中山'
    await page.locator('article.window-card').filter({hasText: chosen}).getByRole('button', {name: '选择', exact: true}).click()
    await expect.poll(() => selection?.expected_version).toBe(found ? 6 : 7)
    await expect(page.locator('.mission-detail-panel')).toContainText(chosen)
    expect(compareCalls).toBe(1)
    expect(continueCalls).toBe(found ? 0 : 1)
  })
}

test('Agent displays task-comparison windows for a legacy response', async ({page}) => {
  await page.addInitScript(() => localStorage.setItem('drone_agent_access_token', 'isolated-compare'))
  await page.route('**/test-api/**', route => {
    const path = new URL(route.request().url()).pathname.replace('/test-api', '')
    if (path === '/auth/me') return route.fulfill({json: {id: 'search-owner', username: 'owner', role: 'user', is_active: true}})
    if (path === '/agent/query') return route.fulfill({json: {
      success: true, user_id: 'search-owner', session_id: 'compare-agent', intent: 'compare_task', parser_source: 'llm',
      target_endpoint: '/tasks/{task_id}/compare', parsed: {task_id: 'search-task'}, warnings: [], message: '已找到满足任务要求的窗口。',
      result: recommendation(true, 6), agent_runtime: {mode: 'legacy', status: 'completed'},
    }})
    return route.abort()
  })
  await page.goto('/agent')
  await page.getByRole('button', {name: '发送请求', exact: true}).click()
  await expect(page.getByRole('heading', {name: /首选窗口/})).toBeVisible()
  await expect(page.getByRole('region', {name: '本次理解的条件'})).toContainText('比选任务地点')
})
