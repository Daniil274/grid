/**
 * The public portal of a shared project (`/p/{token}`).
 *
 * The page is a shell (web_chat/public_project.py); this module is what fills
 * it, from the public API of the project:
 *
 *   GET  /api/public/projects/{token}                  the project and its chats
 *   POST /api/public/projects/{token}/join             a guest's name and code
 *   GET  /api/public/projects/{token}/files?path=      a folder of the project
 *   POST /api/public/projects/{token}/files/mkdir      a folder of the project
 *   GET  /api/public/projects/{token}/chats/{id}       one sanitized chat
 *   POST …/chats, …/chats/{id}/messages                a guest's word
 *   POST …/uploads/sessions, PUT …/chunks/{i}, POST …/complete
 *
 * Nothing here writes to the DOM with innerHTML: text of a chat, a file name or
 * an error message goes in through textContent, so a guest's message or a name
 * with a `<` in it stays text. The guest's token lives in memory (the cookie the
 * server set is HttpOnly) and is sent both as the cookie and as
 * `X-Grid-Guest-Token`.
 */

import { createMediaPlayer, destroyMediaPlayer, mediaKind } from './media/player.js';
import { downloadFileResumable, uploadChunkedFile } from './files/transfer.js';

const state = {
  token: '',
  guestToken: '',
  meta: null,
  path: '',
  chats: [],
  topic: null,
  player: null,
  busy: false,
};

// -- tiny DOM helpers --------------------------------------------------------

function byId(id) {
  return document.getElementById(id);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function show(node, visible = true) {
  if (node) node.hidden = !visible;
}

function setStatus(text) {
  const status = byId('portal-status');
  if (status) status.textContent = text || '';
}

function setError(message) {
  const box = byId('portal-error');
  if (!box) return;
  if (!message) {
    box.textContent = '';
    box.hidden = true;
    return;
  }
  box.textContent = message;
  box.hidden = false;
}

// -- the API client ----------------------------------------------------------

async function request(url, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.guestToken) headers.set('X-Grid-Guest-Token', state.guestToken);
  let body = options.body;
  if (body && typeof body === 'object' && !(body instanceof Blob)) {
    headers.set('Content-Type', 'application/json');
    body = JSON.stringify(body);
  }
  const response = await fetch(url, {
    method: options.method || 'GET',
    headers,
    body,
    credentials: 'same-origin',
    cache: 'no-store',
  });
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const answer = await response.json();
      if (answer && typeof answer.detail === 'string') detail = answer.detail;
    } catch (_) {
      /* not JSON: the status is the message */
    }
    throw new Error(detail);
  }
  if (response.status === 204) return null;
  const type = response.headers.get('content-type') || '';
  return type.includes('json') ? response.json() : response.text();
}

function api(path) {
  return `/api/public/projects/${encodeURIComponent(state.token)}${path}`;
}

// -- joining ----------------------------------------------------------------

function needsJoin() {
  return Boolean(state.meta) && state.meta.mode === 'contributor' && !state.meta.guest;
}

function renderGuest() {
  const badge = byId('portal-guest');
  const guest = state.meta && state.meta.guest;
  if (guest) {
    badge.textContent = guest.display_name;
    show(badge, true);
  } else {
    show(badge, false);
  }
  const mode = byId('portal-mode');
  if (state.meta) {
    mode.textContent = state.meta.mode === 'contributor' ? 'Can contribute' : 'Read only';
    show(mode, true);
  }
  const join = byId('join-form');
  show(join, needsJoin());
  const codeLabel = byId('join-code-label');
  const code = byId('join-code');
  const required = Boolean(state.meta && state.meta.requires_invite);
  show(codeLabel, required);
  show(code, required);
  const gate = byId('upload-gate');
  const drop = byId('upload-drop');
  show(gate, needsJoin() && uploadsAllowed());
  show(drop, !needsJoin() && uploadsAllowed());
  const gateCode = byId('upload-code');
  const gateLabel = byId('upload-code-label');
  show(gateCode, required);
  show(gateLabel, required);
  const canChat = Boolean(state.meta && state.meta.can_chat);
  show(byId('chat-form'), canChat && Boolean(state.topic));
  show(byId('topic-form'), canChat && !state.topic);
  show(byId('file-mkdir'), Boolean(state.meta && state.meta.can_upload));
  show(byId('tab-upload'), uploadsAllowed());
}

