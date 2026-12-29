import { useEffect, useMemo, useState } from 'react'
import {
  suggestKnowledgeQuestions,
  createAdminKnowledge,
  getAdminKnowledgeRetrievalControl,
  listAdminKnowledge,
  listAdminKnowledgeIndexJobs,
  reindexAdminKnowledge,
  retryAdminKnowledge,
  setAdminKnowledgeRetrievalControl,
  updateAdminKnowledge,
  updateAdminKnowledgeStatus,
} from '../api/admin'
import type {
  KnowledgeCategory,
  KnowledgeDocument,
  KnowledgeDocumentPayload,
  KnowledgeIndexJob,
  KnowledgeRetrievalControl,
  KnowledgeReviewStatus,
  KnowledgeType,
  KnowledgeVisibility,
} from '../types/admin'

type FormState = {
  id?: string
  title: string
  content: string
  knowledge_type: KnowledgeType
  category: KnowledgeCategory | ''
  region: string
  province: string
  city: string
  task_types: string
  risk_tags: string
  warning_types: string
  warning_levels: string
  decision_scopes: string
  tags: string
  questions: string
  keywords: string
  visibility: KnowledgeVisibility
  tenant_id: string
  user_id: string
  version: string
  review_status: KnowledgeReviewStatus
  is_active: boolean
  effective_at: string
  expires_at: string
  source: string
  source_url: string
  metadata: string
}

const emptyForm: FormState = {
  title: '',
  content: '',
  knowledge_type: 'risk_advice',
  category: 'risk_advice',
  region: '',
  province: '',
  city: '',
  task_types: '',
  risk_tags: '',
  warning_types: '',
  warning_levels: '',
  decision_scopes: '',
  tags: '',
  questions: '',
  keywords: '',
  visibility: 'public',
  tenant_id: 'public',
  user_id: '',
  version: 'v1',
  review_status: 'draft',
  is_active: true,
  effective_at: '',
  expires_at: '',
  source: '',
  source_url: '',
  metadata: '{}',
}

