(() => {
  function initFileindexBrowser() {
    const configEl = document.getElementById('fib-config');
    if (!configEl) return;

    let config;
    try {
      config = JSON.parse(configEl.textContent);
    } catch {
      return;
    }

    const { data_url, columns } = config;

    const tbody       = document.getElementById('fib-tbody');
    const pagination  = document.getElementById('fib-pagination');
    const pageInfo    = document.getElementById('fib-page-info');
    const totalLabel  = document.getElementById('fib-total-label');
    const perPageSel  = document.getElementById('fib-per-page');
    const resetBtn    = document.getElementById('fib-reset-filters');

    if (!tbody || tbody.dataset.bound) return;
    tbody.dataset.bound = '1';

    let currentPage = 1;
    let debounceTimer = null;

    // Collect filter values
    function getFilters() {
      const params = {};
      document.querySelectorAll('.fib-filter-input').forEach(input => {
        const val = input.value.trim();
        if (val) params[`f_${input.dataset.col}`] = val;
      });
      return params;
    }

    async function loadPage(page) {
      tbody.innerHTML = `<tr><td colspan="${columns.length}" class="text-center text-muted py-4">Wird geladen…</td></tr>`;
      pagination.innerHTML = '';
      pageInfo.textContent = '';

      const params = new URLSearchParams({
        page,
        per_page: perPageSel.value,
        ...getFilters()
      });

      let result;
      try {
        const res = await fetch(`${data_url}?${params}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        result = await res.json();
      } catch (err) {
        tbody.innerHTML = `<tr><td colspan="${columns.length}" class="text-danger text-center py-4">Fehler beim Laden: ${err.message}</td></tr>`;
        return;
      }

      currentPage = result.page;
      totalLabel.textContent = `${result.total.toLocaleString('de')} Einträge`;

      // Render rows
      if (!result.data.length) {
        tbody.innerHTML = `<tr><td colspan="${columns.length}" class="text-center text-muted py-4">Keine Treffer</td></tr>`;
      } else {
        const frag = document.createDocumentFragment();
        result.data.forEach(row => {
          const tr = document.createElement('tr');
          tr.innerHTML = columns.map(([key]) => {
            const val = row[key] ?? '';
            return `<td class="text-nowrap" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;" title="${esc(String(val))}">${esc(String(val))}</td>`;
          }).join('');
          frag.appendChild(tr);
        });
        tbody.innerHTML = '';
        tbody.appendChild(frag);
      }

      // Render pagination
      renderPagination(result.page, result.pages);
      pageInfo.textContent = `Seite ${result.page} / ${result.pages}  (${result.per_page} pro Seite)`;
    }

    function renderPagination(page, pages) {
      pagination.innerHTML = '';
      if (pages <= 1) return;

      const MAX_VISIBLE = 7;
      let start = Math.max(1, page - Math.floor(MAX_VISIBLE / 2));
      let end   = Math.min(pages, start + MAX_VISIBLE - 1);
      if (end - start < MAX_VISIBLE - 1) start = Math.max(1, end - MAX_VISIBLE + 1);

      function addItem(label, targetPage, disabled = false, active = false) {
        const li = document.createElement('li');
        li.className = `page-item${disabled ? ' disabled' : ''}${active ? ' active' : ''}`;
        const a = document.createElement('a');
        a.className = 'page-link';
        a.href = '#';
        a.innerHTML = label;
        if (!disabled && !active) {
          a.addEventListener('click', e => { e.preventDefault(); loadPage(targetPage); });
        }
        li.appendChild(a);
        pagination.appendChild(li);
      }

      addItem('&laquo;', page - 1, page === 1);
      if (start > 1) { addItem('1', 1); if (start > 2) addItem('…', null, true); }
      for (let p = start; p <= end; p++) addItem(p, p, false, p === page);
      if (end < pages) { if (end < pages - 1) addItem('…', null, true); addItem(pages, pages); }
      addItem('&raquo;', page + 1, page === pages);
    }

    function scheduleLoad() {
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => { currentPage = 1; loadPage(1); }, 350);
    }

    // Filter inputs
    document.querySelectorAll('.fib-filter-input').forEach(input => {
      input.addEventListener('input', scheduleLoad);
      input.addEventListener('keydown', e => { if (e.key === 'Enter') { clearTimeout(debounceTimer); loadPage(1); } });
    });

    // Per-page selector
    perPageSel.addEventListener('change', () => { currentPage = 1; loadPage(1); });

    // Reset button
    resetBtn.addEventListener('click', () => {
      document.querySelectorAll('.fib-filter-input').forEach(i => { i.value = ''; });
      currentPage = 1;
      loadPage(1);
    });

    // Initial load
    loadPage(1);
  }

  function esc(str) {
    if (window.escapeHtml) return window.escapeHtml(str);
    return str.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  if (window.PageRegistry && typeof window.PageRegistry.register === 'function') {
    window.PageRegistry.register('fileindex_browser', { init: initFileindexBrowser });
  }
})();
