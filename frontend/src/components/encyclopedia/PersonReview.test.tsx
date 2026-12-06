import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import { expect, it, vi } from "vitest"
import { apiFetch, fetchCloudConfig, fetchCloudProviders } from "@/api/client"
import { PersonReview } from "./PersonReview"

vi.mock("@/api/client", () => ({ apiFetch: vi.fn(), fetchCloudConfig: vi.fn(), fetchCloudProviders: vi.fn() }))

it("waits for evidence review and explicit selection before applying; allows batch undo", async () => {
  vi.mocked(fetchCloudProviders).mockResolvedValue({ providers: [
    { id: "test", name: "测试云端", base_url: "https://example.org", default_model: "review-model" },
  ] })
  vi.mocked(fetchCloudConfig).mockResolvedValue({ provider: "", base_url: "", model: "", has_api_key: false, api_key_masked: "" })
  const job = { id: "run1", status: "running", review_id: 1, steps: ["复核第二组"],
    batch: 1, batches: 1, group: 2, groups: 2, stage: "原文复核",
    meters: [{input: 100, output: 20, total: 120, usd: 0.005, reported: 2, missing: 0, unpriced: 0}], rates: [1, 2], price_source: "自填单价",
    total: 6, screened: 6, candidates: 3, reviewed: 2, checkpoints: 1 }
  const record = {
    id: 1, model: "review-model", provider: "test", status: "preview", scanned: 6, candidates: 3,
    reviewed: 2, run_id: "run1", applied_count: 0, selected: [] as string[],
    suggestions: [
      { name: "青石印", source: "location", source_types: ["person", "location"], target: "item", reason: "原文作为物品使用", evidence: [{ chapter: 30, start: 0, text: "他拾起青石印。" }] },
      { name: "白狼", target: "uncertain", reason: "称呼有歧义", evidence: [] },
    ],
  }
  let started = false
  vi.mocked(apiFetch).mockImplementation(async (path) => {
    if (path.endsWith("/plan")) return {total: 6, batches: 1}
    if (path.endsWith("/jobs")) { started = true; return { ...job } }
    if (path.endsWith("/jobs/current")) return started ? { ...job } : null
    if (path.endsWith("/stop")) { job.status = "stopped"; return { ...job } }
    if (path.endsWith("/apply")) {
      Object.assign(record, {status: "applied", selected: ["青石印"], applied_count: 1})
      return { count: 1 }
    }
    if (path.endsWith("/undo")) { record.status = "undone"; return { count: 1 } }
    if (path.endsWith("/1")) return { ...record }
    return []
  })
  const changed = vi.fn()
  render(<MemoryRouter><PersonReview novelId="demo" onClose={vi.fn()} onChanged={changed} /></MemoryRouter>)
  await screen.findByDisplayValue("review-model")
  expect(await screen.findByText(/待校对 6 个词条/)).toBeInTheDocument()
  fireEvent.click(screen.getByRole("button", { name: "开始校对" }))
  expect(await screen.findByRole("link", { name: "第 30 章" })).toBeInTheDocument()
  expect(screen.getByText(/当前第 1 \/ 1 批/)).toBeInTheDocument()
  expect(screen.getByText(/US\$ 0.005000/)).toBeInTheDocument()
  expect(screen.getByRole("button", { name: "确认应用所选 0 条" })).toBeDisabled()
  expect(screen.getByRole("checkbox", { name: /青石印.*地点.*物品/ })).toBeEnabled()
  expect(screen.getByText("章节分类冲突：人物、地点")).toBeInTheDocument()
  expect(screen.getByRole("checkbox", { name: /白狼/ })).toBeDisabled()
  fireEvent.click(screen.getByRole("checkbox", { name: /青石印/ }))
  expect(changed).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole("button", { name: "确认应用所选 1 条" }))
  await waitFor(() => expect(changed).toHaveBeenCalledTimes(1))
  expect(apiFetch).toHaveBeenCalledWith("/novels/demo/person-reviews/1/apply",
    { method: "POST", body: JSON.stringify({ names: ["青石印"] }) })
  expect(await screen.findByText("复核第二组", { selector: "p" })).toBeInTheDocument()
  fireEvent.click(screen.getByRole("button", { name: "停止校对" }))
  expect(await screen.findByText("已停止")).toBeInTheDocument()
  fireEvent.change(screen.getByRole("combobox", {name: "调整青石印的分类"}), {target: {value: "org"}})
  fireEvent.click(screen.getAllByRole("button", {name: "保存分类"})[0])
  await waitFor(() => expect(apiFetch).toHaveBeenCalledWith("/novels/demo/person-reviews/1/apply",
    {method: "POST", body: JSON.stringify({names: ["青石印"], targets: {"青石印": "org"}})}))
  fireEvent.click(await screen.findByRole("button", { name: /撤销本次校对的全部修正/ }))
  await waitFor(() => expect(changed).toHaveBeenCalledTimes(3))
})