function uploadsAllowed() {
  return Boolean(state.meta && state.meta.mode === 'contributor' && state.meta.allow_uploads);
}

async function join(nameInput, codeInput) {
  const body = {
    display_name: nameInput ? nameInput.value.trim() : '',
    invite_code: codeInput && !codeInput.hidden ? codeInput.value : null,
  };
  const answer = await request(api('/join'), { method: 'POST', body });
  state.guestToken = answer.guest_token || '';
  await loadProject();
  setStatus(`You joined as ${answer.guest ? answer.guest.display_name : 'a guest'}.`);
}

// -- the project -------------------------------------------------------------

async function loadProject() {
  state.meta = await request(api(''));
  const title = byId('project-title');
  const description = byId('project-description');
  if (state.meta.title) title.textContent = state.meta.title;
  if (state.meta.description) description.textContent = state.meta.description;
  document.title = `${state.meta.title || 'Project'} · Grid`;
  state.chats = state.meta.chats || [];
  renderGuest();
  renderChats();
  setStatus('');
}

// -- tabs --------------------------------------------------------------------

function selectTab(name) {
  for (const button of document.querySelectorAll('.portalTab')) {
    const selected = button.dataset.tab === name;
    button.setAttribute('aria-selected', selected ? 'true' : 'false');
  }
  show(byId('panel-files'), name === 'files');
  show(byId('panel-chats'), name === 'chats');
  show(byId('panel-upload'), name === 'upload');
  // A player running in a tab nobody looks at is a stream to nowhere.
  if (name !== 'files') closeMedia();
  if (name === 'files') loadFiles(state.path);
  if (name === 'upload') renderGuest();
}

// -- files -------------------------------------------------------------------

function formatBytes(count) {
  if (!Number.isFinite(count) || count < 0) return '';
  if (count < 1024) return `${count} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let value = count / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${units[index]}`;
}

function setPath(path) {
  state.path = path || '';
  loadFiles(state.path);
}

function renderBreadcrumb(path) {
  const nav = byId('file-breadcrumb');
  nav.textContent = '';
  const root = el('button', 'portalCrumb', 'Project');
  root.type = 'button';
  root.addEventListener('click', () => setPath(''));
  if (!path) root.setAttribute('aria-current', 'true');
  nav.append(root);
  const parts = String(path || '').split('/').filter(Boolean);
  let walked = '';
  parts.forEach((part, index) => {
    nav.append(el('span', 'portalCrumb', ' / '));
    walked = walked ? `${walked}/${part}` : part;
    const target = walked;
    const crumb = el('button', 'portalCrumb', part);
    crumb.type = 'button';
    crumb.addEventListener('click', () => setPath(target));
    if (index === parts.length - 1) crumb.setAttribute('aria-current', 'true');
    nav.append(crumb);
  });
}

async function loadFiles(path) {
  const list = byId('file-list');
  list.textContent = '';
  setStatus('Reading the project files…');
  try {
    const answer = await request(api(`/files?path=${encodeURIComponent(path || '')}`));
    renderBreadcrumb(answer.path || '');
    for (const entry of answer.entries || []) list.append(fileRow(entry));
    show(byId('files-empty'), (answer.entries || []).length === 0);
    setStatus('');
  } catch (error) {
    setError(error.message);
    setStatus('');
  }
}

