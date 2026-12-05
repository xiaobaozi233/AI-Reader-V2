import { useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { apiFetch, fetchCloudConfig, fetchCloudProviders } from "@/api/client"
import type { CloudProvider } from "@/api/types"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { novelPath } from "@/lib/novelPaths"

const labels = { person: "人物", item: "物品", location: "地点", org: "组织", concept: "概念", species: "概念 · 种族", uncertain: "需要判断" }
interface RecordInfo {
  id: number
  provider: string
  model: string
  status: "preview" | "applied" | "undone"
  applied_count: number
}
interface Review extends RecordInfo {
  selected?: string[]
  scanned: number
  candidates: number
  suggestions: { name: string; source?: keyof typeof labels; source_types?: (keyof typeof labels)[]; target: keyof typeof labels; reason: string
    evidence: { chapter: number; start: number; text: string }[] }[]
}
const inputClass = "w-full rounded border bg-background px-2 py-1.5 text-sm"
const prefKey = "personReview.cloudModel"

export function PersonReview({ novelId, onClose, onChanged }: {
  novelId: string; onClose: () => void; onChanged: () => void
}) {
  const path = `/novels/${novelId}/person-reviews`
  const [providers, setProviders] = useState<CloudProvider[]>([])
  const [provider, setProvider] = useState("")
  const [model, setModel] = useState("")
  const [key, setKey] = useState("")
  const [savedModel, setSavedModel] = useState("")
  const [savedProvider, setSavedProvider] = useState("")
  const [records, setRecords] = useState<RecordInfo[]>([])
  const [review, setReview] = useState<Review | null>(null)
  const [selection, setSelection] = useState<string[]>([])
  const [busy, setBusy] = useState("")
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")
  useEffect(() => {
    let active = true
    Promise.all([fetchCloudProviders(), fetchCloudConfig(), apiFetch<RecordInfo[]>(path)])
      .then(([catalog, saved, history]) => {
        if (!active) return
        const cloud = catalog.providers.filter((p) => p.base_url.startsWith("https://"))
        const savedId = saved.base_url.startsWith("https://") ? saved.provider || "custom" : ""
        const [preferred, lastModel] = (localStorage.getItem(prefKey) || "").split("\n")
        const initial = (preferred === "saved" && savedId) || cloud.some((p) => p.id === preferred)
          ? preferred : savedId ? "saved" : cloud[0]?.id || ""
        setProviders(cloud)
        setSavedProvider(savedId)
        setSavedModel(saved.model)
        setProvider(initial)
        setModel(initial === preferred && lastModel ? lastModel :
          initial === "saved" ? saved.model : cloud.find((p) => p.id === initial)?.default_model || "")
        setRecords(history)
      }).catch((e: Error) => { if (active) setError(e.message) })
    return () => { active = false }
  }, [path])

  async function run(title: string, action: () => Promise<void>) {
    setBusy(title)
    setError("")
    setNotice("")
    try { await action() } catch (e) { setError(e instanceof Error ? e.message : "操作失败，请重试") }
    finally { setBusy("") }
  }

  function show(result: Review) {
    setReview(result)
    setSelection([])
    setRecords((old) => [result, ...old.filter((r) => r.id !== result.id)].sort((a, b) => b.id - a.id))
  }

  const possible = review?.suggestions.filter((s) => s.target !== "uncertain").map((s) => s.name) || []
  const preset = providers.find((p) => p.id === (provider === "saved" ? savedProvider : provider))
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>百科分类校对</DialogTitle>
          <DialogDescription>先将各分组的词条名称和当前类型发给云端模型，再用原文片段复核可疑词条。已手动修正的词条会跳过。确认后才修改百科。</DialogDescription>
        </DialogHeader>
        <fieldset disabled={!!busy} className="grid gap-3 sm:grid-cols-2">
          <label className="grid gap-1 text-sm">校对供应商
            <select className={inputClass} value={provider} onChange={(e) => {
              const id = e.target.value
              setProvider(id); setKey("")
              setModel(id === "saved" ? savedModel : providers.find((p) => p.id === id)?.default_model || "")
            }}>
              {savedProvider && <option value="saved">已配置的云端服务（{savedProvider}）</option>}
              {providers.map((p) => <option value={p.id} key={p.id}>{p.name}</option>)}
            </select>
          </label>
          <label className="grid gap-1 text-sm">校对模型
            <Input list="person-review-models" value={model} onChange={(e) => setModel(e.target.value)} />
            <datalist id="person-review-models">{preset?.models?.map((m) => <option key={m} value={m} />)}</datalist>
          </label>
          <label className="grid gap-1 text-sm sm:col-span-2">API Key
            <Input type="password" autoComplete="off" value={key} placeholder="使用同一服务已保存的密钥时可留空"
              onChange={(e) => setKey(e.target.value)} />
          </label>
          <Button disabled={!model.trim() || !provider} onClick={() => run("正在筛查名称并核对原文…", async () => {
            localStorage.setItem(prefKey, provider + "\n" + model.trim())
            const result = await apiFetch<Review>(path, { method: "POST",
              body: JSON.stringify({ provider, model: model.trim(), api_key: key.trim() || null }) })
            show(result); setKey("")
          })}>开始校对</Button>
        </fieldset>
        {busy && <p role="status">{busy}</p>}
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        {notice && <p role="status" className="text-sm">{notice}</p>}
        {records.length > 0 && <label className="grid gap-1 text-sm">校对记录
          <select className={inputClass} disabled={!!busy} value={review?.id || ""} onChange={(e) => {
            const id = Number(e.target.value)
            if (id) void run("读取记录…", async () => show(await apiFetch<Review>(path + "/" + id)))
          }}>
            <option value="" disabled>选择记录</option>
            {records.map((r) => <option key={r.id} value={r.id}>#{r.id} · {r.model} · {
              r.status === "preview" ? "待确认" : r.status === "applied" ? "已应用" : "已撤销"
            }</option>)}
          </select>
        </label>}
        {review && <section className="grid gap-3">
          <p className="text-sm">筛查 {review.scanned} 个名称，复核 {review.candidates} 个候选，列出 {review.suggestions.length} 条。</p>
          {review.status === "preview" && possible.length > 0 && <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" disabled={!!busy} checked={selection.length === possible.length}
              onChange={(e) => setSelection(e.target.checked ? possible : [])} />全选可应用建议
          </label>}
          {review.suggestions.map((s) => <div className="space-y-1 rounded border p-3" key={s.name}>
            <label className="flex items-center gap-2 font-medium">
              {review.status === "preview" && <input type="checkbox" disabled={!!busy || s.target === "uncertain"}
                checked={selection.includes(s.name)} onChange={(e) => setSelection((old) =>
                  e.target.checked ? [...old, s.name] : old.filter((n) => n !== s.name))} />}
              {s.name} · {labels[s.source ?? "person"]} → {labels[s.target]}
              {review.selected?.includes(s.name) && <span className="text-xs">{review.status === "undone" ? "曾选中" : "已选用"}</span>}
            </label>
            {s.source_types && s.source_types.length > 1 && (
              <p className="text-sm">章节分类冲突：{s.source_types.map((t) => labels[t]).join("、")}</p>
            )}
            <p className="text-sm">{s.reason}</p>
            {s.evidence.map((ev) => <blockquote className="border-l-2 pl-2 text-sm text-muted-foreground" key={ev.chapter + ":" + ev.start}>
              <Link className="mr-2 underline" to={novelPath(novelId, "read", "chapter=" + ev.chapter)}>第 {ev.chapter} 章</Link>
              {ev.text}
            </blockquote>)}
          </div>)}
          {review.status === "preview" && possible.length > 0 && <Button disabled={!!busy || !selection.length}
            onClick={() => run("正在应用…", async () => {
              const {count} = await apiFetch<{count: number}>(path + "/" + review.id + "/apply", {
                method: "POST", body: JSON.stringify({ names: selection }) })
              show({ ...review, status: "applied", applied_count: count, selected: selection }); onChanged()
              setNotice(`已应用 ${count} 条修正`)
            })}>确认应用所选 {selection.length} 条</Button>}
          {review.status === "applied" && <Button variant="outline" disabled={!!busy}
            onClick={() => run("正在撤销…", async () => {
              const {count} = await apiFetch<{count: number}>(path + "/" + review.id + "/undo", { method: "POST" })
              show({ ...review, status: "undone" }); onChanged(); setNotice(`已撤销 ${count} 条修正`)
            })}>撤销本批修正（{review.applied_count} 条）</Button>}
        </section>}
      </DialogContent>
    </Dialog>
  )
}
