(() => {
  let root = null;
  let form = null;
  let els = {};
  let inputHandler = null;
  let changeHandler = null;
  let quickHandler = null;
  let downloadPdfHandler = null;
  let downloadPngHandler = null;
  let debounceTimer = null;
  let previewController = null;
  let lastPngUrl = null;
  let lastPngBlob = null;

  function $(id) {
    return document.getElementById(id);
  }

  function buildFormData() {
    const fd = new FormData(form);
    // Checkboxes are omitted from FormData when unchecked — send explicit values.
    fd.set('shadow_enabled', els.shadowEnabled.checked ? 'true' : 'false');
    fd.set('show_url', els.showUrl.checked ? 'true' : 'false');
    fd.set('wifi_hidden', els.wifiHidden.checked ? 'true' : 'false');
    return fd;
  }

  function syncRangeOutputs() {
    els.logoScaleOut.textContent = `${els.logoScale.value} %`;
    els.shadowOpacityOut.textContent = `${els.shadowOpacity.value} %`;
    els.shadowGrowOut.textContent = `${Number(els.shadowGrow.value).toFixed(1).replace('.', ',')}×`;
    els.shadowBlurOut.textContent = `${els.shadowBlur.value} %`;
  }

  function normalizeHex(value) {
    if (!value) return null;
    const s = String(value).trim();
    let m = /^#?([0-9a-fA-F]{3})$/.exec(s);
    if (m) return '#' + m[1].split('').map((c) => c + c).join('').toLowerCase();
    m = /^#?([0-9a-fA-F]{6})$/.exec(s);
    if (m) return '#' + m[1].toLowerCase();
    return null;
  }

  // Resolve any CSS color (a var() value, rgb(), name) to #rrggbb via the browser.
  function colorToHex(value) {
    if (!value) return null;
    const direct = normalizeHex(value);
    if (direct) return direct;
    const probe = document.createElement('span');
    probe.style.color = value;
    probe.style.display = 'none';
    document.body.appendChild(probe);
    const rgb = getComputedStyle(probe).color;
    probe.remove();
    const m = /rgba?\(([^)]+)\)/.exec(rgb);
    if (!m) return null;
    const [r, g, b] = m[1].split(',').map((x) => parseFloat(x.trim()));
    const to = (n) => Math.max(0, Math.min(255, Math.round(n || 0))).toString(16).padStart(2, '0');
    return '#' + to(r) + to(g) + to(b);
  }

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function setColor(which, hex) {
    const h = normalizeHex(hex) || hex;
    if (which === 'fill') {
      els.fill.value = h;
      els.fillHex.value = h;
    } else {
      els.back.value = h;
      els.backHex.value = h;
    }
  }

  function applyLogoChoiceState() {
    const choice = (form.querySelector('input[name="logo_choice"]:checked') || {}).value || 'white';
    const isCustom = choice === 'custom';
    const noLogo = choice === 'none';

    els.customLogoField.hidden = !isCustom;

    root.querySelectorAll('[data-disable-when-no-logo]').forEach((node) => {
      node.classList.toggle('qrg-disabled', noLogo);
    });
  }

  function applyModeState() {
    const wifi = currentMode() === 'wifi';
    els.urlCard.hidden = wifi;
    els.wifiCard.hidden = !wifi;
    // A password is irrelevant for an open network.
    els.wifiPasswordField.hidden = wifi && els.wifiEnc.value === 'nopass';
    if (els.showUrlLabel) {
      els.showUrlLabel.textContent = wifi
        ? 'Netzwerkname & Passwort im PDF anzeigen'
        : 'URL im PDF anzeigen';
    }
  }

  function setError(message) {
    if (!els.errorMsg) return;
    if (message) {
      els.errorMsg.textContent = message;
      els.errorMsg.hidden = false;
    } else {
      els.errorMsg.textContent = '';
      els.errorMsg.hidden = true;
    }
  }

  function setDownloadsEnabled(enabled) {
    els.downloadPdf.disabled = !enabled;
    els.downloadPng.disabled = !enabled;
  }

  function currentMode() {
    const checked = form.querySelector('input[name="mode"]:checked');
    return (checked && checked.value) || 'url';
  }

  function hasRequiredInput() {
    return currentMode() === 'wifi'
      ? !!els.wifiSsid.value.trim()
      : !!els.url.value.trim();
  }

  async function refreshPreview() {
    if (!hasRequiredInput()) {
      els.preview.classList.remove('is-visible');
      const hint = els.empty.querySelector('p');
      if (hint) {
        hint.textContent = currentMode() === 'wifi'
          ? 'Gib einen Netzwerknamen (SSID) ein, um eine Vorschau zu sehen.'
          : 'Gib eine URL ein, um eine Vorschau zu sehen.';
      }
      els.empty.hidden = false;
      els.spinner.hidden = true;
      setDownloadsEnabled(false);
      setError('');
      return;
    }

    if (previewController) previewController.abort();
    previewController = new AbortController();
    const signal = previewController.signal;

    els.spinner.hidden = false;
    els.empty.hidden = true;
    setError('');

    try {
      const response = await fetch('/admin/qr_generator/preview', {
        method: 'POST',
        body: buildFormData(),
        credentials: 'same-origin',
        signal,
      });

      if (!response.ok) {
        let msg = 'Vorschau konnte nicht erstellt werden.';
        try {
          const data = await response.json();
          if (data && data.error) msg = data.error;
        } catch (_) { /* ignore */ }
        throw new Error(msg);
      }

      const blob = await response.blob();
      if (signal.aborted) return;

      if (lastPngUrl) URL.revokeObjectURL(lastPngUrl);
      lastPngBlob = blob;
      lastPngUrl = URL.createObjectURL(blob);
      els.preview.src = lastPngUrl;
      els.preview.classList.add('is-visible');
      setDownloadsEnabled(true);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      setError(err && err.message ? err.message : 'Vorschau fehlgeschlagen.');
      setDownloadsEnabled(false);
    } finally {
      if (!signal.aborted) els.spinner.hidden = true;
    }
  }

  function schedulePreview() {
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(refreshPreview, 280);
  }

  function triggerBrowserDownload(blob, filename) {
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  }

  function suggestedName(ext) {
    const base = (els.subtitle.value || els.title.value || 'qr-code')
      .trim()
      .replace(/[^A-Za-z0-9._-]+/g, '_')
      .replace(/^[._]+|[._]+$/g, '') || 'qr-code';
    return `${base}.${ext}`;
  }

  async function downloadPdf() {
    if (!hasRequiredInput()) return;
    els.downloadPdf.disabled = true;
    setError('');
    try {
      const response = await fetch('/admin/qr_generator/pdf', {
        method: 'POST',
        body: buildFormData(),
        credentials: 'same-origin',
      });
      if (!response.ok) {
        let msg = 'PDF konnte nicht erstellt werden.';
        try {
          const data = await response.json();
          if (data && data.error) msg = data.error;
        } catch (_) { /* ignore */ }
        throw new Error(msg);
      }
      const blob = await response.blob();
      triggerBrowserDownload(blob, suggestedName('pdf'));
    } catch (err) {
      setError(err && err.message ? err.message : 'PDF-Download fehlgeschlagen.');
    } finally {
      els.downloadPdf.disabled = false;
    }
  }

  function downloadPng() {
    if (!lastPngBlob) return;
    triggerBrowserDownload(lastPngBlob, suggestedName('png'));
  }

  function init() {
    root = $('qrGenerator');
    form = $('qrgForm');
    if (!root || !form) return;

    els = {
      url: $('qrgUrl'),
      urlCard: $('qrgUrlCard'),
      wifiCard: $('qrgWifiCard'),
      wifiSsid: $('qrgWifiSsid'),
      wifiPassword: $('qrgWifiPassword'),
      wifiPasswordField: $('qrgWifiPasswordField'),
      wifiEnc: $('qrgWifiEnc'),
      wifiHidden: $('qrgWifiHidden'),
      customLogoField: $('qrgCustomLogoField'),
      logoScale: $('qrgLogoScale'),
      logoScaleOut: $('qrgLogoScaleOut'),
      shadowEnabled: $('qrgShadowEnabled'),
      shadowOpacity: $('qrgShadowOpacity'),
      shadowOpacityOut: $('qrgShadowOpacityOut'),
      shadowGrow: $('qrgShadowGrow'),
      shadowGrowOut: $('qrgShadowGrowOut'),
      shadowBlur: $('qrgShadowBlur'),
      shadowBlurOut: $('qrgShadowBlurOut'),
      fill: $('qrgFill'),
      fillHex: $('qrgFillHex'),
      back: $('qrgBack'),
      backHex: $('qrgBackHex'),
      title: $('qrgTitle'),
      subtitle: $('qrgSubtitle'),
      showUrl: $('qrgShowUrl'),
      showUrlLabel: $('qrgShowUrlLabel'),
      preview: $('qrgPreview'),
      spinner: $('qrgSpinner'),
      empty: $('qrgEmpty'),
      errorMsg: $('qrgErrorMsg'),
      downloadPdf: $('qrgDownloadPdf'),
      downloadPng: $('qrgDownloadPng'),
    };

    syncRangeOutputs();
    applyLogoChoiceState();
    applyModeState();
    setDownloadsEnabled(false);

    inputHandler = (event) => {
      const target = event.target;
      if (target) {
        if (target.type === 'range') {
          syncRangeOutputs();
        } else if (target.id === 'qrgFill') {
          els.fillHex.value = target.value;
        } else if (target.id === 'qrgBack') {
          els.backHex.value = target.value;
        } else if (target.id === 'qrgFillHex') {
          const h = normalizeHex(target.value);
          if (h) els.fill.value = h;
        } else if (target.id === 'qrgBackHex') {
          const h = normalizeHex(target.value);
          if (h) els.back.value = h;
        }
      }
      schedulePreview();
    };
    changeHandler = (event) => {
      const target = event.target;
      if (target && target.name === 'logo_choice') applyLogoChoiceState();
      if (target && (target.name === 'mode' || target.id === 'qrgWifiEnc')) applyModeState();
      schedulePreview();
    };
    quickHandler = (event) => {
      const btn = event.target.closest('.qrg-quick-btn');
      if (!btn || !form.contains(btn)) return;
      event.preventDefault();
      const which = btn.dataset.target;
      let hex = btn.dataset.color;
      if (!hex && btn.dataset.source) {
        const value = btn.dataset.source === 'header' ? cssVar('--brand-navy') : cssVar('--light-background');
        hex = colorToHex(value);
      }
      if (which && hex) {
        setColor(which, hex);
        schedulePreview();
      }
    };

    form.addEventListener('input', inputHandler);
    form.addEventListener('change', changeHandler);
    form.addEventListener('click', quickHandler);

    downloadPdfHandler = downloadPdf;
    downloadPngHandler = downloadPng;
    els.downloadPdf.addEventListener('click', downloadPdfHandler);
    els.downloadPng.addEventListener('click', downloadPngHandler);

    if (hasRequiredInput()) refreshPreview();
  }

  function destroy() {
    if (debounceTimer) clearTimeout(debounceTimer);
    if (previewController) previewController.abort();
    if (lastPngUrl) {
      URL.revokeObjectURL(lastPngUrl);
      lastPngUrl = null;
      lastPngBlob = null;
    }
    if (form && inputHandler) form.removeEventListener('input', inputHandler);
    if (form && changeHandler) form.removeEventListener('change', changeHandler);
    if (form && quickHandler) form.removeEventListener('click', quickHandler);
    if (els.downloadPdf && downloadPdfHandler) els.downloadPdf.removeEventListener('click', downloadPdfHandler);
    if (els.downloadPng && downloadPngHandler) els.downloadPng.removeEventListener('click', downloadPngHandler);
    root = form = null;
    els = {};
  }

  if (window.PageRegistry && typeof window.PageRegistry.register === 'function') {
    window.PageRegistry.register('qr_generator', { init, destroy });
  }
})();
