(() => {
  "use strict";

  const base = window.APP_BASE || "";
  const body = document.getElementById("library-body");
  const filterInput = document.getElementById("library-filter");
  const sortSelect = document.getElementById("library-sort");
  const directionButton = document.getElementById("sort-direction");
  const onlySynced = document.getElementById("only-synced");
  const countLabel = document.getElementById("library-count");
  const scanInfo = document.getElementById("scan-info");

  const saved = JSON.parse(localStorage.getItem("librarySort") || "{}");
  const state = {
    books: [],
    sort: saved.sort || "added",
    // Newest first is the natural reading of "date added" / "release date".
    desc: saved.desc ?? true,
    filter: "",
    onlySynced: saved.onlySynced || false,
  };

  const collator = new Intl.Collator(undefined, { sensitivity: "base", numeric: true });

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);
  }

  function toast(message, kind = "secondary") {
    const area = document.getElementById("toast-area");
    const el = document.createElement("div");
    el.className = `toast align-items-center text-bg-${kind} border-0`;
    el.setAttribute("role", "status");
    el.innerHTML = `<div class="d-flex"><div class="toast-body">${escapeHtml(message)}</div>
      <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button></div>`;
    area.appendChild(el);
    const instance = new bootstrap.Toast(el, { delay: 5000 });
    el.addEventListener("hidden.bs.toast", () => el.remove());
    instance.show();
  }

  function formatDate(value) {
    if (!value) return "";
    const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    if (typeof value === "string" && /^\d{4}$/.test(value)) return value;
    return date.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric",
      timeZone: typeof value === "string" ? "UTC" : undefined });
  }

  function seriesLabel(book) {
    if (!book.series) return "";
    return book.series_index != null ? `${book.series} #${+book.series_index}` : book.series;
  }

  // Missing values always sort last, whichever direction.
  function compare(a, b) {
    const dir = state.desc ? -1 : 1;
    const pick = {
      title: (x) => x.title_sort || x.title,
      author: (x) => x.author_sort || "",
      series: (x) => x.series || "",
      added: (x) => x.added_at || 0,
      published: (x) => x.published || "",
    }[state.sort];
    const va = pick(a);
    const vb = pick(b);
    const emptyA = va === "" || va === 0;
    const emptyB = vb === "" || vb === 0;
    if (emptyA !== emptyB) return emptyA ? 1 : -1;
    let result = typeof va === "number" ? va - vb : collator.compare(va, vb);
    if (result === 0 && state.sort === "series") result = (a.series_index ?? 0) - (b.series_index ?? 0);
    if (result === 0 && state.sort === "author") {
      result = collator.compare(a.series || "~", b.series || "~") || (a.series_index ?? 0) - (b.series_index ?? 0);
    }
    if (result === 0) result = collator.compare(a.title_sort || a.title, b.title_sort || b.title);
    return result * dir;
  }

  function visibleBooks() {
    const terms = state.filter.toLowerCase().split(/\s+/).filter(Boolean);
    return state.books
      .filter((book) => !state.onlySynced || book.sync)
      .filter((book) => {
        if (!terms.length) return true;
        const haystack = `${book.title} ${book.authors.join(" ")} ${book.series}`.toLowerCase();
        return terms.every((term) => haystack.includes(term));
      })
      .sort(compare);
  }

  function progressCell(book) {
    if (!book.progress) return "";
    const pct = Math.round(book.progress.percent);
    const when = formatDate(book.progress.timestamp);
    return `<div class="d-flex align-items-center gap-2" title="${escapeHtml(book.progress.device)} · ${escapeHtml(when)}">
      <div class="progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100">
        <div class="progress-bar ${pct >= 100 ? "bg-success" : ""}" style="width:${pct}%"></div></div>
      <small>${pct}%</small></div>`;
  }

  function row(book) {
    const authors = escapeHtml(book.authors.join(", "));
    const series = escapeHtml(seriesLabel(book));
    const formats = book.formats.map((f) => f.toUpperCase()).join(" · ");
    const syncTitle = book.kobo_ok
      ? "Sync to the Kobo, and list under 'On my e-readers' in OPDS"
      : "Not an EPUB, so the Kobo won't get it; still listed under 'On my e-readers' in OPDS";
    return `<tr data-id="${book.id}">
      <td class="cover-col"><img class="cover" loading="lazy" alt=""
        src="${base}/api/library/books/${book.id}/cover" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'cover-missing',innerHTML:'<i class=\\'bi bi-book\\'></i>'}))"></td>
      <td><div class="book-title">${escapeHtml(book.title)}</div>
        <div class="book-sub d-lg-none">${series}</div>
        <div class="book-sub">${formats}</div></td>
      <td>${authors}</td>
      <td class="d-none d-lg-table-cell">${series}</td>
      <td class="d-none d-md-table-cell text-nowrap">${formatDate(book.added_at)}</td>
      <td class="d-none d-md-table-cell text-nowrap">${escapeHtml(formatDate(book.published))}</td>
      <td class="d-none d-sm-table-cell">${progressCell(book)}</td>
      <td class="text-center"><input type="checkbox" class="form-check-input sync-toggle" ${book.sync ? "checked" : ""}
        title="${syncTitle}" aria-label="Sync ${escapeHtml(book.title)}"></td>
      <td class="text-end actions">
        ${window.KINDLE_ENABLED ? `<button class="btn btn-sm btn-outline-primary kindle-btn" title="Send to Kindle">
          <i class="bi bi-send"></i><span class="d-none d-xl-inline ms-1">Kindle</span></button>` : ""}
        <button class="btn btn-sm btn-outline-danger delete-btn" title="Delete from the library">
          <i class="bi bi-trash"></i></button>
      </td>
    </tr>`;
  }

  function render() {
    const books = visibleBooks();
    const synced = state.books.filter((b) => b.sync).length;
    countLabel.textContent = `${books.length === state.books.length ? "" : `${books.length} of `}${state.books.length} books · ${synced} synced`;
    body.innerHTML = books.length
      ? books.map(row).join("")
      : `<tr><td colspan="9" class="text-center text-body-secondary py-5">No books match.</td></tr>`;
    document.querySelectorAll("th.sortable").forEach((th) => {
      th.classList.toggle("active", th.dataset.sort === state.sort);
      th.classList.toggle("asc", th.dataset.sort === state.sort && !state.desc);
    });
    sortSelect.value = state.sort;
    directionButton.innerHTML = `<i class="bi ${state.desc ? "bi-sort-down" : "bi-sort-up"}"></i>`;
    onlySynced.checked = state.onlySynced;
    localStorage.setItem("librarySort", JSON.stringify({ sort: state.sort, desc: state.desc, onlySynced: state.onlySynced }));
  }

  async function load() {
    const response = await fetch(`${base}/api/library/books`);
    if (!response.ok) {
      body.innerHTML = `<tr><td colspan="9" class="text-danger py-5 text-center">Could not load the library.</td></tr>`;
      return;
    }
    const data = await response.json();
    state.books = data.books;
    if (data.last_scan) {
      scanInfo.textContent = `Last scan ${new Date(data.last_scan.at * 1000).toLocaleString()} ` +
        `(${data.last_scan.added} added, ${data.last_scan.updated} updated, ${data.last_scan.removed} removed).`;
    }
    render();
  }

  function setSort(key) {
    if (state.sort === key) {
      state.desc = !state.desc;
    } else {
      state.sort = key;
      state.desc = key === "added" || key === "published";
    }
    render();
  }

  async function postJson(url, payload, method = "POST") {
    const response = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: payload === undefined ? undefined : JSON.stringify(payload),
    });
    let data = {};
    try { data = await response.json(); } catch (_) { /* empty body */ }
    return { ok: response.ok && data.ok !== false, data };
  }

  body.addEventListener("change", async (event) => {
    const box = event.target.closest(".sync-toggle");
    if (!box) return;
    const id = Number(box.closest("tr").dataset.id);
    const book = state.books.find((b) => b.id === id);
    box.disabled = true;
    const { ok, data } = await postJson(`${base}/api/library/books/${id}/sync`, { enabled: box.checked });
    box.disabled = false;
    if (!ok) {
      box.checked = !box.checked;
      toast(data.message || "Could not change sync.", "danger");
      return;
    }
    book.sync = box.checked;
    render();
    if (book.sync && !book.kobo_ok) toast(`${book.title} isn't an EPUB, so only OPDS readers will see it.`, "warning");
  });

  body.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const id = Number(button.closest("tr").dataset.id);
    const book = state.books.find((b) => b.id === id);
    if (button.classList.contains("kindle-btn")) {
      button.disabled = true;
      button.innerHTML = `<span class="spinner-border spinner-border-sm"></span>`;
      const { ok, data } = await postJson(`${base}/api/library/books/${id}/kindle`);
      button.disabled = false;
      button.innerHTML = `<i class="bi bi-send"></i><span class="d-none d-xl-inline ms-1">Kindle</span>`;
      toast(data.message || (ok ? "Sent." : "Sending failed."), ok ? "success" : "danger");
    } else if (button.classList.contains("delete-btn")) {
      const files = `${book.folder || "(library root)"} — ${book.formats.map((f) => f.toUpperCase()).join(", ")}`;
      if (!window.confirm(`Delete "${book.title}" from the library?\n\nThis removes the files from disk:\n${files}`)) return;
      button.disabled = true;
      const { ok, data } = await postJson(`${base}/api/library/books/${id}`, undefined, "DELETE");
      if (!ok) {
        button.disabled = false;
        toast(data.message || "Delete failed.", "danger");
        return;
      }
      state.books = state.books.filter((b) => b.id !== id);
      render();
      toast(`Deleted "${book.title}".`, "success");
    }
  });

  document.querySelectorAll("th.sortable").forEach((th) => th.addEventListener("click", () => setSort(th.dataset.sort)));
  sortSelect.addEventListener("change", () => setSort(sortSelect.value));
  directionButton.addEventListener("click", () => { state.desc = !state.desc; render(); });
  onlySynced.addEventListener("change", () => { state.onlySynced = onlySynced.checked; render(); });
  let filterTimer;
  filterInput.addEventListener("input", () => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => { state.filter = filterInput.value; render(); }, 120);
  });

  document.getElementById("rescan-button").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    const { ok, data } = await postJson(`${base}/api/library/rescan`, {});
    button.disabled = false;
    if (ok) {
      const s = data.stats;
      toast(`Rescanned: ${s.added} added, ${s.updated} updated, ${s.removed} removed.`, "success");
      load();
    } else {
      toast(data.message || "Rescan failed.", "danger");
    }
  });

  load();
})();
