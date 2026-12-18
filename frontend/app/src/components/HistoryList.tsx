import { useEffect, useState } from 'react'
import { clearMemories, deleteMemory, errorMessage, listMemories } from '../api'
import type { HistoryItem, MemoryItem } from '../types'

const DOT: Record<string, string> = {
  green: 'bg-safe-green',
  yellow: 'bg-safe-yellow',
  red: 'bg-safe-red',
}

const SOURCE_LABEL: Record<string, string> = {
  fault_code: '故障码库',
  manual: '维修手册',
}

const MEMORY_CATEGORY: Record<string, { label: string; cls: string }> = {
  preference: { label: '偏好', cls: 'bg-brand-soft text-brand-deep' },
  fact: { label: '事实', cls: 'bg-mist text-ink-soft' },
  conclusion: { label: '结论', cls: 'bg-safe-green-bg text-safe-green' },
}

interface HistoryListProps {
  history: HistoryItem[]
  onDelete: (id: number) => void | Promise<void>
  /** 诊断完成后递增，用于刷新嵌入在维修历史里的长期记忆子面板。 */
  memoryRefreshToken?: number
}

export default function HistoryList({
  history,
  onDelete,
  memoryRefreshToken = 0,
}: HistoryListProps) {
  const [openId, setOpenId] = useState<number | null>(null)
  const [memoryOpen, setMemoryOpen] = useState(false)
  const [memories, setMemories] = useState<MemoryItem[]>([])
  const [memLoading, setMemLoading] = useState(true)
  const [memError, setMemError] = useState('')
  const [memBusy, setMemBusy] = useState(false)

  const loadMemories = async () => {
    setMemLoading(true)
    setMemError('')
    try {
      const data = await listMemories()
      setMemories(Array.isArray(data) ? data : [])
    } catch (e) {
      setMemError(errorMessage(e, '加载长期记忆失败'))
    } finally {
      setMemLoading(false)
    }
  }

  useEffect(() => {
    void loadMemories()
  }, [memoryRefreshToken])

  const remove = (h: HistoryItem) => {
    if (window.confirm(`确定删除这条维修记录（${h.issue}）吗？`)) void onDelete(h.id)
  }

  const removeMemory = async (key: string) => {
    if (!window.confirm(`确定删除这条长期记忆（${key}）吗？`)) return
    setMemBusy(true)
    setMemError('')
    try {
      await deleteMemory(key)
      setMemories((prev) => prev.filter((m) => m.key !== key))
    } catch (e) {
      setMemError(errorMessage(e, '删除失败'))
    } finally {
      setMemBusy(false)
    }
  }

  const clearAllMemories = async () => {
    if (memories.length === 0) return
    if (!window.confirm('确定清空你的全部长期记忆吗？')) return
    setMemBusy(true)
    setMemError('')
    try {
      await clearMemories()
      setMemories([])
    } catch (e) {
      setMemError(errorMessage(e, '清空失败'))
    } finally {
      setMemBusy(false)
    }
  }

  return (
    <section className="rounded-card border border-line bg-panel p-4">
      <h2 className="mb-3 flex items-center gap-2 text-[13px] font-bold">
        <span className="h-3.5 w-1 rounded bg-brand"></span>
        维修历史
      </h2>
      <div className="space-y-2.5">
        {history.length === 0 && (
          <p className="py-4 text-center text-xs text-ink-soft">暂无维修记录。</p>
        )}
        {history.map((h) => (
          <div key={h.id} className="rounded-[10px] border border-line bg-brand-soft">
            <div className="flex items-center gap-2 px-3 py-2.5">
              <span className={`h-2.5 w-2.5 shrink-0 rounded-full ${DOT[h.level] || 'bg-line'}`}></span>
              <button
                className="flex-1 text-left text-sm font-semibold hover:text-brand-deep"
                onClick={() => setOpenId(openId === h.id ? null : h.id)}
              >
                {h.brand}
                <span className="ml-1 text-xs text-ink-soft">{openId === h.id ? '▴' : '▾'}</span>
              </button>
              <span className="whitespace-nowrap rounded-full bg-mist px-2 py-0.5 text-[11px] text-brand-deep">
                {h.issue} · {h.date}
              </span>
              <button
                onClick={() => remove(h)}
                className="text-xs text-ink-soft transition-colors hover:text-safe-red"
                title="删除"
              >
                ✕
              </button>
            </div>
            {openId === h.id && (
              <div className="border-t border-dashed border-line px-3 py-2.5 text-xs text-ink-soft">
                <div className="flex justify-between py-0.5">
                  <b className="font-semibold text-ink">型号</b>
                  <span>{h.model}</span>
                </div>
                <div className="py-0.5">
                  <b className="font-semibold text-ink">结论</b>
                  <p className="mt-1">{h.detail}</p>
                </div>
                {h.citations && h.citations.length > 0 && (
                  <div className="mt-1.5 border-t border-dashed border-line pt-1.5">
                    <b className="font-semibold text-ink">引用来源</b>
                    <ul className="mt-1 space-y-1">
                      {h.citations.map((c, ci) => (
                        <li
                          key={c.doc_id || ci}
                          className="rounded-md border border-line bg-panel px-2 py-1 text-[11px] leading-snug"
                        >
                          <div className="flex items-center gap-1">
                            <span className="font-semibold text-brand-deep">
                              {c.marker || `[${ci + 1}]`}
                            </span>
                            <span className="truncate font-medium text-ink">
                              {c.title || c.doc_id || '未命名来源'}
                            </span>
                            <span className="ml-auto shrink-0 text-ink-soft">
                              {SOURCE_LABEL[c.source || ''] || c.source || '资料'}
                              {c.page ? ` · 第${c.page}页` : ''}
                            </span>
                          </div>
                          {c.snippet && (
                            <p className="mt-0.5 truncate text-ink-soft" title={c.snippet}>
                              {c.snippet}
                            </p>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}
          </div>
        ))}
      </div>

      {/* 长期记忆：不再单独成板块，作为维修历史内部可展开的详情子板块 */}
      <div className="mt-3 rounded-[10px] border border-line bg-panel">
        <button
          type="button"
          onClick={() => setMemoryOpen((v) => !v)}
          className="flex w-full items-center gap-2 px-3 py-2.5 text-left"
        >
          <span className="h-3 w-1 rounded bg-brand"></span>
          <span className="text-xs font-bold">长期记忆</span>
          <span className="ml-auto text-[11px] text-ink-soft">
            跨会话保留
            {memories.length > 0 ? ` · ${memories.length} 条` : ''} {memoryOpen ? '▴' : '▾'}
          </span>
        </button>
        {memoryOpen && (
          <div className="border-t border-dashed border-line px-3 py-2.5 text-xs">
            {memories.length > 0 && (
              <div className="mb-2 flex justify-end">
                <button
                  type="button"
                  onClick={() => void clearAllMemories()}
                  disabled={memBusy}
                  className="text-[11px] text-ink-soft transition-colors hover:text-safe-red disabled:opacity-40"
                >
                  清空
                </button>
              </div>
            )}
            {memLoading && <p className="py-2 text-center text-xs text-ink-soft">加载中…</p>}
            {!memLoading && memError && (
              <div className="rounded-[10px] border border-safe-red-bg bg-safe-red-bg px-2.5 py-2 text-xs text-safe-red">
                <p>{memError}</p>
                <button type="button" onClick={() => void loadMemories()} className="mt-1 underline">
                  重试
                </button>
              </div>
            )}
            {!memLoading && !memError && memories.length === 0 && (
              <p className="py-2 text-center text-xs text-ink-soft">
                暂无长期记忆。完成诊断后，会记住你的家电品牌、偏好与已确认结论。
              </p>
            )}
            {!memLoading && !memError && memories.length > 0 && (
              <div className="space-y-2">
                {memories.map((m) => {
                  const cat =
                    MEMORY_CATEGORY[m.category] || {
                      label: m.category || '信息',
                      cls: 'bg-mist text-ink-soft',
                    }
                  return (
                    <div key={m.key} className="rounded-[10px] border border-line bg-brand-soft px-2.5 py-2">
                      <div className="flex items-center gap-2">
                        <span
                          className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] font-semibold ${cat.cls}`}
                        >
                          {cat.label}
                        </span>
                        <b className="min-w-0 flex-1 truncate text-xs">{m.key}</b>
                        <button
                          type="button"
                          onClick={() => void removeMemory(m.key)}
                          disabled={memBusy}
                          className="text-xs text-ink-soft transition-colors hover:text-safe-red disabled:opacity-40"
                          title="删除这条记忆"
                        >
                          ✕
                        </button>
                      </div>
                      <p className="mt-1 text-xs leading-relaxed">{m.value}</p>
                      {m.updated && <p className="mt-1 text-[11px] text-ink-soft">更新于 {m.updated}</p>}
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
