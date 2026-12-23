import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  clearAudit,
  clearTaskHistory,
  createMemoryFact,
  decideApproval,
  deleteMemoryFact,
  deleteSecret,
  fetchVoiceConfig,
  getBootstrap,
  getEffectiveConfig,
  getReliabilityDashboard,
  getSecurityReview,
  getServiceLog,
  getSettingsSummary,
  getSetupDetect,
  getSummary,
  getTaskReceipt,
  getTaskTrace,
  deleteMCPServer,
  deleteWorkflow,
  createProject,
  deleteProject,
  getWorkflow,
  initSecretVault,
  revealAccount,
  installSkill,
  listActiveGrants,
  listAudit,
  listChatMessages,
  listFolders,
  listMemoryFacts,
  listPendingApprovals,
  listSecrets,
  listSkills,
  listSkillsCatalog,
  listTasks,
  listWorkflows,
  replayTask,
  reviewAdapter,
  revokeGrant,
  runDoctor,
  runWorkflow,
  scheduleWorkflow,
  watchWorkflow,
  saveWorkflow,
  undoTask,
  selectLocalModel,
  stopModelDownload,
  getModelDownload,
  sendChatMessage,
  sendTaskSignal,
  setSecret,
  testLLM,
  testMCPServer,
  testTelegram,
  detectTelegramOperator,
  uninstallSkill,
  updateAccessModes,
  updateComputerUseConfig,
  updateLLMConfig,
  updateLLMRoles,
  updateMemoryFact,
  updateTelegramConfig,
  updateVSCodeConfig,
  updateWorkspaceConfig,
  updateProject,
  uploadChatAttachment,
  upsertMCPServer,
  type ApprovalDecision,
  type CapabilityAccessMode,
  type ComputerUseConfigInput,
  type LLMConfigInput,
  type LLMRolesInput,
  type MCPServerInput,
  type SkillInstallInput,
  type TelegramConfigInput,
  type VSCodeConfigInput,
  type WorkspaceConfigInput,
  getSetupFolders,
  saveWorkFolders,
  listProjects,
  listSchedules,
  updateScheduleStatus,
  type ProjectInput,
} from "@/lib/api"
import { isTerminal } from "@/lib/chat"

// Polling intervals - deliberately simple (plain TanStack Query polling,
// not SSE) per docs/archive/UI_REWRITE_PLAN.md §9 (Phase 0.4): matches Streamlit's
// prior 3s whole-page rerun behavior with per-query granularity instead,
// and SSE is added later only if this proves visibly laggy in real use.
const CHAT_POLL_MS = 2_000
const SUMMARY_POLL_MS = 5_000
// Approvals are the one thing on this console with a hard deadline
// (expires_at) - polled faster than everything else so the countdown and
// "can I still click this" state stay accurate to within a couple seconds.
const APPROVALS_POLL_MS = 2_000
const TASKS_POLL_MS = 3_000
const TRACE_POLL_MS = 2_000

export function useBootstrap() {
  return useQuery({
    queryKey: ["bootstrap"],
    queryFn: getBootstrap,
    // Onboarding/config state changes rarely; no need to poll continuously.
    staleTime: 30_000,
  })
}

export function useSetupDetect(enabled: boolean) {
  return useQuery({
    queryKey: ["setup", "detect"],
    queryFn: getSetupDetect,
    enabled,
    staleTime: 10_000,
    // Someone who has just installed Ollama comes back to a page that knows.
    refetchInterval: (query) => (query.state.data && !query.state.data.ollama.reachable ? 4000 : false),
  })
}

export function useSummary() {
  return useQuery({
    queryKey: ["summary"],
    queryFn: () => getSummary(),
    refetchInterval: SUMMARY_POLL_MS,
  })
}

export function useChatMessages(projectId?: string) {
  return useQuery({
    queryKey: ["chat", "messages", projectId ?? "local"],
    queryFn: () => listChatMessages(50, projectId),
    refetchInterval: (query) => {
      // Poll faster while any task is still in flight, back off once every
      // visible task has settled - no point hammering the backend for a
      // transcript that can no longer change until the next send.
      const tasks = query.state.data?.tasks
      const anyActive = tasks?.some((task) => !isTerminal(task.status)) ?? true
      return anyActive ? CHAT_POLL_MS : false
    },
  })
}

