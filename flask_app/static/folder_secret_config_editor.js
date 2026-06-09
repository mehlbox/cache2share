(() => {

    let ALPHABET = [];
    let data = [];
    let editing = new Set();
    let pendingDelete = null;

    // helper to format DD.MM.YYYY → YYYY-MM-DD
    function formatISO(d) {
      const [dd, mm, yyyy] = d.split('.');
      return (dd && mm && yyyy) ? `${yyyy}-${mm}-${dd}` : '';
    }

    // load from server
    async function loadData() {
      try {
        const res = await fetch('/admin/folder_secret_config_editor/data');
        data = await res.json();
        render();
      } catch (err) {
        console.error(err);
      }
    }

    // send delete/update actions
    async function sendAction(payload) {
      await fetch('/admin/folder_secret_config_editor/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      await loadData();
    }

    // delete record after confirmation
    function deleteRec(secret) {
      sendAction({ action: 'delete', secret });
    }

    // build all cards
    function render() {
      const cont = document.getElementById('records');
      cont.innerHTML = '';

      data.forEach(rec => {
        const key = rec.secret;
        const isEdit = editing.has(key);
        const expired = (formatISO(rec.validity) && new Date(formatISO(rec.validity)) < new Date());
        const collapseId = `collapse-${key}`;
        const folderNames = rec.folders.map(f => f.foldername).join(', ') || '(keine Ordner)';

        // ── outer card ──────────────────────────────────────────────
        const wrapper = document.createElement('div');
        wrapper.className = 'config-card';
        wrapper.dataset.secret = key;

        // ── header ─────────────────────────────────────────────────
        const header = document.createElement('div');
        header.className = 'config-card-header';
        header.setAttribute('data-bs-toggle', 'collapse');
        header.setAttribute('data-bs-target', `#${collapseId}`);
        header.setAttribute('aria-expanded', 'false');
        header.setAttribute('aria-controls', collapseId);

        const icon = document.createElement('i');
        icon.className = 'bi bi-folder2 folder-icon';
        header.appendChild(icon);

        const titleEl = document.createElement('span');
        titleEl.className = 'header-title';
        titleEl.textContent = folderNames;
        header.appendChild(titleEl);

        const badge = document.createElement('span');
        badge.className = `badge-validity ${expired ? 'expired' : 'valid'}`;
        badge.textContent = expired ? '! abgelaufen' : formatISO(rec.validity) ? rec.validity : '–';
        header.appendChild(badge);

        const chevron = document.createElement('i');
        chevron.className = 'bi bi-chevron-down chevron';
        header.appendChild(chevron);

        // toggle chevron via BS collapse events
        wrapper.appendChild(header);

        // ── collapsible body ────────────────────────────────────────
        const collapseDiv = document.createElement('div');
        collapseDiv.className = isEdit ? 'collapse show' : 'collapse';
        collapseDiv.id = collapseId;

        // sync chevron direction
        collapseDiv.addEventListener('show.bs.collapse', () => header.setAttribute('aria-expanded', 'true'));
        collapseDiv.addEventListener('hide.bs.collapse', () => header.setAttribute('aria-expanded', 'false'));

        const body = document.createElement('div');
        body.className = 'config-card-body';

        // ── View mode ──────────────────────────────────────────────
        if (!isEdit) {
          const grid = document.createElement('div');
          grid.className = 'config-info-grid';

          // left: secret + validity
          const left = document.createElement('div');

          const secLabel = document.createElement('div');
          secLabel.className = 'config-label';
          secLabel.textContent = 'Secret';
          const secVal = document.createElement('div');
          secVal.className = 'config-value';
          secVal.textContent = rec.secret;
          left.appendChild(secLabel);
          left.appendChild(secVal);

          const valLabel = document.createElement('div');
          valLabel.className = 'config-label';
          valLabel.textContent = 'Gültig bis';
          const valVal = document.createElement('div');
          valVal.className = 'config-value';
          valVal.textContent = rec.validity || '–';
          left.appendChild(valLabel);
          left.appendChild(valVal);

          grid.appendChild(left);

          // right: link to the QR code generator, carrying as much context as possible
          const genWrap = document.createElement('div');
          genWrap.className = 'qr-generator-wrap';
          const genLink = document.createElement('a');
          genLink.className = 'btn btn-sm btn-outline-primary qr-generator-btn';
          genLink.innerHTML = '<i class="bi bi-qr-code me-1"></i>QR-Code Generator';
          genLink.setAttribute('data-ajax-nav', '');
          const secretUrl = `${window.location.origin}?secret=${encodeURIComponent(key)}`;
          const subtitle = (rec.folders || []).map(f => f.foldername).filter(Boolean).join(', ');
          const params = new URLSearchParams({ url: secretUrl, subtitle, valid_to: rec.validity || '' });
          genLink.href = `/admin/qr_generator?${params.toString()}`;
          genWrap.appendChild(genLink);
          grid.appendChild(genWrap);

          body.appendChild(grid);

        } else {
          // ── Edit mode ────────────────────────────────────────────
          const secDiv = document.createElement('div');
          secDiv.className = 'mb-3';
          const secLabel = document.createElement('label');
          secLabel.className = 'config-label';
          secLabel.textContent = 'Secret';
          const secInput = document.createElement('input');
          secInput.className = 'form-control form-control-sm';
          secInput.type = 'text';
          secInput.value = rec.secret;
          secInput.dataset.field = 'secret';
          secDiv.appendChild(secLabel);
          secDiv.appendChild(secInput);
          body.appendChild(secDiv);

          const valDiv = document.createElement('div');
          valDiv.className = 'mb-3';
          const valLabel = document.createElement('label');
          valLabel.className = 'config-label';
          valLabel.textContent = 'Gültig bis';
          const valInput = document.createElement('input');
          valInput.className = 'form-control form-control-sm';
          valInput.type = 'date';
          valInput.value = formatISO(rec.validity);
          valInput.dataset.field = 'validity';
          valDiv.appendChild(valLabel);
          valDiv.appendChild(valInput);
          body.appendChild(valDiv);
        }

        // ── Folders ────────────────────────────────────────────────
        const folderTitle = document.createElement('div');
        folderTitle.className = 'config-section-title';
        folderTitle.textContent = 'Ordner';
        body.appendChild(folderTitle);

        rec.folders.forEach((f, i) => {
          const row = document.createElement('div');
          row.className = isEdit ? 'config-folder-row edit-mode' : 'config-folder-row';

          if (!isEdit) {
            // name
            const nameCol = document.createElement('div');
            const nl = document.createElement('div');
            nl.className = 'config-folder-label';
            nl.textContent = 'Ordnername';
            const nv = document.createElement('div');
            nv.className = 'config-folder-val';
            nv.textContent = f.foldername;
            nameCol.appendChild(nl);
            nameCol.appendChild(nv);
            row.appendChild(nameCol);

            // path
            const pathCol = document.createElement('div');
            const pl = document.createElement('div');
            pl.className = 'config-folder-label';
            pl.textContent = 'Ordnerpfad';
            const pv = document.createElement('div');
            pv.className = 'config-folder-val';
            pv.textContent = f.folderpath;
            pathCol.appendChild(pl);
            pathCol.appendChild(pv);
            row.appendChild(pathCol);

          } else {
            // editable name
            const nameInput = document.createElement('input');
            nameInput.className = 'form-control form-control-sm';
            nameInput.placeholder = 'Ordnername';
            nameInput.value = f.foldername;
            nameInput.dataset.field = `foldername-${i}`;
            row.appendChild(nameInput);

            // editable path
            const pathInput = document.createElement('input');
            pathInput.className = 'form-control form-control-sm';
            pathInput.placeholder = 'Ordnerpfad';
            pathInput.value = f.folderpath;
            pathInput.dataset.field = `folderpath-${i}`;
            row.appendChild(pathInput);

            // remove button
            const remBtn = document.createElement('button');
            remBtn.className = 'btn btn-sm btn-danger';
            remBtn.type = 'button';
            remBtn.innerHTML = '<i class="bi bi-trash3"></i>';
            remBtn.title = 'Ordner entfernen';
            remBtn.addEventListener('click', () => removeFolder(key, i));
            row.appendChild(remBtn);
          }

          body.appendChild(row);
        });

        if (isEdit) {
          const addFolderBtn = document.createElement('button');
          addFolderBtn.className = 'btn btn-sm mt-1 mb-2';
          addFolderBtn.type = 'button';
          addFolderBtn.innerHTML = '<i class="bi bi-plus-lg me-1"></i>Ordner hinzufügen';
          addFolderBtn.addEventListener('click', () => addFolder(key));
          body.appendChild(addFolderBtn);
        }

        // ── Actions ────────────────────────────────────────────────
        const actions = document.createElement('div');
        actions.className = 'config-actions';

        if (!isEdit) {
          const openBtn = document.createElement('button');
          openBtn.className = 'btn btn-sm';
          openBtn.innerHTML = '<i class="bi bi-box-arrow-up-right me-1"></i>Öffnen';
          openBtn.onclick = () => window.open(`/?secret=${encodeURIComponent(rec.secret)}`, '_self');
          actions.appendChild(openBtn);

          const copyBtn = document.createElement('button');
          copyBtn.className = 'btn btn-sm';
          copyBtn.innerHTML = '<i class="bi bi-clipboard me-1"></i>Kopieren';
          copyBtn.onclick = () => toClipboard(`${window.location.origin}/?secret=${encodeURIComponent(rec.secret)}`);
          actions.appendChild(copyBtn);

          const editBtn = document.createElement('button');
          editBtn.className = 'btn btn-sm';
          editBtn.innerHTML = '<i class="bi bi-pencil me-1"></i>Bearbeiten';
          editBtn.type = 'button';
          editBtn.addEventListener('click', (e) => { e.stopPropagation(); editing.add(key); render(); });
          actions.appendChild(editBtn);
        }

        const cloneBtn = document.createElement('button');
        cloneBtn.className = 'btn btn-sm';
        cloneBtn.innerHTML = '<i class="bi bi-copy me-1"></i>Klonen';
        cloneBtn.type = 'button';
        cloneBtn.addEventListener('click', () => cloneRec(key));
        actions.appendChild(cloneBtn);

        if (isEdit || expired) {
          const renewBtn = document.createElement('button');
          renewBtn.className = 'btn btn-sm';
          renewBtn.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i>Erneuern';
          renewBtn.type = 'button';
          renewBtn.addEventListener('click', () => renewRec(key));
          actions.appendChild(renewBtn);
        }

        const delBtn = document.createElement('button');
        delBtn.className = 'btn btn-sm btn-danger delete-btn';
        delBtn.innerHTML = '<i class="bi bi-trash3 me-1"></i>Löschen';
        delBtn.type = 'button';
        delBtn.dataset.secret = key;
        actions.appendChild(delBtn);

        if (isEdit) {
          const saveBtn = document.createElement('button');
          saveBtn.className = 'btn btn-sm';
          saveBtn.innerHTML = '<i class="bi bi-check-lg me-1"></i>Speichern';
          saveBtn.type = 'button';
          saveBtn.style.borderColor = '#059669';
          saveBtn.style.color = '#059669';
          saveBtn.addEventListener('click', () => saveRec(key));
          actions.appendChild(saveBtn);

          const cancelBtn = document.createElement('button');
          cancelBtn.className = 'btn btn-sm';
          cancelBtn.innerHTML = '<i class="bi bi-x-lg me-1"></i>Abbrechen';
          cancelBtn.type = 'button';
          cancelBtn.addEventListener('click', () => cancelEdit(key));
          actions.appendChild(cancelBtn);
        }

        body.appendChild(actions);
        collapseDiv.appendChild(body);
        wrapper.appendChild(collapseDiv);
        cont.appendChild(wrapper);
      }); // end forEach
    } // end render()

    // generate a unique secret
    function generateSecret(existing) {
      let s;
      do {
        s = Array.from({length:32}, () => ALPHABET[Math.floor(Math.random()*ALPHABET.length)]).join('');
      } while (existing.includes(s));
      return s;
    }

    // CRUD helpers
    function cancelEdit(secret) {
      editing.delete(secret);
      // If this was a new record that was never saved, remove it
      const originalExists = data.some(r => r.secret === secret && !editing.has(secret));
      loadData(); // Reload to discard changes
    }
    function cloneRec(secret) {
      const idx = data.findIndex(r => r.secret === secret);
      const rec = JSON.parse(JSON.stringify(data[idx]));
      const existing = data.map(r => r.secret);
      rec.secret = generateSecret(existing);
      const futureDate = new Date();
      futureDate.setDate(futureDate.getDate() + 35);
      // Format as DD.MM.YYYY for validity input
      const dd = String(futureDate.getDate()).padStart(2, '0');
      const mm = String(futureDate.getMonth() + 1).padStart(2, '0');
      const yyyy = futureDate.getFullYear();
      rec.validity = `${dd}.${mm}.${yyyy}`;
      data.splice(idx+1, 0, rec);
      editing.add(rec.secret);
      render();
      // Auto-expand the cloned item
      setTimeout(() => {
        const collapseEl = document.getElementById(`collapse-${rec.secret}`);
        if (collapseEl) {
          const bsCollapse = new bootstrap.Collapse(collapseEl, { toggle: false });
          bsCollapse.show();
        }
      }, 100);
    }
    async function renewRec(secret) {
      // find current record
      const rec = data.find(r => r.secret === secret);
      if (!rec) return;

      // generate a fresh unique secret
      const existing = data.map(r => r.secret);
      const newSecret = generateSecret(existing);

      // validity = today + 35 days, formatted as YYYY-MM-DD
      const future = new Date();
      future.setDate(future.getDate() + 35);
      const yyyy = future.getFullYear();
      const mm = String(future.getMonth() + 1).padStart(2, '0');
      const dd = String(future.getDate()).padStart(2, '0');
      const validity = `${yyyy}-${mm}-${dd}`;

      // keep folders unchanged
      const folders = rec.folders.map(f => ({
        foldername: f.foldername,
        folderpath: f.folderpath
      }));

      // persist via existing endpoint
      await sendAction({
        action: 'update',
        oldSecret: secret,
        newSecret,
        validity,
        folders
      });
    }
    function addFolder(secret) {
      data.find(r => r.secret === secret).folders.push({foldername:'', folderpath:''});
      render();
    }
    function removeFolder(secret, i) {
      data.find(r => r.secret === secret).folders.splice(i,1);
      render();
    }

    async function saveRec(secret) {
      const card = document.querySelector(`[data-secret="${secret}"]`);
      const newSecret = card.querySelector('input[data-field="secret"]').value.trim();
      const validity = card.querySelector('input[data-field="validity"]').value;
      const rec = data.find(r => r.secret === secret);
      const folders = rec.folders.map((_, i) => ({
        foldername: card.querySelector(`input[data-field="foldername-${i}"]`).value.trim(),
        folderpath: card.querySelector(`input[data-field="folderpath-${i}"]`).value.trim()
      }));

      if (!newSecret || data.some(r => r.secret !== secret && r.secret === newSecret)) {
        return alert('Secret must be unique and non-empty');
      }
      if (!validity) {
        return alert('Validity required');
      }
      if (folders.some(f => !f.foldername || !f.folderpath)) {
        return alert('Folder entries cannot be empty');
      }

      await sendAction({
        action: 'update',
        oldSecret: secret,
        newSecret,
        validity,
        folders
      });
      editing.delete(secret);
      await loadData();
    }


    let addBtnHandler = null;
    let deleteClickHandler = null;
    let confirmDeleteHandler = null;

    function bindHandlers() {
      const root = document.getElementById('records');
      if (!root || root.dataset.bound) return false;
      root.dataset.bound = '1';

      const dataScript = document.getElementById('folder-config-page-data');
      if (dataScript) {
        try {
          const parsed = JSON.parse(dataScript.textContent || '{}');
          if (Array.isArray(parsed.alphabet)) {
            ALPHABET = parsed.alphabet;
          } else if (typeof parsed.alphabet === 'string') {
            ALPHABET = parsed.alphabet.split('');
          } else {
            ALPHABET = [];
          }
        } catch (err) {
          console.error('Failed to parse folder config data', err);
        }
      }

      addBtnHandler = () => {
        const existing = data.map(r => r.secret);
        const newSecret = generateSecret(existing);
        data.push({ secret: newSecret, validity: new Date().toISOString().slice(0,10), folders: [] });
        editing.add(newSecret);
        render();
        setTimeout(() => {
          const collapseEl = document.getElementById(`collapse-${newSecret}`);
          if (collapseEl) {
            const bsCollapse = new bootstrap.Collapse(collapseEl, { toggle: false });
            bsCollapse.show();
          }
        }, 100);
      };

      const addBtn = document.getElementById('add-btn');
      if (addBtn) addBtn.addEventListener('click', addBtnHandler);

      deleteClickHandler = (e) => {
        if (e.target.matches('.delete-btn')) {
          pendingDelete = e.target.dataset.secret;
          const modal = new bootstrap.Modal(document.getElementById('confirmDeleteModal'));
          modal.show();
        }
      };
      document.addEventListener('click', deleteClickHandler);

      confirmDeleteHandler = () => {
        if (pendingDelete) deleteRec(pendingDelete);
        pendingDelete = null;
        const modal = bootstrap.Modal.getInstance(document.getElementById('confirmDeleteModal'));
        if (modal) modal.hide();
      };
      const confirmBtn = document.querySelector('.confirm-delete');
      if (confirmBtn) confirmBtn.addEventListener('click', confirmDeleteHandler);

      return true;
    }

    function unbindHandlers() {
      const addBtn = document.getElementById('add-btn');
      if (addBtn && addBtnHandler) addBtn.removeEventListener('click', addBtnHandler);
      addBtnHandler = null;

      if (deleteClickHandler) document.removeEventListener('click', deleteClickHandler);
      deleteClickHandler = null;

      const confirmBtn = document.querySelector('.confirm-delete');
      if (confirmBtn && confirmDeleteHandler) confirmBtn.removeEventListener('click', confirmDeleteHandler);
      confirmDeleteHandler = null;
    }

    function initFolderConfigPage() {
      data = [];
      editing = new Set();
      pendingDelete = null;

      if (!bindHandlers()) return;
      loadData();
    }

    function destroyFolderConfigPage() {
      unbindHandlers();
    }

    if (window.PageRegistry && typeof window.PageRegistry.register === 'function') {
      window.PageRegistry.register('folder_secret_config', {
        init: initFolderConfigPage,
        destroy: destroyFolderConfigPage
      });
    }

})();
