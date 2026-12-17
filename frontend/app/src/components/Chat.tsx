import { useEffect, useRef, useState } from 'react'
import type { ChangeEvent, KeyboardEvent } from 'react'
import { ApiError, createEscalation, diagnoseStream, errorMessage, isAbortError, submitFeedback } from '../api'
import { IMAGE_ACCEPT, IMAGE_PRIVACY_NOTICE, validateImageFile } from '../lib/image'
import type {
  Appliance,
  Citation,
  DiagnoseRequest,
  DiagnoseResponse,
  EscalationInput,
  FeedbackInput,
  FeedbackRating,
  HistoryInput,
  NodeEventData,
  RetrievalEventData,
  SafetyEventData,
  SafetyLevel,
  SseEvent,
  TokenEventData,
  ToolEventData,
} from '../types'

interface LevelInfo {
  text: string
  badge: string
  lamp: string
}

const LEVEL: Record<SafetyLevel, LevelInfo> = {
  green: { text: '可安全自修', badge: '绿 · 可安全自修', lamp: 'bg-safe-green' },
  yellow: { text: '谨慎操作 · 需断电', badge: '黄 · 谨慎操作', lamp: 'bg-safe-yellow' },
  red: { text: '必须联系专业师傅', badge: '红 · 必须找师傅', lamp: 'bg-safe-red' },
}

const SOURCE_LABEL: Record<string, string> = {
  fault_code: '故障码库',
  manual: '维修手册',
}

// 完整静态类名（Tailwind 无法识别动态拼接的类名）
const BADGE: Record<SafetyLevel, string> = {
  green: 'bg-safe-green-bg text-safe-green',
  yellow: 'bg-safe-yellow-bg text-safe-yellow',
  red: 'bg-safe-red-bg text-safe-red',
}

const NODE_STATUS: Record<string, string> = {
  diagnose: '正在分析症状并检索证据…',
  ask_user: '正在整理需要补充的问题…',
  grounding_check: '正在核验诊断证据…',
  safety_review: '正在进行安全审查…',
  memory_write: '正在更新长期记忆…',
}

function levelInfo(level?: string | null): LevelInfo {
  if (level === 'green' || level === 'yellow' || level === 'red') return LEVEL[level]
  if (level) return { text: level, badge: level, lamp: 'bg-line' }
  return { text: '安全等级待确认', badge: '待确认', lamp: 'bg-line' }
}

function badgeClass(level?: string | null): string {
  if (level === 'green' || level === 'yellow' || level === 'red') return BADGE[level]
  return 'bg-brand-soft text-ink-soft'
}

interface DiagnoseReport {
  brand: string
  model: string
  category: string
  diagnosis: string
  safety_level: string
  safety_check?: string
  hypotheses: string[]
  citations: Citation[]
  evidence_status?: string
  handoff_recommended?: boolean
  run_id?: string
  trace_id?: string
  thread_id?: string
  symptom?: string
  category_en?: string
}

interface ApplianceOption {
  label: string
  applianceId: number
}

interface AgentMessage {
  id: number
  type: 'agent'
  text: string
  status?: string
  streaming?: boolean
  cancelled?: boolean
}

interface UserMessage {
  id: number
  type: 'user'
  text: string
  img?: string | null
}

interface QuestionMessage {
  id: number
  type: 'question'
  text: string
  options: ApplianceOption[]
  answered: boolean
}

interface ReportMessage {
  id: number
  type: 'report'
  report: DiagnoseReport
}

type ChatMessage = AgentMessage | UserMessage | QuestionMessage | ReportMessage

interface ChatProps {
  appliances: Appliance[]
  selected: Appliance | null
  onSelect: (id: number) => void
  onDiagnosed: (data: HistoryInput) => void | Promise<void>
}

// 把 FileReader 的 dataUrl 拆成 media_type 和纯 base64（后端要的是不含前缀的 base64）
function parseDataUrl(dataUrl: string): { media_type: string; base64: string } | null {
  const m = dataUrl.match(/^data:([^;]+);base64,(.+)$/)
  return m ? { media_type: m[1], base64: m[2] } : null
}

function describeRequestError(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof TypeError) return '网络异常，请确认后端服务已启动'
  return errorMessage(error, '请求失败，请稍后重试')
}

interface FeedbackViewState {
  rating: FeedbackRating | null
  message: string
  error?: boolean
}

interface EscalationViewState {
  status: 'idle' | 'submitting' | 'done' | 'error'
  message: string
}

