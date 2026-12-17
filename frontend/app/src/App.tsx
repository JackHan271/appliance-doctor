import { useCallback, useEffect, useState } from 'react'
import Header from './components/Header'
import ApplianceList from './components/ApplianceList'
import HistoryList from './components/HistoryList'
import SafetyManual from './components/SafetyManual'
import MemoryPanel from './components/MemoryPanel'
import Chat from './components/Chat'
import {
  listAppliances,
  createAppliance,
  deleteAppliance,
  listHistory,
  createHistory,
  deleteHistory,
} from './api'
import type { Appliance, ApplianceInput, HistoryInput, HistoryItem } from './types'

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback
}

export default function App() {
  const [appliances, setAppliances] = useState<Appliance[]>([])
  const [history, setHistory] = useState<HistoryItem[]>([])
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [memoryRefreshToken, setMemoryRefreshToken] = useState(0)

  // 启动时从后端拉取数据（失败时展示可见错误与重试）
  const loadData = useCallback(async () => {
    setLoading(true)
    setLoadError('')
    try {
      const [a, h] = await Promise.all([listAppliances(), listHistory()])
      setAppliances(a)
      setHistory(h)
    } catch (e) {
      setLoadError(errorText(e, '加载数据失败，请确认后端服务已启动'))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadData()
  }, [loadData])

  const selected = appliances.find((a) => a.id === selectedId) || null

  const addAppliance = async (data: ApplianceInput) => {
    setActionError('')
    try {
      const a = await createAppliance(data)
      setAppliances((prev) => [...prev, a])
    } catch (e) {
      setActionError(`加入家电失败：${errorText(e, '请稍后重试')}`)
    }
  }

  const removeAppliance = async (id: number) => {
    setActionError('')
    try {
      await deleteAppliance(id)
      setAppliances((prev) => prev.filter((x) => x.id !== id))
      if (selectedId === id) setSelectedId(null)
    } catch (e) {
      setActionError(`删除家电失败：${errorText(e, '请稍后重试')}`)
    }
  }

  const removeHistory = async (id: number) => {
    setActionError('')
    try {
      await deleteHistory(id)
      setHistory((prev) => prev.filter((x) => x.id !== id))
    } catch (e) {
      setActionError(`删除历史失败：${errorText(e, '请稍后重试')}`)
    }
  }

  const addHistory = async (data: HistoryInput) => {
    setActionError('')
    // 诊断结束时 memory_write 可能已写入/更新长期记忆，触发面板刷新
    setMemoryRefreshToken((n) => n + 1)
    try {
      const h = await createHistory(data)
      setHistory((prev) => [h, ...prev])
    } catch (e) {
      setActionError(`保存历史失败：${errorText(e, '请稍后重试')}`)
    }
  }

  return (
    <div className="min-h-screen bg-mist text-ink">
      <Header />
      {loadError && (
        <div className="mx-auto max-w-[1280px] px-7 pt-4">
          <div className="flex items-center gap-3 rounded-card border border-safe-red-bg bg-safe-red-bg px-4 py-2.5 text-sm text-safe-red">
            <span className="min-w-0 flex-1">加载数据失败：{loadError}</span>
            <button
              type="button"
              onClick={() => void loadData()}
              disabled={loading}
              className="shrink-0 rounded-full border border-safe-red px-3 py-0.5 text-xs font-semibold disabled:opacity-50"
            >
              {loading ? '加载中…' : '重试'}
            </button>
          </div>
        </div>
      )}
      {actionError && (
        <div className="mx-auto max-w-[1280px] px-7 pt-4">
          <div className="flex items-center gap-3 rounded-card border border-safe-yellow-bg bg-safe-yellow-bg px-4 py-2.5 text-sm text-safe-yellow">
            <span className="min-w-0 flex-1">{actionError}</span>
            <button
              type="button"
              onClick={() => setActionError('')}
              className="shrink-0 rounded-full border border-safe-yellow px-3 py-0.5 text-xs font-semibold"
            >
              关闭
            </button>
          </div>
        </div>
      )}
      <main className="mx-auto flex max-w-[1280px] items-start gap-5 px-7 py-5">
        <aside className="flex w-80 shrink-0 flex-col gap-4">
          <ApplianceList
            appliances={appliances}
            selectedId={selectedId}
            onSelect={setSelectedId}
            onAdd={addAppliance}
            onDelete={removeAppliance}
          />
          <HistoryList history={history} onDelete={removeHistory} />
          <MemoryPanel refreshToken={memoryRefreshToken} />
          <SafetyManual />
        </aside>
        <Chat
          appliances={appliances}
          selected={selected}
          onSelect={setSelectedId}
          onDiagnosed={addHistory}
        />
      </main>
    </div>
  )
}
