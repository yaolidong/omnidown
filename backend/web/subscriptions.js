(() => {
  "use strict";
  const base = "/api/v1/subscriptions";

  function matchesNote(profile, selected, link) {
    const home = new URL(profile);
    if (typeof link !== "string" || !link.startsWith(`https://${home.host}/`) || /[\s\\#]/.test(link)) return false;
    const url = new URL(link);
    const id = selected.split("/").pop();
    const path = url.pathname.replace(/\/$/, "");
    const ids = [...url.searchParams.getAll("note_id"), ...url.searchParams.getAll("noteId")];
    if (ids.length && (ids.length !== 1 || ids[0].toLowerCase() !== id)) return false;
    if (path === home.pathname) return ids.length === 1;
    const split = path.lastIndexOf("/");
    return ["/explore", "/discovery/item", "/item", home.pathname].includes(path.slice(0, split))
      && path.slice(split + 1).toLowerCase() === id;
  }

  function mount({ root, apiFetch, onExtract, toast = () => {} }) {
    const panel = document.createElement("section");
    root.replaceChildren(panel);
    let busy = false;
    const active = () => panel.parentNode === root;

    function element(parent, tag, text = "") {
      const node = document.createElement(tag);
      node.textContent = text;
      parent.append(node);
      return node;
    }

    function line(parent) {
      const row = element(parent, "div");
      row.style.cssText = "display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:10px 0";
      return row;
    }

    function button(parent, label, click, primary = false) {
      const node = element(parent, "button", label);
      node.type = "button";
      node.className = primary ? "primary-btn" : "ghost-btn";
      node.onclick = click;
      return node;
    }

    panel.style.cssText = "overflow-wrap:anywhere;font-size:14px;line-height:1.6";
    element(panel, "p", "服务运行时，每小时匿名检查主页前 50 项。首次只记录已有作品，之后列出新发现的未下载作品。由你选择要解析的链接。");
    const form = line(panel);
    const input = element(form, "input");
    input.placeholder = "公开 HTTPS 主页（不含参数）";
    input.setAttribute("aria-label", "博主主页");
    input.autocomplete = "off";
    input.maxLength = 256;
    input.style.cssText = "flex:1 1 220px;min-width:0;padding:8px;background:var(--bg-inset);color:inherit;border:1px solid var(--border-strong);border-radius:8px";
    button(form, "订阅", () => {
      const url = input.value.trim();
      if (!/^https:\/\/[a-z.]+\/[\w@/-]+$/.test(url)) return toast("请填写不含参数的公开 HTTPS 主页", "error");
      refresh("", "POST", { url });
    }, true);
    button(form, "更新列表", () => refresh());
    const status = element(panel, "p");
    status.setAttribute("role", "status");
    const list = element(panel, "div");

    function render(rows) {
      const selected = new Set([...list.querySelectorAll("input:checked")].map(node => `${node.dataset.profile}:${node.value}`));
      list.replaceChildren();
      if (!rows.length) element(list, "p", "尚未订阅博主");
      for (const row of rows) {
        const path = `/${row.id}`;
        const section = element(list, "section");
        section.style.cssText = "border-top:1px solid var(--border-strong);padding:14px 0";
        element(section, "strong", row.url);
        const result = { baseline: "已建立基线", failed: "检查失败，保留原列表", ok: `新增 ${row.added} 项` };
        const last = row.checked_at == null ? "等待首次检查" : `${new Date(row.checked_at * 1000).toLocaleString()} · ${result[row.result]}`;
        element(section, "p", (row.paused ? "已暂停 · " : "") + last);
        const actions = line(section);
        if (!row.paused) button(actions, "立即检查", () => refresh(path + "/check", "POST"));
        button(actions, row.paused ? "恢复" : "暂停", () => refresh(path + (row.paused ? "/resume" : "/pause"), "POST"));
        const autoNasBtn = button(
          actions,
          row.auto_nas ? "自动存 NAS: 开" : "自动存 NAS: 关",
          () => refresh(path + "/auto-nas", "POST", { enabled: !row.auto_nas })
        );
        autoNasBtn.setAttribute("role", "switch");
        autoNasBtn.setAttribute("aria-checked", row.auto_nas ? "true" : "false");
        autoNasBtn.dataset.action = "auto-nas";
        button(actions, "取消订阅", () => {
          if (window.confirm("取消订阅并清除此博主的待下载列表？")) refresh(path, "DELETE");
        });
        element(section, "p", `待下载 ${row.pending.length} 项`);
        if (!row.pending.length) continue;
        const boxes = row.pending.map(url => {
          const label = element(section, "label");
          label.style.cssText = "display:block;padding:6px 0;cursor:pointer";
          const box = element(label, "input");
          box.type = "checkbox";
          box.value = url;
          box.dataset.profile = row.id;
          box.checked = selected.has(`${row.id}:${url}`);
          label.append(` ${url}`);
          return box;
        });
        const chosen = () => boxes.filter(box => box.checked).map(box => box.value);
        const enqueue = button(line(section), "加入解析队列", async () => {
          const urls = chosen();
          if (!urls.length || busy || !active()) return;
          busy = true;
          enqueue.disabled = true;
          boxes.forEach(box => { box.disabled = true; });
          try {
            let links = urls;
            if (urls.some(url => url.startsWith("https://www.xiaohongshu.com/explore/"))) {
              if (row.paused) return status.textContent = "请先恢复订阅，再获取笔记链接";
              if (urls.length > 50) return status.textContent = "每次最多选择 50 条笔记";
              status.textContent = "正在从公开主页获取所选笔记链接…";
              const res = await apiFetch(base + path + "/resolve", {
                method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ urls }),
              });
              if (!active()) return;
              if (!res.ok) {
                const messages = {
                  401: "请检查访问权限后重试", 403: "请检查访问权限后重试",
                  409: "部分笔记已不在公开主页或订阅已变化。请更新列表、分开勾选，或手动复制分享链接解析。",
                  429: "请求过于频繁，请 5 分钟后重试",
                };
                status.textContent = messages[res.status] || "暂时无法获取笔记，请稍后重试或从主页复制分享链接解析";
                return;
              }
              links = (await res.json()).urls;
              if (!active()) return;
              if (!Array.isArray(links) || links.length !== urls.length
                  || !links.every((link, i) => matchesNote(row.url, urls[i], link))) throw new Error();
              status.textContent = "";
            }
            await onExtract(links);
            boxes.forEach(box => { box.checked = false; });
          } catch {
            status.textContent = "加入解析队列失败，请重试或从主页复制分享链接解析";
            toast("加入解析队列失败，请重试", "error");
          } finally {
            busy = false;
            boxes.forEach(box => { box.disabled = false; });
            update();
          }
        }, true);
        const update = () => { enqueue.disabled = !chosen().length; };
        boxes.forEach(box => { box.onchange = update; });
        update();
      }
    }

    async function refresh(path = "", method = "GET", body) {
      if (busy || !active()) return;
      busy = true;
      status.textContent = path.endsWith("/check") ? "正在检查主页…" : "正在更新…";
      try {
        if (method !== "GET") {
          const options = { method };
          if (body) {
            options.headers = { "Content-Type": "application/json" };
            options.body = JSON.stringify(body);
          }
          const res = await apiFetch(base + path, options);
          if (!active()) return;
          if (!res.ok) {
            const messages = { 400: "请检查主页地址", 403: "请检查访问权限", 409: "订阅重复、已达上限或状态已变化", 429: "请稍后再试，同一主页每 5 分钟可检查一次" };
            status.textContent = messages[res.status] || "操作失败，请更新列表后重试";
            return;
          }
          if (body) input.value = "";
        }
        const res = await apiFetch(base, { cache: "no-store" });
        if (!res.ok) throw new Error();
        const rows = await res.json();
        if (active()) {
          render(rows);
          status.textContent = "";
        }
      } catch {
        if (active()) status.textContent = "无法更新，请检查连接和访问权限后重试";
      } finally {
        busy = false;
      }
    }

    refresh();
    return { refresh, destroy: () => panel.remove() };
  }

  window.OmniSubscriptions = { mount };
})();