export function useSendChatMessage() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ text, attachmentIds, projectId, replyToTaskId, questionToken }: { text: string; attachmentIds?: string[]; projectId?: string; replyToTaskId?: string; questionToken?: string }) =>
      sendChatMessage(text, attachmentIds, projectId, replyToTaskId, questionToken),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["chat", "messages"] })
    },
  })
}

export function useUploadChatAttachment() {
  return useMutation({ mutationFn: uploadChatAttachment })
}

export function usePendingApprovals() {
  return useQuery({
    queryKey: ["approvals", "pending"],
    queryFn: listPendingApprovals,
    refetchInterval: APPROVALS_POLL_MS,
  })
}

export function useDecideApproval() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ approvalId, decision }: { approvalId: string; decision: ApprovalDecision }) =>
      decideApproval(approvalId, decision),
    onSuccess: () => {
      // Also invalidate tasks/chat - approving unblocks a task that may be
      // sitting at awaiting_approval, and its status/answer should update
      // wherever it's currently visible, not just in the approvals list.
      void queryClient.invalidateQueries({ queryKey: ["approvals"] })
      void queryClient.invalidateQueries({ queryKey: ["chat", "messages"] })
      void queryClient.invalidateQueries({ queryKey: ["summary"] })
      // A fresh "approve_for_task" decision creates exactly the grant this
      // list exists to show.
      void queryClient.invalidateQueries({ queryKey: ["grants", "active"] })
    },
  })
}

export function useActiveGrants() {
  return useQuery({
    queryKey: ["grants", "active"],
    queryFn: listActiveGrants,
    refetchInterval: APPROVALS_POLL_MS,
  })
}

export function useRevokeGrant() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (grantId: string) => revokeGrant(grantId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["grants", "active"] })
    },
  })
}

export function useTasks(limit = 50) {
  return useQuery({
    queryKey: ["tasks", "list", limit],
    queryFn: () => listTasks(limit),
    refetchInterval: TASKS_POLL_MS,
  })
}

export function useClearTaskHistory() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (includeActive: boolean) => clearTaskHistory(includeActive),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["tasks"] })
    },
  })
}

export function useTaskTrace(taskId: string | undefined) {
  return useQuery({
    queryKey: ["tasks", "trace", taskId],
    queryFn: () => getTaskTrace(taskId!),
    enabled: taskId != null,
    refetchInterval: (query) => {
      // No point polling a trace forever once the task has settled - it
      // cannot change further. Keep polling while active so a trace open
      // during a running task updates live.
      const status = query.state.data?.task.status
      return status && isTerminal(status) ? false : TRACE_POLL_MS
    },
  })
}

export function useTaskReceipt(taskId: string | undefined, enabled = true) {
  return useQuery({
    queryKey: ["tasks", "receipt", taskId],
    queryFn: () => getTaskReceipt(taskId!),
    enabled: taskId != null && enabled,
    // A receipt only makes sense once - and only changes if - the task has
    // settled; no need to poll it the way the live trace does.
    staleTime: 30_000,
  })
}

export function useTaskSignal() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ taskId, signal }: { taskId: string; signal: "pause" | "resume" | "cancel" }) =>
      sendTaskSignal(taskId, signal),
    onSuccess: (_data, variables) => {
      void queryClient.invalidateQueries({ queryKey: ["tasks"] })
      void queryClient.invalidateQueries({ queryKey: ["tasks", "trace", variables.taskId] })
      void queryClient.invalidateQueries({ queryKey: ["chat", "messages"] })
    },
  })
}

export function useUndoTask() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (taskId: string) => undoTask(taskId),
    onSuccess: (_result, taskId) => {
      void queryClient.invalidateQueries({ queryKey: ["tasks"] })
      void queryClient.invalidateQueries({ queryKey: ["tasks", "receipt", taskId] })
      void queryClient.invalidateQueries({ queryKey: ["chat", "messages"] })
    },
  })
}

