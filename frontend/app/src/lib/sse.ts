// 纯函数 SSE 帧解析器：不依赖 DOM/React，便于用 Node 内置测试直接验证。
// 协议：标准 text/event-stream，帧之间以空行分隔；支持 `event:` / `data:`（多行）/ `id:` / `:` 注释心跳。
import type { SseEvent } from '../types'

export interface SseParser {
  feed(chunk: string): void
  flush(): void
}

/** 解析单个 SSE 帧文本；注释帧/空帧返回 null。 */
export function parseSseFrame(block: string): SseEvent | null {
  const normalized = block.replace(/\r\n/g, '\n').replace(/\r/g, '\n')
  let eventName = 'message'
  let id: string | undefined
  const dataLines: string[] = []
  let hasField = false

  for (const line of normalized.split('\n')) {
    if (!line || line.startsWith(':')) continue
    const colon = line.indexOf(':')
    const field = colon === -1 ? line : line.slice(0, colon)
    let value = colon === -1 ? '' : line.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)

    if (field === 'event') {
      eventName = value || 'message'
      hasField = true
    } else if (field === 'data') {
      dataLines.push(value)
      hasField = true
    } else if (field === 'id') {
      id = value
      hasField = true
    }
    // retry 等其它字段忽略
  }

  if (!hasField) return null
  const rawData = dataLines.join('\n')
  let data: unknown = {}
  if (rawData) {
    try {
      data = JSON.parse(rawData)
    } catch {
      data = { raw: rawData }
    }
  }
  if (data === null || typeof data !== 'object' || Array.isArray(data)) {
    data = { value: data }
  }
  return {
    event: eventName,
    data: data as Record<string, unknown>,
    ...(id !== undefined ? { id } : {}),
  }
}

/** 增量解析器：可跨多个 chunk 拼接帧（含 CRLF 跨 chunk 的情况）。 */
export function createSseParser(onEvent: (event: SseEvent) => void): SseParser {
  let buffer = ''

  const drain = (flush: boolean) => {
    buffer = buffer.replace(/\r\n/g, '\n')
    let separator = buffer.indexOf('\n\n')
    while (separator !== -1) {
      const block = buffer.slice(0, separator)
      buffer = buffer.slice(separator + 2)
      const parsed = parseSseFrame(block)
      if (parsed) onEvent(parsed)
      separator = buffer.indexOf('\n\n')
    }
    if (flush && buffer.trim()) {
      const parsed = parseSseFrame(buffer)
      buffer = ''
      if (parsed) onEvent(parsed)
    }
  }

  return {
    feed(chunk: string) {
      if (!chunk) return
      buffer += chunk
      drain(false)
    },
    flush() {
      drain(true)
    },
  }
}