function fileRow(entry) {
  const row = el('li', 'portalFile');
  const media = entry.kind === 'file' ? mediaKind(entry.name) : '';
  row.append(el('span', 'portalFileIcon', entry.kind === 'dir' ? '📁' : media ? '🎬' : '📄'));
  if (entry.kind === 'dir') {
    const button = el('button', 'portalFileName', entry.name);
    button.type = 'button';
    button.addEventListener('click', () => setPath(entry.path));
    row.append(button);
  } else if (media) {
    // A media file opens here, at the quality it was recorded in: the
    // portal is where guests watch it, not only where they keep it.
    const button = el('button', 'portalFileName portalFileName--play', `▶ ${entry.name}`);
    button.type = 'button';
    button.title = 'Watch at original quality';
    button.addEventListener('click', () => openMedia(entry));
    row.append(button);
  } else {
    const link = el('a', 'portalFileName', entry.name);
    link.href = entry.url;
    link.rel = 'noopener';
    link.target = '_blank';
    row.append(link);
  }
  const size = entry.kind === 'file' ? formatBytes(entry.size) : 'folder';
  row.append(el('span', 'portalFileMeta', size));
  if (entry.kind === 'file') row.append(downloadButton(entry));
  return row;
}

/** The token a guest's requests carry, as a fresh object per call. */
function guestHeaders() {
  return state.guestToken ? { 'X-Grid-Guest-Token': state.guestToken } : {};
}

/** Resumable download: 32 MiB ranges written straight to disk (files/transfer.js). */
function downloadButton(entry) {
  const button = el('button', 'portalDownload', 'Download');
  button.type = 'button';
  button.title = 'Download, resuming by itself if the connection drops';
  button.addEventListener('click', () => {
    void downloadEntry(entry, button);
  });
  return button;
}

async function downloadEntry(entry, button = null) {
  const label = button ? button.textContent : '';
  try {
    const answer = await downloadFileResumable({
      url: entry.url,
      name: entry.name,
      size: entry.size ?? null,
      headers: guestHeaders,
      onProgress: (progress) => {
        if (button) button.textContent = `${Math.round(progress.percent)}%`;
        setStatus(`${entry.name}: ${progress.text}`);
      },
      onStatus: (message) => setStatus(message),
    });
    setStatus(answer?.fallback ? `${entry.name}: plain download.` : `${entry.name} saved.`);
  } catch (error) {
    setError(error.message);
    setStatus('');
  } finally {
    if (button) button.textContent = label;
  }
}

// -- media playback ---------------------------------------------------------

/** The box a player lives in, made on first use just above the file list. */
function playerHost() {
  let host = byId('file-player');
  if (!host) {
    host = el('div', 'portalPlayer');
    host.id = 'file-player';
    host.hidden = true;
    const list = byId('file-list');
    list.parentNode.insertBefore(host, list);
  }
  return host;
}

/** The public path of a file, segment by segment (a name may hold anything). */
function publicPath(path) {
  return String(path || '')
    .split('/')
    .filter(Boolean)
    .map(encodeURIComponent)
    .join('/');
}

function openMedia(entry) {
  closeMedia();
  const host = playerHost();
  host.textContent = '';
  host.hidden = false;
  const player = createMediaPlayer({
    src: entry.url,
    probeUrl: api(`/media-probe/${publicPath(entry.path)}`),
    name: entry.name,
    size: entry.size ?? null,
    kind: mediaKind(entry.name),
    onDownload: () => {
      void downloadEntry(entry);
    },
  });
  state.player = player;
  host.append(player);
  host.scrollIntoView?.({ block: 'nearest' });
}

function closeMedia() {
  if (state.player) {
    destroyMediaPlayer(state.player);
    state.player = null;
  }
  const host = byId('file-player');
  if (!host) return;
  host.textContent = '';
  host.hidden = true;
}

async function makeFolder() {
  const path = window.prompt('Folder name (may be nested, e.g. docs/notes)', state.path);
  if (!path) return;
  const target = state.path ? `${state.path}/${path}` : path;
  try {
    await request(api('/files/mkdir'), { method: 'POST', body: { path: target } });
    await loadFiles(state.path);
  } catch (error) {
    setError(error.message);
  }
}