export function useReplayTask() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (taskId: string) => replayTask(taskId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["tasks"] })
    },
  })
}

export function useSaveWorkflow() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ taskId, name, parameters }: { taskId: string; name: string; parameters: Record<string, string> }) =>
      saveWorkflow(taskId, name, parameters),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["workflows"] })
    },
  })
}

export function useWorkflows() {
  return useQuery({ queryKey: ["workflows"], queryFn: listWorkflows })
}

export function useWorkflow(workflowId: string | undefined) {
  return useQuery({
    queryKey: ["workflows", workflowId],
    queryFn: () => getWorkflow(workflowId as string),
    enabled: Boolean(workflowId),
  })
}

export function useDeleteWorkflow() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (workflowId: string) => deleteWorkflow(workflowId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["workflows"] })
    },
  })
}

export function useRunWorkflow() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ workflowId, values }: { workflowId: string; values: Record<string, string> }) =>
      runWorkflow(workflowId, values),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["tasks"] })
    },
  })
}

export function useScheduleWorkflow() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ workflowId, values, cadence, projectId, timezone }: { workflowId: string; values: Record<string, string>; cadence: string; projectId?: string; timezone: string }) =>
      scheduleWorkflow(workflowId, { values, cadence, projectId, timezone }),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["schedules"] }) },
  })
}

export function useSchedules() {
  return useQuery({ queryKey: ["schedules"], queryFn: listSchedules, refetchInterval: 10_000 })
}

export function useWatchWorkflow() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ workflowId, ...input }: Parameters<typeof watchWorkflow>[1] & { workflowId: string }) => watchWorkflow(workflowId, input),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["schedules"] }) },
  })
}

export function useUpdateScheduleStatus() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ id, status }: { id: string; status: "enabled" | "paused" | "deleted" }) => updateScheduleStatus(id, status),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["schedules"] }) },
  })
}

export function useProjects() {
  return useQuery({ queryKey: ["projects"], queryFn: listProjects })
}

export function useCreateProject() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (input: ProjectInput) => createProject(input),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["projects"] }) },
  })
}

export function useUpdateProject() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ projectId, input }: { projectId: string; input: ProjectInput }) => updateProject(projectId, input),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["projects"] }) },
  })
}

export function useDeleteProject() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (projectId: string) => deleteProject(projectId),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["projects"] }) },
  })
}

// ---- Access (docs/archive/UI_REWRITE_PLAN.md §13) ----------------------------

export function useEffectiveConfig() {
  return useQuery({
    queryKey: ["config", "effective"],
    queryFn: getEffectiveConfig,
    // Config only changes through this same console's own mutations below
    // (each of which invalidates this key) - no external process edits it
    // while the console is open, so continuous polling would just be noise.
    staleTime: 30_000,
  })
}

export function useUpdateAccessModes() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (modes: Record<string, CapabilityAccessMode>) => updateAccessModes(modes),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["config", "effective"] })
    },
  })
}

export function useSecrets() {
  return useQuery({
    queryKey: ["secrets"],
    queryFn: listSecrets,
    staleTime: 30_000,
  })
}

export function useSetSecret() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ service, key, value }: { service: string; key: string; value: string }) =>
      setSecret(service, key, value),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["secrets"] })
    },
  })
}

export function useDeleteSecret() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ service, key }: { service: string; key: string }) => deleteSecret(service, key),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["secrets"] })
    },
  })
}

export function useRevealAccount() {
  return useMutation({ mutationFn: (host: string) => revealAccount(host) })
}

export function useInitSecretVault() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: initSecretVault,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["secrets"] })
    },
  })
}

// ---- Settings (docs/archive/UI_REWRITE_PLAN.md §14) ----------------------------

export function useSettingsSummary() {
  return useQuery({
    queryKey: ["settings", "summary"],
    queryFn: getSettingsSummary,
    // Same reasoning as useEffectiveConfig - only this console's own
    // mutations change it, and each of those invalidates this key.
    staleTime: 30_000,
  })
}

