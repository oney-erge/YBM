import { z } from "zod"

/**
 * Client for the existing FastAPI admin API (`/admin/api/*`,
 * backend/src/agent_control/admin.py). The backend returns untyped Python
 * dicts, so every response is parsed with a Zod schema at the boundary -
 * see docs/archive/UI_REWRITE_PLAN.md §15.4 ("Contract tests - the drift guard"):
 * a backend shape change should fail loudly here, not render `undefined`.
 *
 * Same-origin only, by design (docs/archive/UI_REWRITE_PLAN.md §4) - this app is
 * always served from the same origin as the backend (Vite proxy in dev,
 * static mount in prod), so requests are plain relative fetches with no
 * base URL to configure.
 */

const ADMIN_TOKEN_STORAGE_KEY = "ybm-admin-token"

// Never localStorage - limits XSS blast radius (plan §4). Seeded
// synchronously at module load (before any component renders or query
// fires), checking two sources in order:
//  1. A `?token=` URL param - how every launcher's auto-opened browser tab
//     carries the auto-generated AGENT_ADMIN_TOKEN, so the one-click flow
//     never shows a token screen. Stripped from the URL immediately
//     (history.replaceState) so it never lingers in browser history or gets
//     shared via a copied link.
//  2. sessionStorage - so a page refresh during the same tab session
//     doesn't force re-entering the token.
// Neither survives closing the tab, so a token handed over this way is also
// exchanged for a lasting HttpOnly session cookie (establishSession below):
// that, not this variable, is what keeps a later visit signed in.
let launchTokenCaptured = false
let adminToken: string | null = (() => {
  try {
    const url = new URL(window.location.href)
    const urlToken = url.searchParams.get("token")
    if (urlToken) {
      url.searchParams.delete("token")
      window.history.replaceState({}, "", url.pathname + url.search + url.hash)
      sessionStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, urlToken)
      launchTokenCaptured = true
      return urlToken
    }
    return sessionStorage.getItem(ADMIN_TOKEN_STORAGE_KEY)
  } catch {
    return null
  }
})()

/**
 * Trade the token this tab holds for a lasting sign-in: an HttpOnly,
 * SameSite=Strict cookie the server sets (backend admin.py, `/api/session`).
 * From then on a closed-and-reopened browser, a bookmark, or the tray icon's
 * "Open" lands signed in, and nobody ever has to find the token in `.env`.
 *
 * Best effort by design: if it fails the current tab still works through the
 * header, and the only cost is being asked for the token on a later visit.
 */
export async function establishSession(): Promise<void> {
  if (!adminToken) return
  try {
    await fetch("/admin/api/session", {
      method: "POST",
      headers: { "X-Agent-Control-Admin-Token": adminToken },
      credentials: "same-origin",
    })
  } catch {
    // offline or blocked - see above
  }
}

if (launchTokenCaptured) {
  void establishSession()
}

export function setAdminToken(token: string): void {
  adminToken = token
  try {
    sessionStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, token)
  } catch {
    // sessionStorage unavailable (private mode, etc.) - token still works
    // for this page load, just won't survive a refresh.
  }
}

export function getAdminToken(): string | null {
  return adminToken
}

export class ApiError extends Error {
  status: number

  // Explicit field + assignment, not a constructor parameter property -
  // tsconfig's erasableSyntaxOnly (Node's native type-stripping mode)
  // disallows parameter properties since they emit real runtime code, not
  // just erasable type annotations.
  constructor(status: number, message: string) {
    super(message)
    this.status = status
    this.name = "ApiError"
  }
}

async function apiFetch<T>(
  path: string,
  schema: z.ZodType<T>,
  init?: RequestInit,
): Promise<T> {
  const headers = new Headers(init?.headers)
  if (adminToken) {
    headers.set("X-Agent-Control-Admin-Token", adminToken)
  }
  // FormData (file uploads) must keep the browser-generated multipart
  // boundary in its own Content-Type - forcing application/json here would
  // send the file as an unparseable body.
  if (init?.body && !(init.body instanceof FormData)) {
    headers.set("Content-Type", "application/json")
  }

  const response = await fetch(`/admin${path}`, { ...init, headers })

  if (!response.ok) {
    let detail = response.statusText
    try {
      const body = (await response.json()) as { detail?: unknown }
      if (typeof body.detail === "string") {
        detail = body.detail
      } else if (Array.isArray(body.detail)) {
        const messages = body.detail.flatMap((issue: unknown) => {
          if (issue && typeof issue === "object" && "msg" in issue && typeof issue.msg === "string") {
            return [issue.msg]
          }
          return []
        })
        if (messages.length) detail = messages.join("; ")
      }
    } catch {
      // response body wasn't JSON - keep statusText
    }
    throw new ApiError(response.status, detail)
  }

  const data: unknown = await response.json()
  const parsed = schema.safeParse(data)
  if (!parsed.success) {
    // A contract violation: the backend returned a shape this client
    // doesn't understand. Surfacing this loudly (not silently rendering
    // `undefined`) is the whole point of parsing at the boundary.
    console.error(`API contract mismatch for ${path}:`, parsed.error)
    throw new ApiError(response.status, `Unexpected response shape from ${path}`)
  }
  return parsed.data
}

// ---- Task ------------------------------------------------------------

export const TaskStatusSchema = z.enum([
  "received",
  "interpreting",
  "clarifying",
  "planned",
  "awaiting_approval",
  "awaiting_external",
  "running",
  "paused",
  "retrying",
  "blocked",
  "completed",
  "cancelled",
  "failed",
])
export type TaskStatus = z.infer<typeof TaskStatusSchema>

export const ArtifactSchema = z.object({
  id: z.string(),
  task_id: z.string().nullable(),
  type: z.string(),
  uri: z.string().nullable(),
  content_preview: z.string().nullable(),
  metadata: z.record(z.string(), z.unknown()),
  created_at: z.string(),
})
export type Artifact = z.infer<typeof ArtifactSchema>

const ArtifactDownloadGrantSchema = z.object({
  url: z.string().startsWith("/admin/api/artifacts/"),
  expires_in_seconds: z.number().int().positive(),
})

/**
 * Browser navigations cannot attach the normal admin-token header. Ask the
 * authenticated API for a short-lived URL that is valid only for this one
 * artifact and requested disposition; the long-lived token never enters a
 * URL, browser history, or referrer.
 */
export function createArtifactDownloadGrant(artifactId: string, options: { inline?: boolean } = {}) {
  const query = options.inline ? "?inline=true" : ""
  return apiFetch(
    `/api/artifacts/${encodeURIComponent(artifactId)}/download-grant${query}`,
    ArtifactDownloadGrantSchema,
    { method: "POST" },
  )
}

export const TaskRecordSchema = z.object({
  id: z.string(),
  objective: z.string(),
  status: TaskStatusSchema,
  conversation_id: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
  clarification_token: z.string().optional(),
  metadata: z.record(z.string(), z.unknown()),
  allowed_actions: z.array(z.enum(["pause", "resume", "cancel"])).optional(),
  // Only populated by the chat endpoints (docs/archive/UI_UX_AUDIT.md Phase 1's
  // artifact cards) - optional so /api/tasks and /api/tasks/{id}/trace,
  // which don't send this key, still parse.
  artifacts: z.array(ArtifactSchema).optional(),
})
export type TaskRecord = z.infer<typeof TaskRecordSchema>

// ---- Chat --------------------------------------------------------------

const ChatMessagesResponseSchema = z.object({
  conversation_id: z.string(),
  tasks: z.array(TaskRecordSchema),
})

const ChatSendResponseSchema = z.object({
  conversation_id: z.string(),
  task: TaskRecordSchema,
})

export function listChatMessages(limit = 50, projectId?: string) {
  const project = projectId ? `&project_id=${encodeURIComponent(projectId)}` : ""
  return apiFetch(`/api/chat/messages?limit=${limit}${project}`, ChatMessagesResponseSchema)
}

export function sendChatMessage(text: string, attachmentIds: string[] = [], projectId?: string, replyToTaskId?: string, questionToken?: string) {
  return apiFetch("/api/chat/messages", ChatSendResponseSchema, {
    method: "POST",
    body: JSON.stringify({ text, attachment_ids: attachmentIds, project_id: projectId, reply_to_task_id: replyToTaskId, question_token: questionToken }),
  })
}

const ChatAttachmentUploadResponseSchema = z.object({
  artifact_id: z.string(),
  file_name: z.string().nullable(),
  size_bytes: z.number(),
})
export type ChatAttachmentUpload = z.infer<typeof ChatAttachmentUploadResponseSchema>

export function uploadChatAttachment(file: File) {
  const form = new FormData()
  form.append("file", file)
  return apiFetch("/api/chat/attachments", ChatAttachmentUploadResponseSchema, {
    method: "POST",
    body: form,
  })
}

// ---- Bootstrap -----------------------------------------------------------

// The model first run picked for you, so the console can say so. Optional: a
// backend that predates it simply shows nothing rather than failing.
export const ActiveModelSchema = z.object({
  configured: z.boolean(),
  model: z.string().nullable(),
  provider: z.string().nullable(),
  local: z.boolean(),
  // Name (never the value) of the environment variable supplying the key, when
  // one from the person's own environment is in use.
  key_env: z.string().nullable(),
})
export type ActiveModel = z.infer<typeof ActiveModelSchema>