// -- chats -------------------------------------------------------------------

function renderChats() {
  const list = byId('chat-list');
  list.textContent = '';
  for (const chat of state.chats) {
    const row = el('li', 'portalChat');
    const button = el('button', 'portalFileName', chat.title || 'Discussion');
    button.type = 'button';
    button.addEventListener('click', () => openChat(chat.id));
    row.append(button);
    row.append(el('span', 'portalFileMeta', `${chat.message_count} messages`));
    list.append(row);
  }
  show(byId('chats-empty'), state.chats.length === 0);
}

async function openChat(chatId) {
  setError('');
  setStatus('Opening the discussion…');
  try {
    const snapshot = await request(api(`/chats/${encodeURIComponent(chatId)}`));
    state.topic = snapshot;
    show(byId('chat-list'), false);
    show(byId('chats-empty'), false);
    show(byId('chat-thread'), true);
    byId('chat-title').textContent = snapshot.title || 'Discussion';
    const list = byId('chat-messages');
    list.textContent = '';
    for (const message of snapshot.messages || []) list.append(messageRow(message));
    renderGuest();
    setStatus('');
    list.lastElementChild?.scrollIntoView({ block: 'nearest' });
  } catch (error) {
    setError(error.message);
    setStatus('');
  }
}

function messageRow(message) {
  const item = el('li', `portalMessage portalMessage--${message.role === 'user' ? 'user' : 'assistant'}`);
  const top = el('div', 'portalMessageTop');
  const author = message.guest && message.author ? message.author : message.role === 'user' ? 'Owner' : 'GRID';
  top.append(el('span', 'portalAuthor', author));
  if (message.timestamp) top.append(el('span', '', shortTime(message.timestamp)));
  item.append(top);
  if (message.content) item.append(el('div', 'portalText', message.content));
  const images = message.images || [];
  if (images.length) {
    const wrap = el('div', 'portalImages');
    for (const url of images) {
      const image = el('img', 'portalImage');
      image.src = url;
      image.alt = '';
      image.loading = 'lazy';
      wrap.append(image);
    }
    item.append(wrap);
  }
  return item;
}

function shortTime(value) {
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return '';
  return moment.toLocaleString();
}

async function sendMessage(content) {
  if (!state.topic || !content.trim()) return;
  try {
    await request(api(`/chats/${encodeURIComponent(state.topic.context_id)}/messages`), {
      method: 'POST',
      body: { content },
    });
    byId('chat-input').value = '';
    await openChat(state.topic.context_id);
  } catch (error) {
    setError(error.message);
  }
}

async function createTopic(title, content) {
  if (!content.trim()) return;
  try {
    const made = await request(api('/chats'), { method: 'POST', body: { title, content } });
    byId('topic-title').value = '';
    byId('topic-message').value = '';
    await loadProject();
    await openChat(made.id);
  } catch (error) {
    setError(error.message);
  }
}

// -- resumable uploads -------------------------------------------------------

/** One line of the upload list: its name, a bar and what is happening. */
function uploadRow(file) {
  const item = el('li', 'portalUpload');
  const top = el('div', 'portalUploadTop');
  top.append(el('span', '', file.name));
  const stateLabel = el('span', 'portalFileMeta', '0%');
  top.append(stateLabel);
  item.append(top);
  const progress = el('div', 'portalProgress');
  const bar = el('div', 'portalProgressBar');
  progress.append(bar);
  item.append(progress);
  return { item, bar, stateLabel };
}

/**
 * One file through the chunked uploader (files/transfer.js): pieces of a few
 * megabytes, one at first and three once the first has landed, a very large file
 * surviving a connection that comes and goes, and
 * the server's own bitmap deciding where to continue - never the beginning.
 */
