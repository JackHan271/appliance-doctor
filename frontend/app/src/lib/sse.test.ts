import assert from 'node:assert/strict'
import test from 'node:test'
import { createSseParser, parseSseFrame } from './sse.ts'
import type { SseEvent } from '../types.ts'

test('parseSseFrame 解析 event/data/id 与多行 data', () => {
  const ev = parseSseFrame('id: 7\nevent: token\ndata: {"text":"你好",\ndata: "channel":"diagnosis"}')
  assert.ok(ev)
  assert.equal(ev.id, '7')
  assert.equal(ev.event, 'token')
  assert.deepEqual(ev.data, { text: '你好', channel: 'diagnosis' })
})

test('parseSseFrame 忽略注释心跳与空帧', () => {
  assert.equal(parseSseFrame(': heartbeat'), null)
  assert.equal(parseSseFrame(''), null)
})

test('createSseParser 处理跨 chunk 帧、CRLF 与心跳', () => {
  const events: SseEvent[] = []
  const parser = createSseParser((ev) => events.push(ev))
  parser.feed('id: 1\r\nevent: node_start\r\ndata: {"node":"diag')
  parser.feed('nose","step":1}\r\n\r\n: heartbeat\n\n')
  parser.feed('event: token\ndata: {"text":"A"}\n\nevent: done\ndata: {"status":"done"}')
  parser.flush()
  assert.equal(events.length, 3)
  assert.equal(events[0].event, 'node_start')
  assert.deepEqual(events[0].data, { node: 'diagnose', step: 1 })
  assert.equal(events[1].data.text, 'A')
  assert.equal(events[2].event, 'done')
})

test('createSseParser 解析 error 事件与原始非 JSON data', () => {
  const events: SseEvent[] = []
  const parser = createSseParser((ev) => events.push(ev))
  parser.feed('event: error\ndata: {"code":"RATE_LIMITED","message":"请求过于频繁"}\n\n')
  parser.feed('event: message\ndata: plain-text\n\n')
  assert.equal(events[0].event, 'error')
  assert.equal(events[0].data.code, 'RATE_LIMITED')
  assert.equal(events[1].event, 'message')
  assert.deepEqual(events[1].data, { raw: 'plain-text' })
})

test('createSseParser 处理一帧被拆成单字符并发', () => {
  const events: SseEvent[] = []
  const parser = createSseParser((ev) => events.push(ev))
  const frame = 'id: 9\nevent: token\ndata: {"text":"分块","index":2}\n\n'
  for (const ch of frame) parser.feed(ch)
  parser.flush()
  assert.equal(events.length, 1)
  assert.equal(events[0].id, '9')
  assert.equal(events[0].data.index, 2)
})
