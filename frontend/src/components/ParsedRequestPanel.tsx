import type { AgentQueryResponse, JsonValue } from '../types/agent'

const fields: Record<string, string> = {
  location: '地点', locations: '候选地点', date: '日期', start_time: '开始时间',
  end_time: '结束时间', task_type: '任务类型', task_id: '任务编号', window_rank: '窗口序号',
  scan_hours: '查询时长（小时）', city: '适用城市', as_of: '适用日期',
}
const intents: Record<string, string> = {
  evaluate: '评估飞行条件', recommend: '推荐飞行窗口', compare: '比较候选地点',
  create_task: '创建任务', evaluate_task: '评估任务', recommend_task: '推荐任务窗口', compare_task: '比选任务地点',
  select_task_window: '选择任务窗口', preflight_check_task: '执行前复核',
  knowledge: '查询知识', history: '查询历史', explain: '解释规则',
}
const taskTypes: Record<string, string> = { cruise: '巡航', inspection: '巡检', survey: '测绘', hover: '悬停' }
const statuses = { consistent: '已覆盖项一致', conflict: '解析存在冲突', unverified: '部分条件未验证' }

function showField(field: string, value: JsonValue | undefined) {
  const text = show(value)
  return field === 'intent' ? intents[text] ?? text : field === 'task_type' ? taskTypes[text] ?? text : text
}

function show(value: JsonValue | undefined): string {
  if (value === undefined || value === null || value === '') return '未提供'
  if (Array.isArray(value)) return value.map(show).join('、')
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

function object(value: JsonValue | undefined): Record<string, JsonValue> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : undefined
}

function executionConditions(response: AgentQueryResponse) {
  const toolResults = object(response.result?.tool_results)
  const payloads = [response.result, ...Object.values(toolResults ?? {}).map((item) => object(item)?.data)]
    .map((item) => object(item))
  const request = payloads.map((item) => object(item?.request)).find(Boolean)
  const task = payloads.find((item) => item?.id && item?.location)
  const actual = request ?? task
  const values = { ...response.parsed, ...actual }
  // Task actions resolve their conditions from the database. Do not present
  // unrelated cached flight fields as parameters used by that action.
  if (response.intent.endsWith('_task') && response.intent !== 'create_task' && !actual) {
    return { task_id: values.task_id, window_rank: values.window_rank }
  }
  if (response.intent === 'select_task_window' && !actual) {
    return { task_id: values.task_id, window_rank: values.window_rank }
  }
  return values
}

export function ParsedRequestPanel({ response, onCorrect }: {
  response: AgentQueryResponse
  onCorrect: () => void
}) {
  const validation = response.semantic_validation
  const blocked = Boolean(validation?.requires_clarification)
  const sources = response.agent_runtime?.context_merge?.field_sources
  const conditions: Record<string, JsonValue | undefined> = executionConditions(response)
  const shown = Object.entries(fields).filter(([key]) => conditions[key] !== undefined && conditions[key] !== null)
  return (
    <section className={`parsed-request-panel ${blocked ? 'conflict' : ''}`} aria-label="本次理解的条件">
      <div className="parsed-request-heading">
        <strong>{blocked ? '待核对的条件（尚未执行）' : response.success ? '本次实际使用的条件' : '本次理解的条件'}</strong>
        <span>{validation ? statuses[validation.status] : response.parser_source === 'llm' ? '未提供语义校验记录' : '规则解析条件'}</span>
      </div>
      <dl className="parsed-request-fields">
        <div><dt>操作</dt><dd>{intents[response.intent] ?? response.intent}</dd></div>
        {shown.map(([key, label]) => {
          const check = validation?.checks.find((item) => item.field === key)
          const source = check?.source === 'context' ? '继承条件'
            : sources?.[key] === 'profile' ? '个人默认' : sources?.[key] === 'default' ? '系统默认'
              : sources?.[key] === 'session' ? '继承条件' : null
          return <div key={key}><dt>{label}</dt><dd>
            {key === 'task_type' ? taskTypes[show(conditions[key])] ?? show(conditions[key]) : show(conditions[key])}
            {source && <small>（{source}）</small>}
          </dd></div>
        })}
      </dl>
      {validation && <ul className="semantic-checks">
        {validation.checks.map((check) => <li key={check.field}>
          <strong>{check.field === 'intent' ? '操作' : fields[check.field] ?? check.field}：</strong>
          {check.reason === 'new_task_context_not_allowed' ? '新建任务未明确该条件，不能沿用上次任务，需要核对'
            : check.reason === 'awaiting_correction' ? '请明确提供这个条件，不能仅回复确认或继续'
            : check.status === 'conflict'
            ? `模型为“${showField(check.field, check.value)}”，${check.source === 'context' ? '历史条件' : '规则识别'}为“${showField(check.field, check.expected)}”，需要核对`
            : check.reason === 'ambiguous_input' ? '原文存在歧义，需要明确'
              : check.status === 'unverified' ? '规则未覆盖，尚未验证'
                : check.source === 'context' ? '与继承条件一致' : '与规则识别一致'}
        </li>)}
      </ul>}
      <button type="button" className="secondary-button" onClick={onCorrect}>编辑原请求</button>
      <p className="parsed-request-note">请核对上述条件。编辑后需再次发送；已经完成的操作不会自动撤销。</p>
    </section>
  )
}
