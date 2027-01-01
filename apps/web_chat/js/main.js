/**
 * Application entry point: resolve the DOM, build the store, wire the parts.
 *
 * Every module below owns one concern and receives only the nodes and
 * callbacks it needs. This file is the single place where those wires are
 * visible, which is the point - the dependency graph should be readable in one
 * screen rather than inferred from imports scattered across the app.
 */

import { $, $$, h, icon } from "./lib/dom.js";
import { createStore } from "./lib/store.js";
import { createCoalescedRefresh } from "./lib/coalesce.js";
import { api } from "./net/api.js";
import { tokens } from "./lib/format.js";
import { readExecutionMemory, writeExecutionMemory } from "./lib/execution.js";
import { ChatController } from "./chat.js";
import { createAudioRecorder } from "./ui/audio-recorder.js";
import { AccountsDrawer } from "./accounts/admin.js";
import { monitorPageLifecycle, monitorServer } from "./net/server-monitor.js";
import { PasswordDrawer } from "./accounts/password.js";
import { PlanDrawer } from "./accounts/plan.js";
import { PersonalAgentsDrawer } from "./agents/drawer.js";
import { MemoryDrawer } from "./ui/memory-dialog.js";
import { SettingsDrawer } from "./settings/drawer.js";
import { ensureProfilesMenuEntry, initProfiles } from "./profiles/index.js";
import { createRoutePicker } from "./ui/route-picker.js";
import { createTargetPicker } from "./ui/target-picker.js";
import { createComposer } from "./ui/composer.js";
import { createNotebookPanel } from "./ui/notebook.js";
import { createModelMenu } from "./ui/model-menu.js";
import { createPolicySwitch } from "./ui/policy-switch.js";
import { createQueueTray } from "./ui/queue.js";
import { createConversationList } from "./ui/sidebar.js";
import { createAlerts } from "./ui/alerts.js";
import { createPilot, loadRatings, saveRating } from "./ui/pilot.js";
import { createRailShell, revealRail } from "./ui/rail.js";
import { createProjectContext, setActiveProject, storedProject, trackActiveProject } from "./ui/projects.js";
import { SpeechPlayer, synthesizeSentence } from "./ui/speech.js";
import { ICONS } from "./ui/icons.js";
import { createThemeToggle } from "./ui/theme.js";
import { toast } from "./ui/toast.js";
// Loaded for its side effect: turns #runtime-status into a polite live region.
import "./ui/overlay.js";
import { createTranscript } from "./ui/transcript.js";
import { bindBugReportTriggers, openBugReport } from "./ui/report-dialog.js";
import { openMigrationDialog, sourceConversationId } from "./ui/migration-dialog.js";
import { openShareDialog } from "./ui/share-dialog.js";
import { renderReferenceBanner } from "./ui/reference-banner.js";
import { renderEarlyBanner } from "./ui/early-banner.js";
import { openWorkspaceDialog } from "./ui/workspace-dialog.js";
import { setWorkspaceChat } from "./lib/workspace-links.js";
import { createWelcomeSystems } from "./ui/welcome.js";

const store = createStore({
  systems: [],
  /** `null` on either key means "let the router decide, per message". */
  systemKey: null,
  agentKey: null,
  defaultSystem: null,
  multiSystem: false,
  routingEnabled: false,
  conversations: [],
  // Projects: a metadata layer over chats (web_chat/js/ui/sidebar.js).
  projects: [],
  // The project new chats are created in (`null` = no project).
  activeProject: null,
  contextId: null,
  // The conversation the open branch belongs to: the rail's row.
  rootId: null,
  streaming: false,
  compacting: false,
  hasAgentContext: false,
  // The first Stop was sent; the agent is finishing its step.
  stopping: false,
  // The conversation ends with a turn that stopped early and can be continued.
  resumable: false,
  // The target's `metadata.migration` record: a reference-only chat points at
  // the old conversation it was bootstrapped from (ui/reference-banner.js).
  reference: null,
  // Messages waiting for the agent (web_chat/delivery.py).
  queue: [],
  workspacePath: "",
  // The directory chosen for the chat on screen; null is the server's workspace.
  chatWorkspace: null,
  // The chat has messages: its directory no longer changes (ui/workspace-dialog.js).
  workspaceLocked: false,
  chooseWorkspace: false,
  isolated: false,
  // The signed-in user ({id, username, role}); `accounts` is false on a one-user server.
  user: null,
  // Админские поверхности (Tasks, Map, My agents, сводка пилота).
  isAdmin: false,
  // Пилот: знакомство уже пройдено (bootstrap.pilot.seen).
  pilotSeen: false,
  // The one-time notice of the site's early version (ui/early-banner.js).
  showEarlyNotice: false,
  accounts: false,
  // The server lets this user build agents of their own.
  personalAgents: false,
  // The server offers voice (voice.enabled); off, no voice control is shown.
  voice: false,
  reviews: false,
  uploads: { enabled: false, max_file_mb: 32768, max_files: 10 },
  // The action policy's filters ({default, approvals, filters}); null when off.
  policy: null,
  // The filter the user picked (ui/policy-switch.js).
  policyFilter: null,
  // Where the chat's tools act (ui/target-picker.js): "cloud", the server, or
  // "device:<id>" - one of the user's computers - with the folder it works in.
  executionTarget: "cloud",
  // The folder last chosen on each target (lib/execution.js). A chat has its
  // own choice in its metadata; this is what a chat that has none - a new one -
  // starts with, so "New chat" no longer drops the user back onto the server.
  executionWorkdirs: {},
  // The folder of the target on screen: `executionWorkdirs[executionTarget]`,
  // the chat's own when it is new information, else the device's own folder.
  executionWorkdir: "",
  // The devices a chat may switch to, as the server reports them when connected.
  devices: [],
});

const WORK_MODE_KEY = "grid.chat.work-mode";
const readWorkMode = () => {
  try {
    return globalThis.localStorage?.getItem(WORK_MODE_KEY) === "combined" ? "combined" : "segmented";
  } catch {
    return "segmented";
  }
};

