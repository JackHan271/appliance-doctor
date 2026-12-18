// 前后端共享语义的前端类型定义（与 backend/app/schemas 保持兼容）。

export type SafetyLevel = 'green' | 'yellow' | 'red'

export interface AuthToken {
  access_token: string
  token_type: string
  expires_in: number
  user_id: string
}

export interface ApiErrorBody {
  code?: string
  message?: string
  request_id?: string
  details?: unknown
}

export interface Appliance {
  id: number
  brand: string
  model: string
  category: string
  category_en?: string
  date: string
  warranty: string
}

export interface ApplianceInput {
  brand: string
  model: string
  date: string
  warranty: string
  category?: string
  category_en?: string
}

export interface ModelCatalog {
  brand: string
  models: string[]
  prefixes?: string[]
}

export interface HistoryItem {
  id: number
  brand: string
  model: string
  level: SafetyLevel | string
  issue: string
  detail: string
  date: string
  appliance_id?: number | null
  citations?: Citation[]
}

export interface HistoryInput {
  brand: string
  model?: string
  level: SafetyLevel | string
  issue?: string
  detail?: string
  appliance_id?: number | null
  citations?: Citation[]
}

export interface MemoryItem {
  id?: number
  key: string
  value: string
  category: 'preference' | 'fact' | 'conclusion' | string
  updated?: string
}

export interface DeleteResponse {
  ok: boolean
  deleted?: number
}

export interface Citation {
  index?: number
  marker?: string
  doc_id?: string
  source?: string
  source_label?: string
  title?: string
  page?: number | null
  score?: number
  snippet?: string
  used?: boolean
}

export interface TraceBrief {
  trace_id?: string
  otel_trace_id?: string | null
  total_ms?: number
  total_tokens?: number
  llm_calls?: number
  cache_hits?: number
  cost_yuan?: number
  prompt_version?: string | null
  prompt_hash?: string | null
  spans?: Array<Record<string, unknown>>
}

export interface DiagnoseRequest {
  thread_id?: string
  answer?: string
  brand?: string
  category?: string
  load_type?: string
  model?: string
  symptom?: string
  fault_code?: string
  image_base64?: string
  media_type?: string
  max_turns?: number
  debug?: boolean
}

export interface ClarifyQuestion {
  text: string
  options: string[]
}

export interface DiagnoseResponse {
  status: 'need_info' | 'done' | 'blocked' | string
  thread_id: string
  run_id?: string
  question?: string | null
  questions?: ClarifyQuestion[] | null
  diagnosis?: string | null
  safety_level?: SafetyLevel | string | null
  safety_check?: string | null
  hypotheses?: string[] | null
  turns?: number | null
  grounded?: boolean | null
  grounding_notes?: string | null
  evidence_count?: number | null
  evidence?: string[] | null
  citations?: Citation[] | null
  evidence_status?: string | null
  handoff_recommended?: boolean | null
  trace?: TraceBrief | null
}

// ------------------------------------------------------------------ 反馈 / 转人工（P1-B07）

export type FeedbackRating = 'resolved' | 'unresolved'

export interface FeedbackInput {
  rating: FeedbackRating
  reason_code?: string
  comment?: string
  run_id?: string | null
  trace_id?: string | null
  thread_id?: string | null
  safety_level?: string | null
  evidence_status?: string | null
  symptom?: string
  diagnosis?: string
  brand?: string
  category?: string
  model?: string
  fault_code?: string
}

export interface FeedbackReceipt {
  feedback_id: number
  rating: string
  bad_case_id?: number | null
  bad_case_status?: string | null
  created_at?: string | null
}

export interface EscalationInput {
  run_id?: string | null
  trace_id?: string | null
  thread_id?: string | null
  reason?: string
  safety_level?: string | null
  evidence_status?: string | null
}

export interface EscalationReceipt {
  escalation_id: number
  status: string
  created_at?: string | null
}

// ------------------------------------------------------------------ SSE 事件

export type SseEventName =
  | 'node_start'
  | 'node_end'
  | 'tool'
  | 'retrieval'
  | 'safety'
  | 'token'
  | 'done'
  | 'error'

export interface SseEvent<T = Record<string, unknown>> {
  event: SseEventName | string
  data: T
  id?: string
}

export interface NodeEventData {
  node?: string
  step?: number | null
  run_id?: string
  thread_id?: string
  timestamp?: number
  interrupted?: boolean
}

export interface ToolEventData {
  node?: string
  tool?: string
  fault_code?: string | null
  found?: boolean
  hits?: number
  status?: string
  run_id?: string
  thread_id?: string
}

export interface RetrievalEventData {
  hits?: number
  rag_hits?: number
  sufficient?: boolean
  evidence_status?: string
  citations_count?: number
  documents?: Array<{
    doc_id?: string
    source?: string
    title?: string
    page?: number | null
  }>
  run_id?: string
  thread_id?: string
}

export interface SafetyEventData {
  safety_level?: SafetyLevel | string
  safety_check?: string
  rule_level?: string | null
  rule_triggers?: string[]
  downgrade_blocked?: boolean
  schema_errors?: string[]
  run_id?: string
  thread_id?: string
}

export interface TokenEventData {
  channel?: 'diagnosis' | 'question' | string
  text?: string
  index?: number
  node?: string
  run_id?: string
  thread_id?: string
}

export interface StreamErrorData {
  code?: string
  message?: string
  request_id?: string
  run_id?: string
  details?: unknown
}
