import { useEffect, useState } from 'react'
import { listModels } from '../api'
import type { Appliance, ApplianceInput } from '../types'

interface ApplianceForm {
  brand: string
  model: string
  date: string
}

const EMPTY_FORM: ApplianceForm = { brand: '海尔', model: '', date: '' }

interface ApplianceListProps {
  appliances: Appliance[]
  selectedId: number | null
  onSelect: (id: number) => void
  onAdd: (data: ApplianceInput) => void | Promise<void>
  onDelete: (id: number) => void | Promise<void>
}

export default function ApplianceList({ appliances, selectedId, onSelect, onAdd, onDelete }: ApplianceListProps) {
  const [showForm, setShowForm] = useState(false)
  const [openId, setOpenId] = useState<number | null>(null)
  const [form, setForm] = useState<ApplianceForm>(EMPTY_FORM)
  const [modelOptions, setModelOptions] = useState<string[]>([])
  const [modelsLoading, setModelsLoading] = useState(false)
  const [modelsError, setModelsError] = useState('')

  const fetchModels = async (brand: string) => {
    setModelsLoading(true)
    setModelsError('')
    try {
      const catalog = await listModels(brand)
      setModelOptions(catalog.models || [])
    } catch (e) {
      setModelOptions([])
      setModelsError(e instanceof Error && e.message ? e.message : '型号拉取失败')
    } finally {
      setModelsLoading(false)
    }
  }

  // 打开表单或切换品牌后自动拉取该品牌的可选型号；型号仍允许自由手输。
  useEffect(() => {
    if (!showForm) return
    let cancelled = false
    setModelsLoading(true)
    setModelsError('')
    listModels(form.brand)
      .then((catalog) => {
        if (!cancelled) setModelOptions(catalog.models || [])
      })
      .catch((e: unknown) => {
        if (!cancelled) {
          setModelOptions([])
          setModelsError(e instanceof Error && e.message ? e.message : '型号拉取失败')
        }
      })
      .finally(() => {
        if (!cancelled) setModelsLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [showForm, form.brand])

  const submit = () => {
    void onAdd({
      brand: form.brand,
      model: form.model.trim() || '未填型号',
      date: form.date || '未填',
      warranty: form.date ? `保修至 ${form.date.slice(0, 4)}-待定` : '待定',
    })
    setShowForm(false)
    setForm(EMPTY_FORM)
  }

  const closeForm = () => {
    setShowForm(false)
    setForm(EMPTY_FORM)
    setModelsError('')
  }

  const remove = (a: Appliance) => {
    if (window.confirm(`确定删除「${a.brand} ${a.model}」吗？`)) void onDelete(a.id)
  }

  return (
    <section className="rounded-card border border-line bg-panel p-4">
      <h2 className="mb-3 flex items-center gap-2 text-[13px] font-bold">
        <span className="h-3.5 w-1 rounded bg-brand"></span>
        我的家电
        <button
          onClick={() => setShowForm(true)}
          className="ml-auto rounded-full border border-brand px-3 py-0.5 text-xs font-semibold text-brand-deep transition-colors hover:bg-brand hover:text-white"
        >
          + 加入家电
        </button>
      </h2>
      <p className="mb-2 text-[11px] text-ink-soft">点击家电即可选中为当前诊断对象</p>

      <div className="space-y-2.5">
        {appliances.length === 0 && (
          <p className="py-4 text-center text-xs text-ink-soft">还没有家电，点右上角加入。</p>
        )}
        {appliances.map((a) => {
          const isSelected = selectedId === a.id
          return (
            <div
              key={a.id}
              className={`rounded-[10px] border bg-brand-soft ${
                isSelected ? 'border-brand ring-1 ring-brand' : 'border-line'
              }`}
            >
              <div className="flex items-center gap-2 px-3 py-2.5">
                <button
                  className="flex-1 text-left text-sm font-semibold hover:text-brand-deep"
                  onClick={() => onSelect(a.id)}
                >
                  {isSelected && <span className="mr-1 text-brand">●</span>}
                  {a.brand} {a.model}
                </button>
                <span className="whitespace-nowrap rounded-full bg-mist px-2 py-0.5 text-[11px] text-brand-deep">
                  {a.warranty}
                </span>
                <button
                  onClick={() => setOpenId(openId === a.id ? null : a.id)}
                  className="text-xs text-ink-soft"
                  title="展开详情"
                >
                  {openId === a.id ? '▴' : '▾'}
                </button>
                <button
                  onClick={() => remove(a)}
                  className="text-xs text-ink-soft transition-colors hover:text-safe-red"
                  title="删除"
                >
                  ✕
                </button>
              </div>
              {openId === a.id && (
                <div className="border-t border-dashed border-line px-3 py-2.5 text-xs text-ink-soft">
                  <div className="flex justify-between py-0.5">
                    <b className="font-semibold text-ink">购买日期</b>
                    <span>{a.date}</span>
                  </div>
                  <div className="flex justify-between py-0.5">
                    <b className="font-semibold text-ink">保修</b>
                    <span>{a.warranty}</span>
                  </div>
                </div>
              )}
            </div>
          )
        })}
      </div>

      {showForm && (
        <div className="fixed inset-0 z-50 grid place-items-center bg-ink/35">
          <div className="w-[400px] max-w-[90vw] rounded-card bg-panel p-5">
            <h3 className="mb-4 text-base font-bold">加入家电</h3>
            <label className="mt-2.5 block text-xs text-ink-soft">品牌</label>
            <select
              value={form.brand}
              onChange={(e) => setForm((prev) => ({ ...prev, brand: e.target.value, model: '' }))}
              className="w-full rounded-lg border border-line px-3 py-2 text-sm"
            >
              <option>海尔</option>
              <option>美的</option>
              <option>西门子</option>
            </select>
            <div className="mt-2.5 flex items-center justify-between">
              <label className="block text-xs text-ink-soft" htmlFor="appliance-model-select">
                型号
              </label>
              <button
                type="button"
                onClick={() => void fetchModels(form.brand)}
                disabled={modelsLoading}
                className="text-[11px] font-semibold text-brand-deep transition-colors hover:text-brand disabled:opacity-50"
              >
                {modelsLoading ? '拉取中…' : '拉取型号'}
              </button>
            </div>
            <select
              id="appliance-model-select"
              aria-label="可选型号"
              value={modelOptions.includes(form.model) ? form.model : ''}
              onChange={(e) => setForm((prev) => ({ ...prev, model: e.target.value }))}
              disabled={modelsLoading || modelOptions.length === 0}
              className="mt-1 w-full rounded-lg border border-line bg-panel px-3 py-2 text-sm outline-none focus:border-brand disabled:opacity-60"
            >
              <option value="">
                {modelsLoading
                  ? '正在拉取型号…'
                  : modelOptions.length > 0
                    ? `请选择「${form.brand}」预置型号`
                    : '暂无预置型号'}
              </option>
              {modelOptions.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
            {modelsLoading && <p className="mt-1.5 text-[11px] text-ink-soft">正在拉取「{form.brand}」型号…</p>}
            {!modelsLoading && modelsError && (
              <p className="mt-1.5 text-[11px] text-safe-red">
                型号拉取失败：{modelsError}，可直接手动输入或点“拉取型号”重试。
              </p>
            )}
            {!modelsLoading && !modelsError && modelOptions.length > 0 && (
              <p className="mt-1.5 text-[11px] text-ink-soft">
                预置型号仅作示例，不限制可诊断型号；任意型号都可在下方手动输入。
              </p>
            )}
            {!modelsLoading && !modelsError && modelOptions.length === 0 && (
              <p className="mt-1.5 text-[11px] text-ink-soft">该品牌暂无预置型号，可直接手动输入。</p>
            )}
            <input
              id="appliance-model"
              value={form.model}
              onChange={(e) => setForm((prev) => ({ ...prev, model: e.target.value }))}
              placeholder="或手动输入型号（如 BCD-470WDPG）"
              className="mt-2 w-full rounded-lg border border-line px-3 py-2 text-sm outline-none focus:border-brand"
            />
            <label className="mt-2.5 block text-xs text-ink-soft">购买日期</label>
            <input
              type="date"
              value={form.date}
              onChange={(e) => setForm((prev) => ({ ...prev, date: e.target.value }))}
              className="w-full rounded-lg border border-line px-3 py-2 text-sm outline-none focus:border-brand"
            />
            <div className="mt-5 flex gap-2.5">
              <button
                onClick={closeForm}
                className="flex-1 rounded-[10px] border border-line bg-brand-soft py-2 text-sm font-semibold text-ink"
              >
                取消
              </button>
              <button
                onClick={submit}
                className="flex-1 rounded-[10px] bg-brand py-2 text-sm font-semibold text-white hover:bg-brand-deep"
              >
                加入
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
