import assert from 'node:assert/strict'
import test from 'node:test'

import { MAX_IMAGE_BYTES, validateImageFile } from './image.ts'

test('accepts JPEG/PNG/WebP within size limit', () => {
  for (const type of ['image/jpeg', 'image/png', 'image/webp']) {
    assert.deepEqual(validateImageFile({ type, size: 1024 }), { ok: true })
  }
})

test('rejects unsupported or spoofed types', () => {
  for (const type of ['image/gif', 'image/svg+xml', 'text/plain', 'application/octet-stream', '']) {
    const result = validateImageFile({ type, size: 1024 })
    assert.equal(result.ok, false)
    if (!result.ok) assert.match(result.message, /JPEG \/ PNG \/ WebP/)
  }
})

test('rejects empty and oversized files', () => {
  const empty = validateImageFile({ type: 'image/png', size: 0 })
  assert.equal(empty.ok, false)
  const oversized = validateImageFile({ type: 'image/jpeg', size: MAX_IMAGE_BYTES + 1 })
  assert.equal(oversized.ok, false)
  if (!oversized.ok) assert.match(oversized.message, /5MB/)
})

test('accepts exactly max size', () => {
  assert.deepEqual(validateImageFile({ type: 'image/webp', size: MAX_IMAGE_BYTES }), { ok: true })
})
