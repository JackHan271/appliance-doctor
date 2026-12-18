// 后端 API 封装（TypeScript）。
// 开发环境通过 vite proxy 把 /api 转发到 http://127.0.0.1:8000。
// 登录态对用户透明：首次请求向 /api/auth/guest 领取 JWT 并存入 localStorage，
// 所有请求自动携带 Authorization: Bearer <token>；401 时重新领取并重试一次。

import { createSseParser } from './lib/sse'
import type {
  ApiErrorBody,
  Appliance,
  ApplianceInput,
  AuthToken,
  DeleteResponse,
  DiagnoseRequest,
  DiagnoseResponse,
  EscalationInput,
  EscalationReceipt,
  FeedbackInput,
  FeedbackReceipt,
  HistoryInput,
  HistoryItem,
  MemoryItem,
  ModelCatalog,
  SseEvent,
  StreamErrorData,
} from './types'

const TOKEN_KEY = 'appliance_doctor_guest_token'
let tokenPromise: Promise<string> | null = null

export class ApiError extends Error {
  status?: number
  code?: string
  requestId?: string
  details?: unknown

  constructor(message: string, init: { status?: number; code?: string; requestId?: string; details?: unknown } = {}) {
    super(message)
    this.name = 'ApiError'
    this.status = init.status
    this.code = init.code
    this.requestId = init.requestId
    this.details = init.details
  }
}

export function isAbortError(error: unknown): boolean {
  return (
    (error instanceof DOMException && error.name === 'AbortError') ||
    (error instanceof Error && error.name === 'AbortError')
  )
}

function errorMessage(error: unknown, fallback = '请求失败'): string {
  return error instanceof Error && error.message ? error.message : fallback
}

export { errorMessage }

async function parseError(res: Response): Promise<ApiError> {
  let body: ApiErrorBody | null = null
  try {
    body = (await res.json()) as ApiErrorBody
  } catch {
    // 非 JSON 错误响应，退回 HTTP 状态文案
  }
  const message =
    body && typeof body === 'object' && typeof body.message === 'string' && body.message
      ? body.message
      : `请求失败（HTTP ${res.status}）`
  return new ApiError(message, {
    status: res.status,
    code: body && typeof body.code === 'string' ? body.code : undefined,
    requestId: body && typeof body.request_id === 'string' ? body.request_id : undefined,
    details: body?.details,
  })
}

async function issueGuestToken(): Promise<string> {
  const res = await fetch('/api/auth/guest', { method: 'POST' })
  if (!res.ok) throw await parseError(res)
  const data = (await res.json()) as Partial<AuthToken>
  if (!data.access_token) {
    throw new Error('游客令牌签发失败：响应缺少 access_token')
  }
  localStorage.setItem(TOKEN_KEY, data.access_token)
  return data.access_token
}

async function ensureToken(force = false): Promise<string> {
  if (force) localStorage.removeItem(TOKEN_KEY)
  const cached = localStorage.getItem(TOKEN_KEY)
  if (cached && !force) return cached
  if (!tokenPromise) {
    tokenPromise = issueGuestToken().finally(() => {
      tokenPromise = null
    })
  }
  return tokenPromise
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  retried = false,
  signal?: AbortSignal,
): Promise<T> {
  const token = await ensureToken(retried)
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const res = await fetch(path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    signal,
  })
  if (res.status === 401 && !retried) {
    return request<T>(method, path, body, true, signal)
  }
  if (!res.ok) throw await parseError(res)
  return (await res.json()) as T
}

// 诊断（多轮同步接口；user_id 由后端从 token 派生，前端不传）
export function diagnose(payload: DiagnoseRequest): Promise<DiagnoseResponse> {
  return request<DiagnoseResponse>('POST', '/api/diagnose', payload)
}

export interface DiagnoseStreamOptions {
  signal?: AbortSignal
  onEvent?: (event: SseEvent) => void
}