/** Shared so the Settings toggle can invalidate exactly what the composer reads. */
export const VOICE_CONFIG_KEY = ["config", "voice"] as const

/**
 * Whether speech-to-text can actually transcribe right now.
 *
 * The composer uses this to decide whether to offer a microphone at all.
 * Transcription is off by default and additionally needs the `voice` extra, so
 * an always-visible mic button was a control that recorded audio and then
 * reported a failure - worse than not offering it.
 */
export function useVoiceConfig() {
  return useQuery({
    queryKey: VOICE_CONFIG_KEY,
    queryFn: fetchVoiceConfig,
    // Only the Settings toggle changes this, and it invalidates the key on
    // save; nothing else on the machine flips it mid-conversation.
    staleTime: 60_000,
  })
}

/** Modeled as a mutation, not a query: doctor takes a couple of seconds
 * (it probes ports/DB/LocalDeploy for real) and is explicitly
 * operator-triggered, never polled (docs/archive/UI_UX_AUDIT.md Phase 9). */
export function useRunDoctor() {
  return useMutation({ mutationFn: runDoctor })
}

/** Also a mutation, not a per-service query: a person views one service's
 * log at a time, on click - no benefit to caching six services' worth of
 * log tails that go stale the moment anything writes to them. */
export function useServiceLog() {
  return useMutation({ mutationFn: (service: string) => getServiceLog(service) })
}

function useSettingsMutation<TInput>(mutationFn: (input: TInput) => Promise<unknown>) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["settings", "summary"] })
      // LLM/Telegram config writes are also what flips bootstrap's
      // onboarding_complete (admin.py: CONFIG_FILE_PATH.exists()) - the
      // onboarding wizard's own mutations go through this same helper, so
      // its "am I done yet" check needs fresh data too.
      void queryClient.invalidateQueries({ queryKey: ["bootstrap"] })
    },
  })
}

export function useUpdateLLMConfig() {
  return useSettingsMutation((input: LLMConfigInput) => updateLLMConfig(input))
}

/** The model download, asked for every second while one is going. */
export function useModelDownload() {
  return useQuery({
    queryKey: ["setup", "local-model"],
    queryFn: getModelDownload,
    refetchInterval: (query) =>
      ["running", "stopping"].includes(query.state.data?.download?.state ?? "") ? 1000 : false,
  })
}

export function useSelectLocalModel() {
  const queryClient = useQueryClient()
  const mutation = useSettingsMutation(async (model: string) => {
    const answer = await selectLocalModel(model)
    queryClient.setQueryData(["setup", "local-model"], { download: answer.download })
    return answer
  })
  return mutation
}

export function useStopModelDownload() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: stopModelDownload,
    onSuccess: (answer) => queryClient.setQueryData(["setup", "local-model"], answer),
  })
}

export function useUpdateLLMRoles() {
  return useSettingsMutation((input: LLMRolesInput) => updateLLMRoles(input))
}

export function useUpsertMCPServer() {
  return useSettingsMutation((input: MCPServerInput) => upsertMCPServer(input))
}

export function useDeleteMCPServer() {
  return useSettingsMutation((name: string) => deleteMCPServer(name))
}

export function useTestMCPServer() {
  // Never polled or invalidated automatically - a real subprocess handshake,
  // triggered only by an explicit button click (see api.ts's testMCPServer).
  return useMutation({ mutationFn: testMCPServer })
}

export function useAdapterReview(adapterDir: string | undefined) {
  return useQuery({
    queryKey: ["adapters", "review", adapterDir],
    queryFn: () => reviewAdapter(adapterDir!),
    enabled: adapterDir != null,
  })
}

export function useReliabilityDashboard(windowDays: number) {
  return useQuery({
    queryKey: ["dashboard", "reliability", windowDays],
    queryFn: () => getReliabilityDashboard(windowDays),
  })
}

export function useSecurityReview(windowDays: number) {
  return useQuery({
    queryKey: ["security-review", windowDays],
    queryFn: () => getSecurityReview(windowDays),
  })
}