function ReportFeedback({ report }: { report: DiagnoseReport }) {
  const [feedback, setFeedback] = useState<FeedbackViewState>({ rating: null, message: '' })
  const [feedbackBusy, setFeedbackBusy] = useState(false)
  const [escalation, setEscalation] = useState<EscalationViewState>({ status: 'idle', message: '' })
  const urgent = Boolean(
    report.handoff_recommended ||
      report.safety_level === 'red' ||
      report.evidence_status === 'insufficient',
  )

  async function sendRating(rating: FeedbackRating) {
    if (feedback.rating || feedbackBusy) return
    setFeedbackBusy(true)
    try {
      const payload: FeedbackInput = {
        rating,
        run_id: report.run_id || null,
        trace_id: report.trace_id || null,
        thread_id: report.thread_id || null,
        safety_level: report.safety_level,
        evidence_status: report.evidence_status || '',
        symptom: report.symptom || '',
        diagnosis: report.diagnosis,
        brand: report.brand,
        category: report.category_en || 'refrigerator',
        model: report.model,
      }
      const res = await submitFeedback(payload)
      setFeedback({
        rating,
        message:
          rating === 'resolved'
            ? '感谢反馈，已记录为“已解决”。'
            : `已记录为“未解决”，已进入 bad case 待审池${res.bad_case_id ? `（#${res.bad_case_id}）` : ''}。`,
      })
    } catch (e) {
      setFeedback({ rating: null, message: `反馈提交失败：${describeRequestError(e)}`, error: true })
    } finally {
      setFeedbackBusy(false)
    }
  }

  async function requestEscalation() {
    if (escalation.status === 'submitting' || escalation.status === 'done') return
    setEscalation({ status: 'submitting', message: '' })
    try {
      const payload: EscalationInput = {
        run_id: report.run_id || null,
        trace_id: report.trace_id || null,
        thread_id: report.thread_id || null,
        reason: urgent ? '高风险或证据不足，申请人工售后' : '用户主动申请人工售后',
        safety_level: report.safety_level,
        evidence_status: report.evidence_status || '',
      }
      const res = await createEscalation(payload)
      setEscalation({
        status: 'done',
        message: `已提交转人工售后申请（#${res.escalation_id}，状态：${res.status}）。`,
      })
    } catch (e) {
      setEscalation({ status: 'error', message: `转人工提交失败：${describeRequestError(e)}` })
    }
  }

  const feedbackDisabled = feedback.rating !== null || feedbackBusy
  const escalationDisabled = escalation.status === 'submitting' || escalation.status === 'done'

  return (
    <div className="border-t border-line px-4 py-3 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-ink-soft">这次诊断有帮助吗？</span>
        <button
          type="button"
          onClick={() => void sendRating('resolved')}
          disabled={feedbackDisabled}
          className="rounded-full border border-line bg-panel px-3 py-1 font-semibold text-ink transition-colors hover:border-brand hover:text-brand-deep disabled:cursor-not-allowed disabled:opacity-50"
        >
          {feedbackBusy && feedback.rating === null ? '提交中…' : '已解决'}
        </button>
        <button
          type="button"
          onClick={() => void sendRating('unresolved')}
          disabled={feedbackDisabled}
          className="rounded-full border border-line bg-panel px-3 py-1 font-semibold text-ink transition-colors hover:border-safe-red hover:text-safe-red disabled:cursor-not-allowed disabled:opacity-50"
        >
          未解决
        </button>
        <button
          type="button"
          onClick={() => void requestEscalation()}
          disabled={escalationDisabled}
          className={
            urgent
              ? 'rounded-full border border-safe-red bg-safe-red-bg px-3 py-1 font-semibold text-safe-red transition-colors hover:bg-safe-red hover:text-white disabled:cursor-not-allowed disabled:opacity-50'
              : 'rounded-full border border-line bg-panel px-3 py-1 font-semibold text-ink-soft transition-colors hover:border-brand hover:text-brand-deep disabled:cursor-not-allowed disabled:opacity-50'
          }
        >
          {escalation.status === 'submitting' ? '提交中…' : urgent ? '建议转人工售后' : '转人工售后'}
        </button>
        {urgent && (
          <span className="rounded-full bg-safe-red-bg px-2.5 py-1 font-semibold text-safe-red">
            高风险或证据不足，建议联系官方售后
          </span>
        )}
      </div>
      {feedback.message && (
        <p className={`mt-2 ${feedback.error ? 'text-safe-red' : 'text-ink-soft'}`}>{feedback.message}</p>
      )}
      {escalation.message && (
        <p className={`mt-1 ${escalation.status === 'error' ? 'text-safe-red' : 'text-ink-soft'}`}>
          {escalation.message}
        </p>
      )}
    </div>
  )
}

