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

  const SLOW_REQUEST_MS = 2500;
  let slowRequests = 0;

  /** Says that the app is working when an answer takes long, so waiting does not look like a hang. */
  function showWhenSlow() {
    let shown = false;
    const update = (by) => {
      slowRequests += by;
      document.getElementById("busyNote").classList.toggle("hidden", !slowRequests);
    };
    const timer = setTimeout(() => { shown = true; update(1); }, SLOW_REQUEST_MS);
    return () => {
      clearTimeout(timer);
      if (shown) update(-1);
    };
  }

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    const token = getToken();
    if (token) headers["X-MRS-Token"] = token;
    if (options.body && !(options.body instanceof FormData) && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const endWait = options.quiet ? () => {} : showWhenSlow(); // quiet: has its own progress display
    let resp;
    let data;
    try {
      resp = await fetch(path, { ...options, headers });
      data = await resp.json().catch(() => ({}));
    } finally {
      endWait();
    }
    if (!resp.ok) {
      const detail = typeof data.detail === "string" ? data.detail : (data.detail ? JSON.stringify(data.detail) : "");
      const err = new Error(detail || `HTTP Error ${resp.status}`);
      err.status = resp.status;
      throw err;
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
    sortTree: localStorage.getItem("mrs_sort_tree") !== "0",
    yamlTree: [],
    switchingSource: null,
    pickingStore: null, // store whose folder still has to be chosen
    pendingDrop: null,
    pendingMoveRule: null,
    advRuleTargetFolder: null,
    rescuedStoreFolders: [],
    attachIssue: null,
    undoing: new Set(), // run ids with an undo request in progress
    outlook: {
      status: null, statusError: "",
      phase: "idle", // idle | previewing | ready | applying | result | error
      preview: null, previewSeq: 0, result: null, error: "", notice: "",
      run: { phase: "idle" }, // idle | confirm | running | done
    },
    year: null,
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

  /** "a@x.com; Lan <b@x.com>, @y.com, invoice" -> one term each. A mail is shown when any term matches. */
  function searchTerms(text) {
    const terms = [];
    for (const part of (text || "").toLowerCase().split(/[;\n\r\t]+/)) {
      const named = [...part.matchAll(/<([^<>\s]+@[^<>\s]+)>/g)].map((m) => m[1]);
      terms.push(...(named.length ? named : part.split(",")));
    }
    return [...new Set(terms.map((t) => t.trim().replace(/^["']+|["']+$/g, "")).filter(Boolean))];
  }

  function mailMatchesTerm(m, term) {
    const sender = (m.sender_email || "").toLowerCase();
    if (/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(term)) return sender === term; // an@c.com must not find tuan@c.com
    if (/^@[^@\s]+\.[^@\s]+$/.test(term)) return sender.endsWith(term);
    return `${m.subject} ${sender} ${m.sender_name} ${m.body_preview}`.toLowerCase().includes(term);
  }

  function renderSearchInfo() {
    const terms = searchTerms(state.mailSearch);
    const bar = document.getElementById("mailSearchInfo");
    bar.classList.toggle("hidden", terms.length < 2);
    if (terms.length < 2) return;
    const missing = terms.filter((t) => !(state.full?.mails || []).some((m) => mailMatchesTerm(m, t)));
    const text = document.getElementById("mailSearchInfoText");
    text.textContent = `List of ${terms.length}: ${state.mails.length} email(s)${missing.length ? ` · ${missing.length} without mail` : ""}`;
    text.title = missing.length ? `No loaded email for:\n${missing.join("\n")}` : "";
    document.getElementById("btnSelectShownMails").disabled = !state.mails.length;
  }

  function filterLocalMails(allMails) {
    const terms = searchTerms(state.mailSearch);
    return (allMails || []).filter((m) => {
      const matched = Boolean(m.match_preview && m.match_preview.matched);
      if (state.mailFilter === "unmatched" && matched) return false;
      if (state.mailFilter === "matched" && !matched) return false;
      return !terms.length || terms.some((t) => mailMatchesTerm(m, t));
    });
  }

  // -------------------------------------------------------------------------
  // Data Loading & Full Render (1 single API call — zero COM contention!)
  // -------------------------------------------------------------------------
  async function loadAll(preserveSelection = true, forceRefresh = false) {
    try {
      let fullState;
      let seq;
      do { // an edit finished while this was loading: what came back may be older than the edit
        seq = editSeq;
        fullState = await api(`/api/state${forceRefresh ? "?refresh=true" : ""}`);
      } while (seq !== editSeq);
      applyState(fullState, preserveSelection);
    } catch (err) {
      toast(`Failed to load workspace: ${err.message}`, "error");
    }
  }

  const naturalOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

  function sortTree(nodes) {
    return (nodes || [])
      .map((n) => ({ ...n, children: sortTree(n.children) }))
      .sort((a, b) => naturalOrder.compare(a.name, b.name));
  }

  // Display only: the YAML order also decides which folder wins a tie, so sorting must not rewrite it
  function applyTreeOrder() {
    state.full.effective_doc.tree = state.sortTree ? sortTree(state.yamlTree) : state.yamlTree;
    const btn = document.getElementById("btnSortTree");
    btn.setAttribute("aria-pressed", String(state.sortTree));
    btn.textContent = state.sortTree ? "A→Z ✓" : "A→Z";
  }

  function applyState(fullState, preserveSelection = true) {
    state.full = fullState;
    state.yamlTree = fullState.effective_doc.tree || [];
    applyTreeOrder();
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
    if (fullState.status.connecting) return;
    loadOutlookStatus();
    followSource();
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
  const ALL_FOLDERS = "*";
  const SUBFOLDERS = "/*"; // path ending: this folder and everything below it
  const SOURCE_POLL_MS = 1200;
  const sourceFolderCache = new Map(); // store id -> { folders } | { loading } | { error }

  // Outlook gives every new PST the same name, in the language of Outlook
  const DEFAULT_PST_NAMES = ["outlook data file", "personal folders", "outlook 데이터 파일", "tệp dữ liệu outlook"];

  /** Name to show for a store (object or name). Names that do not tell files apart are shown with the file name. */
  function shownStoreName(store) {
    const all = state.full?.stores_info.stores || [];
    const s = typeof store === "string"
      ? all.find((x) => [x.name, x.file_path].some((v) => v && v.toLowerCase() === store.toLowerCase())) || { name: store }
      : store;
    const file = (s.file_path || "").split(/[\\/]/).pop();
    const name = s.name.toLowerCase();
    const unclear = DEFAULT_PST_NAMES.includes(name) || all.filter((x) => x.name.toLowerCase() === name).length > 1;
    return file && unclear ? `${file} (${s.name})` : s.name;
  }

  const shownSourceLabel = (sf) =>
    (sf.label || "").startsWith(sf.store) ? shownStoreName(sf.store) + sf.label.slice(sf.store.length) : sf.label;

  function currentSource() {
    if (state.switchingSource) return state.switchingSource; // the choice being loaded
    const fp = state.full.file_paths || {};
    return { store: fp.source_store_name || "", path: fp.source_folder_path || "Inbox" };
  }

  const readsManyFolders = (path) => path === ALL_FOLDERS || path.endsWith(SUBFOLDERS);
  const withoutSubfolders = (path) => (path.endsWith(SUBFOLDERS) ? path.slice(0, -SUBFOLDERS.length) : path);
  const shownFolderName = (path) => path.replace(/%2F/gi, "/").replace(/%5C/gi, "\\");

  function sourceLabel(path) {
    if (path === ALL_FOLDERS) return "All folders";
    return shownFolderName(withoutSubfolders(path)) + (path.endsWith(SUBFOLDERS) ? " + subfolders" : "");
  }

  /** <option>s for the source selects in the dialogs. The current source is always one of them, so saving keeps it. */
  function sourceOptionsHtml() {
    const cur = currentSource();
    const same = (sf) => sf.store.toLowerCase() === cur.store.toLowerCase() && sf.path.toLowerCase() === cur.path.toLowerCase();
    const list = [...(state.full.source_folders || [])];
    if (cur.store && !list.some(same)) list.push({ ...cur, label: `${cur.store} / ${sourceLabel(cur.path)}` });
    return list.map((sf) =>
      `<option value="${esc(sf.store)}||${esc(sf.path)}" ${same(sf) ? "selected" : ""}>${esc(shownSourceLabel(sf))}</option>`
    ).join("");
  }

  function renderSourcePickers() {
    const storeSel = document.getElementById("selQuickSourceInbox");
    const folderBtn = document.getElementById("btnSourceFolder");
    const subWrap = document.getElementById("sourceSubfolders");
    const cur = state.pickingStore ? { store: state.pickingStore, path: "" } : currentSource();
    const open = (state.full.stores_info.stores || []).filter((s) => s.status !== "error");
    // Outlook gives many PST files the same name; those are chosen by file path
    const choices = open.map((s) => {
      const twin = s.file_path && open.some((o) => o !== s && o.name.toLowerCase() === s.name.toLowerCase());
      return twin
        ? { id: s.file_path, label: shownStoreName(s) }
        : { id: s.name, label: shownStoreName(s), path: s.file_path };
    });
    const isCur = (c) => [c.id, c.path].some((v) => v && v.toLowerCase() === cur.store.toLowerCase());
    if (cur.store && !choices.some(isCur)) choices.unshift({ id: cur.store, label: cur.store });
    storeSel.disabled = folderBtn.disabled = !choices.length;
    if (!choices.length) {
      storeSel.innerHTML = `<option value="">📬 Default Inbox</option>`;
      folderBtn.querySelector(".source-folder-name").textContent = "";
      openSourceTree(false);
      subWrap.classList.add("hidden");
      return;
    }
    storeSel.innerHTML = choices.map((c) =>
      `<option value="${esc(c.id)}" ${isCur(c) ? "selected" : ""}>📬 ${esc(c.label)}</option>`).join("");

    const entry = sourceFolderCache.get(cur.store) || {};
    const folders = entry.folders || [];
    const inbox = (state.full.source_folders || []).find((sf) => sf.store.toLowerCase() === cur.store.toLowerCase())?.path;
    const chosen = withoutSubfolders(cur.path);
    const paths = [...folders];
    for (const p of [chosen === ALL_FOLDERS ? "" : chosen, inbox]) {
      if (p && !paths.some((x) => x.toLowerCase() === p.toLowerCase())) paths.unshift(p);
    }
    let label = sourceLabel(chosen);
    if (state.pickingStore) label = entry.folders ? "Choose a folder..." : "Loading folders...";
    folderBtn.querySelector(".source-folder-name").textContent = label;
    folderBtn.title = chosen && chosen !== ALL_FOLDERS ? shownFolderName(chosen) : "Folder to show mail from";
    folderBtn.dataset.value = chosen;
    renderSourceTree(cur.store, paths, chosen, entry);

    const hasChildren = chosen && folders.some((f) => f.toLowerCase().startsWith(`${chosen.toLowerCase()}/`));
    subWrap.classList.toggle("hidden", !hasChildren && !cur.path.endsWith(SUBFOLDERS));
    document.getElementById("chkSourceSubfolders").checked = cur.path.endsWith(SUBFOLDERS);
    loadSourceFolders(cur.store);
  }

  // Folder tree under the folder button. Only the way to the chosen folder is open at first.
  const sourceTreeOpened = new Map(); // store id -> Set of expanded paths (lower case)

  function renderSourceTree(store, paths, chosen, entry) {
    const box = document.getElementById("sourceTree");
    const known = new Set(paths.map((p) => p.toLowerCase()));
    const parentOf = (p) => {
      for (let at = p.lastIndexOf("/"); at > 0; at = p.lastIndexOf("/", at - 1)) {
        if (known.has(p.slice(0, at).toLowerCase())) return p.slice(0, at).toLowerCase();
      }
      return "";
    };
    const kids = new Map();
    for (const p of paths) {
      const up = parentOf(p);
      if (!kids.has(up)) kids.set(up, []);
      kids.get(up).push(p);
    }
    const opened = sourceTreeOpened.get(store) || new Set();
    if (entry.folders && !sourceTreeOpened.has(store)) {
      sourceTreeOpened.set(store, opened);
      for (let up = parentOf(chosen); up; up = parentOf(up)) opened.add(up);
      const top = kids.get("") || [];
      if (top.length === 1) opened.add(top[0].toLowerCase());
    }

    const row = (path, text, level, mark, expanded) => {
      const isChosen = path.toLowerCase() === chosen.toLowerCase();
      return `<div class="source-tree-row" role="treeitem" tabindex="-1" aria-level="${level}" aria-selected="${isChosen}"
        ${expanded === undefined ? "" : `aria-expanded="${expanded}"`} data-path="${esc(path)}"
        style="padding-left:${4 + (level - 1) * 14}px" title="${esc(path === ALL_FOLDERS ? text : shownFolderName(path))}"
        ><span class="chevron">${mark}</span><span class="source-tree-name">${esc(text)}</span></div>`;
    };
    const rows = [];
    const addRows = (up, level) => {
      for (const p of kids.get(up) || []) {
        const key = p.toLowerCase();
        const hasKids = kids.has(key);
        const expanded = hasKids ? opened.has(key) : undefined;
        rows.push(row(p, shownFolderName(up ? p.slice(up.length + 1) : p), level, hasKids ? (expanded ? "▾" : "▸") : "", expanded));
        if (expanded) addRows(key, level + 1);
      }
    };
    addRows("", 1);
    const note = entry.error ? `⚠ ${entry.error}` : (entry.loading ? "Loading folders..." : "");
    if (note) rows.push(`<div class="source-tree-note" role="none">${esc(note)}</div>`);
    rows.push(row(ALL_FOLDERS, "🗂 All folders (slow for large files)", 1, ""));

    const focused = box.contains(document.activeElement) ? document.activeElement.dataset.path : undefined;
    const scroll = box.scrollTop;
    box.innerHTML = rows.join("");
    box.scrollTop = scroll;
    if (focused !== undefined) focusSourceRow(focused);
  }

  function focusSourceRow(path) {
    const rows = [...document.querySelectorAll("#sourceTree .source-tree-row")];
    const row = rows.find((r) => r.dataset.path === path) || rows[0];
    if (row) row.focus();
  }

  function openSourceTree(open, focusInside = false) {
    const box = document.getElementById("sourceTree");
    const btn = document.getElementById("btnSourceFolder");
    box.classList.toggle("hidden", !open);
    btn.setAttribute("aria-expanded", String(open));
    if (!open) return;
    const chosen = box.querySelector('[aria-selected="true"]');
    if (chosen) chosen.scrollIntoView({ block: "nearest" });
    if (focusInside) focusSourceRow(chosen ? chosen.dataset.path : "");
  }

  function expandSourceRow(row, expand) {
    const store = state.pickingStore || currentSource().store;
    const opened = sourceTreeOpened.get(store) || new Set();
    sourceTreeOpened.set(store, opened);
    opened[expand ? "add" : "delete"](row.dataset.path.toLowerCase());
    renderSourcePickers();
  }

  function chooseSourceRow(row) {
    openSourceTree(false);
    document.getElementById("btnSourceFolder").focus();
    switchSource(state.pickingStore || currentSource().store, row.dataset.path);
  }

  function bindSourceTree() {
    const box = document.getElementById("sourceTree");
    const btn = document.getElementById("btnSourceFolder");
    btn.onclick = () => openSourceTree(box.classList.contains("hidden"), true);
    box.onclick = (e) => {
      const row = e.target.closest(".source-tree-row");
      if (!row) return;
      if (e.target.closest(".chevron") && row.hasAttribute("aria-expanded")) {
        row.focus();
        expandSourceRow(row, row.getAttribute("aria-expanded") !== "true");
      } else {
        chooseSourceRow(row);
      }
    };
    box.onkeydown = (e) => {
      const row = e.target.closest(".source-tree-row");
      if (!row) return;
      const rows = [...box.querySelectorAll(".source-tree-row")];
      const at = rows.indexOf(row);
      const expanded = row.getAttribute("aria-expanded"); // null without subfolders
      const level = Number(row.getAttribute("aria-level"));
      const go = (r) => r && r.focus();
      if (e.key === "ArrowDown") go(rows[at + 1]);
      else if (e.key === "ArrowUp") go(rows[at - 1]);
      else if (e.key === "Home") go(rows[0]);
      else if (e.key === "End") go(rows.at(-1));
      else if (e.key === "ArrowRight") {
        if (expanded === "false") expandSourceRow(row, true);
        else if (expanded === "true") go(rows[at + 1]);
      } else if (e.key === "ArrowLeft") {
        if (expanded === "true") expandSourceRow(row, false);
        else go(rows.slice(0, at).reverse().find((r) => Number(r.getAttribute("aria-level")) < level));
      } else if (e.key === "Enter" || e.key === " ") chooseSourceRow(row);
      else if (e.key === "Escape") { openSourceTree(false); btn.focus(); }
      else return;
      e.preventDefault();
    };
    document.addEventListener("mousedown", (e) => {
      if (!e.target.closest(".source-folder-picker")) openSourceTree(false);
    });
    // Tab moves on to the next control
    box.addEventListener("focusout", (e) => {
      if (e.relatedTarget && !e.relatedTarget.closest(".source-folder-picker")) openSourceTree(false);
    });
  }

  async function loadSourceFolders(store, refresh = false) {
    if (!store || sourceFolderCache.has(store) || !state.full.status.connected) return;
    sourceFolderCache.set(store, { loading: true });
    let entry;
    try {
      const res = await api(`/api/source-folders?store=${encodeURIComponent(store)}${refresh ? "&refresh=true" : ""}`);
      entry = { folders: res.folders || [] };
    } catch (err) {
      entry = { error: err.message }; // ↻ tries again
    }
    sourceFolderCache.set(store, entry);
    if ((state.pickingStore || currentSource().store) !== store) return;
    renderSourcePickers();
    if (state.pickingStore) renderMails();
  }

  /** A PST without an Inbox: list its folders first. Reading all of them can take minutes for a large file. */
  function pickStore(store) {
    state.selectedMailIds.clear();
    const info = (state.full.stores_info.stores || []).find((s) => s.name === store);
    const inbox = (state.full.source_folders || []).find((sf) => sf.store === store)?.path
      || (info && info.store_type !== "pst" ? "Inbox" : ""); // a mailbox always has one
    state.pickingStore = inbox ? null : store;
    if (inbox) {
      openSourceTree(false);
      return switchSource(store, inbox);
    }
    renderSourcePickers();
    openSourceTree(true);
    renderMails();
    return undefined;
  }

  async function switchSource(store, path) {
    const wanted = { store, path };
    const list = document.getElementById("mailList");
    state.selectedMailIds.clear();
    state.pickingStore = null;
    state.switchingSource = wanted;
    renderSourcePickers();
    list.setAttribute("aria-busy", "true");
    renderMails();
    let saved = false;
    await mutateAndReload(async () => {
      try {
        const res = await saveStorePolicy({ source_store: store, source_path: path });
        saved = true;
        return res;
      } finally {
        if (state.switchingSource === wanted) state.switchingSource = null;
      }
    });
    if (state.switchingSource) return; // another choice was made meanwhile
    list.removeAttribute("aria-busy");
    renderSourcePickers();
    renderMails();
    const problem = (state.full.warnings || []).find((w) => w.startsWith("Connector read warning"));
    if (problem) toast(problem, "error");
    else if (saved && !sourceIsLoading()) toast(`${(state.full.mails || []).length} email(s) from ${shownStoreName(store)} / ${sourceLabel(path)}`, "success");
  }

  function sourceIsLoading() {
    return Boolean(state.full.source_progress && !state.full.source_progress.finished);
  }

  function renderSourceProgress() {
    const bar = document.getElementById("sourceProgress");
    const pr = state.pickingStore || state.switchingSource ? null : state.full.source_progress;
    bar.classList.toggle("hidden", !pr || (pr.finished && !pr.error));
    if (!pr) return;
    bar.textContent = pr.finished
      ? `⚠ ${pr.error}`
      : pr.paused ? "Reading is paused while Outlook creates folders, moves mail or runs rules."
      : pr.step === "details" ? "Opening mails to check rules on their content..."
      : pr.total === 1 ? "Reading mail from Outlook... You can keep working."
      : (pr.total ? `Reading folders: ${pr.done} of ${pr.total}. Newest mail so far is shown.` : "Looking up folders...");
  }

  let sourcePollTimer = null;
  function followSource() {
    clearTimeout(sourcePollTimer);
    if (!sourceIsLoading()) return;
    sourcePollTimer = setTimeout(async () => {
      const seq = editSeq;
      try {
        const full = await api("/api/state?reuse=true");
        // An edit or a new source brings its own, newer state
        if (seq === editSeq && !editsPending && !state.switchingSource) {
          for (const key of ["mails", "dry_run", "source_progress", "warnings"]) state.full[key] = full[key];
          renderWarnings();
          state.mails = filterLocalMails(state.full.mails);
          renderMails(mailStats());
          // Redrawing would interrupt typing or dragging in the tree
          if (!state.dragPayload && !state.renamingFolderPath && state.addingSubfolderUnder === null) renderTree();
          renderDryRunTab();
        }
      } catch { /* tried again below */ }
      followSource();
    }, SOURCE_POLL_MS);
  }

  function mailStats() {
    return {
      total: (state.full.mails || []).length,
      filtered: state.mails.length,
      matched_count: state.full.dry_run.matched_count,
      unmatched_count: state.full.dry_run.unmatched_count,
    };
  }

  function renderTopbar() {
    const { status, stores_info } = state.full;
    const dot = document.getElementById("connectorDot");
    const lbl = document.getElementById("connectorLabel");
    dot.className = "dot" + (status.connected ? (status.connector === "sandbox" ? " warn" : "") : (status.connecting ? " warn" : " err"));
    lbl.textContent = status.connector === "sandbox"
      ? "Sandbox Demo (Sample Data)"
      : (status.connected ? "Outlook Classic (Real Data)" : (status.connecting ? "Connecting to Outlook..." : "Outlook Classic (Not Connected)"));

    document.getElementById("btnResetSandbox").classList.toggle("hidden", status.connector !== "sandbox");
    // These need the list of data files, which is not known yet
    if (status.connecting || state.waitingForOutlook) {
      for (const id of ["btnGrabSelected", "btnApplyOutlook", "btnSplitByYear", "btnCleanup", "btnDryRun", "btnOpenStoreModal", "btnOpenSettingsModal", "btnStorePill"]) {
        document.getElementById(id).disabled = Boolean(status.connecting);
      }
      state.waitingForOutlook = Boolean(status.connecting);
    }

    const fp = state.full.file_paths || {};
    const activeStore = (stores_info.stores || []).find((s) => s.is_active)
      || stores_info.policy.active_store
      || { name: "No Store Selected", file_path: "", size_gb: 0, max_size_gb: 15, usage_pct: 0, status: "ok" };

    const activePath = activeStore.file_path || fp.active_store_file_path || "";
    document.getElementById("activeStoreName").textContent = (activeStore.name && shownStoreName(activeStore)) || "No Store Selected";
    const pathEl = document.getElementById("activeStorePath");
    pathEl.textContent = activePath || (status.connector === "outlook_com" ? "Click to choose target .pst" : "");
    pathEl.title = activePath || "";
    document.getElementById("btnStorePill").title = activePath
      ? `Target Store: ${shownStoreName(activeStore)}\nFile: ${activePath}\nClick to manage PST stores & rotation`
      : "Manage PST Stores, monitor size, and rotate yearly or on error";

    // Column 1: where the emails come from (any open store and folder) + exact .ost/.pst source file path
    renderSourcePickers();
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

    if (status.connector === "outlook_com" && !status.connected && !status.connecting) {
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
        resetConnectorState();
        await loadAll(false);
        toast("Switched to isolated Sandbox Demo (data_sandbox/).", "info");
      };
      return;
    }

    const active = (stores_info.stores || []).find((s) => s.is_active);
    const alerts = (state.full.warnings || []).map((text) => ({ text }));
    if (active && active.status === "error") {
      alerts.unshift({ text: `🚨 Active store '${active.name}' reported a read/write error! Click "Stores & Rescue" to rotate to a new PST.` });
    }
    alerts.push(...storeReminders());

    if (!alerts.length) {
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");
    banner.innerHTML = `<span>${esc(alerts[0].text)}</span>
      <button class="btn btn-xs btn-secondary" id="btnBannerRotate">Open Store Manager</button>`;
    document.getElementById("btnBannerRotate").onclick = () => openStoreModal("store-overview", alerts[0].reason || "");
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

    renderSearchInfo();
    renderSourceProgress();

    const selBar = document.getElementById("mailSelectionBar");
    if (state.selectedMailIds.size > 0) {
      selBar.classList.remove("hidden");
      document.getElementById("selectedMailCount").textContent =
        `${state.selectedMailIds.size} selected — drag onto a folder`;
    } else {
      selBar.classList.add("hidden");
    }

    if (state.pickingStore || state.switchingSource || (!state.mails.length && sourceIsLoading())) {
      const entry = sourceFolderCache.get(state.pickingStore) || {};
      const text = !state.pickingStore ? "Reading mail from Outlook..."
        : (entry.folders ? "Choose a folder above to show its mail." : (entry.error || "Loading the folder list..."));
      list.innerHTML = `<div class="empty-state"><div class="empty-icon">📂</div><p>${esc(text)}</p></div>`;
      return;
    }

    if (!state.mails.length) {
      if (state.full?.status.connecting) {
        list.innerHTML = `<div class="empty-state"><div class="empty-icon">📂</div><p>Connecting to Outlook...</p><p class="muted" style="font-size:12px;">You can already edit the folder tree.</p></div>`;
        return;
      }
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
      list.innerHTML = `<div class="empty-state"><div class="empty-icon">📭</div><p>${(state.full?.mails || []).length ? "No emails match the current filter." : "No emails in this folder."}</p></div>`;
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
          ${readsManyFolders(currentSource().path) ? `<span class="badge badge-muted" title="Folder this email is in">📁 ${esc(shownFolderName(m.folder_path))}</span>` : ""}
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
        showEdit(res);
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
            <button id="btnEmptyImportYaml" class="btn btn-sm btn-secondary" style="justify-content:center;">📥 Import Shared YAML File</button>
          </div>
        </div>
      `;
      document.getElementById("btnEmptyScanPst").onclick = () => openStoreModal("store-rescue");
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
          <span class="rule-state-slot" data-rule-state="${esc(path)}">${state.outlook.status?.supported === false ? "" : ruleStateBadge(outlookFolderState(path))}</span>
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
        await openDropRuleBuilder(payload.mailIds, path, [], { direct: true });
      } else if (payload.type === "rule") {
        if (payload.sourcePath.toLowerCase() === path.toLowerCase()) return;
        openMoveRuleModal(payload.sourcePath, payload.ruleId, path);
      } else if (payload.type === "folder") {
        if (payload.folderPath.toLowerCase() === path.toLowerCase()) return;
        await moveFolder(payload.folderPath, path);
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
  // Column 3: Inspector, Match Preview, History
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
    let compileSummaryText = "Matches ANY condition below";
    if (folderPlan && node.rules.length > 0) {
      const parts = [];
      if (folderPlan.native_rule_count > 0) {
        parts.push(
          `${folderPlan.native_rule_count} Outlook rule${folderPlan.native_rule_count > 1 ? "s" : ""}`
          + (folderPlan.consolidated_conditions > folderPlan.native_rule_count
            ? ` (${folderPlan.consolidated_conditions} merged)`
            : "")
        );
      }
      if (folderPlan.runner_only_count > 0) {
        parts.push(`${folderPlan.runner_only_count} not supported by Outlook`);
      }
      compileSummaryText = `Matches ANY condition below · Becomes: ${parts.join(" + ")}`;
    }
    const matchedItems = (state.full.dry_run.items || []).filter(
      (it) => it.matched && it.primary_hit && it.primary_hit.folder_path.toLowerCase() === path.toLowerCase()
    );

    const rulesHtml = node.rules.length
      ? node.rules.map((r) => {
          const c = compatMap.get(`${path}::${r.id}`);
          const compatBadge = c && c.compatible
            ? `<span class="badge badge-ok" title="${esc(c.reason)}">✓ Works in Outlook</span>`
            : `<span class="badge badge-muted" title="${esc(c ? c.reason : "")}">⊘ Not supported by Outlook</span>`;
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
                <button class="btn btn-xs btn-secondary" data-move-rule="${esc(r.id)}" title="Move this rule to another folder">⇄ Move</button>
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
        <div id="inspectorRuleState" data-folder="${esc(path)}" style="margin-bottom:8px;"></div>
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
          ${node.actions.mark_read ? `<label class="checkbox-row" title="Outlook does not let programs create rules that mark mail as read. Untick this and save, so the rules of this folder can be applied."><input id="chkActMarkRead" type="checkbox" checked /> Mark as read (⊘ not supported by Outlook)</label>` : ""}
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

    renderInspectorRuleState();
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
            mark_read: Boolean(document.getElementById("chkActMarkRead")?.checked),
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

    const unsupported = state.full.native_plan?.runner_only_rules || [];
    const unsupportedKeys = new Set(unsupported.map((u) => `${u.folder_path}::${u.rule_id}`));
    const unsupportedHtml = unsupported.length
      ? `
      <div class="card">
        <div class="card-title"><span>Rules Outlook cannot run</span><span class="badge badge-warn">${unsupported.length}</span></div>
        <div class="muted" style="font-size:12px;margin-bottom:6px;">These rules stay in your YAML but do nothing until you replace them. Open the folder, remove the rule and add one that Outlook supports.</div>
        <table class="data-table">
          <thead><tr><th scope="col">Rule</th><th scope="col">Reason</th></tr></thead>
          <tbody>${unsupported.map((u) => `
            <tr>
              <td class="wrap-anywhere"><button class="btn btn-xs btn-secondary" data-open-folder="${esc(u.folder_path)}">📁 ${esc(u.folder_path)}</button><br/>${esc(u.rule_label)}</td>
              <td>${esc(u.reason)}</td>
            </tr>`).join("")}
          </tbody>
        </table>
      </div>`
      : "";

    const rowsHtml = (dr.items || []).map((it) => {
      const skipped = it.matched && unsupportedKeys.has(`${it.primary_hit.folder_path}::${it.primary_hit.rule_id}`);
      const dest = it.matched
        ? `<strong>${esc(it.primary_hit.target_folder_path)}</strong><br/><span class="muted">${esc(it.primary_hit.rule_label)}</span>${skipped ? `<br/><span class="badge badge-muted">⊘ Outlook cannot run this rule</span>` : ""}`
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
      ${unsupportedHtml}
      <div class="card">
        <div class="card-title">
          <span>Match Preview (Target Store: ${esc(dr.active_store)})</span>
        </div>
        <div class="muted" style="font-size:12px;margin-bottom:6px;">Nothing is moved here. Outlook files new mail after you click <strong>Apply to Outlook</strong>.</div>
        <table class="data-table">
          <thead><tr><th>Email</th><th>Destination</th></tr></thead>
          <tbody>${rowsHtml || `<tr><td colspan="2" class="muted">No emails found.</td></tr>`}</tbody>
        </table>
      </div>
    `;
    el.querySelectorAll("[data-open-folder]").forEach((btn) => {
      btn.onclick = () => {
        state.selectedFolderPath = btn.dataset.openFolder;
        expandAncestors(btn.dataset.openFolder);
        renderTree();
        renderInspector();
        switchRightTab("inspector");
      };
    });
  }

  function renderHistoryTab() {
    const el = document.getElementById("historyContainer");
    const runs = state.full.recent_runs || [];
    if (!runs.length) {
      el.innerHTML = `<div class="empty-state"><div class="empty-icon">📜</div><p>No history yet. Mail moved by <strong>📅 Split by Year</strong> or <strong>🧹 Clean Up</strong> appears here and can be undone.</p></div>`;
      return;
    }

    el.innerHTML = runs.map((r) => `
      <div class="card">
        <div class="card-title">
          <span>${esc(r.timestamp)}</span>
          <span class="badge ${r.status === "undone" ? "badge-muted" : (r.status === "stopped" ? "badge-warn" : "badge-ok")}">${esc(r.status)}</span>
        </div>
        <div style="font-size:12px;margin-bottom:4px;">
          <strong>${esc(r.source_folder)}</strong>
        </div>
        <div style="font-size:12px;margin-bottom:8px;">
          Moved <strong>${r.total_moved}</strong> / ${r.total_scanned} email(s) → Store <code>${esc(r.active_store)}</code>
        </div>
        ${r.status !== "undone" && r.total_moved > 0
          ? `<button class="btn btn-sm btn-secondary" data-undo-run="${esc(r.run_id)}" ${state.undoing.has(r.run_id) ? "disabled" : ""}>${state.undoing.has(r.run_id) ? "Undoing... this can take a while" : "↩ Undo This Run"}</button>`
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
    if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
    return `${(n / 1024 ** 3).toFixed(2)} GB`;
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
  const SENDER_OPTIONS = ["exact_sender", "common_sender", "distinct_senders"];

  /** The suggested sender rule, or null when a sender has no usable address and the user has to choose. */
  function senderOption(options) {
    const opt = options.find((o) => SENDER_OPTIONS.includes(o.key));
    const usable = opt?.rules.length && opt.rules.every((r) =>
      [...(r.all || []), ...(r.any || [])].every((a) => String(a.value).includes("@")));
    return usable ? opt : null;
  }

  /** Mail dropped on a folder: add its sender right away. The toast leads to the other conditions. */
  async function addSenderRule(pd, opt) {
    const path = pd.targetFolderPath;
    const ruleIds = () => (findTreeNode(state.full.effective_doc.tree, path)?.rules || []).map((r) => r.id);
    let before = [];
    let saved = false;
    await mutateAndReload(async () => {
      before = ruleIds();
      const res = await api("/api/tree/rule", {
        method: "POST",
        body: JSON.stringify({ folder_path: path, rules: opt.rules }),
      });
      saved = true;
      return res;
    }, "", path);
    if (!saved) return;
    pd.replaceIds = ruleIds().filter((id) => !before.includes(id));
    const who = opt.rules.length === 1 ? ruleChipLabel(opt.rules[0]) : `${opt.rules.length} senders`;
    toast(
      pd.replaceIds.length ? `Mail from ${who} → '${path}'` : `'${path}' already has ${who}`,
      pd.replaceIds.length ? "success" : "info",
      { label: "Other conditions...", onClick: () => showDropModal(pd) },
    );
  }

  async function openDropRuleBuilder(mailIds, targetFolderPath, inlineMails = [], { direct = false } = {}) {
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

      const pd = {
        targetFolderPath,
        mails: dropped,
        options,
        selectedKey: defaultOpt.key,
        replaceIds: [], // rules the drop already added; another choice replaces them
      };
      const sender = direct ? senderOption(options) : null;
      if (sender) {
        state.selectedMailIds.clear();
        await addSenderRule(pd, sender);
      } else {
        showDropModal(pd);
      }
    } catch (err) {
      toast(`Rule inference failed: ${err.message}`, "error");
    }
  }

  function showDropModal(pd) {
    const dropped = pd.mails;
    state.pendingDrop = pd;
    document.getElementById("dropModalSubtitle").textContent =
      `Dropped ${dropped.length} email(s) onto '${pd.targetFolderPath}'`;

    document.getElementById("dropMailPreview").innerHTML = dropped.slice(0, 4).map((m) =>
      `<div>✉ <strong>${esc(m.subject)}</strong> <span class="muted">(${esc(m.sender_email)})</span></div>`
    ).join("") + (dropped.length > 4 ? `<div class="muted">...and ${dropped.length - 4} more</div>` : "");

    renderDropOptions();
    openModal("dropRuleModal");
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
    if (pd.replaceIds.length && SENDER_OPTIONS.includes(chosen.key)) return; // the drop already added it
    state.selectedMailIds.clear();
    const targetPath = chosen.kind === "create_subfolder"
      ? `${pd.targetFolderPath}/${chosen.subfolder_name}`
      : pd.targetFolderPath;
    expandAncestors(targetPath);
    await mutateAndReload(async () => {
      let res = await api("/api/tree/rule", {
        method: "POST",
        body: JSON.stringify({
          folder_path: pd.targetFolderPath,
          rules: chosen.rules,
          create_subfolder: chosen.kind === "create_subfolder" ? chosen.subfolder_name : null,
        }),
      });
      for (const id of pd.replaceIds) {
        res = await api("/api/tree/rule", {
          method: "DELETE",
          body: JSON.stringify({ folder_path: pd.targetFolderPath, rule_id: id }),
        });
      }
      return res;
    }, `Rule added to '${targetPath}'`, targetPath);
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
          await openDropRuleBuilder([], targetFolderPath, res.mails, { direct: true });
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
  function setUndoing(runId, busy) {
    if (busy) state.undoing.add(runId);
    else state.undoing.delete(runId);
    if (state.full) renderHistoryTab();
  }

  async function undoRun(runId) {
    if (state.undoing.has(runId)) return null;
    setUndoing(runId, true);
    try {
      const res = await api(`/api/execute/undo/${encodeURIComponent(runId)}`, { method: "POST" });
      await loadAll(true);
      const failed = (res.failed || []).length;
      toast(
        `Undid ${res.restored} email(s).` + (failed ? ` ${failed} could not be undone: ${res.failed[0]}` : ""),
        failed ? "warning" : "success"
      );
      return res;
    } catch (err) {
      // No status means no answer arrived: the server may well be working on it
      toast(
        err.status
          ? `Undo failed: ${err.message}`
          : "Lost contact during the undo. It may still be running. Refresh the page and check History before you try again.",
        err.status ? "error" : "warning"
      );
      return err.status ? null : { unknown: true };
    } finally {
      setUndoing(runId, false);
    }
  }

  // -------------------------------------------------------------------------
  // Store Lifecycle, Rotation & Rescue Modal
  // -------------------------------------------------------------------------
  function openStoreModal(initialSubtab = "store-overview", rotateReason = "") {
    renderStoreOverviewTab();
    renderStoreRescueTab();
    renderStoreNativeTab();
    switchModalSubtab("storeModal", initialSubtab);
    openModal("storeModal");
    if (rotateReason) {
      document.getElementById("selRotateReason").value = rotateReason;
      const nameInput = document.getElementById("inpRotateName");
      nameInput.scrollIntoView({ block: "center" });
      nameInput.focus();
    }
  }

  function renderStoreOverviewTab() {
    const el = document.getElementById("subtab-store-overview");
    const info = state.full.stores_info;
    const cfg = state.full.storage_config;
    const isSandbox = state.full.status.connector === "sandbox";

    const storeCards = (info.stores || []).map((s) => {
      const barCls = s.status === "error" || s.status === "over_limit" ? "err" : (s.status === "warning_size" ? "warn" : "");
      return `
        <div class="store-card ${s.is_active ? "active" : ""} ${s.status === "error" ? "error" : ""}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div>
              <strong>${s.store_type === "pst" ? "📦" : "📬"} ${esc(shownStoreName(s))}</strong>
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

    const srcOptions = sourceOptionsHtml();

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
              ? `<div class="action-row">
                  <button class="btn btn-xs btn-primary" data-attach-disk-pst="${esc(p.file_path)}" data-attach-disk-name="${esc(p.name)}">📎 Attach</button>
                  <button class="btn btn-xs btn-secondary" data-attach-disk-pst="${esc(p.file_path)}" data-attach-disk-name="${esc(p.name)}" data-attach-active="1" title="New mail will go to this PST">Attach &amp; Set Active</button>
                </div>`
              : `<span class="muted" style="font-size:11px;">Mounted</span>`}
          </div>
        `).join("")
      : `<div class="muted" style="font-size:12px;">No <code>.pst</code> files found yet in <code>${esc(info.policy.base_dir || "D:\\MailArchive")}</code>.</div>`;

    el.innerHTML = `
      ${storeNoticesHtml()}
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
            <span class="muted" style="font-size:12px;flex:1;">Outlook rules keep using the old PST until you click Apply to Outlook.</span>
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
              Remind me when a new year starts
            </label>
          </div>
          <div style="text-align:right;">
            <button id="btnSaveStorePolicy" class="btn btn-sm btn-primary">Save Policy</button>
          </div>
        </div>
      </div>
    `;

    bindStoreNotices(el, renderStoreOverviewTab);

    el.querySelectorAll("[data-set-active-store]").forEach((btn) => {
      btn.onclick = async () => {
        await mutateAndReload(() => saveStorePolicy({
          active_store_name: btn.dataset.setActiveStore,
          active_store_path: btn.dataset.setActivePath || null,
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
        if (setActive) state.attachIssue = null;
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
      btn.onclick = () => doAttachPst(btn.dataset.attachDiskPst, btn.dataset.attachDiskName, btn.dataset.attachActive === "1");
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
      await mutateAndReload(() => saveStorePolicy({
        me: document.getElementById("inpPolicyMe").value,
        base_dir: document.getElementById("inpPolicyBaseDir").value,
        max_size_gb: parseFloat(document.getElementById("inpPolicyMaxGb").value || "15"),
        naming_pattern: document.getElementById("inpPolicyNaming").value,
        rotate_yearly: document.getElementById("chkPolicyYearly").checked,
        source_store: sStore,
        source_path: sPath,
      }), "Saved local storage policy.");
      renderStoreOverviewTab();
      if (state.attachIssue) el.querySelector(".conflict-item").scrollIntoView({ block: "center" });
    };
  }

  function renderStoreRescueTab() {
    const el = document.getElementById("subtab-store-rescue");
    const stores = state.full.stores_info.stores || [];
    const storeOpts = stores.map((s) => `<option value="${esc(s.name)}">${esc(shownStoreName(s))} (${esc(s.store_type.toUpperCase())})</option>`).join("");

    el.innerHTML = `
      <div class="card">
        <div class="card-title"><span>Scan Folder Tree from an Old PST Store → Import into YAML</span></div>
        <div class="quick-add-row">
          <select id="selRescueStore" aria-label="Store to scan">${storeOpts}</select>
          <button id="btnScanOldFolders" class="btn btn-sm btn-secondary">Scan Folders</button>
          <button id="btnImportOldFolders" class="btn btn-sm btn-primary">Import into YAML</button>
        </div>
        <div id="rescueFoldersPreview" style="margin-top:10px;"></div>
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
  }

  function renderStoreNativeTab() {
    const el = document.getElementById("subtab-store-native");
    el.innerHTML = `
      <div class="card">
        <div class="card-title"><span>Outlook rules are in their own window now</span></div>
        <p style="font-size:12.5px;margin-top:0;">
          Preview the changes and apply your folder rules there. Rules you made yourself in Outlook are never changed or shown.
        </p>
        <div id="outlookPointerStatus" style="margin-bottom:10px;">${outlookSummaryHtml()}</div>
        <button type="button" id="btnPointerApplyOutlook" class="btn btn-sm btn-primary">Open Apply to Outlook</button>
      </div>
    `;
    document.getElementById("btnPointerApplyOutlook").onclick = () => {
      closeModal("storeModal");
      openOutlookRulesModal();
    };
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
        showEdit(res);
        toast(`Imported +${res.diff.new_rules_count} rule(s) and provisioned ${res.provisioned_folders.length} folder(s).`, "success");
        if (res.provision_error) toast(`The rules are saved, but folders were not created in the PST: ${res.provision_error}`, "warning");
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
        showEdit(await api("/api/yaml", {
          method: "PUT",
          body: JSON.stringify({ yaml_text: document.getElementById("txtRawYamlEditor").value }),
        }));
        toast("YAML saved successfully.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };
  }

  // -------------------------------------------------------------------------
  // Move Rule & Retroactive Mail Migration Modal
  // -------------------------------------------------------------------------
  function openMoveRuleModal(sourcePath, ruleId, initialTargetPath = "") {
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
    };

    const sel = document.getElementById("selMoveRuleTarget");
    sel.innerHTML = flat.map((x) =>
      `<option value="${esc(x.path)}" ${x.path.toLowerCase() === targetPath.toLowerCase() ? "selected" : ""}>${esc(x.path)}</option>`
    ).join("");
    const rule = findTreeNode(state.full.effective_doc.tree, sourcePath)?.rules.find((r) => r.id === ruleId);
    document.getElementById("moveRuleSubtitle").textContent =
      `${rule ? `Rule '${ruleChipLabel(rule)}'` : "Rule"} in '${sourcePath}'`;
    openModal("moveRuleModal");
  }

  async function confirmMoveRule() {
    const pm = state.pendingMoveRule;
    if (!pm) return;
    pm.targetPath = document.getElementById("selMoveRuleTarget").value;
    closeModal("moveRuleModal");

    await mutateAndReload(() => api("/api/tree/rule/move", {
      method: "POST",
      body: JSON.stringify({
        source_path: pm.sourcePath,
        rule_id: pm.ruleId,
        target_path: pm.targetPath,
      }),
    }), `Moved rule to '${pm.targetPath}'. Click Apply to Outlook to use it for new mail.`, pm.targetPath);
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
    const stores = info.stores || [];

    const curSrcStore = cfg.source_folders?.[0]?.store || "";
    const srcOptions = sourceOptionsHtml();

    const curActiveName = info.policy.active_store?.name || "";
    const curActivePath = info.policy.active_store?.path || "";
    const pstCandidates = stores.filter((s) => s.status !== "error" && s.store_type === "pst");
    const ostCandidates = stores.filter((s) => s.status !== "error" && s.store_type !== "pst");

    const buildOpt = (s) => {
      const selected = (curActivePath && s.file_path && s.file_path.toLowerCase() === curActivePath.toLowerCase())
        || (!curActivePath && s.name.toLowerCase() === curActiveName.toLowerCase());
      const loc = s.file_path ? ` — ${s.file_path}` : "";
      return `<option value="${esc(s.name)}||${esc(s.file_path || "")}" ${selected ? "selected" : ""}>${esc(shownStoreName(s))} [${esc(s.store_type.toUpperCase())}]${esc(loc)}</option>`;
    };

    let storeOptions = "";
    if (pstCandidates.length) {
      storeOptions += `<optgroup label="Local PST Archive Files (Recommended)">${pstCandidates.map(buildOpt).join("")}</optgroup>`;
    }
    if (ostCandidates.length) {
      storeOptions += `<optgroup label="Mail Account (.ost — Server Synced)">${ostCandidates.map(buildOpt).join("")}</optgroup>`;
    }

    const activeIsOst = ostCandidates.some((s) => s.is_active);

    const warnPct = Math.round((info.policy.warn_ratio ?? 0.85) * 100);
    const inboxLimit = cfg.inbox_limit || 100;

    el.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:14px;">
        ${storeNoticesHtml()}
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
            ${activeIsOst ? `<div class="conflict-item warning" style="margin:0;">⚠ Currently targeting your IMAP/Exchange <code>.ost</code> account instead of a local <code>.pst</code> file. Click <strong>Create &amp; Attach PST in this folder</strong>, or select an existing <code>.pst</code> store above and save.</div>` : ""}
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
              Remind me when a new year starts (a PST for the new year is created only when you ask)
            </label>
            <label class="checkbox-row">
              <input id="setAutoAttachPst" type="checkbox" ${info.policy.auto_attach_pst !== false ? "checked" : ""} />
              Re-attach the target <code>.pst</code> to Outlook if the file exists but is not open
            </label>
            <label class="checkbox-row">
              <input id="setAutoCreatePst" type="checkbox" ${info.policy.auto_create_pst !== false ? "checked" : ""} />
              Create this year's <code>.pst</code> automatically when no PST is the target yet (untick to file into a mailbox)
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

    bindStoreNotices(el, renderSettingsModal);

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
        const polRes = await saveStorePolicy({
          base_dir: baseDir,
          naming_pattern: naming,
          display_pattern: displayPat,
          auto_attach_pst: true,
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
        state.attachIssue = null;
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
      auto_create_pst: document.getElementById("setAutoCreatePst").checked,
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
      const saveRes = await saveStorePolicy(payload);
      await loadAll(true, true);
      if (!saveRes.auto_attach_error) closeModal("settingsModal");
      if (saveRes.auto_attach_error) {
        // Stay open: the problem and its fix are shown at the top of the window
        renderSettingsModal();
        document.getElementById("settingsModalBody").scrollTop = 0;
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
    ["advLabel", "advFrom", "advSubject", "advToCc", "advExceptSubject"].forEach(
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
    const toCcVal = document.getElementById("advToCc").value.trim();
    const excVal = document.getElementById("advExceptSubject").value.trim();

    if (label) ruleObj.label = label;
    if (fromVal) {
      if (fromVal.startsWith("@") || fromVal.startsWith("$")) ruleObj.from_domain = fromVal;
      else ruleObj.from = fromVal;
    }
    if (subjVal) ruleObj.subject = subjVal;
    if (toCcVal) ruleObj.to_cc = toCcVal;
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
  // Outlook Rules: status badges, preview, apply, run on existing mail
  // -------------------------------------------------------------------------
  const RULE_STATES = {
    applied: { icon: "✓", label: "In Outlook", cls: "badge-ok", help: "Outlook files new mail into this folder." },
    pending: { icon: "●", label: "Not applied", cls: "badge-primary", help: "The latest rules are not in Outlook yet. Click Apply to Outlook." },
    modified: { icon: "✎", label: "Modified in Outlook", cls: "badge-warn", help: "This rule was edited, moved or deleted in Outlook. Applying overwrites that." },
    unsupported: { icon: "⊘", label: "Unsupported", cls: "badge-muted", help: "Outlook cannot run the conditions of this folder." },
  };

  const plural = (n, one, many = `${one}s`) => `${Number(n || 0).toLocaleString("en-US")} ${Number(n) === 1 ? one : many}`;
  const countOf = (v) => (Array.isArray(v) ? v.length : Number(v || 0));
  const listHtml = (items) => `<ul class="plain-list">${items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
  const noteHtml = (kind, html, role = "") => `<div class="conflict-item ${kind}"${role ? ` role="${role}"` : ""}>${html}</div>`;

  let outlookStatusPromise = null;
  let outlookStatusAgain = false;

  // Runs beside the page: a slow or failing Outlook must never block or break the workspace
  function loadOutlookStatus() {
    if (outlookStatusPromise) {
      outlookStatusAgain = true;
      return outlookStatusPromise;
    }
    const run = async () => {
      do {
        outlookStatusAgain = false;
        try {
          state.outlook.status = await api("/api/outlook-rules/status");
          state.outlook.statusError = "";
        } catch (err) {
          state.outlook.status = null;
          state.outlook.statusError = err.message;
        }
      } while (outlookStatusAgain);
      outlookStatusPromise = null;
      renderOutlookStatusParts();
    };
    outlookStatusPromise = run();
    return outlookStatusPromise;
  }

  function outlookFolderState(folderPath) {
    const want = (folderPath || "").toLowerCase();
    return (state.outlook.status?.folders || []).find((f) => (f.folder_path || "").toLowerCase() === want) || null;
  }

  function outlookFoldersIn(stateName) {
    return (state.outlook.status?.folders || []).filter((f) => f.state === stateName);
  }

  function ruleStateBadge(folder) {
    const def = folder && RULE_STATES[folder.state];
    if (!def) return "";
    const skipped = (folder.unsupported || []).map((u) => `${u.rule_label}: ${u.reason}`);
    const title = [def.help, ...(skipped.length ? ["Not in Outlook:", ...skipped] : [])].join("\n");
    const partial = skipped.length && folder.state !== "unsupported"
      ? `<span class="badge badge-warn" title="${esc(title)}">⚠ ${skipped.length} not in Outlook</span>`
      : "";
    return `<span class="badge ${def.cls}" title="${esc(title)}">${def.icon} ${def.label}</span>${partial}`;
  }

  // Patches badges in place: re-rendering the tree would commit or drop an inline rename in progress
  function renderOutlookStatusParts() {
    const { status } = state.outlook;
    const supported = Boolean(status && status.supported !== false);

    const waiting = supported ? outlookFoldersIn("pending").length : 0;
    const modified = supported ? outlookFoldersIn("modified").length : 0;
    const stale = supported ? (status.stale_rules || []).length : 0;
    // A deleted folder has no row of its own, but its Outlook rule still files mail until the next apply
    const count = waiting + modified || stale;
    const badge = document.getElementById("applyOutlookBadge");
    badge.textContent = count || "";
    badge.classList.toggle("hidden", !count);
    const parts = [
      waiting ? `${plural(waiting, "folder")} not applied` : "",
      modified ? `${plural(modified, "folder")} modified in Outlook` : "",
      stale ? `${plural(stale, "old rule")} to remove` : "",
    ].filter(Boolean);
    const btn = document.getElementById("btnApplyOutlook");
    btn.title = parts.length
      ? `Waiting: ${parts.join(", ")}`
      : "Write your folder rules to Outlook, so Outlook itself files new mail";
    btn.setAttribute("aria-label", parts.length ? `Apply to Outlook. Waiting: ${parts.join(", ")}` : "Apply to Outlook");

    document.querySelectorAll("[data-rule-state]").forEach((slot) => {
      slot.innerHTML = supported ? ruleStateBadge(outlookFolderState(slot.dataset.ruleState)) : "";
    });
    renderInspectorRuleState();

    const banner = document.getElementById("outlookRulesBanner");
    const showBanner = supported && status.target_store_changed === true;
    banner.classList.toggle("hidden", !showBanner);
    banner.innerHTML = showBanner
      ? `<span>⚠ Outlook rules still file new mail into the previous PST. Apply them again to use <strong>${esc(status.target_store || "the active store")}</strong>.</span>
         <button type="button" id="btnBannerApplyOutlook" class="btn btn-xs btn-primary">Review &amp; Apply</button>`
      : "";
    if (showBanner) document.getElementById("btnBannerApplyOutlook").onclick = openOutlookRulesModal;

    if (document.getElementById("outlookPointerStatus")) renderStoreNativeTab();
    renderOutlookModalStatus();
    renderRunNow();
  }

  function renderInspectorRuleState() {
    const slot = document.getElementById("inspectorRuleState");
    if (!slot) return;
    const folder = state.outlook.status?.supported === false ? null : outlookFolderState(slot.dataset.folder);
    const def = folder && RULE_STATES[folder.state];
    if (!def) {
      slot.innerHTML = "";
      return;
    }
    const skipped = folder.unsupported || [];
    slot.innerHTML = `
      <div style="font-size:12px;"><span class="badge ${def.cls}">${def.icon} ${def.label}</span> ${esc(def.help)}</div>
      ${skipped.length ? `<div style="font-size:12px;margin-top:5px;">Conditions Outlook will not run:${listHtml(skipped.map((u) => `${u.rule_label}: ${u.reason}`))}</div>` : ""}
    `;
  }

  function outlookSummaryHtml() {
    const { status, statusError } = state.outlook;
    if (!status) {
      return statusError
        ? noteHtml("warning", `Could not read the current rule states: ${esc(statusError)}`)
        : `<div class="muted">Reading rule states from Outlook...</div>`;
    }
    if (status.supported === false) {
      return noteHtml("warning", esc(status.message || "Outlook rules are not available here."));
    }
    const c = status.counts || {};
    return `
      ${status.message ? noteHtml("warning", esc(status.message)) : ""}
      <div class="action-row">
        ${Object.entries(RULE_STATES).map(([key, d]) =>
          `<span class="badge ${d.cls}" title="${esc(d.help)}">${d.icon} ${d.label}: ${Number(c[key] ?? outlookFoldersIn(key).length)}</span>`).join("")}
        <span class="muted wrap-anywhere">Target PST: <strong>${esc(status.target_store || "not set")}</strong></span>
      </div>`;
  }

  function renderOutlookModalStatus() {
    const slot = document.getElementById("outlookStatusSlot");
    if (!slot) return;
    const { status, phase } = state.outlook;
    const modified = status?.supported === false ? [] : outlookFoldersIn("modified");
    slot.innerHTML = outlookSummaryHtml()
      + (status?.target_store_changed
        ? noteHtml("warning", `⚠ The rules in Outlook still point to the previous PST. Applying points them to <strong>${esc(shownStoreName(status.target_store))}</strong>.`) : "")
      + (modified.length && phase !== "result"
        ? noteHtml("warning", `⚠ <strong>Applying overwrites the edits made in Outlook</strong> for:${listHtml(modified.map((f) => f.folder_path))}`) : "");
  }

  function openOutlookRulesModal() {
    if (!state.full) return;
    openModal("outlookRulesModal");
    // An apply that is still running keeps its own screen when the window is reopened
    if (state.outlook.phase === "applying") {
      renderOutlookModal();
      return;
    }
    if (state.outlook.run.phase !== "running") state.outlook.run = { phase: "idle" };
    loadOutlookStatus();
    previewOutlookRules();
  }

  async function previewOutlookRules(notice = "") {
    const ol = state.outlook;
    const seq = ++ol.previewSeq;
    Object.assign(ol, { phase: "previewing", preview: null, result: null, error: "", notice });
    renderOutlookModal();
    try {
      const res = await api("/api/outlook-rules/preview", { method: "POST" });
      if (seq !== ol.previewSeq) return;
      ol.preview = res;
      ol.phase = "ready";
    } catch (err) {
      if (seq !== ol.previewSeq) return;
      ol.error = `Preview failed: ${err.message}`;
      ol.phase = "error";
    }
    renderOutlookModal();
  }

  async function applyOutlookRules() {
    const ol = state.outlook;
    if (ol.phase !== "ready" || !ol.preview?.token) return;
    ol.phase = "applying";
    renderOutlookModal();
    try {
      const res = await withRulesProgress(api("/api/outlook-rules/apply", {
        method: "POST",
        quiet: true,
        body: JSON.stringify({ token: ol.preview.token }),
      }));
      ol.result = res;
      ol.phase = "result";
      const clean = res.ok !== false && !countOf(res.errors);
      if (!isModalOpen("outlookRulesModal")) {
        toast(res.message || (clean ? "Outlook rules applied." : "Some Outlook rules could not be applied."), clean ? "success" : "warning");
      }
    } catch (err) {
      if (err.status === 409) {
        loadOutlookStatus();
        await previewOutlookRules(`Nothing was applied, because the situation changed after the preview (${err.message}). This is the new preview. Check it and confirm again.`);
        if (!isModalOpen("outlookRulesModal")) toast("Outlook rules were not applied. Open Apply to Outlook to check the new preview.", "warning");
        return;
      }
      ol.error = `Apply failed: ${err.message} Preview again to see what is in Outlook now.`;
      ol.phase = "error";
      if (!isModalOpen("outlookRulesModal")) toast(ol.error, "error");
    }
    ol.notice = "";
    renderOutlookModal();
    loadOutlookStatus();
  }

  function outlookUnsupportedHtml(items) {
    if (!items.length) return "";
    return `
      <div class="card">
        <div class="card-title"><span>Not supported by Outlook (${items.length})</span></div>
        <div class="muted" style="font-size:12px;margin-bottom:6px;">These rules are left out. Replace them with conditions that Outlook supports; nothing is deleted from your YAML.</div>
        <table class="data-table">
          <thead><tr><th scope="col">Rule</th><th scope="col">Reason</th></tr></thead>
          <tbody>${items.map((u) => `
            <tr><td class="wrap-anywhere">${u.folder_path ? `<code>${esc(u.folder_path)}</code> ` : ""}${esc(u.rule_label)}</td><td>${esc(u.reason)}</td></tr>`).join("")}
          </tbody>
        </table>
      </div>`;
  }

  function outlookPreviewHtml(preview) {
    if (preview.supported === false) {
      return noteHtml("warning", `<strong>Apply is not available.</strong> ${esc(preview.message || "Outlook rules are not supported here.")}`, "alert");
    }
    const changes = preview.changes || [];
    const warnings = preview.warnings || [];
    const actions = {
      add: ["+ Add", "badge-ok"],
      update: ["✎ Update", "badge-primary"],
      remove: ["− Remove", "badge-err"],
      reorder: ["⇅ Reorder", "badge-muted"],
    };
    const table = changes.length
      ? `<table class="data-table">
          <thead><tr><th scope="col">Change</th><th scope="col">Outlook rule</th><th scope="col">Details</th></tr></thead>
          <tbody>${changes.map((c) => {
            const [label, cls] = actions[c.action] || [c.action, "badge-muted"];
            return `<tr>
              <td><span class="badge ${cls}">${esc(label)}</span></td>
              <td class="wrap-anywhere"><strong>${esc(c.rule_name || "")}</strong>${c.folder_path ? `<br/><span class="muted">${esc(c.folder_path)}</span>` : ""}</td>
              <td class="wrap-anywhere">${(c.details || []).map((d) => `<div>${esc(d)}</div>`).join("")}</td>
            </tr>`;
          }).join("")}</tbody>
        </table>`
      : `<div>✓ Outlook already matches your rules. There is nothing to apply.</div>`;
    return `
      ${preview.message ? `<div class="muted">${esc(preview.message)}</div>` : ""}
      ${warnings.length ? noteHtml("warning", `<strong>Warnings</strong>${listHtml(warnings)}`) : ""}
      <div class="card"><div class="card-title"><span>Changes (${changes.length})</span></div>${table}</div>
      ${outlookUnsupportedHtml(preview.unsupported || [])}`;
  }

  function outlookResultHtml(res) {
    const errors = res.errors || [];
    const clean = res.ok !== false && !errors.length;
    return noteHtml(clean ? "info" : "error", `
      <strong>${clean ? "✓ Outlook rules applied." : "⚠ Not everything was applied."}</strong>
      <div>${esc(res.message || "")}</div>
      <div>Applied: ${countOf(res.applied)} · Removed: ${countOf(res.removed)}</div>
      ${errors.length ? listHtml(errors) : ""}
      ${res.backup_file ? `<div class="wrap-anywhere" style="margin-top:5px;">Backup of the previous rules: <code>${esc(res.backup_file)}</code></div>` : ""}`, "status");
  }

  function renderOutlookModal() {
    const ol = state.outlook;
    const changes = ol.preview?.changes || [];
    let main = "";
    if (ol.phase === "previewing") main = `<div role="status">⏳ Comparing your rules with Outlook...</div>`;
    else if (ol.phase === "applying") main = `<div role="status">⏳ Outlook is saving the rules. Do not edit rules in Outlook until this finishes.<div id="outlookProgress" class="muted"></div></div>`;
    else if (ol.phase === "error") main = noteHtml("error", esc(ol.error), "alert");
    else if (ol.phase === "result") main = outlookResultHtml(ol.result);
    else if (ol.preview) main = outlookPreviewHtml(ol.preview);

    document.getElementById("outlookRulesBody").innerHTML = `
      ${ol.notice ? noteHtml("warning", `⚠ ${esc(ol.notice)}`, "alert") : ""}
      <div id="outlookStatusSlot" class="stack"></div>
      ${main}
      <div id="outlookRunNow"></div>`;
    renderOutlookModalStatus();
    renderRunNow();

    const canApply = ol.phase === "ready" && ol.preview?.supported !== false && changes.length > 0 && Boolean(ol.preview?.token);
    const btnApply = document.getElementById("btnOutlookApply");
    btnApply.disabled = !canApply;
    btnApply.textContent = ol.phase === "applying" ? "Applying..." : (canApply ? `Apply ${plural(changes.length, "change")} to Outlook` : "Apply to Outlook");
    document.getElementById("btnOutlookRepreview").disabled = ol.phase === "applying" || ol.phase === "previewing";
  }

  function renderRunNow() {
    const slot = document.getElementById("outlookRunNow");
    if (!slot) return;
    const ol = state.outlook;
    const run = ol.run;
    const sources = state.full.source_folders || [];
    // Only folders whose Outlook rule matches the YAML: anything else would run a rule the user does not see here
    const folders = ol.status && ol.status.supported !== false
      ? outlookFoldersIn("applied").filter((f) => (f.rule_names || []).length) : [];
    if (run.phase === "idle" && (!folders.length || !sources.length)) {
      slot.innerHTML = "";
      return;
    }

    let inner = "";
    if (run.phase === "running") {
      inner = `<div role="status">⏳ Outlook is running ${plural(run.ruleNames.length, "rule")} on <strong>${esc(shownSourceLabel(run.source))}</strong>. This can take several minutes, and Outlook itself may not respond meanwhile. You can close this window and keep working here.<div id="outlookProgress" class="muted"></div></div>
        <div style="margin-top:6px;"><button type="button" id="btnRunNowStop" class="btn btn-sm btn-secondary" ${run.stopping ? "disabled" : ""}>${run.stopping ? "Stopping after this rule..." : "Stop after this rule"}</button></div>`;
    } else if (run.phase === "confirm") {
      inner = noteHtml("warning", `
        <strong>⚠ This cannot be undone in this app.</strong>
        Outlook itself will run ${plural(run.ruleNames.length, "rule")} on the mail already in <strong>${esc(shownSourceLabel(run.source))}</strong>
        and file every match. This app keeps no record of it, so History has no Undo for it.`, "alert") + `
        <div class="action-row">
          <button type="button" id="btnRunNowConfirm" class="btn btn-sm btn-danger">Run in Outlook, no undo</button>
          <button type="button" id="btnRunNowCancel" class="btn btn-sm btn-secondary">Cancel</button>
        </div>`;
    } else {
      const res = run.result;
      const errors = run.error ? [run.error] : (res?.errors || []);
      const done = res || run.error
        ? noteHtml(errors.length || res?.ok === false ? "error" : "info", `
            ${esc(res?.message || (run.error ? "Outlook did not finish running the rules." : "Outlook ran the rules."))}
            ${res ? `<div>Rules run: ${countOf(res.executed)}</div>` : ""}
            ${errors.length ? listHtml(errors) : ""}`, "status") : "";
      inner = `${done}
        <div class="muted" style="font-size:12px;margin-bottom:8px;">New mail is filed by itself. Use this once for mail that arrived before the rules existed.</div>
        <div class="form-grid">
          <div class="form-row-2">
            <label>Rules
              <select id="selRunNowRules">
                <option value="">All applied folders (${folders.length})</option>
                ${folders.map((f, i) => `<option value="${i}">${esc(f.folder_path)}</option>`).join("")}
              </select>
            </label>
            <label>Mail folder to go through
              <select id="selRunNowSource">
                ${sources.map((s, i) => `<option value="${i}" ${s.store === state.full.file_paths?.source_store_name ? "selected" : ""}>${esc(shownSourceLabel(s))}</option>`).join("")}
              </select>
            </label>
          </div>
          <div><button type="button" id="btnRunNow" class="btn btn-sm btn-secondary" ${folders.length && sources.length ? "" : "disabled"}>Run on existing mail...</button></div>
        </div>`;
    }
    slot.innerHTML = `<div class="card"><div class="card-title"><span>Run on existing mail</span></div>${inner}</div>`;

    const bind = (id, fn) => { const b = document.getElementById(id); if (b) b.onclick = fn; };
    bind("btnRunNow", () => {
      const pick = document.getElementById("selRunNowRules").value;
      const chosen = pick === "" ? folders : [folders[Number(pick)]];
      ol.run = {
        phase: "confirm",
        ruleNames: chosen.flatMap((f) => f.rule_names),
        source: sources[Number(document.getElementById("selRunNowSource").value)],
      };
      renderRunNow();
      document.getElementById("btnRunNowCancel").focus();
    });
    bind("btnRunNowCancel", () => {
      ol.run = { phase: "idle" };
      renderRunNow();
      document.getElementById("btnRunNow")?.focus();
    });
    bind("btnRunNowConfirm", runOutlookRulesNow);
    bind("btnRunNowStop", async () => {
      run.stopping = true;
      renderRunNow();
      try {
        await api("/api/outlook-rules/stop", { method: "POST" });
      } catch (err) {
        run.stopping = false;
        toast(`Could not stop: ${err.message}`, "error");
        renderRunNow();
      }
    });
  }

  /** Shows which rule Outlook is working on while `promise` is pending. */
  async function withRulesProgress(promise) {
    const timer = setInterval(async () => {
      const el = document.getElementById("outlookProgress");
      if (!el) return;
      try {
        const { progress } = await api("/api/outlook-rules/progress");
        if (progress) el.textContent = `Rule ${progress.done + 1} of ${progress.total}: ${progress.rule}`;
      } catch { /* the request itself reports problems */ }
    }, 1000);
    try {
      return await promise;
    } finally {
      clearInterval(timer);
    }
  }

  async function runOutlookRulesNow() {
    const ol = state.outlook;
    const { ruleNames, source } = ol.run;
    ol.run = { phase: "running", ruleNames, source };
    renderRunNow();
    try {
      const res = await withRulesProgress(api("/api/outlook-rules/run-now", {
        method: "POST",
        quiet: true,
        body: JSON.stringify({ rule_names: ruleNames, store: source.store, folder_path: source.path }),
      }));
      ol.run = { phase: "done", result: res };
      if (!isModalOpen("outlookRulesModal")) toast(res.message || "Outlook ran the rules.", countOf(res.errors) ? "warning" : "success");
    } catch (err) {
      ol.run = { phase: "done", error: err.message };
      if (!isModalOpen("outlookRulesModal")) toast(`Running the rules failed: ${err.message}`, "error");
    }
    renderRunNow();
    await loadAll(true, true);
  }

  // -------------------------------------------------------------------------
  // Split Mail by Sent Year: scan, choose targets, confirm, move
  // -------------------------------------------------------------------------
  const YEAR_SESSION_KEY = "mrs_year_job";
  const YEAR_POLL_MS = 1000;
  const YEAR_POLL_MAX_FAILURES = 5;
  let yearPollTimer = null;

  function newYearState() {
    return {
      phase: "setup", // setup | starting | job | review | confirm | result
      store: "", folder: "", includeSub: true,
      folders: [], foldersFor: null, foldersError: "",
      job: null, scan: null, scanJobId: "", targets: {},
      create: null, move: null, undo: "", error: "", notice: "",
      byRule: null, arrange: null, arrangeJobId: "", // null: by rule when there are rules
    };
  }

  function saveYearSession() {
    const yr = state.year;
    const job = (yr.job?.kind !== "arrange" && yr.job) || (yr.scanJobId ? { id: yr.scanJobId, kind: "scan" } : null);
    if (!job) {
      sessionStorage.removeItem(YEAR_SESSION_KEY);
      return;
    }
    sessionStorage.setItem(YEAR_SESSION_KEY, JSON.stringify({
      id: job.id, kind: job.kind, store: yr.store, folder: yr.folder, includeSub: yr.includeSub,
    }));
  }

  // A move keeps running on the server after a page reload, so its Stop and Undo must stay reachable
  function restoreYearSession() {
    let saved = null;
    try {
      saved = JSON.parse(sessionStorage.getItem(YEAR_SESSION_KEY) || "null");
    } catch {
      saved = null;
    }
    if (!saved || !saved.id) return;
    Object.assign(state.year, { store: saved.store, folder: saved.folder, includeSub: saved.includeSub !== false });
    startYearJob(saved.id, saved.kind, true);
  }

  function yearPstStores() {
    return (state.full.stores_info.stores || []).filter(
      (s) => s.store_type === "pst" && s.status !== "error" && yearStoreId(s) !== state.year.store
    );
  }

  const yearSource = () => (state.full.stores_info.stores || []).find((s) => yearStoreId(s) === state.year.store);
  const yearByRule = () => state.year.byRule ?? flattenTree(state.full.effective_doc.tree).some((x) => (x.node?.rules || x.rules || []).length);
  /** Mail can also be sorted inside its own file, which is how files that were split before get rule folders. */
  const yearCanSortSource = () => yearByRule() && yearSource()?.store_type === "pst";

  function openYearSplitModal() {
    if (!state.full) return;
    const yr = state.year;
    openModal("yearSplitModal");
    const stores = state.full.stores_info.stores || [];
    if (!yr.store || (yr.phase === "setup" && !yearSource())) {
      const preferred = yearPreferredStore() || stores[0];
      yr.store = preferred ? yearStoreId(preferred) : "";
      yr.foldersFor = null;
    }
    renderYearSplit();
    if (yr.phase === "setup" && yr.store && yr.foldersFor !== yr.store) loadYearFolders();
    scheduleYearPoll(0);
  }

  const yearPreferredStore = () => {
    const wanted = (state.full.file_paths?.source_store_name || "").toLowerCase();
    return (state.full.stores_info.stores || []).find((s) => [s.name, s.file_path].some((v) => v && v.toLowerCase() === wanted));
  };

  async function loadYearFolders() {
    const yr = state.year;
    const store = yr.store;
    Object.assign(yr, { folders: [], foldersFor: null, foldersError: "", folder: "" });
    renderYearSplit();
    try {
      const res = await api(`/api/year-split/folders?store=${encodeURIComponent(store)}`);
      if (state.year !== yr || yr.store !== store) return;
      yr.folders = res.folders || [];
      yr.foldersFor = store;
      const inbox = state.full.file_paths?.source_folder_path || "Inbox";
      if (yearSource() === yearPreferredStore() && yr.folders.includes(inbox)) yr.folder = inbox;
    } catch (err) {
      if (state.year !== yr || yr.store !== store) return;
      yr.foldersError = err.message;
    }
    if (yr.phase === "setup") renderYearSplit();
  }

  function startYearJob(id, kind, restored = false) {
    state.year.job = { id, kind, processed: 0, total: 0, failures: 0, stalled: "", stopping: false, restored };
    state.year.phase = "job";
    saveYearSession();
    renderYearSplit();
    scheduleYearPoll(restored ? 0 : YEAR_POLL_MS);
  }

  // A scan nobody looks at can wait; a move is followed so the user hears how it ended
  function yearPollWanted() {
    const job = state.year.job;
    return Boolean(job) && !job.stalled && !document.hidden && (job.kind === "move" || isModalOpen("yearSplitModal"));
  }

  function scheduleYearPoll(delay = YEAR_POLL_MS) {
    clearTimeout(yearPollTimer);
    yearPollTimer = null;
    if (!yearPollWanted()) return;
    yearPollTimer = setTimeout(pollYearJob, delay);
  }

  async function pollYearJob() {
    if (!yearPollWanted()) return; // the window may have closed while this was scheduled
    const job = state.year.job;
    let res;
    try {
      res = await api(`/api/year-split/jobs/${encodeURIComponent(job.id)}`);
    } catch (err) {
      if (state.year.job !== job) return;
      if (err.status === 404) {
        const wasMove = job.kind === "move";
        Object.assign(state.year, {
          job: null, scanJobId: "", scan: null, phase: "setup",
          error: wasMove
            ? "The app no longer knows this move, probably because it was restarted. Mail moved before that is listed in History, where you can undo it."
            : (job.restored ? "" : "This scan is gone, probably because the app was restarted. Scan again."),
        });
        saveYearSession();
        renderYearSplit();
        if (wasMove && !isModalOpen("yearSplitModal")) toast(state.year.error, "warning");
        return;
      }
      job.failures += 1;
      if (job.failures >= YEAR_POLL_MAX_FAILURES) {
        job.stalled = err.message;
        renderYearSplit();
        return;
      }
      scheduleYearPoll();
      return;
    }
    if (state.year.job !== job) return;
    job.failures = 0;
    job.processed = Number(res.processed || 0);
    job.total = Number(res.total || 0);
    if (res.status === "running") {
      updateYearProgress();
      scheduleYearPoll();
      return;
    }
    await finishYearJob(job, res);
  }

  // By file: Outlook may still show its default name for a new PST, and several files can share a name
  const yearStoreId = (s) => (s.file_path || s.name).toLowerCase();
  const NEW_PST = "*new*"; // target value; "*" cannot be part of a name made here

  /** The PST named after each year, or a new one. Nothing is created or moved before the user confirms. */
  function chooseYearTargets() {
    const yr = state.year;
    const open = new Set(yearPstStores().map(yearStoreId));
    const source = yearSource();
    yr.targets = {};
    for (const y of yr.scan.years || []) {
      if (y.already_in_place && yearCanSortSource()) {
        yr.targets[y.year] = yr.store;
        continue;
      }
      // This year's mail stays in the mailbox, where it is still needed on other devices
      if (y.already_in_place || (y.is_current_year && source?.store_type !== "pst")) continue;
      const fit = y.suggested_store ? yearStoreId({ name: y.suggested_store, file_path: y.suggested_path }) : "";
      yr.targets[y.year] = open.has(fit) ? fit : NEW_PST;
    }
  }

  async function finishYearJob(job, res) {
    const yr = state.year;
    yr.job = null;
    if (job.kind === "scan") {
      if (res.status === "done" && res.result) {
        yr.scan = res.result;
        yr.scanJobId = job.id;
        yr.store = (res.result.store_ref || yr.store).toLowerCase();
        yr.targets = {};
        chooseYearTargets();
        yr.phase = "review";
      } else {
        yr.phase = "setup";
        yr.scanJobId = "";
        if (res.status === "cancelled") yr.notice = "Scan cancelled. Nothing was moved.";
        else yr.error = `Scan failed: ${res.error || "unknown error"}`;
      }
      saveYearSession();
      renderYearSplit();
      if (yr.phase === "setup" && yr.foldersFor !== yr.store) loadYearFolders();
      return;
    }

    if (job.kind === "arrange") {
      if (res.status === "done" && res.result) Object.assign(yr, { arrange: res.result, arrangeJobId: job.id, phase: "confirm" });
      else Object.assign(yr, { phase: "review", error: res.status === "cancelled" ? "" : `The rules could not be checked: ${res.error || "unknown error"}` });
      renderYearSplit();
      return;
    }

    yr.move = { status: res.status, error: res.error || "", result: res.result || null };
    yr.phase = "result";
    yr.undo = "";
    yr.scanJobId = "";
    saveYearSession();
    renderYearSplit();
    if (!isModalOpen("yearSplitModal")) {
      const clean = yearMoveIsClean(res.status, res.result);
      const left = countOf(res.result?.remaining);
      const how = res.status === "error" ? "failed" : (res.status === "cancelled" ? "stopped" : (clean ? "finished" : "ended with problems"));
      toast(
        `Split by Year ${how}: ${plural(res.result?.moved, "email")} moved${left ? `, ${left.toLocaleString("en-US")} not moved` : ""}.`,
        clean ? "success" : "warning",
        { label: "Details", onClick: openYearSplitModal }
      );
    }
    await loadAll(true, true);
  }

  async function cancelYearJob() {
    const job = state.year.job;
    if (!job) return;
    job.stopping = true;
    updateYearProgress();
    try {
      await api(`/api/year-split/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
    } catch (err) {
      job.stopping = false;
      toast(`Could not stop: ${err.message}`, "error");
    }
    if (state.year.job === job) updateYearProgress();
  }

  async function startYearScan() {
    const yr = state.year;
    yr.phase = "starting";
    yr.error = yr.notice = "";
    renderYearSplit();
    try {
      const res = await api("/api/year-split/scan", {
        method: "POST",
        body: JSON.stringify({ store: yr.store, folder_path: yr.folder, include_subfolders: yr.folder === "" || yr.includeSub }),
      });
      startYearJob(res.job_id, "scan");
    } catch (err) {
      yr.phase = "setup";
      yr.error = `Scan could not start: ${err.message}`;
      renderYearSplit();
    }
  }

  async function startYearReview() {
    const yr = state.year;
    Object.assign(yr, { create: null, arrange: null, arrangeJobId: "", error: "", notice: "" });
    if (!yearByRule()) {
      yr.phase = "confirm";
      renderYearSplit();
      return;
    }
    yr.phase = "starting";
    renderYearSplit();
    try {
      const res = await api("/api/year-split/arrange", { method: "POST", body: JSON.stringify({ scan_job_id: yr.scanJobId }) });
      startYearJob(res.job_id, "arrange");
    } catch (err) {
      Object.assign(yr, { phase: "review", error: `The rules could not be checked: ${err.message}` });
      renderYearSplit();
    }
  }

  async function startYearMove() {
    const yr = state.year;
    yr.phase = "starting";
    yr.error = "";
    renderYearSplit();
    try {
      for (const y of yr.scan.years.filter((x) => yr.targets[x.year] === NEW_PST)) {
        yr.step = `${y.suggested_new.exists ? "Opening" : "Creating"} ${y.suggested_new.name}...`;
        renderYearSplit();
        const made = await api("/api/year-split/create-store", {
          method: "POST",
          body: JSON.stringify({
            year: y.year, name: y.suggested_new.name, path: y.suggested_new.path, open_existing: Boolean(y.suggested_new.exists),
          }),
        });
        addYearStore(made.store);
        yr.targets[y.year] = yearStoreId(made.store); // kept when a later step fails, so it is not created twice
      }
      yr.step = "";
      const res = await api("/api/year-split/move", {
        method: "POST",
        body: JSON.stringify({ scan_job_id: yr.scanJobId, targets: yr.targets, arrange_job_id: yr.arrangeJobId }),
      });
      startYearJob(res.job_id, "move");
    } catch (err) {
      yr.step = "";
      yr.error = `The move could not start: ${err.message} No mail was moved.`;
      if (err.status === 404) {
        Object.assign(yr, { phase: "setup", scan: null, scanJobId: "", targets: {} });
        saveYearSession();
      } else {
        yr.phase = "confirm";
      }
      renderYearSplit();
    }
  }

  /** The new store must be selectable even if Outlook lists it a moment later. */
  function addYearStore(store) {
    const stores = state.full.stores_info.stores;
    if (!stores.some((s) => yearStoreId(s) === yearStoreId(store))) {
      stores.push({ store_type: "pst", status: "ok", size_gb: 0, ...store });
    }
  }

  async function createYearStore() {
    const yr = state.year;
    const form = yr.create;
    if (!form || form.busy) return;
    form.name = document.getElementById("inpYearPstName").value.trim();
    form.path = document.getElementById("inpYearPstPath").value.trim();
    if (!form.name || !form.path) {
      form.error = "Enter a name and a file path.";
      renderYearSplit();
      return;
    }
    form.busy = true;
    form.error = "";
    renderYearSplit();
    try {
      const res = await api("/api/year-split/create-store", {
        method: "POST",
        body: JSON.stringify({ year: form.year, name: form.name, path: form.path }),
      });
      await loadAll(true);
      addYearStore(res.store);
      yr.targets[form.year] = yearStoreId(res.store);
      if (yr.create === form) yr.create = null;
      toast(`Created '${res.store.name}'. Your active store did not change.`, "success");
      renderYearSplit();
      document.getElementById(`selYearTarget${form.year}`)?.focus();
    } catch (err) {
      form.busy = false;
      form.error = err.message;
      renderYearSplit();
    }
  }

  function yearMovePlan() {
    const yr = state.year;
    const byStore = new Map();
    for (const y of yr.scan?.years || []) {
      const store = yr.targets[y.year];
      if (!store) continue;
      const isNew = store === NEW_PST;
      const key = isNew ? `${NEW_PST}${y.year}` : store;
      const row = byStore.get(key) || {
        store: isNew ? y.suggested_new.name : store, newPath: isNew ? y.suggested_new.path : "", exists: isNew && y.suggested_new.exists, years: [], count: 0, bytes: 0,
      };
      row.years.push(y.year);
      if (store === yr.store) { // sorted in its own file: only mail in another folder than its rule folder moves
        row.same = true;
        row.count += yr.arrange ? (yr.arrange.years[y.year]?.misplaced || 0) : y.count;
      } else {
        row.count += y.count;
        row.bytes += y.size_bytes;
      }
      byStore.set(key, row);
    }
    const rows = [...byStore.values()];
    return { rows, count: rows.reduce((n, r) => n + r.count, 0), bytes: rows.reduce((n, r) => n + r.bytes, 0) };
  }

  const yearMoveIsClean = (status, result) =>
    status === "done" && !(result?.errors || []).length && !countOf(result?.remaining);
  const yearSize = (bytes) => formatBytes(bytes) || "0 B";
  const yearPlace = () => {
    const src = state.year.scan || { store: state.year.store, folder_path: state.year.folder };
    return `${esc(shownStoreName(state.year.store))} / ${esc(src.folder_path || "whole store")}`;
  };

  function yearSetupHtml() {
    const yr = state.year;
    const stores = state.full.stores_info.stores || [];
    if (!stores.length) return noteHtml("warning", "No store is open. Connect to Outlook first.");
    return `
      <div class="form-grid">
        <label for="selYearStore">Store
          <select id="selYearStore">${stores.map((s) =>
            `<option value="${esc(yearStoreId(s))}" ${yearStoreId(s) === yr.store ? "selected" : ""}>${esc(shownStoreName(s))} (${esc((s.store_type || "").toUpperCase())})</option>`).join("")}</select>
        </label>
        <label for="selYearFolder">Folder
          <select id="selYearFolder">
            <option value="">Whole store</option>
            ${yr.folders.map((f) => `<option value="${esc(f)}" ${f === yr.folder ? "selected" : ""}>${esc(f)}</option>`).join("")}
          </select>
        </label>
        ${yr.foldersError ? noteHtml("warning", `Could not list the folders: ${esc(yr.foldersError)} You can still scan the whole store.`)
          : (yr.foldersFor === yr.store ? "" : `<div class="muted" style="font-size:12px;">Loading folders...</div>`)}
        <label class="checkbox-row" style="flex-direction:row;">
          <input id="chkYearSub" type="checkbox" ${yr.folder === "" || yr.includeSub ? "checked" : ""} ${yr.folder === "" ? "disabled" : ""} />
          Include subfolders
        </label>
      </div>
      <div class="muted" style="font-size:12px;">Scanning only reads dates and sizes. It does not move anything.</div>`;
  }

  function yearJobHtml() {
    const job = state.year.job;
    if (!job) return `<div role="status">⏳ ${esc(state.year.step || "Starting...")}</div>`;
    if (job.stalled) {
      return noteHtml("error", `Lost contact with the app: ${esc(job.stalled)} The ${job.kind === "move" ? "move" : "scan"} may still be running.`, "alert");
    }
    return `
      <div role="status">${{ move: "Moving mail from", arrange: "Finding the rule folder of each email in" }[job.kind] || "Scanning"} <strong>${yearPlace()}</strong></div>
      <progress id="yearProgress" class="job-progress" aria-label="${job.kind === "move" ? "Move" : "Scan"} progress"></progress>
      <div id="yearProgressText"></div>
      <div class="muted" style="font-size:12px;">${job.kind === "move"
        ? "You can close this window. The move goes on until it is done or you stop it."
        : "You can close this window and come back later."}</div>`;
  }

  function updateYearProgress() {
    const job = state.year.job;
    const bar = document.getElementById("yearProgress");
    if (!job || !bar) return;
    if (job.total > 0) {
      bar.max = job.total;
      bar.value = Math.min(job.processed, job.total);
    } else {
      bar.removeAttribute("value");
    }
    document.getElementById("yearProgressText").textContent = job.total > 0
      ? `${job.processed.toLocaleString("en-US")} of ${plural(job.total, "email")}`
      : `${plural(job.processed, "email")} so far`;
    const stop = document.getElementById("btnYearStop");
    if (stop) {
      stop.disabled = job.stopping;
      stop.textContent = job.stopping ? "Stopping..." : (job.kind === "scan" ? "Cancel scan" : "Stop");
    }
  }

  function yearReviewHtml() {
    const yr = state.year;
    const scan = yr.scan;
    const years = scan.years || [];
    const stores = yearPstStores();
    const active = state.full.stores_info.policy.active_store?.name || "";
    const undated = scan.undated
      ? noteHtml("info", `${plural(scan.undated, "email")} without a sent or received date ${scan.undated === 1 ? "stays" : "stay"} in place.`) : "";
    const warnings = (scan.warnings || []).length
      ? noteHtml("warning", `⚠ The scan is not complete:${listHtml(scan.warnings)}`) : "";
    if (!years.length) return `${warnings}<div>No dated mail found in <strong>${yearPlace()}</strong>.</div>${undated}`;

    const rows = years.map((y) => {
      const form = yr.create && yr.create.year === y.year ? yr.create : null;
      return `
        <tr>
          <th scope="row">${esc(y.year)}${y.is_current_year ? ` <span class="badge badge-muted">Current year</span>` : ""}</th>
          <td class="num">${Number(y.count).toLocaleString("en-US")}</td>
          <td class="num">${yearSize(y.size_bytes)}</td>
          <td><select id="selYearTarget${esc(y.year)}" data-year-target="${esc(y.year)}" aria-label="Where to put mail sent in ${esc(y.year)}">
            <option value="">Keep in place${y.already_in_place ? " (this file is for this year)" : ""}</option>
            ${yearCanSortSource() ? `<option value="${esc(yr.store)}" ${yr.targets[y.year] === yr.store ? "selected" : ""}>🗂 This file, sorted by my rules</option>` : ""}
            ${y.suggested_new?.name ? `<option value="${NEW_PST}" ${yr.targets[y.year] === NEW_PST ? "selected" : ""}>${y.suggested_new.exists ? "📂 Open file:" : "➕ New file:"} ${esc(y.suggested_new.name)}</option>` : ""}
            ${stores.map((s) => `<option value="${esc(yearStoreId(s))}" title="${esc(s.file_path || "")}" ${yr.targets[y.year] === yearStoreId(s) ? "selected" : ""}>${esc(shownStoreName(s))}${s.status === "over_limit" ? " (over its size limit)" : ""}</option>`).join("")}
          </select></td>
          <td><button type="button" class="btn btn-xs btn-secondary" data-year-create="${esc(y.year)}" aria-label="Create new PST for ${esc(y.year)}" aria-expanded="${Boolean(form)}">Create new PST...</button></td>
        </tr>
        ${form ? `
        <tr class="new-pst-row"><td colspan="5">
          <div class="form-grid" id="yearCreateForm">
            <strong>New PST for ${esc(y.year)}</strong>
            <div class="form-row-2">
              <label>Name in Outlook <input id="inpYearPstName" type="text" value="${esc(form.name)}" ${form.busy ? "disabled" : ""} /></label>
              <label>File path <input id="inpYearPstPath" type="text" value="${esc(form.path)}" ${form.busy ? "disabled" : ""} /></label>
            </div>
            <div style="font-size:12px;">This creates an empty file and opens it in Outlook. ${active ? `New mail keeps going to your active store, <strong>${esc(active)}</strong>.` : "Your active store setting does not change."}</div>
            ${form.error ? noteHtml("error", esc(form.error), "alert") : ""}
            <div class="action-row">
              <button type="button" id="btnYearCreateOk" class="btn btn-sm btn-primary" ${form.busy ? "disabled" : ""}>${form.busy ? "Creating..." : "Create this PST"}</button>
              <button type="button" id="btnYearCreateCancel" class="btn btn-sm btn-secondary" ${form.busy ? "disabled" : ""}>Cancel</button>
            </div>
          </div>
        </td></tr>` : ""}`;
    }).join("");

    return `
      ${warnings}
      <div>Found <strong>${plural(scan.total, "email")}</strong> in <strong>${yearPlace()}</strong>. Each year is set to the PST named after it, or to a new file. Nothing is created or moved until you confirm.</div>
      <div class="action-row">
        <button type="button" id="btnYearAuto" class="btn btn-sm btn-secondary">Choose by year</button>
        <button type="button" id="btnYearKeepAll" class="btn btn-sm btn-secondary">Keep all in place</button>
      </div>
      <label class="checkbox-row" style="flex-direction:row;">
        <input id="chkYearByRule" type="checkbox" ${yearByRule() ? "checked" : ""} />
        Put mail into the folders of my rules. Mail without a matching rule keeps its folder.
      </label>
      <table class="data-table">
        <thead><tr><th scope="col">Sent in</th><th scope="col" class="num">Emails</th><th scope="col" class="num">Size</th><th scope="col">Move to</th><th scope="col">New file</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      ${undated}`;
  }

  function yearConfirmHtml() {
    const plan = yearMovePlan();
    const stores = state.full.stores_info.stores || [];
    const sourceType = yearSource()?.store_type;
    const full = plan.rows.map((r) => {
      const s = r.newPath ? { max_size_gb: state.full.stores_info.policy.max_size_gb } : stores.find((x) => yearStoreId(x) === r.store);
      const after = (s?.size_gb || 0) + r.bytes / 1024 ** 3;
      return s?.max_size_gb && after > s.max_size_gb
        ? `${shownStoreName(r.store)} would grow to about ${after.toFixed(1)} GB, over your limit of ${s.max_size_gb} GB.` : "";
    }).filter(Boolean);
    return `
      <div>From <strong>${yearPlace()}</strong>:</div>
      <table class="data-table">
        <thead><tr><th scope="col">To PST</th><th scope="col">Years</th><th scope="col" class="num">Emails</th><th scope="col" class="num">Size</th></tr></thead>
        <tbody>${plan.rows.map((r) => `
          <tr><th scope="row" class="wrap-anywhere">${esc(shownStoreName(r.store))}${r.newPath ? ` <span class="badge badge-primary">${r.exists ? "Existing file, will be opened" : "New file"}</span><br/><span class="muted">${esc(r.newPath)}</span>` : ""}${r.same ? ` <span class="badge badge-muted">Same file, new folders</span>` : ""}</th><td>${esc(r.years.join(", "))}</td><td class="num">${r.count.toLocaleString("en-US")}</td><td class="num">${yearSize(r.bytes)}</td></tr>`).join("")}
          <tr><th scope="row">Total</th><td></td><td class="num"><strong>${plan.count.toLocaleString("en-US")}</strong></td><td class="num"><strong>${yearSize(plan.bytes)}</strong></td></tr>
        </tbody>
      </table>
      ${yearFoldersHtml()}
      ${full.length ? noteHtml("warning", `⚠ Size limit${listHtml(full)}`) : ""}
      ${sourceType === "pst"
        ? noteHtml("warning", "⚠ Both the source and the target are files on this computer only. Mail in them is not on the mail server, in webmail or on phones. Keep a backup of the PST files.", "alert")
        : noteHtml("warning", `<strong>⚠ Moved mail leaves the mail server.</strong>
          It will exist only in the PST file on this computer. You will no longer see it in webmail or on phones. Keep a backup of the PST files.`, "alert")}`;
  }

  /** Which rule folders the chosen years go to. */
  function yearFoldersHtml() {
    const yr = state.year;
    if (!yr.arrange) return `<div class="muted">Mail keeps the folders it is in now.</div>`;
    const folders = new Map();
    let matched = 0;
    let total = 0;
    for (const y of yr.scan.years.filter((x) => yr.targets[x.year])) {
      const row = yr.arrange.years[y.year] || { matched: 0, folders: {} };
      matched += row.matched;
      total += y.count;
      for (const [path, n] of Object.entries(row.folders)) folders.set(path, (folders.get(path) || 0) + n);
    }
    const rows = [...folders].sort((a, b) => naturalOrder.compare(a[0], b[0]));
    return `
      <div><strong>${plural(matched, "email")}</strong> of ${total.toLocaleString("en-US")} ${matched === 1 ? "matches" : "match"} a rule. The other ${(total - matched).toLocaleString("en-US")} keep the folders they are in now.</div>
      ${yr.arrange.undecided ? noteHtml("warning", `⚠ ${plural(yr.arrange.undecided, "email")} could not be opened to check every rule.`) : ""}
      ${rows.length ? `<table class="data-table"><thead><tr><th scope="col">Rule folder</th><th scope="col" class="num">Emails</th></tr></thead>
        <tbody>${rows.map(([path, n]) => `<tr><td class="wrap-anywhere">${esc(shownFolderName(path))}</td><td class="num">${n.toLocaleString("en-US")}</td></tr>`).join("")}</tbody></table>` : ""}`;
  }

  /** Outlook may refuse the name; then only the user can set it. */
  function yearNameNoteHtml() {
    const unnamed = (state.full.stores_info.stores || []).filter((s) => DEFAULT_PST_NAMES.includes(s.name.toLowerCase()) && Object.values(state.year.targets).includes(yearStoreId(s)));
    if (!unnamed.length) return "";
    return noteHtml("info", `Outlook still shows ${unnamed.length === 1 ? "this file" : "these files"} as "${esc(unnamed[0].name)}":${listHtml(unnamed.map((s) => s.file_path))}
      To name one: in Outlook, right-click it → <strong>Data File Properties → Advanced → Name</strong>.
      ${state.full.store_name_problem ? `<div class="muted">Reason given by Outlook: ${esc(state.full.store_name_problem)}</div>` : ""}`);
  }

  function yearResultHtml() {
    const { status, error, result } = state.year.move;
    const errors = result?.errors || [];
    const clean = yearMoveIsClean(status, result);
    const title = { done: clean ? "Move finished" : "Not all mail was moved", cancelled: "Move stopped", error: "Move failed" }[status] || "Move ended";
    return `
      ${noteHtml(clean ? "info" : (status === "error" ? "error" : "warning"), `
        <strong>${clean ? "✓" : "⚠"} ${title}.</strong> ${esc(error || (clean ? "" : errors[0]))}
        ${result ? `<div>Moved: ${countOf(result.moved).toLocaleString("en-US")} · Skipped: ${countOf(result.skipped).toLocaleString("en-US")} · Not moved: ${countOf(result.remaining).toLocaleString("en-US")}</div>` : ""}`, "status")}
      ${errors.length ? `<div class="card"><div class="card-title"><span>Problems (${errors.length})</span></div>${listHtml(errors.slice(0, 50))}${errors.length > 50 ? `<div class="muted">...and ${errors.length - 50} more</div>` : ""}</div>` : ""}
      ${state.year.undo === "busy" ? noteHtml("info", "⏳ Undoing. A large move can take a long time.", "status") : ""}
      ${state.year.undo === "unknown" ? noteHtml("warning", "⚠ Lost contact during the undo. It may still be running. Refresh the page and check History before you try again.", "alert") : ""}
      ${state.year.undo === "done" ? noteHtml("info", "✓ Undone. The mail is back where it was.", "status") : ""}
      ${yearNameNoteHtml()}
      ${result?.run_id && countOf(result.moved) ? `<div class="muted" style="font-size:12px;">You can also undo this later in the History tab.</div>` : ""}`;
  }

  function renderYearSplit() {
    const yr = state.year;
    const body = document.getElementById("yearSplitBody");
    const footer = document.getElementById("yearSplitFooter");
    const views = { setup: yearSetupHtml, starting: yearJobHtml, job: yearJobHtml, review: yearReviewHtml, confirm: yearConfirmHtml, result: yearResultHtml };
    body.innerHTML = (yr.error ? noteHtml("error", esc(yr.error), "alert") : "")
      + (yr.notice ? noteHtml("info", esc(yr.notice), "status") : "")
      + views[yr.phase]();

    const button = (id, label, cls = "btn-secondary", disabled = false) =>
      `<button type="button" id="${id}" class="btn ${cls}" ${disabled ? "disabled" : ""}>${label}</button>`;
    const plan = yearMovePlan();
    const canUndo = Boolean(yr.move?.result?.run_id) && countOf(yr.move?.result?.moved) > 0 && yr.undo !== "done" && yr.undo !== "unknown";
    footer.innerHTML = button("btnYearClose", "Close") + ({
      setup: () => button("btnYearScan", "Scan", "btn-primary", !yr.store),
      starting: () => "",
      job: () => (yr.job.stalled ? button("btnYearRetry", "Check again", "btn-primary") : button("btnYearStop", "Stop", "btn-danger")),
      review: () => button("btnYearBack", "Change folder") + button("btnYearReview", "Review move...", "btn-primary", !plan.count),
      confirm: () => button("btnYearToReview", "Back") + button("btnYearMove", `Move ${plural(plan.count, "email")}`, "btn-danger", !plan.count),
      result: () => (canUndo ? button("btnYearUndo", yr.undo === "busy" ? "Undoing..." : "↩ Undo", "btn-secondary", yr.undo === "busy") : "")
        + button("btnYearAgain", "Scan again", "btn-primary", yr.undo === "busy"),
    }[yr.phase])();
    updateYearProgress();
    bindYearSplit();
  }

  function bindYearSplit() {
    const yr = state.year;
    const on = (id, fn, event = "onclick") => { const el = document.getElementById(id); if (el) el[event] = fn; };
    const go = (phase) => {
      yr.phase = phase;
      yr.error = yr.notice = "";
      renderYearSplit();
      document.querySelector("#yearSplitModal .modal").focus();
    };
    const toSetup = () => {
      Object.assign(yr, { scan: null, scanJobId: "", create: null, move: null, targets: {} });
      saveYearSession();
      go("setup");
      if (yr.store && yr.foldersFor !== yr.store) loadYearFolders();
    };

    on("btnYearClose", () => closeModal("yearSplitModal"));
    on("selYearStore", (e) => { yr.store = e.target.value; loadYearFolders(); document.getElementById("selYearStore").focus(); }, "onchange");
    on("selYearFolder", (e) => { yr.folder = e.target.value; renderYearSplit(); document.getElementById("selYearFolder").focus(); }, "onchange");
    on("chkYearSub", (e) => { yr.includeSub = e.target.checked; }, "onchange");
    on("btnYearScan", startYearScan);
    on("btnYearStop", cancelYearJob);
    on("btnYearRetry", () => { yr.job.stalled = ""; yr.job.failures = 0; renderYearSplit(); scheduleYearPoll(0); });
    on("btnYearAuto", () => { chooseYearTargets(); renderYearSplit(); document.getElementById("btnYearAuto").focus(); });
    on("btnYearKeepAll", () => { yr.targets = {}; renderYearSplit(); document.getElementById("btnYearKeepAll").focus(); });
    on("btnYearBack", toSetup);
    on("btnYearReview", startYearReview);
    on("chkYearByRule", (e) => {
      yr.byRule = e.target.checked;
      if (!yr.byRule) for (const y of Object.keys(yr.targets)) if (yr.targets[y] === yr.store) delete yr.targets[y];
      renderYearSplit();
      document.getElementById("chkYearByRule").focus();
    }, "onchange");
    on("btnYearToReview", () => { Object.assign(yr, { arrange: null, arrangeJobId: "" }); go("review"); });
    on("btnYearMove", startYearMove);
    on("btnYearAgain", toSetup);
    on("btnYearUndo", async () => {
      yr.undo = "busy";
      renderYearSplit();
      const res = await undoRun(yr.move.result.run_id);
      yr.undo = res?.unknown ? "unknown" : (res && !(res.failed || []).length ? "done" : "");
      if (state.year === yr && yr.phase === "result") renderYearSplit();
    });

    const body = document.getElementById("yearSplitBody");
    body.querySelectorAll("[data-year-target]").forEach((sel) => {
      sel.onchange = () => {
        if (sel.value) yr.targets[sel.dataset.yearTarget] = sel.value;
        else delete yr.targets[sel.dataset.yearTarget];
        document.getElementById("btnYearReview").disabled = !yearMovePlan().count;
      };
    });
    body.querySelectorAll("[data-year-create]").forEach((btn) => {
      btn.onclick = () => {
        const year = Number(btn.dataset.yearCreate);
        if (yr.create?.busy) return;
        const suggested = (yr.scan.years.find((y) => y.year === year) || {}).suggested_new || {};
        yr.create = { year, name: suggested.name || "", path: suggested.path || "", busy: false, error: "" };
        renderYearSplit();
        document.getElementById("inpYearPstName").focus();
      };
    });
    on("btnYearCreateOk", createYearStore);
    const cancelCreate = () => {
      const year = yr.create?.year;
      yr.create = null;
      renderYearSplit();
      body.querySelector(`[data-year-create="${year}"]`)?.focus();
    };
    on("btnYearCreateCancel", cancelCreate);
    on("yearCreateForm", (e) => {
      if (e.key === "Enter" && e.target.tagName === "INPUT") {
        e.preventDefault();
        createYearStore();
      } else if (e.key === "Escape" && !yr.create?.busy) {
        e.stopPropagation(); // closes this form, not the whole window
        cancelCreate();
      }
    }, "onkeydown");
  }

  // -------------------------------------------------------------------------
  // Clean Up: folder sizes, then removal of empty folders
  // -------------------------------------------------------------------------
  const newCleanup = () => ({
    phase: "setup", // setup | job | result | confirm | done | dupResult | dupConfirm | dupDone
    //        | files | filesConfirm | filesDone
    store: "", job: null, scanJobId: "", usage: null, open: new Set(), chosen: new Set(),
    sort: "size", removed: null, removeJobId: "", error: "", busy: false,
    dups: null, dupJobId: "", dupFolders: new Set(), dupDone: null, undone: false,
    files: null, filesJobId: "", filesChosen: new Set(), filesDone: null, filesRemoveId: "",
  });
  state.cleanup = newCleanup();

  function openCleanupModal() {
    if (!state.full) return;
    const cl = state.cleanup;
    const stores = state.full.stores_info.stores || [];
    if (!stores.some((s) => yearStoreId(s) === cl.store)) {
      const source = currentSource().store.toLowerCase();
      const first = stores.find((s) => [s.name, s.file_path].some((v) => v && v.toLowerCase() === source)) || stores[0];
      cl.store = first ? yearStoreId(first) : "";
    }
    openModal("cleanupModal");
    renderCleanup();
  }

  /** Rows by parent path. A branch that is empty as a whole is chosen at its top folder. */
  function cleanupTree() {
    const kids = new Map();
    const byPath = new Map(state.cleanup.usage.folders.map((f) => [f.path, f]));
    for (const f of byPath.values()) {
      const cut = f.path.lastIndexOf("/");
      const up = cut < 0 ? "" : f.path.slice(0, cut);
      if (!kids.has(up)) kids.set(up, []);
      kids.get(up).push(f);
      f.top = f.empty && !byPath.get(up)?.empty;
    }
    const order = state.cleanup.sort === "name"
      ? (a, b) => naturalOrder.compare(a.path, b.path)
      : (a, b) => b.total_bytes - a.total_bytes || b.total_items - a.total_items || naturalOrder.compare(a.path, b.path);
    for (const list of kids.values()) list.sort(order);
    return kids;
  }

  const cleanupChosen = () => {
    const tops = [...state.cleanup.chosen];
    return state.cleanup.usage.folders.filter((f) => f.empty && tops.some((t) => f.path === t || f.path.startsWith(`${t}/`)));
  };

  function cleanupRowsHtml() {
    const cl = state.cleanup;
    const kids = cleanupTree();
    const most = Math.max(1, ...(kids.get("") || []).map((f) => f.total_bytes));
    const rows = [];
    const add = (up, level) => {
      for (const f of kids.get(up) || []) {
        const open = cl.open.has(f.path);
        const name = shownFolderName(f.path.slice(up ? up.length + 1 : 0));
        const dates = f.oldest ? `${f.oldest.slice(0, 10)} – ${f.newest.slice(0, 10)}` : "";
        rows.push(`<tr>
          <td>${f.top ? `<input type="checkbox" data-cleanup-pick="${esc(f.path)}" aria-label="Remove ${esc(shownFolderName(f.path))}" ${cl.chosen.has(f.path) ? "checked" : ""} />` : ""}</td>
          <td><div class="usage-name" style="padding-left:${level * 16}px">
            ${kids.has(f.path) ? `<button type="button" class="usage-toggle" data-cleanup-open="${esc(f.path)}" aria-expanded="${open}" aria-label="Subfolders of ${esc(name)}">${open ? "▾" : "▸"}</button>` : `<span style="flex:0 0 22px;"></span>`}
            <span class="wrap-anywhere" title="${esc(shownFolderName(f.path))}">${esc(name)}</span>
            ${f.empty ? `<span class="badge badge-muted">Empty</span>` : ""}
            ${f.note ? `<span class="badge badge-muted" title="${esc(f.note)}">ⓘ</span>` : ""}</div></td>
          <td class="num">${f.total_items.toLocaleString("en-US")}</td>
          <td class="num">${formatBytes(f.total_bytes) || "0 B"}<div class="usage-bar" style="width:${Math.round(100 * f.total_bytes / most)}%"></div></td>
          <td class="num">${esc(dates)}</td></tr>`);
        if (open) add(f.path, level + 1);
      }
    };
    add("", 0);
    return rows.join("");
  }

  const dupChosen = () => state.cleanup.dups.folders.filter((f) => state.cleanup.dupFolders.has(f.path));
  const dupCount = () => dupChosen().reduce((n, f) => n + f.count, 0);

  function dupResultHtml() {
    const cl = state.cleanup;
    const d = cl.dups;
    return `
      <div>Checked ${plural(d.checked, "email")} in <strong>${esc(shownStoreName(cl.store))}</strong>. Found <strong>${plural(d.count, "extra copy", "extra copies")}</strong>.</div>
      ${d.warnings.length ? noteHtml("warning", `⚠ Some folders could not be read completely:${listHtml(d.warnings)}`) : ""}
      ${d.count ? `
      <div class="muted" style="font-size:12px;">Copies have the same Message-ID, subject and sent time. One complete copy of each email stays. Choose from which folders the extra copies are put aside.</div>
      <table class="data-table">
        <thead><tr><th scope="col" aria-label="Choose"></th><th scope="col">Extra copies in</th><th scope="col" class="num">Emails</th><th scope="col" class="num">Size</th></tr></thead>
        <tbody>${d.folders.map((f) => `<tr>
          <td><input type="checkbox" data-dup-folder="${esc(f.path)}" aria-label="${esc(shownFolderName(f.path))}" ${cl.dupFolders.has(f.path) ? "checked" : ""} /></td>
          <td class="wrap-anywhere">${esc(shownFolderName(f.path))}</td><td class="num">${f.count.toLocaleString("en-US")}</td><td class="num">${formatBytes(f.size_bytes) || "0 B"}</td></tr>`).join("")}</tbody>
      </table>
      <details><summary>Show the emails${d.count > d.examples.length ? ` (first ${d.examples.length})` : ""}</summary>
        <table class="data-table">
          <thead><tr><th scope="col">Email</th><th scope="col">Extra copy in</th><th scope="col">Copy that stays</th></tr></thead>
          <tbody>${d.examples.map((m) => `<tr><td class="wrap-anywhere">${esc(m.subject || "(no subject)")}<div class="muted">${esc(m.sender)} · ${esc(m.sent_at.replace("T", " ").slice(0, 16))}</div></td>
            <td class="wrap-anywhere">${esc(shownFolderName(m.folder))}</td><td class="wrap-anywhere">${esc(shownFolderName(m.kept_in))}</td></tr>`).join("")}</tbody>
        </table></details>` : ""}
      ${d.without_id ? `<div class="muted" style="font-size:12px;">${plural(d.without_id, "email")} without a Message-ID or sent time could not be compared.</div>` : ""}
      <div class="muted" style="font-size:12px;">Mail in your rule tree folders always stays. Inbox, Sent Items and other Outlook folders are not checked.</div>`;
  }

  function filesHtml() {
    const cl = state.cleanup;
    const empty = cl.files.filter((f) => f.empty).length;
    return `
      <div>${empty ? `<strong>${plural(empty, "PST file")}</strong> ${empty === 1 ? "is" : "are"} empty.` : "No PST file is empty."} Only files that are open in Outlook are checked.</div>
      <table class="data-table">
        <thead><tr><th scope="col" aria-label="Remove"></th><th scope="col">File</th><th scope="col" class="num">Size</th><th scope="col">Contents</th></tr></thead>
        <tbody>${[...cl.files].sort((a, b) => b.empty - a.empty).map((f) => `<tr>
          <td>${f.empty ? `<input type="checkbox" data-empty-file="${esc(f.path)}" aria-label="Remove ${esc(f.path)}" ${cl.filesChosen.has(f.path) ? "checked" : ""} />` : ""}</td>
          <td class="wrap-anywhere">${esc(f.name)}<div class="muted">${esc(f.path)}</div></td>
          <td class="num">${formatBytes(f.size_bytes) || "0 B"}</td>
          <td class="wrap-anywhere">${f.empty ? `<span class="badge badge-muted">Empty</span>` : esc(f.note)}</td></tr>`).join("")}</tbody>
      </table>`;
  }

  function filesDoneHtml() {
    const { removed, left, errors } = state.cleanup.filesDone;
    return `${noteHtml(left.length || errors.length ? "warning" : "info", `<strong>${plural(removed.length, "file")} moved to the Recycle Bin.</strong>${removed.length ? listHtml(removed) : ""}`, "status")}
      ${left.length ? noteHtml("warning", `Closed in Outlook, but still on the disk:${listHtml(left.map((f) => `${f.path}: ${f.reason}`))}Outlook can keep a file locked for a while. Try again in a few minutes, or close Outlook and delete the file yourself.`) : ""}
      ${errors.length ? noteHtml("warning", `Not removed:${listHtml(errors)}`) : ""}
      ${removed.length ? `<div class="muted" style="font-size:12px;">To get a file back: restore it from the Recycle Bin, then open it in Outlook with File → Open &amp; Export → Open Outlook Data File.</div>` : ""}`;
  }

  function dupDoneHtml() {
    const cl = state.cleanup;
    const r = cl.dupDone;
    return `${noteHtml(r.errors.length ? "warning" : "info", `<strong>${plural(r.moved, "extra copy", "extra copies")} moved to "${esc(r.folder)}".</strong>${r.remaining ? ` ${r.remaining.toLocaleString("en-US")} not moved.` : ""}${r.errors.length ? listHtml(r.errors) : ""}`, "status")}
      ${cl.undone ? noteHtml("info", "✓ Undone. The mail is back where it was.", "status") : (r.moved ? `<div>Look through the folder <strong>${esc(r.folder)}</strong> in Outlook. When you are sure, delete it there. Until then you can undo this here or in the History tab.</div>` : "")}`;
  }

  function cleanupResultHtml() {
    const cl = state.cleanup;
    const u = cl.usage;
    const empties = u.folders.filter((f) => f.empty).length;
    const unread = u.folders.filter((f) => f.note.startsWith("Could not be read")).length;
    const spare = u.file_bytes - u.total_bytes;
    return `
      <div><strong>${esc(shownStoreName(cl.store))}</strong>: ${plural(u.total_items, "item")}, ${formatBytes(u.total_bytes) || "0 B"}${u.file_bytes ? `. File size: ${formatBytes(u.file_bytes)}` : ""}. ${plural(empties, "empty folder")} can be removed.</div>
      ${u.view_only ? noteHtml("info", esc(u.view_only)) : ""}
      ${unread ? noteHtml("warning", `⚠ ${plural(unread, "folder")} could not be read. Point at ⓘ to see why. They are not offered for removal.`) : ""}
      ${u.file_bytes && spare > u.file_bytes * 0.2 && spare > 200 * 1024 ** 2 ? noteHtml("info", `About ${formatBytes(spare)} of this file is not used by the items found. To shrink the file: in Outlook, right-click it → <strong>Data File Properties → Advanced → Compact Now</strong>. A large file can take hours.`) : ""}
      <div class="action-row">
        <button type="button" id="btnCleanupAll" class="btn btn-sm btn-secondary" ${empties ? "" : "disabled"}>Choose all empty folders</button>
        <button type="button" id="btnCleanupNone" class="btn btn-sm btn-secondary" ${cl.chosen.size ? "" : "disabled"}>Choose none</button>
        <button type="button" id="btnCleanupSort" class="btn btn-sm btn-secondary">${cl.sort === "size" ? "Sort by name" : "Sort by size"}</button>
      </div>
      <table class="data-table">
        <thead><tr><th scope="col" aria-label="Remove"></th><th scope="col">Folder</th><th scope="col" class="num">Items</th><th scope="col" class="num">Size</th><th scope="col" class="num">Received</th></tr></thead>
        <tbody>${cleanupRowsHtml()}</tbody>
      </table>
      <div class="muted" style="font-size:12px;">Items and size include subfolders.</div>`;
  }

  function renderCleanup() {
    const cl = state.cleanup;
    const stores = state.full.stores_info.stores || [];
    const list = (paths) => listHtml(paths.slice(0, 200).map(shownFolderName)) + (paths.length > 200 ? `<div class="muted">...and ${paths.length - 200} more</div>` : "");
    const views = {
      setup: () => (stores.length ? `
        <div class="form-grid"><label for="selCleanupStore">Data file
          <select id="selCleanupStore">${stores.map((s) =>
            `<option value="${esc(yearStoreId(s))}" ${yearStoreId(s) === cl.store ? "selected" : ""}>${esc(shownStoreName(s))}${s.size_gb ? ` (${s.size_gb} GB)` : ""}</option>`).join("")}</select>
        </label></div>
        <div class="muted" style="font-size:12px;"><strong>Scan folders</strong> shows sizes and finds empty folders. <strong>Find duplicates</strong> looks for the same email saved more than once in one PST. <strong>Find empty files</strong> checks every open PST. All three only read.</div>` : noteHtml("warning", "No store is open. Connect to Outlook first.")),
      job: () => `
        <div role="status">${{ usage: "Measuring", cleanup: "Removing empty folders from", duplicates: "Looking for duplicate mail in", dedupe: "Moving extra copies in", emptyfiles: "Checking all open PST files", removefiles: "Closing the files and moving them to the Recycle Bin" }[cl.job.kind]}${/files$/.test(cl.job.kind) ? "" : ` <strong>${esc(shownStoreName(cl.store))}</strong>`}</div>
        <progress id="cleanupProgress" class="job-progress" aria-label="Progress"></progress>
        <div id="cleanupProgressText">Looking up folders...</div>
        <div class="muted" style="font-size:12px;">You can close this window and come back later.</div>`,
      result: cleanupResultHtml,
      dupResult: dupResultHtml,
      dupDone: dupDoneHtml,
      files: filesHtml,
      filesDone: filesDoneHtml,
      filesConfirm: () => `<div>Close ${cl.filesChosen.size === 1 ? "this file" : `these ${cl.filesChosen.size} files`} in Outlook and move ${cl.filesChosen.size === 1 ? "it" : "them"} to the Recycle Bin?</div>
        ${noteHtml("warning", "Each file is checked again and stays if it holds anything. If one of your own Outlook rules files mail into one of these files, that rule stops working.", "alert")}
        <div class="card">${list([...cl.filesChosen])}</div>`,
      dupConfirm: () => `<div>Move ${plural(dupCount(), "extra copy", "extra copies")} to the folder <strong>_Cleanup</strong> of <strong>${esc(shownStoreName(cl.store))}</strong>?</div>
        ${noteHtml("info", "Nothing is deleted. Right before each move the app checks that the copy to keep is still there. You can undo this.")}
        <div class="card">${list(dupChosen().map((f) => f.path))}</div>`,
      confirm: () => {
        const paths = cleanupChosen().map((f) => f.path);
        return `<div>Remove ${plural(paths.length, "empty folder")} from <strong>${esc(shownStoreName(cl.store))}</strong>?</div>
          ${noteHtml("warning", "Each folder is checked again and stays if it is no longer empty. If one of your own Outlook rules files mail into one of these folders, that rule stops working.", "alert")}
          <div class="card">${list(paths)}</div>`;
      },
      done: () => {
        const { removed, errors } = cl.removed;
        return `${noteHtml(errors.length ? "warning" : "info", `<strong>${plural(removed.length, "empty folder")} removed.</strong>${errors.length ? ` ${plural(errors.length, "problem")}:${listHtml(errors)}` : ""}`, "status")}
          ${removed.length ? `<div class="card">${list(removed)}</div><div class="muted" style="font-size:12px;">Outlook usually keeps removed folders in Deleted Items of the same file. "Create again" makes new empty folders with the same names.</div>` : ""}`;
      },
    };
    const button = (id, label, cls = "btn-secondary", disabled = false) =>
      `<button type="button" id="${id}" class="btn ${cls}" ${disabled ? "disabled" : ""}>${label}</button>`;
    const scroll = document.getElementById("cleanupBody").scrollTop;
    document.getElementById("cleanupBody").innerHTML = (cl.error ? noteHtml("error", esc(cl.error), "alert") : "") + views[cl.phase]();
    document.getElementById("cleanupBody").scrollTop = scroll;
    const count = cl.phase === "result" || cl.phase === "confirm" ? cleanupChosen().length : 0;
    document.getElementById("cleanupFooter").innerHTML = button("btnCleanupClose", "Close") + {
      setup: () => button("btnCleanupScan", "Scan folders", "btn-primary", !cl.store || cl.busy) + button("btnDupFind", "Find duplicates", "btn-primary", !cl.store || cl.busy) + button("btnFilesFind", "Find empty files", "btn-primary", !cl.store || cl.busy),
      job: () => button("btnCleanupStop", cl.job.stopping ? "Stopping..." : "Stop", "btn-danger", cl.job.stopping),
      result: () => button("btnCleanupBack", "Another file") + button("btnCleanupReview", `Remove ${plural(count, "empty folder")}...`, "btn-primary", !count),
      dupResult: () => button("btnCleanupBack", "Back") + button("btnDupReview", `Put aside ${plural(dupCount(), "copy", "copies")}...`, "btn-primary", !dupCount()),
      files: () => button("btnCleanupBack", "Back") + button("btnFilesReview", `Remove ${plural(cl.filesChosen.size, "file")}...`, "btn-primary", !cl.filesChosen.size),
      filesConfirm: () => button("btnFilesToList", "Back", "btn-secondary", cl.busy) + button("btnFilesRemove", `Remove ${plural(cl.filesChosen.size, "file")}`, "btn-danger", cl.busy),
      filesDone: () => (cl.filesDone.left.length ? button("btnFilesRetry", cl.busy ? "Trying..." : "Try again", "btn-secondary", cl.busy) : "") + button("btnCleanupBack", "Done", "btn-primary", cl.busy),
      dupConfirm: () => button("btnDupToResult", "Back", "btn-secondary", cl.busy) + button("btnDupMove", `Move ${plural(dupCount(), "copy", "copies")}`, "btn-danger", cl.busy),
      dupDone: () => (cl.dupDone.moved && !cl.undone ? button("btnDupUndo", cl.busy ? "Undoing..." : "↩ Undo", "btn-secondary", cl.busy) : "") + button("btnCleanupBack", "Done", "btn-primary", cl.busy),
      confirm: () => button("btnCleanupToResult", "Back", "btn-secondary", cl.busy) + button("btnCleanupRemove", `Remove ${plural(count, "folder")}`, "btn-danger", cl.busy),
      done: () => (cl.removed.removed.length ? button("btnCleanupRestore", cl.busy ? "Creating..." : "↩ Create again", "btn-secondary", cl.busy) : "") + button("btnCleanupAgain", "Scan again", "btn-primary", cl.busy),
    }[cl.phase]();
    updateCleanupProgress();
    bindCleanup();
  }

  function updateCleanupProgress() {
    const { job } = state.cleanup;
    const bar = document.getElementById("cleanupProgress");
    if (!bar || !job || !job.total) return;
    bar.max = job.total;
    bar.value = job.processed;
    document.getElementById("cleanupProgressText").textContent = `${job.processed.toLocaleString("en-US")} of ${plural(job.total, job.kind === "dedupe" ? "email" : (/files$/.test(job.kind) ? "file" : "folder"))}`;
  }

  function bindCleanup() {
    const cl = state.cleanup;
    const on = (id, fn, event = "onclick") => { const el = document.getElementById(id); if (el) el[event] = fn; };
    const go = (phase) => {
      cl.phase = phase;
      cl.error = "";
      renderCleanup();
      document.querySelector("#cleanupModal .modal").focus();
    };
    const again = (id) => { renderCleanup(); document.getElementById(id)?.focus(); };
    on("btnCleanupClose", () => closeModal("cleanupModal"));
    on("selCleanupStore", (e) => { cl.store = e.target.value; }, "onchange");
    on("btnCleanupScan", startCleanupScan);
    on("btnCleanupAgain", startCleanupScan);
    on("btnCleanupBack", () => { Object.assign(cl, { usage: null, dups: null, files: null }); go("setup"); });
    on("btnFilesFind", () => runCleanupJob("emptyfiles", "/api/cleanup/find-empty-files", {}, "setup"));
    on("btnFilesReview", () => go("filesConfirm"));
    on("btnFilesToList", () => go("files"));
    on("btnFilesRemove", () => runCleanupJob("removefiles", "/api/cleanup/remove-files", { scan_job_id: cl.filesJobId, paths: [...cl.filesChosen] }, "filesConfirm"));
    on("btnFilesRetry", async () => {
      cl.busy = true;
      cl.error = "";
      renderCleanup();
      try {
        cl.filesDone = await api("/api/cleanup/retry-files", { method: "POST", body: JSON.stringify({ job_id: cl.filesRemoveId }) });
      } catch (err) {
        cl.error = err.message;
      }
      cl.busy = false;
      renderCleanup();
    });
    document.querySelectorAll("#cleanupBody [data-empty-file]").forEach((box) => {
      box.onchange = () => {
        cl.filesChosen[box.checked ? "add" : "delete"](box.dataset.emptyFile);
        const btn = document.getElementById("btnFilesReview");
        btn.textContent = `Remove ${plural(cl.filesChosen.size, "file")}...`;
        btn.disabled = !cl.filesChosen.size;
      };
    });
    on("btnDupFind", () => runCleanupJob("duplicates", "/api/cleanup/find-duplicates", { store: cl.store }, "setup"));
    on("btnDupReview", () => go("dupConfirm"));
    on("btnDupToResult", () => go("dupResult"));
    on("btnDupMove", () => runCleanupJob("dedupe", "/api/cleanup/move-duplicates", { scan_job_id: cl.dupJobId, folders: [...cl.dupFolders] }, "dupConfirm"));
    on("btnDupUndo", async () => {
      cl.busy = true;
      renderCleanup();
      const res = await undoRun(cl.dupDone.run_id);
      cl.undone = Boolean(res && !res.unknown && !(res.failed || []).length);
      cl.busy = false;
      renderCleanup();
    });
    document.querySelectorAll("#cleanupBody [data-dup-folder]").forEach((box) => {
      box.onchange = () => {
        cl.dupFolders[box.checked ? "add" : "delete"](box.dataset.dupFolder);
        const btn = document.getElementById("btnDupReview");
        btn.textContent = `Put aside ${plural(dupCount(), "copy", "copies")}...`;
        btn.disabled = !dupCount();
      };
    });
    on("btnCleanupReview", () => go("confirm"));
    on("btnCleanupToResult", () => go("result"));
    on("btnCleanupAll", () => { cleanupTree(); cl.chosen = new Set(cl.usage.folders.filter((f) => f.top).map((f) => f.path)); again("btnCleanupAll"); });
    on("btnCleanupNone", () => { cl.chosen.clear(); again("btnCleanupAll"); });
    on("btnCleanupSort", () => { cl.sort = cl.sort === "size" ? "name" : "size"; again("btnCleanupSort"); });
    on("btnCleanupRemove", () => runCleanupJob("cleanup", "/api/cleanup/remove-empty", { scan_job_id: cl.scanJobId, paths: [...cl.chosen] }, "confirm"));
    on("btnCleanupStop", async () => {
      const { job } = cl;
      job.stopping = true;
      renderCleanup();
      try {
        await api(`/api/year-split/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
      } catch (err) {
        job.stopping = false;
        toast(`Could not stop: ${err.message}`, "error");
        renderCleanup();
      }
    });
    on("btnCleanupRestore", async () => {
      cl.busy = true;
      renderCleanup();
      try {
        const res = await api("/api/cleanup/restore", { method: "POST", body: JSON.stringify({ job_id: cl.removeJobId }) });
        cl.removed = { removed: [], errors: [] };
        sourceFolderCache.clear();
        toast(`Created ${plural(res.restored, "folder")} again.`, "success");
        Object.assign(cl, { phase: "setup", error: "" });
      } catch (err) {
        cl.error = `The folders could not be created again: ${err.message}`;
      }
      cl.busy = false;
      renderCleanup();
    });
    const body = document.getElementById("cleanupBody");
    body.querySelectorAll("[data-cleanup-open]").forEach((btn) => {
      btn.onclick = () => {
        const path = btn.dataset.cleanupOpen;
        if (!cl.open.delete(path)) cl.open.add(path);
        renderCleanup();
        [...body.querySelectorAll("[data-cleanup-open]")].find((b) => b.dataset.cleanupOpen === path)?.focus();
      };
    });
    body.querySelectorAll("[data-cleanup-pick]").forEach((box) => {
      box.onchange = () => {
        const path = box.dataset.cleanupPick;
        cl.chosen[box.checked ? "add" : "delete"](path);
        renderCleanup();
        [...body.querySelectorAll("[data-cleanup-pick]")].find((b) => b.dataset.cleanupPick === path)?.focus();
      };
    });
  }

  const startCleanupScan = () => runCleanupJob("usage", "/api/cleanup/scan", { store: state.cleanup.store }, "setup");

  async function runCleanupJob(kind, url, body, backTo) {
    const cl = state.cleanup;
    if (cl.busy) return;
    Object.assign(cl, { busy: true, error: "" });
    renderCleanup();
    try {
      const res = await api(url, { method: "POST", body: JSON.stringify(body) });
      Object.assign(cl, { phase: "job", job: { id: res.job_id, kind, processed: 0, total: 0, stopping: false } });
    } catch (err) {
      Object.assign(cl, { phase: backTo, error: err.message });
    }
    cl.busy = false;
    renderCleanup();
    if (cl.phase === "job") await followCleanupJob(backTo);
  }

  async function followCleanupJob(backTo) {
    const cl = state.cleanup;
    const { job } = cl;
    let res = null;
    for (let failures = 0; ;) {
      await new Promise((resolve) => { setTimeout(resolve, 700); });
      try {
        res = await api(`/api/year-split/jobs/${encodeURIComponent(job.id)}`);
        failures = 0;
      } catch (err) {
        failures += 1;
        if (err.status !== 404 && failures < 5) continue;
        Object.assign(cl, { job: null, phase: "setup", usage: null, error: `Lost contact with this job: ${err.message} Scan again to see the folders as they are now.` });
        renderCleanup();
        return;
      }
      Object.assign(job, { processed: res.processed, total: res.total });
      if (res.status !== "running") break;
      updateCleanupProgress();
    }
    cl.job = null;
    if (job.kind === "usage") {
      if (res.status === "done") {
        const top = res.result.folders.filter((f) => !f.path.includes("/"));
        Object.assign(cl, { phase: "result", usage: res.result, scanJobId: job.id, chosen: new Set(), open: new Set(top.length === 1 ? [top[0].path] : []) });
      } else {
        Object.assign(cl, { phase: "setup", error: res.status === "cancelled" ? "" : `The scan failed: ${res.error}` });
      }
    } else if (job.kind === "duplicates") {
      if (res.status === "done") Object.assign(cl, { phase: "dupResult", dups: res.result, dupJobId: job.id, dupFolders: new Set(res.result.folders.map((f) => f.path)) });
      else Object.assign(cl, { phase: "setup", error: res.status === "cancelled" ? "" : `The search failed: ${res.error}` });
    } else if (job.kind === "emptyfiles") {
      if (res.status === "done") Object.assign(cl, { phase: "files", files: res.result.files, filesJobId: job.id, filesChosen: new Set() });
      else Object.assign(cl, { phase: "setup", error: res.status === "cancelled" ? "" : `The check failed: ${res.error}` });
    } else if (job.kind === "removefiles") {
      sourceFolderCache.clear();
      if (res.result) Object.assign(cl, { phase: "filesDone", filesDone: res.result, filesRemoveId: job.id, files: null });
      else Object.assign(cl, { phase: backTo, error: res.error });
      loadAll(true);
    } else if (job.kind === "dedupe") {
      sourceFolderCache.clear();
      if (res.result) Object.assign(cl, { phase: "dupDone", dupDone: res.result, undone: false, dups: null });
      else Object.assign(cl, { phase: backTo, error: res.error });
      loadAll(true);
    } else {
      sourceFolderCache.clear();
      if (res.result) Object.assign(cl, { phase: "done", removed: res.result, removeJobId: job.id, usage: null, chosen: new Set() });
      else Object.assign(cl, { phase: backTo, error: res.error });
      renderSourcePickers();
    }
    renderCleanup();
    if (!isModalOpen("cleanupModal")) toast(`Clean Up: ${{ usage: "the scan", cleanup: "removing folders", duplicates: "the search for duplicates", dedupe: "moving extra copies", emptyfiles: "the check for empty files", removefiles: "removing files" }[job.kind]} has finished.`, "info");
  }

  // -------------------------------------------------------------------------
  // PST reminders and attach problems (shared by Settings and Store Manager)
  // -------------------------------------------------------------------------
  function storeReminders() {
    const info = state.full.stores_info;
    const active = (info.stores || []).find((s) => s.is_active);
    const name = active?.name || info.policy.active_store?.name || "";
    const out = [];
    if (active && (active.status === "warning_size" || active.status === "over_limit")) {
      out.push({
        reason: "size_limit_rotation",
        text: `Reminder: active store '${name}' is at ${active.size_gb} of ${active.max_size_gb} GB (${active.usage_pct}%). You can set up another PST when you are ready.`,
      });
    }
    if (info.year_rollover_needed) {
      out.push({
        reason: "yearly_rotation",
        text: `Reminder: a new year has started and active store '${name}' is from an earlier year. You can set up a new PST when you are ready.`,
      });
    }
    return out;
  }

  // The last save knows whether the file is gone; the workspace warnings only say that it is not open
  function currentAttachIssue() {
    if (state.attachIssue) return state.attachIssue;
    const active = state.full.stores_info.policy.active_store;
    const open = (state.full.stores_info.stores || []).some((s) => s.is_active);
    if (!active?.path || open) return null;
    const message = (state.full.warnings || []).find((w) => w.includes(active.path) && /not open/i.test(w));
    return message ? { message, name: active.name, path: active.path, missing: null, saved: false } : null;
  }

  function storeNoticesHtml() {
    const issue = currentAttachIssue();
    return (issue
      ? noteHtml("error", `
          <strong>⚠ ${issue.saved ? "Your settings are saved, but the" : "The"} active PST could not be opened.</strong>
          <div class="wrap-anywhere">${esc(issue.message)}</div>
          <div class="wrap-anywhere">File: <code>${esc(issue.path)}</code></div>
          ${issue.missing === false ? "" : `
            <div style="margin:6px 0;">If you moved the file, choose it again below. ${issue.missing
              ? "To start with a new, empty file at this path, create it."
              : "This button opens the file, or creates a new, empty one if it is gone."}</div>
            <button type="button" class="btn btn-sm btn-primary" data-create-missing-pst>${issue.missing ? "Create this PST" : "Open or create this PST"}</button>`}`, "alert")
      : "")
      + storeReminders().map((r) => noteHtml("warning", `
          <div class="action-row" style="justify-content:space-between;">
            <span style="flex:1;">📅 ${esc(r.text)}</span>
            <button type="button" class="btn btn-xs btn-secondary" data-store-reminder="${r.reason}">Set up a new PST...</button>
          </div>`)).join("");
  }

  function bindStoreNotices(el, rerender) {
    el.querySelectorAll("[data-store-reminder]").forEach((btn) => {
      btn.onclick = () => {
        closeModal("settingsModal");
        openStoreModal("store-overview", btn.dataset.storeReminder);
      };
    });
    const create = el.querySelector("[data-create-missing-pst]");
    if (!create) return;
    create.onclick = async () => {
      const issue = currentAttachIssue();
      if (!issue) return;
      create.disabled = true;
      create.textContent = "Opening...";
      try {
        const res = await api("/api/stores/attach", {
          method: "POST",
          body: JSON.stringify({ file_path: issue.path, display_name: issue.name, set_active: true, provision_folders: true }),
        });
        state.attachIssue = null;
        await loadAll(true, true);
        toast(res.message || `Created '${issue.name}'.`, "success");
      } catch (err) {
        toast(`Could not create the PST: ${err.message}`, "error");
      }
      rerender();
    };
  }

  async function saveStorePolicy(payload) {
    const res = await api("/api/stores/policy", { method: "PUT", body: JSON.stringify(payload) });
    const active = res.state?.storage_config?.store_policy?.active_store;
    if (!("auto_attach_error" in res)) return res; // only the mail source changed
    state.attachIssue = res.auto_attach_error && active?.path
      ? {
          message: res.auto_attach_error,
          name: active.name,
          path: active.path,
          missing: /not found|not exist|missing|no such file/i.test(res.auto_attach_error),
          saved: true,
        }
      : null;
    return res;
  }

  // -------------------------------------------------------------------------
  // Helpers & Event Wiring
  // -------------------------------------------------------------------------
  // Rules, scans and PST problems belong to one connector and mean nothing for the other
  function resetConnectorState() {
    Object.assign(state.outlook, { status: null, preview: null, phase: "idle", run: { phase: "idle" } });
    state.attachIssue = null;
    if (state.year.job?.kind !== "move") {
      state.year = newYearState();
      saveYearSession();
    }
  }

  /** Show the state that came back with an edit; loading it again would wait for Outlook. */
  function showEdit(res) {
    editSeq += 1;
    applyState(res.state);
  }

  let editSeq = 0;
  let editsPending = 0;
  let editQueue = Promise.resolve();

  /** Edits run one after another, and use the state the server returns instead of loading it again. */
  function mutateAndReload(fn, okMsg = "", selectPath = null) {
    const treeEl = document.getElementById("folderTree");
    const run = async () => {
      try {
        const res = await fn();
        editSeq += 1;
        if (selectPath) {
          state.selectedFolderPath = selectPath;
          expandAncestors(selectPath);
        }
        if (res?.state?.effective_doc) applyState(res.state);
        else await loadAll(true);
        if (okMsg) toast(okMsg, "success");
      } catch (err) {
        toast(err.message, "error");
      } finally {
        editsPending -= 1;
        if (!editsPending) treeEl.removeAttribute("aria-busy");
      }
    };
    editsPending += 1;
    treeEl.setAttribute("aria-busy", "true");
    editQueue = editQueue.then(run);
    return editQueue;
  }

  async function moveFolder(sourcePath, targetParent) {
    const cut = sourcePath.lastIndexOf("/");
    const parent = cut < 0 ? "" : sourcePath.slice(0, cut);
    if (parent.toLowerCase() === targetParent.toLowerCase()) return; // already there
    const name = sourcePath.slice(cut + 1);
    await mutateAndReload(() => api("/api/tree/folder/move", {
      method: "POST",
      body: JSON.stringify({ source_path: sourcePath, target_parent_path: targetParent }),
    }), targetParent ? `Moved folder into '${targetParent}'` : "Moved folder to root level",
    targetParent ? `${targetParent}/${name}` : name);
  }

  const modalOpeners = new Map();

  function isModalOpen(id) { return !document.getElementById(id).classList.contains("hidden"); }

  function openModal(id) {
    const backdrop = document.getElementById(id);
    if (!isModalOpen(id)) modalOpeners.set(id, document.activeElement);
    backdrop.classList.remove("hidden");
    const dialog = backdrop.querySelector('[role="dialog"]');
    if (dialog) dialog.focus();
  }

  function closeModal(id) {
    const wasOpen = isModalOpen(id);
    document.getElementById(id).classList.add("hidden");
    const opener = modalOpeners.get(id);
    modalOpeners.delete(id);
    if (wasOpen && opener && opener.isConnected) opener.focus();
  }

  function handleDialogKeys(e) {
    // Escape also cancels a half-typed character in an input method editor
    if (e.isComposing) return;
    const dialog = [...document.querySelectorAll('.modal-backdrop:not(.hidden) [role="dialog"]')].pop();
    if (!dialog) return;
    if (e.key === "Escape") {
      closeModal(dialog.parentElement.id);
    } else if (e.key === "Tab") {
      const items = [...dialog.querySelectorAll("button, select, input, textarea, a[href]")].filter((x) => !x.disabled && x.offsetParent);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const at = document.activeElement;
      if (!dialog.contains(at) || (e.shiftKey && (at === first || at === dialog))) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      } else if (!e.shiftKey && at === last) {
        e.preventDefault();
        first.focus();
      }
    }
  }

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
      // Selecting text and releasing the mouse outside also ends in a click on the backdrop; only a press there closes
      let pressedOnBackdrop = false;
      bd.addEventListener("mousedown", (e) => { pressedOnBackdrop = e.target === bd; });
      bd.addEventListener("click", (e) => { if (e.target === bd && pressedOnBackdrop) closeModal(bd.id); });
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
        showEdit(res);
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

    document.getElementById("btnSortTree").onclick = () => {
      state.sortTree = !state.sortTree;
      localStorage.setItem("mrs_sort_tree", state.sortTree ? "1" : "0");
      if (!state.full) return;
      applyTreeOrder();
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
        resetConnectorState();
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
    document.getElementById("btnApplyOutlook").onclick = openOutlookRulesModal;
    document.getElementById("btnOutlookApply").onclick = applyOutlookRules;
    document.getElementById("btnOutlookRepreview").onclick = () => {
      loadOutlookStatus();
      previewOutlookRules();
    };
    document.getElementById("btnSplitByYear").onclick = openYearSplitModal;
    document.getElementById("btnCleanup").onclick = openCleanupModal;
    document.addEventListener("keydown", handleDialogKeys);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) scheduleYearPoll(0); });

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
        await moveFolder(payload.folderPath, "");
      }
    });

    // Source Inbox quick switcher in Column 1 + click-to-copy path chips
    document.getElementById("selQuickSourceInbox").onchange = (e) => pickStore(e.target.value);
    bindSourceTree();
    document.getElementById("chkSourceSubfolders").onchange = (e) => {
      const cur = currentSource();
      return switchSource(cur.store, withoutSubfolders(cur.path) + (e.target.checked ? SUBFOLDERS : ""));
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
    // A one-line box drops line breaks, which would glue together a column copied from Excel
    document.getElementById("mailSearch").addEventListener("paste", (e) => {
      const text = e.clipboardData?.getData("text/plain") || "";
      if (!/[\n\r\t]/.test(text.trim())) return;
      e.preventDefault();
      const inp = e.target;
      const list = text.split(/[\n\r\t]+/).map((t) => t.trim()).filter(Boolean).join("; ");
      inp.setRangeText(list, inp.selectionStart, inp.selectionEnd, "end");
      inp.dispatchEvent(new Event("input", { bubbles: true }));
    });
    document.getElementById("btnSelectShownMails").onclick = () => {
      state.selectedMailIds = new Set(state.mails.map((m) => m.entry_id));
      renderMails();
    };
    document.getElementById("btnRefreshMails").onclick = () => {
      const store = state.pickingStore || currentSource().store;
      sourceFolderCache.clear();
      loadSourceFolders(store, true);
      return loadAll(true, true);
    };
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
  }

  state.year = newYearState();
  bindGlobalEvents();
  // The rule tree is shown at once; Outlook may need a while, or not answer at all
  api("/api/state?local=true")
    .then((full) => { if (!state.full) applyState(full, false); })
    .catch(() => {}) // loadAll reports the problem
    .then(() => loadAll(Boolean(state.full)))
    .then(() => { if (state.full) restoreYearSession(); });
})();
