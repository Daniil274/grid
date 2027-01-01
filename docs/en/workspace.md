# Workspace

[English](../en/workspace.md) · [Русский](../ru/workspace.md) · [简体中文](../zh-CN/workspace.md) · [Contents](README.md)

This chapter follows one signed-in person through the web interface: a chat, a project and its instructions, files, search, memory, sharing, limits and voice. The rules are the same on a single-user server (`--unsafe-single-user`) and on an accounts server (`--accounts`); the accounts server adds sign-in and per-user spaces.

## Where the agent works

| Space | Path inside the container | What it holds |
|---|---|---|
| Chat | `/workspace` | The chat's own working directory: scratch work and intermediate files. A new chat gets a new directory |
| Project | `/project` | Files shared by every chat of the project: code, documents, lasting results |
| User | `/user` | Files and uploads shared by all chats of the user |

The file tools and the shell take these paths alike, for example `/user/notes.md` or `/project/docs/spec.pdf`. A single-user server started with `--path DIR` uses that directory instead of a per-chat folder; chats created before per-chat spaces also use the user space.

To hand a file from another space to the model, link it with its space name: ``/api/workspace/files/project/docs/spec.pdf`` or ``/api/workspace/files/user/notes.md``.

## Chat

### Start and steer a turn

1. Press **New chat**. It starts in the active project if one is selected, otherwise outside projects.
2. Choose where the message goes: **Automatic** lets the router pick a system and agent, or pick a system and agent yourself. The model menu chooses a model; the policy switch chooses the action policy. Both apply to the next and the running turn.
3. Type a message and press Enter (Shift+Enter adds a newline; on finger-first devices Enter adds a newline and Send sends). `Ctrl+Enter` / `⌘+Enter` also sends. Press `/` outside an input to focus the composer.
4. Expected result: your bubble appears, then a streaming answer with steps, tool calls and a plan card. The route, model and target chips beside the composer keep the choice for the next turn.

Attachments: use the paperclip, paste from the clipboard or drop files on the composer. Images are shrunk and sent to the model; other files are uploaded into the workspace and linked in the message. Text is optional when a file is attached. A notebook sheet can be attached and edited before sending.

While a turn runs:

- **Stop** lets the agent finish its current step and save it; **Stop now** stops at once. Any early stop is recorded in the chat with its reason.
- **Continue** under a stopped answer resumes the same task with the same agent and tool history.
- A message sent while the agent works gets a delivery mode: **now** (the agent stops and takes it), **next step** (reads it at its next step) or **after turn** (waits until the agent finishes). Waiting messages are listed in the queue tray, where they can be sent or dropped.
- A tool call held by the action policy shows an approval card: **Approve** runs it, **Decline** refuses it. For a chat linked to Telegram, the same decision can be answered there.
- **Compact** summarizes the agent context so the next requests fit the model window; the visible transcript, files and draft stay intact.

### Edit, fork, delete and inspect

- Rename a chat by double-clicking its title in the rail or with **Rename** in its menu.
- Edit your own message in its bubble: the chat forks before that message, and the old branch stays available under the `‹ 2/3 ›` switcher. **Fork** copies a chat at a chosen message.
- **Export** in the chat menu downloads Markdown, Word or PDF with messages, code, lists, tables, links and images; reasoning steps and tool calls are left out.
- **Share…** publishes a read-only snapshot of the chat (see below).
- **Tasks of this chat** and **Files of this chat** open the tracker and file page filtered to the chat.
- **Reference-only copy…** is offered for an old chat this runtime cannot continue: it opens a new empty chat that points at the old history as reference material, without importing or replaying it.
- Deleting a message removes the turn from the chat and, where the agent context has an exact copy, from what the agent remembers. Deleting a chat removes its files unless a fork still uses them.
- On an assistant answer, thumbs up/down rate the answer and the bug button reports a problem for review. Both require the turn to be saved first.

## Projects

A project is a named node over chats and files, nesting up to three levels (`workspace → project → sub-project`).

1. Use **New project** in the rail header. To nest, open a project's `⋯` menu → **New sub-project**.
2. In the dialog enter a name (up to 120 characters) and an optional Markdown description (up to 4000 characters); the same dialog renames the project and opens **Edit project**.
3. Selecting a project makes it active: the rail filters to it and **New chat** starts inside it. Clear the active project to start outside projects; **Move to project** → **No project** moves an existing chat out.
4. The project's `⋯` menu also holds **New chat here**, **Rename and describe**, **Share project…**, **Project instructions…**, **Tasks of the project**, **Archive** / **Restore from archive** and **Delete project…**.
5. Archiving sets the project aside under **Archived**. Deleting a project is irreversible, but its sub-projects and chats move up to its parent (or to the top level) instead of disappearing.