export const BootstrapResponseSchema = z.object({
  token_required: z.boolean(),
  // Whether this browser is already signed in (a valid session cookie or token
  // header). Defaults to true so an older backend that predates the field never
  // locks anyone behind the token screen.
  authenticated: z.boolean().default(true),
  onboarding_complete: z.boolean(),
  llm_reachable: z.boolean(),
  model: ActiveModelSchema.optional(),
  version: z.string(),
})
export type Bootstrap = z.infer<typeof BootstrapResponseSchema>

export function getBootstrap() {
  return apiFetch("/api/bootstrap", BootstrapResponseSchema)
}

// ---- Setup detection (docs/archive/UI_REWRITE_PLAN.md's first-run wizard) --------
//
// Real detection so the wizard asks real questions instead of blind ones -
// an actual Ollama model list, and "already configured" booleans (never
// values) for LocalDeploy/a cloud key/Telegram, matching bootstrap.py's
// _prompt_llm_choice/_prompt_telegram_choice CLI logic exactly so the
// browser wizard and the (still-available, headless-friendly) `ybm onboard`
// CLI wizard make the same decisions from the same signals.

export const SetupDetectResponseSchema = z.object({
  ollama: z.object({
    available: z.boolean(),
    // Distinct from `available`: a reachable server with nothing pulled is the
    // one onboarding step that otherwise sends the user away to find a model
    // name. Optional so an older backend still validates.
    reachable: z.boolean().optional(),
    models: z.array(z.string()),
    recommended: z.string().nullable().optional(),
  }),
  // The models YBM can get by itself (llm/ollama.py), each with whether it
  // fits this computer.
  local_models: z.array(z.object({
    tag: z.string(),
    label: z.string(),
    download_gb: z.number(),
    about: z.string(),
    installed: z.boolean(),
    recommended: z.boolean(),
    fit: z.object({ status: z.enum(["fits", "slow", "unknown"]), reason: z.string().nullable() }),
  })),
  in_container: z.boolean(),
  localdeploy_root_present: z.boolean(),
  // Cloud keys set somewhere on this computer. YBM offers them and uses none until the person picks it.
  found_keys: z.array(z.object({ provider: z.string(), label: z.string(), env: z.string() })),
  telegram_token_present: z.boolean(),
  current_llm_profile: z.string(),
  llm_configured: z.boolean(),
  telegram_enabled: z.boolean(),
})
export type SetupDetect = z.infer<typeof SetupDetectResponseSchema>
export type FoundKey = SetupDetect["found_keys"][number]

export function getSetupDetect() {
  return apiFetch("/api/setup/detect", SetupDetectResponseSchema)
}

const ModelDownloadSchema = z.object({
  id: z.string(),
  model: z.string(),
  state: z.enum(["running", "stopping", "stopped", "failed", "done"]),
  completed: z.number(),
  total: z.number(),
  step: z.string(),
  error: z.string().nullable(),
  note: z.string().nullable(),
})
export type ModelDownload = z.infer<typeof ModelDownloadSchema>
const ModelDownloadResponseSchema = z.object({ download: ModelDownloadSchema.nullable() })

export function getModelDownload() {
  return apiFetch("/api/setup/local-model", ModelDownloadResponseSchema)
}

/** Use a model of the Ollama on this computer, downloading it first when it is
 * not there: `using` is set when it is in use now, `download` when it is on
 * its way. */
export function selectLocalModel(model: string) {
  return apiFetch("/api/setup/local-model", ModelDownloadResponseSchema.extend({ using: z.string().nullable() }), {
    method: "POST",
    body: JSON.stringify({ model }),
  })
}

export function stopModelDownload() {
  return apiFetch("/api/setup/local-model", ModelDownloadResponseSchema, { method: "DELETE" })
}

// ---- VS Code bridge status -------------------------------------------

// admin.py's _vscode_summary() - tools/vscode_bridge.py's VSCodeHeartbeat/
// VSCodeWorkspaceState. terminal_outputs is deliberately left untyped
// (passthrough) - this client never reads it.
const VSCodeHeartbeatSchema = z.object({
  instance_id: z.string(),
  workspace_folders: z.array(z.string()),
  active_file: z.string().nullable(),
  diagnostics_count: z.number().int(),
  observed_at: z.string(),
})

const VSCodeWorkspaceStateSchema = z.object({
  instance_id: z.string(),
  workspace_folders: z.array(z.string()),
  active_file: z.string().nullable(),
  open_files: z.array(z.string()),
  diagnostics_count: z.number().int(),
  observed_at: z.string(),
}).passthrough()

export const VSCodeStatusSchema = z.object({
  connected: z.boolean(),
  status: z.enum(["connected", "stale", "waiting"]),
  last_seen_at: z.string().nullable(),
  last_seen_age_seconds: z.number().int().nullable(),
  heartbeat: VSCodeHeartbeatSchema.nullable(),
  state: VSCodeWorkspaceStateSchema.nullable(),
  pending_terminal_commands: z.number().int(),
}).passthrough()
export type VSCodeStatus = z.infer<typeof VSCodeStatusSchema>

// ---- Summary (health indicator) ------------------------------------------

// /api/summary returns a much larger payload (config, audit, schedules,
// tool registry, ...) - only the fields this client actually reads are
// declared, via .passthrough(), so an unrelated field being added upstream
// doesn't break this schema. Fields it *does* read are still fully validated.
const SummarySchema = z.object({
  status: z.string(),
  tasks: z.array(TaskRecordSchema),
  task_pagination: z.object({ total: z.number().int() }),
  vscode: VSCodeStatusSchema,
  warnings: z.array(z.string()),
  config: z.object({
    llm: z.object({ default_profile: z.string() }).passthrough(),
    adapters: z.object({
      workspace: z.object({ enabled: z.boolean(), root_dir: z.string() }).passthrough(),
    }).passthrough(),
  }).passthrough(),
  database: z.object({ database_url: z.string(), path: z.string() }).passthrough(),
  integrations: z.object({
    telegram: z.object({ enabled: z.boolean(), token_present: z.boolean() }).passthrough(),
    llm: z.object({ default_profile_configured: z.boolean() }).passthrough(),
  }).passthrough(),
}).passthrough()
export type Summary = z.infer<typeof SummarySchema>

// ACTIVE_STATUSES mirrors admin_streamlit.py's own constant of the same
// name - kept in sync manually since the backend doesn't expose "active"
// as a first-class concept, only individual task statuses.
export const ACTIVE_STATUSES = new Set<TaskStatus>([
  "received", "interpreting", "planned", "running",
  "retrying", "awaiting_approval", "awaiting_external",
])

export function getSummary(taskLimit = 5) {
  return apiFetch(`/api/summary?task_limit=${taskLimit}`, SummarySchema)
}

export function countActive(tasks: TaskRecord[]): number {
  return tasks.filter((task) => ACTIVE_STATUSES.has(task.status)).length
}

// ---- Approvals (Evidence Pack, docs/archive/UI_REWRITE_PLAN.md §11) --------------

export const RiskLevelSchema = z.enum(["low", "medium", "high", "critical"])
export type RiskLevel = z.infer<typeof RiskLevelSchema>

const ApprovalStatusSchema = z.enum([
  "pending", "approved", "consumed", "rejected", "expired", "cancelled",
])

const ApprovalRequestSchema = z.object({
  id: z.string(),
  task_id: z.string(),
  // Capability is a large, evolving enum (~150 values) - a plain string
  // avoids this client needing to be kept in lockstep with every capability
  // the backend adds; RiskLevel and ApprovalStatus are small and stable
  // enough to validate exactly.
  capability: z.string(),
  risk_level: RiskLevelSchema,
  summary: z.string(),
  action_payload: z.record(z.string(), z.unknown()),
  status: ApprovalStatusSchema,
  expires_at: z.string(),
  created_at: z.string(),
})
export type ApprovalRequest = z.infer<typeof ApprovalRequestSchema>

const BlastRadiusSchema = z.object({
  files: z.array(z.string()),
  urls: z.array(z.string()),
  commands: z.array(z.string()),
})

const PendingApprovalItemSchema = z.object({
  approval: ApprovalRequestSchema,
  task_objective: z.string().nullable(),
  task_status: TaskStatusSchema.nullable(),
  capability_max_risk_level: RiskLevelSchema.nullable(),
  blast_radius: BlastRadiusSchema,
})
export type PendingApprovalItem = z.infer<typeof PendingApprovalItemSchema>

const PendingApprovalsResponseSchema = z.object({
  approvals: z.array(PendingApprovalItemSchema),
})

const ApprovalGrantSchema = z.object({
  id: z.string(),
  task_id: z.string(),
  tool_name: z.string(),
  capability: z.string(),
  granted_from_approval_id: z.string(),
  created_at: z.string(),
  expires_at: z.string(),
  // docs/ROADMAP.md "scoped temporary authority" - all four absent on a
  // grant created before this shipped, hence the defaults rather than
  // required fields.
  scope: z.string().nullable().default(null),
  max_operations: z.number().int().nullable().default(null),
  operations_used: z.number().int().default(0),
  revoked: z.boolean().default(false),
})
export type ApprovalGrant = z.infer<typeof ApprovalGrantSchema>

const DecideApprovalResponseSchema = z.object({
  approval: ApprovalRequestSchema.nullable(),
  grant: ApprovalGrantSchema.nullable(),
})

export function listPendingApprovals() {
  return apiFetch("/api/approvals", PendingApprovalsResponseSchema)
}

const ActiveGrantItemSchema = z.object({
  grant: ApprovalGrantSchema,
  task_objective: z.string().nullable(),
  task_status: TaskStatusSchema.nullable(),
})
export type ActiveGrantItem = z.infer<typeof ActiveGrantItemSchema>

const ActiveGrantsResponseSchema = z.object({ grants: z.array(ActiveGrantItemSchema) })

