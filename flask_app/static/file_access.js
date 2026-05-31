(() => {
  const audioExts = ['.mp3', '.wav', '.ogg', '.m4a', '.flac'];
  let timelineChart = null;

  const timeframeLabels = {
    last6hours: 'Letzte 6 Stunden',
    last24hours: 'Letzte 24 Stunden',
    '7days': 'Letzte 7 Tage',
    '14days': 'Letzte 14 Tage',
    '30days': 'Letzte 30 Tage',
    '365days': 'Letzte 365 Tage'
  };

  const safeDecode = (value) => {
    try {
      return decodeURIComponent(value);
    } catch {
      return value;
    }
  };

  const normalizePath = (path) => {
    if (!path) return '';
    return path
      .replace(/\\/g, '/')
      .replace(/^\/+/, '');
  };

  const encodePath = (path) => {
    const normalized = normalizePath(path);
    if (!normalized) return '';
    return normalized
      .split('/')
      .map(segment => encodeURIComponent(safeDecode(segment)))
      .join('/');
  };

  const isAudio = (path) =>
    audioExts.some(ext => path.toLowerCase().endsWith(ext));

  const destroyTimelineChart = () => {
    if (!timelineChart) return;
    try {
      timelineChart.destroy();
    } catch {
      // ignore chart cleanup errors
    }
    timelineChart = null;
  };

  const formatTimelineLabel = (bucket, timeframe) => {
    if (timeframe === 'last6hours' || timeframe === 'last24hours') {
      const bucketDate = new Date(bucket);
      const now = new Date();
      const isCurrentHour =
        bucketDate.getFullYear() === now.getFullYear() &&
        bucketDate.getMonth() === now.getMonth() &&
        bucketDate.getDate() === now.getDate() &&
        bucketDate.getHours() === now.getHours();
      const bucketEnd = isCurrentHour ? now : new Date(bucketDate.getTime() + 3600 * 1000);
      return `${bucketDate.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })} - ${bucketEnd.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
    }

    if (timeframe === '7days' || timeframe === '14days' || timeframe === '30days') {
      const localDate = new Date(bucket);
      return localDate.toLocaleDateString();
    }

    if (timeframe === '365days') {
      const [year, month] = bucket.split('-');
      const dateObj = new Date(year, month - 1, 1);
      return dateObj.toLocaleString([], { month: 'short', year: 'numeric' });
    }

    return bucket;
  };

  const renderTimelineChart = (canvas, timeline, timeframe) => {
    if (!canvas || typeof Chart === 'undefined') return;
    destroyTimelineChart();
    timelineChart = new Chart(canvas.getContext('2d'), {
      type: 'bar',
      data: {
        labels: timeline.map(item => formatTimelineLabel(item.bucket, timeframe)),
        datasets: [{
          label: 'Zugriffe',
          data: timeline.map(item => item.count),
          borderWidth: 2
        }]
      },
      options: {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { display: false } },
        scales: {
          x: { title: { display: true, text: 'Zeitraum' } },
          y: {
            title: { display: true, text: 'Zugriffe' },
            beginAtZero: true,
            ticks: { precision: 0 }
          }
        }
      }
    });
  };

  const highlightFile = (filePath) => {
    const normalized = normalizePath(filePath);
    const target = document.querySelector(`.play-file[data-url="${normalized}"]`);
    if (target) {
      target.classList.add('search-highlight');
      target.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  };

  const openFolder = (folderPath, filePath) => {
    const normalizedFolder = normalizePath(folderPath);
    const normalizedFile = normalizePath(filePath);
    const payload = { folder: normalizedFolder || '', file: normalizedFile || '' };
    sessionStorage.setItem('pendingFolderOpen', JSON.stringify(payload));

    const url = normalizedFolder ? `/path/${encodePath(normalizedFolder)}` : '/';
    if (window.PageRouter && typeof window.PageRouter.loadPage === 'function') {
      window.PageRouter.loadPage(url, { push: true, scroll: true });
      return;
    }
    window.location.href = url;
  };

  const initFileAccess = () => {
    const table = document.getElementById('file-access-table');
    const modalEl = document.getElementById('fileAccessTimelineModal');
    const modalPath = document.getElementById('fileAccessTimelinePath');
    const modalStatus = document.getElementById('fileAccessTimelineStatus');
    const emptyState = document.getElementById('fileAccessTimelineEmpty');
    const chartWrap = document.getElementById('fileAccessTimelineChartWrap');
    const chartCanvas = document.getElementById('fileAccessTimelineChart');
    if (!table || table.dataset.bound) return;
    table.dataset.bound = '1';

    if (modalEl && !modalEl.dataset.bound) {
      modalEl.addEventListener('hidden.bs.modal', () => {
        destroyTimelineChart();
        if (modalPath) modalPath.textContent = '';
        if (modalStatus) {
          modalStatus.textContent = '';
          modalStatus.classList.add('d-none');
        }
        if (emptyState) emptyState.classList.add('d-none');
        if (chartWrap) chartWrap.classList.remove('d-none');
      });
      modalEl.dataset.bound = '1';
    }

    table.querySelectorAll('.play-access-btn').forEach(btn => {
      const path = normalizePath(btn.dataset.path || '');
      if (!path) return;

      if (!isAudio(path)) {
        btn.innerHTML = '<i class="bi bi-download"></i>';
        btn.setAttribute('title', 'Download');
        btn.setAttribute('aria-label', 'Download');
        btn.addEventListener('click', () => {
          window.location.href = `/media/${encodePath(path)}`;
        });
        return;
      }

      btn.addEventListener('click', () => {
        const activePlayer = (typeof player !== 'undefined' && player) ? player : window.player;
        if (activePlayer && typeof activePlayer.loadTrack === 'function') {
          activePlayer.loadTrack(path);
        }
      });
    });

    table.querySelectorAll('.timeline-access-btn').forEach(btn => {
      const path = normalizePath(btn.dataset.path || '');
      if (!path) return;

      btn.addEventListener('click', async () => {
        if (!modalEl || !modalPath || !modalStatus || !emptyState || !chartWrap || !chartCanvas || !window.bootstrap) {
          return;
        }

        const timeframe = table.dataset.timeframe || 'last24hours';
        const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
        modalPath.textContent = path;
        modalStatus.textContent = `Lade Zugriffe für ${timeframeLabels[timeframe] || timeframe} ...`;
        modalStatus.classList.remove('d-none');
        emptyState.classList.add('d-none');
        chartWrap.classList.add('d-none');
        destroyTimelineChart();
        modal.show();

        try {
          const params = new URLSearchParams({ path, timeframe });
          const response = await fetch(`/api/file_access_timeline?${params.toString()}`, { cache: 'no-store' });
          const data = await response.json().catch(() => ({}));
          if (!response.ok) {
            throw new Error(data.error || 'Timeline konnte nicht geladen werden.');
          }

          const timeline = Array.isArray(data.timeline) ? data.timeline : [];
          const pathCount = Number(data.path_count || 0);
          if (pathCount > 1) {
            modalStatus.textContent = `Aggregiert ueber ${pathCount} Pfade.`;
            modalStatus.classList.remove('d-none');
          } else {
            modalStatus.classList.add('d-none');
          }
          if (!timeline.length) {
            emptyState.classList.remove('d-none');
            chartWrap.classList.add('d-none');
            return;
          }

          chartWrap.classList.remove('d-none');
          renderTimelineChart(chartCanvas, timeline, data.timeframe || timeframe);
        } catch (error) {
          modalStatus.textContent = error.message || 'Timeline konnte nicht geladen werden.';
          modalStatus.classList.remove('d-none');
          emptyState.classList.add('d-none');
          chartWrap.classList.add('d-none');
        }
      });
    });

    table.querySelectorAll('.folder-open-btn').forEach(btn => {
      const folder = normalizePath(btn.dataset.folder || '');
      const file = normalizePath(btn.dataset.file || '');
      btn.addEventListener('click', () => {
        // If we're already on the app page, load directly.
        if (window.PageRegistry?.getCurrent?.() === 'app' && typeof loadDirectory === 'function') {
          loadDirectory(folder).then(() => highlightFile(file));
        } else {
          openFolder(folder, file);
        }
      });
    });
  };

  if (window.PageRegistry && typeof window.PageRegistry.register === 'function') {
    window.PageRegistry.register('file_access', {
      init: initFileAccess,
      destroy: destroyTimelineChart
    });
  }
})();