Expected result after **Move to project**: the chat appears under the new project in the rail, and the next turn reaches that project's files at `/project`.

## Project instructions

Open a project's `⋯` menu → **Project instructions…**. The panel edits the rules this project follows in the main chat; every saved change applies from the next request.

- Rules are grouped into sections; **General** always exists. Use **New section** and **Add rule** (or the inline add box) to create rules with an optional title and rule text.
- A rule has an on/off switch. It shows its origin: **From you** or **From an agent**.
- **Transfer to other systems** lists other systems a published active rule may be sent to. Internal executors always receive every published active rule; ticking no system means no transfer to other systems.
- An agent's change arrives as a **proposal**. It changes nothing until **Accept**; **Reject** discards it. The proposal shows **Before** / **After** per field and the author.
- **History** lists earlier versions of a rule; **Roll back** replaces the current version with a chosen one as a new revision.
- If the rules changed on the server, saving answers HTTP 409. Your draft stays in place: press **Reload**, then re-apply your edits.
- **Search by title or text** filters rules; text over the allowed length is refused before saving.

Example: in **General** add the rule "Always answer in English and put commands in fenced code blocks". The saved message says the change applies from the next request in the main chat.

## Files

Open a chat's menu → **Files of this chat**, or go to `/files`. The explorer shows the project's, user's and chat's trees; the title and path line show the current space and absolute path.

- **New folder** and **New file** create items; text files open in an editor with preview and **Download**. **Upload** and drag-and-drop add files; **Download .zip** packs the selection.
- **Copy**, **Cut**, **Paste**, **Rename**, **Move** and **Delete** act on the selection; the toolbar searches by name.
- Uploads from the composer and explorer share one upload quota. Defaults (`uploads` in the config): enabled, 32768 MB per file, 10 files at once, 1 048 576 MB (1 TiB) total quota. Files over the chunk threshold (8 MB by default) use resumable chunks; an unfinished session expires after 48 hours without data.
- Symbolic links are shown as links and not followed outside the space. Very large directories and archives are bounded; an operation over the limit fails with a message instead of hanging.
- A project shared with contributors receives their uploads into the project space within the owner's limits (see below).

Expected result of a successful upload: the file appears in the current folder with its size and path; `/api/workspace/files/<space>/<path>` opens it, and the next message can link that path for the agent.

## Chat search

The rail search field (also `Ctrl+K` / `⌘+K`) searches beyond the chats currently visible: two or more characters trigger server search over your own conversations.

- Results show matching messages with role (**You** / **Assistant**), chat title, time and a snippet with matched words highlighted. Clicking a result opens that chat at the message.
- With an active project, a scope selector offers **All projects** or **Project: `<title>`**; the project scope includes its sub-projects.
- Search is lexical (BM25 full-text) by default; when hybrid mode and embeddings are configured it blends keyword and semantic ranks. Degraded answers are labelled: keyword-only because the model is absent/timed out or vectors are not built yet, index still building, or full-text unavailable.
- HTTP 429 says "Too many searches — wait a moment and try again"; HTTP 400 asks for fewer or shorter words. If the server endpoint is unavailable (404/405/501), the rail falls back to local filtering and says so.

Expected result: typing `deploy` lists matching messages across projects; choosing **Project: Website** narrows them to that project tree.

## Memory

The **Agent memory** drawer (memory button in the top bar) shows what the agents remember and is the store the agents use for the active chat.