export function listActiveGrants() {
  return apiFetch("/api/grants", ActiveGrantsResponseSchema)
}

const RevokeGrantResponseSchema = z.object({
  grant: ApprovalGrantSchema.nullable(),
  revoked: z.boolean(),
})

export function revokeGrant(grantId: string) {
  return apiFetch(`/api/grants/${encodeURIComponent(grantId)}/revoke`, RevokeGrantResponseSchema, {
    method: "POST",
  })
}

export type ApprovalDecision = "approve" | "reject" | "approve_for_task"

export function decideApproval(approvalId: string, decision: ApprovalDecision) {
  return apiFetch(`/api/approvals/${approvalId}/decide`, DecideApprovalResponseSchema, {
    method: "POST",
    body: JSON.stringify({ decision }),
  })
}

// Risk ordering for a plain-English "exceeds your configured ceiling"
// comparison in the Evidence Pack's Authority field - mirrors
// policy/engine.py's RISK_ORDER.
export const RISK_ORDER: Record<RiskLevel, number> = { low: 1, medium: 2, high: 3, critical: 4 }

// ---- Tasks + Trace (docs/archive/UI_REWRITE_PLAN.md §12) --------------------------

const TaskListResponseSchema = z.object({
  tasks: z.array(TaskRecordSchema),
  pagination: z.object({
    limit: z.number().int(),
    offset: z.number().int(),
    total: z.number().int(),
    has_more: z.boolean(),
  }),
})

export function listTasks(limit = 50, offset = 0) {
  return apiFetch(`/api/tasks?limit=${limit}&offset=${offset}`, TaskListResponseSchema)
}

const ClearTaskHistoryResponseSchema = z.object({ deleted_tasks: z.number().int(), include_active: z.boolean() })

export function clearTaskHistory(includeActive: boolean) {
  return apiFetch(`/api/tasks?include_active=${includeActive}`, ClearTaskHistoryResponseSchema, {
    method: "DELETE",
  })
}

// One tool_invocations row (storage/repositories.py's ToolInvocationRepository.
// list_for_task) - request/result are the full serialized ToolCallRequest/
// ToolCallResult, deliberately loose (z.record) rather than exhaustively
// typed: every tool's input/output shape differs, and the trace view only
// ever reads a handful of well-known keys out of them (origin, tool_name,
// input, output, error_message, ...) via optional chaining, not the whole
// shape.
const ToolInvocationSchema = z.object({
  id: z.string(),
  task_id: z.string(),
  tool_name: z.string(),
  capability: z.string(),
  request: z.record(z.string(), z.unknown()).nullable(),
  result: z.record(z.string(), z.unknown()).nullable(),
  status: z.string(),
  created_at: z.string(),
  completed_at: z.string().nullable(),
})
export type ToolInvocation = z.infer<typeof ToolInvocationSchema>

// A single tool call's own ToolVerification (schemas.py) - the per-step
// counterpart to the task-wide aggregate in ReceiptVerificationSchema below.
const ToolVerificationSchema = z.object({
  checked: z.number().int(),
  verified: z.number().int(),
  missing: z.array(z.string()),
  detail: z.string(),
})

// One operator_history entry (orchestration/worker.py) - the step-by-step
// record of what the Operator loop decided and did. output_summary/error/
// origin/parallel are all conditionally present depending on the step kind
// (see worker.py's various history.append() call sites), hence .optional()
// rather than .nullable() throughout - the key is sometimes absent, not
// present-with-null.
const OperatorHistoryEntrySchema = z.object({
  tool_name: z.string().nullable(),
  input: z.unknown().optional(),
  status: z.string(),
  output_summary: z.string().nullable().optional(),
  error: z.string().nullable().optional(),
  origin: z.string().optional(),
  parallel: z.boolean().optional(),
  // Set server-side (admin.py's _enrich_operator_history, docs/archive/UI_UX_AUDIT.md
  // Phase 14) by joining on request_id - always present in the response
  // (unlike the fields above), but null for entries that don't correspond
  // to exactly one tool call: pseudo-checks, delegate summaries, refusals.
  duration_ms: z.number().nullable(),
  // The real parent-child link (docs/archive/UI_UX_AUDIT.md Phase 14e) - the same id
  // on this step's ToolCallRequest.parent_step_id and LLMCall.step_id.
  // .optional() because entries recorded before this shipped have no such
  // key at all, not a present-but-null one.
  step_id: z.string().nullable().optional(),
  // "untrusted_external" when this step's tool declared its output as
  // content YBM does not control (docs/THREAT_MODEL.md) - joined the same
  // way as duration_ms, so always present but null when undeclared.
  content_trust: z.string().nullable(),
  // The step's own ToolVerification (schemas.py), joined the same way -
  // null both when the step never succeeded and when it succeeded but its
  // tool has no verify() hook for that operation. Never present-but-empty
  // in the "no hook" case: an empty ToolVerification would mean "checked,
  // found nothing wrong", which is a different, stronger claim.
  verification: ToolVerificationSchema.nullable(),
})
export type OperatorHistoryEntry = z.infer<typeof OperatorHistoryEntrySchema>

const TokenUsageSourceSchema = z.object({
  calls: z.number().int(),
  prompt_tokens: z.number().int().optional(),
  completion_tokens: z.number().int().optional(),
  total_tokens: z.number().int().optional(),
})

const TokenUsageSchema = z.object({
  calls: z.number().int(),
  prompt_tokens: z.number().int().optional(),
  completion_tokens: z.number().int().optional(),
  total_tokens: z.number().int().optional(),
  by_source: z.record(z.string(), TokenUsageSourceSchema).optional(),
  last_model: z.string().optional(),
  // Sticky for the whole task once any call falls back to a secondary
  // profile (docs/ROADMAP.md 4.4: "an unexplained fallback is a silent
  // quality change") - absent, not false, when no call ever needed one.
  fallback_used: z.boolean().optional(),
})
export type TokenUsage = z.infer<typeof TokenUsageSchema>

// "effect" (docs/archive/UI_UX_AUDIT.md Phase 14): what actually happened to this
// item - read/created/modified/moved/deleted/command_executed/
// website_visited/message_sent/other - replacing the earlier "everything
// is just touched" wording fix (Phase 8) with a real per-item label.
// "other" is an honest fallback for a tool/operation pair the backend's
// classifier doesn't recognize yet, not a bug.
export const EvidenceEffectSchema = z.enum([
  "read", "created", "modified", "moved", "deleted",
  "command_executed", "website_visited", "message_sent", "other",
])
export type EvidenceEffect = z.infer<typeof EvidenceEffectSchema>

export const EvidenceItemSchema = z.object({
  value: z.string(),
  tool_name: z.string().nullable(),
  at: z.string().nullable(),
  effect: EvidenceEffectSchema,
})
export type EvidenceItem = z.infer<typeof EvidenceItemSchema>

// build_task_trace's _trace_timeline() (admin.py): audit events and tool
// invocations merged and time-sorted - the full "what happened, in order"
// record, richer than operator_history (policy decisions, approvals,
// classification are audit events with no operator_history entry of
// their own). `category` is a plain string, not a strict enum, matching
// the backend's own CATEGORY_BY_TYPE - it can grow independently without
// a frontend schema update; an unrecognized value just falls back to a
// neutral display (docs/archive/UI_UX_AUDIT.md Phase 14).
export const TimelineItemSchema = z.object({
  at: z.string().nullable(),
  kind: z.enum(["audit", "tool"]),
  category: z.string(),
  title: z.string().nullable(),
  summary: z.string().nullable(),
  actor: z.string().nullable(),
  details: z.record(z.string(), z.unknown()).nullable(),
  duration_ms: z.number().nullable(),
})
export type TimelineItem = z.infer<typeof TimelineItemSchema>

// One persisted LLM call (worker.py's _record_llm_call, docs/archive/UI_UX_AUDIT.md
// Phase 14d) - the receipts behind the Duration view's real, measured
// segments. Only present for tasks run after this shipped; older tasks
// simply have an empty array here, falling back to inferred gaps.
export const LLMCallSchema = z.object({
  id: z.string(),
  task_id: z.string(),
  source: z.string(),
  model: z.string().nullable(),
  step_index: z.number().nullable(),
  // The real parent-child link (docs/archive/UI_UX_AUDIT.md Phase 14e) - matches
  // the same step's operator_history entry and ToolCallRequest.parent_step_id.
  step_id: z.string().nullable(),
  messages: z.array(z.record(z.string(), z.unknown())),
  response_text: z.string().nullable(),
  prompt_tokens: z.number().nullable(),
  completion_tokens: z.number().nullable(),
  total_tokens: z.number().nullable(),
  latency_ms: z.number().nullable(),
  created_at: z.string(),
})
export type LLMCall = z.infer<typeof LLMCallSchema>

const TaskTraceSchema = z.object({
  task: TaskRecordSchema,
  context: z.record(z.string(), z.unknown()),
  operator_history: z.array(OperatorHistoryEntrySchema),
  timeline: z.array(TimelineItemSchema),
  tool_invocations: z.array(ToolInvocationSchema),
  evidence: z.object({
    files: z.array(EvidenceItemSchema),
    urls: z.array(EvidenceItemSchema),
    commands: z.array(EvidenceItemSchema),
  }),
  llm_calls: z.array(LLMCallSchema),
  approvals: z.array(ApprovalRequestSchema),
  artifacts: z.array(z.record(z.string(), z.unknown())),
  signals: z.array(z.record(z.string(), z.unknown())),
  coding_session_notifications: z.array(z.object({
    session_id: z.string(),
    channel: z.string(),
    status: z.string(),
    created_at: z.string(),
    observed_at: z.string().nullable(),
  })).optional(),
  audit: z.array(z.record(z.string(), z.unknown())),
})
export type TaskTrace = z.infer<typeof TaskTraceSchema>

