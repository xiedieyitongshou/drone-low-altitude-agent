import { useState } from 'react'
import type { RecommendationRequest, RecommendationResponse, SearchContinuation } from '../types/recommendation'

export function RecommendationSearchFields({value, onChange}: {value: RecommendationRequest; onChange: (value: RecommendationRequest) => void}) {
  return <>
    <label><span>开始时间（可选，与结束时间一起填写）</span><input type="time" value={value.start_time ?? ''} onChange={e => onChange({...value, start_time: e.target.value || null})} /></label>
    <label><span>结束时间</span><input type="time" value={value.end_time ?? ''} onChange={e => onChange({...value, end_time: e.target.value || null})} /></label>
    <label><span>可接受风险</span><select value={value.risk_policy ?? 'non_prohibited'} onChange={e => onChange({...value, risk_policy: e.target.value as RecommendationRequest['risk_policy']})}><option value="non_prohibited">适飞与慎飞（标明风险）</option><option value="suitable_only">只接受适飞</option></select></label>
    <LocationFields permission={value.allow_location_change ?? null} candidates={value.candidate_locations ?? []}
      onChange={(allow_location_change, candidate_locations) => onChange({...value, allow_location_change, candidate_locations})} />
  </>
}

export function LocationFields({permission, candidates, onChange, comparison = false}: {permission: boolean | null; candidates: string[]; onChange: (permission: boolean | null, candidates: string[]) => void; comparison?: boolean}) {
  const [text, setText] = useState(candidates.join(', '))
  return <>
    <label><span>{comparison ? '本轮比选无可行方案时是否允许检查新地点' : '原地点无窗口时是否允许搜索其他地点'}</span><select value={permission === null ? '' : String(permission)} onChange={e => onChange(e.target.value === '' ? null : e.target.value === 'true', candidates)}><option value="">届时询问我</option><option value="true">允许搜索候选地点</option><option value="false">不允许换地点</option></select></label>
    <label><span>{comparison ? '尚未检查的备选地点（最多 3 个）' : '候选地点（最多 3 个，逗号分隔）'}</span><input value={text} onChange={e => {setText(e.target.value); onChange(permission, e.target.value.split(/[,，、]/).map(s => s.trim()).filter(Boolean))}} /></label>
  </>
}

export function RecommendationContinuation({result, onContinue}: {result: RecommendationResponse; onContinue: (payload: SearchContinuation) => Promise<void>}) {
  const [permission, setPermission] = useState<boolean | null>(result.search?.allow_location_change ?? null)
  const [candidates, setCandidates] = useState(result.search?.candidate_locations ?? [])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const search = result.search
  if (!search) return null
  return <section className="result-section">
    <p role="status">{result.message}</p>
    {search.primary_locations && <p>本轮已检查：{search.primary_locations.join('、')}</p>}
    {search.range_start && <p>实际评估范围：{search.range_start} 至 {search.range_end}</p>}
    {result.location_results?.filter(r => r.status === 'unavailable').map(r => <p key={r.location}>{r.location}：{r.message || '本次未完成判断'}</p>)}
    {result.requires_clarification && <>
      <LocationFields comparison={search.search_kind === 'comparison'} permission={permission} candidates={candidates} onChange={(p, c) => {setPermission(p); setCandidates(c)}} />
      <button type="button" disabled={busy || permission === null || candidates.length > 3} onClick={async () => {
        setBusy(true); setError('')
        try { await onContinue({search_revision: search.search_revision, allow_location_change: permission, candidate_locations: candidates}) }
        catch (e) {setError(e instanceof Error ? e.message : '继续推荐失败，请刷新确认状态')}
        finally {setBusy(false)}
      }}>{busy ? '搜索中…' : '继续本次推荐'}</button>
    </>}
    {error && <p role="alert">{error}</p>}
  </section>
}