- Layers: **Profile L3** (profile and preferences), **Scenarios L2** (procedures and workflows), **Facts L1** (facts), **History L0** (chat snapshots with source). Tabs show counts per layer.
- Levels: a record belongs to this chat, its project, or the user in any project. The **Level** selector filters **Every level** and available levels; the scope selector filters chat/project/user. Shared user-level records are visible in project chats; a project chat sees only shared user records from other projects.
- **Search memory (BM25 + RRF)** searches within the selected filters. **Only STALE** shows records whose linked file changed; linking a file path makes a record stale when that file changes.
- **New record** / **Edit record** change title, text, layer, category (`decision`, `constraint`, `architecture`, `bug`, `preference`, `workflow`, `note`), scope, source, tags and file. **Delete** removes a record after confirmation.
- **Extract from chat** asks the model to distil decisions, constraints and facts from the latest exchanges of the open chat; it stores what the model extracted.
- **Prompt Preview** shows the prompt section the agent receives. The header shows the backend (`sqlite`, `tencent`, `hybrid`), whether it is active in config, and `Prompt ≈ N / limit tokens`; **Auto-inject off** means memory exists but is not injected automatically.
- `memory.enabled: false` still gives a working local SQLite panel in the workspace's storage path; the header says `local · not enabled in config` and agents are not told to use it.

Expected result of a **New record** with layer **Facts L1**, level **this project**, category **constraint**, text "Use Python 3.11": the card appears at the top of the list and **Prompt Preview** contains the constraint after reload.

## Sharing, limits and privacy

### Share a chat

Chat menu → **Share…** → **Create link**. The link `/s/<token>` is a snapshot that opens without sign-in and shows messages and steps read-only; it has no input, edit, fork, Continue or delete controls. **Copy link** copies it, **Open** opens it, **Update shared copy** refreshes the snapshot, and **Stop sharing** deletes it — the old link then answers 404. Deleting the chat also removes its share. A chat stays private until shared.

### Share a project

Project menu → **Share project…**. The link `/p/<token>` serves the project's own files, media and chats without copying them; stopping sharing makes the link stop answering at once.

- **Viewer** — read only: file tree, media player and chats as they are. Nobody joins, nobody writes, no upload is accepted.
- **Contributor** — guests of the project: they upload files one at a time through the resumable uploader, create their own folders and write in the project's chats. The owner sets **Allow uploads**, **Allow guest chat**, **Largest file, MB**, **Project quota, MB** and an optional **Invite code**. With a code only people who were told it can join; clearing it lets anyone with the link in. Limits start at 32 768 MB per file and 1 048 576 MB quota and cannot exceed the server ceilings (102 400 MB per file, 10 485 760 MB quota).
- **Rotate link** replaces the token (the previous link stops working); **Save changes** updates the mode and rules; **Stop sharing** removes the link. The dialog lists current guests and reports every server refusal as a sentence.

### Limits

