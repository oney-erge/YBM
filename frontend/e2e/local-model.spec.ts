import { expect, type Page, test } from "@playwright/test"

// Getting a local model on the first screen, with the backend mocked at the
// HTTP boundary: no Ollama, then Ollama with nothing in it, a download that
// can be stopped, and a model in use. The wizard used to say "selected" here
// with nothing installed.

type Json = Record<string, unknown>

const OFFERED = [
  { tag: "qwen3.5:9b", label: "Qwen3.5 9B", download_gb: 6.6, about: "The model YBM is measured with.",
    fit: { status: "slow", reason: "Needs about 7 GB of graphics memory; you have 4 GB, so part of it runs on the processor, and that is slow." } },
  { tag: "qwen3.5:4b", label: "Qwen3.5 4B", download_gb: 3.4, about: "For a smaller graphics card.",
    fit: { status: "fits", reason: "Needs about 4 GB of graphics memory; you have 4 GB." } },
]

const PROVIDERS = [["anthropic", "Anthropic"], ["openai", "OpenAI"]].map(([key, label]) => ({
  key, label, kind: "openai_compatible", base_url: "https://example.test/v1", api_key_env: `${key.toUpperCase()}_API_KEY`, default_model: "m",
  needs_key: true, local: false, lists_models: true, keys_url: null, notes: "", example_models: [],
}))

async function mockFirstRun(page: Page) {
  const state = { ollama: false, installed: [] as string[], download: null as Json | null, using: "", asked: [] as string[], keys: [] as Json[] }
  await page.route("**/admin/api/**", async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace(/^\/admin/, "")
    if (path === "/api/bootstrap") {
      return route.fulfill({
        json: {
          token_required: false, authenticated: true, onboarding_complete: false, llm_reachable: Boolean(state.using),
          model: { configured: Boolean(state.using), model: state.using || null, provider: null, local: true, key_env: null },
          version: "0-e2e",
        },
      })
    }
    if (path === "/api/setup/detect") {
      return route.fulfill({
        json: {
          ollama: { available: state.installed.length > 0, reachable: state.ollama, models: state.installed, recommended: state.installed[0] ?? null },
          local_models: OFFERED.map((model) => ({
            ...model, installed: state.installed.includes(model.tag), recommended: model.tag === "qwen3.5:4b",
          })),
          in_container: false, localdeploy_root_present: false, found_keys: state.keys, telegram_token_present: false,
          current_llm_profile: "onboard", llm_configured: Boolean(state.using), telegram_enabled: false,
        },
      })
    }
    if (path === "/api/setup/local-model") {
      if (request.method() === "POST") {
        const { model } = request.postDataJSON() as { model: string }
        state.asked.push(model)
        state.download = { id: `d${state.asked.length}`, model, state: "running", completed: 1_700_000_000, total: 3_400_000_000, step: "", error: null, note: null }
        return route.fulfill({ json: { using: null, download: state.download } })
      }
      if (request.method() === "DELETE") state.download = { ...state.download, state: "stopped" }
      return route.fulfill({ json: { download: state.download } })
    }
    if (path === "/api/channels") return route.fulfill({ json: { channels: [] } })
    if (path === "/api/llm/providers" || path === "/api/setup/llm/providers") return route.fulfill({ json: { providers: PROVIDERS } })
    return route.fulfill({ status: 404, json: { detail: `No mock for ${path}` } })
  })
  return state
}

test("from no Ollama to a model in use, without leaving the page", async ({ page }) => {
  const state = await mockFirstRun(page)
  await page.goto("./")

  await expect(page.getByRole("link", { name: "Get Ollama" })).toHaveAttribute("href", "https://ollama.com/download")
  await expect(page.getByRole("link", { name: /watch three recorded tasks/ })).toHaveAttribute("href", "/admin/replay/index.html")

  // Ollama is installed meanwhile: the page finds out by itself.
  state.ollama = true
  const offers = page.getByRole("button", { name: /download .* GB and use it/ })
  await expect(offers).toHaveCount(2, { timeout: 10_000 })
  // The one that fits this computer comes first, and the other says why not.
  await expect(offers.first()).toContainText("Qwen3.5 4B: download 3.4 GB and use it")
  await expect(offers.nth(1)).toContainText("that is slow")

  await offers.first().click()
  await expect(page.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "50")
  await expect(page.getByText("1.7 of 3.4 GB")).toBeVisible()
  expect(state.asked).toEqual(["qwen3.5:4b"])

  state.download = { ...state.download, state: "done", completed: 3_400_000_000, note: "qwen3.5:4b is ready and in use." }
  state.installed = ["qwen3.5:4b"]
  state.using = "qwen3.5:4b"
  await expect(page.getByText("qwen3.5:4b is ready and in use.")).toBeVisible()
  await page.getByRole("button", { name: "Continue" }).click()
  await expect(page.getByText("Where can you reach it?")).toBeVisible()
})

test("a download can be stopped, and a failed one says why", async ({ page }) => {
  const state = await mockFirstRun(page)
  state.ollama = true
  await page.goto("./")

  await page.getByRole("button", { name: /Qwen3.5 9B/ }).click()
  await page.getByRole("button", { name: "Stop" }).click()
  await expect(page.getByText(/Stopped. What was downloaded is kept/)).toBeVisible()

  await page.getByRole("button", { name: /Qwen3.5 9B/ }).click()
  await expect(page.getByRole("progressbar")).toBeVisible()
  state.download = { ...state.download, state: "failed", error: "no space left on device" }
  await expect(page.getByRole("alert")).toContainText("no space left on device")
  await expect(page.getByRole("button", { name: /Qwen3.5 9B/ })).toBeEnabled()
})

test("a key that is only found on the computer is offered, and says where messages would go", async ({ page }) => {
  const state = await mockFirstRun(page)
  state.keys = [{ provider: "openai", label: "OpenAI", env: "OPENAI_API_KEY" }]
  await page.goto("./")

  // Nothing is chosen for the person: the local models still come first.
  await expect(page.getByRole("link", { name: "Get Ollama" })).toBeVisible()
  await page.getByText("Or use another model server, or an API key").click()
  await expect(page.getByLabel("Provider")).toHaveValue("openai")
  await expect(page.getByText(/OPENAI_API_KEY is set on this computer. YBM does not use it unless you choose it here/)).toBeVisible()
  await expect(page.getByRole("button", { name: "Check" })).toBeEnabled()

  await page.getByLabel("Provider").selectOption("anthropic")
  await expect(page.getByRole("button", { name: "Check" })).toBeDisabled()
})