async function uploadOne(file, dir, view) {
  const paint = (progress) => {
    view.bar.style.width = `${Math.max(0, Math.min(100, progress.percent))}%`;
    if (progress.state === 'waiting') {
      // The reason for the wait is what onStatus just wrote; a percent that has
      // not moved yet must not take its place.
      return;
    }
    if (progress.state === 'finishing') {
      view.stateLabel.textContent = 'finishing…';
      return;
    }
    // Tenths: a shared project can carry a movie, and a whole percent of it
    // is minutes of a phone's uplink.
    view.stateLabel.textContent = `${Number(progress.percent).toFixed(1)}% · ${progress.speed}`;
  };
  const saved = await uploadChunkedFile(file, {
    sessionsUrl: state.meta?.uploads_base || api('/uploads/sessions'),
    dir: dir || '',
    headers: guestHeaders,
    onProgress: paint,
    onStatus: (message) => {
      view.stateLabel.textContent = message;
    },
  });
  view.bar.style.width = '100%';
  view.stateLabel.textContent = `done · ${formatBytes(saved?.bytes ?? file.size)}`;
  return saved;
}

async function uploadFiles(files) {
  if (!files || !files.length) return;
  if (needsJoin()) {
    setError('Introduce yourself first.');
    return;
  }
  setError('');
  const list = byId('upload-list');
  for (const file of files) {
    const view = uploadRow(file);
    list.append(view.item);
    try {
      const saved = await uploadOne(file, state.path, view);
      view.stateLabel.textContent = `done · ${saved?.name ?? file.name}`;
    } catch (error) {
      view.stateLabel.textContent = `error: ${error.message}`;
    }
  }
  setStatus('Upload complete.');
  await loadFiles(state.path);
}

// -- wiring ------------------------------------------------------------------

function wire() {
  const portal = byId('portal');
  state.token = portal.dataset.token || '';

  for (const button of document.querySelectorAll('.portalTab')) {
    button.addEventListener('click', () => selectTab(button.dataset.tab));
  }

  byId('join-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    setError('');
    try {
      await join(byId('join-name'), byId('join-code'));
    } catch (error) {
      setError(error.message);
    }
  });

  byId('upload-gate').addEventListener('submit', async (event) => {
    event.preventDefault();
    setError('');
    try {
      await join(byId('upload-name'), byId('upload-code'));
      selectTab('upload');
    } catch (error) {
      setError(error.message);
    }
  });

  byId('chat-form').addEventListener('submit', (event) => {
    event.preventDefault();
    sendMessage(byId('chat-input').value);
  });

  byId('topic-form').addEventListener('submit', (event) => {
    event.preventDefault();
    createTopic(byId('topic-title').value.trim(), byId('topic-message').value);
  });

  byId('chat-back').addEventListener('click', () => {
    state.topic = null;
    show(byId('chat-thread'), false);
    show(byId('chat-list'), true);
    renderChats();
    renderGuest();
  });

  byId('file-mkdir').addEventListener('click', makeFolder);

  const drop = byId('upload-drop');
  const input = byId('upload-input');
  input.addEventListener('change', () => {
    uploadFiles(input.files);
    input.value = '';
  });
  if (drop) {
    for (const name of ['dragenter', 'dragover']) {
      drop.addEventListener(name, (event) => {
        event.preventDefault();
        drop.classList.add('portalDrop--over');
      });
    }
    for (const name of ['dragleave', 'drop']) {
      drop.addEventListener(name, (event) => {
        event.preventDefault();
        drop.classList.remove('portalDrop--over');
      });
    }
    drop.addEventListener('drop', (event) => {
      const files = event.dataTransfer && event.dataTransfer.files;
      uploadFiles(files);
    });
  }
  // A file dropped anywhere but the panel must not navigate away from the portal.
  document.addEventListener('dragover', (event) => event.preventDefault());
  document.addEventListener('drop', (event) => {
    if (!drop || !drop.contains(event.target)) event.preventDefault();
  });
}

async function main() {
  wire();
  selectTab('files');
  try {
    await loadProject();
    await loadFiles('');
  } catch (error) {
    setError(error.message);
    setStatus('');
  }
}

main();
