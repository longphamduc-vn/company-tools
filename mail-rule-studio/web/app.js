(() => {
  "use strict";

  // Capture local session token from URL query param once and hide it from address bar
  const urlParams = new URLSearchParams(window.location.search);
  const queryToken = urlParams.get("token");
  if (queryToken) {
    sessionStorage.setItem("mrs_token", queryToken);
    window.history.replaceState({}, document.title, window.location.pathname);
  }
  const getToken = () => sessionStorage.getItem("mrs_token") || "";

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    const token = getToken();
    if (token) headers["X-MRS-Token"] = token;
    if (options.body && !(options.body instanceof FormData) && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, { ...options, headers });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `HTTP Error ${resp.status}`);
    }
    return data;
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(message, kind = "info", action = null) {
    const stack = document.getElementById("toastStack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    const span = document.createElement("span");
    span.textContent = message;
    el.appendChild(span);
    if (action) {
      const btn = document.createElement("button");
      btn.className = "btn btn-xs btn-secondary";
      btn.textContent = action.label;
      btn.onclick = () => {
        action.onClick();
        el.remove();
      };
      el.appendChild(btn);
    }
    stack.appendChild(el);
    setTimeout(() => el.remove(), action ? 9000 : 4500);
  }

  // -------------------------------------------------------------------------
  // Client State
  // -------------------------------------------------------------------------
  const state = {
    full: null,
    mails: [],
    mailFilter: "all",
    mailSearch: "",
    selectedMailIds: new Set(),
    viewingMailId: null,
    viewingMailDetail: null,
    emailViewMode: "html", // "html" | "text"
    selectedFolderPath: null,
    collapsedFolders: new Set(),
    renamingFolderPath: null,      // inline rename state (no browser prompt!)
    addingSubfolderUnder: null,    // inline subfolder add state (rapid Enter entry!)
    dragPayload: null,
    pendingDrop: null,
    pendingMoveRule: null,
    advRuleTargetFolder: null,
    rescuedRules: [],
    rescuedStoreFolders: [],
  };

  function flattenTree(nodes, prefix = "", acc = []) {
    for (const node of nodes || []) {
      const path = prefix ? `${prefix}/${node.name}` : node.name;
      acc.push({ path, node });
      if (node.children && node.children.length) {
        flattenTree(node.children, path, acc);
      }
    }
    return acc;
  }

  function findTreeNode(nodes, targetPath) {
    const target = (targetPath || "").toLowerCase();
    for (const { path, node } of flattenTree(nodes)) {
      if (path.toLowerCase() === target) return node;
    }
    return null;
  }

  function expandAncestors(folderPath) {
    const parts = (folderPath || "").split("/").filter(Boolean);
    let acc = "";
    for (const p of parts) {
      acc = acc ? `${acc}/${p}` : p;
      state.collapsedFolders.delete(acc);
    }
  }

  function ruleChipLabel(entry) {
    if (entry.label) return entry.label;
    if (entry.raw_shorthand) return entry.raw_shorthand;
    const atoms = (entry.all && entry.all.length) ? entry.all : (entry.any || []);
    if (!atoms.length) return entry.id;
    return atoms.map((a) => {
      const v = Array.isArray(a.value) ? a.value.join(", ") : String(a.value);
      return a.op === "in_var" ? `${a.field}: $${v}` : (a.field === "from" || a.field === "from_domain" ? v : `${a.field}: ${v}`);
    }).join(" & ");
  }

  function filterLocalMails(allMails) {
    const q = (state.mailSearch || "").trim().toLowerCase();
    return (allMails || []).filter((m) => {
      const matched = Boolean(m.match_preview && m.match_preview.matched);
      if (state.mailFilter === "unmatched" && matched) return false;
      if (state.mailFilter === "matched" && !matched) return false;
      if (q) {
        const blob = `${m.subject} ${m.sender_email} ${m.sender_name} ${m.body_preview}`.toLowerCase();
        if (!blob.includes(q)) return false;
      }
      return true;
    });
  }

  // -------------------------------------------------------------------------
  // Data Loading & Full Render (1 single API call — zero COM contention!)
  // -------------------------------------------------------------------------
  async function loadAll(preserveSelection = true, forceRefresh = false) {
    try {
      const fullState = await api(`/api/state${forceRefresh ? "?refresh=true" : ""}`);
      state.full = fullState;
      const allMails = fullState.mails || [];
      state.mails = filterLocalMails(allMails);

      if (!preserveSelection || !state.selectedFolderPath || !findTreeNode(fullState.effective_doc.tree, state.selectedFolderPath)) {
        const flat = flattenTree(fullState.effective_doc.tree);
        const preferred = flat.find((x) => x.path.toLowerCase() === "team 1/part 1") || flat[0];
        state.selectedFolderPath = preferred ? preferred.path : null;
      }

      const mailMeta = {
        total: allMails.length,
        filtered: state.mails.length,
        matched_count: fullState.dry_run.matched_count,
        unmatched_count: fullState.dry_run.unmatched_count,
      };

      renderTopbar();
      renderWarnings();
      renderMails(mailMeta);
      renderTree();
      renderInspector();
      renderDryRunTab();
      renderHistoryTab();
    } catch (err) {
      toast(`Failed to load workspace: ${err.message}`, "error");
    }
  }

  async function reloadMailsOnly() {
    if (state.full && Array.isArray(state.full.mails)) {
      const allMails = state.full.mails;
      state.mails = filterLocalMails(allMails);
      renderMails({
        total: allMails.length,
        filtered: state.mails.length,
        matched_count: state.full.dry_run.matched_count,
        unmatched_count: state.full.dry_run.unmatched_count,
      });
      return;
    }
    await loadAll(true, false);
  }

  // -------------------------------------------------------------------------
  // Topbar & Warning Banner
  // -------------------------------------------------------------------------
  function renderTopbar() {
    const { status, stores_info } = state.full;
    const dot = document.getElementById("connectorDot");
    const lbl = document.getElementById("connectorLabel");
    dot.className = "dot" + (status.connected ? (status.connector === "sandbox" ? " warn" : "") : " err");
    lbl.textContent = status.connector === "sandbox"
      ? "Sandbox Demo (Sample Data)"
      : (status.connected ? "Outlook Classic (Real Data)" : "Outlook Classic (Not Connected)");

    document.getElementById("btnResetSandbox").classList.toggle("hidden", status.connector !== "sandbox");

    const fp = state.full.file_paths || {};
    const activeStore = (stores_info.stores || []).find((s) => s.is_active)
      || stores_info.policy.active_store
      || { name: "No Store Selected", file_path: "", size_gb: 0, max_size_gb: 15, usage_pct: 0, status: "ok" };

    const activePath = activeStore.file_path || fp.active_store_file_path || "";
    document.getElementById("activeStoreName").textContent = activeStore.name || "No Store Selected";
    const pathEl = document.getElementById("activeStorePath");
    pathEl.textContent = activePath || (status.connector === "outlook_com" ? "Click to choose target .pst" : "");
    pathEl.title = activePath || "";
    document.getElementById("btnStorePill").title = activePath
      ? `Target Store: ${activeStore.name}\nFile: ${activePath}\nClick to manage PST stores & rotation`
      : "Manage PST Stores, monitor size, and rotate yearly or on error";

    // Column 1: Source Inbox dropdown + exact .ost/.pst source file path
    const srcSel = document.getElementById("selQuickSourceInbox");
    const sources = state.full.source_folders || [];
    const curSrcStore = fp.source_store_name || (state.full.storage_config.source_folders?.[0]?.store || "");
    if (sources.length) {
      srcSel.innerHTML = sources.map((sf) =>
        `<option value="${esc(sf.store)}||${esc(sf.path)}" ${sf.store.toLowerCase() === curSrcStore.toLowerCase() ? "selected" : ""}>📬 ${esc(sf.label)}</option>`
      ).join("");
      srcSel.disabled = false;
    } else {
      srcSel.innerHTML = `<option value="">📬 Default Inbox</option>`;
      srcSel.disabled = true;
    }
    const srcPathEl = document.getElementById("sourceFilePathBar");
    if (fp.source_file_path) {
      srcPathEl.classList.remove("hidden");
      srcPathEl.textContent = `Source file: ${fp.source_file_path}`;
      srcPathEl.title = `${fp.source_file_path} (Click to copy)`;
      srcPathEl.dataset.copyPath = fp.source_file_path;
    } else {
      srcPathEl.classList.add("hidden");
    }

    // Column 2: Active YAML config file path bar
    const cfgBarText = document.getElementById("configFilePathText");
    if (fp.personal_rules_yaml) {
      const teamSuffix = (fp.team_yaml_paths && fp.team_yaml_paths.length)
        ? ` (+${fp.team_yaml_paths.length} team YAML)`
        : "";
      cfgBarText.textContent = `📄 ${fp.personal_rules_yaml}${teamSuffix}`;
      cfgBarText.title = `Rules YAML: ${fp.personal_rules_yaml}\nStorage Config: ${fp.storage_config_yaml || ""}\nClick to copy YAML path`;
      cfgBarText.dataset.copyPath = fp.personal_rules_yaml;
    }
    const maxGb = activeStore.max_size_gb || stores_info.policy.max_size_gb || 15;
    const sizeGb = activeStore.size_gb ?? 0;
    const pct = Math.min(100, activeStore.usage_pct ?? 0);
    document.getElementById("activeStoreSize").textContent =
      activeStore.status === "error" ? "⚠ PST ERROR!" : `${sizeGb} / ${maxGb} GB`;

    const bar = document.getElementById("activeStoreBar");
    bar.style.width = `${activeStore.status === "error" ? 100 : pct}%`;
    bar.className = "mini-bar-fill" + (
      activeStore.status === "error" || activeStore.status === "over_limit"
        ? " err"
        : (activeStore.status === "warning_size" ? " warn" : "")
    );
  }

  function renderWarnings() {
    const banner = document.getElementById("warningBanner");
    const { status, stores_info } = state.full;

    if (status.connector === "outlook_com" && !status.connected) {
      banner.classList.remove("hidden");
      banner.innerHTML = `
        <span>⚠ Outlook Classic is not connected (${esc(status.error || "please open Outlook Classic first")}). Your real <code>data/</code> stays clean and untouched.</span>
        <div style="display:flex;gap:6px;flex-shrink:0;">
          <button class="btn btn-xs btn-primary" id="btnBannerRetryOutlook">↻ Retry Outlook</button>
          <button class="btn btn-xs btn-secondary" id="btnBannerGoDemo">Switch to Sandbox Demo</button>
        </div>
      `;
      document.getElementById("btnBannerRetryOutlook").onclick = () => loadAll(true);
      document.getElementById("btnBannerGoDemo").onclick = async () => {
        await api("/api/connector/switch", { method: "POST", body: JSON.stringify({ connector: "sandbox" }) });
        await loadAll(false);
        toast("Switched to isolated Sandbox Demo (data_sandbox/).", "info");
      };
      return;
    }

    const alerts = [...(state.full.warnings || [])];
    const stores = stores_info.stores || [];
    const active = stores.find((s) => s.is_active);
    if (active && active.status === "error") {
      alerts.unshift(`🚨 Active store '${active.name}' reported a read/write error! Click "Stores & Rescue" to rotate to a new PST.`);
    } else if (active && (active.status === "warning_size" || active.status === "over_limit")) {
      alerts.unshift(`⚠ Active store '${active.name}' is at ${active.size_gb} / ${active.max_size_gb} GB (${active.usage_pct}%). Consider rotating to '${stores_info.next_suggested.name}'.`);
    }
    if (stores_info.year_rollover_needed) {
      alerts.unshift(`📅 New year detected — consider rotating to '${stores_info.next_suggested.name}'.`);
    }

    if (!alerts.length) {
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");
    banner.innerHTML = `<span>${esc(alerts[0])}</span>
      <button class="btn btn-xs btn-secondary" id="btnBannerRotate">Open Store Manager</button>`;
    document.getElementById("btnBannerRotate").onclick = () => openStoreModal("store-overview");
  }

  // -------------------------------------------------------------------------
  // Column 1: Source Emails
  // -------------------------------------------------------------------------
  function renderMails(meta = null) {
    const list = document.getElementById("mailList");
    const badge = document.getElementById("mailStatsBadge");
    if (meta) {
      badge.textContent = `${meta.total} emails (${meta.unmatched_count} unmatched)`;
    }

    const selBar = document.getElementById("mailSelectionBar");
    if (state.selectedMailIds.size > 0) {
      selBar.classList.remove("hidden");
      document.getElementById("selectedMailCount").textContent =
        `${state.selectedMailIds.size} selected — drag onto a folder`;
    } else {
      selBar.classList.add("hidden");
    }

    if (!state.mails.length) {
      if (state.full && state.full.status.connector === "outlook_com" && !state.full.status.connected) {
        list.innerHTML = `
          <div class="empty-state">
            <div class="empty-icon">🔌</div>
            <p><strong>Outlook Classic not connected</strong></p>
            <p class="muted" style="font-size:12px;">Open Microsoft Outlook Classic, then click Retry below — or drop <code>.eml</code> / <code>.msg</code> files to build rules offline.</p>
            <button id="btnEmptyRetryOutlook" class="btn btn-sm btn-primary" style="margin-top:8px;">↻ Retry Outlook</button>
          </div>
        `;
        document.getElementById("btnEmptyRetryOutlook").onclick = () => loadAll(true);
        return;
      }
      list.innerHTML = `<div class="empty-state"><div class="empty-icon">📭</div><p>No emails match the current filter.</p></div>`;
      return;
    }

    list.innerHTML = "";
    for (const m of state.mails) {
      const card = document.createElement("div");
      const isSel = state.selectedMailIds.has(m.entry_id);
      const isViewing = state.viewingMailId === m.entry_id;
      card.className = `mail-card ${isSel ? "selected" : ""} ${isViewing ? "viewing" : ""}`;
      card.draggable = true;
      card.dataset.entryId = m.entry_id;

      const hit = m.match_preview && m.match_preview.matched ? m.match_preview.primary_hit : null;
      const matchBadge = hit
        ? `<span class="badge badge-ok" title="Matched rule: ${esc(hit.rule_label)}">→ ${esc(hit.target_folder_path)}</span>`
        : `<span class="badge badge-warn">Unmatched</span>`;

      const attCount = (m.attachments || []).length;
      const attachBadge = m.has_attachment
        ? `<span class="badge badge-muted" title="${esc(attCount ? m.attachments.join(", ") : "Has attachment(s)")}">📎${attCount ? ` ${attCount}` : ""}</span>`
        : "";

      card.innerHTML = `
        <div class="mail-card-top">
          <div class="mail-sender-wrap">
            <input type="checkbox" class="mail-check" ${isSel ? "checked" : ""} />
            <span class="mail-sender">${esc(m.sender_name || m.sender_email)}</span>
          </div>
          <span class="mail-time">${esc(m.received_at)}</span>
        </div>
        <div class="mail-email">${esc(m.sender_email)}</div>
        <div class="mail-subject">${esc(m.subject)}</div>
        <div class="mail-footer">
          ${matchBadge}
          ${attachBadge}
        </div>
      `;

      const chk = card.querySelector(".mail-check");
      chk.addEventListener("click", (e) => {
        e.stopPropagation();
        if (chk.checked) state.selectedMailIds.add(m.entry_id);
        else state.selectedMailIds.delete(m.entry_id);
        renderMails();
      });

      card.addEventListener("click", (e) => {
        if (e.ctrlKey || e.metaKey) {
          if (state.selectedMailIds.has(m.entry_id)) state.selectedMailIds.delete(m.entry_id);
          else state.selectedMailIds.add(m.entry_id);
          renderMails();
          return;
        }
        openEmailPreview(m);
      });

      card.addEventListener("dragstart", (e) => {
        const ids = state.selectedMailIds.has(m.entry_id)
          ? Array.from(state.selectedMailIds)
          : [m.entry_id];
        state.dragPayload = { type: "mails", mailIds: ids };
        e.dataTransfer.effectAllowed = "copy";
        e.dataTransfer.setData("text/plain", JSON.stringify(state.dragPayload));
        card.classList.add("dragging");
      });

      card.addEventListener("dragend", () => {
        card.classList.remove("dragging");
        state.dragPayload = null;
        clearAllDropHighlights();
      });

      list.appendChild(card);
    }
  }

  // -------------------------------------------------------------------------
  // Column 2: Tree-as-Rule (Zero-Jump Hover + Fast Inline Add / Rename)
  // -------------------------------------------------------------------------
  function clearAllDropHighlights() {
    document.querySelectorAll(".drop-target").forEach((el) => el.classList.remove("drop-target"));
  }

  function startInlineRename(path) {
    state.addingSubfolderUnder = null;
    state.renamingFolderPath = path;
    state.selectedFolderPath = path;
    renderTree();
  }

  function startInlineAddSubfolder(parentPath) {
    state.renamingFolderPath = null;
    state.addingSubfolderUnder = parentPath;
    state.selectedFolderPath = parentPath;
    expandAncestors(parentPath);
    renderTree();
  }

  function buildInlineAddRow(parentPath) {
    const row = document.createElement("div");
    row.className = "inline-add-row";
    row.innerHTML = `
      <span>📁</span>
      <input type="text" placeholder="Subfolder name (or a/b) · Enter to add, Esc to close" />
      <button type="button" class="icon-btn" title="Add (Enter)">✓</button>
      <button type="button" class="icon-btn danger" title="Cancel (Esc)">✕</button>
    `;
    const inp = row.querySelector("input");
    const btnOk = row.querySelectorAll("button")[0];
    const btnCancel = row.querySelectorAll("button")[1];

    const cancel = () => {
      state.addingSubfolderUnder = null;
      renderTree();
    };

    const submit = async () => {
      const val = inp.value.trim();
      if (!val) {
        cancel();
        return;
      }
      try {
        const res = await api("/api/tree/folder", {
          method: "POST",
          body: JSON.stringify({ parent_path: parentPath, name: val }),
        });
        expandAncestors(res.folder_path || parentPath);
        state.selectedFolderPath = res.folder_path || parentPath;
        // Keep inline add open under the same parent for rapid-fire folder creation!
        state.addingSubfolderUnder = parentPath;
        await loadAll(true);
        toast(`Created folder '${res.folder_path || val}'`, "success");
      } catch (err) {
        toast(err.message, "error");
        inp.focus();
      }
    };

    btnOk.addEventListener("mousedown", (e) => e.preventDefault());
    btnCancel.addEventListener("mousedown", (e) => e.preventDefault());
    btnOk.onclick = submit;
    btnCancel.onclick = cancel;
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        submit();
      } else if (e.key === "Escape") {
        e.preventDefault();
        cancel();
      }
    });

    setTimeout(() => { inp.focus(); }, 0);
    return row;
  }

  function renderTree() {
    const container = document.getElementById("folderTree");
    const tree = state.full.effective_doc.tree || [];
    const dryRun = state.full.dry_run;
    const conflicts = state.full.conflicts || [];

    const errWarnConflicts = conflicts.filter((c) => c.severity === "error" || c.severity === "warning");
    const cPill = document.getElementById("btnConflictPill");
    cPill.textContent = `${errWarnConflicts.length} ${errWarnConflicts.length === 1 ? "conflict" : "conflicts"}`;
    cPill.className = "badge " + (errWarnConflicts.length > 0 ? "badge-err" : "badge-ok");

    const conflictFolders = new Set();
    for (const c of errWarnConflicts) {
      for (const fp of c.folder_paths || []) conflictFolders.add(fp.toLowerCase());
    }

    if (!tree.length) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">🌳</div>
          <p><strong>Clean Workspace — No Folders Yet</strong></p>
          <p class="muted" style="font-size:12px;">Type a folder or nested path above (e.g. <code>team 1/part 1</code>) + <strong>Enter</strong>, or start from your existing Outlook setup:</p>
          <div style="display:flex;flex-direction:column;gap:8px;max-width:280px;margin:14px auto 0;">
            <button id="btnEmptyScanPst" class="btn btn-sm btn-primary" style="justify-content:center;">📁 Scan Folders from Existing PST</button>
            <button id="btnEmptyRescueRules" class="btn btn-sm btn-secondary" style="justify-content:center;">🛠 Rescue Existing Outlook Rules</button>
            <button id="btnEmptyImportYaml" class="btn btn-sm btn-secondary" style="justify-content:center;">📥 Import Shared YAML File</button>
          </div>
        </div>
      `;
      document.getElementById("btnEmptyScanPst").onclick = () => openStoreModal("store-rescue");
      document.getElementById("btnEmptyRescueRules").onclick = () => openStoreModal("store-rescue");
      document.getElementById("btnEmptyImportYaml").onclick = () => openYamlModal("yaml-import");
      return;
    }

    container.innerHTML = "";
    for (const node of tree) {
      container.appendChild(buildTreeNodeEl(node, "", dryRun.folder_counts || {}, conflictFolders));
    }
  }

  function buildTreeNodeEl(node, prefix, folderCounts, conflictFolders) {
    const path = prefix ? `${prefix}/${node.name}` : node.name;
    const targetPath = node.remapped_folder || path;
    const hasKids = (node.children && node.children.length > 0) || (node.rules && node.rules.length > 0);
    const isAddingHere = state.addingSubfolderUnder && state.addingSubfolderUnder.toLowerCase() === path.toLowerCase();
    const isRenaming = state.renamingFolderPath && state.renamingFolderPath.toLowerCase() === path.toLowerCase();
    const collapsed = state.collapsedFolders.has(path) && !isAddingHere;
    const isSelected = state.selectedFolderPath && state.selectedFolderPath.toLowerCase() === path.toLowerCase();
    const matchedCount = folderCounts[targetPath] || 0;
    const hasConflict = conflictFolders.has(path.toLowerCase());

    const wrap = document.createElement("div");
    wrap.className = "tree-node-wrap";

    const row = document.createElement("div");
    row.className = `tree-folder-row ${isSelected ? "selected" : ""} ${node.enabled ? "" : "disabled"} ${isRenaming ? "is-editing" : ""}`;
    row.draggable = !isRenaming;
    row.dataset.folderPath = path;

    const layerBadge = node.source_layer === "team"
      ? `<span class="badge badge-team">Team</span>`
      : (node.source_layer === "team_override" ? `<span class="badge badge-team">Team*</span>` : "");

    if (isRenaming) {
      row.innerHTML = `
        <div class="tree-folder-left">
          <span class="chevron">${hasKids ? (collapsed ? "▸" : "▾") : "·"}</span>
          <span>📁</span>
          <div class="inline-rename-wrap">
            <input type="text" class="inline-rename-input" value="${esc(node.name)}" />
            <button type="button" class="icon-btn" data-ren-ok title="Save (Enter)">✓</button>
            <button type="button" class="icon-btn danger" data-ren-cancel title="Cancel (Esc)">✕</button>
          </div>
        </div>
      `;

      const inp = row.querySelector(".inline-rename-input");
      const btnOk = row.querySelector("[data-ren-ok]");
      const btnCancel = row.querySelector("[data-ren-cancel]");
      let finished = false;

      const cancelRename = () => {
        if (finished) return;
        finished = true;
        state.renamingFolderPath = null;
        renderTree();
      };

      const commitRename = async () => {
        if (finished) return;
        finished = true;
        const next = inp.value.trim();
        state.renamingFolderPath = null;
        if (!next || next === node.name) {
          renderTree();
          return;
        }
        const parts = path.split("/");
        parts[parts.length - 1] = next;
        const nextPath = parts.join("/");
        await mutateAndReload(() => api("/api/tree/folder", {
          method: "PATCH",
          body: JSON.stringify({ folder_path: path, new_name: next }),
        }), `Renamed to '${next}'`, nextPath);
      };

      btnOk.addEventListener("mousedown", (e) => e.preventDefault());
      btnCancel.addEventListener("mousedown", (e) => e.preventDefault());
      btnOk.onclick = (e) => { e.stopPropagation(); commitRename(); };
      btnCancel.onclick = (e) => { e.stopPropagation(); cancelRename(); };
      inp.addEventListener("click", (e) => e.stopPropagation());
      inp.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); commitRename(); }
        else if (e.key === "Escape") { e.preventDefault(); cancelRename(); }
      });
      inp.addEventListener("blur", () => { commitRename(); });

      setTimeout(() => { inp.focus(); inp.select(); }, 0);
    } else {
      row.innerHTML = `
        <div class="tree-folder-left">
          <span class="chevron">${hasKids ? (collapsed ? "▸" : "▾") : "·"}</span>
          <span>${node.enabled ? "📁" : "🚫"}</span>
          <span class="folder-name" title="${esc(path)} (Double-click or F2 to rename)">${esc(node.name)}</span>
          ${layerBadge}
          ${hasConflict ? `<span class="badge badge-err" title="Rule conflict detected">!</span>` : ""}
        </div>
        <div class="tree-folder-right">
          ${node.rules.length ? `<span class="badge badge-muted" title="${node.rules.length} match condition(s) (OR) in this folder rule">${node.rules.length}</span>` : ""}
          ${matchedCount ? `<span class="badge badge-primary" title="${matchedCount} matched inbox email(s)">${matchedCount}</span>` : ""}
        </div>
        <div class="folder-hover-btns">
          <button class="icon-btn" data-act="add-sub" title="Add subfolder (+)">+</button>
          <button class="icon-btn" data-act="rename" title="Rename folder (F2 or double-click)">✎</button>
          <button class="icon-btn" data-act="export" title="Export branch as YAML">📤</button>
          <button class="icon-btn danger" data-act="delete" title="Delete folder">🗑</button>
        </div>
      `;

      row.querySelector(".chevron").addEventListener("click", (e) => {
        e.stopPropagation();
        if (!hasKids) return;
        if (state.collapsedFolders.has(path)) state.collapsedFolders.delete(path);
        else state.collapsedFolders.add(path);
        renderTree();
      });

      row.querySelector(".folder-name").addEventListener("dblclick", (e) => {
        e.stopPropagation();
        startInlineRename(path);
      });

      row.addEventListener("click", () => {
        state.selectedFolderPath = path;
        switchRightTab("inspector");
        renderTree();
        renderInspector();
      });

      row.querySelectorAll(".icon-btn").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const act = btn.dataset.act;
          if (act === "add-sub") {
            startInlineAddSubfolder(path);
          } else if (act === "rename") {
            startInlineRename(path);
          } else if (act === "delete") {
            if (confirm(`Delete folder '${path}' and all rules inside it?`)) {
              await mutateAndReload(() => api("/api/tree/folder", {
                method: "DELETE",
                body: JSON.stringify({ folder_path: path }),
              }), `Deleted '${path}'`);
            }
          } else if (act === "export") {
            openYamlModal("yaml-export", path);
          }
        });
      });

      // Drag folder itself to reorganize tree
      row.addEventListener("dragstart", (e) => {
        state.dragPayload = { type: "folder", folderPath: path };
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", JSON.stringify(state.dragPayload));
      });

      row.addEventListener("dragend", () => {
        state.dragPayload = null;
        clearAllDropHighlights();
      });
    }

    // Folder accepts: (1) Mails from Col 1, (2) Rule chips, (3) Folders, (4) External .eml/.msg/.yaml files
    row.addEventListener("dragover", (e) => {
      e.preventDefault();
      row.classList.add("drop-target");
    });
    row.addEventListener("dragleave", () => row.classList.remove("drop-target"));
    row.addEventListener("drop", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      row.classList.remove("drop-target");

      if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        const files = Array.from(e.dataTransfer.files);
        const yamlFile = files.find((f) => /\.ya?ml$/i.test(f.name));
        if (yamlFile) {
          const text = await yamlFile.text();
          openYamlModal("yaml-import", path, text);
          return;
        }
        await handleDroppedMailFiles(files, path);
        return;
      }

      let payload = state.dragPayload;
      if (!payload) {
        try { payload = JSON.parse(e.dataTransfer.getData("text/plain")); } catch { return; }
      }
      if (!payload) return;

      if (payload.type === "mails") {
        await openDropRuleBuilder(payload.mailIds, path);
      } else if (payload.type === "rule") {
        if (payload.sourcePath.toLowerCase() === path.toLowerCase()) return;
        await openMoveRuleModal(payload.sourcePath, payload.ruleId, path);
      } else if (payload.type === "folder") {
        if (payload.folderPath.toLowerCase() === path.toLowerCase()) return;
        await mutateAndReload(() => api("/api/tree/folder/move", {
          method: "POST",
          body: JSON.stringify({ source_path: payload.folderPath, target_parent_path: path }),
        }), `Moved folder into '${path}'`);
      }
    });

    wrap.appendChild(row);

    // Inline _rule items (mirrors `part 1 - rule > nguoi_1, nguoi_2`)
    if (!collapsed && node.rules && node.rules.length > 0) {
      const rList = document.createElement("div");
      rList.className = "tree-rule-list";
      for (const r of node.rules) {
        const chip = document.createElement("div");
        chip.className = `tree-rule-chip ${r.source_layer !== "personal" ? "team-rule" : ""}`;
        chip.draggable = true;
        const lbl = ruleChipLabel(r);
        chip.innerHTML = `
          <span class="tree-rule-chip-label" title="${esc(lbl)} — Drag to move to another folder">
            <span>🔎</span>
            <span>${esc(lbl)}</span>
          </span>
          <button class="icon-btn danger" title="Remove this rule">×</button>
        `;
        chip.addEventListener("dragstart", (e) => {
          e.stopPropagation();
          state.dragPayload = { type: "rule", sourcePath: path, ruleId: r.id };
          e.dataTransfer.effectAllowed = "move";
          e.dataTransfer.setData("text/plain", JSON.stringify(state.dragPayload));
        });
        chip.addEventListener("dragend", () => {
          state.dragPayload = null;
          clearAllDropHighlights();
        });
        chip.querySelector("button").addEventListener("click", async (e) => {
          e.stopPropagation();
          await mutateAndReload(() => api("/api/tree/rule", {
            method: "DELETE",
            body: JSON.stringify({ folder_path: path, rule_id: r.id }),
          }), `Removed '${lbl}' from '${path}'`, path);
        });
        rList.appendChild(chip);
      }
      wrap.appendChild(rList);
    }

    // Subfolders + inline add subfolder row
    if (!collapsed && ((node.children && node.children.length > 0) || isAddingHere)) {
      const kidsWrap = document.createElement("div");
      kidsWrap.className = "tree-children";
      for (const child of node.children || []) {
        kidsWrap.appendChild(buildTreeNodeEl(child, path, folderCounts, conflictFolders));
      }
      if (isAddingHere) {
        kidsWrap.appendChild(buildInlineAddRow(path));
      }
      wrap.appendChild(kidsWrap);
    }

    return wrap;
  }

  // -------------------------------------------------------------------------
  // Column 3: Inspector, Dry-Run, History
  // -------------------------------------------------------------------------
  function renderInspector() {
    const emptyEl = document.getElementById("inspectorEmpty");
    const bodyEl = document.getElementById("inspectorBody");
    const path = state.selectedFolderPath;
    const node = path ? findTreeNode(state.full.effective_doc.tree, path) : null;

    if (!node) {
      emptyEl.classList.remove("hidden");
      bodyEl.classList.add("hidden");
      return;
    }
    emptyEl.classList.add("hidden");
    bodyEl.classList.remove("hidden");

    const activeStore = state.full.stores_info.policy.active_store?.name || "ActiveStore";
    const activeStoreFile = state.full.file_paths?.active_store_file_path || "";
    const resolvedDest = `${activeStore} \\ ${(node.remapped_folder || path).replace(/\//g, " \\ ")}`;
    const compatMap = new Map((state.full.native_compat || []).map((c) => [`${c.folder_path}::${c.rule_id}`, c]));
    const folderPlan = (state.full.native_plan && state.full.native_plan.per_folder)
      ? state.full.native_plan.per_folder[path]
      : null;
    let compileSummaryText = "1 Folder Rule (matches ANY condition below)";
    if (folderPlan && node.rules.length > 0) {
      const parts = [];
      if (folderPlan.native_rule_count > 0) {
        parts.push(
          `${folderPlan.native_rule_count} Native Outlook Rule${folderPlan.native_rule_count > 1 ? "s" : ""}`
          + (folderPlan.consolidated_conditions > folderPlan.native_rule_count
            ? ` (${folderPlan.consolidated_conditions} merged)`
            : "")
        );
      }
      if (folderPlan.runner_only_count > 0) {
        parts.push(`${folderPlan.runner_only_count} Local Runner`);
      }
      compileSummaryText = `1 Folder Rule (OR) · Compiles to: ${parts.join(" + ")}`;
    }
    const matchedItems = (state.full.dry_run.items || []).filter(
      (it) => it.matched && it.primary_hit && it.primary_hit.folder_path.toLowerCase() === path.toLowerCase()
    );

    const rulesHtml = node.rules.length
      ? node.rules.map((r) => {
          const c = compatMap.get(`${path}::${r.id}`);
          const compatBadge = c && c.compatible
            ? `<span class="badge badge-ok" title="${esc(c.reason)}">Native OK</span>`
            : `<span class="badge badge-muted" title="${esc(c ? c.reason : "")}">Runner</span>`;
          return `
            <div class="rule-detail-item">
              <div style="min-width:0;">
                <div style="font-weight:700;word-break:break-word;">🔎 ${esc(ruleChipLabel(r))}</div>
                <div style="margin-top:3px;display:flex;gap:5px;flex-wrap:wrap;">
                  ${compatBadge}
                  ${r.source_layer !== "personal" ? `<span class="badge badge-team">${esc(r.source_layer)}</span>` : ""}
                </div>
              </div>
              <div style="display:flex;gap:5px;flex-shrink:0;">
                <button class="btn btn-xs btn-secondary" data-move-rule="${esc(r.id)}" title="Move to another folder (with optional historical mail migration)">⇄ Move</button>
                <button class="btn btn-xs btn-secondary" data-del-rule="${esc(r.id)}">Remove</button>
              </div>
            </div>
          `;
        }).join("")
      : `<div class="muted" style="font-size:12px;">No <code>_rule</code> items yet. Drag an email onto this folder or add one below.</div>`;

    const previewHtml = matchedItems.length
      ? matchedItems.slice(0, 8).map((it) => `
          <div style="padding:6px 0;border-bottom:1px solid var(--border);font-size:12px;">
            <div style="font-weight:600;">${esc(it.subject)}</div>
            <div class="muted">${esc(it.sender_email)} · matched <code>${esc(it.primary_hit.rule_label)}</code></div>
          </div>
        `).join("")
      : `<div class="muted" style="font-size:12px;">No inbox emails currently match this folder.</div>`;

    bodyEl.innerHTML = `
      <div class="card">
        <div class="card-title">
          <span>📁 ${esc(path)}</span>
          <div style="display:flex;gap:5px;">
            <button id="btnInspectorAddSub" class="btn btn-xs btn-secondary">+ Subfolder</button>
            <button id="btnInspectorRename" class="btn btn-xs btn-secondary">✎ Rename</button>
            <button id="btnExportThisBranch" class="btn btn-xs btn-secondary">📤 Share</button>
          </div>
        </div>
        <div style="font-size:12px;color:var(--text-muted);margin-bottom:4px;">
          Target PST Folder: <code>${esc(resolvedDest)}</code>
        </div>
        ${activeStoreFile ? `<div style="font-size:11px;color:var(--text-muted);margin-bottom:8px;word-break:break-all;">PST File: <code>${esc(activeStoreFile)}</code></div>` : `<div style="margin-bottom:8px;"></div>`}
        <div class="form-row-2">
          <label class="checkbox-row">
            <input id="chkNodeEnabled" type="checkbox" ${node.enabled ? "checked" : ""} />
            Enable rules on this folder
          </label>
          <label class="checkbox-row">
            <input id="chkInheritParent" type="checkbox" ${node.inherit_parent ? "checked" : ""} />
            Inherit parent <code>_rule</code>
          </label>
        </div>
        <div class="form-row-2" style="margin-top:8px;">
          <label style="font-size:12px;font-weight:600;">Priority (<code>_priority</code>, lower runs first)
            <input id="inpNodePriority" type="number" placeholder="Default (deepest-first)" value="${node.priority ?? ""}" style="margin-top:3px;width:100%;padding:5px 8px;border:1px solid var(--border-strong);border-radius:6px;" />
          </label>
          <label style="font-size:12px;font-weight:600;">Outlook Category (optional)
            <input id="inpNodeCategory" type="text" placeholder="e.g. Red Category" value="${esc(node.actions.category || "")}" style="margin-top:3px;width:100%;padding:5px 8px;border:1px solid var(--border-strong);border-radius:6px;" />
          </label>
        </div>
        <div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:9px;">
          <label class="checkbox-row"><input id="chkActMarkRead" type="checkbox" ${node.actions.mark_read ? "checked" : ""} /> Mark as read</label>
          <label class="checkbox-row"><input id="chkActFlag" type="checkbox" ${node.actions.flag ? "checked" : ""} /> Flag</label>
          <label class="checkbox-row"><input id="chkActCopy" type="checkbox" ${node.actions.copy_instead ? "checked" : ""} /> Copy only</label>
        </div>
        <div style="margin-top:10px;text-align:right;">
          <button id="btnSaveFolderProps" class="btn btn-sm btn-primary">Save Settings</button>
        </div>
      </div>

      <div class="card">
        <div class="card-title">
          <span>Match Conditions (OR): ${node.rules.length}</span>
          <button id="btnOpenAdvRule" class="btn btn-xs btn-secondary">+ Advanced Condition</button>
        </div>
        <div class="muted" style="font-size:11.5px;margin-top:-4px;margin-bottom:9px;">
          ${esc(compileSummaryText)}
        </div>
        <div class="quick-add-row" style="margin-bottom:10px;">
          <input id="inpQuickRule" type="text" placeholder="Type email, @domain, or $variable and press Enter..." />
          <button id="btnQuickAddRule" class="btn btn-sm btn-primary">Add</button>
        </div>
        ${rulesHtml}
      </div>

      <div class="card">
        <div class="card-title">
          <span>Matched Emails Preview</span>
          <span class="badge badge-primary">${matchedItems.length}</span>
        </div>
        ${previewHtml}
      </div>
    `;

    document.getElementById("btnInspectorAddSub").onclick = () => startInlineAddSubfolder(path);
    document.getElementById("btnInspectorRename").onclick = () => startInlineRename(path);
    document.getElementById("btnExportThisBranch").onclick = () => openYamlModal("yaml-export", path);
    document.getElementById("btnOpenAdvRule").onclick = () => openAdvancedRuleModal(path);

    const doQuickAdd = async () => {
      const val = document.getElementById("inpQuickRule").value.trim();
      if (!val) return;
      await mutateAndReload(() => api("/api/tree/rule", {
        method: "POST",
        body: JSON.stringify({ folder_path: path, rules: [val] }),
      }), `Added '${val}' to '${path}'`, path);
    };
    document.getElementById("btnQuickAddRule").onclick = doQuickAdd;
    document.getElementById("inpQuickRule").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doQuickAdd();
    });

    document.getElementById("btnSaveFolderProps").onclick = async () => {
      const pVal = document.getElementById("inpNodePriority").value.trim();
      const catVal = document.getElementById("inpNodeCategory").value.trim();
      await mutateAndReload(() => api("/api/tree/folder", {
        method: "PATCH",
        body: JSON.stringify({
          folder_path: path,
          enabled: document.getElementById("chkNodeEnabled").checked,
          inherit_parent: document.getElementById("chkInheritParent").checked,
          priority: pVal === "" ? null : parseInt(pVal, 10),
          clear_priority: pVal === "",
          actions: {
            move_to_folder: true,
            copy_instead: document.getElementById("chkActCopy").checked,
            mark_read: document.getElementById("chkActMarkRead").checked,
            flag: document.getElementById("chkActFlag").checked,
            category: catVal || null,
            stop_processing: true,
          },
        }),
      }), `Saved folder settings for '${path}'`, path);
    };

    bodyEl.querySelectorAll("[data-move-rule]").forEach((btn) => {
      btn.onclick = () => openMoveRuleModal(path, btn.dataset.moveRule, "");
    });

    bodyEl.querySelectorAll("[data-del-rule]").forEach((btn) => {
      btn.onclick = async () => {
        await mutateAndReload(() => api("/api/tree/rule", {
          method: "DELETE",
          body: JSON.stringify({ folder_path: path, rule_id: btn.dataset.delRule }),
        }), "Removed rule", path);
      };
    });
  }

  function renderDryRunTab() {
    const el = document.getElementById("dryRunContainer");
    const dr = state.full.dry_run;
    const conflicts = state.full.conflicts || [];
    document.getElementById("tabDryRunCount").textContent = dr.matched_count;

    const conflictsHtml = conflicts.length
      ? conflicts.map((c) => `<div class="conflict-item ${esc(c.severity)}"><strong>${esc(c.kind)}:</strong> ${esc(c.message)}</div>`).join("")
      : `<div class="badge badge-ok">✓ No duplicate or shadowed rules detected</div>`;

    const rowsHtml = (dr.items || []).map((it) => {
      const dest = it.matched
        ? `<strong>${esc(it.primary_hit.target_folder_path)}</strong><br/><span class="muted">${esc(it.primary_hit.rule_label)}</span>`
        : `<span class="muted">— Keep in Inbox</span>`;
      return `
        <tr>
          <td><strong>${esc(it.subject)}</strong><br/><span class="muted">${esc(it.sender_email)}</span></td>
          <td>${dest}</td>
        </tr>
      `;
    }).join("");

    el.innerHTML = `
      <div class="stats-grid">
        <div class="stat-box"><div class="stat-num">${dr.total_mails}</div><div class="stat-lbl">Scanned</div></div>
        <div class="stat-box"><div class="stat-num" style="color:var(--success)">${dr.matched_count}</div><div class="stat-lbl">Matched</div></div>
        <div class="stat-box"><div class="stat-num" style="color:var(--warning)">${dr.unmatched_count}</div><div class="stat-lbl">Unmatched</div></div>
        <div class="stat-box"><div class="stat-num" style="color:var(--primary)">${dr.competing_count}</div><div class="stat-lbl">Multi-Match</div></div>
      </div>

      <div class="card">
        <div class="card-title"><span>Conflicts &amp; Warnings</span></div>
        ${conflictsHtml}
      </div>

      <div class="card">
        <div class="card-title">
          <span>Dry-Run Details (Target Store: ${esc(dr.active_store)})</span>
          <button id="btnRunFromDryTab" class="btn btn-xs btn-primary">▶ Execute (${dr.matched_count})</button>
        </div>
        <table class="data-table">
          <thead><tr><th>Email</th><th>Destination</th></tr></thead>
          <tbody>${rowsHtml || `<tr><td colspan="2" class="muted">No emails found.</td></tr>`}</tbody>
        </table>
      </div>
    `;
    document.getElementById("btnRunFromDryTab").onclick = executeRulesNow;
  }

  function renderHistoryTab() {
    const el = document.getElementById("historyContainer");
    const runs = state.full.recent_runs || [];
    if (!runs.length) {
      el.innerHTML = `<div class="empty-state"><div class="empty-icon">📜</div><p>No execution history yet. Click <strong>▶ Run Rules</strong> or migrate historical mail to record an undoable run here.</p></div>`;
      return;
    }

    el.innerHTML = runs.map((r) => `
      <div class="card">
        <div class="card-title">
          <span>${esc(r.timestamp)}</span>
          <span class="badge ${r.status === "undone" ? "badge-muted" : "badge-ok"}">${esc(r.status)}</span>
        </div>
        <div style="font-size:12px;margin-bottom:4px;">
          <strong>${esc(r.source_folder)}</strong>
        </div>
        <div style="font-size:12px;margin-bottom:8px;">
          Moved <strong>${r.total_moved}</strong> / ${r.total_scanned} email(s) → Store <code>${esc(r.active_store)}</code>
        </div>
        ${r.status !== "undone" && r.total_moved > 0
          ? `<button class="btn btn-sm btn-secondary" data-undo-run="${esc(r.run_id)}">↩ Undo This Run</button>`
          : `<span class="muted" style="font-size:11.5px;">${r.undone_at ? `Undone at ${esc(r.undone_at)}` : "Nothing to undo"}</span>`
        }
      </div>
    `).join("");

    el.querySelectorAll("[data-undo-run]").forEach((btn) => {
      btn.onclick = () => undoRun(btn.dataset.undoRun);
    });
  }

  // -------------------------------------------------------------------------
  // Column 3: Email Reader (Click any mail in Col 1 to view full body/attachments)
  // -------------------------------------------------------------------------
  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (!n) return "";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  async function openEmailPreview(mailSummary) {
    state.viewingMailId = mailSummary.entry_id;
    renderMails();
    switchRightTab("email");

    const box = document.getElementById("emailReaderContainer");
    box.innerHTML = `<div class="empty-state"><div class="empty-icon">⏳</div><p>Loading email content...</p></div>`;

    try {
      const detail = await api("/api/mails/detail", {
        method: "POST",
        body: JSON.stringify({ entry_id: mailSummary.entry_id, store_id: mailSummary.store_id || "" }),
      });
      // Ignore stale response if user clicked another email faster
      if (state.viewingMailId !== mailSummary.entry_id) return;
      state.viewingMailDetail = { detail, summary: mailSummary };
      renderEmailReader();
    } catch (err) {
      box.innerHTML = `<div class="conflict-item error">Could not load email content: ${esc(err.message)}</div>`;
    }
  }

  function renderEmailReader() {
    const box = document.getElementById("emailReaderContainer");
    const cur = state.viewingMailDetail;
    if (!cur) return;
    const { detail, summary } = cur;
    const hit = summary?.match_preview?.matched ? summary.match_preview.primary_hit : null;
    const hasHtml = Boolean(detail.body_html && detail.body_html.trim());
    const useHtml = state.emailViewMode === "html" && hasHtml;
    const selectedFolder = state.selectedFolderPath;

    const attHtml = (detail.attachments && detail.attachments.length)
      ? `<div class="email-att-bar">
          ${detail.attachments.map((a) =>
            `<span class="badge badge-muted">📎 ${esc(a.name)}${a.size_bytes ? ` (${formatBytes(a.size_bytes)})` : ""}</span>`
          ).join("")}
        </div>`
      : "";

    box.innerHTML = `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;flex-wrap:wrap;">
          <div style="font-weight:700;font-size:14.5px;line-height:1.35;flex:1;">${esc(detail.subject)}</div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <button id="btnOpenMailInOutlook" class="btn btn-xs btn-secondary" title="Open this email window in Outlook Classic">↗ Open in Outlook</button>
            ${selectedFolder ? `<button id="btnAssignPreviewMail" class="btn btn-xs btn-primary" title="Create rule putting this email into '${esc(selectedFolder)}'">+ Rule → ${esc(selectedFolder)}</button>` : ""}
          </div>
        </div>

        <div class="email-meta-grid">
          <div class="email-meta-lbl">From</div>
          <div><strong>${esc(detail.sender_name || detail.sender_email)}</strong> ${detail.sender_email ? `<span class="muted">&lt;${esc(detail.sender_email)}&gt;</span>` : ""}</div>
          <div class="email-meta-lbl">To</div>
          <div class="muted" style="word-break:break-word;">${esc((detail.to || []).join("; ") || "—")}</div>
          ${detail.cc && detail.cc.length ? `<div class="email-meta-lbl">CC</div><div class="muted" style="word-break:break-word;">${esc(detail.cc.join("; "))}</div>` : ""}
          <div class="email-meta-lbl">Date</div>
          <div class="muted">${esc(detail.received_at || "—")}</div>
          <div class="email-meta-lbl">Status</div>
          <div>
            ${hit
              ? `<button id="btnJumpMatchedFolder" class="badge badge-ok" style="cursor:pointer;">→ ${esc(hit.target_folder_path)} (${esc(hit.rule_label)})</button>`
              : `<span class="badge badge-warn">Unmatched — drag onto a folder to create a rule</span>`}
          </div>
        </div>
        ${attHtml}
      </div>

      <div class="card">
        <div class="card-title">
          <span>Message Body</span>
          <div style="display:flex;gap:4px;">
            ${hasHtml ? `<button id="btnModeHtml" class="btn btn-xs ${useHtml ? "btn-primary" : "btn-secondary"}">HTML</button>` : ""}
            <button id="btnModeText" class="btn btn-xs ${!useHtml ? "btn-primary" : "btn-secondary"}">Plain Text</button>
          </div>
        </div>
        <div id="emailBodySlot"></div>
      </div>
    `;

    const slot = document.getElementById("emailBodySlot");
    if (useHtml) {
      const iframe = document.createElement("iframe");
      iframe.className = "email-html-frame";
      iframe.setAttribute("sandbox", "");
      iframe.setAttribute("referrerpolicy", "no-referrer");
      // Block remote content: tracking pixels would tell the sender the mail was opened
      iframe.srcdoc = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:">${detail.body_html}`;
      slot.appendChild(iframe);
    } else {
      const pre = document.createElement("pre");
      pre.className = "email-plain-body";
      pre.textContent = detail.body_text || "(Empty message body)";
      slot.appendChild(pre);
    }

    document.getElementById("btnOpenMailInOutlook").onclick = async () => {
      try {
        await api("/api/mails/open", {
          method: "POST",
          body: JSON.stringify({ entry_id: detail.entry_id, store_id: detail.store_id || "" }),
        });
        toast("Opened email in Outlook Classic.", "info");
      } catch (err) {
        toast(`Could not open in Outlook: ${err.message}`, "error");
      }
    };

    const btnAssign = document.getElementById("btnAssignPreviewMail");
    if (btnAssign && selectedFolder) {
      btnAssign.onclick = () => openDropRuleBuilder([detail.entry_id], selectedFolder);
    }
    const btnJump = document.getElementById("btnJumpMatchedFolder");
    if (btnJump && hit) {
      btnJump.onclick = () => {
        state.selectedFolderPath = hit.folder_path;
        expandAncestors(hit.folder_path);
        switchRightTab("inspector");
        renderTree();
        renderInspector();
      };
    }
    const btnHtml = document.getElementById("btnModeHtml");
    if (btnHtml) {
      btnHtml.onclick = () => { state.emailViewMode = "html"; renderEmailReader(); };
    }
    document.getElementById("btnModeText").onclick = () => {
      state.emailViewMode = "text";
      renderEmailReader();
    };
  }

  // -------------------------------------------------------------------------
  // Drag-and-Drop Rule Inference Modal
  // -------------------------------------------------------------------------
  async function openDropRuleBuilder(mailIds, targetFolderPath, inlineMails = []) {
    try {
      const res = await api("/api/infer", {
        method: "POST",
        body: JSON.stringify({
          mail_ids: mailIds,
          inline_mails: inlineMails,
          target_folder_path: targetFolderPath,
        }),
      });
      const options = res.options || [];
      if (!options.length) {
        toast("Could not extract rule conditions from this email.", "warning");
        return;
      }

      const byId = new Map(state.mails.map((m) => [m.entry_id, m]));
      const dropped = [...inlineMails, ...mailIds.map((id) => byId.get(id)).filter(Boolean)];
      const defaultOpt = options.find((o) => o.recommended) || options[0];

      state.pendingDrop = {
        targetFolderPath,
        mails: dropped,
        options,
        selectedKey: defaultOpt.key,
      };

      document.getElementById("dropModalSubtitle").textContent =
        `Dropped ${dropped.length} email(s) onto '${targetFolderPath}'`;

      document.getElementById("dropMailPreview").innerHTML = dropped.slice(0, 4).map((m) =>
        `<div>✉ <strong>${esc(m.subject)}</strong> <span class="muted">(${esc(m.sender_email)})</span></div>`
      ).join("") + (dropped.length > 4 ? `<div class="muted">...and ${dropped.length - 4} more</div>` : "");

      renderDropOptions();
      openModal("dropRuleModal");
    } catch (err) {
      toast(`Rule inference failed: ${err.message}`, "error");
    }
  }

  function renderDropOptions() {
    const list = document.getElementById("dropOptionsList");
    const pd = state.pendingDrop;
    list.innerHTML = "";
    for (const opt of pd.options) {
      const card = document.createElement("div");
      card.className = `option-card ${pd.selectedKey === opt.key ? "selected" : ""}`;
      card.innerHTML = `
        <input type="radio" name="dropOpt" ${pd.selectedKey === opt.key ? "checked" : ""} style="margin-top:3px;" />
        <div style="flex:1;">
          <div class="option-title">
            ${esc(opt.title)}
            ${opt.recommended ? `<span class="badge badge-primary">Recommended</span>` : ""}
            <span class="badge badge-muted">Matches ${opt.match_count} in Inbox</span>
          </div>
          <div class="option-sub">${esc(opt.subtitle)}</div>
          ${opt.warning ? `<div class="option-warn">⚠ ${esc(opt.warning)}</div>` : ""}
        </div>
      `;
      card.onclick = () => {
        pd.selectedKey = opt.key;
        renderDropOptions();
      };
      list.appendChild(card);
    }
  }

  async function confirmDropRule() {
    const pd = state.pendingDrop;
    if (!pd) return;
    const chosen = pd.options.find((o) => o.key === pd.selectedKey);
    if (!chosen) return;
    closeModal("dropRuleModal");
    state.selectedMailIds.clear();
    const targetPath = chosen.kind === "create_subfolder"
      ? `${pd.targetFolderPath}/${chosen.subfolder_name}`
      : pd.targetFolderPath;
    expandAncestors(targetPath);
    await mutateAndReload(() => api("/api/tree/rule", {
      method: "POST",
      body: JSON.stringify({
        folder_path: pd.targetFolderPath,
        rules: chosen.rules,
        create_subfolder: chosen.kind === "create_subfolder" ? chosen.subfolder_name : null,
      }),
    }), `Rule added to '${targetPath}'`, targetPath);
  }

  async function handleDroppedMailFiles(files, targetFolderPath = "") {
    const fd = new FormData();
    for (const f of files) fd.append("files", f);
    fd.append("target_folder_path", targetFolderPath);
    try {
      const res = await api("/api/mails/upload", { method: "POST", body: fd });
      if (res.errors && res.errors.length) {
        toast(res.errors.join("; "), "warning");
      }
      if (res.mails && res.mails.length) {
        await loadAll(true);
        if (targetFolderPath) {
          await openDropRuleBuilder([], targetFolderPath, res.mails);
        } else {
          toast(`Loaded ${res.mails.length} email file(s) into Source Emails.`, "success");
        }
      }
    } catch (err) {
      toast(`Failed to parse email file: ${err.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Execution & Undo
  // -------------------------------------------------------------------------
  async function executeRulesNow() {
    try {
      const preview = await api("/api/execute/dry-run", { method: "POST", body: JSON.stringify({}) });
      const dr = preview.dry_run;
      if (!dr.matched_count) {
        toast("No matching emails to move.", "info");
        return;
      }
      const folders = Object.entries(dr.folder_counts).slice(0, 10).map(([f, n]) => `  • ${f}: ${n}`).join("\n");
      const notes = (preview.warnings || []).map((x) => `\n⚠ ${x}`).join("");
      if (!confirm(
        `Run rules on ${dr.matched_count} of ${dr.total_mails} email(s) into '${dr.active_store}'?\n\n${folders}${notes}`
      )) return;
      const res = await api("/api/execute/run", { method: "POST", body: JSON.stringify({}) });
      const s = res.summary;
      await loadAll(true);
      if (s.total_moved > 0) {
        toast(
          `Routed ${s.total_moved} email(s) into store '${s.active_store}'.`,
          s.total_errors ? "warning" : "success",
          { label: "↩ Undo", onClick: () => undoRun(s.run_id) }
        );
      } else if (s.total_errors) {
        toast(`No email was moved: ${s.errors[0]}`, "error");
      } else {
        toast("Nothing new to move or copy.", "info");
      }
    } catch (err) {
      toast(`Execution failed: ${err.message}`, "error");
    }
  }

  async function undoRun(runId) {
    try {
      const res = await api(`/api/execute/undo/${encodeURIComponent(runId)}`, { method: "POST" });
      await loadAll(true);
      const failed = (res.failed || []).length;
      toast(
        `Undid ${res.restored} email(s).` + (failed ? ` ${failed} could not be undone: ${res.failed[0]}` : ""),
        failed ? "warning" : "success"
      );
    } catch (err) {
      toast(`Undo failed: ${err.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Store Lifecycle, Rotation & Rescue Modal
  // -------------------------------------------------------------------------
  function openStoreModal(initialSubtab = "store-overview") {
    renderStoreOverviewTab();
    renderStoreRescueTab();
    renderStoreNativeTab();
    switchModalSubtab("storeModal", initialSubtab);
    openModal("storeModal");
  }

  function renderStoreOverviewTab() {
    const el = document.getElementById("subtab-store-overview");
    const info = state.full.stores_info;
    const cfg = state.full.storage_config;
    const isSandbox = state.full.status.connector === "sandbox";
    const sources = state.full.source_folders || [];

    const storeCards = (info.stores || []).map((s) => {
      const barCls = s.status === "error" || s.status === "over_limit" ? "err" : (s.status === "warning_size" ? "warn" : "");
      return `
        <div class="store-card ${s.is_active ? "active" : ""} ${s.status === "error" ? "error" : ""}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div>
              <strong>${s.store_type === "pst" ? "📦" : "📬"} ${esc(s.name)}</strong>
              <span class="badge badge-muted">${esc(s.store_type.toUpperCase())}</span>
              ${s.is_active ? `<span class="badge badge-primary">Active</span>` : ""}
              ${s.status === "warning_size" ? `<span class="badge badge-warn">Near Limit (${s.usage_pct}%)</span>` : ""}
              ${s.status === "over_limit" ? `<span class="badge badge-err">Over Limit!</span>` : ""}
              ${s.status === "error" ? `<span class="badge badge-err">STORE ERROR</span>` : ""}
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              <span style="font-weight:700;font-size:12px;">${s.size_gb} / ${s.max_size_gb} GB</span>
              ${!s.is_active && s.store_type === "pst" && s.status !== "error"
                ? `<button class="btn btn-xs btn-secondary" data-set-active-store="${esc(s.name)}" data-set-active-path="${esc(s.file_path || "")}">Set Active</button>` : ""}
              ${isSandbox && s.store_type === "pst"
                ? `<button class="btn btn-xs btn-secondary" data-sim-err="${esc(s.name)}" data-sim-val="${s.status === "error" ? "0" : "1"}">${s.status === "error" ? "Clear Error" : "Simulate Error"}</button>` : ""}
            </div>
          </div>
          <div class="muted" style="font-size:11.5px;word-break:break-all;">${esc(s.file_path)}</div>
          <span class="mini-bar"><span class="mini-bar-fill ${barCls}" style="width:${Math.min(100, s.status === "error" ? 100 : s.usage_pct)}%"></span></span>
          ${s.error_message ? `<div style="color:var(--danger);font-size:12px;">⚠ ${esc(s.error_message)}<br/>Repair hint: <code>${esc(s.scanpst_hint || "")}</code></div>` : ""}
        </div>
      `;
    }).join("");

    const srcOptions = sources.map((sf) => {
      const curStore = (cfg.source_folders && cfg.source_folders[0]?.store) || "";
      return `<option value="${esc(sf.store)}||${esc(sf.path)}" ${sf.store === curStore ? "selected" : ""}>${esc(sf.label)}</option>`;
    }).join("");

    const diskPsts = info.disk_psts || [];
    const diskPstHtml = diskPsts.length
      ? diskPsts.map((p) => `
          <div class="rule-detail-item">
            <div style="min-width:0;">
              <strong>📦 ${esc(p.filename)}</strong>
              <span class="badge ${p.mounted ? "badge-ok" : "badge-warn"}">${p.mounted ? "Attached in Outlook" : "On Disk — Not Attached"}</span>
              <span class="badge badge-muted">${p.size_gb} GB</span>
              <div class="muted" style="font-size:11px;word-break:break-all;">${esc(p.file_path)}</div>
            </div>
            ${!p.mounted
              ? `<button class="btn btn-xs btn-primary" data-attach-disk-pst="${esc(p.file_path)}" data-attach-disk-name="${esc(p.name)}">📎 Attach to Outlook</button>`
              : `<span class="muted" style="font-size:11px;">Mounted</span>`}
          </div>
        `).join("")
      : `<div class="muted" style="font-size:12px;">No <code>.pst</code> files found yet in <code>${esc(info.policy.base_dir || "D:\\MailArchive")}</code>.</div>`;

    el.innerHTML = `
      <div class="card">
        <div class="card-title">
          <span>Mounted Outlook Stores (${(info.stores || []).length})</span>
          <button id="btnProvisionNow" class="btn btn-xs btn-secondary">📁 Provision Folders on Active Store</button>
        </div>
        <div style="display:flex;flex-direction:column;gap:8px;">${storeCards || `<div class="muted">No stores detected.</div>`}</div>
      </div>

      <div class="card">
        <div class="card-title"><span>📎 Attach Existing or Create New .pst File into Outlook</span></div>
        <div class="form-grid" style="margin-bottom:10px;">
          <div class="form-row-2">
            <label>PST File Path (full path or filename inside <code>${esc(info.policy.base_dir || "D:\\MailArchive")}</code>)
              <input id="inpAttachPstPath" type="text" placeholder="e.g. D:\\outlook\\Mail_2027_01.pst" value="${esc(info.next_suggested.path || "")}" />
            </label>
            <label>Display Name in Outlook (optional)
              <input id="inpAttachPstName" type="text" placeholder="e.g. Mail_2027_01" value="${esc(info.next_suggested.name || "")}" />
            </label>
          </div>
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
            <label class="checkbox-row">
              <input id="chkAttachSetActive" type="checkbox" checked />
              Set as Active Store &amp; auto-create YAML folder tree inside it
            </label>
            <button id="btnAttachCustomPst" class="btn btn-sm btn-primary">📎 Attach / Create in Outlook</button>
          </div>
        </div>
        <div style="font-size:12px;font-weight:600;margin-bottom:6px;color:#334155;">PST Files Found in <code>${esc(info.policy.base_dir || "D:\\MailArchive")}</code>:</div>
        ${diskPstHtml}
      </div>

      <div class="card" style="border-color:#93c5fd;background:var(--primary-soft);">
        <div class="card-title"><span>🔄 Rotate to New PST Store (Yearly / Size Limit / Emergency Failover)</span></div>
        <div class="form-grid">
          <div class="form-row-2">
            <label>New Store Name (auto-incremented sequence)
              <input id="inpRotateName" type="text" value="${esc(info.next_suggested.name || "")}" />
            </label>
            <label>Rotation Reason
              <select id="selRotateReason">
                <option value="size_limit_rotation">PST near size limit — split additional store this year</option>
                <option value="yearly_rotation">New year — create yearly PST store</option>
                <option value="corrupted_failover">Emergency failover — old PST corrupted, switch immediately</option>
              </select>
            </label>
          </div>
          <label>New .pst File Path
            <input id="inpRotatePath" type="text" value="${esc(info.next_suggested.path || "")}" />
          </label>
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
            <label class="checkbox-row">
              <input id="chkRotateNative" type="checkbox" />
              Also rebuild Native Outlook Rules targeting the new store (if supported)
            </label>
            <button id="btnDoRotateStore" class="btn btn-primary">⚡ Create Store, Provision Tree &amp; Switch</button>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title"><span>Local Storage Policy (<code>storage.local.yaml</code> — never shared)</span></div>
        <div class="form-grid">
          <div class="form-row-2">
            <label>Source Inbox (IMAP / Exchange)
              <select id="selSourceInbox">${srcOptions || `<option value="">Default Inbox</option>`}</select>
            </label>
            <label>Your Email (maps <code>{{ME}}</code>)
              <input id="inpPolicyMe" type="text" value="${esc(cfg.me || "")}" />
            </label>
          </div>
          <div class="form-row-2">
            <label>Local PST Directory
              <input id="inpPolicyBaseDir" type="text" value="${esc(info.policy.base_dir || "")}" />
            </label>
            <label>Max Size Warning per PST (GB)
              <input id="inpPolicyMaxGb" type="number" step="0.5" min="1" value="${info.policy.max_size_gb}" />
            </label>
          </div>
          <div class="form-row-2">
            <label>PST Filename Pattern
              <input id="inpPolicyNaming" type="text" value="${esc(info.policy.naming_pattern)}" />
            </label>
            <label class="checkbox-row" style="align-self:end;padding-bottom:6px;">
              <input id="chkPolicyYearly" type="checkbox" ${info.policy.rotate_yearly ? "checked" : ""} />
              Prompt yearly store rotation automatically
            </label>
          </div>
          <div style="text-align:right;">
            <button id="btnSaveStorePolicy" class="btn btn-sm btn-primary">Save Policy</button>
          </div>
        </div>
      </div>
    `;

    el.querySelectorAll("[data-set-active-store]").forEach((btn) => {
      btn.onclick = async () => {
        await mutateAndReload(() => api("/api/stores/policy", {
          method: "PUT",
          body: JSON.stringify({
            active_store_name: btn.dataset.setActiveStore,
            active_store_path: btn.dataset.setActivePath || null,
          }),
        }), `Active store switched to '${btn.dataset.setActiveStore}'`);
        renderStoreOverviewTab();
      };
    });

    el.querySelectorAll("[data-sim-err]").forEach((btn) => {
      btn.onclick = async () => {
        await api("/api/sandbox/simulate-error", {
          method: "POST",
          body: JSON.stringify({ store_name: btn.dataset.simErr, corrupted: btn.dataset.simVal === "1" }),
        });
        await loadAll(true);
        renderStoreOverviewTab();
      };
    });

    document.getElementById("btnProvisionNow").onclick = async () => {
      try {
        const res = await api("/api/stores/provision", { method: "POST" });
        toast(`Verified/created ${res.count} folder(s) on active store.`, "success");
      } catch (err) {
        toast(`Provisioning failed: ${err.message}`, "error");
      }
    };

    const doAttachPst = async (filePath, displayName, setActive) => {
      try {
        const res = await api("/api/stores/attach", {
          method: "POST",
          body: JSON.stringify({
            file_path: filePath,
            display_name: displayName || "",
            set_active: setActive,
            provision_folders: setActive,
          }),
        });
        await loadAll(true);
        renderStoreOverviewTab();
        toast(res.message, "success");
      } catch (err) {
        toast(`Attach PST failed: ${err.message}`, "error");
      }
    };

    document.getElementById("btnAttachCustomPst").onclick = () => {
      const fp = document.getElementById("inpAttachPstPath").value.trim();
      const dn = document.getElementById("inpAttachPstName").value.trim();
      const setAct = document.getElementById("chkAttachSetActive").checked;
      if (!fp) { toast("Enter a .pst file path first.", "warning"); return; }
      doAttachPst(fp, dn, setAct);
    };

    el.querySelectorAll("[data-attach-disk-pst]").forEach((btn) => {
      btn.onclick = () => doAttachPst(btn.dataset.attachDiskPst, btn.dataset.attachDiskName, true);
    });

    document.getElementById("btnDoRotateStore").onclick = async () => {
      const reason = document.getElementById("selRotateReason").value;
      try {
        const res = await api("/api/stores/rotate", {
          method: "POST",
          body: JSON.stringify({
            new_store_name: document.getElementById("inpRotateName").value.trim(),
            new_store_path: document.getElementById("inpRotatePath").value.trim(),
            reason,
            mark_old_corrupted: reason === "corrupted_failover",
            rebuild_native_rules: document.getElementById("chkRotateNative").checked,
          }),
        });
        await loadAll(true);
        renderStoreOverviewTab();
        toast(res.message, "success");
      } catch (err) {
        toast(`Store rotation failed: ${err.message}`, "error");
      }
    };

    document.getElementById("btnSaveStorePolicy").onclick = async () => {
      const srcVal = document.getElementById("selSourceInbox").value;
      const [sStore, sPath] = srcVal.includes("||") ? srcVal.split("||") : ["", "Inbox"];
      await mutateAndReload(() => api("/api/stores/policy", {
        method: "PUT",
        body: JSON.stringify({
          me: document.getElementById("inpPolicyMe").value,
          base_dir: document.getElementById("inpPolicyBaseDir").value,
          max_size_gb: parseFloat(document.getElementById("inpPolicyMaxGb").value || "15"),
          naming_pattern: document.getElementById("inpPolicyNaming").value,
          rotate_yearly: document.getElementById("chkPolicyYearly").checked,
          source_store: sStore,
          source_path: sPath,
        }),
      }), "Saved local storage policy.");
      renderStoreOverviewTab();
    };
  }

  function renderStoreRescueTab() {
    const el = document.getElementById("subtab-store-rescue");
    const stores = state.full.stores_info.stores || [];
    const storeOpts = stores.map((s) => `<option value="${esc(s.name)}">${esc(s.name)} (${esc(s.store_type.toUpperCase())})</option>`).join("");

    el.innerHTML = `
      <div class="card">
        <div class="card-title"><span>1. Scan Folder Tree from an Old PST Store → Import into YAML</span></div>
        <div class="quick-add-row">
          <select id="selRescueStore">${storeOpts}</select>
          <button id="btnScanOldFolders" class="btn btn-sm btn-secondary">Scan Folders</button>
          <button id="btnImportOldFolders" class="btn btn-sm btn-primary">Import into YAML</button>
        </div>
        <div id="rescueFoldersPreview" style="margin-top:10px;"></div>
      </div>

      <div class="card">
        <div class="card-title">
          <span>2. Scan &amp; Rescue Legacy Outlook Rules (including broken PST rules)</span>
          <button id="btnScanLegacyRules" class="btn btn-sm btn-secondary">Scan Outlook Rules</button>
        </div>
        <div id="rescueRulesPreview" class="muted" style="font-size:12px;">
          Click <strong>Scan Outlook Rules</strong> to inspect existing rules and restore them cleanly into your YAML tree.
        </div>
      </div>
    `;

    document.getElementById("btnScanOldFolders").onclick = async () => {
      const storeName = document.getElementById("selRescueStore").value;
      try {
        const res = await api("/api/stores/rescue/scan-folders", {
          method: "POST",
          body: JSON.stringify({ store_name: storeName, apply_to_yaml: false }),
        });
        state.rescuedStoreFolders = res.folder_paths || [];
        document.getElementById("rescueFoldersPreview").innerHTML = state.rescuedStoreFolders.length
          ? `<div style="font-size:12px;margin-bottom:6px;">Found <strong>${state.rescuedStoreFolders.length}</strong> folder(s) in <code>${esc(storeName)}</code>:</div>`
            + state.rescuedStoreFolders.map((p) => `<span class="badge badge-muted" style="margin:2px;">📁 ${esc(p)}</span>`).join("")
          : `<div class="muted">No folders found in this store.</div>`;
      } catch (err) {
        toast(`Scan failed: ${err.message}`, "error");
      }
    };

    document.getElementById("btnImportOldFolders").onclick = async () => {
      const storeName = document.getElementById("selRescueStore").value;
      try {
        const res = await api("/api/stores/rescue/scan-folders", {
          method: "POST",
          body: JSON.stringify({ store_name: storeName, apply_to_yaml: true }),
        });
        await loadAll(true);
        toast(`Imported ${res.added_to_yaml.length} new folder(s) from '${storeName}' into YAML.`, "success");
      } catch (err) {
        toast(`Folder import failed: ${err.message}`, "error");
      }
    };

    document.getElementById("btnScanLegacyRules").onclick = async () => {
      try {
        const res = await api("/api/stores/rescue/native-rules");
        state.rescuedRules = res.rules || [];
        const box = document.getElementById("rescueRulesPreview");
        if (!state.rescuedRules.length) {
          box.innerHTML = `<div class="conflict-item info">${esc(res.message)}</div>`;
          return;
        }
        box.innerHTML = `
          <div style="margin-bottom:8px;font-size:12px;">${esc(res.message)}</div>
          ${state.rescuedRules.map((r, i) => `
            <div class="rule-detail-item" style="${r.broken ? "border-color:#fecaca;background:var(--danger-soft);" : ""}">
              <label class="checkbox-row" style="align-items:flex-start;flex:1;">
                <input type="checkbox" class="chk-rescue-rule" data-idx="${i}" checked />
                <div>
                  <div><strong>${esc(r.name)}</strong> ${r.broken ? `<span class="badge badge-err">Broken Target</span>` : `<span class="badge badge-ok">Enabled</span>`}</div>
                  <div class="muted" style="font-size:11.5px;">
                    Senders: <code>${esc((r.senders || []).join(", ") || "—")}</code> · Subject: <code>${esc((r.subject_terms || []).join(", ") || "—")}</code><br/>
                    Suggested YAML path: <strong>${esc(r.suggested_folder_path)}</strong>
                    ${r.broken_reason ? `<br/><span style="color:var(--danger);">${esc(r.broken_reason)}</span>` : ""}
                  </div>
                </div>
              </label>
            </div>
          `).join("")}
          <div style="text-align:right;margin-top:8px;">
            <button id="btnApplyRescuedRules" class="btn btn-sm btn-primary">Restore Selected Rules to YAML</button>
          </div>
        `;
        document.getElementById("btnApplyRescuedRules").onclick = async () => {
          const picked = Array.from(box.querySelectorAll(".chk-rescue-rule:checked")).map(
            (c) => state.rescuedRules[parseInt(c.dataset.idx, 10)]
          );
          if (!picked.length) return;
          const r2 = await api("/api/stores/rescue/import-rules", {
            method: "POST",
            body: JSON.stringify({ rules: picked }),
          });
          await loadAll(true);
          toast(r2.message, "success");
        };
      } catch (err) {
        toast(`Rule scan failed: ${err.message}`, "error");
      }
    };
  }

  function renderStoreNativeTab() {
    const el = document.getElementById("subtab-store-native");
    const plan = state.full.native_plan || {
      compiled_rules: [],
      runner_only_rules: [],
      native_rule_count: 0,
      consolidated_conditions: 0,
      runner_only_count: 0,
    };
    const activeName = state.full.stores_info.policy.active_store?.name || "ActiveStore";

    const describeCompiled = (c) => {
      const parts = [];
      if (c.senders && c.senders.length) parts.push(`From/Domain: ${c.senders.join(", ")}`);
      if (c.subject_terms && c.subject_terms.length) parts.push(`Subject: ${c.subject_terms.join(", ")}`);
      if (c.body_terms && c.body_terms.length) parts.push(`Body: ${c.body_terms.join(", ")}`);
      if (c.recipient_addrs && c.recipient_addrs.length) parts.push(`To/CC: ${c.recipient_addrs.join(", ")}`);
      if (c.has_attachment) parts.push("Has attachment");
      return parts.join(" · ");
    };

    el.innerHTML = `
      <div class="card">
        <div class="card-title">
          <span>Sync / Rebuild Consolidated Native Outlook Rules (prefix <code>[MRS:...]</code>)</span>
          <span class="badge badge-primary">Target: ${esc(activeName)}</span>
        </div>
        <p style="font-size:12.5px;margin-top:0;">
          Sender/domain conditions inside the same folder are automatically <strong>merged into 1 Native Outlook Rule</strong> (saving Outlook rule quota).
          Only <code>[MRS:...]</code> rules are managed — your manual rules are untouched.
        </p>
        <div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap;">
          <span class="badge badge-ok">Consolidated Native Rules: ${plan.native_rule_count} (from ${plan.consolidated_conditions} conditions)</span>
          <span class="badge badge-muted">Local Runner Only: ${plan.runner_only_count}</span>
        </div>
        <div style="display:flex;gap:8px;">
          <button id="btnNativeDry" class="btn btn-sm btn-secondary">Preview Sync</button>
          <button id="btnNativeSync" class="btn btn-sm btn-primary">Rebuild ${plan.native_rule_count} Native Rule(s) to '${esc(activeName)}'</button>
        </div>
        <div id="nativeSyncResult" style="margin-top:10px;"></div>
      </div>

      <div class="card">
        <div class="card-title"><span>Compiled Native Outlook Rules (${plan.compiled_rules.length})</span></div>
        <table class="data-table">
          <thead><tr><th>Outlook Rule Name</th><th>Target Folder</th><th>Merged Conditions (OR)</th></tr></thead>
          <tbody>
            ${plan.compiled_rules.map((c) => `
              <tr>
                <td><strong>${esc(c.rule_name)}</strong></td>
                <td><code>${esc(c.target_folder_path)}</code></td>
                <td>${esc(describeCompiled(c))}</td>
              </tr>
            `).join("") || `<tr><td colspan="3" class="muted">No native-compatible rules.</td></tr>`}
          </tbody>
        </table>
      </div>

      ${plan.runner_only_rules.length ? `
      <div class="card">
        <div class="card-title"><span>Local Runner Only Conditions (${plan.runner_only_rules.length})</span></div>
        <table class="data-table">
          <thead><tr><th>Folder</th><th>Condition</th><th>Reason</th></tr></thead>
          <tbody>
            ${plan.runner_only_rules.map((r) => `
              <tr>
                <td><code>${esc(r.folder_path)}</code></td>
                <td>${esc(r.rule_label)}</td>
                <td class="muted">${esc(r.reason)}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>` : ""}
    `;

    const runSync = async (dryRun) => {
      try {
        const res = await api("/api/stores/native-sync", {
          method: "POST",
          body: JSON.stringify({ dry_run: dryRun }),
        });
        const ok = res.supported && !(res.errors || []).length;
        document.getElementById("nativeSyncResult").innerHTML =
          `<div class="conflict-item ${ok ? "info" : "warning"}">${esc(res.message)}</div>`;
        toast(res.message, ok ? "success" : "warning");
      } catch (err) {
        toast(`Native sync failed: ${err.message}`, "error");
      }
    };
    document.getElementById("btnNativeDry").onclick = () => runSync(true);
    document.getElementById("btnNativeSync").onclick = () => runSync(false);
  }

  // -------------------------------------------------------------------------
  // YAML & Sharing Modal
  // -------------------------------------------------------------------------
  function openYamlModal(initialSubtab = "yaml-export", branchPath = "", preloadImportText = "") {
    renderYamlExportTab(branchPath);
    renderYamlImportTab(branchPath, preloadImportText);
    renderYamlTeamTab();
    renderYamlEditorTab();
    switchModalSubtab("yamlModal", initialSubtab);
    openModal("yamlModal");
  }

  function renderYamlExportTab(defaultBranch = "") {
    const el = document.getElementById("subtab-yaml-export");
    const flat = flattenTree(state.full.effective_doc.tree);
    const branchOpts = `<option value="">-- Entire Folder Tree --</option>`
      + flat.map((x) => `<option value="${esc(x.path)}" ${x.path === defaultBranch ? "selected" : ""}>${esc(x.path)}</option>`).join("");

    el.innerHTML = `
      <div class="form-row-2">
        <label style="font-size:12px;font-weight:600;">Branch to export
          <select id="selExportBranch" style="margin-top:4px;width:100%;padding:7px;border:1px solid var(--border-strong);border-radius:7px;">${branchOpts}</select>
        </label>
        <label class="checkbox-row" style="align-self:end;padding-bottom:8px;">
          <input id="chkSanitizeMe" type="checkbox" checked />
          Replace personal email with <code>{{ME}}</code>
        </label>
      </div>
      <textarea id="txtExportPreview" class="yaml-textarea" readonly></textarea>
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <span id="exportMetaNote" class="muted" style="font-size:12px;">Local PST store paths are never included in exported YAML.</span>
        <div style="display:flex;gap:8px;">
          <button id="btnCopyExportYaml" class="btn btn-sm btn-secondary">📋 Copy YAML</button>
          <button id="btnDownloadExportYaml" class="btn btn-sm btn-primary">⬇ Download .yaml</button>
        </div>
      </div>
    `;

    let latestExport = { filename: "mail_rules.yaml", yaml_text: "" };
    const refreshExport = async () => {
      const res = await api("/api/share/export", {
        method: "POST",
        body: JSON.stringify({
          branch_path: document.getElementById("selExportBranch").value,
          sanitize_me: document.getElementById("chkSanitizeMe").checked,
        }),
      });
      latestExport = res;
      document.getElementById("txtExportPreview").value = res.yaml_text;
      document.getElementById("exportMetaNote").textContent =
        `File: ${res.filename} · Sanitized ${res.sanitized_count} personal email reference(s).`;
    };

    document.getElementById("selExportBranch").onchange = refreshExport;
    document.getElementById("chkSanitizeMe").onchange = refreshExport;
    document.getElementById("btnCopyExportYaml").onclick = async () => {
      await navigator.clipboard.writeText(latestExport.yaml_text);
      toast("Copied YAML to clipboard.", "success");
    };
    document.getElementById("btnDownloadExportYaml").onclick = () => {
      const blob = new Blob([latestExport.yaml_text], { type: "text/yaml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = latestExport.filename;
      a.click();
      URL.revokeObjectURL(url);
    };
    refreshExport();
  }

  function renderYamlImportTab(defaultMount = "", preloadText = "") {
    const el = document.getElementById("subtab-yaml-import");
    const flat = flattenTree(state.full.effective_doc.tree);
    const mountOpts = `<option value="">-- Mount at Root --</option>`
      + flat.map((x) => `<option value="${esc(x.path)}" ${x.path === defaultMount ? "selected" : ""}>Mount under: ${esc(x.path)}</option>`).join("");

    el.innerHTML = `
      <div class="form-row-2">
        <label style="font-size:12px;font-weight:600;">Choose shared .yaml file
          <input id="inpImportFile" type="file" accept=".yaml,.yml" style="margin-top:4px;" />
        </label>
        <label style="font-size:12px;font-weight:600;">Target mount location
          <select id="selImportMount" style="margin-top:4px;width:100%;padding:7px;border:1px solid var(--border-strong);border-radius:7px;">${mountOpts}</select>
        </label>
      </div>
      <textarea id="txtImportYaml" class="yaml-textarea" style="min-height:170px;" placeholder="Paste shared YAML here or choose a .yaml file above...">${esc(preloadText)}</textarea>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
        <select id="selImportStrategy" style="padding:6px 9px;border:1px solid var(--border-strong);border-radius:7px;">
          <option value="merge">Merge (add new rules, keep existing)</option>
          <option value="skip_conflicts">Safe Merge (skip conflicting rules)</option>
          <option value="overwrite_branch">Overwrite matching branches</option>
        </select>
        <label class="checkbox-row">
          <input id="chkImportProvision" type="checkbox" checked />
          Auto-create missing folders on Active Store
        </label>
        <button id="btnPreviewImport" class="btn btn-sm btn-secondary">🔍 Preview Diff</button>
        <button id="btnApplyImport" class="btn btn-sm btn-primary">✓ Apply Import</button>
      </div>
      <div id="importDiffBox"></div>
    `;

    document.getElementById("inpImportFile").onchange = async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      document.getElementById("txtImportYaml").value = await file.text();
      await runPreview();
    };

    const runPreview = async () => {
      const yamlText = document.getElementById("txtImportYaml").value.trim();
      if (!yamlText) return;
      try {
        const diff = await api("/api/share/import/preview", {
          method: "POST",
          body: JSON.stringify({
            yaml_text: yamlText,
            mount_under: document.getElementById("selImportMount").value,
          }),
        });
        document.getElementById("importDiffBox").innerHTML = `
          <div class="card">
            <div class="card-title">
              <span>Diff Preview: ${esc(diff.source_name)}</span>
              <div>
                <span class="badge badge-ok">+${diff.new_folders.length} folders</span>
                <span class="badge badge-primary">+${diff.new_rules_count} rules</span>
                <span class="badge ${diff.conflict_count ? "badge-err" : "badge-muted"}">${diff.conflict_count} conflicts</span>
              </div>
            </div>
            ${(diff.items || []).map((it) => `
              <div class="diff-row ${esc(it.change_type)}">
                <strong>${esc(it.folder_path)}</strong>${it.rule_label ? ` → <code>${esc(it.rule_label)}</code>` : ""} — ${esc(it.detail)}
              </div>
            `).join("") || `<div class="muted">No changes detected.</div>`}
          </div>
        `;
      } catch (err) {
        toast(err.message, "error");
      }
    };

    document.getElementById("btnPreviewImport").onclick = runPreview;
    document.getElementById("btnApplyImport").onclick = async () => {
      const yamlText = document.getElementById("txtImportYaml").value.trim();
      if (!yamlText) {
        toast("Please select or paste YAML content first.", "warning");
        return;
      }
      try {
        const res = await api("/api/share/import/apply", {
          method: "POST",
          body: JSON.stringify({
            yaml_text: yamlText,
            mount_under: document.getElementById("selImportMount").value,
            strategy: document.getElementById("selImportStrategy").value,
            provision_folders: document.getElementById("chkImportProvision").checked,
          }),
        });
        closeModal("yamlModal");
        await loadAll(true);
        toast(`Imported +${res.diff.new_rules_count} rule(s) and provisioned ${res.provisioned_folders.length} folder(s).`, "success");
      } catch (err) {
        toast(`Import failed: ${err.message}`, "error");
      }
    };

    if (preloadText) runPreview();
  }

  function renderYamlTeamTab() {
    const el = document.getElementById("subtab-yaml-team");
    const sources = state.full.personal_doc.team_sources || [];

    el.innerHTML = `
      <p style="font-size:12.5px;margin-top:0;">
        Attach shared <code>team-rules.yaml</code> paths (LAN share <code>\\\\server\\share\\team1.yaml</code>, Git repo, or synced folder).
        Personal edits are stored separately in <code>overrides</code> so team updates never overwrite your changes.
      </p>
      <div id="teamSourcesList" style="display:flex;flex-direction:column;gap:8px;">
        ${sources.length ? sources.map((ts, idx) => `
          <div class="rule-detail-item">
            <div>
              <strong>${esc(ts.name)}</strong> ${ts.enabled ? `<span class="badge badge-ok">Enabled</span>` : `<span class="badge badge-muted">Disabled</span>`}
              <div class="muted" style="font-size:11.5px;"><code>${esc(ts.path)}</code></div>
            </div>
            <div style="display:flex;gap:5px;">
              <button class="btn btn-xs btn-secondary" data-toggle-ts="${idx}">${ts.enabled ? "Disable" : "Enable"}</button>
              <button class="btn btn-xs btn-secondary" data-del-ts="${idx}">Remove</button>
            </div>
          </div>
        `).join("") : `<div class="muted" style="font-size:12px;">No shared team YAML sources attached yet.</div>`}
      </div>
      <div class="card">
        <div class="card-title"><span>Attach Team YAML Source</span></div>
        <div class="form-row-2">
          <input id="inpNewTeamName" type="text" placeholder="Team name (e.g. Engineering Team)" />
          <input id="inpNewTeamPath" type="text" placeholder="YAML path (e.g. \\\\server\\share\\team1.yaml)" />
        </div>
        <div style="margin-top:8px;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <button id="btnAddSampleTeam" class="btn btn-xs btn-secondary">+ Try sample ../samples/team2-shared.yaml</button>
          <button id="btnAddTeamSource" class="btn btn-sm btn-primary">Attach &amp; Sync</button>
        </div>
      </div>
    `;

    const saveSources = async (nextList) => {
      await mutateAndReload(() => api("/api/team-sources", {
        method: "PUT",
        body: JSON.stringify({ team_sources: nextList }),
      }), "Updated team YAML sources.");
      renderYamlTeamTab();
    };

    el.querySelectorAll("[data-toggle-ts]").forEach((btn) => {
      btn.onclick = () => {
        const next = sources.map((s, i) => i === parseInt(btn.dataset.toggleTs, 10) ? { ...s, enabled: !s.enabled } : s);
        saveSources(next);
      };
    });
    el.querySelectorAll("[data-del-ts]").forEach((btn) => {
      btn.onclick = () => {
        const next = sources.filter((_, i) => i !== parseInt(btn.dataset.delTs, 10));
        saveSources(next);
      };
    });
    document.getElementById("btnAddTeamSource").onclick = () => {
      const name = document.getElementById("inpNewTeamName").value.trim() || "Team Rules";
      const path = document.getElementById("inpNewTeamPath").value.trim();
      if (!path) return;
      saveSources([...sources, { name, path, enabled: true, auto_reload: true }]);
    };
    document.getElementById("btnAddSampleTeam").onclick = () => {
      saveSources([...sources, { name: "Team 2 (Sample Shared)", path: "../samples/team2-shared.yaml", enabled: true, auto_reload: true }]);
    };
  }

  function renderYamlEditorTab() {
    const el = document.getElementById("subtab-yaml-editor");
    el.innerHTML = `
      <div style="font-size:12px;" class="muted">Edit <code>personal-rules.yaml</code> directly in Tree-as-Rule syntax and click Save.</div>
      <textarea id="txtRawYamlEditor" class="yaml-textarea">${esc(state.full.personal_yaml_text || "")}</textarea>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <button id="btnClearWorkspaceTree" class="btn btn-sm btn-secondary">🧹 Clear All Folders (Start Empty)</button>
        <button id="btnSaveRawYaml" class="btn btn-sm btn-primary">💾 Validate &amp; Save YAML</button>
      </div>
    `;
    document.getElementById("btnClearWorkspaceTree").onclick = async () => {
      if (!confirm("Clear all folders and rules in the current profile and start with a blank tree?")) return;
      try {
        await api("/api/workspace/clear", { method: "POST" });
        closeModal("yamlModal");
        await loadAll(false);
        toast("Cleared workspace to a clean empty tree.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };
    document.getElementById("btnSaveRawYaml").onclick = async () => {
      try {
        await api("/api/yaml", {
          method: "PUT",
          body: JSON.stringify({ yaml_text: document.getElementById("txtRawYamlEditor").value }),
        });
        await loadAll(true);
        toast("YAML saved successfully.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };
  }

  // -------------------------------------------------------------------------
  // Move Rule & Retroactive Mail Migration Modal
  // -------------------------------------------------------------------------
  async function openMoveRuleModal(sourcePath, ruleId, initialTargetPath = "") {
    const flat = flattenTree(state.full.effective_doc.tree).filter(
      (x) => x.path.toLowerCase() !== sourcePath.toLowerCase()
    );
    if (!flat.length) {
      toast("Create at least one other folder before moving a rule.", "warning");
      return;
    }
    const targetPath = initialTargetPath || flat[0].path;
    state.pendingMoveRule = {
      sourcePath,
      ruleId,
      targetPath,
      migrateExisting: false,
      preview: null,
    };

    const sel = document.getElementById("selMoveRuleTarget");
    sel.innerHTML = flat.map((x) =>
      `<option value="${esc(x.path)}" ${x.path.toLowerCase() === targetPath.toLowerCase() ? "selected" : ""}>${esc(x.path)}</option>`
    ).join("");
    document.getElementById("inpMoveSinceDate").value = "";
    document.getElementById("chkMoveIncludeInbox").checked = false;

    openModal("moveRuleModal");
    await refreshMoveRulePreview();
  }

  async function refreshMoveRulePreview() {
    const pm = state.pendingMoveRule;
    if (!pm) return;
    pm.targetPath = document.getElementById("selMoveRuleTarget").value;
    const sinceDate = document.getElementById("inpMoveSinceDate").value.trim() || null;
    const includeInbox = document.getElementById("chkMoveIncludeInbox").checked;

    try {
      const prev = await api("/api/tree/rule/move/preview", {
        method: "POST",
        body: JSON.stringify({
          source_path: pm.sourcePath,
          rule_id: pm.ruleId,
          target_path: pm.targetPath,
          since_date: sinceDate,
          include_inbox: includeInbox,
        }),
      });
      pm.preview = prev;
      if (pm._initialized !== true) {
        pm.migrateExisting = prev.total_match_count > 0;
        pm._initialized = true;
      }
      renderMoveRuleModalContent();
    } catch (err) {
      toast(`Move preview failed: ${err.message}`, "error");
    }
  }

  function renderMoveRuleModalContent() {
    const pm = state.pendingMoveRule;
    const prev = pm?.preview;
    if (!prev) return;

    document.getElementById("moveRuleSubtitle").textContent =
      `Rule '${prev.rule_label}' · '${prev.source_path}' → '${prev.target_path}' (Active Store: ${prev.active_store})`;

    const choicesEl = document.getElementById("moveRuleChoices");
    choicesEl.innerHTML = `
      <div class="option-card ${!pm.migrateExisting ? "selected" : ""}" id="optMoveRuleOnly">
        <input type="radio" name="moveRuleMode" ${!pm.migrateExisting ? "checked" : ""} style="margin-top:3px;" />
        <div>
          <div class="option-title">Apply to future emails only (keep existing mail)</div>
          <div class="option-sub">Ideal when someone changes teams — keeps historical emails inside <code>${esc(prev.old_store_folder)}</code>.</div>
        </div>
      </div>
      <div class="option-card ${pm.migrateExisting ? "selected" : ""}" id="optMoveRuleAndMails">
        <input type="radio" name="moveRuleMode" ${pm.migrateExisting ? "checked" : ""} style="margin-top:3px;" />
        <div>
          <div class="option-title">
            Move rule AND migrate ${prev.total_match_count} existing email(s) to '${esc(prev.target_path)}'
            <span class="badge badge-primary">${prev.old_folder_match_count} in PST${prev.include_inbox ? ` + ${prev.inbox_match_count} in Inbox` : ""}</span>
          </div>
          <div class="option-sub">Moves matching emails on Active Store <code>${esc(prev.active_store)}</code> with full 1-click Undo. Older archive PSTs remain untouched.</div>
        </div>
      </div>
    `;

    document.getElementById("optMoveRuleOnly").onclick = () => {
      pm.migrateExisting = false;
      renderMoveRuleModalContent();
    };
    document.getElementById("optMoveRuleAndMails").onclick = () => {
      pm.migrateExisting = true;
      renderMoveRuleModalContent();
    };

    const filtersEl = document.getElementById("moveMigrationFilters");
    filtersEl.style.opacity = pm.migrateExisting ? "1" : "0.55";

    const previewBox = document.getElementById("moveMailPreviewBox");
    if (!prev.sample_mails.length) {
      previewBox.innerHTML = `
        <div class="card-title"><span>Matched Historical Emails</span><span class="badge badge-muted">0</span></div>
        <div class="muted" style="font-size:12px;">No existing emails matching '${esc(prev.rule_label)}' found in <code>${esc(prev.active_store)} \\ ${esc(prev.old_store_folder)}</code>${prev.since_date ? ` (since ${esc(prev.since_date)})` : ""}.</div>
      `;
    } else {
      previewBox.innerHTML = `
        <div class="card-title">
          <span>Emails to Migrate</span>
          <span class="badge badge-ok">${prev.total_match_count} email(s)</span>
        </div>
        <table class="data-table">
          <thead><tr><th>Subject &amp; Sender</th><th>Current Location</th><th>Received</th></tr></thead>
          <tbody>
            ${prev.sample_mails.slice(0, 12).map((m) => `
              <tr>
                <td><strong>${esc(m.subject)}</strong><br/><span class="muted">${esc(m.sender_email)}</span></td>
                <td><code>${esc(m.source_location)}</code></td>
                <td class="muted">${esc(m.received_at)}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      `;
    }

    const confirmBtn = document.getElementById("btnConfirmMoveRule");
    confirmBtn.textContent = pm.migrateExisting && prev.total_match_count > 0
      ? `Move Rule & Migrate ${prev.total_match_count} Email(s)`
      : "Move Rule (Future Only)";
  }

  async function confirmMoveRule() {
    const pm = state.pendingMoveRule;
    if (!pm) return;
    const sinceDate = document.getElementById("inpMoveSinceDate").value.trim() || null;
    const includeInbox = document.getElementById("chkMoveIncludeInbox").checked;
    closeModal("moveRuleModal");

    try {
      const res = await api("/api/tree/rule/move", {
        method: "POST",
        body: JSON.stringify({
          source_path: pm.sourcePath,
          rule_id: pm.ruleId,
          target_path: pm.targetPath,
          migrate_existing: pm.migrateExisting,
          since_date: sinceDate,
          include_inbox: includeInbox,
        }),
      });
      state.selectedFolderPath = pm.targetPath;
      expandAncestors(pm.targetPath);
      await loadAll(true);
      const mig = res.migration_summary;
      if (mig && mig.total_moved > 0) {
        toast(
          `Moved rule to '${pm.targetPath}' and migrated ${mig.total_moved} email(s).`,
          mig.total_errors ? "warning" : "success",
          { label: "↩ Undo Migration", onClick: () => undoRun(mig.run_id) }
        );
      } else {
        toast(`Moved rule to '${pm.targetPath}' (applies to new emails).`, "success");
      }
    } catch (err) {
      toast(`Failed to move rule: ${err.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Dedicated Settings Modal (Default D:\ PST dir, Active Store, Inbox, Paths)
  // -------------------------------------------------------------------------
  function openSettingsModal() {
    renderSettingsModal();
    openModal("settingsModal");
  }

  function renderSettingsModal() {
    const el = document.getElementById("settingsModalBody");
    const cfg = state.full.storage_config;
    const info = state.full.stores_info;
    const fp = state.full.file_paths || {};
    const sources = state.full.source_folders || [];
    const stores = info.stores || [];

    const curSrcStore = cfg.source_folders?.[0]?.store || "";
    const srcOptions = sources.map((sf) =>
      `<option value="${esc(sf.store)}||${esc(sf.path)}" ${sf.store.toLowerCase() === curSrcStore.toLowerCase() ? "selected" : ""}>${esc(sf.label)}</option>`
    ).join("");

    const curActiveName = info.policy.active_store?.name || "";
    const curActivePath = info.policy.active_store?.path || "";
    const pstCandidates = stores.filter((s) => s.status !== "error" && s.store_type === "pst");
    const ostCandidates = stores.filter((s) => s.status !== "error" && s.store_type !== "pst");

    const buildOpt = (s) => {
      const selected = (curActivePath && s.file_path && s.file_path.toLowerCase() === curActivePath.toLowerCase())
        || (!curActivePath && s.name.toLowerCase() === curActiveName.toLowerCase());
      const loc = s.file_path ? ` — ${s.file_path}` : "";
      return `<option value="${esc(s.name)}||${esc(s.file_path || "")}" ${selected ? "selected" : ""}>${esc(s.name)} [${esc(s.store_type.toUpperCase())}]${esc(loc)}</option>`;
    };

    let storeOptions = "";
    if (pstCandidates.length) {
      storeOptions += `<optgroup label="Local PST Archive Files (Recommended)">${pstCandidates.map(buildOpt).join("")}</optgroup>`;
    }
    if (ostCandidates.length) {
      storeOptions += `<optgroup label="Mail Account (.ost — Server Synced)">${ostCandidates.map(buildOpt).join("")}</optgroup>`;
    }

    const activeIsOst = ostCandidates.some((s) => s.is_active) && pstCandidates.length > 0;

    const warnPct = Math.round((info.policy.warn_ratio ?? 0.85) * 100);
    const inboxLimit = cfg.inbox_limit || 100;

    el.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:14px;">
        <div class="card">
          <div class="card-title"><span>1. PST Storage &amp; Default Folder (Drive D:)</span></div>
          <div class="form-grid">
            <label>Default PST Directory (new rotated .pst files are created here)
              <input id="setBaseDir" type="text" value="${esc(info.policy.base_dir || "D:\\MailArchive")}" placeholder="D:\\MailArchive" />
            </label>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;justify-content:space-between;">
              <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
                <span class="muted" style="font-size:11.5px;">Quick presets:</span>
                <button type="button" class="btn btn-xs btn-secondary" data-preset-dir="D:\\outlook">D:\\outlook</button>
                <button type="button" class="btn btn-xs btn-secondary" data-preset-dir="D:\\OutlookArchives">D:\\OutlookArchives</button>
                <button type="button" class="btn btn-xs btn-secondary" data-preset-dir="D:\\MailArchive">D:\\MailArchive</button>
              </div>
              <button type="button" id="btnSettingsCreateAttachPst" class="btn btn-xs btn-primary">⚡ Create &amp; Attach PST in this folder</button>
            </div>
            <label>Active Target Store (.pst receiving routed emails)
              <select id="setActiveStore">${storeOptions || `<option value="">-- No mounted store detected --</option>`}</select>
            </label>
            ${activeIsOst ? `<div class="conflict-item warning" style="margin:0;">⚠ Currently targeting your IMAP/Exchange <code>.ost</code> account instead of a local <code>.pst</code> file. Select a <code>.pst</code> store above (e.g. <code>store-2026</code>) to archive locally.</div>` : ""}
            <div class="form-row-2">
              <label>Root Subfolder inside PST (optional, blank = PST root)
                <input id="setRootSubfolder" type="text" value="${esc(info.policy.active_store?.root_subfolder || "")}" placeholder="e.g. Inbox (leave blank for PST root)" />
              </label>
              <label>PST Filename Pattern
                <input id="setNamingPattern" type="text" value="${esc(info.policy.naming_pattern || "Mail_{year}_{seq:02d}.pst")}" />
              </label>
            </div>
            <div class="form-row-2">
              <label>Store Display Name Pattern
                <input id="setDisplayPattern" type="text" value="${esc(info.policy.display_pattern || "Mail_{year}_{seq:02d}")}" />
              </label>
              <label>Max Size per PST (GB) / Warning at (%)
                <div style="display:flex;gap:6px;">
                  <input id="setMaxSizeGb" type="number" step="0.5" min="1" value="${info.policy.max_size_gb}" style="width:55%;" />
                  <input id="setWarnPct" type="number" step="5" min="50" max="99" value="${warnPct}" style="width:45%;" title="Warning threshold %" />
                </div>
              </label>
            </div>
            <label class="checkbox-row">
              <input id="setRotateYearly" type="checkbox" ${info.policy.rotate_yearly ? "checked" : ""} />
              Automatically suggest a new PST store when a new year begins
            </label>
            <label class="checkbox-row">
              <input id="setAutoAttachPst" type="checkbox" ${info.policy.auto_attach_pst !== false ? "checked" : ""} />
              Auto-attach target <code>.pst</code> file into Outlook if not yet mounted
            </label>
          </div>
        </div>

        <div class="card">
          <div class="card-title"><span>2. Account &amp; Source Inbox</span></div>
          <div class="form-grid">
            <label>Source Inbox to scan (Default account with ✓ is listed first)
              <select id="setSourceInbox">${srcOptions || `<option value="">Default Inbox</option>`}</select>
            </label>
            <div class="form-row-2">
              <label>Your Email Address (maps <code>{{ME}}</code> variable)
                <input id="setMeEmail" type="text" value="${esc(cfg.me || "")}" placeholder="you@company.com" />
              </label>
              <label>Inbox Emails Loaded per Refresh (20–500)
                <input id="setInboxLimit" type="number" step="20" min="20" max="500" value="${inboxLimit}" />
              </label>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-title">
            <span>3. Local Workspace Files (<code>${esc(state.full.mode === "demo" ? "Sandbox Demo" : "Real Profile")}</code>)</span>
            <button type="button" id="btnSettingsClearTree" class="btn btn-xs btn-secondary">🧹 Clear Rule Tree</button>
          </div>
          <div style="display:flex;flex-direction:column;gap:6px;font-size:12px;">
            <div><strong>Rules YAML:</strong> <code>${esc(fp.personal_rules_yaml || "")}</code></div>
            <div><strong>Storage Config:</strong> <code>${esc(fp.storage_config_yaml || "")}</code></div>
            <div><strong>Audit / Undo DB:</strong> <code>${esc(fp.audit_db || "")}</code></div>
          </div>
        </div>
      </div>
    `;

    el.querySelectorAll("[data-preset-dir]").forEach((btn) => {
      btn.onclick = () => {
        document.getElementById("setBaseDir").value = btn.dataset.presetDir;
      };
    });

    document.getElementById("btnSettingsCreateAttachPst").onclick = async () => {
      const baseDir = document.getElementById("setBaseDir").value.trim() || "D:\\MailArchive";
      const naming = document.getElementById("setNamingPattern").value.trim() || "Mail_{year}_{seq:02d}.pst";
      const displayPat = document.getElementById("setDisplayPattern").value.trim() || "Mail_{year}_{seq:02d}";
      try {
        // Persist base_dir first so next_suggested computes inside the requested folder (e.g. D:\MailArchive)
        const polRes = await api("/api/stores/policy", {
          method: "PUT",
          body: JSON.stringify({
            base_dir: baseDir,
            naming_pattern: naming,
            display_pattern: displayPat,
            auto_attach_pst: true,
          }),
        });
        const nextSug = polRes.state?.stores_info?.next_suggested || {};
        const targetPath = nextSug.path || `${baseDir.replace(/\\+$/, "")}\\Mail_${new Date().getFullYear()}_01.pst`;
        const targetName = nextSug.name || `Mail_${new Date().getFullYear()}_01`;

        const attRes = await api("/api/stores/attach", {
          method: "POST",
          body: JSON.stringify({
            file_path: targetPath,
            display_name: targetName,
            set_active: true,
            provision_folders: true,
          }),
        });
        await loadAll(true, true);
        renderSettingsModal();
        toast(attRes.message, "success");
      } catch (err) {
        toast(`Could not create/attach PST: ${err.message}`, "error");
      }
    };

    document.getElementById("btnSettingsClearTree").onclick = async () => {
      if (!confirm("Clear all folders and rules in the current profile and start with a blank tree?")) return;
      try {
        await api("/api/workspace/clear", { method: "POST" });
        closeModal("settingsModal");
        await loadAll(false);
        toast("Workspace cleared to a clean empty tree.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };
  }

  async function saveSettingsModal() {
    const srcVal = document.getElementById("setSourceInbox").value;
    const [sStore, sPath] = srcVal.includes("||") ? srcVal.split("||") : ["", "Inbox"];
    const actVal = document.getElementById("setActiveStore").value;
    const [aName, aPath] = actVal.includes("||") ? actVal.split("||") : [actVal, null];
    const warnPct = parseFloat(document.getElementById("setWarnPct").value || "85");

    const payload = {
      me: document.getElementById("setMeEmail").value.trim(),
      inbox_limit: parseInt(document.getElementById("setInboxLimit").value || "100", 10),
      base_dir: document.getElementById("setBaseDir").value.trim(),
      naming_pattern: document.getElementById("setNamingPattern").value.trim(),
      display_pattern: document.getElementById("setDisplayPattern").value.trim(),
      rotate_yearly: document.getElementById("setRotateYearly").checked,
      auto_attach_pst: document.getElementById("setAutoAttachPst").checked,
      max_size_gb: parseFloat(document.getElementById("setMaxSizeGb").value || "15"),
      warn_ratio: Math.max(0.5, Math.min(0.99, warnPct / 100.0)),
      root_subfolder: document.getElementById("setRootSubfolder").value.trim(),
    };
    if (sStore) {
      payload.source_store = sStore;
      payload.source_path = sPath || "Inbox";
    }
    if (aName) {
      payload.active_store_name = aName;
      if (aPath !== null) payload.active_store_path = aPath;
    }

    try {
      const saveRes = await api("/api/stores/policy", { method: "PUT", body: JSON.stringify(payload) });
      closeModal("settingsModal");
      await loadAll(true, true);
      if (saveRes.auto_attach_error) {
        toast(`Settings saved, but auto-attach PST failed: ${saveRes.auto_attach_error}`, "warning");
      } else if (saveRes.auto_attached) {
        toast(`Settings saved & auto-attached '${saveRes.auto_attached.name}' into Outlook.`, "success");
      } else {
        toast("Settings saved.", "success");
      }
    } catch (err) {
      toast(`Failed to save settings: ${err.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Advanced Rule Modal
  // -------------------------------------------------------------------------
  function openAdvancedRuleModal(folderPath) {
    state.advRuleTargetFolder = folderPath;
    document.getElementById("advRuleFolderLabel").textContent = `Add to _rule of '${folderPath}'`;
    ["advLabel", "advFrom", "advSubject", "advRegex", "advToCc", "advAttachExt", "advExceptSubject"].forEach(
      (id) => (document.getElementById(id).value = "")
    );
    openModal("advancedRuleModal");
  }

  async function saveAdvancedRule() {
    const path = state.advRuleTargetFolder;
    if (!path) return;
    const ruleObj = {};
    const label = document.getElementById("advLabel").value.trim();
    const fromVal = document.getElementById("advFrom").value.trim();
    const subjVal = document.getElementById("advSubject").value.trim();
    const regexVal = document.getElementById("advRegex").value.trim();
    const toCcVal = document.getElementById("advToCc").value.trim();
    const attachVal = document.getElementById("advAttachExt").value.trim();
    const excVal = document.getElementById("advExceptSubject").value.trim();

    if (label) ruleObj.label = label;
    if (fromVal) {
      if (fromVal.startsWith("@") || fromVal.startsWith("$")) ruleObj.from_domain = fromVal;
      else ruleObj.from = fromVal;
    }
    if (subjVal) ruleObj.subject = subjVal;
    if (regexVal) ruleObj.regex = regexVal;
    if (toCcVal) ruleObj.to_cc = toCcVal;
    if (attachVal) ruleObj.attachment_ext = attachVal.split(",").map((s) => s.trim()).filter(Boolean);
    if (excVal) ruleObj.except = [{ subject: excVal }];

    if (!Object.keys(ruleObj).filter((k) => k !== "label" && k !== "except").length) {
      toast("Enter at least one match condition.", "warning");
      return;
    }

    closeModal("advancedRuleModal");
    await mutateAndReload(() => api("/api/tree/rule", {
      method: "POST",
      body: JSON.stringify({ folder_path: path, rules: [ruleObj] }),
    }), `Added advanced rule to '${path}'`, path);
  }

  // -------------------------------------------------------------------------
  // Helpers & Event Wiring
  // -------------------------------------------------------------------------
  async function mutateAndReload(fn, okMsg = "", selectPath = null) {
    try {
      await fn();
      if (selectPath) {
        state.selectedFolderPath = selectPath;
        expandAncestors(selectPath);
      }
      await loadAll(true);
      if (okMsg) toast(okMsg, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function openModal(id) { document.getElementById(id).classList.remove("hidden"); }
  function closeModal(id) { document.getElementById(id).classList.add("hidden"); }

  function switchRightTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    document.querySelectorAll(".tab-content").forEach((c) => c.classList.toggle("active", c.id === `tab-${tabName}`));
  }

  function switchModalSubtab(modalId, subtabName) {
    const modal = document.getElementById(modalId);
    modal.querySelectorAll(".subtab-btn").forEach((b) => b.classList.toggle("active", b.dataset.subtab === subtabName));
    modal.querySelectorAll(".subtab-content").forEach((c) => c.classList.toggle("active", c.id === `subtab-${subtabName}`));
  }

  function bindGlobalEvents() {
    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.onclick = () => closeModal(btn.dataset.close);
    });
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => { if (e.target === bd) bd.classList.add("hidden"); });
    });

    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.onclick = () => switchRightTab(b.dataset.tab);
    });
    document.querySelectorAll(".modal").forEach((modal) => {
      const modalId = modal.parentElement.id;
      modal.querySelectorAll(".subtab-btn").forEach((b) => {
        b.onclick = () => switchModalSubtab(modalId, b.dataset.subtab);
      });
    });

    // Global keyboard shortcuts for super-fast folder editing (F2 to rename, Insert to add subfolder)
    document.addEventListener("keydown", (e) => {
      const tag = (document.activeElement?.tagName || "").toLowerCase();
      const inInput = tag === "input" || tag === "textarea" || tag === "select";
      const anyModalOpen = Array.from(document.querySelectorAll(".modal-backdrop")).some((m) => !m.classList.contains("hidden"));
      if (inInput || anyModalOpen || !state.selectedFolderPath) return;

      if (e.key === "F2") {
        e.preventDefault();
        startInlineRename(state.selectedFolderPath);
      } else if (e.key === "Insert") {
        e.preventDefault();
        startInlineAddSubfolder(state.selectedFolderPath);
      }
    });

    // Fast Quick-Add Folder bar (supports nested paths like `team 2/part 1`)
    const quickFolderInp = document.getElementById("inpQuickNewFolder");
    const doQuickNewFolder = async () => {
      const raw = quickFolderInp.value.trim();
      if (!raw) return;
      try {
        const res = await api("/api/tree/folder", {
          method: "POST",
          body: JSON.stringify({ parent_path: "", name: raw }),
        });
        quickFolderInp.value = "";
        const createdPath = res.folder_path || raw;
        expandAncestors(createdPath);
        state.selectedFolderPath = createdPath;
        await loadAll(true);
        quickFolderInp.focus();
        toast(`Created folder '${createdPath}'`, "success");
      } catch (err) {
        toast(err.message, "error");
        quickFolderInp.focus();
      }
    };
    document.getElementById("btnQuickNewFolder").onclick = doQuickNewFolder;
    quickFolderInp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        doQuickNewFolder();
      }
    });

    // Expand / Collapse all toggle
    document.getElementById("btnToggleExpandAll").onclick = () => {
      const allPaths = flattenTree(state.full.effective_doc.tree).map((x) => x.path);
      if (state.collapsedFolders.size > 0) {
        state.collapsedFolders.clear();
      } else {
        allPaths.forEach((p) => state.collapsedFolders.add(p));
      }
      renderTree();
    };

    // Connector toggle
    document.getElementById("btnConnectorToggle").onclick = async () => {
      const next = state.full.status.connector === "sandbox" ? "outlook_com" : "sandbox";
      try {
        const res = await api("/api/connector/switch", {
          method: "POST",
          body: JSON.stringify({ connector: next }),
        });
        await loadAll(false);
        if (next === "outlook_com" && !res.status.connected) {
          toast(`Could not connect to Outlook Classic: ${res.status.error || "Please open Outlook Classic first."}`, "warning");
        } else {
          toast(`Switched connector: ${res.status.mode_label}`, "success");
        }
      } catch (err) {
        toast(err.message, "error");
      }
    };

    document.getElementById("btnStorePill").onclick = () => openStoreModal("store-overview");
    document.getElementById("btnOpenStoreModal").onclick = () => openStoreModal("store-overview");
    document.getElementById("btnOpenYamlModal").onclick = () => openYamlModal("yaml-export");
    document.getElementById("btnOpenSettingsModal").onclick = openSettingsModal;
    document.getElementById("btnSaveSettingsModal").onclick = saveSettingsModal;
    document.getElementById("btnDryRun").onclick = () => {
      switchRightTab("dryrun");
      loadAll(true);
    };
    document.getElementById("btnConflictPill").onclick = () => switchRightTab("dryrun");
    document.getElementById("btnRunRules").onclick = executeRulesNow;

    document.getElementById("btnGrabSelected").onclick = async () => {
      try {
        const res = await api("/api/mails/grab-selected", { method: "POST" });
        if (!res.mails || !res.mails.length) {
          toast("No emails currently selected in Outlook.", "warning");
          return;
        }
        const target = state.selectedFolderPath || (flattenTree(state.full.effective_doc.tree)[0]?.path);
        if (!target) {
          toast("Create at least one folder in the tree first.", "warning");
          return;
        }
        await openDropRuleBuilder([], target, res.mails);
      } catch (err) {
        toast(`Grab Selected failed: ${err.message}`, "error");
      }
    };

    // Root drop zone for moving folders to top level
    const rootDz = document.getElementById("treeRootDropZone");
    rootDz.addEventListener("dragover", (e) => { e.preventDefault(); rootDz.classList.add("drop-target"); });
    rootDz.addEventListener("dragleave", () => rootDz.classList.remove("drop-target"));
    rootDz.addEventListener("drop", async (e) => {
      e.preventDefault();
      rootDz.classList.remove("drop-target");
      let payload = state.dragPayload;
      if (!payload) {
        try { payload = JSON.parse(e.dataTransfer.getData("text/plain")); } catch { return; }
      }
      if (payload && payload.type === "folder") {
        await mutateAndReload(() => api("/api/tree/folder/move", {
          method: "POST",
          body: JSON.stringify({ source_path: payload.folderPath, target_parent_path: "" }),
        }), "Moved folder to root level");
      }
    });

    // Source Inbox quick switcher in Column 1 + click-to-copy path chips
    document.getElementById("selQuickSourceInbox").onchange = async (e) => {
      const val = e.target.value;
      if (!val || !val.includes("||")) return;
      const [sStore, sPath] = val.split("||");
      await mutateAndReload(() => api("/api/stores/policy", {
        method: "PUT",
        body: JSON.stringify({ source_store: sStore, source_path: sPath }),
      }), `Switched source Inbox to '${sStore} / ${sPath}'`);
    };

    const copyPathChip = async (el) => {
      const p = el.dataset.copyPath;
      if (!p) return;
      try {
        await navigator.clipboard.writeText(p);
        toast(`Copied path: ${p}`, "info");
      } catch {
        toast(p, "info");
      }
    };
    document.getElementById("sourceFilePathBar").onclick = (e) => copyPathChip(e.currentTarget);
    document.getElementById("configFilePathText").onclick = (e) => copyPathChip(e.currentTarget);
    document.getElementById("btnOpenRawFromBar").onclick = () => openYamlModal("yaml-editor");

    // Mail filters & search
    document.querySelectorAll(".chip-filter[data-filter]").forEach((btn) => {
      btn.onclick = () => {
        document.querySelectorAll(".chip-filter[data-filter]").forEach((x) => x.classList.remove("active"));
        btn.classList.add("active");
        state.mailFilter = btn.dataset.filter;
        reloadMailsOnly();
      };
    });
    let searchTimer = null;
    document.getElementById("mailSearch").addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.mailSearch = e.target.value;
        reloadMailsOnly();
      }, 180);
    });
    document.getElementById("btnRefreshMails").onclick = () => loadAll(true, true);
    document.getElementById("btnResetSandbox").onclick = async () => {
      await api("/api/sandbox/reset", { method: "POST" });
      await loadAll(true);
      toast("Reset Sandbox sample inbox.", "success");
    };
    document.getElementById("btnClearMailSelection").onclick = () => {
      state.selectedMailIds.clear();
      renderMails();
    };

    // External file drop zone (.eml / .msg)
    const fileDz = document.getElementById("fileDropZone");
    const fileInp = document.getElementById("fileInputMail");
    fileDz.onclick = () => fileInp.click();
    fileInp.onchange = () => {
      if (fileInp.files && fileInp.files.length) {
        handleDroppedMailFiles(Array.from(fileInp.files), "");
        fileInp.value = "";
      }
    };
    fileDz.addEventListener("dragover", (e) => { e.preventDefault(); fileDz.classList.add("drag-over"); });
    fileDz.addEventListener("dragleave", () => fileDz.classList.remove("drag-over"));
    fileDz.addEventListener("drop", (e) => {
      e.preventDefault();
      fileDz.classList.remove("drag-over");
      if (e.dataTransfer.files && e.dataTransfer.files.length) {
        handleDroppedMailFiles(Array.from(e.dataTransfer.files), "");
      }
    });

    // Modal confirm buttons
    document.getElementById("btnConfirmDropRule").onclick = confirmDropRule;
    document.getElementById("btnSaveAdvRule").onclick = saveAdvancedRule;
    document.getElementById("btnConfirmMoveRule").onclick = confirmMoveRule;
    document.getElementById("selMoveRuleTarget").onchange = refreshMoveRulePreview;
    document.getElementById("inpMoveSinceDate").onchange = refreshMoveRulePreview;
    document.getElementById("chkMoveIncludeInbox").onchange = refreshMoveRulePreview;
  }

  bindGlobalEvents();
  loadAll(false);
})();