export function getTaskTrace(taskId: string) {
  return apiFetch(`/api/tasks/${taskId}/trace`, TaskTraceSchema)
}

const ServiceContactedSchema = z.object({
  host: z.string().nullable(),
  tool_name: z.string().nullable(),
  at: z.string(),
})

const ToolUsageSummarySchema = z.object({
  tool_name: z.string(),
  calls: z.number().int(),
  succeeded: z.number().int(),
  failed: z.number().int(),
})

const ReceiptApprovalSchema = z.object({
  id: z.string(),
  capability: z.string(),
  risk_level: z.string(),
  status: z.string(),
  summary: z.string(),
})

// docs/ROADMAP.md "Proof": call-level counts (one entry per tool call this
// task issued) - distinct from ReceiptVerificationSchema below, which
// counts individual re-checked items (a single apply_manifest call can
// verify many files).
const ReceiptExecutionSchema = z.object({
  calls_attempted: z.number().int(),
  calls_succeeded: z.number().int(),
  calls_failed: z.number().int(),
})

// Aggregated across every ToolCallResult.verification this task's calls
// attached (schemas.py's ToolVerification) - mechanical re-checks of the
// machine, not the model's word that something worked.
const ReceiptVerificationSchema = z.object({
  checked: z.number().int(),
  verified: z.number().int(),
  missing: z.array(z.string()),
  // Succeeded calls whose tool had no verify() hook for that operation -
  // "absence of proof, not proof of absence" (schemas.py). Distinct from
  // `checked`/`verified`/`missing`, which only ever describe calls that
  // *did* get mechanically re-checked.
  not_checked: z.number().int(),
  unverified_tools: z.array(z.string()),
})

export const TaskReceiptSchema = z.object({
  task_id: z.string(),
  objective: z.string(),
  status: TaskStatusSchema,
  result_summary: z.string().nullable(),
  changes: z.object({
    files: z.array(EvidenceItemSchema),
    urls: z.array(EvidenceItemSchema),
    commands: z.array(EvidenceItemSchema),
  }),
  tools_used: z.array(ToolUsageSummarySchema),
  execution: ReceiptExecutionSchema,
  verification: ReceiptVerificationSchema,
  services_contacted: z.array(ServiceContactedSchema),
  data_left_machine: z.boolean(),
  llm_left_machine: z.boolean(),
  approvals: z.array(ReceiptApprovalSchema),
  artifacts: z.array(ArtifactSchema),
  token_usage: TokenUsageSchema.partial(),
  duration_seconds: z.number(),
  uncertainties: z.array(z.string()),
  // True while Undo is offered: a finished move that was recorded and not yet undone.
  can_undo: z.boolean().default(false),
  created_at: z.string(),
  updated_at: z.string(),
})
export type TaskReceipt = z.infer<typeof TaskReceiptSchema>

const UndoTaskResponseSchema = z.object({ message: z.string(), task: TaskRecordSchema })

// Puts a task's moved files back, the same as "undo that" on Telegram: a new
// task that asks for approval like the move did and never overwrites.
export function undoTask(taskId: string) {
  return apiFetch(`/api/tasks/${taskId}/undo`, UndoTaskResponseSchema, { method: "POST" })
}

export function getTaskReceipt(taskId: string) {
  return apiFetch(`/api/tasks/${taskId}/receipt`, TaskReceiptSchema)
}

const TaskSignalResponseSchema = z.object({
  signal: z.record(z.string(), z.unknown()),
  task: TaskRecordSchema,
})

export function sendTaskSignal(taskId: string, signal: "pause" | "resume" | "cancel") {
  return apiFetch(`/api/tasks/${taskId}/signals`, TaskSignalResponseSchema, {
    method: "POST",
    body: JSON.stringify({ signal }),
  })
}

const ReplayTaskResponseSchema = z.object({ task: TaskRecordSchema })

// Re-issues a completed task's own succeeded tool calls as a new task
// (docs/ROADMAP.md "reusable verified workflows") - not the objective run
// through the LLM again, a literal replay of the exact sequence that
// worked, through the identical approval/verification pipeline a live task
// uses. Authority never carries over: a step that needed approval the
// first time needs it again.
export function replayTask(taskId: string) {
  return apiFetch(`/api/tasks/${taskId}/replay`, ReplayTaskResponseSchema, {
    method: "POST",
  })
}

// A saved, named, parameterized replay plan (docs/ROADMAP.md "verified
// workflows") - a snapshot of one task's own successful tool calls, with
// specific literal values replaced by {{name}} placeholders. `plan` is
// intentionally untyped here: it's opaque to the frontend, which never
// constructs or edits it directly, only names values within it to
// parameterize at save time and fills them back in at run time.
export const TaskWorkflowSchema = z.object({
  id: z.string(),
  name: z.string(),
  source_task_id: z.string(),
  objective_template: z.string(),
  plan: z.array(z.unknown()),
  parameters: z.array(z.string()),
  created_at: z.string(),
})
export type TaskWorkflow = z.infer<typeof TaskWorkflowSchema>

const SaveWorkflowResponseSchema = z.object({ workflow: TaskWorkflowSchema })
const ListWorkflowsResponseSchema = z.object({ workflows: z.array(TaskWorkflowSchema) })
const GetWorkflowResponseSchema = z.object({ workflow: TaskWorkflowSchema })
const RunWorkflowResponseSchema = z.object({ task: TaskRecordSchema })

export function saveWorkflow(taskId: string, name: string, parameters: Record<string, string>) {
  return apiFetch(`/api/tasks/${taskId}/save_workflow`, SaveWorkflowResponseSchema, {
    method: "POST",
    body: JSON.stringify({ name, parameters }),
  })
}

export function listWorkflows() {
  return apiFetch("/api/workflows", ListWorkflowsResponseSchema)
}

export function getWorkflow(workflowId: string) {
  return apiFetch(`/api/workflows/${workflowId}`, GetWorkflowResponseSchema)
}

export function deleteWorkflow(workflowId: string) {
  return apiFetch(`/api/workflows/${workflowId}`, z.object({ status: z.string() }), {
    method: "DELETE",
  })
}

export function runWorkflow(workflowId: string, values: Record<string, string>) {
  return apiFetch(`/api/workflows/${workflowId}/run`, RunWorkflowResponseSchema, {
    method: "POST",
    body: JSON.stringify({ values }),
  })
}

const ScheduledWorkflowResponseSchema = z.object({
  schedule: z.object({ id: z.string(), cadence: z.string(), next_run_at: z.string() }),
})

const ScheduleSchema = z.object({
  id: z.string(), objective: z.string(), cadence: z.string(), timezone: z.string(),
  status: z.enum(["enabled", "paused", "deleted"]), next_run_at: z.string(),
  last_task_id: z.string().nullable(), metadata: z.object({
    folder_trigger: z.object({
      folder: z.string(), file_parameter: z.string(), suffixes: z.array(z.string()), settle_seconds: z.number(),
    }).optional(),
    watch_error: z.string().nullable().optional(),
  }).catchall(z.unknown()),
})

export function listSchedules() {
  return apiFetch("/api/schedules", z.object({ enabled: z.boolean(), schedules: z.array(ScheduleSchema) }))
}

export function updateScheduleStatus(scheduleId: string, status: "enabled" | "paused" | "deleted") {
  return apiFetch(`/api/schedules/${scheduleId}`, z.object({ schedule: ScheduleSchema }), {
    method: "PATCH", body: JSON.stringify({ status }),
  })
}

export function scheduleWorkflow(
  workflowId: string,
  input: { values: Record<string, string>; cadence: string; timezone?: string; projectId?: string },
) {
  return apiFetch(`/api/workflows/${workflowId}/schedule`, ScheduledWorkflowResponseSchema, {
    method: "POST",
    body: JSON.stringify({
      values: input.values,
      cadence: input.cadence,
      timezone: input.timezone ?? "America/Chicago",
      project_id: input.projectId,
    }),
  })
}

export function watchWorkflow(workflowId: string, input: {
  values: Record<string, string>; folder: string; fileParameter: string; suffixes: string[];
  settleSeconds: number; projectId?: string;
}) {
  return apiFetch(`/api/workflows/${workflowId}/watch`, z.object({ schedule: ScheduleSchema }), {
    method: "POST", body: JSON.stringify({
      values: input.values, folder: input.folder, file_parameter: input.fileParameter,
      suffixes: input.suffixes, settle_seconds: input.settleSeconds, project_id: input.projectId,
    }),
  })
}

export const ProjectSchema = z.object({
  id: z.string(),
  name: z.string(),
  instructions: z.string(),
  root_paths: z.array(z.string()),
  criteria: z.array(z.string()),
  created_at: z.string(),
  updated_at: z.string(),
})
export type Project = z.infer<typeof ProjectSchema>
export type ProjectInput = Pick<Project, "name" | "instructions" | "root_paths" | "criteria">

const ProjectsResponseSchema = z.object({ projects: z.array(ProjectSchema) })
const ProjectResponseSchema = z.object({ project: ProjectSchema })

export function listProjects() {
  return apiFetch("/api/projects", ProjectsResponseSchema)
}

export function createProject(input: ProjectInput) {
  return apiFetch("/api/projects", ProjectResponseSchema, { method: "POST", body: JSON.stringify(input) })
}