const CHILD_MESSAGES_OUTSIDE_KEY = "grid.chat.child-messages-outside";
const readChildMessagesOutside = () => {
  try {
    return globalThis.localStorage?.getItem(CHILD_MESSAGES_OUTSIDE_KEY) !== "0";
  } catch {
    return true;
  }
};

/** Icon-only buttons declare their glyph in markup; fill them in one pass. */
function paintIcons(scope = document) {
  for (const node of $$("[data-icon]", scope)) {
    node.prepend(icon(ICONS[node.dataset.icon] ?? ICONS.chevron, { size: Number(node.dataset.iconSize) || 16 }));
    delete node.dataset.icon;
  }
}

/**
 * The rail's list, asked for from many places at once (a page load, an opened
 * chat, a started turn). One request at a time, with the calls that arrive
 * while it runs merged into a single follow-up (lib/coalesce.js) - and that
 * follow-up keeps a refresh after a mutation from being swallowed.
 */
const refreshConversationList = createCoalescedRefresh(() => api.listConversations(), {
  apply: (conversations) => store.set({ conversations }),
  onError: (error) => console.warn("Could not list conversations", error),
  // The list belongs to the signed-in user: an answer that lands after another
  // account was chosen is that account's rail, not this one's.
  scope: () => store.get().user?.id ?? null,
});

async function refreshConversations() {
  await refreshConversationList();
}

/** Projects live on the server; an older server without the routes leaves the rail plain. */
async function refreshProjects() {
  try {
    const { projects } = await api.projects();
    const list = projects ?? [];
    store.set({ projects: list });
    // A project deleted under the choice: fall back to "no project".
    const active = store.get().activeProject;
    if (active && !list.some((project) => project.id === active)) setActiveProject(store, null);
  } catch (error) {
    console.warn("Could not list projects", error);
  }
}

/**
 * Apply a selection and, when it names a concrete agent, warm it server-side so
 * the first message does not pay for model and tool startup. An `auto`
 * selection has nothing to warm - the agent is not known until a message lands.
 */
async function selectRoute({ systemKey = null, agentKey = null }) {
  // A system of one agent is that agent: there is nothing for routing to pick.
  const system = store.get().systems.find((item) => item.key === systemKey);
  if (system && !agentKey && system.agents?.length === 1) agentKey = system.agents[0].key;
  store.set({ systemKey, agentKey });
  if (!agentKey) return;
  try {
    await api.prepareAgent(systemKey, agentKey);
  } catch (error) {
    toast(`Could not prepare ${agentKey}: ${error.message}`, { tone: "error" });
  }
}

function bindShortcuts({ composer, search }) {
  document.addEventListener("keydown", (event) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName ?? "");
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      if (document.body.classList.contains("rail-collapsed")) revealRail();
      search.focus();
      return;
    }
    if (event.key === "/" && !typing) {
      event.preventDefault();
      composer.focus();
    }
  });
}

