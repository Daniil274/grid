/**
 * The composer: auto-growing input, attachments, send/stop/continue, and the
 * keyboard contract.
 *
 * While the agent works, Send stays next to Stop: a message sent then is
 * delivered now, at the agent's next step or after its turn - as picked in the
 * delivery menu, or by the decision model on "Auto" (web_chat/delivery.py).
 *
 * The first Stop lets the agent finish its current step; while it does, the
 * button reads "Stop now" and a second press cancels the turn outright.
 *
 * Images are shrunk and sent to the model; other files are uploaded into the
 * workspace and linked in the next message. Both can be picked, pasted or
 * dropped, previewed and removed before sending, with text optional.
 *
 * Continue appears while the conversation ends with a turn that stopped early
 * and can still be resumed (`store.resumable`).
 *
 * A notebook sheet (ui/notebook.js, hooked in via `attachNotebook`) joins the
 * message as one more image, but unlike typed text it is not cleared on
 * submit: the draft stays on screen until the chat controller reports the
 * message accepted (`routed`, or the delivery/queue pair) for exactly this
 * send. A refusal or an uncertain outcome leaves everything in place to retry.
 * Finished sheets render in this same tray, next to the files, as ordinary
 * attachment thumbnails (`traySheets()`): pencil on the left edits that
 * sheet, cross on the right removes it. The panel has no overview and no
 * send button of its own — sending stays here, exactly once.
 * Several sheets join the same way (`sheetImages()`), optionally as
 * original/markup pairs whose real positions the text then explains. A tray
 * image's pencil hands the finished image to the panel (`editAttachment`);
 * when the panel keeps it as its own document it takes it out of the tray
 * (`takeImage`), so the original is not sent a second time from the tray.
 */

import { h, icon } from "../lib/dom.js";
import { CHUNKED_UPLOAD_THRESHOLD, uploadChunkedFile } from "../files/transfer.js";
import { ACCEPTED_TYPES, MAX_IMAGES, imageToDataUrl, rejectReason, sniffImageType } from "../lib/images.js";
import { fileSize, withFiles } from "../lib/files.js";
import { api } from "../net/api.js";
import { ICONS } from "./icons.js";
import { toast } from "./toast.js";

const MAX_HEIGHT_PX = 240;

/** A finger-first device, where Enter belongs to the text and not to Send. */
const touchPrimary = () => globalThis.matchMedia?.("(pointer: coarse)")?.matches === true;

