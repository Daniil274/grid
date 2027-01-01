# Integrations

[English](../en/integrations.md) · [Русский](../ru/integrations.md) · [简体中文](../zh-CN/integrations.md) · [Contents](README.md)

This chapter covers the ways Grid reaches outside a plain browser chat: devices and browser machines, node updates, Telegram, MCP servers, web search and fetch, and personal model credentials. Server-side provider and model YAML is covered in [Configuration](configuration.md); tool declaration in a system is in [Tools](tools.md).

## Devices and browser machines

Open `/devices` (or the devices link in the interface). The page lists your running devices and paired computers; the header explains: "Browsers and computers your agents work on. Watch them live and take control at any moment."

### Browser machines on the server

A browser machine is a container of the `grid-browser-machine:local` image: a Chromium on a virtual display plus a `grid-node`. Machines reach the internet but not each other, and each user's machines use profile slots (a Docker volume per slot), so logins made in one machine are present in the next; parallel machines of one user take different slots.

- The server starts machines only when it is given a count: `--browser-machines N` (or `GRID_BROWSER_MACHINES=N`). `0` starts none. Docker and the image are required: build `docker/browser-machine` as `grid-browser-machine:local`.
- **Start a browser machine** asks for a machine and returns a device when it is connected (startup deadline 90 seconds). One user may run at most 2 machines; the server total is `--browser-machines`. A machine nobody calls or watches for `idle_seconds` (10 minutes by default) is stopped automatically.
- A running machine shows **Watch** and **Stop**. Its device id starts with `browser-`.
- Expected result: after **Start a browser machine** the card appears in the list; the chat target picker shows the machine under its name.

### Pair your computer

1. On `/devices` press **Connect your computer**. The page shows a one-time pairing code valid for 10 minutes and one-line install commands for Linux/macOS, Windows PowerShell and Windows cmd. Run one line on the computer within those 10 minutes.
2. The line downloads `grid-node`, pairs with the code and installs itself to keep running in the background. It connects out to the server over a token; no port is opened on the computer. Direct binary links are also on the page: Linux x86-64/ARM64, Windows x86-64, Android ARM64.
3. The node serves the device's drivers: `fs` (file read/write/edit/glob/grep), `shell`, `browser` (Chrome/Chromium/Edge with `browser_navigate`, `browser_snapshot`, `browser_screenshot`, `browser_click`, `browser_type`, `browser_press`, `browser_scroll`, `browser_history`, `browser_tabs`, `browser_wait`) and `tools` (tool packages). Defaults: working folder `~/GridWorkspace`, state folder `~/.grid-node` (token, browser profile). Flags: `--driver fs,shell,browser,tools`, `--workdir DIR`, `--headless`, `--browser PATH`, `--name NAME`.
4. `grid-node version` prints the build; a wrong or expired code fails the pairing and the page asks for a new code. Paired computers stay visible under **Paired devices** until **Forget** revokes the token.

Expected result after pairing: the computer appears in the devices list with its platform, and the install command's message says it is paired and running in the background.

### Choosing the target in a chat

The target chip beside the composer says where the chat's tools act: **Cloud** (the server workspace) or one of your devices. Open it and pick a device; the chip then reads the device name.

- On a device, the base tools keep their names and arguments but run there: `file_read`/`file_write`/`file_edit`/`file_glob`/`file_grep` become the node's file calls, `bash_tool` becomes `shell_exec`, package tools go through `tool_exec`.
- Paths stay inside the selected device folder; a path outside it goes through the action policy for your approval before the node runs it.
- If the target device is disconnected, the tool fails with a device error; it does not silently fall back to the server's disk. Switch back to **Cloud** or reconnect the node.

Expected result: with the target set to your laptop, "list files in ./notes" shows the laptop's folder contents and leaves the server workspace untouched.

### Live view and control

For a device or browser machine with a browser driver, **Watch** opens the live view: a canvas with the device's screen, the state **Watching**, and buttons **Take control** / **Give back to agents**. While you watch, agents keep working. Pressing **Take control** makes your clicks and typing go to the device and holds agents until you give control back. The viewer sends input to the node; session permissions are rechecked, and a logout, disabled account or expired session stops control input.

### Node updates

A node replaces its own binary when the server offers a newer build. On every connection the server compares the node's version with the binary it serves at `/node/bin/<target>` and its version file (built by `apps/node/grid_node_go/build.sh`); if the server's is newer, it sends one update message with the URL and sha256. The node downloads, verifies the checksum and replaces itself. Supported served targets: Linux amd64/ARM64, Android ARM64, Windows amd64. If no binary, version file or server URL exists, no offer is made and the device keeps working. A failed update is logged and does not drop the connection requirement.

Expected result: an outdated node reconnects and the device card shows the newer version after the update. To control the binaries offered, set `GRID_NODE_BIN_DIR` to the directory with the built node and its version file.

## Telegram

The Telegram channel is a bot that turns a Telegram private chat into an ordinary Grid conversation. It is off until a bot token is configured.

### Admin setup

