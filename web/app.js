(() => {
  "use strict";

  const LARGE_FILE_THRESHOLD = 50 * 1024 * 1024; // 50 MB：单文件 > 50MB 串行上传
  const CHUNKED_THRESHOLD = 16 * 1024 * 1024; // 16 MB：>= 16MB 自动走 8MB 分片断点续传
  const DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024;
  const UPLOAD_SAMPLE_BYTES = 64 * 1024; // 头尾各采样 64KB 防同名误续传（纯字节采样，兼容 HTTP 局域网）
  const MAX_CHUNK_AUTO_RETRIES = 3;
  const MAX_RATE_LIMIT_RETRIES = 10;
  const MAX_CONCURRENT_UPLOADS = 2;
  const HEARTBEAT_INTERVAL_MS = 15000;
  const PONG_TIMEOUT_MS = 8000;

  const state = {
    role: "mobile", // "desktop" | "mobile"
    theme: document.documentElement.dataset.theme === "dark" ? "dark" : "light",
    lanIp: "",
    port: 28888,
    onlineMobileCount: 0,
    messages: [], // 按 id 升序
    messageMap: new Map(),
    hasMore: false,
    loadingMore: false,
    ws: null,
    wsRetryDelay: 1000,
    wsReconnectTimer: null,
    heartbeatTimer: null,
    pongTimer: null,
    authInvalid: false,
    qrCountdownTimer: null,
    qrExpiresAt: 0,
    galleryMsgId: null,
    activeModalId: null,
    lastFocusedEl: null,
    downloadedIds: new Set(),
    // 批量处理 & 删除确认状态
    batchMode: false,
    selectedIds: new Set(),
    batchZipping: false,
    pendingDelete: null, // { mode: 'single' | 'batch', ids: number[] }
    // 上传任务队列
    uploadQueue: [],
    activeUploads: [], // [{ task, isLarge }]
    pausedChunkedTasks: new Set(),
    nextUploadSeq: 1,
    dragDepth: 0,
  };

  // DOM 引用
  const $ = (id) => document.getElementById(id);
  const elConnPill = $("conn-pill");
  const elConnSub = $("conn-sub");
  const elBannerOffline = $("banner-offline");
  const elBannerOfflineText = $("banner-offline-text");
  const elChatScroll = $("chat-scroll");
  const elLoadMoreWrap = $("load-more-wrap");
  const elBtnLoadMore = $("btn-load-more");
  const elEmptyState = $("empty-state");
  const elEmptyHint = $("empty-hint");
  const elMsgList = $("message-list");
  const elUploadList = $("upload-list");
  const elKeepaliveTip = $("upload-keepalive-tip");
  const elTextInput = $("text-input");
  const elBtnSend = $("btn-send");
  const elBtnPickImage = $("btn-pick-image");
  const elBtnPickFile = $("btn-pick-file");
  const elInputImage = $("input-image");
  const elInputFile = $("input-file");
  const elBtnTheme = $("btn-theme");
  const elThemeIco = $("theme-ico");
  const elMetaThemeColor = $("meta-theme-color");
  const elNormalHeader = $("normal-header");
  const elBatchHeader = $("batch-header");
  const elBatchCount = $("batch-count");
  const elBtnBatch = $("btn-batch");
  const elBtnBatchSelectAll = $("btn-batch-select-all");
  const elBtnBatchDone = $("btn-batch-done");
  const elComposerBar = $("composer-bar");
  const elBatchBar = $("batch-bar");
  const elBtnBatchCopy = $("btn-batch-copy");
  const elBtnBatchZip = $("btn-batch-zip");
  const elBatchZipLabel = $("batch-zip-label");
  const elBtnBatchDelete = $("btn-batch-delete");
  const elDeleteModal = $("delete-modal");
  const elDeleteTitle = $("delete-title");
  const elDeleteDesc = $("delete-desc");
  const elDeleteFileOpt = $("delete-file-opt");
  const elChkDeleteSingleFiles = $("chk-delete-single-files");
  const elBtnDeleteConfirm = $("btn-delete-confirm");
  const elBtnQr = $("btn-qr");
  const elBtnOpenDir = $("btn-open-dir");
  const elBtnClear = $("btn-clear");
  const elDropOverlay = $("drop-overlay");
  const elQrModal = $("qr-modal");
  const elQrImg = $("qr-img");
  const elQrAddr = $("qr-addr");
  const elQrTimer = $("qr-timer");
  const elBtnQrRefresh = $("btn-qr-refresh");
  const elBtnAuthReset = $("btn-auth-reset");
  const elClearModal = $("clear-modal");
  const elChkDeleteFiles = $("chk-delete-files");
  const elBtnClearConfirm = $("btn-clear-confirm");
  const elGallery = $("image-gallery");
  const elGalleryName = $("gallery-name");
  const elGalleryImg = $("gallery-img");
  const elGalleryOpr = $("gallery-opr");
  const elBtnGalleryClose = $("btn-gallery-close");
  const elToast = $("toast");
  const elToastIco = $("toast-ico");
  const elToastText = $("toast-text");

  function applyTheme(theme, { persist = true, syncDesktop = true } = {}) {
    const normalized = theme === "dark" ? "dark" : "light";
    state.theme = normalized;
    document.documentElement.dataset.theme = normalized;
    if (elMetaThemeColor) {
      elMetaThemeColor.setAttribute("content", normalized === "dark" ? "#14171c" : "#ffffff");
    }
    if (elThemeIco) {
      const iconName = normalized === "dark" ? "sun" : "moon";
      elThemeIco.innerHTML = `<use href="#lucide-${iconName}"></use>`;
    }
    if (elBtnTheme) {
      const label = normalized === "dark" ? "切换浅色模式" : "切换深色模式";
      elBtnTheme.title = label;
      elBtnTheme.setAttribute("aria-label", label);
    }
    if (persist) {
      try {
        localStorage.setItem("dropdesk_theme", normalized);
      } catch (_) {}
    }
    if (syncDesktop && state.role === "desktop" && window.pywebview && window.pywebview.api) {
      try {
        window.pywebview.api.set_theme(normalized);
      } catch (_) {}
    }
  }

  function toggleTheme() {
    applyTheme(state.theme === "dark" ? "light" : "dark", { persist: true, syncDesktop: true });
  }

  let toastTimer = null;

  function showToast(text, type = "ok") {
    elToastText.textContent = text;
    const iconName = type === "error" ? "alert-circle" : "check";
    elToastIco.innerHTML = `<use href="#lucide-${iconName}"></use>`;
    elToast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      elToast.hidden = true;
    }, 2400);
  }

  function svgIcon(name, cls = "ld-ico") {
    return `<svg class="${cls}" aria-hidden="true"><use href="#lucide-${name}"></use></svg>`;
  }

  /* From Uiverse.io by vinodjangid07 - https://uiverse.io/vinodjangid07/smart-emu-83
   * MIT License, Copyright (c) vinodjangid07 (Vinod Jangid)
   */
  const EMU_TRASH_SVG =
    '<svg viewBox="0 0 448 512" class="ld-emu-svg" aria-hidden="true"><path d="M135.2 17.7L128 32H32C14.3 32 0 46.3 0 64S14.3 96 32 96H416c17.7 0 32-14.3 32-32s-14.3-32-32-32H320l-7.2-14.3C307.4 6.8 296.3 0 284.2 0H163.8c-12.1 0-23.2 6.8-28.6 17.7zM416 128H32L53.2 467c1.6 25.3 22.6 45 47.9 45H346.9c25.3 0 46.3-19.7 47.9-45L416 128z"></path></svg>';

  function createEmuDeleteButton(onClick, label = "删除") {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ld-emu-del ld-emu-del--sm";
    btn.dataset.label = label;
    btn.title = label;
    btn.setAttribute("aria-label", label);
    btn.innerHTML = EMU_TRASH_SVG;
    btn.addEventListener("click", onClick);
    return btn;
  }

  /* From Uiverse.io by nazar-gavrylyk - https://uiverse.io/nazar-gavrylyk/evil-dragon-24
   * MIT License, Copyright (c) nazar-gavrylyk (Nazar)
   */
  const DRAGON_ARROW_SVG =
    '<svg class="ld-dragon-icon" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><path stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M12 19V5m0 14-4-4m4 4 4-4"></path></svg>';

  function createDragonDownloadButton(msg, { downloadLabel = "下载", large = false, onDark = false } = {}) {
    const isDesktop = state.role === "desktop";
    const initialLabel = isDesktop ? "打开目录" : downloadLabel;
    const doneLabel = isDesktop ? "打开目录" : "再次下载";
    const wrap = document.createElement("div");
    wrap.className = "ld-dragon-wrap";

    const label = document.createElement("label");
    label.className = "ld-dragon-label";
    if (large) label.classList.add("ld-dragon-label--lg");
    if (onDark) label.classList.add("ld-dragon-label--on-dark");
    label.setAttribute("tabindex", "0");
    label.setAttribute("role", "button");
    label.dataset.dragonMsgId = String(msg.id);

    const input = document.createElement("input");
    input.type = "checkbox";
    input.className = "ld-dragon-input";

    const circle = document.createElement("span");
    circle.className = "ld-dragon-circle";
    circle.innerHTML = `${DRAGON_ARROW_SVG}<div class="ld-dragon-square"></div>`;

    const titleDownload = document.createElement("p");
    titleDownload.className = "ld-dragon-title";
    titleDownload.textContent = initialLabel;

    const titleDone = document.createElement("p");
    titleDone.className = "ld-dragon-title";
    titleDone.textContent = doneLabel;

    label.appendChild(input);
    label.appendChild(circle);
    label.appendChild(titleDownload);
    label.appendChild(titleDone);
    wrap.appendChild(label);

    const markDoneStatic = () => {
      input.checked = true;
      label.classList.add("is-done");
      label.setAttribute("aria-label", doneLabel);
      label.title = doneLabel;
    };

    let busy = false;
    if (state.downloadedIds.has(msg.id)) {
      markDoneStatic();
    } else {
      label.setAttribute("aria-label", initialLabel);
      label.title = initialLabel;
    }

    const prefersReducedMotion = () =>
      Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

    const activate = async (ev) => {
      ev.preventDefault();
      if (busy) return;
      busy = true;
      let deferredUnlock = false;

      try {
        // 电脑端文件已在本地：直接精准打开所在目录，不重复下载、不锁死 3.95s 等待
        if (isDesktop) {
          const res = await revealLocalFile(msg.id);
          if (res && res.ok === false) return;
          state.downloadedIds.add(msg.id);
          markDoneStatic();
          return;
        }

        // 手机端已完成变绿态：触发再次下载并重播动效（减弱动画下直接保持静态完成态）
        if (label.classList.contains("is-done")) {
          const okAgain = await triggerNativeFileDownload(msg);
          if (!okAgain) return;
          state.downloadedIds.add(msg.id);
          if (prefersReducedMotion()) {
            markDoneStatic();
            return;
          }
          label.classList.remove("is-done");
          input.checked = false;
          void label.offsetWidth;
          input.checked = true;
          label.setAttribute("aria-label", "正在下载...");
          deferredUnlock = true;
          setTimeout(() => {
            busy = false;
            markDoneStatic();
          }, 3950);
          return;
        }

        // 手机端首次点击：触发原生下载，立即写入 downloadedIds 防期间重绘丢状态
        const ok = await triggerNativeFileDownload(msg);
        if (!ok) return;
        state.downloadedIds.add(msg.id);

        if (prefersReducedMotion()) {
          markDoneStatic();
          return;
        }
        input.checked = true;
        label.setAttribute("aria-label", "正在下载...");
        deferredUnlock = true;
        setTimeout(() => {
          busy = false;
          markDoneStatic();
        }, 3950);
      } finally {
        if (!deferredUnlock) {
          busy = false;
        }
      }
    };

    label.addEventListener("click", activate);
    label.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        activate(ev);
      }
    });

    return wrap;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function formatTimeLabel(tsMs) {
    const d = new Date(tsMs);
    const now = new Date();
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    const sameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    if (sameDay) return `${hh}:${mm}`;
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    const isYesterday =
      d.getFullYear() === yesterday.getFullYear() &&
      d.getMonth() === yesterday.getMonth() &&
      d.getDate() === yesterday.getDate();
    if (isYesterday) return `昨天 ${hh}:${mm}`;
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    if (d.getFullYear() === now.getFullYear()) return `${m}-${day} ${hh}:${mm}`;
    return `${d.getFullYear()}-${m}-${day} ${hh}:${mm}`;
  }

  function getFileIconMeta(fileName) {
    const ext = (fileName.split(".").pop() || "").toLowerCase();
    if (["txt", "md", "pdf", "doc", "docx", "rtf", "ppt", "pptx"].includes(ext)) {
      return { icon: "file-text", cls: "ld-file-badge--doc" };
    }
    if (["xls", "xlsx", "csv"].includes(ext)) {
      return { icon: "file-spreadsheet", cls: "ld-file-badge--sheet" };
    }
    if (["py", "js", "ts", "jsx", "tsx", "json", "html", "css", "xml", "yml", "yaml", "sh", "sql", "go", "rs", "java", "c", "cpp"].includes(ext)) {
      return { icon: "file-code", cls: "ld-file-badge--code" };
    }
    if (["zip", "rar", "7z", "tar", "gz", "bz2", "xz"].includes(ext)) {
      return { icon: "file-archive", cls: "ld-file-badge--zip" };
    }
    if (["mp4", "mkv", "mov", "avi", "webm", "flv", "m4v", "wmv"].includes(ext)) {
      return { icon: "file-video", cls: "ld-file-badge--video" };
    }
    if (["mp3", "wav", "flac", "aac", "m4a", "ogg", "opus"].includes(ext)) {
      return { icon: "file-audio", cls: "ld-file-badge--audio" };
    }
    if (["apk", "exe", "msi", "dmg", "deb", "rpm"].includes(ext)) {
      return { icon: "package", cls: "ld-file-badge--pkg" };
    }
    if (["jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "heic"].includes(ext)) {
      return { icon: "file-image", cls: "ld-file-badge--doc" };
    }
    return { icon: "file", cls: "" };
  }

  function linkifyText(container, text) {
    const urlRegex = /(https?:\/\/[^\s<>"']+)/g;
    let lastIndex = 0;
    let match;
    while ((match = urlRegex.exec(text)) !== null) {
      if (match.index > lastIndex) {
        container.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
      }
      const url = match[0];
      const a = document.createElement("a");
      a.href = url;
      a.textContent = url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.addEventListener("click", (ev) => {
        if (state.batchMode) {
          ev.preventDefault();
          return;
        }
        if (state.role === "desktop") {
          ev.preventDefault();
          if (window.pywebview && window.pywebview.api) {
            window.pywebview.api.open_external_url(url);
          } else {
            window.open(url, "_blank", "noopener");
          }
        }
      });
      container.appendChild(a);
      lastIndex = urlRegex.lastIndex;
    }
    if (lastIndex < text.length) {
      container.appendChild(document.createTextNode(text.slice(lastIndex)));
    }
  }

  // 一键复制（纯 HTTP 非安全上下文自动降级为隐藏 textarea + execCommand）
  async function copyText(text) {
    if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        showToast("已复制到剪贴板");
        return;
      } catch (_) {
        // 降级执行
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, text.length);
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    document.body.removeChild(ta);
    showToast(ok ? "已复制到剪贴板" : "复制失败，请长按手动选择", ok ? "ok" : "error");
  }

  async function apiFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set("X-DropDesk-Client", "1");
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...options,
      headers,
    });
    if (resp.status === 403) {
      handleAuthInvalid();
      throw new Error("未配对或口令已重置");
    }
    return resp;
  }

  function handleAuthInvalid() {
    if (state.authInvalid) return;
    state.authInvalid = true;
    clearTimeout(state.wsReconnectTimer);
    clearInterval(state.heartbeatTimer);
    if (state.ws) {
      try {
        state.ws.close();
      } catch (_) {}
    }
    elConnPill.className = "ld-status-pill ld-status-pill--offline";
    elConnSub.textContent = "配对已失效";
    elBannerOfflineText.textContent = "口令已在电脑端重置，请重新扫码连接";
    elBannerOffline.hidden = false;
  }

  function updateHeaderStatus(connected) {
    if (state.authInvalid) return;
    if (!connected) {
      elConnPill.className = "ld-status-pill ld-status-pill--connecting";
      elConnSub.textContent = "正在重连...";
      elBannerOfflineText.textContent = "连接已断开，正在尝试自动重连...";
      elBannerOffline.hidden = false;
      return;
    }
    elBannerOffline.hidden = true;
    elConnPill.className = "ld-status-pill ld-status-pill--online";
    if (state.role === "desktop") {
      elConnSub.textContent =
        state.onlineMobileCount > 0
          ? `手机在线 (${state.onlineMobileCount}) · ${state.lanIp}:${state.port}`
          : `等待扫码 · ${state.lanIp}:${state.port}`;
    } else {
      elConnSub.textContent = "局域网直传已连接";
    }
  }

  function isNearBottom() {
    return elChatScroll.scrollHeight - elChatScroll.scrollTop - elChatScroll.clientHeight < 90;
  }

  function scrollToBottom() {
    requestAnimationFrame(() => {
      elChatScroll.scrollTop = elChatScroll.scrollHeight;
    });
  }

  function fireNativeAnchorDownload(url, fileName) {
    const tmp = document.createElement("a");
    tmp.href = url;
    tmp.setAttribute("download", fileName || "");
    tmp.style.display = "none";
    document.body.appendChild(tmp);
    tmp.click();
    document.body.removeChild(tmp);
  }

  // 原生下载：签名有效时同步触发 <a download> 交给安卓系统下载管理器；临期或缺失时先刷新校验
  async function triggerNativeFileDownload(msg) {
    const nowSec = Math.floor(Date.now() / 1000);
    const needRefresh =
      !msg.download_url || !msg.download_exp || msg.download_exp - nowSec < 60 || !msg.file_exists;
    if (!needRefresh) {
      fireNativeAnchorDownload(msg.download_url, msg.file_name);
      return true;
    }
    try {
      const resp = await apiFetch(`/api/files/${msg.id}/sign`, { method: "POST" });
      const data = await resp.json();
      if (!resp.ok) {
        if (data.missing) {
          msg.file_exists = false;
          renderMessages();
        }
        showToast(data.error || "文件暂不可用", "error");
        return false;
      }
      msg.download_url = data.download_url;
      if (data.raw_url) msg.raw_url = data.raw_url;
      msg.download_exp = data.exp;
      msg.file_exists = true;
      fireNativeAnchorDownload(data.download_url, msg.file_name);
      return true;
    } catch (err) {
      showToast(err.message || "无法获取下载链接", "error");
      return false;
    }
  }

  function openGallery(msg) {
    state.galleryMsgId = msg.id;
    elGalleryName.textContent = `${msg.file_name} (${formatBytes(msg.file_size)})`;
    elGalleryImg.onerror = () => {
      if (msg.thumb_url && elGalleryImg.src.indexOf(msg.thumb_url) === -1) {
        elGalleryImg.onerror = null;
        elGalleryImg.src = msg.thumb_url;
        showToast("原图已被移动或删除，当前仅显示缩略图", "error");
      }
    };
    elGalleryImg.src = msg.raw_url || msg.thumb_url || "";
    elGalleryOpr.innerHTML = "";
    elGalleryOpr.appendChild(
      createDragonDownloadButton(msg, { downloadLabel: "保存原图", large: true, onDark: true })
    );
    openModal("image-gallery");
  }

  function syncMessageDragonDone(msgId) {
    if (!state.downloadedIds.has(msgId)) return;
    const doneLabel = state.role === "desktop" ? "打开目录" : "再次下载";
    elMsgList
      .querySelectorAll(`.ld-dragon-label[data-dragon-msg-id="${msgId}"]`)
      .forEach((lbl) => {
        const inp = lbl.querySelector(".ld-dragon-input");
        if (inp) inp.checked = true;
        lbl.classList.add("is-done");
        lbl.setAttribute("aria-label", doneLabel);
        lbl.title = doneLabel;
      });
  }

  function closeGallery() {
    const closedId = state.galleryMsgId;
    elGalleryImg.onerror = null;
    elGalleryImg.src = "";
    state.galleryMsgId = null;
    closeModal("image-gallery");
    if (closedId !== null) {
      syncMessageDragonDone(closedId);
    }
  }

  function createMessageNode(msg) {
    const isSelf = msg.sender === state.role;
    const row = document.createElement("div");
    row.className = `ld-row ${isSelf ? "ld-row--self" : "ld-row--peer"}`;
    if (state.selectedIds.has(msg.id)) {
      row.classList.add("is-selected");
    }
    row.dataset.msgId = String(msg.id);

    const checkBox = document.createElement("span");
    checkBox.className = "ld-select-check ld-cheetah-box";
    checkBox.setAttribute("aria-hidden", "true");
    const checkFill = document.createElement("span");
    checkFill.className = "ld-cheetah-fill";
    checkBox.appendChild(checkFill);

    row.addEventListener("click", (ev) => {
      if (!state.batchMode) return;
      ev.preventDefault();
      ev.stopPropagation();
      toggleSelectMessage(msg.id, row);
    });

    const avatar = document.createElement("div");
    avatar.className = `ld-avatar ld-avatar--${msg.sender}`;
    avatar.innerHTML = svgIcon(msg.sender === "desktop" ? "monitor" : "smartphone", "ld-ico ld-ico--sm");
    row.appendChild(checkBox);
    row.appendChild(avatar);

    const body = document.createElement("div");
    body.className = "ld-msg-body";

    if (msg.msg_type === "text") {
      const bubble = document.createElement("div");
      bubble.className = "ld-bubble";
      linkifyText(bubble, msg.content || "");
      body.appendChild(bubble);

      const actions = document.createElement("div");
      actions.className = "ld-actions";
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "ld-act-btn";
      copyBtn.innerHTML = `${svgIcon("copy", "ld-ico ld-ico--sm")}<span>复制</span>`;
      copyBtn.addEventListener("click", () => copyText(msg.content || ""));
      actions.appendChild(copyBtn);

      const delBtn = createEmuDeleteButton(() => openDeleteConfirm([msg.id], "single"), "删除");
      actions.appendChild(delBtn);
      body.appendChild(actions);
    } else if (msg.msg_type === "image") {
      const card = document.createElement("div");
      card.className = "ld-img-card";
      card.setAttribute("role", "button");
      card.setAttribute("tabindex", "0");
      card.setAttribute("aria-label", `查看大图：${msg.file_name || "图片"}`);
      const img = document.createElement("img");
      img.src = msg.thumb_url;
      img.alt = msg.file_name || "图片";
      img.loading = "lazy";
      card.appendChild(img);

      const meta = document.createElement("span");
      meta.className = "ld-img-meta";
      meta.textContent = formatBytes(msg.file_size);
      card.appendChild(meta);
      card.addEventListener("click", () => {
        if (state.batchMode) return;
        openGallery(msg);
      });
      card.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          if (state.batchMode) {
            toggleSelectMessage(msg.id, row);
            return;
          }
          openGallery(msg);
        }
      });
      body.appendChild(card);

      const actions = document.createElement("div");
      actions.className = "ld-actions ld-actions--always";

      actions.appendChild(createDragonDownloadButton(msg, { downloadLabel: "原图" }));

      const delBtn = createEmuDeleteButton(() => openDeleteConfirm([msg.id], "single"), "删除");
      actions.appendChild(delBtn);
      body.appendChild(actions);
    } else {
      const card = document.createElement("div");
      card.className = "ld-file-card";

      const main = document.createElement("div");
      main.className = "ld-file-main";

      const info = document.createElement("div");
      info.className = "ld-file-info";
      const nameEl = document.createElement("div");
      nameEl.className = "ld-file-name";
      nameEl.textContent = msg.file_name || "未命名文件";
      const subEl = document.createElement("div");
      subEl.className = "ld-file-sub";
      subEl.textContent = formatBytes(msg.file_size);
      if (msg.storage_mode === "ref" && state.role === "desktop") {
        const refSpan = document.createElement("span");
        refSpan.textContent = "· 零拷贝引用";
        subEl.appendChild(refSpan);
      }
      info.appendChild(nameEl);
      info.appendChild(subEl);

      if (msg.file_exists === false) {
        const miss = document.createElement("div");
        miss.className = "ld-file-missing";
        miss.textContent = "原文件已被移动或删除";
        info.appendChild(miss);
      }

      const meta = getFileIconMeta(msg.file_name || "");
      const badge = document.createElement("div");
      badge.className = `ld-file-badge ${meta.cls}`;
      badge.innerHTML = svgIcon(meta.icon, "ld-ico");

      main.appendChild(badge);
      main.appendChild(info);
      card.appendChild(main);
      body.appendChild(card);

      const actions = document.createElement("div");
      actions.className = "ld-actions ld-actions--always";

      actions.appendChild(createDragonDownloadButton(msg, { downloadLabel: "下载" }));

      const delBtn = createEmuDeleteButton(() => openDeleteConfirm([msg.id], "single"), "删除");
      actions.appendChild(delBtn);
      body.appendChild(actions);
    }

    row.appendChild(body);
    return row;
  }

  function renderMessages() {
    elMsgList.innerHTML = "";
    let lastTs = 0;
    for (const msg of state.messages) {
      if (msg.created_at - lastTs > 5 * 60 * 1000) {
        const sep = document.createElement("div");
        sep.className = "ld-time-sep";
        sep.textContent = formatTimeLabel(msg.created_at);
        elMsgList.appendChild(sep);
        lastTs = msg.created_at;
      }
      elMsgList.appendChild(createMessageNode(msg));
    }
    elEmptyState.hidden = state.messages.length > 0 || state.uploadQueue.length > 0 || state.activeUploads.length > 0;
    elLoadMoreWrap.hidden = !state.hasMore;
    if (state.batchMode) {
      updateBatchUI();
    }
  }

  function upsertMessages(items, { prepend = false, autoScroll = true } = {}) {
    if (!items || !items.length) return;
    const wasBottom = isNearBottom();
    let changed = false;
    for (const item of items) {
      if (state.messageMap.has(item.id)) {
        Object.assign(state.messageMap.get(item.id), item);
      } else {
        state.messageMap.set(item.id, item);
        changed = true;
      }
    }
    if (changed) {
      state.messages = Array.from(state.messageMap.values()).sort((a, b) => a.id - b.id);
    }
    const prevHeight = elChatScroll.scrollHeight;
    renderMessages();
    if (prepend) {
      elChatScroll.scrollTop = elChatScroll.scrollHeight - prevHeight;
    } else if (autoScroll && wasBottom) {
      scrollToBottom();
    }
  }

  function removeMessagesLocal(msgIds) {
    const idSet = new Set(msgIds.map((x) => Number(x)));
    let changed = false;
    for (const id of idSet) {
      if (state.messageMap.delete(id)) changed = true;
      state.selectedIds.delete(id);
      state.downloadedIds.delete(id);
      if (state.galleryMsgId === id) {
        closeGallery();
      }
    }
    if (!changed) return;
    state.messages = state.messages.filter((m) => !idSet.has(m.id));
    if (state.messages.length === 0 && state.batchMode) {
      exitBatchMode();
    }
    renderMessages();
  }

  // ---------------- 删除二次确认（单条 & 批量） ----------------

  function openDeleteConfirm(ids, mode) {
    const validIds = ids.filter((id) => state.messageMap.has(id));
    if (!validIds.length) return;
    state.pendingDelete = { mode, ids: validIds };

    const items = validIds.map((id) => state.messageMap.get(id)).filter(Boolean);
    const hasSavedFile = items.some((m) => m.storage_mode === "saved");
    const hasRefFile = items.some((m) => m.storage_mode === "ref");

    if (mode === "single" && items.length === 1) {
      const m = items[0];
      elDeleteTitle.textContent = "删除记录";
      if (m.msg_type === "text") {
        elDeleteDesc.textContent = "确定要删除这条文字消息吗？";
      } else if (m.storage_mode === "saved") {
        elDeleteDesc.textContent = `确定删除「${m.file_name}」的传输记录吗？默认保留磁盘文件。`;
      } else {
        elDeleteDesc.textContent = `确定删除「${m.file_name}」的传输记录吗？（不会删除电脑原文件）`;
      }
    } else {
      elDeleteTitle.textContent = `批量删除 ${validIds.length} 条记录`;
      if (hasSavedFile) {
        elDeleteDesc.textContent = `确定删除选中的 ${validIds.length} 条记录吗？默认保留磁盘中已保存的文件。`;
      } else if (hasRefFile) {
        elDeleteDesc.textContent = `确定删除选中的 ${validIds.length} 条记录吗？（不会删除电脑原文件）`;
      } else {
        elDeleteDesc.textContent = `确定删除选中的 ${validIds.length} 条消息记录吗？`;
      }
    }

    elChkDeleteSingleFiles.checked = false;
    elDeleteFileOpt.hidden = !hasSavedFile;
    openModal("delete-modal");
  }

  async function executePendingDelete() {
    const pending = state.pendingDelete;
    if (!pending || !pending.ids.length) return;
    const deleteFiles = !elDeleteFileOpt.hidden && elChkDeleteSingleFiles.checked;
    state.pendingDelete = null;
    closeModal("delete-modal");

    try {
      if (pending.mode === "single" && pending.ids.length === 1) {
        const msgId = pending.ids[0];
        const q = deleteFiles ? "?delete_file=1" : "";
        const resp = await apiFetch(`/api/messages/${msgId}${q}`, { method: "DELETE" });
        if (!resp.ok) {
          const data = await resp.json().catch(() => ({}));
          showToast(data.error || "删除失败", "error");
          return;
        }
        removeMessagesLocal([msgId]);
        showToast(deleteFiles ? "已删除记录和保存的文件" : "已删除");
      } else {
        const resp = await apiFetch("/api/messages/batch-delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids: pending.ids, delete_files: deleteFiles }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          showToast(data.error || "批量删除失败", "error");
          return;
        }
        const removed = data.deleted_ids || pending.ids;
        removeMessagesLocal(removed);
        if (state.batchMode) exitBatchMode();
        showToast(
          deleteFiles
            ? `已批量删除 ${removed.length} 条记录及对应保存文件`
            : `已批量删除 ${removed.length} 条记录`
        );
      }
    } catch (err) {
      showToast(err.message || "删除失败", "error");
    }
  }

  // ---------------- 批量选择模式 ----------------

  function enterBatchMode() {
    if (!state.messages.length) {
      showToast("当前没有可操作的历史记录", "error");
      return;
    }
    state.batchMode = true;
    state.selectedIds.clear();
    document.body.classList.add("batch-mode");
    elNormalHeader.hidden = true;
    elBatchHeader.hidden = false;
    elComposerBar.hidden = true;
    elBatchBar.hidden = false;
    updateBatchUI();
  }

  function exitBatchMode() {
    state.batchMode = false;
    state.selectedIds.clear();
    document.body.classList.remove("batch-mode");
    elNormalHeader.hidden = false;
    elBatchHeader.hidden = true;
    elComposerBar.hidden = false;
    elBatchBar.hidden = true;
    elMsgList.querySelectorAll(".ld-row.is-selected").forEach((el) => {
      el.classList.remove("is-selected");
    });
  }

  function toggleSelectMessage(msgId, rowEl) {
    if (state.selectedIds.has(msgId)) {
      state.selectedIds.delete(msgId);
      if (rowEl) rowEl.classList.remove("is-selected");
    } else {
      state.selectedIds.add(msgId);
      if (rowEl) rowEl.classList.add("is-selected");
    }
    updateBatchUI();
  }

  function toggleSelectAll() {
    const allIds = state.messages.map((m) => m.id);
    const allSelected = allIds.length > 0 && allIds.every((id) => state.selectedIds.has(id));
    state.selectedIds.clear();
    if (!allSelected) {
      allIds.forEach((id) => state.selectedIds.add(id));
    }
    elMsgList.querySelectorAll(".ld-row").forEach((row) => {
      const id = Number(row.dataset.msgId);
      row.classList.toggle("is-selected", state.selectedIds.has(id));
    });
    updateBatchUI();
  }

  function getSelectedMessagesSorted() {
    return state.messages.filter((m) => state.selectedIds.has(m.id));
  }

  function updateBatchUI() {
    const selected = getSelectedMessagesSorted();
    const count = selected.length;
    elBatchCount.textContent = `已选 ${count} 项`;

    const allSelected =
      state.messages.length > 0 && state.messages.every((m) => state.selectedIds.has(m.id));
    elBtnBatchSelectAll.textContent = allSelected ? "取消全选" : "全选";

    const textCount = selected.filter((m) => m.msg_type === "text").length;
    const fileCount = selected.filter((m) => m.msg_type === "image" || m.msg_type === "file").length;

    elBtnBatchCopy.disabled = textCount === 0;
    elBtnBatchZip.disabled = fileCount === 0 || state.batchZipping;
    elBatchZipLabel.textContent = state.batchZipping
      ? "打包中..."
      : fileCount > 0
      ? `打包下载 (${fileCount})`
      : "打包下载";
    elBtnBatchDelete.disabled = count === 0;
  }

  async function handleBatchCopy() {
    const texts = getSelectedMessagesSorted()
      .filter((m) => m.msg_type === "text" && m.content)
      .map((m) => m.content);
    if (!texts.length) return;
    await copyText(texts.join("\n"));
  }

  async function handleBatchZipDownload() {
    const fileIds = getSelectedMessagesSorted()
      .filter((m) => m.msg_type === "image" || m.msg_type === "file")
      .map((m) => m.id);
    if (!fileIds.length || state.batchZipping) return;

    state.batchZipping = true;
    updateBatchUI();
    try {
      const resp = await apiFetch("/api/files/batch-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: fileIds }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        showToast(data.error || "打包失败", "error");
        return;
      }
      if (data.missing && data.missing.length) {
        showToast(`已打包 ${data.packed_count} 个文件（跳过 ${data.missing.length} 个已移除文件）`);
      } else {
        showToast(`已打包 ${data.packed_count} 个文件，开始下载`);
      }
      // 走浏览器原生 <a download> 交由安卓系统下载管理器接管
      const a = document.createElement("a");
      a.href = data.download_url;
      a.setAttribute("download", data.file_name || "DropDesk_batch.zip");
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      exitBatchMode();
    } catch (err) {
      showToast(err.message || "打包下载失败", "error");
    } finally {
      state.batchZipping = false;
      updateBatchUI();
    }
  }

  async function revealLocalFile(msgId) {
    if (!window.pywebview || !window.pywebview.api) return { ok: false };
    const res = await window.pywebview.api.reveal_file(msgId);
    if (res && !res.ok) {
      showToast(res.error || "原文件已不存在", "error");
    }
    return res;
  }

  // ---------------- 上传队列调度（并发上限 2，单文件 > 50MB 串行） ----------------

  function updateUploadBanner() {
    const busy = state.activeUploads.length > 0 || state.uploadQueue.length > 0;
    elKeepaliveTip.hidden = !(state.role === "mobile" && busy);
    elEmptyState.hidden = state.messages.length > 0 || elUploadList.children.length > 0;
  }

  function enqueueFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    for (const file of files) {
      const task = {
        id: state.nextUploadSeq++,
        file,
        isLarge: file.size > LARGE_FILE_THRESHOLD,
        isChunked: file.size >= CHUNKED_THRESHOLD,
        uploadId: null,
        offset: 0,
        activeXhr: null,
        cancelled: false,
        status: "queued", // queued | uploading | error | cancelled
        progress: 0,
        speedText: "排队中...",
        errorText: "",
        node: null,
      };
      task.node = createUploadCard(task);
      elUploadList.appendChild(task.node);
      state.uploadQueue.push(task);
    }
    updateUploadBanner();
    scrollToBottom();
    pumpUploadQueue();
  }

  function requeueTask(task) {
    if (task.status !== "error" || task.cancelled) return;
    state.pausedChunkedTasks.delete(task);
    task.status = "queued";
    task.errorText = "";
    task._fillEl.className = "ld-progress-fill";
    if (!task.isChunked) {
      task.progress = 0;
      task._fillEl.style.width = "0%";
      task._subEl.textContent = `${formatBytes(task.file.size)} · 排队中...`;
    } else {
      const pct = Math.min(99, Math.round((task.offset / Math.max(1, task.file.size)) * 100));
      task._fillEl.style.width = `${pct}%`;
      task._subEl.textContent = `${formatBytes(task.file.size)} · 等待从 ${pct}% 续传...`;
    }
    task._retryBtn.hidden = true;
    state.uploadQueue.push(task);
    updateUploadBanner();
    pumpUploadQueue();
  }

  async function cancelUploadTask(task) {
    if (task.cancelled) return;
    task.cancelled = true;
    task.status = "cancelled";
    state.pausedChunkedTasks.delete(task);
    state.uploadQueue = state.uploadQueue.filter((t) => t !== task);
    if (task.activeXhr) {
      try {
        task.activeXhr.abort();
      } catch (_) {}
      task.activeXhr = null;
    }
    if (task.uploadId) {
      const uid = task.uploadId;
      task.uploadId = null;
      try {
        await apiFetch(`/api/upload/${uid}`, { method: "DELETE" });
      } catch (_) {}
    }
    if (task.node) task.node.remove();
    updateUploadBanner();
    pumpUploadQueue();
  }

  function createUploadCard(task) {
    const row = document.createElement("div");
    row.className = "ld-row ld-row--self";
    row.dataset.uploadId = String(task.id);

    const avatar = document.createElement("div");
    avatar.className = `ld-avatar ld-avatar--${state.role}`;
    avatar.innerHTML = svgIcon(state.role === "desktop" ? "monitor" : "smartphone", "ld-ico ld-ico--sm");
    row.appendChild(avatar);

    const body = document.createElement("div");
    body.className = "ld-msg-body";

    const card = document.createElement("div");
    card.className = "ld-file-card";

    const main = document.createElement("div");
    main.className = "ld-file-main";

    const info = document.createElement("div");
    info.className = "ld-file-info";
    const nameEl = document.createElement("div");
    nameEl.className = "ld-file-name";
    nameEl.textContent = task.file.name || "未命名文件";
    const subEl = document.createElement("div");
    subEl.className = "ld-file-sub";
    subEl.textContent = `${formatBytes(task.file.size)} · ${task.speedText}`;
    info.appendChild(nameEl);
    info.appendChild(subEl);

    const meta = getFileIconMeta(task.file.name || "");
    const badge = document.createElement("div");
    badge.className = `ld-file-badge ${meta.cls}`;
    badge.innerHTML = svgIcon(meta.icon, "ld-ico");

    main.appendChild(badge);
    main.appendChild(info);
    card.appendChild(main);

    const track = document.createElement("div");
    track.className = "ld-progress-track";
    const fill = document.createElement("div");
    fill.className = "ld-progress-fill";
    track.appendChild(fill);
    card.appendChild(track);

    const retryRow = document.createElement("div");
    retryRow.className = "ld-actions ld-actions--always";
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.hidden = true;
    retryBtn.className = "ld-act-btn ld-act-btn--primary";
    retryBtn.innerHTML = `${svgIcon("rotate-cw", "ld-ico ld-ico--sm")}<span>${task.isChunked ? "继续续传" : "重试"}</span>`;
    retryBtn.addEventListener("click", () => requeueTask(task));

    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "ld-act-btn ld-act-btn--danger";
    dismissBtn.innerHTML = `${svgIcon("x", "ld-ico ld-ico--sm")}<span>取消</span>`;
    dismissBtn.addEventListener("click", () => cancelUploadTask(task));
    retryRow.appendChild(retryBtn);
    retryRow.appendChild(dismissBtn);

    body.appendChild(card);
    body.appendChild(retryRow);
    row.appendChild(body);

    task._subEl = subEl;
    task._fillEl = fill;
    task._retryBtn = retryBtn;
    return row;
  }

  function pumpUploadQueue() {
    while (state.uploadQueue.length > 0) {
      const hasActiveLarge = state.activeUploads.some((u) => u.isLarge);
      if (hasActiveLarge) break;
      if (state.activeUploads.length >= MAX_CONCURRENT_UPLOADS) break;

      const nextTask = state.uploadQueue[0];
      // 大文件 (>50MB) 必须等待当前并发归零后独占串行
      if (nextTask.isLarge && state.activeUploads.length > 0) break;

      state.uploadQueue.shift();
      startUploadTask(nextTask);
    }
    updateUploadBanner();
  }

  function sleepMs(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function readBlobBytes(blob) {
    if (typeof blob.arrayBuffer === "function") {
      return blob.arrayBuffer().then((buf) => new Uint8Array(buf));
    }
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(new Uint8Array(reader.result));
      reader.onerror = () => reject(reader.error || new Error("读取文件失败"));
      reader.readAsArrayBuffer(blob);
    });
  }

  function bytesToBase64(bytes) {
    const step = 8192;
    let binary = "";
    for (let i = 0; i < bytes.length; i += step) {
      const slice = bytes.subarray(i, Math.min(i + step, bytes.length));
      binary += String.fromCharCode.apply(null, slice);
    }
    return btoa(binary);
  }

  async function buildFileSampleBase64(file) {
    const size = Number(file.size || 0);
    if (size <= 0) return "";
    if (size <= UPLOAD_SAMPLE_BYTES) {
      const all = await readBlobBytes(file.slice(0, size));
      return bytesToBase64(all);
    }
    const head = await readBlobBytes(file.slice(0, UPLOAD_SAMPLE_BYTES));
    const tail = await readBlobBytes(file.slice(size - UPLOAD_SAMPLE_BYTES, size));
    const combined = new Uint8Array(head.length + tail.length);
    combined.set(head, 0);
    combined.set(tail, head.length);
    return bytesToBase64(combined);
  }

  function sendChunkXhr(task, uploadId, offset, blob, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      task.activeXhr = xhr;
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && onProgress) onProgress(ev.loaded);
      };
      xhr.onload = () => {
        if (task.activeXhr === xhr) task.activeXhr = null;
        let data = {};
        try {
          data = JSON.parse(xhr.responseText || "{}");
        } catch (_) {}
        const retryAfter = Number(xhr.getResponseHeader("Retry-After") || 0);
        resolve({ status: xhr.status, data, retryAfter });
      };
      xhr.onerror = () => {
        if (task.activeXhr === xhr) task.activeXhr = null;
        reject(new Error("网络中断"));
      };
      xhr.onabort = () => {
        if (task.activeXhr === xhr) task.activeXhr = null;
        reject(new Error("上传已取消"));
      };
      xhr.open(
        "PUT",
        `/api/upload/chunk?upload_id=${encodeURIComponent(uploadId)}&offset=${offset}`,
        true
      );
      xhr.withCredentials = true;
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.setRequestHeader("X-DropDesk-Client", "1");
      xhr.send(blob);
    });
  }

  async function runChunkedUpload(task, finish, markError) {
    const file = task.file;
    let autoRetries = 0;
    let rateLimitRetries = 0;

    if (typeof task.sampleB64 !== "string") {
      try {
        task.sampleB64 = await buildFileSampleBase64(file);
      } catch (err) {
        if (task.cancelled) {
          finish();
          return;
        }
        markError(err.message || "读取文件失败");
        return;
      }
    }

    while (!task.cancelled) {
      try {
        const initResp = await apiFetch("/api/upload/init", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            file_name: file.name || `upload_${Date.now()}`,
            file_size: file.size,
            last_modified: Number(file.lastModified || 0),
            sample_b64: task.sampleB64,
          }),
        });
        if (task.cancelled) {
          finish();
          return;
        }
        const initData = await initResp.json();
        if (!initResp.ok) {
          markError(initData.error || "初始化断点续传失败");
          return;
        }

        const uploadId = initData.upload_id;
        const chunkSize = Number(initData.chunk_size || DEFAULT_CHUNK_SIZE);
        let offset = Number(initData.offset || 0);
        task.uploadId = uploadId;
        task.offset = offset;

        if (initData.resumed && offset > 0) {
          const pct = Math.min(99, Math.round((offset / file.size) * 100));
          task.progress = pct;
          task._fillEl.style.width = `${pct}%`;
          task._subEl.textContent = `${formatBytes(file.size)} · 从 ${pct}% 断点续传`;
        }

        let speedLastBytes = offset;
        let speedLastTime = performance.now();
        let speedLabel = "";

        while (offset < file.size) {
          if (task.cancelled) {
            finish();
            return;
          }
          const end = Math.min(offset + chunkSize, file.size);
          const blob = file.slice(offset, end);

          const res = await sendChunkXhr(task, uploadId, offset, blob, (chunkLoaded) => {
            const totalLoaded = Math.min(file.size, offset + chunkLoaded);
            const pct = Math.min(99, Math.round((totalLoaded / file.size) * 100));
            const now = performance.now();
            const dt = (now - speedLastTime) / 1000;
            if (dt >= 0.35) {
              const bps = Math.max(0, (totalLoaded - speedLastBytes) / dt);
              speedLabel = ` · ${formatBytes(bps)}/s`;
              speedLastBytes = totalLoaded;
              speedLastTime = now;
            }
            task._fillEl.style.width = `${pct}%`;
            if (speedLabel || pct !== task.progress) {
              task.progress = pct;
              task._subEl.textContent = `${formatBytes(file.size)} · ${pct}%${speedLabel}`;
            }
          });

          if (task.cancelled) {
            finish();
            return;
          }
          if (res.status === 403) {
            handleAuthInvalid();
            markError("配对已失效");
            return;
          }
          if (res.status === 413 || res.status === 507) {
            markError(res.data.error || (res.status === 507 ? "电脑磁盘空间不足" : "文件超出大小上限"));
            return;
          }
          if (res.status === 429) {
            rateLimitRetries += 1;
            if (rateLimitRetries > MAX_RATE_LIMIT_RETRIES) {
              markError("电脑端上传繁忙，请稍后重试");
              return;
            }
            const waitSec = Math.max(1, Math.min(15, Number(res.retryAfter || 3)));
            const pct = Math.min(99, Math.round((offset / file.size) * 100));
            task._subEl.textContent = `${formatBytes(file.size)} · ${pct}% · 排队等待 ${waitSec}s 后续传...`;
            await sleepMs(waitSec * 1000);
            continue;
          }
          if (res.status === 409 && typeof res.data.offset === "number") {
            offset = res.data.offset;
            task.offset = offset;
            continue;
          }
          if (res.status < 200 || res.status >= 300) {
            throw new Error(res.data.error || `分片上传失败 (${res.status})`);
          }

          offset = Number(res.data.offset);
          task.offset = offset;
          autoRetries = 0; // 每成功一片重置自动重试计数
          rateLimitRetries = 0;
          const pct = Math.min(99, Math.round((offset / file.size) * 100));
          task.progress = pct;
          task._fillEl.style.width = `${pct}%`;
          task._subEl.textContent = `${formatBytes(file.size)} · ${pct}%${speedLabel}`;
        }

        if (task.cancelled) {
          finish();
          return;
        }
        task._subEl.textContent = `${formatBytes(file.size)} · 正在校验落盘...`;
        const compResp = await apiFetch("/api/upload/complete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ upload_id: uploadId }),
        });
        const compData = await compResp.json();
        if (compResp.status === 413 || compResp.status === 507) {
          markError(compData.error || "电脑磁盘空间不足");
          return;
        }
        if (!compResp.ok) {
          throw new Error(compData.error || "合并落盘失败");
        }

        state.pausedChunkedTasks.delete(task);
        task.uploadId = null;
        task.node.remove();
        if (compData.message) {
          upsertMessages([compData.message], { autoScroll: true });
        }
        finish();
        return;
      } catch (err) {
        if (task.cancelled) {
          finish();
          return;
        }
        if (state.authInvalid) {
          markError("配对已失效");
          return;
        }
        if (autoRetries < MAX_CHUNK_AUTO_RETRIES) {
          autoRetries += 1;
          const pct = Math.min(99, Math.round((task.offset / Math.max(1, file.size)) * 100));
          task._subEl.textContent = `${formatBytes(file.size)} · ${pct}% · 网络波动，自动续传 (${autoRetries}/${MAX_CHUNK_AUTO_RETRIES})...`;
          await sleepMs(1500 * autoRetries);
          continue;
        }
        state.pausedChunkedTasks.add(task);
        const pct = Math.min(99, Math.round((task.offset / Math.max(1, file.size)) * 100));
        markError(`已暂停于 ${pct}%，可点继续续传`);
        return;
      }
    }
    finish();
  }

  function runSingleUpload(task, finish, markError) {
    let rateLimitRetries = 0;

    function attempt() {
      if (task.cancelled) {
        finish();
        return;
      }
      const xhr = new XMLHttpRequest();
      task.activeXhr = xhr;
      const form = new FormData();
      form.append("file", task.file, task.file.name || `upload_${Date.now()}`);

      let lastLoaded = 0;
      let lastTime = performance.now();

      xhr.upload.onprogress = (ev) => {
        if (!ev.lengthComputable) return;
        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
        const now = performance.now();
        const dt = (now - lastTime) / 1000;
        let speedLabel = "";
        if (dt >= 0.3) {
          const bps = (ev.loaded - lastLoaded) / dt;
          speedLabel = ` · ${formatBytes(bps)}/s`;
          lastLoaded = ev.loaded;
          lastTime = now;
        }
        task._fillEl.style.width = `${pct}%`;
        if (speedLabel || pct !== task.progress) {
          task.progress = pct;
          task._subEl.textContent = `${formatBytes(task.file.size)} · ${pct}%${speedLabel}`;
        }
      };

      xhr.onload = () => {
        if (task.activeXhr === xhr) task.activeXhr = null;
        if (task.cancelled) {
          finish();
          return;
        }
        if (xhr.status === 403) {
          handleAuthInvalid();
          markError("配对已失效");
          return;
        }
        if (xhr.status === 429) {
          rateLimitRetries += 1;
          if (rateLimitRetries > MAX_RATE_LIMIT_RETRIES) {
            markError("电脑端上传繁忙，请稍后重试");
            return;
          }
          const waitSec = Math.max(
            1,
            Math.min(15, Number(xhr.getResponseHeader("Retry-After") || 3))
          );
          task.progress = 0;
          task._fillEl.style.width = "0%";
          task._subEl.textContent = `${formatBytes(task.file.size)} · 排队等待 ${waitSec}s 后自动重试...`;
          sleepMs(waitSec * 1000).then(() => {
            if (!task.cancelled) attempt();
            else finish();
          });
          return;
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            const data = JSON.parse(xhr.responseText);
            task.node.remove();
            if (data.message) {
              upsertMessages([data.message], { autoScroll: true });
            }
            finish();
            return;
          } catch (_) {}
        }
        let msg = "上传失败";
        try {
          const data = JSON.parse(xhr.responseText);
          if (data.error) msg = data.error;
        } catch (_) {}
        markError(msg);
      };

      xhr.onerror = () => {
        if (task.activeXhr === xhr) task.activeXhr = null;
        if (task.cancelled) {
          finish();
          return;
        }
        markError("网络中断，可点击重试");
      };
      xhr.onabort = () => {
        if (task.activeXhr === xhr) task.activeXhr = null;
        if (task.cancelled) {
          finish();
          return;
        }
        markError("上传已取消");
      };

      xhr.open("POST", "/api/upload", true);
      xhr.withCredentials = true;
      xhr.setRequestHeader("X-DropDesk-Client", "1");
      xhr.send(form);
    }

    attempt();
  }

  function startUploadTask(task) {
    if (task.cancelled) {
      pumpUploadQueue();
      return;
    }
    const entry = { task, isLarge: task.isLarge };
    state.activeUploads.push(entry);
    task.status = "uploading";
    task._retryBtn.hidden = true;
    const initPct = task.isChunked
      ? Math.min(99, Math.round((task.offset / Math.max(1, task.file.size)) * 100))
      : 0;
    task._subEl.textContent = `${formatBytes(task.file.size)} · ${initPct}%`;
    updateUploadBanner();

    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      state.activeUploads = state.activeUploads.filter((u) => u !== entry);
      pumpUploadQueue();
    };

    const markError = (reason) => {
      if (task.cancelled) {
        finish();
        return;
      }
      task.status = "error";
      task._fillEl.classList.add("ld-progress-fill--error");
      task._subEl.textContent = `${formatBytes(task.file.size)} · ${reason}`;
      task._retryBtn.hidden = false;
      finish();
    };

    if (task.isChunked) {
      runChunkedUpload(task, finish, markError);
    } else {
      runSingleUpload(task, finish, markError);
    }
  }

  // ---------------- 文本发送 ----------------

  function autoResizeTextarea() {
    elBtnSend.disabled = elTextInput.value.trim().length === 0;
    if (!elTextInput.value) {
      elTextInput.style.height = "";
      return;
    }
    elTextInput.style.height = "auto";
    const borderOffset = elTextInput.offsetHeight - elTextInput.clientHeight;
    elTextInput.style.height = `${Math.min(elTextInput.scrollHeight + borderOffset, 120)}px`;
  }

  async function sendText() {
    const content = elTextInput.value.trim();
    if (!content) return;
    elBtnSend.disabled = true;
    try {
      const resp = await apiFetch("/api/messages/text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showToast(data.error || "发送失败", "error");
        autoResizeTextarea();
        return;
      }
      elTextInput.value = "";
      autoResizeTextarea();
      if (data.message) {
        upsertMessages([data.message], { autoScroll: true });
      }
    } catch (err) {
      showToast(err.message || "发送失败", "error");
      autoResizeTextarea();
    }
  }

  // ---------------- 消息拉取与增量补齐 ----------------

  async function loadInitialMessages() {
    const resp = await apiFetch("/api/messages?limit=50");
    const data = await resp.json();
    state.hasMore = Boolean(data.has_more);
    upsertMessages(data.messages || [], { autoScroll: false });
    scrollToBottom();
  }

  async function loadOlderMessages() {
    if (state.loadingMore || !state.messages.length) return;
    state.loadingMore = true;
    elBtnLoadMore.disabled = true;
    try {
      const oldestId = state.messages[0].id;
      const resp = await apiFetch(`/api/messages?limit=50&before_id=${oldestId}`);
      const data = await resp.json();
      state.hasMore = Boolean(data.has_more);
      upsertMessages(data.messages || [], { prepend: true, autoScroll: false });
    } catch (err) {
      showToast(err.message || "加载失败", "error");
    } finally {
      state.loadingMore = false;
      elBtnLoadMore.disabled = false;
    }
  }

  async function syncMissedMessages() {
    if (state.authInvalid) return;
    let cursor = state.messages.length ? state.messages[state.messages.length - 1].id : 0;
    try {
      for (let page = 0; page < 20; page++) {
        const resp = await apiFetch(`/api/messages?limit=100&after_id=${cursor}`);
        if (!resp.ok) return;
        const data = await resp.json();
        const batch = data.messages || [];
        if (batch.length) {
          upsertMessages(batch, { autoScroll: true });
          const nextCursor = batch[batch.length - 1].id;
          if (nextCursor <= cursor) break;
          cursor = nextCursor;
        }
        if (!data.has_more || !batch.length) break;
      }
    } catch (_) {}
  }

  // ---------------- WebSocket + 15 秒双向心跳 + 自动重连 ----------------

  function clearWsTimers() {
    clearInterval(state.heartbeatTimer);
    clearTimeout(state.pongTimer);
    state.heartbeatTimer = null;
    state.pongTimer = null;
  }

  function sendHeartbeatPing() {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    try {
      state.ws.send('{"type":"ping"}');
      clearTimeout(state.pongTimer);
      state.pongTimer = setTimeout(() => {
        if (state.ws) {
          try {
            state.ws.close();
          } catch (_) {}
        }
      }, PONG_TIMEOUT_MS);
    } catch (_) {}
  }

  function connectWs() {
    if (state.authInvalid) return;
    clearTimeout(state.wsReconnectTimer);
    clearWsTimers();

    if (state.ws) {
      const oldWs = state.ws;
      state.ws = null;
      oldWs.onopen = null;
      oldWs.onmessage = null;
      oldWs.onclose = null;
      oldWs.onerror = null;
      try {
        if (oldWs.readyState !== WebSocket.CLOSED) oldWs.close();
      } catch (_) {}
    }

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;

    ws.onopen = () => {
      if (state.ws !== ws) return;
      state.wsRetryDelay = 1000;
      updateHeaderStatus(true);
      syncMissedMessages();
      state.heartbeatTimer = setInterval(sendHeartbeatPing, HEARTBEAT_INTERVAL_MS);
    };

    ws.onmessage = (ev) => {
      if (state.ws !== ws) return;
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (_) {
        return;
      }
      if (msg.type === "pong") {
        clearTimeout(state.pongTimer);
        return;
      }
      if (msg.type === "status") {
        state.onlineMobileCount = Number(msg.online_mobile_count || 0);
        if (msg.lan_ip) state.lanIp = msg.lan_ip;
        if (msg.port) state.port = msg.port;
        updateHeaderStatus(true);
        return;
      }
      if (msg.type === "message" && msg.data) {
        upsertMessages([msg.data], { autoScroll: true });
        return;
      }
      if (msg.type === "delete" && msg.id) {
        removeMessagesLocal([Number(msg.id)]);
        return;
      }
      if (msg.type === "batch_delete" && Array.isArray(msg.ids)) {
        removeMessagesLocal(msg.ids);
        return;
      }
      if (msg.type === "clear") {
        state.messageMap.clear();
        state.messages = [];
        state.selectedIds.clear();
        state.downloadedIds.clear();
        state.hasMore = false;
        if (!elGallery.hidden) closeGallery();
        if (state.batchMode) exitBatchMode();
        renderMessages();
      }
    };

    ws.onclose = (ev) => {
      if (state.ws !== ws) return;
      clearWsTimers();
      if (ev.code === 4001) {
        handleAuthInvalid();
        return;
      }
      if (state.authInvalid) return;
      updateHeaderStatus(false);
      const delay = state.wsRetryDelay;
      state.wsRetryDelay = Math.min(15000, state.wsRetryDelay * 2);
      state.wsReconnectTimer = setTimeout(connectWs, delay);
    };

    ws.onerror = () => {
      if (state.ws !== ws) return;
      try {
        ws.close();
      } catch (_) {}
    };
  }

  // 切回前台 / 恢复联网：立刻探活 WS、增量补齐消息，并自动恢复中断的分片断点续传
  function onForegroundResume() {
    if (state.authInvalid) return;
    syncMissedMessages();
    if (!state.ws || state.ws.readyState === WebSocket.CLOSED) {
      state.wsRetryDelay = 1000;
      connectWs();
    } else if (state.ws.readyState === WebSocket.OPEN) {
      sendHeartbeatPing();
    }
    if (state.pausedChunkedTasks.size > 0) {
      const toResume = Array.from(state.pausedChunkedTasks);
      toResume.forEach((task) => requeueTask(task));
      showToast("已自动从断点恢复上传");
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      onForegroundResume();
    }
  });
  window.addEventListener("online", onForegroundResume);

  // ---------------- 弹窗：二维码 / 重置口令 / 清空历史 ----------------

  function renderQrPayload(pair) {
    elQrImg.src = pair.qr_data_uri;
    elQrAddr.textContent = `http://${pair.lan_ip}:${pair.port}`;
    state.qrExpiresAt = Date.now() + Number(pair.expires_in || 300) * 1000;
    clearInterval(state.qrCountdownTimer);
    const tick = () => {
      const left = Math.max(0, Math.ceil((state.qrExpiresAt - Date.now()) / 1000));
      if (left <= 0) {
        elQrTimer.textContent = "配对码已过期，请点击刷新二维码";
        clearInterval(state.qrCountdownTimer);
        return;
      }
      const m = Math.floor(left / 60);
      const s = String(left % 60).padStart(2, "0");
      elQrTimer.textContent = `配对码有效倒计时 ${m}:${s}`;
    };
    tick();
    state.qrCountdownTimer = setInterval(tick, 1000);
  }

  function getModalFocusables(modalEl) {
    return Array.from(
      modalEl.querySelectorAll(
        'button:not([disabled]), a[href], input:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => el.offsetParent !== null);
  }

  function openModal(modalId) {
    const el = $(modalId);
    if (!el) return;
    if (!state.activeModalId) {
      state.lastFocusedEl = document.activeElement;
    }
    state.activeModalId = modalId;
    el.hidden = false;
    requestAnimationFrame(() => {
      const focusables = getModalFocusables(el);
      const primaryTarget =
        el.querySelector('[data-close="' + modalId + '"].ld-btn') || focusables[0];
      if (primaryTarget) primaryTarget.focus();
    });
  }

  async function openQrModal() {
    if (state.role !== "desktop") return;
    openModal("qr-modal");
    elQrTimer.textContent = "正在生成二维码...";
    try {
      const resp = await apiFetch("/api/pair-code", { method: "POST" });
      const data = await resp.json();
      if (!resp.ok) {
        showToast(data.error || "生成二维码失败", "error");
        return;
      }
      renderQrPayload(data);
    } catch (err) {
      showToast(err.message || "生成二维码失败", "error");
    }
  }

  function closeModal(modalId) {
    const el = $(modalId);
    if (el) el.hidden = true;
    if (modalId === "qr-modal") {
      clearInterval(state.qrCountdownTimer);
    }
    if (state.activeModalId === modalId) {
      state.activeModalId = null;
      const opener = state.lastFocusedEl;
      state.lastFocusedEl = null;
      if (opener && typeof opener.focus === "function" && document.contains(opener)) {
        opener.focus();
      }
    }
  }

  // 供托盘菜单「连接二维码」直接唤起
  window.__dropdeskOpenQr = () => {
    openQrModal();
  };

  // 供 Python 侧拖拽回调展示提示
  window.__dropdeskNotify = (text, type = "ok") => {
    showToast(text, type);
  };

  // ---------------- 事件绑定 ----------------

  function bindEvents() {
    elTextInput.addEventListener("input", autoResizeTextarea);
    elTextInput.addEventListener("keydown", (ev) => {
      // 中文输入法（IME）组词期间按回车上屏，绝不误发半截内容
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        sendText();
      }
    });

    // Ctrl+V 粘贴截图（Blob）直接发送；粘贴纯文本走默认输入
    document.addEventListener("paste", (ev) => {
      const items = ev.clipboardData && ev.clipboardData.items;
      if (!items) return;
      const imageFiles = [];
      for (const item of items) {
        if (item.kind === "file" && item.type && item.type.startsWith("image/")) {
          const blob = item.getAsFile();
          if (blob) {
            const ext = (blob.type.split("/")[1] || "png").replace("jpeg", "jpg");
            const now = new Date();
            const stamp = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, "0")}${String(now.getDate()).padStart(2, "0")}_${String(now.getHours()).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}${String(now.getSeconds()).padStart(2, "0")}`;
            const file = new File([blob], `screenshot_${stamp}.${ext}`, { type: blob.type });
            imageFiles.push(file);
          }
        }
      }
      if (imageFiles.length) {
        ev.preventDefault();
        enqueueFiles(imageFiles);
      }
    });

    elBtnSend.addEventListener("click", sendText);
    elBtnLoadMore.addEventListener("click", loadOlderMessages);

    elBtnPickImage.addEventListener("click", async () => {
      if (state.role === "desktop" && window.pywebview && window.pywebview.api) {
        const res = await window.pywebview.api.pick_files(true);
        if (res && res.skipped && res.skipped.length) {
          showToast(`已跳过：${res.skipped[0]}`, "error");
        }
        return;
      }
      elInputImage.value = "";
      elInputImage.click();
    });

    elBtnPickFile.addEventListener("click", async () => {
      if (state.role === "desktop" && window.pywebview && window.pywebview.api) {
        const res = await window.pywebview.api.pick_files(false);
        if (res && res.skipped && res.skipped.length) {
          showToast(`已跳过：${res.skipped[0]}`, "error");
        }
        return;
      }
      elInputFile.value = "";
      elInputFile.click();
    });

    elInputImage.addEventListener("change", () => enqueueFiles(elInputImage.files));
    elInputFile.addEventListener("change", () => enqueueFiles(elInputFile.files));

    elBtnBatch.addEventListener("click", enterBatchMode);
    elBtnBatchDone.addEventListener("click", exitBatchMode);
    elBtnBatchSelectAll.addEventListener("click", toggleSelectAll);
    elBtnBatchCopy.addEventListener("click", handleBatchCopy);
    elBtnBatchZip.addEventListener("click", handleBatchZipDownload);
    elBtnBatchDelete.addEventListener("click", () => {
      const ids = Array.from(state.selectedIds);
      if (ids.length) openDeleteConfirm(ids, "batch");
    });
    elBtnDeleteConfirm.addEventListener("click", executePendingDelete);

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Tab" && state.activeModalId) {
        const modalEl = $(state.activeModalId);
        if (modalEl && !modalEl.hidden) {
          const focusables = getModalFocusables(modalEl);
          if (focusables.length) {
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            if (!modalEl.contains(document.activeElement)) {
              ev.preventDefault();
              (ev.shiftKey ? last : first).focus();
            } else if (ev.shiftKey && document.activeElement === first) {
              ev.preventDefault();
              last.focus();
            } else if (!ev.shiftKey && document.activeElement === last) {
              ev.preventDefault();
              first.focus();
            }
          }
        }
        return;
      }
      if (ev.key !== "Escape") return;
      if (!elGallery.hidden) {
        closeGallery();
      } else if (!elDeleteModal.hidden) {
        closeModal("delete-modal");
      } else if (!elClearModal.hidden) {
        closeModal("clear-modal");
      } else if (!elQrModal.hidden) {
        closeModal("qr-modal");
      } else if (state.batchMode) {
        exitBatchMode();
      }
    });

    elQrAddr.addEventListener("click", () => {
      const addr = (elQrAddr.textContent || "").trim();
      if (addr && addr.startsWith("http")) copyText(addr);
    });

    elBtnTheme.addEventListener("click", toggleTheme);
    elBtnQr.addEventListener("click", openQrModal);
    elBtnQrRefresh.addEventListener("click", openQrModal);

    elBtnAuthReset.addEventListener("click", async () => {
      try {
        const resp = await apiFetch("/api/auth/reset", { method: "POST" });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "重置失败", "error");
          return;
        }
        if (data.pair) renderQrPayload(data.pair);
        showToast("口令已重置，旧设备已全部下线");
      } catch (err) {
        showToast(err.message || "重置失败", "error");
      }
    });

    elBtnOpenDir.addEventListener("click", () => {
      if (window.pywebview && window.pywebview.api) {
        window.pywebview.api.open_save_dir();
      }
    });

    elBtnClear.addEventListener("click", () => {
      elChkDeleteFiles.checked = false;
      openModal("clear-modal");
    });

    elBtnClearConfirm.addEventListener("click", async () => {
      const deleteFiles = elChkDeleteFiles.checked;
      closeModal("clear-modal");
      try {
        const resp = await apiFetch("/api/messages/clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ delete_files: deleteFiles }),
        });
        if (!resp.ok) {
          showToast("清空失败", "error");
          return;
        }
        state.messageMap.clear();
        state.messages = [];
        state.selectedIds.clear();
        state.downloadedIds.clear();
        state.hasMore = false;
        if (!elGallery.hidden) closeGallery();
        if (state.batchMode) exitBatchMode();
        renderMessages();
        showToast(deleteFiles ? "已清空记录与已保存文件" : "已清空历史记录");
      } catch (err) {
        showToast(err.message || "清空失败", "error");
      }
    });

    document.querySelectorAll("[data-close]").forEach((node) => {
      node.addEventListener("click", () => closeModal(node.dataset.close));
    });

    elBtnGalleryClose.addEventListener("click", closeGallery);
    $("gallery-stage").addEventListener("click", (ev) => {
      if (ev.target === ev.currentTarget) closeGallery();
    });

    // 桌面端拖拽视觉反馈（真实绝对路径由 Python DOMEventHandler 零拷贝捕获）
    document.addEventListener("dragenter", (ev) => {
      if (state.role !== "desktop") return;
      ev.preventDefault();
      state.dragDepth += 1;
      elDropOverlay.hidden = false;
    });
    document.addEventListener("dragover", (ev) => {
      if (state.role !== "desktop") return;
      ev.preventDefault();
    });
    document.addEventListener("dragleave", () => {
      if (state.role !== "desktop") return;
      state.dragDepth = Math.max(0, state.dragDepth - 1);
      if (state.dragDepth === 0) elDropOverlay.hidden = true;
    });
    document.addEventListener("drop", (ev) => {
      if (state.role !== "desktop") return;
      ev.preventDefault();
      state.dragDepth = 0;
      elDropOverlay.hidden = true;
      // 若脱离 pywebview 在普通浏览器打开桌面端，退回走文件上传；在 pywebview 内由 Python 零拷贝接管
      if (!(window.pywebview && window.pywebview.api) && ev.dataTransfer && ev.dataTransfer.files.length) {
        enqueueFiles(ev.dataTransfer.files);
      }
    });
  }

  async function bootstrap() {
    bindEvents();
    applyTheme(state.theme, { persist: false, syncDesktop: false });
    try {
      const resp = await apiFetch("/api/me");
      const me = await resp.json();
      state.role = me.role === "desktop" ? "desktop" : "mobile";
      state.lanIp = me.lan_ip || "";
      state.port = me.port || 28888;
      state.onlineMobileCount = Number(me.online_mobile_count || 0);
      document.body.classList.add(`role-${state.role}`);
      if (state.role === "desktop") {
        if (me.desktop_theme === "dark" || me.desktop_theme === "light") {
          applyTheme(me.desktop_theme, { persist: true, syncDesktop: true });
        } else {
          applyTheme(state.theme, { persist: true, syncDesktop: true });
        }
      }
      if (state.role === "desktop") {
        elEmptyHint.textContent = "点击右上角二维码按钮让手机扫码，或直接把文件拖进此窗口零拷贝发送。";
      } else {
        elEmptyHint.textContent = "发文字、原图或大文件给电脑，原画质不压缩，不经第三方服务器。";
      }
      await loadInitialMessages();
      connectWs();
    } catch (err) {
      if (!state.authInvalid) {
        updateHeaderStatus(false);
        showToast(err.message || "初始化失败", "error");
      }
    }
  }

  bootstrap();
})();