export function updateProject(projectId: string, input: ProjectInput) {
  return apiFetch(`/api/projects/${projectId}`, ProjectResponseSchema, { method: "PUT", body: JSON.stringify(input) })
}

export function deleteProject(projectId: string) {
  return apiFetch(`/api/projects/${projectId}`, z.object({ status: z.string() }), { method: "DELETE" })
}

function tokenUsageOf(task: TaskRecord): TokenUsage | null {
  const parsed = TokenUsageSchema.safeParse(task.metadata.token_usage)
  return parsed.success ? parsed.data : null
}

export { tokenUsageOf }

// ---- Access (docs/archive/UI_REWRITE_PLAN.md §13) ---------------------------------

export const CapabilityAccessModeSchema = z.enum([
  "off", "read_only", "write_access", "full_access",
])
export type CapabilityAccessMode = z.infer<typeof CapabilityAccessModeSchema>

const AccessModeOptionSchema = z.object({ value: z.string(), label: z.string() })

const CapabilityAccessSummarySchema = z.object({
  name: z.string(),
  label: z.string().nullable(),
  mode: CapabilityAccessModeSchema,
  capabilities: z.array(z.string()),
  options: z.array(AccessModeOptionSchema),
  requires_approval: z.boolean(),
})
export type CapabilityAccessSummary = z.infer<typeof CapabilityAccessSummarySchema>

// The raw per-capability policy (config.py's CapabilityPolicy) - Level 2/
// Advanced-only, read-only display (docs/archive/UI_REWRITE_PLAN.md §13's "risk
// ceilings, scopes, allow/deny patterns"). There is no write endpoint for
// these individual fields, only the coarse access-mode groups below, so
// this client only ever reads them - see the Phase 4 notes in
// docs/archive/UI_REWRITE_PLAN.md for why editing them was left out of this pass.
const CapabilityPolicySchema = z.object({
  enabled: z.boolean(),
  scopes: z.array(z.string()),
  requires_approval: z.boolean(),
  max_risk_level: RiskLevelSchema,
  allow_patterns: z.array(z.string()),
  deny_patterns: z.array(z.string()),
})
export type CapabilityPolicy = z.infer<typeof CapabilityPolicySchema>

const EffectiveConfigResponseSchema = z.object({
  config: z.object({
    capabilities: z.record(z.string(), CapabilityPolicySchema),
  }).passthrough(),
  access_modes: z.record(z.string(), CapabilityAccessSummarySchema),
  warnings: z.array(z.string()),
})
export type EffectiveConfig = z.infer<typeof EffectiveConfigResponseSchema>

export function getEffectiveConfig() {
  return apiFetch("/api/config/effective", EffectiveConfigResponseSchema)
}

const AccessModesUpdateResponseSchema = z.object({
  config_file: z.string(),
  access_modes: z.record(z.string(), CapabilityAccessSummarySchema),
})

export function updateAccessModes(modes: Record<string, CapabilityAccessMode>) {
  return apiFetch("/api/config/access-modes", AccessModesUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify({ modes }),
  })
}

// ---- Secret vault -----------------------------------------------------

const SecretsListResponseSchema = z.object({
  available: z.boolean(),
  key_env: z.string(),
  services: z.record(z.string(), z.array(z.string())),
})
export type SecretsList = z.infer<typeof SecretsListResponseSchema>

export function listSecrets() {
  return apiFetch("/api/secrets", SecretsListResponseSchema)
}

const SecretSetResponseSchema = z.object({ service: z.string(), key: z.string(), set: z.boolean() })

export function setSecret(service: string, key: string, value: string) {
  return apiFetch("/api/secrets", SecretSetResponseSchema, {
    method: "POST",
    body: JSON.stringify({ service, key, value }),
  })
}

const SecretDeleteResponseSchema = z.object({ service: z.string(), key: z.string(), deleted: z.boolean() })

export function deleteSecret(service: string, key: string) {
  return apiFetch(`/api/secrets/${encodeURIComponent(service)}/${encodeURIComponent(key)}`, SecretDeleteResponseSchema, {
    method: "DELETE",
  })
}

// A login YBM made for a website (backend accounts.py). The password is only returned when the person presses the button.
const AccountRevealResponseSchema = z.object({
  host: z.string(),
  username: z.string(),
  password: z.string(),
  created_at: z.string().nullable().optional(),
})
export type AccountLogin = z.infer<typeof AccountRevealResponseSchema>

export function revealAccount(host: string) {
  return apiFetch("/api/accounts/reveal", AccountRevealResponseSchema, {
    method: "POST",
    body: JSON.stringify({ host }),
  })
}

const SecretVaultInitResponseSchema = z.object({ key_env: z.string(), generated: z.boolean() })

export function initSecretVault() {
  return apiFetch("/api/secrets/init", SecretVaultInitResponseSchema, { method: "POST" })
}

// ---- Settings (docs/archive/UI_REWRITE_PLAN.md §14) -------------------------------
//
// Reuses /api/summary (already fetched for the health indicator) rather
// than adding a dedicated settings endpoint - the shape it returns already
// carries everything this page reads. The schema below only types the
// fields this client actually consumes; everything else stays under a
// .passthrough() at each level, same convention as SummarySchema above.

const LLMProfileConfigSchema = z.object({
  provider: z.string(),
  model: z.string(),
  base_url: z.string().nullable(),
  api_key_env: z.string().nullable(),
  api_key: z.string().nullable(),
  api_key_present: z.boolean(),
  timeout_seconds: z.number().int(),
  max_tokens: z.number().int(),
  temperature: z.number(),
})

const TelegramConfigSchema = z.object({
  enabled: z.boolean(),
  token_env: z.string(),
  token: z.string().nullable(),
  token_present: z.boolean(),
  allowed_user_ids: z.array(z.number().int()),
  allowed_chat_ids: z.array(z.number().int()),
  allowed_user_count: z.number().int(),
  allowed_chat_count: z.number().int(),
  polling: z.boolean(),
})

const VSCodeConfigSchema = z.object({
  enabled: z.boolean(),
  bridge_host: z.string(),
  bridge_port: z.number().int(),
  auth_token_env: z.string(),
})

const WorkspaceConfigSchema = z.object({
  enabled: z.boolean(),
  root_dir: z.string(),
  web_host: z.string(),
  web_port_start: z.number().int(),
  open_browser: z.boolean(),
})

const ComputerUseConfigSchema = z.object({
  enabled: z.boolean(),
  max_steps: z.number().int(),
  step_delay_seconds: z.number(),
  screenshot_dir: z.string(),
  allowed_apps: z.array(z.string()),
  allowed_roots: z.array(z.string()),
  require_session_approval: z.boolean(),
  max_ui_elements: z.number().int(),
})

// config.mcp.servers[*].env is deliberately absent server-side (config.py's
// safe_summary strips values, keeping only env_keys) - see the backend
// fix in this same phase for why (MCP servers routinely carry secrets in env).
const MCPServerConfigSchema = z.object({
  enabled: z.boolean(),
  command: z.string(),
  args: z.array(z.string()),
  cwd: z.string().nullable(),
  timeout_seconds: z.number().int(),
  capability: z.string(),
  risk_level: RiskLevelSchema,
  disabled_tools: z.array(z.string()),
  max_output_chars: z.number().int(),
  env_keys: z.array(z.string()),
})

const MCPConfigSchema = z.object({
  enabled: z.boolean(),
  cache_ttl_seconds: z.number().int(),
  catalog_path: z.string(),
  servers: z.record(z.string(), MCPServerConfigSchema),
})
export type MCPServerConfig = z.infer<typeof MCPServerConfigSchema>

export type MCPServerInput = {
  name: string
  enabled: boolean
  command: string
  args: string[]
  env: Record<string, string>
  cwd: string | null
  timeout_seconds: number
  capability: string
  risk_level: string
  disabled_tools: string[]
}

const MCPConfigUpdateResponseSchema = z.object({
  config_file: z.string(),
  mcp: MCPConfigSchema,
})

