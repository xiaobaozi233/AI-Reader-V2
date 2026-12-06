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
  fireEvent.click(screen.getByRole("button", { name: "开始校对" }))
  expect(await screen.findByRole("link", { name: "第 30 章" })).toBeInTheDocument()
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
  fireEvent.click(screen.getByRole("button", { name: /撤销本批修正/ }))
  await waitFor(() => expect(changed).toHaveBeenCalledTimes(2))
})
