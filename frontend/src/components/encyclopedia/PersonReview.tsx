import { useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import { apiFetch, fetchCloudConfig, fetchCloudProviders } from "@/api/client"
import type { CloudProvider } from "@/api/types"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { novelPath } from "@/lib/novelPaths"

const labels = { person: "人物", item: "物品", location: "地点", org: "组织", concept: "概念", species: "概念 · 种族", uncertain: "需要判断" }
interface RecordInfo {
  can_resume?: boolean
  id: number
  provider: string
  model: string
  status: "preview" | "applied" | "undone"
  applied_count: number
}
type Category = keyof typeof labels
interface Meter {
  input: number; output: number; total: number; usd: number; missing: number; reported: number; unpriced: number
}
interface Accounting {
  meters?: Meter[]
  rates?: number[] | null
  price_source?: string
}
function Usage({ data, batch }: { data: Accounting; batch?: number }) {
  if (!data.meters) return <p className="text-sm">此记录没有用量数据</p>
  const meters = batch ? data.meters.slice(batch - 1, batch) : data.meters
  const sum = (key: keyof Meter) => meters.reduce((value, m) => value + m[key], 0)
  const reported = sum("reported")
  return <div className="text-sm">
    <p><strong>{batch ? `第 ${batch} 批用量` : "任务总用量"}</strong> · {reported
      ? `${sum("total").toLocaleString()} token（输入 ${sum("input").toLocaleString()}，输出 ${sum("output").toLocaleString()}）`
      : "尚无已报告用量"}</p>
    <p>估算费用 · {data.rates ? reported > sum("unpriced")
      ? `US$ ${sum("usd").toFixed(6)}（${data.price_source}）` : "待取得输入与输出用量"
      : "模型单价未知"}{sum("missing") + sum("unpriced") > 0 &&
        ` · ${sum("missing") + sum("unpriced")} 次调用缺少完整用量`}</p>
  </div>
}
interface Job extends Accounting {
  batch: number; batches: number; stage: string; group: number; groups: number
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
interface Review extends RecordInfo, Accounting {
  applied_targets?: Record<string, Category>
  total?: number
  reviewed?: number
  run_id?: string
  selected?: string[]
  scanned: number
  candidates: number
  suggestions: { name: string; batch?: number; retained?: boolean; source?: keyof typeof labels; source_types?: (keyof typeof labels)[]; target: keyof typeof labels; reason: string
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
  const [plan, setPlan] = useState<{total: number; batches: number} | null>(null)
  const [batch, setBatch] = useState(1)
  const [edits, setEdits] = useState<Record<string, Category>>({})
  const [inputPrice, setInputPrice] = useState("")
  const [outputPrice, setOutputPrice] = useState("")
  useEffect(() => {
    let active = true
    apiFetch<{total: number; batches: number}>(path + "/plan").then((p) => { if (active) setPlan(p) })
      .catch(() => { if (active) setPlan(null) })
    return () => { active = false }
  }, [path, review?.applied_count])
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
  const visible = useMemo(() => review?.suggestions.filter((s) => (s.batch ?? 1) === batch)
    .sort((a, b) => Number(!!a.retained) - Number(!!b.retained)) ?? [], [review, batch])
  const applied = new Set(appliedNames)
  const possible = review?.suggestions.filter((s) => !applied.has(s.name) &&
    (edits[s.name] || (!s.retained && s.target !== "uncertain"))).map((s) => s.name) ?? []
  const checked = new Set(selection)
  const selectedEligible = possible.filter((name) => checked.has(name))

  async function applyResults(names: string[]) {
    if (!review || !names.length) return
    await run("正在应用…", async () => {
      const targets = Object.fromEntries(names.filter((n) => edits[n]).map((n) => [n, edits[n]]))
      const { count } = await apiFetch<{count: number}>(path + "/" + review.id + "/apply", {
        method: "POST", body: JSON.stringify({ names, ...(Object.keys(targets).length ? { targets } : {}) }),
      })
      const selected = [...new Set([...appliedNames, ...names])]
      show({ ...review, status: "applied", applied_count: selected.length, selected,
        applied_targets: { ...review.applied_targets, ...targets } })
      if (Object.keys(targets).length) setEdits((old) => {
        const next = { ...old }
        for (const name of Object.keys(targets)) delete next[name]
        return next
      })
      onChanged(); setNotice(`已应用 ${count} 条修正`)
    })
  }
  const transitions = useMemo(() => {
    const totals = new Map<string, number>()
    const selected = new Set(review?.status === "applied" ? review.selected : [])
    for (const s of review?.suggestions ?? []) {
      const from = s.source ?? "person"
      const to = review?.applied_targets?.[s.name] ?? s.target
      if (selected.has(s.name) && from !== to) {
        const label = `${labels[from]} → ${labels[to]}`
        totals.set(label, (totals.get(label) ?? 0) + 1)
      }
    }
    return [...totals]
  }, [review])
  const changedCount = transitions.reduce((n, [,count]) => n + count, 0)
  const batchCount = review?.meters || (job?.review_id && job.review_id === review?.id && job.batches)
    ? Math.ceil((review?.total ?? job?.total ?? 0) / 60) : 1
  const batches = useMemo(() => {
    const rows = Array.from({ length: batchCount }, () => ({ ready: 0, proposed: 0, changed: 0 }))
    const applied = new Set(review?.status === "applied" ? review.selected : [])
    for (const s of review?.suggestions ?? []) {
      const row = rows[(s.batch ?? 1) - 1]
      if (!row) continue
      row.ready++
      if (s.target !== "uncertain" && s.target !== (s.source ?? "person")) row.proposed++
      if (applied.has(s.name) && (review?.applied_targets?.[s.name] ?? s.target) !== (s.source ?? "person")) row.changed++
    }
    return rows
  }, [review, batchCount])
  const changed = visible.filter((s) => !s.retained && s.target !== "uncertain" && s.target !== (s.source ?? "person"))
  const undecided = visible.filter((s) => s.target === "uncertain")
  function chooseBatch(n: number) { setBatch(n) }
  const interrupted = review ? (review.can_resume ? review : undefined) : records.find((r) => r.can_resume)
  async function launch(resume?: RecordInfo) {
    await run(resume ? "正在恢复原任务…" : "正在启动校对…", async () => {
      const chosenModel = resume?.model ?? model.trim()
      const started = await apiFetch<Job>(path + "/jobs", { method: "POST",
        body: JSON.stringify({ provider, model: chosenModel, api_key: key.trim() || null,
          ...(resume ? { resume_id: resume.id } : {
            input_price: inputPrice ? Number(inputPrice) : null, output_price: outputPrice ? Number(outputPrice) : null,
          }) }) })
      localStorage.setItem(prefKey, provider + "\n" + chosenModel)
      setJob(started); chooseBatch(started.batch || 1)
      setEdits({}); setFollowJob(true); setReview(null); setSelection([]); setKey("")
    })
  }
  const preset = providers.find((p) => p.id === (provider === "saved" ? savedProvider : provider))
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>百科分类校对</DialogTitle>
          <DialogDescription>先将各分组的词条名称和当前类型发给云端模型，再用原文片段复核可疑词条。已手动修正的词条会跳过。确认后才修改百科。关闭窗口后校对会继续，可随时回来查看或停止。</DialogDescription>
        </DialogHeader>
        {!scanning && plan && <p className="font-medium">待校对 {plan.total} 个词条 · 共 {plan.batches} 批（每批最多 60 个）</p>}
        <fieldset hidden={scanning} disabled={!!busy || scanning} className={scanning ? "hidden" : "grid gap-3 sm:grid-cols-2"}>
          <label className="grid gap-1 text-sm">校对供应商
            <select className={inputClass} value={provider} onChange={(e) => {
              const id = e.target.value
              setProvider(id); setKey(""); setInputPrice(""); setOutputPrice("")
              setModel(id === "saved" ? savedModel : providers.find((p) => p.id === id)?.default_model || "")
            }}>
              {savedProvider && <option value="saved">已配置的云端服务（{savedProvider}）</option>}
              {providers.map((p) => <option value={p.id} key={p.id}>{p.name}</option>)}
            </select>
          </label>
          <label className="grid gap-1 text-sm">校对模型
            <Input list="person-review-models" value={model} onChange={(e) => { setModel(e.target.value); setInputPrice(""); setOutputPrice("") }} />
            <datalist id="person-review-models">{preset?.models?.map((m) => <option key={m} value={m} />)}</datalist>
          </label>
          <label className="grid gap-1 text-sm sm:col-span-2">API Key
            <Input type="password" autoComplete="off" value={key} placeholder="使用同一服务已保存的密钥时可留空"
              onChange={(e) => setKey(e.target.value)} />
          </label>
          <details className="sm:col-span-2">
            <summary className="cursor-pointer text-sm">自定义模型单价（美元 / 百万 token）</summary>
            <div className="mt-2 grid grid-cols-2 gap-3">
              <label className="grid gap-1 text-sm">输入单价<Input type="number" min="0" step="any" placeholder="留空用内置价表" value={inputPrice} onChange={(e) => setInputPrice(e.target.value)} /></label>
              <label className="grid gap-1 text-sm">输出单价<Input type="number" min="0" step="any" placeholder="留空用内置价表" value={outputPrice} onChange={(e) => setOutputPrice(e.target.value)} /></label>
            </div>
          </details>
          {interrupted && <Button disabled={!provider} onClick={() => launch(interrupted)}>
            继续校对 #{interrupted.id}（{interrupted.model}）
          </Button>}
          <Button variant={interrupted ? "outline" : "default"} disabled={!model.trim() || !provider || !!inputPrice !== !!outputPrice || Number(inputPrice) < 0 || Number(outputPrice) < 0}
            onClick={() => launch()}>{interrupted ? "重新开始校对" : "开始校对"}</Button>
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
          {job.batches > 0 && <div>
            <p className="font-medium">共 {job.total} 个词条 · {job.batches} 批</p>
            <p>{scanning ? "当前" : "最后处理"}第 {job.batch} / {job.batches} 批 · {job.stage}{job.group > 0 && ` · 第 ${job.group}/${job.groups} 组`}</p>
            <progress aria-label="词条处理进度" className="w-full" max={job.total} value={job.screened - job.candidates + job.reviewed} />
          </div>}
          <Usage data={job} />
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
            chooseBatch(1); setEdits({}); setFollowJob(id === job?.review_id)
            if (id) void run("读取记录…", async () => show(await apiFetch<Review>(path + "/" + id)))
          }}>
            <option value="" disabled>选择记录</option>
            {records.map((r) => <option key={r.id} value={r.id}>#{r.id} · {r.model} · {r.can_resume ? "可续跑 · " : ""}{
              r.status === "preview" ? "待确认" : r.status === "applied" ? "已应用" : "已撤销"
            }</option>)}
          </select>
        </label>}
        {review && <section className="grid gap-3">
          <p className="text-sm">筛查 {review.scanned}{review.total !== undefined ? "/" + review.total : ""} 个名称，已复核 {review.reviewed ?? review.candidates} 个候选，已出结果 {review.suggestions.length} 条。</p>
          <p className="font-medium">已确认 {appliedNames.length} 条 · 已实际改类 {changedCount} 条</p>
          {transitions.length > 0 && <ul className="flex flex-wrap gap-3 text-sm">{transitions.map(([label, count]) => <li key={label}>{label}：{count} 条</li>)}</ul>}
          {canApply && possible.length > 0 && <div className="flex flex-wrap items-center gap-3">
            <Button disabled={!!busy} onClick={() => applyResults(possible)}>
              一键应用全部 {possible.length} 条建议
            </Button>
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" disabled={!!busy} checked={selectedEligible.length === possible.length}
                onChange={(e) => setSelection(e.target.checked ? possible : [])} />全选所有批次
            </label>
            <Button variant="outline" disabled={!!busy || !selectedEligible.length}
              onClick={() => applyResults(selectedEligible)}>确认应用所选 {selectedEligible.length} 条</Button>
          </div>}
          {review.id !== job?.review_id && <Usage data={review} />}
          {batchCount > 0 && <div className="max-h-44 overflow-auto rounded border">
            <table className="w-full text-left text-sm">
              <caption className="sr-only">校对批次与分类变化</caption>
              <thead className="sticky top-0 bg-background"><tr>
                {["查看批次", "已出结果", "建议改类", "已实际改类"].map((h) => <th className="p-2" key={h}>{h}</th>)}
              </tr></thead>
              <tbody>{batches.map((r, i) => <tr key={i} className={batch === i+1 ? "bg-muted" : ""}>
                <td><Button variant="ghost" size="sm" aria-pressed={batch === i+1} onClick={() => chooseBatch(i+1)}>
                  第 {i+1} 批{scanning && job?.review_id === review.id && job.batch === i+1 ? " · 进行中" : ""}
                </Button></td>
                <td>{r.ready}{review.total !== undefined && review.meters && ` / ${Math.min(60, review.total-i*60)}`}</td>
                <td>{r.proposed}</td><td>{r.changed}</td>
              </tr>)}</tbody>
            </table>
          </div>}
          {review.meters && <Usage data={review.id === job?.review_id ? job : review} batch={batch} />}
          <p className="text-sm">本批已出结果 {visible.length} 条 · 建议改类 {changed.length} · 待判断 {undecided.length} · 保持原类 {visible.length - changed.length - undecided.length}</p>
          {visible.map((s) => <div className="space-y-1 rounded border p-3" key={s.name}>
            <label className="flex items-center gap-2 font-medium">
              {canApply && <input type="checkbox" disabled={!!busy || applied.has(s.name) || (!edits[s.name] && (s.retained || s.target === "uncertain"))}
                checked={applied.has(s.name) || (checked.has(s.name) && !!(edits[s.name] || (!s.retained && s.target !== "uncertain")))} onChange={(e) => setSelection((old) =>
                  e.target.checked ? [...old, s.name] : old.filter((n) => n !== s.name))} />}
              {s.name} · {labels[s.source ?? "person"]} → {labels[s.target]}（{s.retained ? "保持原类" : "AI 判断"}）
              {review.selected?.includes(s.name) && <span className="text-xs">{review.status === "undone" ? "曾选中" : "已选用"}</span>}
            </label>
            {s.source_types && s.source_types.length > 1 && (
              <p className="text-sm">章节分类冲突：{s.source_types.map((t) => labels[t]).join("、")}</p>
            )}
            {appliedNames.includes(s.name) && <p className="text-sm font-medium">已应用：{labels[s.source ?? "person"]} → {labels[review.applied_targets?.[s.name] ?? s.target]}</p>}
            {review.run_id && <div className="flex flex-wrap items-center gap-2">
              <label className="text-sm">人工分类
                <select aria-label={`调整${s.name}的分类`} className="ml-2 rounded border bg-background p-1" value={edits[s.name] ?? ""} disabled={!!busy}
                  onChange={(e) => setEdits((old) => ({ ...old, [s.name]: e.target.value as Category }))}>
                  <option value="">选择分类</option>
                  {Object.entries(labels).filter(([k]) => k !== "uncertain").map(([k, v]) => <option key={k} value={k}>{v}</option>)}
                </select>
              </label>
              <Button variant="outline" size="sm" disabled={!!busy || !edits[s.name]} onClick={() => run("正在保存人工分类…", async () => {
                const target = edits[s.name]
                await apiFetch(path + "/" + review.id + "/apply", { method: "POST",
                  body: JSON.stringify({ names: [s.name], targets: { [s.name]: target } }) })
                const selected = [...new Set([...appliedNames, s.name])]
                show({ ...review, status: "applied", selected, applied_count: selected.length,
                  applied_targets: { ...review.applied_targets, [s.name]: target } })
                setEdits((old) => { const next = { ...old }; delete next[s.name]; return next })
                onChanged(); setNotice(`已将「${s.name}」确认为${labels[target]}`)
              })}>保存分类</Button>
            </div>}
            <p className="text-sm">{s.reason}</p>
            {s.evidence.map((ev) => <blockquote className="border-l-2 pl-2 text-sm text-muted-foreground" key={ev.chapter + ":" + ev.start}>
              <Link className="mr-2 underline" to={novelPath(novelId, "read", "chapter=" + ev.chapter)}>第 {ev.chapter} 章</Link>
              {ev.text}
            </blockquote>)}
          </div>)}
          {review.status === "applied" && <Button variant="outline" disabled={!!busy}
            onClick={() => run("正在撤销…", async () => {
              const {count} = await apiFetch<{count: number}>(path + "/" + review.id + "/undo", { method: "POST" })
              show({ ...review, status: "undone" }); onChanged(); setNotice(`已撤销 ${count} 条修正`)
            })}>撤销本次校对的全部修正（{review.applied_count} 条）</Button>}
        </section>}
      </DialogContent>
    </Dialog>
  )
}