// docs/ROADMAP.md "integration control plane" - add/edit/test/remove an MCP
// server directly, rather than editing config.yaml by hand. Never sends env
// *values* back (env is write-only from this client's point of view; the
// server always answers with env_keys instead, mirroring the read side).
export function upsertMCPServer(input: MCPServerInput) {
  return apiFetch("/api/config/mcp/servers", MCPConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export function deleteMCPServer(name: string) {
  return apiFetch(`/api/config/mcp/servers/${encodeURIComponent(name)}`, MCPConfigUpdateResponseSchema, {
    method: "DELETE",
  })
}

const MCPServerTestResponseSchema = z.object({
  healthy: z.boolean(),
  error: z.string().nullable(),
  tool_count: z.number().int(),
  tools: z.array(z.string()),
})

// A real stdio MCP handshake against one server - never invoke from an
// automated check, only from an explicit "Test connection" click.
export function testMCPServer(name: string) {
  return apiFetch(`/api/config/mcp/servers/${encodeURIComponent(name)}/test`, MCPServerTestResponseSchema, {
    method: "POST",
  })
}

// ---- Adapter Factory review (docs/ROADMAP.md "integration control plane") -

const AdapterReviewSchema = z.object({
  adapter_dir: z.string(),
  manifest: z.record(z.string(), z.unknown()),
  files: z.record(z.string(), z.string()),
  test: z.object({
    passed: z.boolean(),
    summary: z.string(),
    stdout: z.string(),
    stderr: z.string(),
  }),
})
export type AdapterReview = z.infer<typeof AdapterReviewSchema>

// "I generated a connector. Here is exactly what it will access. Tests
// pass. Install it?" - the actual generated source and sandbox test result
// for a pending adapter.factory promote_after_approval approval, whose own
// tool_input carries only adapter_dir and approved=true.
export function reviewAdapter(adapterDir: string) {
  return apiFetch(`/api/adapters/review?adapter_dir=${encodeURIComponent(adapterDir)}`, AdapterReviewSchema)
}

// ---- Reliability dashboard (docs/ROADMAP.md) ------------------------------

const ToolReliabilityStatSchema = z.object({
  tool_name: z.string(),
  calls: z.number().int(),
  succeeded: z.number().int(),
  failed: z.number().int(),
  not_checked: z.number().int(),
  failure_rate_pct: z.number(),
})

const ModelUsageStatSchema = z.object({
  model: z.string(),
  tasks: z.number().int(),
  completed: z.number().int(),
  total_tokens: z.number().int(),
})

const TaskTypeStatSchema = z.object({
  task_type: z.string(),
  tasks: z.number().int(),
  completed: z.number().int(),
  failed: z.number().int(),
})

const ReliabilityDashboardSchema = z.object({
  window_days: z.number().int(),
  tasks_attempted: z.number().int(),
  completed: z.number().int(),
  completed_pct: z.number(),
  verified_completed: z.number().int(),
  verified_completed_pct: z.number(),
  // Of `completed`, how many had *any* mechanical check run at all - the
  // denominator verified_completed_pct doesn't show. Distinguishes "we
  // checked and it was wrong" from "nothing here is checkable yet".
  checked_completed: z.number().int(),
  checked_completed_pct: z.number(),
  verification_coverage_pct: z.number(),
  failed: z.number().int(),
  failed_pct: z.number(),
  blocked: z.number().int(),
  cancelled: z.number().int(),
  tasks_with_retries: z.number().int(),
  mean_retries: z.number(),
  fallback_tasks: z.number().int(),
  total_tokens: z.number().int(),
  avg_task_duration_seconds: z.number().nullable(),
  tool_call_failure_rate_pct: z.number(),
  most_unreliable_tool: z.string().nullable(),
  tools: z.array(ToolReliabilityStatSchema),
  by_model: z.array(ModelUsageStatSchema),
  by_task_type: z.array(TaskTypeStatSchema),
})
export type ReliabilityDashboard = z.infer<typeof ReliabilityDashboardSchema>

export function getReliabilityDashboard(windowDays: number) {
  return apiFetch(`/api/dashboard?window_days=${windowDays}`, ReliabilityDashboardSchema)
}

// This machine's actual exposure (docs/ROADMAP.md "Finish the Proof") -
// every field here is read from configuration or a recorded audit/
// invocation row, never a live network or Docker probe.
const SecurityReviewSchema = z.object({
  window_days: z.number().int(),
  network: z.object({
    host: z.string(),
    port: z.number().int(),
    reachable_beyond_this_machine: z.boolean(),
    admin_enabled: z.boolean(),
    admin_token_set: z.boolean(),
  }),
  active_grants: z.array(
    z.object({
      id: z.string(),
      task_id: z.string(),
      tool_name: z.string(),
      capability: z.string(),
      scope: z.string().nullable(),
      expires_at: z.string(),
      operations_used: z.number().int(),
      max_operations: z.number().int().nullable(),
    }),
  ),
  capability_access: z.object({
    enabled: z.number().int(),
    no_approval_required: z.array(z.string()),
  }),
  mcp_servers: z.array(
    z.object({ name: z.string(), enabled: z.boolean(), command: z.string(), risk_level: z.string() }),
  ),
  external_hosts_contacted: z.array(z.string()),
  code_execution: z.object({ sandboxed_runs: z.number().int(), unsandboxed_runs: z.number().int() }),
})
export type SecurityReview = z.infer<typeof SecurityReviewSchema>

export function getSecurityReview(windowDays: number) {
  return apiFetch(`/api/security-review?window_days=${windowDays}`, SecurityReviewSchema)
}

const ServiceItemSchema = z.object({
  name: z.string(),
  expected: z.boolean(),
  ok: z.boolean(),
  status: z.string(),
  updated_at: z.string().nullable(),
  age_seconds: z.number().nullable(),
  supervisor_pid: z.number().nullable(),
  child_pid: z.number().nullable(),
  restart_count: z.number().nullable(),
  last_exit_code: z.number().nullable(),
  message: z.string().nullable(),
})

const DatabaseSummarySchema = z.object({
  database_url: z.string(),
  path: z.string(),
  table_counts: z.record(z.string(), z.number().int()),
  last_task_at: z.string().nullable(),
  last_audit_at: z.string().nullable(),
})

/** Messages the bot refused. Always recorded with the sender's id and an
 * exact reason; surfacing it is what turns "the bot ignores me" into a
 * fixable statement. */
const TelegramDenialsSchema = z.object({
  count: z.number().int(),
  latest: z.object({
    at: z.string(),
    reason: z.string(),
    explanation: z.string(),
    user_id: z.number().int().nullable(),
    chat_id: z.number().int().nullable(),
  }).nullable(),
  user_ids: z.array(z.number().int()),
})
export type TelegramDenials = z.infer<typeof TelegramDenialsSchema>

const ToolItemSchema = z.object({
  name: z.string(),
  group: z.string(),
  capability: z.string(),
  enabled: z.boolean(),
  lifecycle: z.string(),
  operations: z.array(z.string()),
  default_operation: z.string().nullable(),
  risk_level: RiskLevelSchema,
  input_schema: z.string().nullable(),
  output_schema: z.string().nullable(),
}).passthrough()
export type ToolItem = z.infer<typeof ToolItemSchema>

const SettingsSummarySchema = z.object({
  tool_registry: z.object({
    total: z.number().int(),
    enabled: z.number().int(),
    tools: z.array(ToolItemSchema),
  }),
  config: z.object({
    identity: z.object({ instance_name: z.string(), owner_label: z.string() }).passthrough(),
    channels: z.object({ telegram: TelegramConfigSchema }).passthrough(),
    llm: z.object({
      default_profile: z.string(),
      major_profile: z.string().nullable(),
      fallback_profile: z.string().nullable(),
      fallback_chain: z.array(z.string()),
      concierge_profile: z.string().nullable(),
      operator_profile: z.string().nullable(),
      auditor_profile: z.string().nullable(),
      profiles: z.record(z.string(), LLMProfileConfigSchema),
    }),
    adapters: z.object({
      vscode: VSCodeConfigSchema,
      workspace: WorkspaceConfigSchema,
      computer_use: ComputerUseConfigSchema,
    }).passthrough(),
    mcp: MCPConfigSchema,
  }).passthrough(),
  warnings: z.array(z.string()),
  vscode: VSCodeStatusSchema,
  database: DatabaseSummarySchema,
  services: z.object({
    ready: z.boolean(),
    stale_after_seconds: z.number(),
    items: z.array(ServiceItemSchema),
  }),
  admin: z.object({
    enabled: z.boolean(),
    token_required: z.boolean(),
    config_file: z.string(),
  }),
  integrations: z.object({
    telegram: z.object({
      enabled: z.boolean(),
      token_present: z.boolean(),
      allowed_user_count: z.number().int(),
      allowed_chat_count: z.number().int(),
      recent_denials: TelegramDenialsSchema.optional(),
    }).passthrough(),
    llm: z.object({
      default_profile: z.string(),
      profile_count: z.number().int(),
      default_profile_configured: z.boolean(),
    }),
  }),
}).passthrough()
export type SettingsSummary = z.infer<typeof SettingsSummarySchema>
export type LLMProfileConfig = z.infer<typeof LLMProfileConfigSchema>

export function getSettingsSummary() {
  return apiFetch("/api/summary?task_limit=1", SettingsSummarySchema)
}

const DoctorCheckSchema = z.object({
  name: z.string(),
  status: z.enum(["ok", "warn", "fail"]),
  detail: z.string(),
})
export type DoctorCheck = z.infer<typeof DoctorCheckSchema>

const DoctorResponseSchema = z.object({ checks: z.array(DoctorCheckSchema), ok: z.boolean() })

/** Runs the same checks `ybm doctor` runs (docs/archive/UI_UX_AUDIT.md Phase 9) -
 * takes a couple of seconds, so this is operator-triggered, never polled. */
export function runDoctor() {
  return apiFetch("/api/doctor", DoctorResponseSchema)
}

const ServiceLogResponseSchema = z.object({
  service: z.string(),
  log_path: z.string().nullable(),
  lines: z.array(z.string()),
})

export function getServiceLog(service: string, lines = 200) {
  return apiFetch(`/api/logs/${encodeURIComponent(service)}?lines=${lines}`, ServiceLogResponseSchema)
}

// ---- Settings mutations -------------------------------------------------

export type LLMConfigInput = {
  profile_name: string
  default_profile: string
  provider: string
  model: string
  base_url: string | null
  api_key_env: string | null
  timeout_seconds: number
  max_tokens: number
  temperature: number
  api_key_value: string | null
}

const VoiceConfigSchema = z.object({
  enabled: z.boolean(),
  provider: z.string(),
  model: z.string(),
  installed: z.boolean(),
  available: z.boolean(),
  install_hint: z.string(),
})
export type VoiceConfig = z.infer<typeof VoiceConfigSchema>

export function fetchVoiceConfig() {
  return apiFetch("/api/config/voice", VoiceConfigSchema)
}

export function updateVoiceConfig(enabled: boolean) {
  return apiFetch("/api/config/voice", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify({ enabled }),
  })
}

/** Which classifier routes incoming messages: the LLM, a local decision model, or both (llm/decision.py). */
export const DecisionModeSchema = z.enum(["off", "shadow", "cascade", "decision"])
export type DecisionMode = z.infer<typeof DecisionModeSchema>

export const DecisionConfigSchema = z.object({
  decision: z
    .object({
      mode: DecisionModeSchema,
      base_url: z.string(),
      profile: z.string().nullable(),
      min_confidence: z.number(),
      cascade_routes: z.array(z.string()),
    })
    .passthrough(),
  routes: z.record(z.string(), z.string()),
  concierge_only_routes: z.array(z.string()),
  stats: z.object({
    messages: z.number(),
    decided_alone: z.number(),
    unanswered: z.number(),
    compared: z.number(),
    agreed: z.number(),
    agreement: z.number().nullable(),
    median_ms: z.number().nullable(),
    recent_disagreements: z.array(
      z.object({
        text: z.string(),
        decision_route: z.string().nullable(),
        decision_confidence: z.number().nullable(),
        llm_route: z.string().nullable(),
      }),
    ),
  }),
})
export type DecisionSettings = z.infer<typeof DecisionConfigSchema>

export function fetchDecisionConfig() {
  return apiFetch("/api/config/decision", DecisionConfigSchema)
}

export function updateDecisionConfig(input: { mode: DecisionMode; profile: string | null; min_confidence: number }) {
  return apiFetch("/api/config/decision", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export function fetchInitiativeConfig() {
  return apiFetch("/api/config/initiative", z.object({ level: z.number().int().min(1).max(3) }))
}

export function updateInitiativeConfig(level: number) {
  return apiFetch("/api/config/initiative", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify({ level }),
  })
}

const RouteAnswerSchema = z.object({ route: z.string(), confidence: z.number(), latency_ms: z.number() })
const RouteErrorSchema = z.object({ error: z.string() })

export const DecisionTestSchema = z.object({
  text: z.string(),
  mode: DecisionModeSchema,
  decision: z.union([RouteAnswerSchema.extend({ decides_alone: z.boolean() }), RouteErrorSchema]),
  llm: z.union([RouteAnswerSchema, RouteErrorSchema]).optional(),
})
export type DecisionTest = z.infer<typeof DecisionTestSchema>

export function testDecision(text: string, includeLlm: boolean) {
  return apiFetch("/api/config/decision/test", DecisionTestSchema, {
    method: "POST",
    body: JSON.stringify({ text, include_llm: includeLlm }),
  })
}

/** The channel catalog. Adding a way to reach YBM is a backend table row. */
const ChannelSchema = z.object({
  key: z.string(),
  label: z.string(),
  status: z.enum(["ready", "manual", "planned"]),
  blurb: z.string(),
  note: z.string(),
  guided: z.boolean(),
  zero_setup: z.boolean(),
  connected: z.boolean(),
})
export type ChannelSpec = z.infer<typeof ChannelSchema>

export function fetchChannels() {
  return apiFetch("/api/channels", z.object({ channels: z.array(ChannelSchema) }))
}

/** The provider catalog. Adding a provider is a backend table row, not a UI change. */
const LLMProviderSchema = z.object({
  key: z.string(),
  label: z.string(),
  kind: z.string(),
  base_url: z.string().nullable(),
  api_key_env: z.string().nullable(),
  default_model: z.string(),
  needs_key: z.boolean(),
  local: z.boolean(),
  lists_models: z.boolean(),
  keys_url: z.string().nullable(),
  notes: z.string(),
  example_models: z.array(z.string()),
})
export type LLMProviderSpec = z.infer<typeof LLMProviderSchema>

export function fetchLLMProviders() {
  return apiFetch("/api/llm/providers", z.object({ providers: z.array(LLMProviderSchema) }))
}

const LLMVerifySchema = z.object({
  ok: z.boolean(),
  provider: z.string(),
  label: z.string(),
  models: z.array(z.object({ id: z.string(), label: z.string() })),
  default_model: z.string(),
  listed: z.boolean(),
})
export type LLMVerifyResult = z.infer<typeof LLMVerifySchema>

/**
 * Proves a key works and returns what it can reach. Same reason the Telegram
 * step verifies its token: a silently accepted secret fails much later,
 * somewhere the user will not connect back to this screen.
 */
export function verifyLLMProvider(input: {
  provider: string
  api_key?: string | null
  base_url?: string | null
}) {
  return apiFetch("/api/setup/llm/verify", LLMVerifySchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

const LLMTestSchema = z.object({
  ok: z.boolean(),
  model: z.string(),
  reply: z.string(),
  latency_ms: z.number(),
})
export type LLMTestResult = z.infer<typeof LLMTestSchema>

/**
 * One real completion, before anything is saved. Listing models proves the key
 * is valid; only a round trip proves the chosen model answers and the response
 * parses. Costs a token or two of the user's own quota, on an explicit click.
 */
export function testLLMModel(input: {
  provider: string
  model: string
  api_key?: string | null
  base_url?: string | null
}) {
  return apiFetch("/api/setup/llm/test", LLMTestSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

const ConfigUpdateResponseSchema = z.object({ config_file: z.string() }).passthrough()

export function updateLLMConfig(input: LLMConfigInput) {
  return apiFetch("/api/config/llm", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export type LLMRolesInput = {
  concierge_profile: string | null
  operator_profile: string | null
  auditor_profile: string | null
  fallback_chain: string[]
}

// Assigns an already-configured profile to Concierge/Operator/Auditor and/or
// sets the ordered fallback chain (docs/ROADMAP.md "per-role models") -
// separate from updateLLMConfig, which creates/edits one profile's own
// connection details rather than pointing existing profiles at roles.
export function updateLLMRoles(input: LLMRolesInput) {
  return apiFetch("/api/config/llm/roles", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

const LLMTestResponseSchema = z.object({ profile: z.string(), output_preview: z.string() })

// Makes a real LLM call - never invoke from an automated check, only from
// an explicit user click on the "Test connection" button.
export function testLLM() {
  return apiFetch("/api/llm/test", LLMTestResponseSchema, { method: "POST" })
}

export type TelegramConfigInput = Partial<{
  enabled: boolean
  token_env: string
  allowed_user_ids: number[]
  allowed_chat_ids: number[]
  polling: boolean
  bot_token: string | null
}>

export function updateTelegramConfig(input: TelegramConfigInput) {
  return apiFetch("/api/config/telegram", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

const TelegramTestResponseSchema = z.object({
  ok: z.boolean(),
  bot_id: z.number().int().nullable(),
  bot_username: z.string().nullable(),
  bot_name: z.string().nullable(),
})
export type TelegramTestResult = z.infer<typeof TelegramTestResponseSchema>

/** Verifies a token with Telegram before it is saved anywhere, and reports
 * the handle it belongs to. Pass null to test the already-saved token. */
export function testTelegram(botToken: string | null) {
  return apiFetch("/api/config/telegram/test", TelegramTestResponseSchema, {
    method: "POST",
    body: JSON.stringify({ bot_token: botToken }),
  })
}

/** Setup-time only: the token may not be saved to .env yet, so it is passed in. */
const TelegramVerifySchema = z.object({
  ok: z.boolean(),
  username: z.string().nullable(),
  display_name: z.string().nullable(),
  link: z.string().nullable(),
})
export type TelegramVerifyResult = z.infer<typeof TelegramVerifySchema>

export function verifyTelegramToken(botToken: string | null) {
  return apiFetch("/api/setup/telegram/verify", TelegramVerifySchema, {
    method: "POST",
    body: JSON.stringify({ bot_token: botToken }),
  })
}

const TelegramOperatorSchema = z.object({
  user_id: z.number().int(),
  chat_id: z.number().int().nullable().optional(),
  username: z.string().nullable().optional(),
  display_name: z.string().nullable().optional(),
  was_allowed: z.boolean(),
  last_seen: z.string().optional(),
  source: z.string(),
})
export type TelegramOperator = z.infer<typeof TelegramOperatorSchema>

const TelegramDetectResponseSchema = z.object({
  candidates: z.array(TelegramOperatorSchema),
})

/** Finds who has messaged the bot, so the allowlist can be filled by picking
 * a person instead of typing a number Telegram never shows the user. */
export function detectTelegramOperator(botToken: string | null) {
  return apiFetch("/api/config/telegram/detect-operator", TelegramDetectResponseSchema, {
    method: "POST",
    body: JSON.stringify({ bot_token: botToken }),
  })
}

const TelegramFirstMessageSchema = z.object({
  found: z.boolean(),
  user_id: z.number().optional(),
  chat_id: z.number().optional(),
  username: z.string().nullable().optional(),
  first_name: z.string().nullable().optional(),
})
export type TelegramFirstMessage = z.infer<typeof TelegramFirstMessageSchema>

/**
 * Learns the operator's Telegram id from a message they send. The allowlist is
 * what makes the bot answer at all, and asking anyone to find their own numeric
 * id is the worst way to fill it.
 */
export function awaitFirstTelegramMessage(botToken: string | null, waitSeconds = 45) {
  return apiFetch("/api/setup/telegram/await-first-message", TelegramFirstMessageSchema, {
    method: "POST",
    body: JSON.stringify({ bot_token: botToken, wait_seconds: waitSeconds }),
  })
}

export type VSCodeConfigInput = Partial<{
  enabled: boolean
  bridge_host: string
  bridge_port: number
  auth_token_env: string
  bridge_token: string | null
}>

export function updateVSCodeConfig(input: VSCodeConfigInput) {
  return apiFetch("/api/config/vscode", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export type WorkspaceConfigInput = Partial<{
  enabled: boolean
  root_dir: string
  web_host: string
  web_port_start: number
  open_browser: boolean
}>

export function updateWorkspaceConfig(input: WorkspaceConfigInput) {
  return apiFetch("/api/config/workspace", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export type ComputerUseConfigInput = Partial<{
  enabled: boolean
  max_steps: number
  step_delay_seconds: number
  screenshot_dir: string
  allowed_apps: string[]
  allowed_roots: string[]
  require_session_approval: boolean
  max_ui_elements: number
}>

export function updateComputerUseConfig(input: ComputerUseConfigInput) {
  return apiFetch("/api/config/computer-use", ConfigUpdateResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

// ---- Audit (docs/archive/UI_REWRITE_PLAN.md §14 Level 2) --------------------------

const AuditEventTypeSchema = z.enum([
  "message_received", "message_sent", "config_updated", "telegram_access_decision",
  "channel_access_decision", "message_classified", "task_spawn_failed", "task_created",
  "task_state_changed", "plan_created", "policy_decision", "approval_requested",
  "approval_decided", "tool_requested", "tool_completed", "artifact_created",
  "memory_updated", "egress_contacted", "error", "task_cancelled",
])

// Mirrors storage/audit_view.py's CATEGORY_BY_TYPE value set - a small,
// derived grouping (event type -> coarser category), not a schema of its own.
// "raw_message"/"channel_access" (not "raw_telegram"/only "telegram_access")
// since docs/archive/UI_UX_AUDIT.md Phase 16 - WhatsApp emits the same event types.
export const AUDIT_CATEGORIES = [
  "raw_message", "telegram_access", "channel_access", "classification", "failed_classification",
  "spawned_task", "policy", "config", "tool", "approval", "task_state", "artifact",
  "memory", "egress", "error", "system",
] as const

const FormattedAuditEventSchema = z.object({
  id: z.string(),
  type: AuditEventTypeSchema,
  category: z.string(),
  formatted_time: z.string(),
  actor: z.string(),
  task_id: z.string().nullable(),
  title: z.string(),
  summary: z.string(),
  decision: z.string().nullable(),
  reason: z.string().nullable(),
  task_type: z.string().nullable(),
  source: z.string().nullable(),
  details: z.record(z.string(), z.unknown()),
})
export type FormattedAuditEvent = z.infer<typeof FormattedAuditEventSchema>

const AuditListResponseSchema = z.object({ events: z.array(FormattedAuditEventSchema) })

export function listAudit(params: { category?: string; q?: string; limit?: number }) {
  const search = new URLSearchParams()
  if (params.category) search.set("category", params.category)
  if (params.q) search.set("q", params.q)
  search.set("limit", String(params.limit ?? 50))
  return apiFetch(`/api/audit?${search.toString()}`, AuditListResponseSchema)
}

const AuditClearResponseSchema = z.object({ deleted_audit_events: z.number().int() })

export function clearAudit() {
  return apiFetch("/api/audit", AuditClearResponseSchema, { method: "DELETE" })
}

// ---- Memory (docs/archive/UI_UX_AUDIT.md Phase 4) ------------------------------

export const MemorySourceSchema = z.enum(["user_stated", "task_derived", "operator_admin"])
export type MemorySource = z.infer<typeof MemorySourceSchema>

export const MemoryFactSchema = z.object({
  id: z.string(),
  category: z.string(),
  content: z.string(),
  source: MemorySourceSchema,
  confidence: z.number(),
  task_id: z.string().nullable(),
  supersedes_id: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
})
export type MemoryFact = z.infer<typeof MemoryFactSchema>

const MemoryListResponseSchema = z.object({ facts: z.array(MemoryFactSchema) })

export function listMemoryFacts(params: { q?: string; category?: string } = {}) {
  const search = new URLSearchParams()
  if (params.q) search.set("q", params.q)
  if (params.category) search.set("category", params.category)
  const query = search.toString()
  return apiFetch(`/api/memory${query ? `?${query}` : ""}`, MemoryListResponseSchema)
}

const MemoryFactResponseSchema = z.object({ fact: MemoryFactSchema })

export function createMemoryFact(category: string, content: string) {
  return apiFetch("/api/memory", MemoryFactResponseSchema, {
    method: "POST",
    body: JSON.stringify({ category, content }),
  })
}

export function updateMemoryFact(factId: string, category: string, content: string) {
  return apiFetch(`/api/memory/${encodeURIComponent(factId)}`, MemoryFactResponseSchema, {
    method: "PATCH",
    body: JSON.stringify({ category, content }),
  })
}

const MemoryDeleteResponseSchema = z.object({ fact_id: z.string(), deleted: z.boolean() })

export function deleteMemoryFact(factId: string) {
  return apiFetch(`/api/memory/${encodeURIComponent(factId)}`, MemoryDeleteResponseSchema, {
    method: "DELETE",
  })
}

// ---- Skills (docs/archive/UI_UX_AUDIT.md Phase 5) -------------------------------

export const SkillSchema = z.object({
  name: z.string(),
  description: z.string(),
  version: z.string(),
  tools: z.array(z.string()),
  tools_declared: z.boolean(),
  body: z.string(),
  path: z.string(),
  content_hash: z.string(),
  size_bytes: z.number(),
  modified_at: z.number().nullable(),
})
export type Skill = z.infer<typeof SkillSchema>

const SkillsListResponseSchema = z.object({ root_dir: z.string(), skills: z.array(SkillSchema) })

export function listSkills() {
  return apiFetch("/api/skills", SkillsListResponseSchema)
}

const SkillsCatalogResponseSchema = z.object({ skills: z.array(SkillSchema) })

/** The bundled skills/starter/ catalog (docs/archive/UI_UX_AUDIT.md Phase 11) -
 * read-only browsing, distinct from listSkills() above (what's actually
 * installed). Installing a catalog entry reuses installSkill() with its
 * own fields - one install code path, not a separate one for the catalog. */
export function listSkillsCatalog() {
  return apiFetch("/api/skills/catalog", SkillsCatalogResponseSchema)
}

const SkillInstallResponseSchema = z.object({ skill: SkillSchema })

export type SkillInstallInput = { name: string; description: string; body: string; version?: string; tools?: string[] }

export function installSkill(input: SkillInstallInput) {
  return apiFetch("/api/skills", SkillInstallResponseSchema, {
    method: "POST",
    body: JSON.stringify(input),
  })
}

const SkillUninstallResponseSchema = z.object({ name: z.string(), deleted: z.boolean() })

export function uninstallSkill(name: string) {
  return apiFetch(`/api/skills/${encodeURIComponent(name)}`, SkillUninstallResponseSchema, {
    method: "DELETE",
  })
}

// ---- Folders (docs/archive/UI_UX_AUDIT.md Phase 13) ------------------------------

const FolderEntrySchema = z.object({ name: z.string(), path: z.string() })

const FolderListingSchema = z.object({
  current_path: z.string().nullable(),
  parent_path: z.string().nullable(),
  roots: z.array(z.string()),
  entries: z.array(FolderEntrySchema),
})
export type FolderListing = z.infer<typeof FolderListingSchema>
export type FolderEntry = z.infer<typeof FolderEntrySchema>

/** Server-side folder browsing for the Chat composer's folder picker - a
 * browser directory picker cannot yield a usable absolute path. Scoped to
 * the same computer_use.allowed_roots filesystem.manage itself is scoped
 * to, so anything reachable here is something the agent can actually act
 * on. `path` omitted returns the configured roots. */
export function listFolders(path?: string) {
  const query = path ? `?path=${encodeURIComponent(path)}` : ""
  return apiFetch(`/api/folders${query}`, FolderListingSchema)
}

// ---- Work folders (first-run "let YBM work on a folder") ----------------------

export const FileAccessModeSchema = z.enum(["off", "read_only", "write_access", "full_access"])
export type FileAccessMode = z.infer<typeof FileAccessModeSchema>

export const SetupFoldersSchema = z.object({
  // The usual places that actually exist on this machine (Downloads, ...).
  suggested: z.array(z.object({ name: z.string(), path: z.string() })),
  file_access: FileAccessModeSchema,
  allowed_roots: z.array(z.string()),
  // Granted folders beyond YBM's own scratch workspace.
  work_folders: z.array(z.string()),
})
export type SetupFolders = z.infer<typeof SetupFoldersSchema>

export function getSetupFolders() {
  return apiFetch("/api/setup/folders", SetupFoldersSchema)
}

/** Grant folders and a file-access mode in one step. Only the two gentle modes
 * exist here by design: full autonomy is a deliberate choice on the Access page. */
export function saveWorkFolders(folders: string[], mode: "read_only" | "write_access") {
  return apiFetch("/api/setup/work-folders", SetupFoldersSchema, {
    method: "POST",
    body: JSON.stringify({ folders, mode }),
  })
}

// ---- Why a blocked task was blocked -------------------------------------------

// Written by the worker (backend policy/access_hints.py) when a task could not
// proceed because access is off. `evidence` is "denied" when a call was refused
// for it (certain) and "off" when the agent gave up with tools switched off and
// nothing attempted (probable).
export const BlockedAccessSchema = z.object({
  evidence: z.enum(["denied", "off"]),
  groups: z.array(
    z.object({
      group: z.string(),
      label: z.string(),
      recommended_mode: z.string(),
    }),
  ),
})
export type BlockedAccess = z.infer<typeof BlockedAccessSchema>

export function blockedAccessOf(task: { status: string; metadata: Record<string, unknown> }): BlockedAccess | null {
  if (task.status !== "blocked") return null
  const parsed = BlockedAccessSchema.safeParse(task.metadata.blocked_access)
  return parsed.success && parsed.data.groups.length > 0 ? parsed.data : null
}
