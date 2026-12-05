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
  vi.mocked(apiFetch).mockImplementation(async (path, init) => {
    if (path.endsWith("/apply") || path.endsWith("/undo")) return { count: 1 }
    if (!init) return []
    return {
      id: 1, model: "review-model", provider: "test", status: "preview", scanned: 6, candidates: 2,
      suggestions: [
        { name: "青石印", source: "location", source_types: ["person", "location"], target: "item", reason: "原文作为物品使用", evidence: [{ chapter: 30, start: 0, text: "他拾起青石印。" }] },
        { name: "白狼", target: "uncertain", reason: "称呼有歧义", evidence: [] },
      ],
    }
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
  fireEvent.click(screen.getByRole("button", { name: /撤销本批修正/ }))
  await waitFor(() => expect(changed).toHaveBeenCalledTimes(2))
})