export default function Chat({ appliances, selected, onSelect, onDiagnosed }: ChatProps) {
  const [messages, setMessages] = useState<ChatMessage[]>([
    { id: 0, type: 'agent', text: '你好，我是家电医生。先在左侧选中要诊断的家电，然后描述问题。' },
  ])
  const [threadId, setThreadId] = useState<string | null>(null)
  const [input, setInput] = useState('')
  const [img, setImg] = useState<string | null>(null)
  const [imgError, setImgError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const bodyRef = useRef<HTMLDivElement | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const streamMsgIdRef = useRef<number | null>(null)
  const nextIdRef = useRef(1)
  const activeSymptomRef = useRef('')

  const makeId = () => nextIdRef.current++

  // 切换诊断对象时，作废上一轮多轮会话，并中止进行中的流
  useEffect(() => {
    abortRef.current?.abort()
    setThreadId(null)
    activeSymptomRef.current = ''
  }, [selected?.id])

  // 组件卸载时中止流，避免卸载后 setState / 泄漏连接
  useEffect(() => {
    return () => {
      abortRef.current?.abort()
    }
  }, [])

  useEffect(() => {
    const el = bodyRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages])

  const pushAgent = (text: string, extra: Partial<Pick<AgentMessage, 'status' | 'streaming' | 'cancelled'>> = {}): number => {
    const id = makeId()
    setMessages((prev) => [...prev, { id, type: 'agent', text, ...extra }])
    return id
  }

  const pushUser = (text: string, imgDataUrl?: string | null) => {
    const id = makeId()
    setMessages((prev) => [...prev, { id, type: 'user', text, ...(imgDataUrl ? { img: imgDataUrl } : {}) }])
  }

  const pushQuestion = (text: string, options: ApplianceOption[]) => {
    const id = makeId()
    setMessages((prev) => [...prev, { id, type: 'question', text, options, answered: false }])
  }

  const pushReport = (report: DiagnoseReport) => {
    const id = makeId()
    setMessages((prev) => [...prev, { id, type: 'report', report }])
  }

  const updateAgentMessage = (
    id: number,
    patch: Partial<Pick<AgentMessage, 'text' | 'status' | 'streaming' | 'cancelled'>>,
  ) => {
    setMessages((prev) =>
      prev.map((m) => (m.id === id && m.type === 'agent' ? { ...m, ...patch } : m)),
    )
  }

  function handleDone(done: DiagnoseResponse, streamId: number, accumulated: string) {
    if (done.status === 'need_info') {
      setThreadId(done.thread_id)
      const question = done.question ? String(done.question) : accumulated || '请补充更多信息'
      updateAgentMessage(streamId, { text: question, streaming: false, status: undefined })
      return
    }
    if (!selected) return
    setThreadId(null)
    const report: DiagnoseReport = {
      brand: selected.brand,
      model: selected.model,
      category: selected.category,
      diagnosis: done.diagnosis || '',
      safety_level: done.safety_level || 'yellow',
      safety_check: done.safety_check || undefined,
      hypotheses: done.hypotheses || [],
      citations: done.citations || [],
      evidence_status: done.evidence_status || undefined,
      handoff_recommended:
        done.handoff_recommended ??
        (done.safety_level === 'red' || done.evidence_status === 'insufficient'),
      run_id: done.run_id,
      trace_id: done.trace?.trace_id,
      thread_id: done.thread_id,
      symptom: activeSymptomRef.current || '',
      category_en: selected.category_en || 'refrigerator',
    }
    activeSymptomRef.current = ''
    // 流式占位消息替换为最终报告卡，避免重复展示
    setMessages((prev) => prev.filter((m) => m.id !== streamId))
    pushReport(report)
    const info = levelInfo(report.safety_level)
    void onDiagnosed({
      brand: `${report.brand}${report.category}`,
      model: report.model,
      level: report.safety_level,
      issue: info.text || report.safety_level,
      detail: report.diagnosis || report.hypotheses.join('；') || '（未给出结论）',
    })
  }

  async function send() {
    const v = input.trim()
    if ((!v && !img) || busy) return
    setInput('')
    const imgDataUrl = img
    setImg(null)
    setImgError(null)
    pushUser(v || '（仅图片）', imgDataUrl)

    if (!selected) {
      // 未选家电：询问是哪台
      pushAgent('先确认一下：你要诊断的是哪台家电？')
      pushQuestion(
        '请选择要诊断的家电：',
        appliances.map((a) => ({ label: `${a.brand} ${a.model}`, applianceId: a.id })),
      )
      return
    }

    // 拆图片为 media_type + base64（仅首次提问携带）
    const imgFields: Pick<DiagnoseRequest, 'image_base64' | 'media_type'> = {}
    if (imgDataUrl) {
      const p = parseDataUrl(imgDataUrl)
      if (p) {
        imgFields.image_base64 = p.base64
        imgFields.media_type = p.media_type
      }
    }

    const requestPayload: DiagnoseRequest = threadId
      ? { thread_id: threadId, answer: v }
      : {
          brand: selected.brand,
          category: selected.category_en || 'refrigerator',
          model: selected.model,
          symptom: v,
          ...imgFields,
        }
    if (!threadId) {
      // 记录本次会话的首轮症状，供报告反馈/ bad case 快照使用（多轮回答不覆盖首轮）
      activeSymptomRef.current = v
    }

    const controller = new AbortController()
    abortRef.current = controller
    setBusy(true)
    setCancelling(false)

    const streamId = pushAgent('', { streaming: true, status: '正在连接诊断服务…' })
    streamMsgIdRef.current = streamId
    let accumulated = ''
    let donePayload: DiagnoseResponse | null = null

    const onEvent = (event: SseEvent) => {
      switch (event.event) {
        case 'node_start': {
          const data = event.data as NodeEventData
          const status = data.node ? NODE_STATUS[data.node] : undefined
          if (status) updateAgentMessage(streamId, { status })
          break
        }
        case 'tool': {
          const data = event.data as ToolEventData
          if (data.tool === 'lookup_fault_code') {
            updateAgentMessage(streamId, { status: '正在查询故障码…' })
          } else if (data.tool === 'rag_retrieve') {
            updateAgentMessage(streamId, { status: '正在检索知识库…' })
          }
          break
        }
        case 'retrieval': {
          const data = event.data as RetrievalEventData
          const hits = typeof data.hits === 'number' ? data.hits : 0
          updateAgentMessage(streamId, {
            status: data.sufficient
              ? `已找到相关证据（${hits} 条）`
              : '未检索到充分证据，将保守作答',
          })
          break
        }
        case 'safety': {
          const data = event.data as SafetyEventData
          const text = levelInfo(data.safety_level).text
          updateAgentMessage(streamId, { status: `安全审查完成：${text}` })
          break
        }
        case 'token': {
          const data = event.data as TokenEventData
          const chunk = typeof data.text === 'string' ? data.text : ''
          if (chunk) {
            accumulated += chunk
            updateAgentMessage(streamId, { text: accumulated, status: '正在生成诊断结果…' })
          }
          break
        }
        case 'done': {
          donePayload = event.data as unknown as DiagnoseResponse
          break
        }
        case 'error':
          // diagnoseStream 会将流内 error 事件转换为 ApiError 抛出
          break
        default:
          break
      }
    }

    try {
      await diagnoseStream(requestPayload, { signal: controller.signal, onEvent })
      if (donePayload) {
        handleDone(donePayload, streamId, accumulated)
      } else {
        updateAgentMessage(streamId, {
          text: '请求失败：诊断流未返回最终结果。',
          streaming: false,
          status: undefined,
        })
      }
    } catch (e) {
      if (isAbortError(e)) {
        updateAgentMessage(streamId, {
          text: accumulated ? `${accumulated}\n\n（已取消本次诊断）` : '已取消本次诊断。',
          streaming: false,
          status: undefined,
          cancelled: true,
        })
      } else {
        updateAgentMessage(streamId, {
          text: `请求失败：${describeRequestError(e)}`,
          streaming: false,
          status: undefined,
        })
      }
    } finally {
      if (abortRef.current === controller) abortRef.current = null
      if (streamMsgIdRef.current === streamId) streamMsgIdRef.current = null
      setBusy(false)
      setCancelling(false)
    }
  }

  function cancelStream() {
    const controller = abortRef.current
    if (!controller) return
    setCancelling(true)
    const streamId = streamMsgIdRef.current
    if (streamId !== null) updateAgentMessage(streamId, { status: '正在取消…' })
    controller.abort()
  }

  function answerAppliance(msgId: number, opt: ApplianceOption) {
    setMessages((prev) =>
      prev.map((m) => (m.id === msgId && m.type === 'question' ? { ...m, answered: true } : m)),
    )
    pushUser(opt.label)
    onSelect(opt.applianceId)
    const a = appliances.find((x) => x.id === opt.applianceId)
    if (a) pushAgent(`已选择「${a.brand} ${a.model}」。请描述遇到的问题。`)
  }

  const onPickImage = (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0]
    if (!f) return
    const check = validateImageFile(f)
    if (!check.ok) {
      setImg(null)
      setImgError(check.message)
      e.target.value = ''
      return
    }
    setImgError(null)
    const reader = new FileReader()
    reader.onload = () => {
      if (typeof reader.result === 'string') setImg(reader.result)
    }
    reader.readAsDataURL(f)
    e.target.value = ''
  }

  const onInputKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
      e.preventDefault()
      void send()
    }
  }

  return (
    <section className="flex min-h-[560px] flex-1 flex-col rounded-card border border-line bg-panel">
      <div className="border-b border-line px-5 py-3.5 text-sm font-bold">
        提问诊断
        <span className="ml-2 text-xs font-normal text-ink-soft">文字或照片描述你的冰箱问题</span>
      </div>

      {/* 当前诊断对象 */}
      <div className="border-b border-line bg-brand-soft px-5 py-2 text-xs">
        {selected ? (
          <span>
            正在诊断：<b className="text-brand-deep">{selected.brand} {selected.model}</b>
            <span className="ml-2 text-ink-soft">（{selected.category} · {selected.warranty}）</span>
          </span>
        ) : (
          <span className="text-ink-soft">尚未选择家电 —— 提问时我会先询问，或到左侧「我的家电」点击选中。</span>
        )}
      </div>

      <div ref={bodyRef} className="flex flex-1 flex-col gap-3.5 overflow-y-auto px-5 py-5">
        {messages.map((m) => {
          if (m.type === 'user') {
            return (
              <div key={m.id} className="max-w-[78%] self-end rounded-xl rounded-br-sm bg-brand px-4 py-2.5 text-sm text-white">
                {m.text}
                {m.img && <img src={m.img} alt="上传" className="mt-2 max-w-[180px] rounded-lg" />}
              </div>
            )
          }
          if (m.type === 'agent') {
            return (
              <div key={m.id} className="max-w-[78%] self-start rounded-xl rounded-bl-sm border border-line bg-brand-soft px-4 py-2.5 text-sm">
                <div className="whitespace-pre-wrap">
                  {m.text || (m.streaming ? '正在思考…' : '')}
                </div>
                {m.status && <p className="mt-1 text-xs text-ink-soft">{m.status}</p>}
              </div>
            )
          }
          if (m.type === 'question') {
            return (
              <div key={m.id} className="max-w-[78%] self-start">
                <div className="rounded-xl rounded-bl-sm border border-line bg-brand-soft px-4 py-2.5 text-sm">{m.text}</div>
                <div className="mt-2 flex flex-wrap gap-2">
                  {m.options.map((opt, oi) => (
                    <button
                      key={oi}
                      disabled={m.answered}
                      onClick={() => answerAppliance(m.id, opt)}
                      className="rounded-full border border-brand px-3.5 py-1.5 text-[13px] text-brand-deep transition-colors hover:bg-brand hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>
            )
          }
          if (m.type === 'report') {
            const r = m.report
            const L = levelInfo(r.safety_level)
            const badgeCls = badgeClass(r.safety_level)
            return (
              <div key={m.id} className="w-full max-w-[92%] self-start overflow-hidden rounded-card border border-line">
                <div className="flex items-center gap-3 border-b border-line bg-brand-soft px-4 py-3.5">
                  <div className="text-[11px] uppercase tracking-wider text-ink-soft">
                    诊断报告
                    <b className="mt-0.5 block text-[15px] font-bold tracking-normal text-ink">
                      {r.brand} {r.model} · {r.category}
                    </b>
                  </div>
                  <div className="ml-auto flex items-center gap-1.5 text-xs font-semibold">
                    <span className={`h-3 w-3 rounded-full shadow ${L.lamp}`}></span>
                    {L.text}
                  </div>
                </div>
                <div className="flex items-start gap-2.5 px-4 py-3.5 text-[13px]">
                  <span className={`shrink-0 rounded-full px-3 py-0.5 text-xs font-bold ${badgeCls}`}>
                    {L.badge}
                  </span>
                  <span>{r.diagnosis || (r.hypotheses.length > 0 ? '下面给出可能的原因' : '（未给出诊断结论）')}</span>
                </div>
                {(r.hypotheses.length > 0 || r.safety_check || r.citations.length > 0) && (
                  <div className="px-4 pb-4 text-sm">
                    {r.hypotheses.length > 0 && (
                      <>
                        <h4 className="mb-1.5 text-xs font-semibold text-ink-soft">可能原因</h4>
                        <ul className="list-disc pl-5">
                          {r.hypotheses.map((h, hi) => (
                            <li key={hi} className="mb-1">{h}</li>
                          ))}
                        </ul>
                      </>
                    )}
                    {r.safety_check && (
                      <>
                        <h4 className="mb-1.5 mt-3 text-xs font-semibold text-ink-soft">安全审查</h4>
                        <p className="text-[13px] text-safe-red">{r.safety_check}</p>
                      </>
                    )}
                    {r.citations.length > 0 && (
                      <>
                        <h4 className="mb-1.5 mt-3 text-xs font-semibold text-ink-soft">引用来源</h4>
                        <ul className="space-y-1.5">
                          {r.citations.map((c, ci) => (
                            <li key={c.doc_id || ci} className="rounded-lg border border-line bg-brand-soft px-2.5 py-2 text-[12px] leading-relaxed">
                              <div className="font-semibold text-ink">
                                <span className="mr-1 text-brand-deep">{c.marker || `[${ci + 1}]`}</span>
                                {c.title || c.doc_id || '未命名来源'}
                                <span className="ml-1.5 font-normal text-ink-soft">
                                  {SOURCE_LABEL[c.source || ''] || c.source || '资料'}
                                  {c.page ? ` · 第 ${c.page} 页` : ''}
                                </span>
                              </div>
                              {c.snippet && <p className="mt-0.5 text-ink-soft">{c.snippet}</p>}
                            </li>
                          ))}
                        </ul>
                      </>
                    )}
                  </div>
                )}
                <ReportFeedback report={r} />
              </div>
            )
          }
          return null
        })}
      </div>

      <div className="flex items-center gap-2.5 border-t border-line px-5 py-3.5">
        <label className="relative grid h-10 w-10 shrink-0 cursor-pointer place-items-center rounded-[10px] border border-line bg-brand-soft text-ink-soft transition-colors hover:border-brand hover:text-brand-deep">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <rect x="3" y="3" width="18" height="18" rx="2" />
            <circle cx="8.5" cy="8.5" r="1.5" />
            <path d="M21 15l-5-5L5 21" />
          </svg>
          <input type="file" accept={IMAGE_ACCEPT} onChange={onPickImage} disabled={busy} className="absolute inset-0 cursor-pointer opacity-0 disabled:cursor-not-allowed" />
        </label>
        {img && (
          <div className="flex items-center gap-2">
            <img src={img} alt="预览" className="h-10 w-10 rounded-lg border border-line object-cover" />
            <button
              type="button"
              onClick={() => {
                setImg(null)
                setImgError(null)
              }}
              disabled={busy}
              className="text-xs text-safe-red disabled:opacity-40"
              title="清除图片"
            >
              ✕
            </button>
          </div>
        )}
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={onInputKeyDown}
          disabled={busy}
          placeholder={threadId ? '请回答上面的问题…' : '描述症状（如：压缩机嗡嗡几秒就停，反复循环）'}
          className="flex-1 rounded-[10px] border border-line bg-brand-soft px-4 py-2.5 text-sm outline-none focus:border-brand disabled:opacity-60"
        />
        {busy && (
          <button
            type="button"
            onClick={cancelStream}
            disabled={cancelling}
            className="rounded-[10px] border border-line bg-panel px-4 py-2.5 text-sm font-semibold text-ink-soft transition-colors hover:border-safe-red hover:text-safe-red disabled:opacity-50"
          >
            {cancelling ? '取消中…' : '取消'}
          </button>
        )}
        <button
          type="button"
          onClick={() => void send()}
          disabled={busy}
          className="rounded-[10px] bg-brand px-5 py-2.5 text-sm font-semibold text-white transition-colors hover:bg-brand-deep disabled:opacity-50"
        >
          {busy ? '诊断中…' : '发送'}
        </button>
      </div>
      <div className="px-5 pb-2.5 pt-0.5 text-[11px] leading-relaxed text-ink-soft">
        <p>{IMAGE_PRIVACY_NOTICE}</p>
        {imgError && <p className="mt-1 font-semibold text-safe-red">{imgError}</p>}
      </div>
    </section>
  )
}
