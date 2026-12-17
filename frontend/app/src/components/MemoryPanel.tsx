import { useEffect, useState } from 'react'
import { clearMemories, deleteMemory, errorMessage, listMemories } from '../api'
import type { MemoryItem } from '../types'

interface CategoryStyle {
  label: string
  cls: string
}

const CATEGORY: Record<string, CategoryStyle> = {
  preference: { label: '偏好', cls: 'bg-brand-soft text-brand-deep' },
  fact: { label: '事实', cls: 'bg-mist text-ink-soft' },
  conclusion: { label: '结论', cls: 'bg-safe-green-bg text-safe-green' },
}

interface MemoryPanelProps {
  /** 诊断完成等外部事件后递增，用于重新拉取长期记忆。 */
  refreshToken?: number
}

export default function MemoryPanel({ refreshToken = 0 }: MemoryPanelProps) {
  const [items, setItems] = useState<MemoryItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const load = async () => {
    setLoading(true)
    setError('')
    try {
      const data = await listMemories()
      setItems(Array.isArray(data) ? data : [])
    } catch (e) {
      setError(errorMessage(e, '加载长期记忆失败'))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [refreshToken])

  const removeOne = async (key: string) => {
    if (!window.confirm(`确定删除这条长期记忆（${key}）吗？`)) return
    setBusy(true)
    setError('')
    try {
      await deleteMemory(key)
      setItems((prev) => prev.filter((m) => m.key !== key))
    } catch (e) {
      setError(errorMessage(e, '删除失败'))
    } finally {
      setBusy(false)
    }
  }

  const clearAll = async () => {
    if (items.length === 0) return
    if (!window.confirm('确定清空你的全部长期记忆吗？')) return
    setBusy(true)
    setError('')
    try {
      await clearMemories()
      setItems([])
    } catch (e) {
      setError(errorMessage(e, '清空失败'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="rounded-card border border-line bg-panel p-4">
      <h2 className="mb-3 flex items-center gap-2 text-[13px] font-bold">
        <span className="h-3.5 w-1 rounded bg-brand"></span>
        长期记忆
        <span className="ml-auto text-[11px] font-normal text-ink-soft">跨会话保留</span>
        {items.length > 0 && (
          <button
            type="button"
            onClick={() => void clearAll()}
            disabled={busy}
            className="text-[11px] font-normal text-ink-soft transition-colors hover:text-safe-red disabled:opacity-40"
          >
            清空
          </button>
        )}
      </h2>

      {loading && <p className="py-3 text-center text-xs text-ink-soft">加载中…</p>}

      {!loading && error && (
        <div className="rounded-[10px] border border-safe-red-bg bg-safe-red-bg px-3 py-2 text-xs text-safe-red">
          <p>{error}</p>
          <button type="button" onClick={() => void load()} className="mt-1 underline">
            重试
          </button>
        </div>
      )}

      {!loading && !error && items.length === 0 && (
        <p className="py-3 text-center text-xs text-ink-soft">
          暂无长期记忆。完成诊断后，会记住你的家电品牌、偏好与已确认结论。
        </p>
      )}

      {!loading && !error && items.length > 0 && (
        <div className="space-y-2">
          {items.map((m) => {
            const cat = CATEGORY[m.category] || { label: m.category || '信息', cls: 'bg-mist text-ink-soft' }
            return (
              <div key={m.key} className="rounded-[10px] border border-line bg-brand-soft px-3 py-2">
                <div className="flex items-center gap-2">
                  <span className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] font-semibold ${cat.cls}`}>
                    {cat.label}
                  </span>
                  <b className="min-w-0 flex-1 truncate text-xs">{m.key}</b>
                  <button
                    type="button"
                    onClick={() => void removeOne(m.key)}
                    disabled={busy}
                    className="text-xs text-ink-soft transition-colors hover:text-safe-red disabled:opacity-40"
                    title="删除这条记忆"
                  >
                    ✕
                  </button>
                </div>
                <p className="mt-1 text-[13px] leading-relaxed">{m.value}</p>
                {m.updated && <p className="mt-1 text-[11px] text-ink-soft">更新于 {m.updated}</p>}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