- **Uploads**: per-file size, files per message, total upload quota, chunk size and session lifetime (see [Files](#files)). All of a user's spaces can be capped by `user_limits.storage_mb`; past it no new turn starts until files are deleted.
- **Turns** on a multi-user server: concurrent running turns (default 2), turns per UTC day, tokens per day, tokens per turn, dollars per turn/day/month and storage. Limits come from the user's plan (`TierPolicy`), falling back to root `user_limits`. A turn past a token or dollar limit stops at its next step and says why.
- **Personal keys** are optional and allowed by the plan in **Keys & billing**. A stored key is verified against its provider before it is kept and is never shown again (only a hint). Calls on the user's own key or ChatGPT subscription are not counted against the operator's dollar limits.

### Privacy boundaries

- On an accounts server every user has a separate space: conversations, agents' files, memory, search index, devices, shares and uploads. Other users' chats and projects are not reachable through your session; a shared link exposes only that chat snapshot or project, and a project guest sees only what the link allows.
- Devices and paired computers belong to the user who paired them; tokens are stored hashed and **Forget** revokes a device.
- Voice: transcription and synthesis use the configured engine. Local engines process audio on the server; a remote STT/TTS provider receives the audio or text configured for it. The browser requires microphone permission.
- With `GRID_ENCRYPTION_MODE=protected` (GRC2), conversations, catalog, memory, agent sessions and traces are encrypted at rest with keys derived from the server root key. The live workspace, uploads, checkpoints and explicit exports remain plaintext by design unless configured otherwise.
- Reporting an answer sends it with the report to the server's review queue; ratings are stored with the message. Only admins open the review queue.
- On an accounts server, logout, a disabled account, changed role/password or an expired session block new chat commands and device input, and idle live-view connections are closed. A turn already running is not cancelled automatically.

## Voice

Voice is off unless configured: `voice.enabled: true`, a configured remote STT/TTS provider, or an installed local engine (faster-whisper for speech in; the Silero model or Windows voices for speech out). Without it voice routes answer 403 and the interface hides voice controls. A tester account needs the `stt`/`tts` service in its invite.

- **Voice message**: the composer microphone records WAV (mono PCM16, 8–48 kHz, at most 60 seconds and 4 MiB). On Stop the recording goes to `/api/voice/transcribe`; the recognized text appears in the composer and is not sent until you press Send. No speech or a failed recognition shows an error toast.
- **Voice mode**: the voice button opens the assistant panel. **Start conversation** listens continuously; pauses send nothing by themselves. Each phrase goes to the decision model (`/api/voice/decide`), which turns it into a chat command: send a message, stop, stop now, continue, edit last message, switch version, new/open chat, choose agent, compact, read aloud, stop reading, rename or delete chat (spoken confirmation), send or drop queued messages. A command without its text gets a request for the text.
- **Read aloud**: every completed assistant or user message has a speaker button. The text is cleaned for speech and synthesized sentence by sentence, so playback starts early. While speaking the button becomes **Stop reading**; starting another message stops the first. A voice-dictated turn speaks its answer automatically. A busy engine returns 429; a failed synthesis shows an error state and can be retried.
- Barge-in: speaking while an answer is read pauses playback and lets you interrupt.

Expected result after enabling voice: `/api/voice/status` reports the engines, the mic button appears, a short recording transcribes into the composer, and the speaker button reads an answer and stops on a second click.

## Tasks and code index

- `/tasks` is the workspace tracker: **New task**, search over title, id, notes, acceptance or close reason, **Board** and **Table** views, and a task dialog with **Task** (description, acceptance criteria, notes, close reason, dependencies) and **Result** (what the run reported). In chat, a running turn shows a plan card with **This request** and **Whole plan** scopes; clicking a task opens the same dialog. The tracker is SQLite (`.grid/tracker/tracker.sqlite3` with JSONL mirror `issues.jsonl`); a project keeps its own tracker in its space. States are closed, in progress, ready, waiting and blocked; closing a blocker makes a dependent task ready again without changing its status.
- Code index: `init_codegraph` and the nine `codegraph_*` tools answer "where is this symbol", "who calls it", "what breaks" from a built-in SQLite index in `.grid/codeindex.db`. Python is parsed exactly with `ast`; other languages come from a scanner and their answers carry `approximate: true`. The first build indexes project and user spaces; later syncs read only changed files. No external binary or container is needed.

## Verification checklist

| Check | Expected result |
|---|---|
| Send a message in a new chat | Streaming answer; route/model/target chips keep the selection |
| Edit your own message | New version appears, old one under `‹ 2/3 ›` |
| Stop a running turn, then Continue | Stop note with reason; Continue resumes the same agent |
| Create a project, chat in it, add a rule | Chat appears under the project; rule applies from the next request |
| Upload a small file in the composer | File appears in the workspace and is linked in the message |
| Search for a word you sent | Matching message with role, chat and snippet; click opens it |
| Add a memory record, reopen Prompt Preview | Record is listed and its text appears in the preview |
| Share a chat, update, stop | `/s/<token>` opens read-only; after Stop it returns 404 |
| Record a voice message | Text appears in the composer, nothing sent yet |
| Open Keys & billing | Plan, limits and connected credentials with hints only |

## Troubleshooting

| Symptom | Cause and action |
|---|---|
| Send does nothing | Empty text without attachments, a pending upload, or a busy turn; wait for **Preparing…** or remove the attachment |
| `429` on search | Too many searches in a short window; wait and retry |
| Search returns only keyword results | Hybrid model not configured/timed out or vectors not built; lexical results are still valid |
| Memory says `local · not enabled in config` | `memory.enabled` is off for this system; local panel works, agents are not instructed to use it |
| Project instructions answer 409 | Server copy changed; press **Reload**, then re-apply edits |
| Upload refuses a file | Exceeds `max_file_mb`, `max_files` or the upload/storage quota; delete files or raise the limit |
| Voice buttons missing | Voice is disabled (403) or the engine is not installed/configured; check `/api/voice/status` and the log |
| Voice answers 503 | Missing faster-whisper, torch/Silero or ffmpeg, or provider credentials |
| Voice answers 403 for a tester | The invite does not include `stt` or `tts` |
| Shared chat link returns 404 | The share was stopped or the chat was deleted |
| Project guest cannot upload | Viewer mode, **Allow uploads** is off, or the file/quota limit was reached |
| Device tools fail after pairing | The node is offline or the chat still targets **Cloud**; choose the device in the target picker |