export function AdminKnowledgePage() {
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([])
  const [jobs, setJobs] = useState<KnowledgeIndexJob[]>([])
  const [form, setForm] = useState<FormState>(emptyForm)
  const [page, setPage] = useState(1)
  const [total, setTotal] = useState(0)
  const [keyword, setKeyword] = useState('')
  const [knowledgeType, setKnowledgeType] = useState<KnowledgeType | ''>('')
  const [reviewStatus, setReviewStatus] = useState<KnowledgeReviewStatus | ''>('')
  const [isActive, setIsActive] = useState<boolean | ''>('')
  const [visibility, setVisibility] = useState<KnowledgeVisibility | ''>('')
  const [city, setCity] = useState('')
  const [indexDirty, setIndexDirty] = useState<boolean | ''>('')
  const [errorMessage, setErrorMessage] = useState('')
  const [successMessage, setSuccessMessage] = useState('')
  const [isLoading, setIsLoading] = useState(false)
  const [isSaving, setIsSaving] = useState(false)
  const [isReindexing, setIsReindexing] = useState(false)
  const [retrievalControl, setRetrievalControl] = useState<KnowledgeRetrievalControl | null>(null)
  const [maintenanceMessage, setMaintenanceMessage] = useState('知识检索已暂停，管理员正在维护知识库，请稍后重试。')
  const [isUpdatingControl, setIsUpdatingControl] = useState(false)

  useEffect(() => {
    void loadDocuments()
    void loadJobs()
    void loadRetrievalControl()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page])

  const automatic = retrievalControl?.automatic_index === true
  const latestJob = jobs[0]
  const indexLabels = {
    published: '已发布', pending: '同步中', retrying: '等待重试', scheduled: '未到生效时间',
    withdrawn: '已撤回', unapproved: '未通过审核', expired: '已过期',
  }
  useEffect(() => {
    if (!automatic || isSaving || isUpdatingControl || isReindexing) return
    const timer = window.setInterval(() => {
      if (document.hidden) return
      void loadDocuments(page, true)
      void loadJobs()
      void loadRetrievalControl(true)
    }, 4000)
    return () => window.clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [automatic, page, keyword, knowledgeType, reviewStatus, isActive, visibility, city, indexDirty,
    isSaving, isUpdatingControl, isReindexing])
  const totalPages = useMemo(() => Math.max(Math.ceil(total / 10), 1), [total])

  async function loadDocuments(nextPage = page, silent = false) {
    if (!silent) {
      setIsLoading(true)
      setErrorMessage('')
    }
    try {
      const response = await listAdminKnowledge({
        page: nextPage,
        page_size: 10,
        keyword: keyword.trim() || undefined,
        knowledge_type: knowledgeType,
        review_status: reviewStatus,
        is_active: isActive,
        visibility,
        city: city.trim() || undefined,
        index_dirty: indexDirty,
      })
      setDocuments(response.items)
      setTotal(response.total)
      if (!silent) setPage(response.page)
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '加载知识列表失败')
    } finally {
      if (!silent) setIsLoading(false)
    }
  }

  async function loadJobs() {
    try {
      const response = await listAdminKnowledgeIndexJobs(1, 5)
      setJobs(response.items)
    } catch {
      setJobs([])
    }
  }

  async function loadRetrievalControl(silent = false) {
    try {
      const control = await getAdminKnowledgeRetrievalControl()
      setRetrievalControl(control)
      if (!silent) setMaintenanceMessage(control.message)
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '加载检索状态失败')
    }
  }

  async function handleMaintenanceChange() {
    if (!retrievalControl) return
    setIsUpdatingControl(true)
    setErrorMessage('')
    setSuccessMessage('')
    try {
      const control = await setAdminKnowledgeRetrievalControl(!retrievalControl.paused, maintenanceMessage)
      setRetrievalControl(control)
      setSuccessMessage(control.paused ? '全部知识检索已暂停，需由管理员手动恢复。' : '知识检索已恢复，单条撤回限制继续有效。')
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '更新检索状态失败')
    } finally {
      setIsUpdatingControl(false)
    }
  }

  async function handleSave() {
    setIsSaving(true)
    setErrorMessage('')
    setSuccessMessage('')
    try {
      const payload = buildPayload(form)
      const saved = form.id
        ? await updateAdminKnowledge(form.id, payload)
        : await createAdminKnowledge(payload)
      setForm(toFormState(saved))
      setSuccessMessage(automatic ? '已保存。审核通过且生效后自动更新索引。' : '知识已保存，待发布；撤回和权限收紧立即生效。')
      await loadDocuments(1)
      await loadRetrievalControl()
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '保存知识失败')
    } finally {
      setIsSaving(false)
    }
  }

  async function handleStatusChange(
    document: KnowledgeDocument,
    payload: { review_status?: KnowledgeReviewStatus; is_active?: boolean },
  ) {
    setErrorMessage('')
    setSuccessMessage('')
    try {
      const updated = await updateAdminKnowledgeStatus(document.id, {
        ...payload,
        index_dirty: true,
      })
      setDocuments((current) => current.map((item) => (item.id === updated.id ? updated : item)))
      if (form.id === updated.id) {
        setForm(toFormState(updated))
      }
      setSuccessMessage(payload.is_active === false ? '该知识已立即撤回，其他知识继续提供检索。'
        : automatic ? '状态已保存，符合条件的知识将自动同步。' : '知识状态已保存，启用或审核通过后需发布更新。')
      await loadRetrievalControl()
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '更新知识状态失败')
    }
  }

  async function handleReindex() {
    setIsReindexing(true)
    setErrorMessage('')
    setSuccessMessage('')
    try {
      const job = await reindexAdminKnowledge()
      setJobs((current) => [job, ...current.filter((item) => item.id !== job.id)].slice(0, 5))
      await loadDocuments()
      await loadJobs()
      await loadRetrievalControl()
      if (job.status === 'success') {
        setSuccessMessage(`新版已发布：${job.document_count} 条知识。${job.error_message || ''}`)
      } else if (job.status === 'running' || job.status === 'pending') {
        setSuccessMessage('新版已切换，发布状态正在自动恢复，请稍后刷新查看结果。撤回和暂停限制保持有效。')
      } else {
        setErrorMessage(`发布失败，当前已发布版本继续使用，撤回限制保持有效。${job.error_message || ''}`)
      }
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '重建索引失败')
    } finally {
      setIsReindexing(false)
    }
  }

  async function handleRetry(id: string) {
    setErrorMessage('')
    setSuccessMessage('')
    try {
      await retryAdminKnowledge(id)
      setSuccessMessage('已安排重试，处理结果将自动刷新。')
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : '重试失败')
    }
  }

  return (
    <section className="page-card admin-page admin-knowledge-page">
      <div className="page-header">
        <div>
          <h2>RAG 知识库管理</h2>
          <p>{automatic ? 'PostgreSQL 自动索引已开启。保存后旧版本立即停止检索，审核通过且生效后自动同步。'
            : '普通修改发布成功后生效；紧急撤回立即停止使用对应知识。'}</p>
        </div>
        <button type="button" onClick={() => void handleReindex()} disabled={isReindexing}>
          {isReindexing ? '发布中...' : automatic ? '全量重建索引' : '发布知识更新'}
        </button>
      </div>

      <div className="admin-index-status admin-retrieval-control">
        <div>
          <span>知识检索</span>
          <strong>{retrievalControl ? (retrievalControl.paused ? '全部暂停' : '正常提供') : '状态加载中'}</strong>
          <small>已撤回 {retrievalControl?.withdrawn_count ?? 0} 条；发布更新不会自动恢复全局暂停。</small>
        </div>
        <label>
          <span>暂停期间向用户显示的提示</span>
          <input value={maintenanceMessage} maxLength={300} onChange={(event) => setMaintenanceMessage(event.target.value)} />
        </label>
        <button type="button" className="secondary-button" disabled={!retrievalControl || isUpdatingControl} onClick={() => void handleMaintenanceChange()}>
          {isUpdatingControl ? '处理中...' : retrievalControl?.paused ? '恢复全部检索' : '暂停全部检索'}
        </button>
      </div>

      <div className="admin-index-status">
        <div>
          <span>最近索引任务</span>
          <strong>{latestJob ? latestJob.status : '暂无任务'}</strong>
          <small>
            {latestJob
              ? `${latestJob.index_type} / docs ${latestJob.document_count} / chunks ${latestJob.chunk_count}`
              : '创建或审核知识后可发布更新'}
          </small>
        </div>
        <div>
          <span>待发布知识</span>
          <strong>{automatic ? retrievalControl?.pending_count : documents.filter((item) => item.index_dirty).length}</strong>
          <small>{automatic ? `全库统计，含 ${retrievalControl?.retry_count ?? 0} 条等待重试` : '当前页 index_dirty=true 的数量'}</small>
        </div>
      </div>

      <form
        className="agent-form admin-filter-form"
        onSubmit={(event) => {
          event.preventDefault()
          void loadDocuments(1)
        }}
      >
        <label>
          <span>关键词</span>
          <input value={keyword} onChange={(event) => setKeyword(event.target.value)} />
        </label>
        <label>
          <span>知识类型</span>
          <select value={knowledgeType} onChange={(event) => setKnowledgeType(event.target.value as KnowledgeType | '')}>
            <option value="">全部</option>
            <option value="risk_advice">risk_advice</option>
            <option value="sop">sop</option>
            <option value="policy_hint">policy_hint</option>
            <option value="faq">faq</option>
          </select>
        </label>
        <label>
          <span>审核状态</span>
          <select value={reviewStatus} onChange={(event) => setReviewStatus(event.target.value as KnowledgeReviewStatus | '')}>
            <option value="">全部</option>
            <option value="draft">draft</option>
            <option value="approved">approved</option>
            <option value="rejected">rejected</option>
            <option value="expired">expired</option>
          </select>
        </label>
        <label>
          <span>启用状态</span>
          <select value={isActive === '' ? '' : String(isActive)} onChange={(event) => setIsActive(toBooleanFilter(event.target.value))}>
            <option value="">全部</option>
            <option value="true">启用</option>
            <option value="false">禁用</option>
          </select>
        </label>
        <label>
          <span>可见性</span>
          <select value={visibility} onChange={(event) => setVisibility(event.target.value as KnowledgeVisibility | '')}>
            <option value="">全部</option>
            <option value="public">public</option>
            <option value="tenant">tenant</option>
            <option value="private">private</option>
          </select>
        </label>
        <label>
          <span>城市</span>
          <input value={city} onChange={(event) => setCity(event.target.value)} />
        </label>
        <label>
          <span>索引状态</span>
          <select value={indexDirty === '' ? '' : String(indexDirty)} onChange={(event) => setIndexDirty(toBooleanFilter(event.target.value))}>
            <option value="">全部</option>
            <option value="true">待发布</option>
            <option value="false">{automatic ? '无待同步任务' : '已发布'}</option>
          </select>
        </label>
        <div className="form-actions">
          <button type="submit" disabled={isLoading}>
            {isLoading ? '查询中...' : '查询知识'}
          </button>
        </div>
      </form>

      {errorMessage ? <div className="error-panel">{errorMessage}</div> : null}
      {successMessage ? <div className="success-panel">{successMessage}</div> : null}

      <div className="admin-knowledge-layout">
        <div className="admin-table-wrapper">
          <table className="admin-table admin-knowledge-table">
            <thead>
              <tr>
                <th>标题</th>
                <th>状态</th>
                <th>范围</th>
                <th>有效期</th>
                <th>来源</th>
                <th>索引</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {documents.map((document) => (
                <tr key={document.id}>
                  <td>
                    <strong>{document.title}</strong>
                    <small>{document.knowledge_type} / {document.version}</small>
                    {Array.isArray(document.metadata?.topic_tags) && <small>{document.metadata.topic_tags.join(' · ')}</small>}
                  </td>
                  <td>
                    <StatusBadge value={document.review_status} />
                    <span>{document.is_active ? '启用' : '禁用'}</span>
                  </td>
                  <td>
                    <span>{document.visibility}</span>
                    <small>{[document.province, document.city].filter(Boolean).join(' / ') || document.tenant_id}</small>
                  </td>
                  <td>
                    <small>{document.effective_at || '未设置开始'}</small>
                    <small>{document.expires_at || '未设置过期'}</small>
                  </td>
                  <td>
                    <span>{document.source || '-'}</span>
                    <small>{document.source_url || '-'}</small>
                  </td>
                  <td>
                    <span className={document.index_dirty ? 'dirty-index' : 'clean-index'}>
                      {document.index_status ? indexLabels[document.index_status] : document.index_dirty ? '待发布' : '已发布'}
                      {document.index_status === 'retrying' && `（已失败 ${document.index_attempts} 次）`}
                    </span>
                  </td>
                  <td>
                    <div className="admin-action-row">
                      {automatic && document.index_status === 'retrying' && (
                        <button type="button" className="secondary-button" onClick={() => void handleRetry(document.id)}>
                          立即重试
                        </button>
                      )}
                      <button type="button" className="secondary-button" onClick={() => setForm(toFormState(document))}>
                        编辑
                      </button>
                      <button
                        type="button"
                        className="secondary-button"
                        onClick={() => void handleStatusChange(document, { is_active: !document.is_active })}
                      >
                        {document.is_active ? '立即撤回' : automatic ? '启用' : '启用（待发布）'}
                      </button>
                      <button
                        type="button"
                        className="secondary-button"
                        onClick={() => void handleStatusChange(document, { review_status: 'approved' })}
                      >
                        审核通过
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
              {!documents.length ? (
                <tr>
                  <td colSpan={7}>暂无知识记录。</td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>

        <KnowledgeEditor
          form={form}
          isSaving={isSaving}
          onChange={setForm}
          onReset={() => setForm(emptyForm)}
          onSave={() => void handleSave()}
        />
      </div>

      <div className="pagination-row">
        <button
          type="button"
          className="secondary-button"
          disabled={page <= 1 || isLoading}
          onClick={() => setPage((current) => Math.max(current - 1, 1))}
        >
          上一页
        </button>
        <span>
          共 {total} 条 / {page} / {totalPages}
        </span>
        <button
          type="button"
          className="secondary-button"
          disabled={page >= totalPages || isLoading}
          onClick={() => setPage((current) => current + 1)}
        >
          下一页
        </button>
      </div>

      <section className="result-section">
        <h3>最近索引任务</h3>
        <div className="admin-table-wrapper">
          <table className="admin-table">
            <thead>
              <tr>
                <th>任务 ID</th>
                <th>状态</th>
                <th>索引类型</th>
                <th>文档/切片</th>
                <th>触发人</th>
                <th>完成时间</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((job) => (
                <tr key={job.id}>
                  <td>{job.id}</td>
                  <td><StatusBadge value={job.status} /><small>{job.error_message}</small></td>
                  <td>{job.index_type}</td>
                  <td>{job.document_count} / {job.chunk_count}</td>
                  <td>{job.triggered_by_user_id || '-'}</td>
                  <td>{job.finished_at || job.updated_at}</td>
                </tr>
              ))}
              {!jobs.length ? (
                <tr>
                  <td colSpan={6}>暂无索引任务。</td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
      </section>
    </section>
  )
}

function questionLines(text: string) {
  return [...new Set(text.split(/\r?\n/).map(q => q.trim()).filter(Boolean))]
}

function tagList(text: string) {
  return [...new Set(splitCsv(text.replaceAll('，', ',')))]
}

function KnowledgeEditor({
  form,
  isSaving,
  onChange,
  onReset,
  onSave,
}: {
  form: FormState
  isSaving: boolean
  onChange: (next: FormState) => void
  onReset: () => void
  onSave: () => void
}) {
  const [generating, setGenerating] = useState(false)
  const [preview, setPreview] = useState<{ source: string, questions: string[], error?: string }>()
  const source = JSON.stringify([form.id, form.title, form.content])
  const tags = tagList(form.tags)
  const questions = questionLines(form.questions)
  async function generate() {
    setGenerating(true)
    setPreview(undefined)
    try {
      setPreview({ source, questions: await suggestKnowledgeQuestions(form.title, form.content) })
    } catch {
      setPreview({ source, questions: [], error: '生成失败，请检查模型配置或稍后重试。仍可手动填写。' })
    } finally {
      setGenerating(false)
    }
  }
  return (
    <form
      className="knowledge-editor"
      onSubmit={(event) => {
        event.preventDefault()
        onSave()
      }}
    >
      <div className="knowledge-editor-header">
        <h3>{form.id ? '编辑知识' : '新增知识'}</h3>
        <button type="button" className="secondary-button" onClick={onReset}>
          清空
        </button>
      </div>
      <label>
        <span>标题</span>
        <input value={form.title} onChange={(event) => onChange({ ...form, title: event.target.value })} required />
      </label>
      <label>
        <span>内容</span>
        <textarea value={form.content} onChange={(event) => onChange({ ...form, content: event.target.value })} required />
      </label>
      <label>
        <span>主题标签 · 最多 12 个</span>
        <input value={form.tags} placeholder="选择下方标签，或输入自定义标签，用逗号分隔"
          onChange={event => onChange({ ...form, tags: event.target.value })} />
      </label>
      <div className="knowledge-options">
        {['政策', '知识', '规章制度', '操作流程', '常见问题'].map(tag => (
          <button type="button" key={tag} aria-pressed={tags.includes(tag)}
            onClick={() => onChange({ ...form, tags: (tags.includes(tag)
              ? tags.filter(t => t !== tag) : [...tags, tag]).join('，') })}>{tag}</button>
        ))}
      </div>
      <label>
        <span>口语问法 · 每行一句（{questions.length}/10）</span>
        <textarea placeholder="例如：风太大了还能巡检吗？" value={form.questions}
          onChange={event => onChange({ ...form, questions: event.target.value })} />
      </label>
      <small>生成时会将标题和正文发送给已配置的模型。点击候选问法添加，可继续编辑，保存后生效。</small>
      <div className="knowledge-options">
        <button type="button" className="secondary-button" onClick={generate}
          disabled={generating || isSaving || !form.content.trim() || form.content.length > 12000 || form.title.length > 500}>
          {generating ? '生成中…' : 'AI 生成问法'}
        </button>
        {(form.content.length > 12000 || form.title.length > 500) && <small>生成限标题 500 字、正文 12000 字</small>}
        {preview?.source === source && (preview.error || preview.questions.map(q => (
          <button type="button" key={q} disabled={questions.includes(q) || questions.length >= 10}
            onClick={() => onChange({ ...form, questions: [...questions, q].join('\n') })}>
            {questions.includes(q) ? '已添加' : '＋'} {q}
          </button>
        )))}
      </div>
      <div className="knowledge-editor-grid">
        <label>
          <span>知识类型</span>
          <select value={form.knowledge_type} onChange={(event) => onChange({ ...form, knowledge_type: event.target.value as KnowledgeType })}>
            <option value="risk_advice">risk_advice</option>
            <option value="sop">sop</option>
            <option value="policy_hint">policy_hint</option>
            <option value="faq">faq</option>
          </select>
        </label>
        <label>
          <span>分类</span>
          <select value={form.category} onChange={(event) => onChange({ ...form, category: event.target.value as KnowledgeCategory | '' })}>
            <option value="">未设置</option>
            <option value="risk_advice">risk_advice</option>
            <option value="warning_advice">warning_advice</option>
            <option value="task_advice">task_advice</option>
            <option value="execution_advice">execution_advice</option>
          </select>
        </label>
        <label>
          <span>审核状态</span>
          <select value={form.review_status} onChange={(event) => onChange({ ...form, review_status: event.target.value as KnowledgeReviewStatus })}>
            <option value="draft">draft</option>
            <option value="approved">approved</option>
            <option value="rejected">rejected</option>
            <option value="expired">expired</option>
          </select>
        </label>
        <label>
          <span>可见性</span>
          <select value={form.visibility} onChange={(event) => onChange({ ...form, visibility: event.target.value as KnowledgeVisibility })}>
            <option value="public">public</option>
            <option value="tenant">tenant</option>
            <option value="private">private</option>
          </select>
        </label>
      </div>
      <div className="knowledge-editor-grid">
        <TextInput label="区域" value={form.region} onChange={(value) => onChange({ ...form, region: value })} />
        <TextInput label="省份" value={form.province} onChange={(value) => onChange({ ...form, province: value })} />
        <TextInput label="城市" value={form.city} onChange={(value) => onChange({ ...form, city: value })} />
        <TextInput label="租户" value={form.tenant_id} onChange={(value) => onChange({ ...form, tenant_id: value })} />
      </div>
      <div className="knowledge-editor-grid">
        <TextInput label="任务类型" value={form.task_types} onChange={(value) => onChange({ ...form, task_types: value })} />
        <TextInput label="risk_tags" value={form.risk_tags} onChange={(value) => onChange({ ...form, risk_tags: value })} />
        <TextInput label="warning_types" value={form.warning_types} onChange={(value) => onChange({ ...form, warning_types: value })} />
        <TextInput label="关键词" value={form.keywords} onChange={(value) => onChange({ ...form, keywords: value })} />
      </div>
      <div className="knowledge-editor-grid">
        <TextInput label="warning_levels" value={form.warning_levels} onChange={(value) => onChange({ ...form, warning_levels: value })} />
        <TextInput label="decision_scopes" value={form.decision_scopes} onChange={(value) => onChange({ ...form, decision_scopes: value })} />
        <TextInput label="版本" value={form.version} onChange={(value) => onChange({ ...form, version: value })} />
        <TextInput label="所属用户" value={form.user_id} onChange={(value) => onChange({ ...form, user_id: value })} />
      </div>
      <div className="knowledge-editor-grid">
        <TextInput label="生效时间" value={form.effective_at} onChange={(value) => onChange({ ...form, effective_at: value })} />
        <TextInput label="过期时间" value={form.expires_at} onChange={(value) => onChange({ ...form, expires_at: value })} />
        <TextInput label="来源" value={form.source} onChange={(value) => onChange({ ...form, source: value })} />
        <TextInput label="来源 URL" value={form.source_url} onChange={(value) => onChange({ ...form, source_url: value })} />
      </div>
      <label>
        <span>其他元数据 JSON</span>
        <textarea value={form.metadata} onChange={(event) => onChange({ ...form, metadata: event.target.value })} />
      </label>
      <label className="checkbox-label">
        <input
          type="checkbox"
          checked={form.is_active}
          onChange={(event) => onChange({ ...form, is_active: event.target.checked })}
        />
        <span>启用知识</span>
      </label>
      <div className="form-actions">
        <button type="submit" disabled={isSaving}>
          {isSaving ? '保存中...' : '保存知识'}
        </button>
      </div>
    </form>
  )
}

function TextInput({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return (
    <label>
      <span>{label}</span>
      <input value={value} onChange={(event) => onChange(event.target.value)} />
    </label>
  )
}

function StatusBadge({ value }: { value: string }) {
  return <span className={`knowledge-status-badge knowledge-status-${value}`}>{value}</span>
}

function toBooleanFilter(value: string): boolean | '' {
  return value === '' ? '' : value === 'true'
}

function toFormState(document: KnowledgeDocument): FormState {
  const { topic_tags, spoken_questions, ...other } = document.metadata ?? {}
  return {
    id: document.id,
    title: document.title,
    content: document.content,
    knowledge_type: document.knowledge_type,
    category: document.category ?? '',
    region: document.region ?? '',
    province: document.province ?? '',
    city: document.city ?? '',
    task_types: document.task_types.join(', '),
    risk_tags: document.risk_tags.join(', '),
    warning_types: document.warning_types.join(', '),
    warning_levels: document.warning_levels.join(', '),
    decision_scopes: document.decision_scopes.join(', '),
    tags: Array.isArray(topic_tags) ? topic_tags.join('，') : '',
    questions: Array.isArray(spoken_questions) ? spoken_questions.join('\n') : '',
    keywords: document.keywords.join(', '),
    visibility: document.visibility,
    tenant_id: document.tenant_id,
    user_id: document.user_id ?? '',
    version: document.version,
    review_status: document.review_status,
    is_active: document.is_active,
    effective_at: document.effective_at ?? '',
    expires_at: document.expires_at ?? '',
    source: document.source ?? '',
    source_url: document.source_url ?? '',
    metadata: JSON.stringify(other, null, 2),
  }
}

function buildPayload(form: FormState): KnowledgeDocumentPayload {
  const metadata = JSON.parse(form.metadata || '{}')
  if (!metadata || typeof metadata !== 'object' || Array.isArray(metadata)) throw new Error('其他元数据必须是 JSON 对象')
  const tags = tagList(form.tags)
  const questions = questionLines(form.questions)
  if (tags.length > 12 || tags.some(t => t.length > 32)) throw new Error('最多 12 个标签，每个不超过 32 字')
  if (questions.length > 10 || questions.some(q => q.length > 120)) throw new Error('最多 10 个问法，每个不超过 120 字')
  if (tags.length) metadata.topic_tags = tags
  if (questions.length) metadata.spoken_questions = questions
  return {
    title: form.title.trim(),
    content: form.content.trim(),
    knowledge_type: form.knowledge_type,
    category: form.category || null,
    region: nullableText(form.region),
    province: nullableText(form.province),
    city: nullableText(form.city),
    task_types: splitCsv(form.task_types),
    risk_tags: splitCsv(form.risk_tags),
    warning_types: splitCsv(form.warning_types),
    warning_levels: splitCsv(form.warning_levels),
    decision_scopes: splitCsv(form.decision_scopes),
    keywords: splitCsv(form.keywords),
    visibility: form.visibility,
    tenant_id: form.tenant_id.trim() || 'public',
    user_id: nullableText(form.user_id),
    version: form.version.trim() || 'v1',
    review_status: form.review_status,
    is_active: form.is_active,
    index_dirty: true,
    effective_at: nullableText(form.effective_at),
    expires_at: nullableText(form.expires_at),
    source: nullableText(form.source),
    source_url: nullableText(form.source_url),
    metadata,
  }
}

function splitCsv(value: string) {
  return value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function nullableText(value: string) {
  const trimmed = value.trim()
  return trimmed ? trimmed : null
}
