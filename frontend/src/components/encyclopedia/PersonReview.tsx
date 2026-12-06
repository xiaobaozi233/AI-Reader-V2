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
interface Job {
  id: string
  status: "running" | "stopping" | "stopped" | "completed" | "failed"
  review_id: number | null
  steps: string[]
  total: number
  screened: number
  candidates: number
  reviewed: number
  checkpoints: number
}
const jobLabels = { running: "校对中", stopping: "正在停止", stopped: "已停止", completed: "校对完成", failed: "校对中断" }
interface Review extends RecordInfo {
  total?: number
  reviewed?: number
  run_id?: string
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
  const [job, setJob] = useState<Job | null>(null)
  const [followJob, setFollowJob] = useState(true)
  const scanning = job?.status === "running" || job?.status === "stopping"
  useEffect(() => {
    let active = true
    Promise.all([fetchCloudProviders(), fetchCloudConfig(), apiFetch<RecordInfo[]>(path), apiFetch<Job | null>(path + "/jobs/current")])
      .then(([catalog, saved, history, current]) => {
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
        setJob(current)
      }).catch((e: Error) => { if (active) setError(e.message) })
    return () => { active = false }
  }, [path])

  useEffect(() => {
    if (!scanning) return
    let active = true
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      try {
        const current = await apiFetch<Job | null>(path + "/jobs/current")
        if (active) setJob(current)
      } catch {
        if (active) setError("进度连接中断，正在重新连接")
      } finally {
        if (active) timer = setTimeout(poll, 700)
      }
    }
    timer = setTimeout(poll, 350)
    return () => { active = false; clearTimeout(timer) }
  }, [path, scanning])

  const liveId = followJob ? job?.review_id : null
  useEffect(() => {
    if (!liveId || busy) return
    let active = true
    let retry: ReturnType<typeof setTimeout>
    async function read() {
      try {
        const result = await apiFetch<Review>(path + "/" + liveId)
        if (active) {
          setReview(result)
          setRecords((old) => [result, ...old.filter((r) => r.id !== result.id)].sort((a, b) => b.id - a.id))
          setSelection((old) => old.filter((n) => !(result.status === "applied" && result.selected?.includes(n))))
        }
      } catch {
        if (active) {
          setError("暂时无法读取已保存的校对结果，正在重试")
          retry = setTimeout(read, 1500)
        }
      }
    }
    void read()
    return () => { active = false; clearTimeout(retry) }
  }, [path, liveId, job?.checkpoints, job?.status, busy])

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

  const canApply = review?.status === "preview" || !!review?.run_id
  const appliedNames = review?.status === "applied" ? review.selected ?? [] : []
  const possible = review?.suggestions.filter((s) => s.target !== "uncertain" && !appliedNames.includes(s.name)).map((s) => s.name) || []
  const preset = providers.find((p) => p.id === (provider === "saved" ? savedProvider : provider))
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>百科分类校对</DialogTitle>
          <DialogDescription>先将各分组的词条名称和当前类型发给云端模型，再用原文片段复核可疑词条。已手动修正的词条会跳过。确认后才修改百科。关闭窗口后校对会继续，可随时回来查看或停止。</DialogDescription>
        </DialogHeader>
        <fieldset disabled={!!busy || scanning} className="grid gap-3 sm:grid-cols-2">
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
          <Button disabled={!model.trim() || !provider} onClick={() => run("正在启动校对…", async () => {
            localStorage.setItem(prefKey, provider + "\n" + model.trim())
            const started = await apiFetch<Job>(path + "/jobs", { method: "POST",
              body: JSON.stringify({ provider, model: model.trim(), api_key: key.trim() || null }) })
            setJob(started); setFollowJob(true); setReview(null); setSelection([]); setKey("")
          })}>开始校对</Button>
        </fieldset>
        {job && <section className="grid gap-2 rounded border p-3">
          <div className="flex items-center justify-between gap-2">
            <strong>{jobLabels[job.status]}</strong>
            {scanning && <Button variant="outline" size="sm" disabled={job.status === "stopping"}
              onClick={async () => {
                setJob({ ...job, status: "stopping" })
                try {
                  setJob(await apiFetch<Job>(path + "/jobs/" + job.id + "/stop", { method: "POST" }))
                } catch (e) { setError(e instanceof Error ? e.message : "停止失败") }
              }}>停止校对</Button>}
          </div>
          <p className="text-sm">名称初筛 {job.screened}/{job.total} · 原文复核 {job.reviewed}/{job.candidates}</p>
          <p role="status" className="text-sm">{job.steps.at(-1)}</p>
          <details><summary className="cursor-pointer text-sm">查看步骤记录（{job.steps.length}）</summary>
            <ol className="mt-2 max-h-48 list-decimal overflow-y-auto pl-5 text-sm">
              {job.steps.map((step, i) => <li key={i}>{step}</li>)}
            </ol>
          </details>
        </section>}
        {busy && <p role="status">{busy}</p>}
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        {notice && <p role="status" className="text-sm">{notice}</p>}
        {records.length > 0 && <label className="grid gap-1 text-sm">校对记录
          <select className={inputClass} disabled={!!busy} value={review?.id || ""} onChange={(e) => {
            const id = Number(e.target.value)
            setFollowJob(id === job?.review_id)
            if (id) void run("读取记录…", async () => show(await apiFetch<Review>(path + "/" + id)))
          }}>
            <option value="" disabled>选择记录</option>
            {records.map((r) => <option key={r.id} value={r.id}>#{r.id} · {r.model} · {
              r.status === "preview" ? "待确认" : r.status === "applied" ? "已应用" : "已撤销"
            }</option>)}
          </select>
        </label>}
        {review && <section className="grid gap-3">
          <p className="text-sm">筛查 {review.scanned}{review.total !== undefined ? "/" + review.total : ""} 个名称，已复核 {review.reviewed ?? review.candidates} 个候选，列出 {review.suggestions.length} 条。</p>
          {canApply && possible.length > 0 && <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" disabled={!!busy} checked={selection.length === possible.length}
              onChange={(e) => setSelection(e.target.checked ? possible : [])} />全选可应用建议
          </label>}
          {review.suggestions.map((s) => <div className="space-y-1 rounded border p-3" key={s.name}>
            <label className="flex items-center gap-2 font-medium">
              {canApply && <input type="checkbox" disabled={!!busy || s.target === "uncertain" || appliedNames.includes(s.name)}
                checked={selection.includes(s.name) || appliedNames.includes(s.name)} onChange={(e) => setSelection((old) =>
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
          {canApply && possible.length > 0 && <Button disabled={!!busy || !selection.length}
            onClick={() => run("正在应用…", async () => {
              const {count} = await apiFetch<{count: number}>(path + "/" + review.id + "/apply", {
                method: "POST", body: JSON.stringify({ names: selection }) })
              show({ ...review, status: "applied", applied_count: appliedNames.length + selection.length, selected: [...appliedNames, ...selection] }); onChanged()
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