- With the environment: set `GRID_TELEGRAM_BOT_TOKEN` and `GRID_TELEGRAM_ENABLED=1`. Setting the flag without a token is a configuration error and the channel does not start.
- From the interface: sign in as an admin, open **Configuration → Telegram** (or `/telegram`). Paste the token from @BotFather into **Bot** and press **Save token**. The token is stored sealed in the server's vault (requires `GRID_SECRETS_KEY`) and never shown again, only its tail. Saving turns the channel on; **Remove** turns it off and deletes the stored token. The environment token overrides the stored one.
- The channel restarts on save without restarting the server. It uses `httpx` long polling; there is no webhook.

### User linking and commands

1. Open `/telegram`. In **Your Telegram link** press **Link Telegram**; the page shows a single-use code valid for 10 minutes and an **Open Telegram** link.
2. Send the code to the bot in a private chat (or open the link). The code is spent once; linking stores the chat to your account.
3. Write a message as usual: it runs as an ordinary turn of your Grid conversation. Voice notes are transcribed when the voice engine and `ffmpeg` are available. Long answers are split on paragraph breaks (about 4000 characters per message).
4. When the agent needs approval, the bot sends **Approval needed: `<tool>`** with **Approve** / **Decline** buttons. The same review is visible in the web chat; an answer in either place settles it. A forwarded button is refused because it does not belong to that private chat.
5. Commands (times are UTC):

```
/remind 10m stretch             reminder in ten minutes
/remind 2h call Anna            in two hours
/remind 18:30 stand-up          next 18:30
/remind daily 09:00 plan        every day at 09:00
/remind every 90m water         every ninety minutes
/reminders                      waiting reminders with ids
/cancel <id>                    drop one
/cancel all                     drop everything
/help                           the same list in the chat
/unlink                         disconnect this chat from Grid
```

**Unlink** on `/telegram` (or `/unlink` in the chat) removes the mapping, so reminders are no longer delivered there.

### Privacy and limits

- Only a hash of a link code is stored; the code itself is never kept. A chat gets 5 link-code attempts per 15 minutes.
- Only a private chat can be linked, and only the Telegram user who linked it is heard; messages from other people or groups are refused before reaching a space. One chat is linked to one user.
- The bot token is sealed with the server's vault key; the database stores sealed bytes, and the web interface shows only a hint. Logs redact the token URL.
- A turn longer than 30 minutes is asked to stop at a safe point and keeps what it has done.
- Voice replies are opt-in: set `GRID_TELEGRAM_VOICE_REPLIES=1` and configure TTS plus `ffmpeg`.
- Deleting the channel token or unlinking leaves `telegram.db` in place; deleting that file forgets every link.

### Troubleshooting

| Symptom | Cause and action |
|---|---|
| `GRID_TELEGRAM_ENABLED is set but GRID_TELEGRAM_BOT_TOKEN is empty` | Export the token, store one in the interface, or unset the flag |
| The token card is disabled | `GRID_SECRETS_KEY` is not set; the server cannot store credentials, use the environment |
| Bot does not answer | Check the server log for `Telegram long poll failed`; a wrong token gets HTTP 401 from Telegram, logged without the token |
| "This chat is not linked" | Get a new code on `/telegram`; codes live 10 minutes and work once |
| "Voice notes need ffmpeg" | Install `ffmpeg` or send text |
| "This server is closed for your account" | The account is disabled; the channel refuses it like the web chat |

## MCP servers

External tools are connected through MCP servers declared in a system config under `tools:`. Each entry has `type: "mcp"` and either `server_command` (a stdio server) or `tool_package` (a tool package started where agents run).

```yaml
tools:
  git:
    type: "mcp"
    server_command: ["npx", "@cyanheads/git-mcp-server", "/path/to/repo"]
    env_vars:
      MCP_LOG_LEVEL: "info"
    description: "Git management: clone, commit, branch, merge"
    prompt_addition: "Use git for repository work."
```

- A server is started on first use and kept; it is shared per working directory, container and execution target (cloud or `device:<id>`). With container isolation it runs inside the agent's container, confined like the agent's commands. With a device target it follows that target.
- The `codegraph` key is special: it is served in-process as the nine `codegraph_*` function tools and no MCP subprocess is started, even with the old `type: mcp` config.
- `env_vars` passes environment variables to the server; `description` and `prompt_addition` tell the model when to use it.
- A server that fails to start is reported as an unavailable tool for that turn; the turn continues with the remaining tools.
- Expected result: the tools of the declared server appear in the agent's tool list and their calls show as MCP steps in the trace. Errors from the server return its text (`isError` is shown as a tool failure).

Grid can also act as a worker MCP server for an external client such as Codex:

```bash
grid serve-mcp --config config.yaml --workdir . --provider opencode
```

It exposes `grid_get_system`, `grid_start_agent`, `grid_get_agents`, `grid_wait_agents` and `grid_interrupt_agent` over STDIO, with `--max-concurrency`, `--default-timeout` and `--max-timeout`. The client first calls `grid_get_system` for valid models/tools/limits, starts a worker, continues other work, then waits for completion; waiting never cancels workers.

## Web search and fetch