export function createComposer({
  input,
  sendButton,
  stopButton,
  deliverySelect,
  continueButton,
  attachButton,
  audioButton = null,
  tools = null,
  fileInput,
  tray,
  store,
  onSend,
  onStop,
  onContinue,
}) {
  const root = input.closest(".composer") ?? input.parentElement;
  // Pending entries reserve a place immediately, including across overlapping drops.
  let attachments = [];
  let nextId = 0;
  // Хук блокнота (attachNotebook) и ожидание принятия его отправки: пока
  // сервер не подтвердил именно это сообщение, лист и текст не очищаются,
  // а повторный Send отключён (Stop при этом остаётся доступным).
  let notebookHooks = null;
  let notebookPending = false;
  const textListeners = new Set();
  const notifyText = () => { for (const listener of [...textListeners]) listener(input.value); };
  // Панель нового образца говорит hasInk() (чернила есть хотя бы на одном
  // листе); прежняя hasSheet() остаётся запасным вариантом совместимости.
  const sheetPresent = () =>
    typeof notebookHooks?.hasInk === "function"
      ? Boolean(notebookHooks.hasInk())
      : Boolean(notebookHooks?.hasSheet?.());
  const uploads = () => store.get().uploads ?? { enabled: false, max_file_mb: 32768, max_files: 10 };
  const count = (kind) => attachments.filter((item) => item.kind === kind).length;

  // The field's height follows its text, so whatever fills it in code - a
  // dictation result, a prompt chip, "edit message" - has to grow it exactly as
  // typing does. While the recording bar stands in for the input (see
  // `.composer.is-recording .composer__input`) the field has no layout at all
  // and `scrollHeight` reads 0: writing that as the height left a slit of a
  // field once it was shown again. A measurement that cannot be taken is
  // remembered and taken by the next sync that finds the field laid out.
  let needsMeasure = false;

  const resize = () => {
    if (!input.scrollHeight) {
      needsMeasure = true;
      return;
    }
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, MAX_HEIGHT_PX)}px`;
    needsMeasure = false;
  };

  // The label is the button's text node; the icon before it stays.
  const stopLabel = [...stopButton.childNodes].find((node) => node.nodeType === Node.TEXT_NODE && node.textContent.trim())
    ?? stopButton.appendChild(document.createTextNode("Stop"));

  const hasContent = () => Boolean(input.value.trim()) || attachments.length > 0 || sheetPresent();
  const pending = () => attachments.some((item) => item.pending);

  const syncButtons = ({ streaming, stopping, resumable, restartPending, compacting, transcribing = false }) => {
    // While the agent works a message can still be sent: the chosen delivery
    // (or the decision model) says when it reaches the agent.
    const recording = root.classList.contains("is-recording");
    sendButton.hidden = Boolean(audioButton) && (recording || !hasContent());
    if (audioButton) {
      audioButton.hidden = !recording && hasContent();
      // A recording being recognized is not a recording to stop: the button
      // waits for the transcription instead of starting a new one.
      audioButton.disabled = transcribing || (!recording && Boolean(streaming || restartPending || compacting));
    }
    // Only tie the delivery menu to the streaming state, never to the input's
    // text: toggling it on every keystroke shoved the Send / Stop buttons
    // around while the user typed.
    deliverySelect.hidden = !streaming;
    stopButton.hidden = !streaming;
    stopLabel.textContent = stopping ? "Stop now" : "Stop";
    stopButton.title = stopping
      ? "The agent is finishing its current step - click to stop it right now"
      : "Stop after the current step";
    stopButton.setAttribute("aria-label", stopping ? "Stop now" : "Stop after the current step");
    sendButton.disabled = transcribing || restartPending || compacting || pending() || notebookPending || !hasContent();
    continueButton.disabled = Boolean(restartPending || compacting);
    continueButton.hidden = recording || transcribing || streaming || !resumable;
    attachButton.disabled = count("image") >= MAX_IMAGES && (!uploads().enabled || count("file") >= uploads().max_files);
    fileInput.setAttribute("accept", uploads().enabled ? "" : ACCEPTED_TYPES.join(","));
    attachButton.title = uploads().enabled ? "Attach files (or paste / drop them)" : "Attach images (or paste / drop them)";
    attachButton.setAttribute("aria-label", uploads().enabled ? "Attach files" : "Attach images");
    input.setAttribute("aria-busy", String(streaming || compacting));
  };
  const sync = () => {
    syncButtons(store.get());
    // The field is back on screen (or was filled while hidden): measure it now.
    if (needsMeasure) resize();
  };

  const renderTray = () => {
    // Миниатюры готовых листов блокнота — в этом же лотке, рядом с файлами:
    // панель отдаёт данные хуком traySheets(), а элементы здесь — штатные
    // .attachment (карандаш слева, крестик справа), как у обычных картинок.
    // Миниатюры только показывают листы: в отправку они не идут второй раз,
    // источником картинок остаётся sheetImages() при submit.
    const sheets = (() => {
      try {
        const items = notebookHooks?.traySheets?.();
        return Array.isArray(items)
          ? items.filter((item) => item && item.id != null && typeof item.src === "string" && item.src)
          : [];
      } catch {
        return [];
      }
    })();
    tray.replaceChildren(
      ...attachments.map(({ id, kind, name, url, bytes, statusText, pending: loading }) =>
        h(
          kind === "image" && !loading ? "div.attachment" : "div.attachment.attachment--file",
          { "aria-busy": String(loading) },
          // Карандаш — слева от миниатюры, крестик остаётся справа; сама
          // миниатюра по-прежнему открывается обычным нажатием, поэтому у
          // карандаша клик не всплывает к просмотру. Редактировать можно
          // только готовую картинку и только если панель это умеет.
          kind === "image" && !loading && typeof notebookHooks?.editAttachment === "function"
            ? h(
                "button.attachment__edit",
                {
                  type: "button",
                  title: "Edit image",
                  "aria-label": `Edit ${name}`,
                  on: {
                    click: (event) => {
                      event?.stopPropagation?.();
                      notebookHooks?.editAttachment?.({ id, src: url });
                    },
                  },
                },
                icon(ICONS.edit, { size: 12 }),
              )
            : null,
          kind === "image" && !loading
            ? h("img.attachment__img", { src: url, alt: name })
            : [icon(ICONS.file, { size: 22 }), h("div.attachment__info", {},
              h("span.attachment__name", { text: name, title: name }),
              h("span.attachment__size", { text: loading ? (statusText || "Preparing…") : fileSize(bytes) }))],
          h(
            "button.attachment__remove",
            { type: "button", title: "Remove attachment", "aria-label": `Remove ${name}`, on: { click: () => remove(id) } },
            icon(ICONS.close, { size: 12 }),
          ),
        ),
      ),
      ...sheets.map(({ id, src, name }) => {
        const label = typeof name === "string" && name ? name : "Notebook sheet";
        return h(
          "div.attachment",
          {},
          h(
            "button.attachment__edit",
            {
              type: "button",
              title: "Edit sheet",
              "aria-label": `Edit ${label}`,
              on: {
                click: (event) => {
                  event?.stopPropagation?.();
                  notebookHooks?.editSheet?.(id);
                },
              },
            },
            icon(ICONS.edit, { size: 12 }),
          ),
          // Миниатюра листа, как раньше у панели, открывает редактор этого
          // документа; у обычных вложений клик по миниатюре остаётся просмотром.
          h("img.attachment__img", { src, alt: label, on: { click: () => notebookHooks?.editSheet?.(id) } }),
          h(
            "button.attachment__remove",
            {
              type: "button",
              title: "Remove sheet",
              "aria-label": `Remove ${label}`,
              on: { click: () => notebookHooks?.removeSheet?.(id) },
            },
            icon(ICONS.close, { size: 12 }),
          ),
        );
      }),
    );
    tray.hidden = attachments.length === 0 && sheets.length === 0;
    sync();
  };

  const remove = (id) => {
    const target = attachments.find((item) => item.id === id);
    target?.controller?.abort();
    attachments = attachments.filter((item) => item.id !== id);
    renderTray();
  };

  /** Preview supported images; upload other files and keep the server's actual path. */
  const attach = async (files) => {
    for (const file of files) {
      // Judge pictures by their bytes, not their label: Android pickers hand
      // over real images with an empty or wrong file.type.
      const item = { id: (nextId += 1), kind: null, name: file.name || "Image", bytes: file.size, pending: true };
      attachments.push(item);
      renderTray();
      const sniffed = await sniffImageType(file);
      if (!attachments.includes(item)) continue;
      const kind = (sniffed || ACCEPTED_TYPES.includes(file.type)) ? "image" : "file";
      const limits = uploads();
      const maximum = kind === "image" ? MAX_IMAGES : limits.max_files;
      const reason = kind === "image" ? rejectReason(file, sniffed)
        : !limits.enabled ? "File uploads are off on this server."
        : file.size > limits.max_file_mb * 1024 * 1024 ? `${file.name} is larger than ${limits.max_file_mb} MB.` : null;
      if (reason) {
        remove(item.id);
        toast(reason, { tone: "error" });
        continue;
      }
      if (count(kind) >= maximum) {
        remove(item.id);
        toast(`A message can carry at most ${maximum} ${kind === "image" ? "images" : "files"}.`, { tone: "error" });
        continue;
      }
      item.kind = kind;
      renderTray();
      try {
        if (kind === "image") item.url = await imageToDataUrl(file);
        else if (file.size > CHUNKED_UPLOAD_THRESHOLD) {
          const contextId = store.get().contextId;
          const sessionsUrl = contextId
            ? `/api/workspace/uploads/sessions?context=${encodeURIComponent(contextId)}`
            : "/api/workspace/uploads/sessions";
          item.controller = new AbortController();
          const uploaded = await uploadChunkedFile(file, {
            sessionsUrl,
            signal: item.controller.signal,
            onProgress: ({ percent }) => {
              // Tenths: a message attachment can be hundreds of megabytes, and
              // a whole percent of it takes a while on a phone.
              item.statusText = `Uploading ${Number(percent).toFixed(1)}%…`;
              renderTray();
            },
          });
          Object.assign(item, uploaded);
        }
        else {
          const result = await api.uploadFiles([file], store.get().contextId);
          Object.assign(item, result.files[0]);
        }
        item.pending = false;
      } catch (error) {
        attachments = attachments.filter(({ id }) => id !== item.id);
        toast(kind === "image"
          ? `${file.name || "The image"} could not be read: ${error.message}`
          : error.message, { tone: "error" });
      } finally {
        renderTray();
      }
    }
  };

  /**
   * Листы панели одним списком: новый sheetImages() -> {images, pairs} или
   * прежний одиночный sheetImage(). pairs — нулевые индексы оригиналов
   * внутри images (разметка — следующий элемент). Битый экспорт (не список,
   * пустые/чужие элементы, исключение) — ошибка: отправка прекращается
   * целиком, частично отправлять нельзя.
   */
  const collectSheetImages = () => {
    if (typeof notebookHooks?.sheetImages === "function") {
      const result = notebookHooks.sheetImages();
      if (!result || !Array.isArray(result.images)
        || result.images.some((image) => typeof image !== "string" || !image)) {
        throw new Error("Notebook sheets could not be prepared for sending.");
      }
      if (result.pairs !== undefined && !Array.isArray(result.pairs)) {
        throw new Error("Notebook sheets could not be prepared for sending.");
      }
      const pairs = [...new Set((result.pairs ?? []).filter(
        (index) => Number.isInteger(index) && index >= 0 && result.images[index + 1] !== undefined,
      ))].sort((a, b) => a - b);
      return { images: [...result.images], pairs };
    }
    const sheet = notebookHooks?.sheetImage?.() ?? null;
    if (sheet === null) return { images: [], pairs: [] };
    if (typeof sheet !== "string" || !sheet) {
      throw new Error("Notebook sheets could not be prepared for sending.");
    }
    return { images: [sheet], pairs: [] };
  };

  /** Пояснение парам с реальными (1-based) номерами в итоговом списке картинок. */
  const pairNote = (trayCount, pairs) =>
    pairs
      .map((index) => {
        const original = trayCount + index + 1;
        return `Images ${original} and ${original + 1}: ${original} is the original, ${original + 1} is its marked-up copy.`;
      })
      .join("\n");

  const submit = () => {
    if (notebookPending || store.get().restartPending || store.get().compacting || pending() || !hasContent()) return;
    // Незавершённое редактирование запрещает отправку целиком: панель
    // держит оригинал у себя, и без этой проверки он ушёл бы без разметки.
    // Блокирует только строгое false; исключение панели — тоже отказ.
    let allowed;
    try {
      allowed = notebookHooks?.beforeSubmit?.();
    } catch (error) {
      toast(error?.message || "Editing could not be finished before sending.", { tone: "error" });
      return;
    }
    if (allowed === false) {
      toast("Finish editing the image before sending.", { tone: "error" });
      return;
    }
    const trayImages = attachments.filter((item) => item.kind === "image").map((item) => item.url);
    // Листы блокнота - те же штатные картинки сообщения, только созданные
    // на месте; лимит картинок общий, и превышение не отправляет ничего
    // (черновик остаётся на экране). Ошибка экспорта — тоже полный отказ
    // до beginSend и очистки, частично не отправляем.
    let sheetData;
    try {
      sheetData = collectSheetImages();
    } catch (error) {
      toast(error?.message || "Notebook sheets could not be prepared for sending.", { tone: "error" });
      return;
    }
    const images = [...trayImages, ...sheetData.images];
    if (images.length > MAX_IMAGES) {
      toast(`A message can carry at most ${MAX_IMAGES} images.`, { tone: "error" });
      return;
    }
    // Пояснение парам ставим ДО блока withFiles: Attached files закрывает
    // текст последним, иначе его разбор потерял бы список файлов.
    const note = pairNote(trayImages.length, sheetData.pairs);
    const text = withFiles(
      [input.value.trim(), note].filter(Boolean).join("\n\n"),
      attachments.filter((item) => item.kind === "file"),
    );
    const delivery = store.get().streaming && !deliverySelect.hidden && deliverySelect.value !== "auto" ? deliverySelect.value : null;
    // С листом или с вложениями текст/вложения/штрихи НЕ очищаются здесь:
    // контроллер чата вызовет onAccepted только на сигнале принятия именно
    // этого сообщения (routed - для нового хода, delivery+queue - для
    // сообщения во время работы агента), а onRefused - при отказе или
    // неопределённом исходе. Тогда блокнот сам снимет ровно то, что было
    // отправлено и с тех пор не изменилось.
    //
    // Чисто текстовая отправка без листа и вложений поле очищает сразу
    // (привычный вид), но принятие всё равно идёт через те же колбэки:
    // локальный черновик блокнота снимает только onAccepted, а onRefused
    // возвращает отправленный текст, если поле с тех пор не трогали.
    const keepUntilAccepted = sheetData.images.length > 0 || attachments.length > 0;
    const ack = notebookHooks?.beginSend?.({
      text: input.value,
      attachmentIds: attachments.map((item) => item.id),
      imagesCount: images.length,
      sheetCount: sheetData.images.length,
      immediateClear: !keepUntilAccepted,
    }) ?? null;
    if (sheetData.images.length > 0 && !ack) return;
    if (!ack) {
      input.value = "";
      attachments = [];
      resize();
      renderTray();
      onSend(text, images, delivery);
      return;
    }
    notebookPending = true;
    const settled = (callback) => (info) => {
      notebookPending = false;
      try { callback?.(info); } finally { sync(); }
    };
    const ackCallbacks = { onAccepted: settled(ack.onAccepted), onRefused: settled(ack.onRefused) };
    if (!keepUntilAccepted) {
      input.value = "";
      attachments = [];
      resize();
    }
    sync();
    onSend(text, images, delivery, ackCallbacks);
  };

  input.addEventListener("input", () => {
    resize();
    sync();
    notifyText();
  });

  // Key events do not identify a soft keyboard. On touch-primary devices,
  // leave plain Enter to the textarea; Send and Ctrl/⌘+Enter remain explicit.
  // keyCode 229 also protects IMEs that report isComposing=false on Enter.
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    const chord = event.metaKey || event.ctrlKey;
    if (!chord && touchPrimary()) return;
    event.preventDefault();
    submit();
  });

  // Pasted files are attachments; a plain text paste stays text.
  input.addEventListener("paste", (event) => {
    const files = [...(event.clipboardData?.files ?? [])];
    if (!files.length) return;
    event.preventDefault();
    void attach(files);
  });

  root.addEventListener("dragover", (event) => {
    if (![...(event.dataTransfer?.types ?? [])].includes("Files")) return;
    event.preventDefault();
    root.classList.add("is-dropping");
  });
  root.addEventListener("dragleave", (event) => {
    if (!root.contains(event.relatedTarget)) root.classList.remove("is-dropping");
  });
  root.addEventListener("drop", (event) => {
    root.classList.remove("is-dropping");
    const files = [...(event.dataTransfer?.files ?? [])];
    if (!files.length) return;
    event.preventDefault();
    void attach(files);
  });

  attachButton.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    const files = [...fileInput.files];
    fileInput.value = ""; // the same file can be picked again
    if (tools) tools.open = false; // the menu stays up while picking, closes on the choice
    void attach(files);
  });

  sendButton.addEventListener("click", submit);
  stopButton.addEventListener("click", onStop);
  continueButton.addEventListener("click", () => onContinue());
  store.subscribe(syncButtons);
  renderTray();

  if (tools) {
    const toggle = tools.querySelector("summary");
    const close = (restoreFocus = false) => {
      tools.open = false;
      toggle.setAttribute("aria-expanded", "false");
      if (restoreFocus) toggle.focus();
    };
    tools.addEventListener("toggle", () => toggle.setAttribute("aria-expanded", String(tools.open)));
    tools.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      // Attach opens the system picker: keep the menu (and the hidden input
      // inside it) alive until the choice comes back. Closing on the same
      // tap hid the input on Android and swallowed the change event. Меню
      // модели живёт отдельной кнопкой в баре и сюда кликами не попадает.
      if (button && button !== attachButton) close();
    });
    document.addEventListener("pointerdown", (event) => {
      if (tools.open && !tools.contains(event.target)) close();
    });
    document.addEventListener("keydown", (event) => {
      if (tools.open && event.key === "Escape") {
        event.preventDefault();
        close(true);
      }
    });
    input.addEventListener("focus", () => close());
  }

  // Keep the jump-to-latest pill clear of the composer. Its height varies with
  // the multiline input, the attachment and queue trays, and the voice panel,
  // so publish the real height instead of hard-coding a bottom offset in CSS.
  const wrap = root.closest?.(".composerWrap");
  if (wrap && typeof ResizeObserver !== "undefined") {
    const publishHeight = () => {
      document.documentElement.style.setProperty(
        "--composer-height",
        `${Math.round(wrap.getBoundingClientRect().height)}px`,
      );
    };
    new ResizeObserver(publishHeight).observe(wrap);
    publishHeight();
  }

  return {
    refresh: sync,
    // Перерисовать лоток целиком (вложения + миниатюры листов блокнота):
    // панель зовёт это, когда листы изменились в покое.
    refreshTray: renderTray,
    focus: () => input.focus(),

    /** Prefill the composer - prompt chips and "edit message" both land here. */
    setValue(value) {
      input.value = value ?? "";
      resize();
      sync();
      notifyText();
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
    },

    get value() {
      return input.value;
    },

    /** Подключить панель блокнота (ui/notebook.js); лист идёт картинкой в сообщении. */
    attachNotebook(hooks) {
      notebookHooks = hooks;
      // Карандаш у готовой картинки появляется вместе с хуком редактирования,
      // а миниатюры готовых листов — вместе с хуком traySheets.
      renderTray();
    },

    /** Слушатель текста: обычный ввод, диктовка и setValue (чипы, правка, черновик). */
    onTextChange(listener) {
      textListeners.add(listener);
      return () => textListeners.delete(listener);
    },

    /**
     * Очистить поле, только если оно всё ещё в точности равно отправленному
     * тексту (поздняя правка во время отправки не теряется).
     * @returns {boolean} очищено ли поле
     */
    clearTextIfMatches(text) {
      if (input.value !== text) return false;
      input.value = "";
      resize();
      sync();
      return true;
    },

    /** Очистить поле без перехвата фокуса (смена чата, применение черновика). */
    clearValue() {
      input.value = "";
      resize();
      sync();
    },

    /** Заменить текст без фокуса и уведомления слушателей (применение черновика блокнота). */
    replaceValue(value) {
      input.value = value ?? "";
      resize();
      sync();
    },

    /** Убрать из лотка вложения, уже принятые сервером (принятие отправки с листом). */
    removeAttachments(ids) {
      const drop = new Set(ids ?? []);
      if (!drop.size) return;
      attachments = attachments.filter((item) => !drop.has(item.id));
      renderTray();
    },

    /** Отправить сейчас; панель зовёт это по «Готово» (та же защита, что у кнопки). */
    submit,

    /**
     * Забрать готовое изображение из лотка в документ панели: изображения
     * панели уезжают листами, и оригинал не должен уйти второй раз из лотка.
     * Синхронно и только при точном совпадении id и src: устаревший или
     * чужой src лоток не трогает.
     * @returns {boolean} забрано ли изображение
     */
    takeImage(id, src) {
      const index = attachments.findIndex(
        (item) => item.id === id && item.kind === "image" && !item.pending && item.url === src,
      );
      if (index === -1) return false;
      attachments.splice(index, 1);
      renderTray();
      return true;
    },

    /** Сколько вложений сейчас в лотке (панель учитывает оставшиеся при «Готово»). */
    attachmentCount() {
      return attachments.length;
    },
  };
}