/**
 * SSE 流式诊断：POST /api/diagnose/stream。
 * - 自动附 Bearer token，401 时刷新 token 重试一次；
 * - 支持 AbortSignal 主动取消（抛 AbortError，由调用方识别为“已取消”）；
 * - 流内 `error` 事件转换为 ApiError 抛出；`done` 为正常终态。
 */
export async function diagnoseStream(
  payload: DiagnoseRequest,
  options: DiagnoseStreamOptions = {},
): Promise<void> {
  const { signal, onEvent } = options

  const open = async (retried: boolean): Promise<Response> => {
    const token = await ensureToken(retried)
    const res = await fetch('/api/diagnose/stream', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
      },
      body: JSON.stringify(payload),
      signal,
    })
    if (res.status === 401 && !retried) return open(true)
    if (!res.ok) throw await parseError(res)
    return res
  }

  const res = await open(false)
  if (!res.body) {
    throw new ApiError('当前浏览器不支持流式响应', { status: res.status })
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let terminal = false
  let pendingError: ApiError | null = null

  const parser = createSseParser((event) => {
    onEvent?.(event)
    if (event.event === 'done') {
      terminal = true
    } else if (event.event === 'error') {
      const data = event.data as StreamErrorData
      pendingError = new ApiError(data.message || '诊断流发生错误', {
        code: data.code,
        requestId: data.request_id,
      })
      terminal = true
    }
  })

  try {
    while (!terminal) {
      const { value, done } = await reader.read()
      if (done) break
      parser.feed(decoder.decode(value, { stream: true }))
    }
    parser.feed(decoder.decode())
    parser.flush()
    if (pendingError) throw pendingError
    if (!terminal) {
      throw new ApiError('诊断流意外结束，请重试')
    }
  } finally {
    try {
      await reader.cancel()
    } catch {
      // 取消/已关闭流时忽略
    }
    try {
      reader.releaseLock()
    } catch {
      // 已释放时忽略
    }
  }
}

// 个人家电名单
export const listModels = (brand: string): Promise<ModelCatalog> =>
  request<ModelCatalog>('GET', `/api/models?brand=${encodeURIComponent(brand)}`)
export const listAppliances = (): Promise<Appliance[]> => request<Appliance[]>('GET', '/api/appliances')
export const createAppliance = (data: ApplianceInput): Promise<Appliance> =>
  request<Appliance>('POST', '/api/appliances', data)
export const deleteAppliance = (id: number): Promise<DeleteResponse> =>
  request<DeleteResponse>('DELETE', `/api/appliances/${id}`)

// 维修历史
export const listHistory = (): Promise<HistoryItem[]> => request<HistoryItem[]>('GET', '/api/history')
export const createHistory = (data: HistoryInput): Promise<HistoryItem> =>
  request<HistoryItem>('POST', '/api/history', data)
export const deleteHistory = (id: number): Promise<DeleteResponse> =>
  request<DeleteResponse>('DELETE', `/api/history/${id}`)

// 长期记忆（跨会话保留的偏好 / 事实 / 结论；user_id 由后端从 token 派生）
export const listMemories = (limit = 20, offset = 0): Promise<MemoryItem[]> =>
  request<MemoryItem[]>('GET', `/api/memory?limit=${limit}&offset=${offset}`)
export const deleteMemory = (key: string): Promise<DeleteResponse> =>
  request<DeleteResponse>('DELETE', `/api/memory/${encodeURIComponent(key)}`)
export const clearMemories = (): Promise<DeleteResponse> => request<DeleteResponse>('DELETE', '/api/memory')

// 产品反馈与转人工售后（P1-B07；user_id 由后端从 token 派生）
export const submitFeedback = (data: FeedbackInput): Promise<FeedbackReceipt> =>
  request<FeedbackReceipt>('POST', '/api/feedback', data)
export const createEscalation = (data: EscalationInput): Promise<EscalationReceipt> =>
  request<EscalationReceipt>('POST', '/api/escalations', data)