The built-in `web_search` and `web_fetch` tools need only the Python standard library and network; no SearXNG or extra package is required.

- `web_search` asks search engines directly and returns results in the SearXNG-like shape (`results`, `unresponsive_engines`, `infoboxes`, `suggestions`). Engines: `bing`, `duckduckgo`, `wikipedia`, `stackexchange`, `arxiv`. Categories select engines: `general` and `news` use Bing, DuckDuckGo and Wikipedia; `it` adds StackExchange; `science` uses arXiv and Wikipedia. A link found by two engines ranks higher; duplicates are merged by URL.
- An engine refusal is not "nothing found": when no engine answered, the tool returns `❌ Search failed` with the engine reasons (CAPTCHA, HTTP 429, timeout). An empty result list means engines answered and found nothing.
- Optional accelerators: `SEARXNG_URL` makes a SearXNG instance the first source with built-in search as fallback; `GRID_SEARCH_BACKEND=native|searxng` forces one backend. A failed SearXNG is skipped for 60 seconds.
- `web_fetch` downloads a page, follows redirects with re-validation, refuses private/loopback addresses before connecting (all resolved addresses are checked), and caps the body size. Without `aiohttp` it uses a standard-library path; without `trafilatura` it extracts text with BeautifulSoup or its own cleanup. PDF text needs `pypdf`; its absence is reported as `Reading PDF needs pypdf`.
- Expected result: `web_search` with category `it` and query `python asyncio timeout` returns deduplicated links; `web_fetch` of a public URL returns cleaned text.

## Personal keys and ChatGPT subscription

On an accounts server, **Keys & billing** shows the user's plan, usage and the credentials the plan allows to bring. The server-side storage requires `GRID_SECRETS_KEY`; without it the panel says the server cannot store credentials.

- Supported provider presets: `kimi` (Kimi/Moonshot AI), `kimi-code` (Kimi Code / Kimi Plus), `openrouter`, `openai`, `opencode-go`, and `chatgpt` (ChatGPT subscription). The plan's `own_credentials` list decides which are allowed; a credential of the user's own wins over the operator's key pool.
- Put a key in its field and connect. The server checks it against the provider's endpoint before storing (10 checks per minute); a bad key is refused, and a key that is valid but lacks quota/model/plan is reported with the specific reason. A stored key is never returned, only a hint (last characters). Remove deletes it.
- `chatgpt` signs in through the ChatGPT OAuth flow. It uses a ChatGPT Plus/Pro allowance and works only when Grid runs on your own computer and is opened at `127.0.0.1`; a remote server needs OpenAI approval for the app. While allowed, calls on your own key or subscription are not counted against the operator's dollar limits.
- Expected result: after connecting a key the entry shows `connected` with a hint; the model list filters to models the plan and key can run.

## Verification checklist

| Check | Expected result |
|---|---|
| Open `/devices` | Header, **Start a browser machine** and **Connect your computer** are visible |
| Press **Connect your computer** | Code, three install lines and binary links appear; the code expires in 10 minutes |
| Pair a node and open the target picker | The computer appears; tools run on it when selected |
| Open **Watch** on a browser device | Live canvas shows the page; **Take control** holds agents until **Give back** |
| Save a Telegram token as admin | Channel starts without server restart; only a token hint remains |
| Link Telegram and send `/help` | Bot replies with the command list; `/unlink` disconnects |
| Declare an MCP server and use it | Its tools appear in the tool list; calls show as MCP steps |
| `web_search` for a topic | Results with links; refusals list engine reasons |
| Connect a personal key | Verified, stored with a hint only; removing drops it |
| Run `grid-node version` | Prints `grid-node <version> (<os> <arch>)` |

## Troubleshooting

| Symptom | Cause and action |
|---|---|
| **Start a browser machine** is disabled or fails | `--browser-machines` is 0, Docker is unavailable, or image `grid-browser-machine:local` is missing; check the server message |
| Machine stops by itself | Nobody called or watched it for the idle period (10 minutes by default); start a new one |
| Pairing code rejected | The code expired (10 minutes) or was already used; generate a new one on `/devices` |
| Device shows paired but offline | The node process is not running or cannot reach the server; check the install service log on the computer |
| Tools still change server files | The chat target is **Cloud**; choose the device in the target picker |
| Node never updates | The server has no newer binary/version file in `dist/grid-node`, `apps/node/grid_node/bin` (checkout) or `grid_node/bin` (wheel) (or `GRID_NODE_BIN_DIR`), or the platform target is not served |
| Telegram token save fails | `GRID_SECRETS_KEY` is missing or the token does not look like a BotFather token |
| Telegram link code refused | Wrong/expired code or too many attempts (5 per 15 minutes); request a new code |
| Telegram answers are split | Messages are capped near 4000 characters and split on paragraph breaks; this is expected |
| MCP tool unavailable | The server failed to start; check the server log for the server name and command |
| `web_search` says Search failed | Every engine refused (CAPTCHA, 429, timeout); retry later or configure `SEARXNG_URL` |
| ChatGPT sign-in fails | Grid is not opened at `127.0.0.1` (remote server needs OpenAI approval) or the plan lacks the model |