export function useTestLLM() {
  // Never polled or invalidated automatically - this is a real LLM call,
  // triggered only by an explicit button click (see api.ts's testLLM).
  return useMutation({ mutationFn: testLLM })
}

export function useUpdateTelegramConfig() {
  return useSettingsMutation((input: TelegramConfigInput) => updateTelegramConfig(input))
}

export function useTestTelegram() {
  // Real call to Telegram, so click-triggered only - same rule as useTestLLM.
  return useMutation({ mutationFn: (botToken: string | null) => testTelegram(botToken) })
}

export function useDetectTelegramOperator() {
  return useMutation({ mutationFn: (botToken: string | null) => detectTelegramOperator(botToken) })
}

export function useUpdateVSCodeConfig() {
  return useSettingsMutation((input: VSCodeConfigInput) => updateVSCodeConfig(input))
}

export function useUpdateWorkspaceConfig() {
  return useSettingsMutation((input: WorkspaceConfigInput) => updateWorkspaceConfig(input))
}

export function useUpdateComputerUseConfig() {
  return useSettingsMutation((input: ComputerUseConfigInput) => updateComputerUseConfig(input))
}

// ---- Audit (docs/archive/UI_REWRITE_PLAN.md §14 Level 2) ------------------------

export function useAudit(params: { category?: string; q?: string; limit?: number }) {
  return useQuery({
    queryKey: ["audit", params],
    queryFn: () => listAudit(params),
    staleTime: 10_000,
  })
}

export function useClearAudit() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: clearAudit,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["audit"] })
    },
  })
}

// ---- Memory (docs/archive/UI_UX_AUDIT.md Phase 4) --------------------------------

export function useMemoryFacts(params: { q?: string; category?: string } = {}) {
  return useQuery({
    queryKey: ["memory", params],
    queryFn: () => listMemoryFacts(params),
    staleTime: 10_000,
  })
}

export function useCreateMemoryFact() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ category, content }: { category: string; content: string }) =>
      createMemoryFact(category, content),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["memory"] })
    },
  })
}

export function useUpdateMemoryFact() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ factId, category, content }: { factId: string; category: string; content: string }) =>
      updateMemoryFact(factId, category, content),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["memory"] })
    },
  })
}

export function useDeleteMemoryFact() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (factId: string) => deleteMemoryFact(factId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["memory"] })
    },
  })
}

// ---- Skills (docs/archive/UI_UX_AUDIT.md Phase 5) --------------------------------

export function useSkills() {
  return useQuery({
    queryKey: ["skills"],
    queryFn: listSkills,
    staleTime: 10_000,
  })
}

export function useSkillsCatalog() {
  return useQuery({
    queryKey: ["skills", "catalog"],
    queryFn: listSkillsCatalog,
    staleTime: 60_000,
  })
}

export function useInstallSkill() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (input: SkillInstallInput) => installSkill(input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["skills"] })
    },
  })
}

export function useUninstallSkill() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (name: string) => uninstallSkill(name),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["skills"] })
    },
  })
}

// ---- Folders (docs/archive/UI_UX_AUDIT.md Phase 13) ------------------------------

export function useFolders(path: string | undefined, enabled: boolean) {
  return useQuery({
    queryKey: ["folders", path ?? null],
    queryFn: () => listFolders(path),
    enabled,
    staleTime: 10_000,
  })
}

// ---- Work folders ---------------------------------------------------------

export function useSetupFolders() {
  return useQuery({
    queryKey: ["setup", "folders"],
    queryFn: getSetupFolders,
    staleTime: 15_000,
  })
}

export function useSaveWorkFolders() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ folders, mode }: { folders: string[]; mode: "read_only" | "write_access" }) =>
      saveWorkFolders(folders, mode),
    onSuccess: () => {
      // The same grant shows up in the folder list, the Access page, the Tools
      // page and the composer's folder picker.
      void queryClient.invalidateQueries({ queryKey: ["setup", "folders"] })
      void queryClient.invalidateQueries({ queryKey: ["config", "effective"] })
      void queryClient.invalidateQueries({ queryKey: ["folders"] })
      void queryClient.invalidateQueries({ queryKey: ["tools"] })
    },
  })
}
