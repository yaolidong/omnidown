/* OmniDown NAS Offline Archival Queue, Media Library Browser & Push Notification Panel */
(() => {
  "use strict";

  function formatSize(bytes) {
    if (!bytes || bytes <= 0) return "";
    if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }

  function mount({ root, apiFetch, nativeHandoff, getApiKey = () => "", getNamingTemplate = () => "{platform}/{author}/{date}_{title}", toast = () => {} }) {
    const wrap = document.createElement("section");
    wrap.className = "nas-panel";
    root.replaceChildren(wrap);

    let activeTab = "tasks";
    let tasks = [];
    let library = [];
    let libQuery = "";
    let libPlatform = "all";
    let notifyCfg = null;
    let playingId = null;

    const el = (parent, tag, text = "", cls = "") => {
      const node = document.createElement(tag);
      if (text) node.textContent = text;
      if (cls) node.className = cls;
      parent.append(node);
      return node;
    };

    const tabsRow = el(wrap, "div", "", "pref-actions-row");
    tabsRow.style.marginBottom = "12px";
    const tabBtns = {};
    for (const [key, label] of [
      ["tasks", "离线任务队列"],
      ["library", "已归档媒体库"],
      ["notify", "完工推送通知"],
    ]) {
      const btn = el(tabsRow, "button", label, key === activeTab ? "secondary-btn" : "ghost-btn");
      btn.type = "button";
      btn.dataset.nasTab = key;
      btn.onclick = () => {
        activeTab = key;
        updateTabButtons();
        loadCurrent();
      };
      tabBtns[key] = btn;
    }

    const statusLine = el(wrap, "p", "", "client-meta");
    statusLine.setAttribute("role", "status");
    const body = el(wrap, "div");

    function updateTabButtons() {
      for (const [key, btn] of Object.entries(tabBtns)) {
        btn.className = key === activeTab ? "secondary-btn" : "ghost-btn";
      }
    }

    async function authorizedUrl(rawPath) {
      if (!getApiKey()) return rawPath;
      const r = await apiFetch("/api/v1/download-ticket", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: rawPath }),
      });
      if (!r.ok) throw new Error("无法签发访问票据");
      const tk = (await r.json()).ticket;
      const sep = rawPath.includes("?") ? "&" : "?";
      return `${rawPath}${sep}ticket=${encodeURIComponent(tk)}`;
    }

    function renderTasks() {
      body.replaceChildren();
      const form = el(body, "div", "", "cookie-input-row");
      form.style.marginBottom = "12px";
      const urlInput = el(form, "input");
      urlInput.type = "url";
      urlInput.placeholder = "粘贴链接直接交由 NAS 后台离线解析并归档（支持 Emby/Jellyfin NFO+封面+字幕）";
      urlInput.style.flex = "1";
      const addBtn = el(form, "button", "推送到 NAS", "primary-btn");
      addBtn.type = "button";
      addBtn.onclick = async () => {
        const u = urlInput.value.trim();
        if (!/^https?:\/\//i.test(u)) return toast("请输入有效的 HTTP/HTTPS 链接", "error");
        addBtn.disabled = true;
        try {
          const r = await apiFetch("/api/v1/nas/save", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              url: u,
              mode: "direct",
              naming_template: getNamingTemplate(),
              include_nfo: true,
              include_cover: true,
              include_subtitles: true,
              include_danmaku: true,
            }),
          });
          const d = await r.json();
          if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
          urlInput.value = "";
          toast("已加入 NAS 离线下载队列", "success");
          await loadTasks();
        } catch (err) {
          toast(err.message, "error");
        } finally {
          addBtn.disabled = false;
        }
      };

      const refreshBtn = el(form, "button", "刷新", "ghost-btn");
      refreshBtn.type = "button";
      refreshBtn.onclick = () => loadTasks();

      if (!tasks.length) {
        el(body, "p", "暂无 NAS 离线下载任务，可在上方粘贴链接或在下载卡片点击「存到 NAS」。", "client-meta");
        return;
      }

      for (const item of tasks) {
        const card = el(body, "div", "", "cookie-item");
        const head = el(card, "div", "", "cookie-head");
        const titleEl = el(head, "strong", `[${item.platform_label || item.platform}] ${item.title}`);
        titleEl.style.overflowWrap = "anywhere";
        const badgeText = {
          queued: "排队中",
          running: `下载中 ${item.progress_pct || 0}%`,
          completed: `已完成 · ${formatSize(item.size_bytes)}`,
          failed: "失败",
          cancelled: "已取消",
        }[item.status] || item.status;
        el(head, "span", badgeText, `cookie-status${item.status === "completed" ? " configured" : ""}`);

        el(card, "p", `${item.author || ""} · ${item.stage || ""}${item.rel_path ? ` · ${item.rel_path}` : ""}`, "client-meta");
        if (item.error) {
          const errEl = el(card, "p", item.error, "client-meta");
          errEl.style.color = "var(--danger, #e57373)";
        }

        const actions = el(card, "div", "", "pref-actions-row");
        if (item.status === "completed" && item.stream_url) {
          const playBtn = el(actions, "button", playingId === item.id ? "收起预览" : "在线播放", "secondary-btn");
          playBtn.type = "button";
          playBtn.onclick = () => {
            playingId = playingId === item.id ? null : item.id;
            renderTasks();
          };
          const dlBtn = el(actions, "button", "下载到本地", "ghost-btn");
          dlBtn.type = "button";
          dlBtn.onclick = () => {
            const fname = (item.rel_path || "media.mp4").split("/").pop();
            nativeHandoff(`${item.stream_url}?download=true`, fname).catch((e) => toast(e.message, "error"));
          };
        }
        if (item.status === "failed" || item.status === "cancelled") {
          const retryBtn = el(actions, "button", "重试", "secondary-btn");
          retryBtn.type = "button";
          retryBtn.onclick = async () => {
            const r = await apiFetch(`/api/v1/nas/tasks/${item.id}/retry`, { method: "POST" });
            if (r.ok) {
              toast("已重新加入 NAS 队列", "info");
              loadTasks();
            }
          };
        }
        const delBtn = el(actions, "button", item.status === "running" ? "取消任务" : "移除记录", "ghost-btn");
        delBtn.type = "button";
        delBtn.onclick = async () => {
          const r = await apiFetch(`/api/v1/nas/tasks/${item.id}`, { method: "DELETE" });
          if (r.ok) loadTasks();
        };
        if (item.status === "completed") {
          const delFileBtn = el(actions, "button", "删除文件", "ghost-btn");
          delFileBtn.type = "button";
          delFileBtn.onclick = async () => {
            if (!window.confirm(`确定从 NAS 磁盘永久删除 ${item.rel_path} 及其附属文件？`)) return;
            const r = await apiFetch(`/api/v1/nas/tasks/${item.id}?delete_files=true`, { method: "DELETE" });
            if (r.ok) {
              toast("已从 NAS 磁盘删除", "info");
              loadTasks();
            }
          };
        }

        if (playingId === item.id && item.stream_url) {
          const playerWrap = el(card, "div");
          playerWrap.style.marginTop = "10px";
          const video = el(playerWrap, "video");
          video.controls = true;
          video.preload = "metadata";
          video.style.cssText = "width:100%;max-height:320px;border-radius:8px;background:#000";
          authorizedUrl(item.stream_url).then((src) => {
            video.src = src;
          }).catch((e) => toast(e.message, "error"));
        }
      }
    }

    function renderLibrary() {
      body.replaceChildren();
      const filterRow = el(body, "div", "", "cookie-input-row");
      filterRow.style.marginBottom = "12px";
      const searchIn = el(filterRow, "input");
      searchIn.type = "search";
      searchIn.placeholder = "搜索 NAS 媒体库（标题、作者、路径）";
      searchIn.value = libQuery;
      searchIn.style.flex = "1";
      const platSel = el(filterRow, "select");
      for (const [val, lbl] of [
        ["all", "全部站点"],
        ["bilibili", "哔哩哔哩"],
        ["youtube", "YouTube"],
        ["xiaohongshu", "小红书"],
        ["douyin", "抖音"],
        ["twitter_x", "X / Twitter"],
        ["weixin", "微信 / 公众号"],
        ["weibo", "微博"],
        ["kuaishou", "快手"],
      ]) {
        platSel.add(new Option(lbl, val));
      }
      platSel.value = libPlatform;
      const goBtn = el(filterRow, "button", "搜索", "secondary-btn");
      goBtn.type = "button";
      const doSearch = () => {
        libQuery = searchIn.value.trim();
        libPlatform = platSel.value;
        loadLibrary();
      };
      goBtn.onclick = doSearch;
      searchIn.onkeydown = (e) => { if (e.key === "Enter") doSearch(); };
      platSel.onchange = doSearch;

      if (!library.length) {
        el(body, "p", "媒体库暂无匹配项。", "client-meta");
        return;
      }
      for (const item of library) {
        const card = el(body, "div", "", "cookie-item");
        const head = el(card, "div", "", "cookie-head");
        el(head, "strong", item.title);
        el(head, "span", `${item.platform_label || item.platform} · ${formatSize(item.size_bytes)}`, "cookie-status configured");
        const badges = [
          item.author,
          item.rel_path,
          item.nfo_path ? "NFO" : null,
          (item.subtitle_paths || []).length ? "字幕" : null,
          item.danmaku_path ? "弹幕" : null,
        ].filter(Boolean).join(" · ");
        el(card, "p", badges, "client-meta");
        if (item.stream_url) {
          const actions = el(card, "div", "", "pref-actions-row");
          const playBtn = el(actions, "button", playingId === item.id ? "收起预览" : "在线播放", "secondary-btn");
          playBtn.type = "button";
          playBtn.onclick = () => {
            playingId = playingId === item.id ? null : item.id;
            renderLibrary();
          };
          const dlBtn = el(actions, "button", "下载文件", "ghost-btn");
          dlBtn.type = "button";
          dlBtn.onclick = () => {
            const fname = (item.rel_path || "media.mp4").split("/").pop();
            nativeHandoff(`${item.stream_url}?download=true`, fname).catch((e) => toast(e.message, "error"));
          };
          if (playingId === item.id) {
            const playerWrap = el(card, "div");
            playerWrap.style.marginTop = "10px";
            const video = el(playerWrap, "video");
            video.controls = true;
            video.preload = "metadata";
            video.style.cssText = "width:100%;max-height:320px;border-radius:8px;background:#000";
            authorizedUrl(item.stream_url).then((src) => {
              video.src = src;
            }).catch((e) => toast(e.message, "error"));
          }
        }
      }
    }

    function renderNotify() {
      body.replaceChildren();
      const cfg = notifyCfg || { enabled: false, bark_group: "OmniDown", notify_on_failure: true };
      const box = el(body, "div", "", "cookie-item");
      el(box, "p", "配置后，NAS 离线下载或博主订阅自动归档完成时将自动推送到你的手机/聊天群。留空不会覆盖已保存密钥。", "client-meta");

      const mkCheck = (labelText, checked) => {
        const lbl = el(box, "label");
        lbl.style.cssText = "display:flex;align-items:center;gap:8px;margin:8px 0;cursor:pointer";
        const chk = el(lbl, "input");
        chk.type = "checkbox";
        chk.checked = Boolean(checked);
        lbl.append(labelText);
        return chk;
      };
      const mkField = (labelText, placeholder, value = "", type = "text") => {
        const lbl = el(box, "label");
        lbl.style.cssText = "display:block;margin:10px 0";
        el(lbl, "div", labelText, "client-meta");
        const inp = el(lbl, "input");
        inp.type = type;
        inp.placeholder = placeholder;
        inp.value = value;
        inp.style.cssText = "width:100%;margin-top:4px;padding:8px;background:var(--bg-inset);color:inherit;border:1px solid var(--border-strong);border-radius:8px";
        return inp;
      };

      const chkEnabled = mkCheck("启用 NAS 完工推送通知", cfg.enabled);
      const chkFailure = mkCheck("任务失败时也发送提醒", cfg.notify_on_failure !== false);
      const inBark = mkField(
        `Bark 推送地址${cfg.bark_configured ? `（已配置：${cfg.bark_host || "已保存"}）` : ""}`,
        "https://api.day.app/你的设备Key",
        "",
        "password"
      );
      const inBarkGroup = mkField("Bark 分组名", "OmniDown", cfg.bark_group || "OmniDown");
      const inTgToken = mkField(
        `Telegram Bot Token${cfg.telegram_configured ? "（已配置）" : ""}`,
        "123456:ABC-DEF...",
        "",
        "password"
      );
      const inTgChat = mkField(
        `Telegram Chat ID${cfg.telegram_chat_id_masked ? `（当前：${cfg.telegram_chat_id_masked}）` : ""}`,
        "例如 123456789",
        ""
      );
      const inWebhook = mkField(
        `通用 Webhook URL（飞书/钉钉/ntfy/Discord）${cfg.webhook_configured ? `（已配置：${cfg.webhook_host || "已保存"}）` : ""}`,
        "https://example.com/webhook",
        "",
        "password"
      );

      const btnRow = el(box, "div", "", "pref-actions-row");
      btnRow.style.marginTop = "12px";
      const saveBtn = el(btnRow, "button", "保存通知配置", "primary-btn");
      saveBtn.type = "button";
      saveBtn.onclick = async () => {
        const payload = {
          enabled: chkEnabled.checked,
          notify_on_failure: chkFailure.checked,
          bark_group: inBarkGroup.value.trim() || "OmniDown",
        };
        if (inBark.value.trim()) payload.bark_url = inBark.value.trim();
        if (inTgToken.value.trim()) payload.telegram_bot_token = inTgToken.value.trim();
        if (inTgChat.value.trim()) payload.telegram_chat_id = inTgChat.value.trim();
        if (inWebhook.value.trim()) payload.webhook_url = inWebhook.value.trim();
        const r = await apiFetch("/api/v1/settings/notifications", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const d = await r.json();
        if (!r.ok) return toast(d.detail || "保存失败", "error");
        notifyCfg = d;
        toast("推送通知配置已保存", "success");
        renderNotify();
      };
      const testBtn = el(btnRow, "button", "发送测试推送", "secondary-btn");
      testBtn.type = "button";
      testBtn.onclick = async () => {
        testBtn.disabled = true;
        try {
          const r = await apiFetch("/api/v1/settings/notifications/test", { method: "POST" });
          const d = await r.json();
          if (!r.ok) throw new Error(d.detail || "测试失败");
          toast(`测试推送已发出（成功 ${d.sent}，失败 ${d.failed}）`, d.failed ? "error" : "success");
        } catch (err) {
          toast(err.message, "error");
        } finally {
          testBtn.disabled = false;
        }
      };

      const clearChannels = [
        cfg.bark_configured ? ["bark", "clear_bark", "清除 Bark"] : null,
        cfg.telegram_configured ? ["telegram", "clear_telegram", "清除 Telegram"] : null,
        cfg.webhook_configured ? ["webhook", "clear_webhook", "清除 Webhook"] : null,
      ].filter(Boolean);
      if (clearChannels.length) {
        const clearRow = el(box, "div", "", "pref-actions-row");
        clearRow.style.marginTop = "8px";
        for (const [chKey, fieldName, labelText] of clearChannels) {
          const cBtn = el(clearRow, "button", labelText, "ghost-btn");
          cBtn.type = "button";
          cBtn.dataset.clearChannel = chKey;
          cBtn.onclick = async () => {
            const r = await apiFetch("/api/v1/settings/notifications", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ [fieldName]: true }),
            });
            const d = await r.json();
            if (!r.ok) return toast(d.detail || "清除失败", "error");
            notifyCfg = d;
            toast(`已清除 ${chKey} 凭据`, "info");
            renderNotify();
          };
        }
      }
    }

    async function loadTasks() {
      statusLine.textContent = "正在刷新 NAS 离线队列…";
      try {
        const r = await apiFetch("/api/v1/nas/tasks");
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const d = await r.json();
        tasks = d.items || [];
        statusLine.textContent = `共 ${tasks.length} 条 NAS 离线记录`;
        if (activeTab === "tasks") renderTasks();
      } catch (err) {
        statusLine.textContent = `读取 NAS 队列失败：${err.message}`;
      }
    }

    async function loadLibrary() {
      statusLine.textContent = "正在检索 NAS 媒体库…";
      try {
        const qs = new URLSearchParams({ q: libQuery, platform: libPlatform, limit: "100" });
        const r = await apiFetch(`/api/v1/nas/library?${qs.toString()}`);
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const d = await r.json();
        library = d.items || [];
        statusLine.textContent = `已归档 ${d.total || 0} 项媒体 · 目录 ${d.download_dir_name || "downloads"}`;
        if (activeTab === "library") renderLibrary();
      } catch (err) {
        statusLine.textContent = `读取媒体库失败：${err.message}`;
      }
    }

    async function loadNotify() {
      statusLine.textContent = "正在读取推送配置…";
      try {
        const r = await apiFetch("/api/v1/settings/notifications");
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        notifyCfg = await r.json();
        statusLine.textContent = notifyCfg.enabled ? "完工推送已启用" : "完工推送未启用";
        if (activeTab === "notify") renderNotify();
      } catch (err) {
        statusLine.textContent = `读取推送配置失败：${err.message}`;
      }
    }

    function loadCurrent() {
      if (activeTab === "tasks") return loadTasks();
      if (activeTab === "library") return loadLibrary();
      return loadNotify();
    }

    function onNasEvent(item) {
      if (!wrap.isConnected) return;
      if (item && item.id) {
        const idx = tasks.findIndex((t) => t.id === item.id);
        if (idx >= 0) tasks[idx] = item;
        else tasks.unshift(item);
        if (activeTab === "tasks") renderTasks();
        else if (activeTab === "library" && item.status === "completed") loadLibrary();
      }
    }

    function onNasDeleted(id) {
      if (!wrap.isConnected || !id) return;
      tasks = tasks.filter((t) => t.id !== id);
      library = library.filter((t) => t.id !== id);
      if (playingId === id) playingId = null;
      if (activeTab === "tasks") renderTasks();
      else if (activeTab === "library") renderLibrary();
    }

    function destroy() {
      for (const vid of wrap.querySelectorAll("video, audio")) {
        try {
          vid.pause();
          vid.removeAttribute("src");
          vid.load();
        } catch (_) {}
      }
      wrap.remove();
    }

    loadCurrent();
    return { refresh: loadCurrent, onNasEvent, onNasDeleted, destroy };
  }

  window.OmniNas = { mount };
})();