it("offers the saved checkpoint after reopening and continues the original record", async () => {
  vi.mocked(fetchCloudProviders).mockResolvedValue({ providers: [
    { id: "test", name: "云端", base_url: "https://example.org", default_model: "new-model" },
  ] })
  vi.mocked(fetchCloudConfig).mockResolvedValue({ provider: "", base_url: "", model: "", has_api_key: false, api_key_masked: "" })
  const record = { id: 12, provider: "test", model: "original-model", status: "preview",
    can_resume: true, applied_count: 0, scanned: 60, candidates: 10, reviewed: 8, suggestions: [] }
  vi.mocked(apiFetch).mockImplementation(async (path) => {
    if (path.endsWith("/jobs/current")) return null
    if (path.endsWith("/plan")) return {total: 69, batches: 2}
    if (path.endsWith("/jobs")) return {id: "attempt2", review_id: 12, batch: 1, batches: 2, status: "running",
      steps: ["正在从已保存的进度继续校对"], total: 69, screened: 60, candidates: 10, reviewed: 8, checkpoints: 0}
    if (path.endsWith("/12")) return record
    return [record]
  })
  render(<MemoryRouter><PersonReview novelId="book" onClose={vi.fn()} onChanged={vi.fn()} /></MemoryRouter>)
  fireEvent.click(await screen.findByRole("button", { name: /继续校对 #12/ }))
  expect(await screen.findByText("校对中")).toBeInTheDocument()
  expect(apiFetch).toHaveBeenCalledWith("/novels/book/person-reviews/jobs", {
    method: "POST", body: JSON.stringify({provider: "test", model: "original-model", api_key: null, resume_id: 12}),
  })
})

it("applies all eligible finished batches in one click and preserves selections across batch navigation", async () => {
  const entry = (name: string, batch: number, target = "item", retained = false) =>
    ({name, batch, source: "person", target, retained, reason: "已复核", evidence: []})
  const record = { id: 21, run_id: "job", provider: "test", model: "model", total: 62, scanned: 62,
    status: "applied", selected: ["已处理"], applied_count: 1, reviewed: 5, candidates: 5, meters: [],
    suggestions: [entry("玉佩", 1), entry("已处理", 1), entry("青石剑", 2),
      entry("待判断", 2, "uncertain"), entry("原类正确", 2, "person", true)] }
  const apply = vi.fn()
  vi.mocked(fetchCloudProviders).mockResolvedValue({providers: []})
  vi.mocked(fetchCloudConfig).mockResolvedValue({provider: "", base_url: "", model: "", has_api_key: false, api_key_masked: ""})
  vi.mocked(apiFetch).mockImplementation(async (path, init) => {
    if (path.endsWith("/jobs/current")) return null
    if (path.endsWith("/plan")) return {total: 62, batches: 2}
    if (path.endsWith("/21")) return record
    if (path.endsWith("/apply")) { apply(JSON.parse(String(init?.body))); return { count: 2 } }
    return [record]
  })
  render(<MemoryRouter><PersonReview novelId="novel" onClose={vi.fn()} onChanged={vi.fn()} /></MemoryRouter>)
  fireEvent.change(await screen.findByLabelText("校对记录"), {target: {value: "21"}})
  const selectAll = await screen.findByLabelText("全选所有批次")
  fireEvent.click(selectAll)
  fireEvent.click(screen.getByRole("button", {name: "第 2 批"}))
  expect(screen.getByLabelText(/青石剑.*AI 判断/)).toBeChecked()
  expect(screen.getByRole("button", {name: "确认应用所选 2 条"})).toBeEnabled()
  fireEvent.click(selectAll)
  expect(screen.getByRole("button", {name: "确认应用所选 0 条"})).toBeDisabled()
  fireEvent.click(screen.getByRole("button", {name: "一键应用全部 2 条建议"}))
  await waitFor(() => expect(apply).toHaveBeenCalledExactlyOnceWith({names: ["玉佩", "青石剑"]}))
  expect(await screen.findByText("已应用 2 条修正")).toBeInTheDocument()
})