async function boot() {
  paintIcons();
  // The bug button in the rail's head, the account menu's item and anything
  // else marked `data-bug-report` open the one report dialog (ui/report-dialog.js).
  bindBugReportTriggers();

  // Where the page was left: the target the user last chose and the folder of
  // each device they chose it in (lib/execution.js). A conversation carries its
  // own choice and paints over this as soon as it opens; this is what a page
  // that lands on "New chat" - and a reload - starts on, instead of the server.
  const rememberedExecution = readExecutionMemory();
  if (rememberedExecution) {
    store.set({
      executionTarget: rememberedExecution.target,
      executionWorkdirs: rememberedExecution.workdirs,
      executionWorkdir: rememberedExecution.workdirs[rememberedExecution.target] ?? "",
    });
  }

  const speech = new SpeechPlayer({
    synthesize: synthesizeSentence,
    onState: (id, state, error) => {
      transcript.setSpeechState(id, state);
      if (state === "error") toast(error?.message ?? "Could not play the answer", { tone: "error" });
    },
  });
  // The voice loop pauses and resumes playback for barge-in; it must talk to
  // the same player the messages do, so there is only ever one voice speaking.
  globalThis.GridSpeech = speech;

  // Пилот: пять слайдов знакомства (после grid:profile-ready) и повторы из More.
  const pilot = createPilot({
    getAdmin: () => store.get().isAdmin,
    onSeen: () => store.set({ pilotSeen: true }),
  });

  let workMode = readWorkMode();
  let childMessagesOutside = readChildMessagesOutside();
  const transcript = createTranscript({
    container: $("#chat-scroll"),
    emptyState: $("#welcome"),
    jumpButton: $("#jump-latest"),
    executionMode: workMode,
    onExecutionModeToggle: () => {
      workMode = workMode === "combined" ? "segmented" : "combined";
      try { globalThis.localStorage?.setItem(WORK_MODE_KEY, workMode); } catch { /* Storage is optional. */ }
      transcript.setExecutionMode(workMode);
    },
    childMessagesOutside,
    onChildMessagesOutsideToggle: () => {
      childMessagesOutside = !childMessagesOutside;
      try { globalThis.localStorage?.setItem(CHILD_MESSAGES_OUTSIDE_KEY, childMessagesOutside ? "1" : "0"); } catch { /* Storage is optional. */ }
      transcript.setChildMessagesOutside(childMessagesOutside);
    },
    onEditMessage: (edited) => void chat.editMessage(edited),
    onRetryMessage: (target) => void chat.retryMessage(target),
    onSwitchVersion: (contextId) => void chat.switchVersion(contextId),
    onDeleteMessage: (target) => void chat.deleteMessage(target),
    onForkMessage: (id) => void chat.forkAt(id),
    onRestoreCheckpoint: (checkpoint) => void chat.restoreCheckpoint(checkpoint),
    onSpeakMessage: (id) => chat.toggleSpeech(id),
    onReportMessage: ({ id }) => {
      openBugReport({ contextId: store.get().contextId, messageId: id });
    },
    onRateMessage: ({ id, rating }) => {
      const contextId = store.get().contextId;
      if (!contextId) return;
      saveRating(contextId, id, rating).catch((error) => {
        toast(`Не удалось сохранить оценку: ${error.message}`, { tone: "error" });
        void refreshRatings(contextId);
      });
    },
    onContinue: () => chat.continueTurn(),
    onContinueInNewChat: () => void chat.continueInNewChat(),
    // A presented interface (js/ui/ui-block.js): its local sorting/selection is
    // kept on the message without a model call; a button becomes a normal turn.
    onUiSave: ({ messageId, uiId, values, stateRevision, requestId }) =>
      api.saveUiState(store.get().contextId, messageId, uiId, {
        values,
        state_revision: stateRevision,
        request_id: requestId,
      }),
    onUiSubmit: (fields) => chat.submitUiAction(fields),
  });

  const chat = new ChatController({
    store,
    transcript,
    onConversationsChanged: refreshConversations,
    speech,
    voice: globalThis.VoiceUI,
  });

  // A reference-only chat keeps its source visible: read and copy there, paste
  // into a new request here. It is never imported or replayed (core/migration.py).
  renderReferenceBanner({
    container: $("#reference-banner"),
    migration: store.get().reference,
    conversations: store.get().conversations,
  });
  store.watch(["reference", "conversations"], ({ reference, conversations }) => {
    renderReferenceBanner({ container: $("#reference-banner"), migration: reference, conversations });
  });

  // The early-version notice: shown once per user, recorded by the server the
  // moment it is on screen (ui/early-banner.js).
  const earlyBanner = () =>
    renderEarlyBanner({ container: $("#early-banner"), shown: store.get().showEarlyNotice, store });
  earlyBanner();
  store.watch(["showEarlyNotice"], earlyBanner);

  const composer = createComposer({
    input: $("#composer-input"),
    sendButton: $("#send"),
    stopButton: $("#stop"),
    deliverySelect: $("#delivery"),
    continueButton: $("#continue"),
    attachButton: $("#attach"),
    audioButton: $("#audio-message"),
    tools: $("#composer-tools"),
    fileInput: $("#composer-files"),
    tray: $("#composer-tray"),
    store,
    // Блокнот ждёт принятия именно этого сообщения (routed нового хода или
    // delivery+queue во время работы). Колбэки пробрасываются и для обычной
    // текстовой отправки, иначе локальный черновик разойдётся с отправленным.
    onSend: (text, images, delivery, ack = null) => chat.send(text, {
      images,
      delivery,
      onAccepted: ack?.onAccepted ?? null,
      onRefused: ack?.onRefused ?? null,
    }),
    onStop: () => chat.stop(),
    onContinue: () => chat.continueTurn(),
  });

  // Панель блокнота: лист уезжает обычной картинкой штатной отправкой
  // композера, но черновик (текст + штрихи) снимается только по принятию
  // сообщения контроллером чата. Миниатюры готовых листов живут в лотке
  // композера рядом с файлами; отдельного обзора у панели нет.
  createNotebookPanel({
    container: $("#notebook"),
    openButton: $("#notebook-open"),
    store,
    composer,
  });

  // Меню модели создаётся ниже; запись звука гасит его через эту ссылку.
  let modelMenu = null;

  // One-shot voice input is *transcribed into the composer*, never sent as raw
  // audio: the reader sees the words, can fix them, and sends the message
  // themselves with Send / Enter. VoiceUI retains its independent continuous
  // command microphone.
  const audioButton = $("#audio-message");
  const recordingBar = $("#audio-recording");
  const recordingLabel = recordingBar?.querySelector(".composerRecording__label") ?? null;
  const recordingTime = $("#audio-recording-time");
  const audioCancel = $("#audio-cancel");
  const composerRoot = $(".composer");
  let recordingTimer = null;
  let transcribing = false;
  let audioRecorder = null;

  /** The composer bar: recording, or waiting for the speech recognizer. */
  const paintRecordingBar = (recording) => {
    const busy = Boolean(recording) || transcribing;
    composerRoot.classList.toggle("is-recording", busy);
    recordingBar.hidden = !busy;
    // Mid-transcription there is nothing to cancel: the request is already out.
    if (audioCancel) audioCancel.hidden = !recording;
    if (recordingLabel) {
      recordingLabel.textContent = recording ? "Recording voice message" : "Transcribing voice message…";
    }
    if (recordingTime) recordingTime.hidden = !recording;
  };

  // Leave the busy state and put the input back on screen. Called before the
  // words are written into it: while the recording bar replaces the field the
  // field has no layout, and a textarea filled off screen cannot size itself.
  const endTranscription = () => {
    if (!transcribing) return;
    transcribing = false;
    store.set({ transcribing });
    paintRecordingBar(audioRecorder?.recording);
  };

  /**
   * Recognize one recording and put the words in the composer. Nothing reaches
   * the agent until the user presses Send.
   * @param {ArrayBuffer} wavBuffer mono PCM16 WAV from the recorder
   */
  const transcribeRecording = async (wavBuffer) => {
    if (!wavBuffer) return;
    transcribing = true;
    store.set({ transcribing });
    paintRecordingBar(false);
    composer.refresh();
    try {
      const result = await api.transcribeAudio(wavBuffer);
      const text = String(result?.text ?? "").trim();
      if (!text) {
        toast("No speech was recognized in the recording.", { tone: "error" });
        return;
      }
      endTranscription();
      // Append to whatever the reader had typed: dictation adds to a draft.
      const draft = composer.value.trimEnd();
      composer.setValue(draft ? `${draft} ${text}` : text);
      composer.focus();
    } catch (error) {
      toast(error?.message ?? "Speech recognition failed", { tone: "error" });
    } finally {
      endTranscription();
      composer.refresh();
    }
  };

  audioRecorder = createAudioRecorder({
    onSend: (_url, wavBuffer) => transcribeRecording(wavBuffer),
    onState: (recording) => {
      clearInterval(recordingTimer);
      recordingTimer = null;
      if (recording) {
        $("#composer-tools").open = false;
        modelMenu?.close();
        const started = Date.now();
        const updateTime = () => {
          const seconds = Math.floor((Date.now() - started) / 1000);
          if (recordingTime) {
            recordingTime.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
          }
        };
        updateTime();
        recordingTimer = setInterval(updateTime, 1000);
      }
      paintRecordingBar(recording);
      if (audioButton) {
        audioButton.setAttribute("aria-pressed", String(recording));
        audioButton.title = recording ? "Stop and transcribe voice message" : "Record voice message";
        audioButton.setAttribute("aria-label", audioButton.title);
        audioButton.replaceChildren(icon(recording ? ICONS.check : ICONS.mic));
      }
      composer.refresh();
    },
    onError: (error) => toast(error?.message ?? "Could not record audio", { tone: "error" }),
  });
  audioButton?.addEventListener("click", () => {
    if (audioRecorder.recording) void audioRecorder.stop();
    else {
      window.VoiceUI?.cleanup();
      void audioRecorder.start();
    }
  });
  $("#audio-cancel")?.addEventListener("click", () => { audioRecorder.cancel(); audioButton.focus(); });
  window.addEventListener("pagehide", () => audioRecorder.cancel());
  store.watch(["contextId", "streaming", "compacting", "restartPending"], () => {
    if (audioRecorder.recording) audioRecorder.cancel();
  });
  composerRoot.addEventListener("click", (event) => {
    if (event.target.closest("#voice-open-btn") && audioRecorder.recording) audioRecorder.cancel();
  });

  createPolicySwitch({
    select: $("#policy-filter"),
    store,
    onChange: (filter) => chat.setPolicyFilter(filter),
  });
  // A call held for the user's permission, from its row in the trace (ui/reasoning.js).
  document.addEventListener("policy-review", (event) => {
    const { approvalId, approve, remember } = event.detail;
    chat.answerReview(approvalId, { approve, remember });
  });

  createQueueTray({
    container: $("#queue-tray"),
    store,
    onSendNow: (item) => void chat.sendQueued(item),
    onDrop: (item) => void chat.dropQueued(item),
  });

  createConversationList({
    container: $("#chat-list"),
    searchInput: $("#chat-search"),
    store,
    // "+" on a project: a new chat in it (the rail made it the active project).
    onNewChat: async () => {
      document.body.classList.remove("rail-open");
      await chat.startConversation();
      composer.focus();
    },
    onSelect: async (contextId, options = {}) => {
      closeRail();
      try {
        await chat.openConversation(contextId, options);
      } catch (error) {
        toast(`Could not load chat: ${error.message}`, { tone: "error" });
      }
    },
    onRename: async (contextId, title) => {
      try {
        await chat.renameConversation(contextId, title);
      } catch (error) {
        toast(error.message, { tone: "error" });
      }
    },
    onDelete: async (contextId) => {
      try {
        await chat.deleteConversation(contextId);
      } catch (error) {
        toast(error.message, { tone: "error" });
      }
    },
    onShare: (conversation) => {
      openShareDialog({ conversation });
    },
    onMoveToProject: async (contextId, projectId) => {
      try {
        await api.setConversationProject(contextId, projectId);
        await refreshConversations();
      } catch (error) {
        toast(`Could not move chat: ${error.message}`, { tone: "error" });
      }
    },
    onReferenceCopy: async (conversation) => {
      closeRail();
      const sourceId = sourceConversationId(conversation);
      try {
        // The dry run writes nothing; its report is what the owner confirms.
        const report = await api.migrationPreview(sourceId);
        openMigrationDialog({
          report,
          sourceTitle: conversation.title,
          apply: (token) => api.migrationApply(sourceId, token),
          onOpened: async (contextId) => {
            await refreshConversations();
            await chat.openConversation(contextId);
            toast(
              "Reference-only chat created. The old history is in the source chat, not imported here.",
              { tone: "success", timeout: 7000 },
            );
          },
        });
      } catch (error) {
        toast(`Could not prepare the reference-only copy: ${error.message}`, { tone: "error" });
      }
    },
    onCreateProject: async (title, description = "") => {
      try {
        const project = await api.createProject({ title, description });
        await refreshProjects();
        return project;
      } catch (error) {
        toast(`Could not create project: ${error.message}`, { tone: "error" });
        return null;
      }
    },
    onCreateSubproject: async (parentId, { title, description = "" }) => {
      try {
        const project = await api.createProject({ title, description, parent_id: parentId });
        await refreshProjects();
        return project;
      } catch (error) {
        toast(`Could not create sub-project: ${error.message}`, { tone: "error" });
        return null;
      }
    },
    onUpdateProject: async (id, patch) => {
      try {
        await api.updateProject(id, patch);
        await refreshProjects();
      } catch (error) {
        toast(`Could not update project: ${error.message}`, { tone: "error" });
        throw error;
      }
    },
    onDeleteProject: async (id) => {
      try {
        await api.deleteProject(id);
        if (store.get().activeProject === id) setActiveProject(store, null);
        await refreshProjects();
        await refreshConversations();
      } catch (error) {
        toast(`Could not delete project: ${error.message}`, { tone: "error" });
        throw error;
      }
    },
  });

  // "in <project>" under New chat: where a new chat starts.
  createProjectContext({ node: $("#project-context"), store });
  // The rail's fold button and its bottom menus (More, the account's).
  createRailShell({
    collapse: $("#rail-collapse"),
    more: $("#rail-more"),
    moreMenu: $("#rail-more-menu"),
    account: $("#account-button"),
    accountMenu: $("#account-menu"),
    accountName: $("#account-name"),
    avatar: $("#account-avatar"),
  });

  // Agents keep working in chats that are not on screen; poll while any is
  // running so their spinners stop when they finish - and so a call that waits
  // for the user's approval, or an answer that arrived by itself, is announced
  // in the page and by the browser (ui/alerts.js).
  setInterval(() => {
    if (store.get().conversations.some((conversation) => conversation.active)) void refreshConversations();
  }, 4000);
  /** Show a chat a click elsewhere asked for: a toast's button, a notification. */
  const openChat = async (contextId) => {
    closeRail();
    try {
      await chat.openConversation(contextId);
    } catch (error) {
      toast(`Could not load chat: ${error.message}`, { tone: "error" });
    }
  };
  createAlerts({ store, onOpen: openChat });
  // A notification clicked while another page of Grid was already open asks
  // this one to show its chat instead of opening a second window (web_chat/sw.js).
  navigator.serviceWorker?.addEventListener("message", (event) => {
    if (event.data?.type === "grid:open-chat" && event.data.contextId) void openChat(event.data.contextId);
  });

  createRoutePicker({
    button: $("#route-chip"),
    nameNode: $("#route-name"),
    metaNode: $("#route-meta"),
    popover: $("#route-popover"),
    systemList: $("#system-list"),
    agentList: $("#agent-list"),
    agentHeading: $("#agent-heading"),
    store,
    onChange: selectRoute,
  });
  createWelcomeSystems({ container: $("#welcome-systems"), store, onChange: selectRoute });

  // Where the chat's work happens: this server, or one of the user's computers
  // and a folder on it (web_chat/devices_api.py, core/devices/execution.py).
  createTargetPicker({
    nodes: {
      button: $("#target-chip"),
      nameNode: $("#target-name"),
      metaNode: $("#target-meta"),
      popover: $("#target-popover"),
      list: $("#target-list"),
      connectSection: $("#target-connect"),
      connectLinux: $("#target-connect-linux"),
      connectWindows: $("#target-connect-windows"),
      connectWindowsCmd: $("#target-connect-windows-cmd"),
      copyLinux: $("#target-copy-linux"),
      copyWindows: $("#target-copy-windows"),
      copyWindowsCmd: $("#target-copy-windows-cmd"),
      folder: {
        button: $("#workdir-chip"),
        nameNode: $("#workdir-name"),
        popover: $("#workdir-popover"),
        up: $("#workdir-up"),
        path: $("#workdir-path"),
        copy: $("#workdir-copy"),
        hint: $("#workdir-hint"),
        reload: $("#workdir-reload"),
        use: $("#workdir-use"),
        bookmarks: $("#workdir-bookmarks"),
        list: $("#workdir-list"),
        newForm: $("#workdir-new-form"),
        newInput: $("#workdir-new"),
        pathForm: $("#workdir-path-form"),
        pathInput: $("#workdir-input"),
        status: $("#workdir-status"),
      },
    },
    store,
    api,
    onChange: (selection) => chat.setExecutionTarget(selection),
    onCopied: (message) => toast(message),
  });
  // The memory the picker reads first: the target the user left the page on and
  // the folder of every device they chose it in survive the reload
  // (lib/execution.js; a chat's own choice still travels in its metadata).
  store.watch(["executionTarget", "executionWorkdirs"], (state) => writeExecutionMemory(state));

  createThemeToggle($("#theme-toggle"));

  const settings = new SettingsDrawer(
    {
      drawer: $("#settings"),
      backdrop: $("#settings-backdrop"),
      closeButton: $("#settings-close"),
      saveButton: $("#settings-save"),
      reloadButton: $("#settings-reload"),
      resetButton: $("#settings-reset"),
      status: $("#settings-status"),
      title: $("#settings-title"),
      subtitle: $("#settings-subtitle"),
      files: $("#settings-files"),
      tabs: $("#settings-tabs"),
      body: $("#settings-body"),
    },
    { onSaved: reloadRuntime },
  );

  // Меню модели — отдельная кнопка в баре композера рядом с «+»: открывается
  // без панели вложений, а с ней взаимно исключается (открытие одного
  // закрывает другое). Постоянная цепочка агента открывается во вкладке
  // настроек Model chains.
  modelMenu = createModelMenu({
    button: $("#model-menu-button"),
    currentNode: $("#model-menu-current"),
    container: $("#model-menu"),
    store,
    api,
    onEditChain: ({ systemKey, agentKey }) => {
      void settings
        .openModelChains(systemKey, agentKey)
        .catch((error) => toast(error.message, { tone: "error" }));
    },
    onOpen: () => {
      $("#composer-tools").open = false;
    },
  });
  $("#composer-tools").addEventListener("toggle", () => {
    if ($("#composer-tools").open) modelMenu.close();
  });

  const personalAgents = new PersonalAgentsDrawer(
    {
      drawer: $("#agents"),
      backdrop: $("#agents-backdrop"),
      closeButton: $("#agents-close"),
      newButton: $("#agents-new"),
      list: $("#agents-list"),
      editor: $("#agents-editor"),
      status: $("#agents-status"),
      saveButton: $("#agents-save"),
      deleteButton: $("#agents-delete"),
    },
    { onChanged: reloadRuntime },
  );

  const memory = new MemoryDrawer(
    {
      drawer: $("#memory"),
      backdrop: $("#memory-backdrop"),
      closeButton: $("#memory-close"),
      syncButton: $("#memory-sync"),
      newButton: $("#memory-new"),
      status: $("#memory-status"),
      backend: $("#memory-backend"),
      counts: $("#memory-counts"),
      budget: $("#memory-budget"),
      tabs: $("#memory-tabs"),
      scope: $("#memory-scope"),
      stale: $("#memory-stale"),
      search: $("#memory-search"),
      previewButton: $("#memory-preview-toggle"),
      preview: $("#memory-preview"),
      previewText: $("#memory-preview-text"),
      list: $("#memory-list"),
      editor: $("#memory-editor"),
    },
    {
      getContextId: () => store.get().contextId,
      onChanged: ({ overview, config }) => {
        // The rail button shows whether memory is live, and warns about STALE records.
        const dot = $("#memory-indicator");
        dot.dataset.state = overview?.healthy === false ? "error" : (overview?.stale_count ?? 0) > 0 ? "stale" : config?.enabled_in_config ? "on" : "local";
        $("#open-memory").title = `Agent memory · ${config?.backend ?? "?"} · ${overview?.total ?? 0} records${overview?.stale_count ? ` · ${overview.stale_count} STALE` : ""}`;
      },
    },
  );

  const accountsAdmin = new AccountsDrawer(
    {
      drawer: $("#admin"),
      backdrop: $("#admin-backdrop"),
      closeButton: $("#admin-close"),
      refreshButton: $("#admin-refresh"),
      restartButton: $("#admin-restart"),
      serverStatus: $("#admin-server-status"),
      build: $("#admin-build"),
      reviews: $("#admin-reviews"),
      users: $("#admin-users"),
      invites: $("#admin-invites"),
      inviteForm: $("#admin-invite-form"),
      created: $("#admin-invite-created"),
      status: $("#admin-status"),
      perf: $("#admin-perf"),
    },
    { currentUser: () => store.get().user },
  );
  const password = new PasswordDrawer({
    drawer: $("#password"),
    backdrop: $("#password-backdrop"),
    closeButton: $("#password-close"),
    form: $("#password-form"),
    status: $("#password-status"),
  });

  const plan = new PlanDrawer({
    drawer: $("#plan"),
    backdrop: $("#plan-backdrop"),
    closeButton: $("#plan-close"),
    body: $("#plan-body"),
    status: $("#plan-status"),
    openButton: $("#open-plan"),
  });
  plan.start();

  // Профили моделей: GET/PUT /api/model-profiles и событие grid:profile-ready.
  const profiles = initProfiles();

  // -- chrome ------------------------------------------------------------
  // Beside the chat on a wide screen, a folded rail comes back; on a narrow one it slides over.
  const openRail = () => revealRail();
  const closeRail = () => document.body.classList.remove("rail-open");
  // Постоянный вход в Model profiles в More: создаётся из DOM JS и не зависит
  // от плана/Vault (кнопка #open-plan появляется только после успешного /api/plan).
  const profilesEntry = ensureProfilesMenuEntry({
    menu: $("#rail-more-menu"),
    onClick: () => {
      closeRail();
      void profiles.open();
    },
  });
  if (profilesEntry) paintIcons(profilesEntry);
  $("#toggle-rail").addEventListener("click", openRail);
  $("#sidebar-scrim").addEventListener("click", closeRail);
  $("#open-settings").addEventListener("click", () => settings.open());
  $("#compact-context").addEventListener("click", async () => {
    try {
      const result = await chat.compactContext();
      const count = (value) => Number(value).toLocaleString();
      toast(`Context compacted: ≈${count(result.tokens_before)} → ${count(result.tokens_after)} tokens.`, { tone: "success", timeout: 6000 });
    } catch (error) {
      // `compactContext` already told the reader in chat if it could; say it
      // only when it could not (a thrown before-handling guard, say).
      if (!error?.notified) toast(error.message, { tone: "error" });
    }
  });
  $("#open-usage").addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const usageWindow = window.open("/usage", "grid-usage", "popup,width=1280,height=900,resizable=yes,scrollbars=yes");
    if (usageWindow) {
      usageWindow.opener = null;
      usageWindow.focus();
      event.preventDefault();
    }
  });
  $("#open-memory").addEventListener("click", () => {
    closeRail();
    memory.open();
  });
  $("#open-agents").addEventListener("click", () => {
    closeRail();
    personalAgents.open();
  });
  $("#open-admin").addEventListener("click", () => {
    closeRail();
    accountsAdmin.open();
  });
  $("#open-plan").addEventListener("click", () => {
    closeRail();
    plan.open();
  });
  $("#open-password").addEventListener("click", () => {
    closeRail();
    password.open();
  });
  $("#sign-out").addEventListener("click", async () => {
    await api.signOut();
    location.replace("/login");
  });

  for (const button of [$("#new-chat"), $("#new-chat-top")]) {
    button.addEventListener("click", async () => {
      closeRail();
      await chat.startConversation();
      composer.focus();
    });
  }

  for (const chip of $$("[data-prompt]")) {
    chip.addEventListener("click", () => composer.setValue(chip.dataset.prompt));
  }

  const shownWorkspace = ({ chatWorkspace, workspacePath }) => chatWorkspace || workspacePath;
  // The pill opens the workspace chooser; it never prints the path. It only
  // appears where a choice is offered, and only while the tools act on this
  // server: on a device the folder chip answers, and the server's own
  // `/data/users/<id>/workspace` was there all the same - a path that was not
  // where anything ran.
  $("#workspace-pill").addEventListener("click", () => {
    const state = store.get();
    if (!state.chooseWorkspace) return;
    openWorkspaceDialog({
      current: shownWorkspace(state),
      started: state.workspaceLocked,
      choose: (path) => chat.chooseWorkspace(path),
    });
  });

  bindShortcuts({ composer, search: $("#chat-search") });

  // -- data --------------------------------------------------------------
  async function reloadRuntime() {
    const bootstrap = await api.bootstrap();
    const single = bootstrap.multi_system ? null : bootstrap.default_system;
    store.set({
      systems: bootstrap.systems ?? [],
      defaultSystem: bootstrap.default_system ?? null,
      multiSystem: Boolean(bootstrap.multi_system),
      routingEnabled: Boolean(bootstrap.routing_enabled),
      // With a single system there is nothing to route between, so pin it and
      // leave only the agent on `auto`.
      systemKey: store.get().systemKey ?? single,
      workspacePath: bootstrap.workspace_path ?? "",
      chooseWorkspace: Boolean(bootstrap.choose_workspace),
      isolated: Boolean(bootstrap.isolation_enabled),
      contextId: store.get().contextId ?? bootstrap.current_context_id ?? null,
      user: bootstrap.user ?? null,
      // The server keeps the flag in its database, so the notice shows once
      // and never again - not on another browser either.
      showEarlyNotice: Boolean(bootstrap.showEarlyNotice ?? bootstrap.user?.show_early_notice),
      accounts: Boolean(bootstrap.accounts),
      isAdmin: Boolean(bootstrap.is_admin ?? bootstrap.user?.role === "admin"),
      pilotSeen: Boolean(bootstrap.pilot?.seen),
      personalAgents: Boolean(bootstrap.personal_agents),
      systemsPage: Boolean(bootstrap.systems_page),
      voice: Boolean(bootstrap.voice),
      reviews: Boolean(bootstrap.reviews),
      uploads: bootstrap.uploads ?? { enabled: false, max_file_mb: 32768, max_files: 10 },
      policy: bootstrap.policy ?? null,
    });
    await refreshConversations();
    await refreshProjects();
    // Знакомство: bootstrap уже знает, пройдено ли; показать после profile-ready.
    pilot.update({
      seen: Boolean(bootstrap.pilot?.seen),
      admin: Boolean(bootstrap.is_admin ?? bootstrap.user?.role === "admin"),
    });
  }

  async function refreshRatings(contextId) {
    if (!contextId) { transcript.setRatings?.({}); return; }
    try {
      transcript.setRatings?.(await loadRatings(contextId));
    } catch { /* оценки — необязательная деталь */ }
  }

  // Who is signed in, on a server with accounts. Configuration is open to
  // everyone: an admin edits the server's files where they live, everyone else
  // edits their own version of a preset (web_chat.user_settings).
  store.subscribe(({ user, accounts, isAdmin, personalAgents: ownAgents, reviews, systemsPage }) => {
    $("#account").hidden = !accounts;
    // Tasks and Map — админские поверхности; не-админу не показываем входы.
    const tasksLink = $("#open-tasks");
    if (tasksLink) tasksLink.hidden = !isAdmin;
    const gridLink = $("#open-grid");
    if (gridLink) gridLink.hidden = !isAdmin;
    $("#account-name").textContent = user?.username ?? "";
    // The change-password form names its account, so no other field is taken for the username.
    $("#password-username").value = user?.username ?? "";
    $("#open-settings").hidden = false;
    $("#open-admin").hidden = !accounts || user?.role !== "admin";
    $("#open-agents").hidden = !ownAgents;
    $("#open-reviews").hidden = !reviews || user?.role !== "admin";
    $("#open-systems").hidden = !systemsPage;
    // The timeline is the operator's local tool (grid-timeline), not the site's.
    $("#open-timeline").hidden = accounts;
  });

  // The user's own use of this server - today's turns and tokens under the
  // account name, all-time behind them - refreshed as each turn settles.
  const accountUsage = $("#account-usage");
  const accountUsageText = (usage) => {
    const spent = (day) => (day?.tokens_in ?? 0) + (day?.tokens_out ?? 0);
    const today = usage?.today ?? {};
    const total = usage?.total ?? {};
    const line = [`Today: ${today.turns ?? 0} turns · ${tokens(spent(today)) || "0"} tokens`];
    if (spent(total) > 0) line.push(`${tokens(spent(total))} all-time`);
    return line.join(" · ");
  };
  const refreshAccountUsage = async () => {
    if (!store.get().accounts) return;
    try {
      accountUsage.textContent = accountUsageText(await api.usage());
    } catch {
      accountUsage.textContent = ""; // signed out, or the server said no
    }
  };
  document.addEventListener("grid:turn-settled", refreshAccountUsage);
  void refreshAccountUsage();

  store.subscribe(({ chatWorkspace, chooseWorkspace, executionTarget, isolated, streaming, compacting, hasAgentContext, contextId, restartPending, serverUnavailable }) => {
    // Isolation says nothing while the chat is idle: on this server it is
    // simply how things run, so the label stays quiet instead of naming it.
    const label = serverUnavailable ? "Reconnecting to server…" : restartPending ? "Server restarting · waiting for saved steps" : compacting ? "Compacting context…" : streaming ? "Working" : isolated ? "" : "Local runtime";
    $("#runtime-status").textContent = label;
    $("#runtime-status").dataset.state = streaming || compacting ? "busy" : "ready";
    $("#compact-context").disabled = !contextId || !hasAgentContext || streaming || compacting || Boolean(restartPending);
    $("#compact-context").setAttribute("aria-busy", String(compacting));
    $("#compact-context .compactLabel").textContent = compacting ? "Compacting…" : "Compact context";
    const onServer = !executionTarget || executionTarget === "cloud";
    const pill = $("#workspace-pill");
    pill.hidden = !(chooseWorkspace && onServer);
    pill.textContent = "Workspace";
    pill.title = "Working folder of this chat: choose another";
    pill.dataset.chosen = String(Boolean(chatWorkspace));
    setWorkspaceChat(contextId);
  });

  await reloadRuntime();
  // Первый вход: сначала рабочий выбор профиля и подключение, слайды
  // знакомства ждут события grid:profile-ready и не открываются заранее.
  await profiles.ready;
  if (profiles.state.snapshot && !store.get().pilotSeen && !profiles.isReady()) {
    profiles.open();
    const leaveOnboarding = () => {
      window.removeEventListener("grid:profile-ready", leaveOnboarding);
      profiles.close();
    };
    window.addEventListener("grid:profile-ready", leaveOnboarding);
  }
  void refreshRatings(store.get().contextId);
  store.watch(["contextId"], ({ contextId }) => { void refreshRatings(contextId); });
  // A chat opened straight from the address bar: which device it works on, and
  // the devices it may switch to, are the server's to say.
  if (store.get().contextId) void chat.refreshExecutionTarget();
  document.addEventListener("grid:server-status", ({ detail }) => {
    store.set({ restartPending: ["preparing", "restarting"].includes(detail.phase), serverUnavailable: false });
  });
  // Watching the server is what tells the page an instance changed under it,
  // so it must stop while the page is away - but only when it is really gone:
  // a page kept in the back/forward cache comes back as it was (net/server-monitor.js).
  monitorPageLifecycle(() => monitorServer({
    read: () => store.get().user?.role === "admin" ? api.adminServer() : api.serverStatus(),
    onStatus: (detail) => document.dispatchEvent(new CustomEvent("grid:server-status", { detail })),
    onRestart: () => chat.reconnectAfterRestart(),
    onUnavailable: () => store.set({ restartPending: true, serverUnavailable: true }),
  }));
  // "Open in chat" on the systems page: a new chat with that system pinned.
  const params = new URLSearchParams(location.search);
  // "Edit in Settings" on the systems page: the drawer opens on that system.
  const settingsParam = params.get("settings");
  const pinned = params.get("system");
  const conversationParam = params.get("conversation");
  // Прямая ссылка на сообщение из поиска: /?conversation=<id>&message=<id>.
  const messageParam = params.get("message");
  const taskParam = params.get("task");
  // ?project=<id>, or the project remembered from last time, is active on a
  // plain visit: the rail filters to it and "New chat" starts in it. A deep
  // link to a chat or a system carries its own context instead.
  if (!pinned && !conversationParam) {
    const wanted = params.get("project") || storedProject();
    if (wanted && store.get().projects.some((project) => project.id === wanted)) {
      store.set({ activeProject: wanted });
    }
  }
  const [latest] = store.get().conversations;
  if (settingsParam) {
    history.replaceState(null, "", "/");
    void settings.open(settingsParam);
  }
  if (pinned && store.get().systems.some((system) => system.key === pinned)) {
    history.replaceState(null, "", "/");
    store.set({ systemKey: pinned, agentKey: null });
    await chat.startConversation();
    // "Describe it to the builder": the request waits in the composer, to read and send.
    if (params.get("prompt")) composer.setValue(params.get("prompt"));
  } else if (conversationParam) {
    // /tasks links back with ?conversation=<id> (and &task=<id>): open that
    // chat, position its plan on the task, and clean the URL.
    history.replaceState(null, "", "/");
    if (taskParam) globalThis.GridFocusTask = taskParam;
    await chat.openConversation(conversationParam, messageParam ? { messageId: messageParam } : undefined);
    // The stored plan arrives asynchronously; tell whatever card holds it.
    if (taskParam) document.dispatchEvent(new CustomEvent("grid:focus-task", { detail: { id: taskParam } }));
    // Focus the project that chat belongs to, so "back from tasks" lands in it.
    const opened = store.get().conversations.find(
      (conversation) => conversation.id === conversationParam || conversation.open_id === conversationParam,
    );
    setActiveProject(store, opened?.project ?? null);
  } else if (latest) {
    await chat.openConversation(latest.open_id ?? latest.id);
  } else {
    // Первый экран без единого чата: пустой разговор открывается сразу,
    // чтобы настройки модели были доступны до первого сообщения.
    await chat.startConversation();
  }

  // Remember the active project across reloads and mirror it into ?project=.
  trackActiveProject(store);

  // The rail's "Tasks" link follows the active project, so it opens that
  // project's board - not every task - while the chat is filtered to it.
  const tasksLink = $("#open-tasks");
  if (tasksLink) {
    const syncTasksLink = ({ activeProject }) => {
      tasksLink.href = activeProject ? `/tasks?project=${encodeURIComponent(activeProject)}` : "/tasks";
    };
    syncTasksLink(store.get());
    store.watch(["activeProject"], syncTasksLink);
  }

  // The rail's "Map" link is that same project, drawn as a map.
  const gridLink = $("#open-grid");
  if (gridLink) {
    const syncGridLink = ({ activeProject }) => {
      gridLink.href = activeProject ? `/map?project=${encodeURIComponent(activeProject)}` : "/map";
    };
    syncGridLink(store.get());
    store.watch(["activeProject"], syncGridLink);
  }

  // The rail's "Files" link opens the directory the chat on screen works in.
  const filesLink = $("#open-files");
  if (filesLink) {
    const syncFilesLink = ({ contextId }) => {
      filesLink.href = contextId ? `/files?context=${encodeURIComponent(contextId)}` : "/files";
    };
    syncFilesLink(store.get());
    store.watch(["contextId"], syncFilesLink);
  }

  // The report button under answers shows only when the server takes reports.
  document.body.dataset.reviews = store.get().reviews ? "on" : "off";
  // The voice *controls* (the continuous command microphone) follow the
  // server's `voice` flag - and follow it live, so turning voice on in the
  // settings works without reloading the page. The read-aloud buttons in the
  // transcript do not depend on it: they are always there and say why they
  // cannot sound when the server has no speech engine.
  let voiceControlsReady = false;
  const setupVoiceControls = () => {
    if (voiceControlsReady) return;
    voiceControlsReady = true;
    globalThis.VoiceUI?.setup({
      getContextId: () => store.get().contextId,
      getDraft: () => composer.value,
      setDraft: (value) => composer.setValue(value),
      isStreaming: () => store.get().streaming,
      ensureConversation: () => chat.startConversation(),
      // Dictated turns - and only these - read their answer back automatically.
      sendVoiceMessage: (text) => chat.send(text, { spoken: true }),
      // A spoken "stop" means now, not after the current step.
      interruptAgent: () => chat.stop({ now: true }),
      // Voice control of the whole chat (web_chat/voice_turns.py).
      getVoiceState: () => chat.voiceState(),
      command: (action, argument) => chat.voiceCommand(action, argument, { chooseAgent: selectRoute }),
      confirmationQuestion: (action) =>
        action === "delete_chat"
          ? `Удалить чат «${chat.voiceState().chat_title || "без названия"}»? Скажите «да» или «нет».`
          : "Подтвердите: да или нет?",
      getAssistantText: () => chat.currentAnswer,
      sendMessage: (text) => chat.send(text),
    });
  };
  const syncVoice = ({ voice } = store.get()) => {
    document.body.dataset.voice = voice ? "on" : "off";
    if (voice) setupVoiceControls();
  };
  syncVoice();
  store.watch(["voice"], syncVoice);

  await selectRoute({ systemKey: store.get().systemKey, agentKey: store.get().agentKey });
  // Not on a touch screen: the keyboard would cover half of it before anyone asked to type.
  if (!globalThis.matchMedia?.("(pointer: coarse)")?.matches) composer.focus();
}

boot().catch((error) => {
  console.error(error);
  document.body.append(
    h("div.bootError", {}, h("strong", { text: "Grid chat failed to start" }), h("span", { text: error.message })),
  );
});
