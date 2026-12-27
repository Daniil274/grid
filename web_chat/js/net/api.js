/**
 * REST client. One place that knows the server's URL shape and error format.
 *
 * On a server with accounts, a 401 means the session is gone (signed out
 * elsewhere, expired, disabled): the page goes to sign-in.
 */

const SIGN_IN = "/login";

async function request(url, options = {}) {
  const response = await fetch(url, options);
  const payload = await response.json().catch(() => null);
  if (response.status === 401) {
    location.assign(SIGN_IN);
    throw new Error("Signed out");
  }
  if (!response.ok) {
    const error = new Error(
      payload?.detail || payload?.reason || `${options.method || "GET"} ${url} failed (${response.status})`,
    );
    // A refused migration still carries its machine-readable report.
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

const proposalUrl = (id, proposalId, action) =>
  `/api/admin/reviews/${encodeURIComponent(id)}/proposals/${encodeURIComponent(proposalId)}/${action}`;

const json = (method, body) => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

/** A query string from the params that carry a value; none gives "". */
const queryString = (params = {}) => {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value === undefined || value === null || value === "" || value === false) continue;
    query.set(key, String(value));
  }
  const text = query.toString();
  return text ? `?${text}` : "";
};

export const api = {
  /** Lazy agents (web_chat/lazy/http.py): tasks by a deadline on a share of a subscription. */
  lazy: (tz) => request(`/api/lazy${queryString({ tz })}`, { cache: "no-store" }),
  lazyCreate: (task) => request("/api/lazy/tasks", json("POST", task)),
  lazyPreviewNew: (task) => request("/api/lazy/preview", json("POST", task)),
  lazyUpdate: (id, changes) => request(`/api/lazy/tasks/${encodeURIComponent(id)}`, json("PATCH", changes)),
  lazyPreview: (id, changes) => request(`/api/lazy/tasks/${encodeURIComponent(id)}/preview`, json("POST", { changes })),
  lazyApply: (id, change) => request(`/api/lazy/tasks/${encodeURIComponent(id)}/apply`, json("POST", { change })),
  lazyCancel: (id) => request(`/api/lazy/tasks/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
  lazyDelete: (id) => request(`/api/lazy/tasks/${encodeURIComponent(id)}`, { method: "DELETE" }),
  lazySettings: (settings) => request("/api/lazy/settings", json("PUT", settings)),
  /** Devices agents use (web_chat/devices_api.py): browser machines, paired PCs and phones. */
  devices: () => request("/api/devices", { cache: "no-store" }),
  startMachine: () => request("/api/devices/machines", { method: "POST" }),
  stopMachine: (id) => request(`/api/devices/machines/${encodeURIComponent(id)}`, { method: "DELETE" }),
  deviceControl: (id, taken) => request(`/api/devices/${encodeURIComponent(id)}/control`, json("POST", { taken })),
  newPairing: () => request("/api/devices/pairing", { method: "POST" }),
  forgetDevice: (id) => request(`/api/devices/paired/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** The folders of one device, for the chat's folder picker (device's own disk). */
  deviceDirs: (id, path) =>
    request(`/api/devices/${encodeURIComponent(id)}/dirs${queryString({ path })}`, { cache: "no-store" }),
  /** Make a folder on the device; the answer is the listing it is in. */
  makeDeviceDir: (id, path, mkdir) =>
    request(`/api/devices/${encodeURIComponent(id)}/dirs`, json("POST", { path, mkdir })),
  /** Where a chat's tools act: the server ("cloud") or one of the user's devices. */
  executionTarget: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/execution`, { cache: "no-store" }),
  /**
   * Move the chat to *target*. The folder is optional and its absence is
   * meaningful: omitted keeps the folder that target was last worked in, `""`
   * asks for the device's own, a path sets it (web_chat/schemas.ExecutionRequest).
   */
  setExecutionTarget: (id, target, workdir) =>
    request(
      `/api/chat/conversations/${encodeURIComponent(id)}/execution`,
      json("PUT", typeof workdir === "string" ? { target, workdir } : { target }),
    ),
  serverStatus: () => request("/api/server/status", { cache: "no-store", signal: AbortSignal.timeout(5000) }),
  adminServer: () => request("/api/admin/server", { cache: "no-store", signal: AbortSignal.timeout(5000) }),
  restartServer: () => request("/api/admin/server/restart", { method: "POST" }),
  /**
   * Performance history and the regression verdict (web_chat/perf_monitor.py):
   * the window is one of 1h, 24h, 7d, 30d.
   */
  adminPerf: (window = "24h") =>
    request(`/api/admin/perf?window=${encodeURIComponent(window)}`, { cache: "no-store", signal: AbortSignal.timeout(15000) }),
  /** Give back memory to the OS and fold the WAL down; answers with the freed bytes. */
  trimServerMemory: () => request("/api/admin/perf/trim", { method: "POST" }),
  bootstrap: () => request("/api/chat/bootstrap"),
  /**
   * Speech to text (web_chat/voice.py): raw WAV bytes in, `{ text, elapsed_ms }`
   * out. Nothing is sent to the chat - the caller puts the text in the
   * composer for the user to confirm.
   * @param {ArrayBuffer} wavBuffer mono PCM16 WAV, 16 kHz
   * @returns {Promise<{text?: string, elapsed_ms?: number}>}
   */
  transcribeAudio: (wavBuffer, { signal } = {}) =>
    request("/api/voice/transcribe", {
      method: "POST",
      headers: { "Content-Type": "audio/wav" },
      body: wavBuffer,
      signal,
    }),
  /** Into the workspace of chat `contextId` (a chat may work in a directory of its own). */
  uploadFiles: (files, contextId) => {
    const body = new FormData();
    for (const file of files) body.append("files", file);
    const scope = contextId ? `?context=${encodeURIComponent(contextId)}` : "";
    return request(`/api/workspace/uploads${scope}`, { method: "POST", body });
  },
  listConversations: () => request("/api/chat/conversations", { cache: "no-store" }),
  /**
   * Поиск по чатам (web_chat/search): отдаёт сниппеты с диапазонами
   * подсветки, а не HTML. Ответ можно отменить через AbortSignal.
   */
  searchChat: (params = {}, { signal } = {}) =>
    request(`/api/chat/search${queryString(params)}`, { cache: "no-store", signal }),
  /** A chat as a file the browser downloads (web_chat/export_api.py). */
  exportConversationUrl: (id, format) =>
    `/api/chat/conversations/${encodeURIComponent(id)}/export?format=${encodeURIComponent(format)}`,
  /** A read-only public copy: a snapshot, never the live conversation. */
  conversationShare: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/share`, { cache: "no-store" }),
  shareConversation: (id, refresh = false) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/share`, json("POST", { refresh })),
  stopSharingConversation: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/share`, { method: "DELETE" }),
  // Revalidated every time: an unchanged chat answers 304 from its ETag.
  getConversation: (id, signal) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}`, { cache: "no-cache", signal }),
  /** A trace step with its payloads, which the conversation left out (``lazy``). */
  conversationStep: (id, messageId, stepId) =>
    request(
      `/api/chat/conversations/${encodeURIComponent(id)}/messages/${encodeURIComponent(messageId)}/steps/${encodeURIComponent(stepId)}`,
      { cache: "no-cache" },
    ),
  /**
   * A lazy step of the turn still running: it has no stored message yet, so the
   * record comes from the turn's own recorder under the reserved id ``live``.
   */
  conversationLiveStep: (id, stepId) =>
    request(
      `/api/chat/conversations/${encodeURIComponent(id)}/messages/live/steps/${encodeURIComponent(stepId)}`,
      { cache: "no-cache" },
    ),
  createConversation: (selection) => request("/api/chat/conversations", json("POST", selection)),
  /**
   * Remember the local choices of a presented interface (web_chat/ui_state.py).
   * `state_revision` is the revision the page is updating: a 409 (`ui.stale`)
   * carries the values the server actually holds, so the page can show them.
   */
  saveUiState: (id, messageId, uiId, body) =>
    request(
      `/api/chat/conversations/${encodeURIComponent(id)}/ui/${encodeURIComponent(messageId)}/${encodeURIComponent(uiId)}`,
      json("PUT", body),
    ),
  /** Projects: a metadata layer over chats (title, parent, description). */
  projects: () => request("/api/projects", { cache: "no-store" }),
  createProject: (project) => request("/api/projects", json("POST", project)),
  updateProject: (id, patch) => request(`/api/projects/${encodeURIComponent(id)}`, json("PATCH", patch)),
  deleteProject: (id) => request(`/api/projects/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /**
   * The public link of a project (web_chat/project_share_api.py): `/p/{token}`.
   * `viewer` is a read-only link; `contributor` lets guests upload large files
   * and write in the project's chats.
   */
  getProjectShare: (projectId) =>
    request(`/api/projects/${encodeURIComponent(projectId)}/share`, { cache: "no-store" }),
  saveProjectShare: (projectId, body) =>
    request(`/api/projects/${encodeURIComponent(projectId)}/share`, json("POST", body)),
  revokeProjectShare: (projectId) =>
    request(`/api/projects/${encodeURIComponent(projectId)}/share`, { method: "DELETE" }),
  /**
   * Реестр инструкций проекта (ui/project-instructions.js): разделы и правила,
   * предложения агента на ревью и история правила. Ответ:
   * {revision, archived, sections[], rules[], proposals[], history[]}.
   * POST туда же: {base_revision, action, rule_id?, section_id?, title?,
   * content?, enabled?, proposal_id?, history_id?}; 409 — ревизия уже другая.
   */
  instructionRegistry: (projectId) =>
    request(`/api/projects/${encodeURIComponent(projectId)}/instruction-registry`, { cache: "no-store" }),
  saveInstructionRegistry: (projectId, body) =>
    request(`/api/projects/${encodeURIComponent(projectId)}/instruction-registry`, json("POST", body)),
  /** Attach a chat to a project, or detach it (`null`). */
  setConversationProject: (id, projectId) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/project`, json("PUT", { project_id: projectId })),
  /** Continue this chat in a new one, seeded with its plan ("plan") or its tail ("tail"). */
  continueConversation: (id, strategy = "plan") =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/continue`, json("POST", { strategy })),
  /** The plan of a project: the tasks its chats planned, bd's statuses first. */
  projectPlan: (id, { updated_from = "", updated_to = "" } = {}) => {
    const params = new URLSearchParams();
    if (updated_from) params.set("updated_from", updated_from);
    if (updated_to) params.set("updated_to", updated_to);
    const query = params.toString();
    return request(`/api/projects/${encodeURIComponent(id)}/plan${query ? `?${query}` : ""}`, { cache: "no-store" });
  },
  /**
   * One chat of a project's map: its safe messages, runs and operations.
   * Asked only when that chat is selected; never the full transcript.
   */
  mapChat: (projectId, chatId) =>
    request(
      `/api/projects/${encodeURIComponent(projectId)}/map/chats/${encodeURIComponent(chatId)}`,
      { cache: "no-cache" },
    ),
  /** The plan a chat's turns left behind, for the card shown when it opens again. */
  conversationPlan: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/plan`, { cache: "no-store" }),
  /** The directory a chat works in, before its first message. */
  setWorkspace: (id, path) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/workspace`, json("PUT", { path })),
  renameConversation: (id, title) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}`, json("PATCH", { title })),
  deleteConversation: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** Fork before a user message; the edited text then goes into the branch. */
  createBranch: (id, messageId) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/branches`, json("POST", { message_id: messageId })),
  /** A new chat holding this one up to the end of the message's turn. */
  forkConversation: (id, messageId) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/forks`, json("POST", { message_id: messageId })),
  /** Dry run of a reference-only bootstrap: a report and its bound token. Writes nothing. */
  migrationPreview: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/migration`, { cache: "no-store" }),
  /** Create the empty reference-only chat after the owner confirms the preview token. */
  migrationApply: (id, planToken) =>
    request(
      `/api/chat/conversations/${encodeURIComponent(id)}/migration`,
      json("POST", { plan_token: planToken, confirm: true }),
    ),
  /** Delete a message from the chat and the agent's context; a request takes its turn along. */
  deleteMessage: (id, messageId) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/messages/${encodeURIComponent(messageId)}`, { method: "DELETE" }),
  /** Bring the chat's workspace back to before turn `turnId` (core.checkpoints). */
  restoreCheckpoint: (id, turnId) =>
    request(
      `/api/chat/conversations/${encodeURIComponent(id)}/checkpoints/${encodeURIComponent(turnId)}/restore`,
      { method: "POST" },
    ),
  compactConversation: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/compact`, { method: "POST" }),
  activateBranch: (id) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/activate`, { method: "POST" }),
  prepareAgent: (systemKey, agentKey) =>
    request("/api/chat/prepare-agent", json("POST", { system_key: systemKey, agent_key: agentKey })),
  /** The tracker page (web_chat/tasks_api.py): the user's tasks, live from bd. */
  tasks: (status, { updated_from = "", updated_to = "" } = {}) => {
    const params = new URLSearchParams();
    if (status) params.set("status", status);
    if (updated_from) params.set("updated_from", updated_from);
    if (updated_to) params.set("updated_to", updated_to);
    const query = params.toString();
    return request(`/api/tasks${query ? `?${query}` : ""}`, { cache: "no-store" });
  },
  task: (id) => request(`/api/tasks/${encodeURIComponent(id)}`, { cache: "no-store" }),
  createTask: (task) => request("/api/tasks", json("POST", task)),
  updateTask: (id, patch) => request(`/api/tasks/${encodeURIComponent(id)}`, json("PATCH", patch)),
  /**
   * Close a task. `options.request_id` is the caller's action key: the server's
   * journal answers a repeat instead of closing twice (web_chat/tasks_api.py).
   */
  closeTask: (id, reason, options = {}) =>
    request(
      `/api/tasks/${encodeURIComponent(id)}/close`,
      json("POST", { reason, ...(options.request_id ? { request_id: options.request_id } : {}) }),
    ),
  /** One dependency edge; `options.request_id` is the action key, as above. */
  taskDep: (id, action, parentId, options = {}) =>
    request(
      `/api/tasks/${encodeURIComponent(id)}/deps`,
      json("POST", {
        action,
        parent_id: parentId,
        ...(options.request_id ? { request_id: options.request_id } : {}),
      }),
    ),
  initTracker: () => request("/api/tasks/init", { method: "POST" }),
  /** A config file: `target` is the catalog's or a system's key (web_chat/deployment.py); none is the default system's. */
  getSettings: (target) => request(`/api/settings${target ? `?target=${encodeURIComponent(target)}` : ""}`),
  saveSettings: (config, target, revision) => request("/api/settings/structured", json("PUT", { config, target, revision })),
  resetSettings: (target) => request(`/api/settings/reset?target=${encodeURIComponent(target ?? "")}`, json("POST", {})),
  saveYaml: (yamlContent, target, revision) =>
    request("/api/settings/yaml", json("PUT", { yaml_content: yamlContent, target, revision })),
  /** Постоянная цепочка моделей агента одной системы (web_chat/deployment.py): каталог общего реестра, CAS по revision. */
  modelChain: (target, agentKey) =>
    request(`/api/settings/model-chain${queryString({ target, agent_key: agentKey })}`, { cache: "no-store" }),
  saveModelChain: (target, agentKey, modelKeys, revision) =>
    request("/api/settings/model-chain", json("PUT", { target, agent_key: agentKey, model_keys: modelKeys, revision })),
  /**
   * Предпочтения модели этого чата (web_chat/model_preference.py): карта per
   * system/agent + обобщённые tool_settings; system_key/agent_key задают
   * область каталога (цепочка агента) и capabilities всех агентов системы.
   * PUT — полная замена по CAS-revision: tool_settings опущен — generic
   * значения сервер сохраняет, прислан — заменяет присланной картой.
   */
  modelPreferences: (id, systemKey, agentKey) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/model-preferences${queryString({ system_key: systemKey, agent_key: agentKey })}`, { cache: "no-store" }),
  saveModelPreferences: (id, body, scope) =>
    request(`/api/chat/conversations/${encodeURIComponent(id)}/model-preferences${queryString({ system_key: scope?.systemKey, agent_key: scope?.agentKey })}`, json("PUT", body)),
  /** Report a problem with an answer: freezes it for the admins (web_chat/review). */
  reportAnswer: (contextId, messageId, note) =>
    request(`/api/chat/conversations/${encodeURIComponent(contextId)}/reviews`, json("POST", { message_id: messageId, note })),
  /**
   * A bug, an idea or a confusion, filed from anywhere on the site
   * (web_chat/review/http.py): on an answer when `contextId` (and optionally
   * `messageId`) names one, else on the site itself. `page` and `clientErrors`
   * tell the triage agents where it came from and what the browser recorded.
   */
  submitReport: ({ note, contextId = "", messageId = "", page = "", pageTitle = "", clientErrors = [] }) =>
    request(
      "/api/reviews",
      json("POST", {
        note,
        context_id: contextId,
        message_id: messageId,
        page,
        page_title: pageTitle,
        client_errors: [...(clientErrors ?? [])],
      }),
    ),
  /** Record that this user saw the one-time early-version notice. */
  markEarlyNoticeSeen: () => request("/api/auth/early-notice-seen", { method: "POST" }),
  /** The admins' report of a review as a self-contained Markdown file to download. */
  reportMarkdownUrl: (id) => `/api/admin/reviews/${encodeURIComponent(id)}/report.md`,
  myReports: () => request("/api/reviews"),
  /** Admins: every report, one with its evidence, its status. */
  adminReports: (status) => request(`/api/admin/reviews${status ? `?status=${encodeURIComponent(status)}` : ""}`),
  adminReport: (id) => request(`/api/admin/reviews/${encodeURIComponent(id)}`),
  setReportStatus: (id, status) => request(`/api/admin/reviews/${encodeURIComponent(id)}`, json("PATCH", { status })),
  /** The review agents' analysis of a report: its state, and a new turn of it. */
  reportAnalysis: (id) => request(`/api/admin/reviews/${encodeURIComponent(id)}/analysis`),
  analyseReport: (id, message = "") =>
    request(`/api/admin/reviews/${encodeURIComponent(id)}/analysis`, json("POST", { message })),
  /** A proposal: does its patch apply here; send it to the evolution loop; what became of it. */
  checkProposal: (id, proposalId) => request(proposalUrl(id, proposalId, "check"), { method: "POST" }),
  evolveProposal: (id, proposalId) => request(proposalUrl(id, proposalId, "evolve"), { method: "POST" }),
  proposalTask: (id, proposalId) => request(proposalUrl(id, proposalId, "task")),
  /** Admins, when the server allows it: pick an answer the user did not report. */
  reviewChats: (userId) => request(`/api/admin/review-chats/${encodeURIComponent(userId)}`),
  reviewAnswers: (userId, contextId) =>
    request(`/api/admin/review-chats/${encodeURIComponent(userId)}/${encodeURIComponent(contextId)}`),
  openReport: (userId, contextId, messageId, note) =>
    request(
      `/api/admin/review-chats/${encodeURIComponent(userId)}/${encodeURIComponent(contextId)}/reviews`,
      json("POST", { message_id: messageId, note }),
    ),
  signOut: () => request("/api/auth/logout", { method: "POST" }),
  changePassword: (current, next) => request("/api/auth/password", json("POST", { current, new: next })),
  /** The signed-in user's own use of this server: today's and all-time turns and tokens. */
  usage: () => request("/api/auth/usage"),
  plan: () => request("/api/plan", { cache: "no-store" }),
  storeKey: (kind, secret) => request(`/api/credentials/${encodeURIComponent(kind)}`, json("PUT", { secret })),
  removeCredential: (kind) => request(`/api/credentials/${encodeURIComponent(kind)}`, { method: "DELETE" }),
  connectChatGPT: () => request("/api/chatgpt/connect", { method: "POST" }),
  usageReport: (query, options = {}) => request(`/api/usage?${new URLSearchParams(query)}`, { ...options, cache: "no-store" }),
  /** Subscriptions and keys: windows, limits and how to read them (web_chat.usage_snapshot). */
  usageSnapshot: () => request("/api/usage/snapshot", { cache: "no-store" }),
  refreshUsage: (source, confirm = false) => request("/api/usage/refresh", json("POST", { source, confirm })),
  adminUsers: () => request("/api/admin/users"),
  reviews: () => request("/api/action-policy/reviews"),
  resolveReview: (id, decision) =>
    request(`/api/action-policy/reviews/${encodeURIComponent(id)}`, json("POST", { decision })),
  updateUser: (id, patch) => request(`/api/admin/users/${encodeURIComponent(id)}`, json("PATCH", patch)),
  adminTiers: () => request("/api/admin/tiers"),
  /** The providers an invite's key may be for: kind -> the name a person sees. */
  adminCredentialKinds: () => request("/api/admin/credential-kinds"),
  adminInvites: () => request("/api/admin/invites"),
  createInvite: (invite) => request("/api/admin/invites", json("POST", invite)),
  revokeInvite: (id) => request(`/api/admin/invites/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** The user's own agents and the templates they may start from. */
  agents: () => request("/api/agents"),
  createAgent: (spec) => request("/api/agents", json("POST", spec)),
  updateAgent: (key, spec) => request(`/api/agents/${encodeURIComponent(key)}`, json("PUT", spec)),
  deleteAgent: (key) => request(`/api/agents/${encodeURIComponent(key)}`, { method: "DELETE" }),
  /** The agent's memory (web_chat/memory_api.py): overview, filtered or searched records, prompt preview. */
  memoryOverview: (params) => request(`/api/memory${queryString(params)}`, { cache: "no-store" }),
  createMemoryRecord: (payload) => request("/api/memory/records", json("POST", payload)),
  updateMemoryRecord: (recordId, payload) =>
    request(`/api/memory/records/${encodeURIComponent(recordId)}`, json("PUT", payload)),
  deleteMemoryRecord: (recordId, params) =>
    request(`/api/memory/records/${encodeURIComponent(recordId)}${queryString(params)}`, { method: "DELETE" }),
  /** Distil a chat (`{context_id}`) into memory. */
  syncMemory: (payload) => request("/api/memory/sync", json("POST", payload)),
  /** The systems page (web_chat/system_hub.py). */
  systems: () => request("/api/systems"),
  system: (kind, key) => request(`/api/systems/${encodeURIComponent(kind)}/${encodeURIComponent(key)}`),
  saveSystemAcceptance: (kind, key, yaml) => request(`/api/systems/${encodeURIComponent(kind)}/${encodeURIComponent(key)}/acceptance`, json("PUT", { yaml })),
  probeSystem: (kind, key, messages) => request("/api/systems/probe", json("POST", { kind, key, messages })),
  /** Make a preset (catalog or library system) this account's own, active for it. */
  customizeSystem: (kind, key, name = null) =>
    request(`/api/systems/${encodeURIComponent(kind)}/${encodeURIComponent(key)}/customize`, json("POST", { name })),
  /** Throw the account's own version of a preset away: the preset applies again. */
  resetBuiltSystem: (key) => request(`/api/systems/built/${encodeURIComponent(key)}/reset`, json("POST", {})),
  createSystem: (body) => request("/api/systems/created", json("POST", body)),
  describeSystem: (key, patch) => request(`/api/systems/created/${encodeURIComponent(key)}`, json("PATCH", patch)),
  saveSystemConfig: (key, yaml) => request(`/api/systems/created/${encodeURIComponent(key)}/config`, json("PUT", { yaml })),
  setSystemStatus: (key, status) =>
    request(`/api/systems/created/${encodeURIComponent(key)}/status`, json("POST", { status })),
  deleteSystem: (key) => request(`/api/systems/created/${encodeURIComponent(key)}`, { method: "DELETE" }),
  describeBuiltSystem: (key, patch) => request(`/api/systems/built/${encodeURIComponent(key)}`, json("PATCH", patch)),
  saveBuiltSystemConfig: (key, yaml) => request(`/api/systems/built/${encodeURIComponent(key)}/config`, json("PUT", { yaml })),
  activateBuiltSystem: (key, active) => request(`/api/systems/built/${encodeURIComponent(key)}/active`, json("POST", { active })),
  deleteBuiltSystem: (key) => request(`/api/systems/built/${encodeURIComponent(key)}`, { method: "DELETE" }),
  submitBuiltSystem: (key, note) => request(`/api/systems/built/${encodeURIComponent(key)}/submit`, json("POST", { note })),
  withdrawBuiltSystem: (key) => request(`/api/systems/built/${encodeURIComponent(key)}/submit`, { method: "DELETE" }),
  createMySystem: (spec) => request("/api/systems/mine", json("POST", spec)),
  updateMySystem: (key, spec) => request(`/api/systems/mine/${encodeURIComponent(key)}`, json("PUT", spec)),
  deleteMySystem: (key) => request(`/api/systems/mine/${encodeURIComponent(key)}`, { method: "DELETE" }),
  activateMySystem: (key, active) =>
    request(`/api/systems/mine/${encodeURIComponent(key)}/active`, json("POST", { active })),
  submitMySystem: (key, note) => request(`/api/systems/mine/${encodeURIComponent(key)}/submit`, json("POST", { note })),
  withdrawMySystem: (key) => request(`/api/systems/mine/${encodeURIComponent(key)}/submit`, { method: "DELETE" }),
  importSubmission: (id, key, name) =>
    request(`/api/systems/submissions/${encodeURIComponent(id)}/import`, json("POST", { key, name: name || null })),
  declineSubmission: (id, note) =>
    request(`/api/systems/submissions/${encodeURIComponent(id)}/decline`, json("POST", { note })),
};
