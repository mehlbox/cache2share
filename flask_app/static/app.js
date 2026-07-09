// Define global variables to track music files and the current index.
let currentMusicFiles = []; // Array of objects with at least { path, index }
let currentMusicIndex = -1; // Index of the current music file
let currentTrackPath  = "";
let activeTranscriptAudio = ""; // Audio file that matches the currently open transcript.

function getMainContainer() {
  return document.querySelector('main');
}

function getSearchContainer() {
  return document.querySelector('search');
}

function viewSearch() {
  // Hide the main container and show the search container
  const mainContainer = getMainContainer();
  const searchContainer = getSearchContainer();
  if (!mainContainer || !searchContainer) return;
  mainContainer.style.display = 'none';
  searchContainer.style.display = 'block';
}

function viewMain() {
  // Hide the search container and show the main container
  const mainContainer = getMainContainer();
  const searchContainer = getSearchContainer();
  if (!mainContainer || !searchContainer) return;
  searchContainer.style.display = 'none';
  mainContainer.style.display = 'block';
}


// Helper function: decode each segment then re-encode to avoid double encoding.
function encodeSubpath(subpath) {
  if (!subpath) return '';
  return subpath
    .split('/')
    .map(segment => encodeURIComponent(decodeURIComponent(segment)))
    .join('/');
}

function safeHtml(value) {
  if (window.escapeHtml) return window.escapeHtml(value);
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  }[char]));
}

function sanitizeMarkup(html) {
  return window.sanitizeHtml ? window.sanitizeHtml(html) : String(html ?? '');
}

function cssEscapeValue(value) {
  const raw = String(value ?? '');
  if (window.CSS && typeof window.CSS.escape === 'function') {
    return window.CSS.escape(raw);
  }
  return raw.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

function findPlayFileByUrl(url) {
  return document.querySelector(`.play-file[data-url="${cssEscapeValue(url)}"]`);
}

// Convert a timecode string like "00:17" or "01:02:03" into total seconds.
function parseTimecode(text) {
  const parts = text.trim().split(':').map(part => parseInt(part, 10));
  if (parts.some(Number.isNaN) || parts.length < 2 || parts.length > 3) return null;

  const hasHours = parts.length === 3;
  const [hours, minutes, seconds] = hasHours ? parts : [0, parts[0], parts[1]];

  if (seconds < 0 || seconds > 59) return null;
  if (minutes < 0 || (hasHours && minutes > 59)) return null;
  if (hours < 0) return null;

  return hours * 3600 + minutes * 60 + seconds;
}

// Add click handlers to transcript timecodes so they seek the matching audio.
function attachTranscriptTimecodes(audioPath) {
  const container = document.getElementById('transcriptContent');
  const targetAudio = audioPath || activeTranscriptAudio;
  if (!container || !targetAudio) return;

  container.querySelectorAll('code').forEach(codeEl => {
    if (codeEl.closest('pre')) return;
    const label = codeEl.textContent.trim();
    const seconds = parseTimecode(label);
    if (seconds === null) return;

    codeEl.classList.add('timecode-link');
    codeEl.title = `Zu ${label} springen`;
    codeEl.setAttribute('role', 'button');
    codeEl.setAttribute('tabindex', '0');
    codeEl.addEventListener('click', () => jumpToTimecode(seconds, targetAudio));
    codeEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        jumpToTimecode(seconds, targetAudio);
      }
    });
  });
}

// Ensure we load the right track (if needed) and jump to the requested time.
function jumpToTimecode(seconds, relUrl) {
  if (!relUrl || seconds === null) return;

  const updateTrackState = () => {
    currentTrackPath = relUrl;
    const matchIdx = currentMusicFiles.findIndex(file => file.path === relUrl);
    currentMusicIndex = matchIdx !== -1 ? matchIdx : -1;
  };

  const seekWhenReady = () => {
    player.audio.currentTime = Math.min(
      seconds,
      Number.isFinite(player.audio.duration) ? player.audio.duration : seconds
    );
    player.audio.play();
    player.updateTimeline();
  };

  updateTrackState();

  if (player.currentRelUrl === relUrl) {
    if (typeof player.showPlayer === 'function') {
      player.showPlayer();
    }
    if (player.audio.readyState >= 1) {
      seekWhenReady();
    } else {
      player.audio.addEventListener('loadedmetadata', seekWhenReady, { once: true });
    }
    return;
  }

  player.audio.addEventListener('loadedmetadata', seekWhenReady, { once: true });

  const trackLink = findPlayFileByUrl(relUrl);
  if (trackLink) {
    trackLink.click();
  } else {
    player.loadTrack(relUrl);
  }
}

// Global variable for gallery images (updated from current folder)
let currentGalleryImages = [];

// Fallback thumbnail (camera icon) when thumbnail generation is unavailable
const thumbnailFallbackData = 'data:image/svg+xml;utf8,' + encodeURIComponent(
  `<svg xmlns="http://www.w3.org/2000/svg" width="320" height="200" viewBox="0 0 320 200">
    <rect width="100%" height="100%" fill="#e5e5e5"/>
    <g fill="#333" stroke="#333" stroke-width="4">
      <rect x="100" y="60" width="120" height="80" rx="10" ry="10" fill="none"/>
      <rect x="125" y="40" width="30" height="20" rx="4" ry="4" fill="#333" stroke="none"/>
      <circle cx="160" cy="100" r="24" fill="none"/>
      <circle cx="160" cy="100" r="10" fill="#333" stroke="none"/>
      <circle cx="205" cy="75" r="5" fill="#333" stroke="none"/>
    </g>
  </svg>`
);

function handleThumbnailError(imgEl) {
  imgEl.onerror = null; // Prevent infinite loop
  imgEl.src = thumbnailFallbackData;
  imgEl.classList.add('thumbnail-fallback');
  const item = imgEl.closest('.image-item');
  if (item) {
    item.classList.add('loaded');
  }
}

function handleThumbnailLoad(imgEl) {
  // Some servers return 204 for missing thumbs, which triggers load with zero dimensions
  if (!imgEl.naturalWidth || !imgEl.naturalHeight) {
    handleThumbnailError(imgEl);
    return;
  }
  const item = imgEl.closest('.image-item');
  if (item) {
    item.classList.add('loaded');
  }
}

function paintFile() {
  // Highlight the currently playing file.
  // After a page reload currentTrackPath may be empty, so fall back to the
  // URL the audio player already restored from sessionStorage.
  const trackPath = currentTrackPath || (typeof player !== 'undefined' && player.currentRelUrl) || '';
  if (trackPath) {
    const currentMusicFile = currentMusicFiles.find(file => file.path === trackPath);
    if (currentMusicFile) {
      const currentMusicFileElement = findPlayFileByUrl(currentMusicFile.path);
      if (currentMusicFileElement) {
        const fileItem = currentMusicFileElement.closest('.file-item');
        fileItem.classList.add('currently-playing');
      }
    }
  }
}

function renderContent(data) {
  const esc = safeHtml;

  // Show offline warning when directory listing is served from cache.
  const offlineAlert = document.getElementById('offline-alert');
  if (offlineAlert) {
    offlineAlert.classList.toggle('d-none', !data.source_offline);
  }

  // Render breadcrumbs
  let breadcrumbHTML = '';
  data.breadcrumbs.forEach((crumb, index) => {
    const crumbPath = String(crumb.path || '');
    const crumbName = String(crumb.name || '');
    breadcrumbHTML += `<a href="#" class="breadcrumb-link" data-path="${esc(crumbPath)}">${esc(crumbName)}</a>`;
    if (index < data.breadcrumbs.length - 1) {
      breadcrumbHTML += `<span class="separator">&#8203;&gt;</span>`;
    }
  });
  document.getElementById('breadcrumbs').innerHTML = breadcrumbHTML;

  const imageFiles = data.files.filter(file => file.file_type === 'image');
  const nonImageFiles = data.files.filter(file => file.file_type !== 'image');

  // Check for image-only directory (no subdirectories, at least one file, all images)
  const isImageOnly = data.directories.length === 0
    && imageFiles.length > 0
    && nonImageFiles.length === 0;

  let contentHTML = '';

  if (isImageOnly) {
    // Display thumbnails grid
    contentHTML += '<div class="images-grid">';
    imageFiles.forEach(file => {
      const filePath = String(file.path || '');
      const fileName = String(file.name || '');
      const fileType = String(file.file_type || '');
      const encodedPath = encodeSubpath(filePath);
      const thumbUrl = `${encodedPath}?thumbnail=true`;
      contentHTML += `
        <div class="image-item">
          
          <a href="#" class="play-file image-link"
             data-url="${esc(filePath)}"
             data-file-type="${esc(fileType)}">
            <img
              src="/media/${thumbUrl}"
              data-thumb-url="/media/${thumbUrl}"
              data-full-url="/media/${encodedPath}"
              class="thumbnail"
              onload="handleThumbnailLoad(this)"
              onerror="handleThumbnailError(this)"
            />
          </a>
          <span class="file-name">${esc(fileName)}</span>
        </div>
      `;
    });
    contentHTML += '</div>';
  } else {
    let share_link = '';
    // Render directories normally
    if (data.directories.length > 0) {
      const areAllShort = data.directories.every(dir => dir.name.length <= 8);
      if (areAllShort && data.breadcrumbs.length !== 1) {
        contentHTML += '<div class="directories-grid">';
        data.directories.forEach(dir => {
          const dirPath = String(dir.path || '');
          const dirName = String(dir.name || '');
          if (dir.broken) {
            const icon = data.breadcrumbs.length === 1 ? '<i class="bi bi-exclamation-triangle-fill text-warning"></i>' : '<i class="bi bi-folder"></i>';
            contentHTML += `<div class="directory-item"><span class="directory-no-cache">${icon} ${esc(dirName)}</span></div>`;
            return;
          }
          if (dir.offline) {
            const icon = data.breadcrumbs.length === 1 ? '<i class="bi bi-exclamation-triangle-fill text-warning"></i>' : '<i class="bi bi-folder"></i>';
            contentHTML += `<div class="directory-item"><a href="#" class="directory-link" data-path="${esc(dirPath)}">${icon} ${esc(dirName)}</a></div>`;
            return;
          }
          if (admin_enabled && data.breadcrumbs.length != 1 && dir.share) {
            share_link = `<a href="#" class="create-share" data-url="${esc(dirPath)}"><i class="bi bi-gear"></i></a>`;
          } else {
            share_link = '';
          }
          contentHTML += `<div class="directory-item"><a href="#" class="directory-link" data-path="${esc(dirPath)}"><i class="bi bi-folder"></i> ${esc(dirName)}</a>
          ${share_link}
          </div>`;
        });
        contentHTML += '</div>';
      } else {
        contentHTML += '<ul>';
        if (data.breadcrumbs.length === 1 && Array.isArray(data.folder_today) && data.folder_today.length > 0) {
          contentHTML += `<li class="directory-item"><a href="#" class="directory-link" data-path="heute"><i class="bi bi-calendar2-day"></i> Heute</a></li>`;
        } else if (data.breadcrumbs.length === 1 && Array.isArray(data.folder_yesterday) && data.folder_yesterday.length > 0) {
          contentHTML += `<li class="directory-item"><a href="#" class="directory-link" data-path="gestern"><i class="bi bi-calendar2-day"></i> Gestern</a></li>`;
        }
        if (data.breadcrumbs.length === 1 && data.toplist_enabled) {
          contentHTML += `<li class="directory-item"><a href="#" class="directory-link" data-path="toplist"><i class="bi bi-graph-up"></i> häufig angehört</a></li>`;
        }
        
        data.directories.forEach(dir => {
          const dirPath = String(dir.path || '');
          const dirName = String(dir.name || '');
          if (dir.broken) {
            const icon = data.breadcrumbs.length === 1 ? '<i class="bi bi-exclamation-triangle-fill text-warning"></i>' : '<i class="bi bi-folder"></i>';
            contentHTML += `<li class="directory-item"><span class="directory-no-cache">${icon} ${esc(dirName)}</span></li>`;
            return;
          }
          if (dir.offline) {
            const icon = data.breadcrumbs.length === 1 ? '<i class="bi bi-exclamation-triangle-fill text-warning"></i>' : '<i class="bi bi-folder"></i>';
            contentHTML += `<li class="directory-item"><a href="#" class="directory-link" data-path="${esc(dirPath)}">${icon} ${esc(dirName)}</a></li>`;
            return;
          }
          if (admin_enabled && data.breadcrumbs.length != 1 && dir.share) {
            share_link = `<a href="#" class="create-share" data-url="${esc(dirPath)}"><i class="bi bi-gear"></i></a>`;
          } else {
            share_link = '';
          }
          let link_symbol = '<i class="bi bi-folder"></i>';
          if (dirPath.includes('toplist')) {
            link_symbol = '<i class="bi bi-star"></i>';
          } else {
            link_symbol = '<i class="bi bi-folder"></i>';
          }
          contentHTML += `<li class="directory-item"><a href="#" class="directory-link" data-path="${esc(dirPath)}">${link_symbol} ${esc(dirName)}</a>${share_link}</li>`;
        });
        contentHTML += '</ul>';
      }
    }
    // Add search link at top level above directories/files
    if (data.breadcrumbs.length === 1) {
      contentHTML = `<ul><li class="link-item" onclick="viewSearch()"><a onclick="viewSearch()" class="link-link"><i class="bi bi-search"></i> Suche</a></li></ul>` + contentHTML;
    }

    // Render files (including music and non-image files)
    currentMusicFiles = [];
    if (nonImageFiles.length > 0) {
      contentHTML += '<ul>';
      nonImageFiles.forEach((file, idx) => {
        const filePath = String(file.path || '');
        const fileType = String(file.file_type || '');
        const fileName = String(file.name || '');
        const displayName = fileName.replace('.mp3', '');
        if (file.broken) {
          let brokenSymbol = fileType === 'music' ? '<i class="bi bi-volume-up text-secondary"></i>' : '<i class="bi bi-file-earmark text-secondary"></i>';
          contentHTML += `<li class="file-item"><span class="directory-no-cache">${brokenSymbol} <span class="text-secondary">${esc(displayName)}</span></span></li>`;
          return;
        }
        let symbol = '<i class="bi bi-file-earmark"></i>';
        if (fileType === 'music') {
          symbol = '<i class="bi bi-volume-up"></i>';
          currentMusicFiles.push({ path: filePath, index: idx, title: displayName });
        } else if (fileType === 'image') {
          symbol = '<i class="bi bi-image"></i>';
        } else if (fileName.toLowerCase().endsWith('.sng')) {
          symbol = '<i class="bi bi-music-note-list"></i>';
        }
        const indexAttr = fileType === 'music' ? ` data-index="${currentMusicFiles.length - 1}"` : '';
        contentHTML += `<li class="file-item">
                  <a href="#" class="play-file"${indexAttr} data-url="${esc(filePath)}" data-file-type="${esc(fileType)}">${symbol} ${esc(displayName)}</a>`;
        if (file.has_transcript) {
          contentHTML += `<a href="#" class="show-transcript" data-url="${esc(file.transcript_url || '')}" data-audio-url="${esc(filePath)}" title="Show Transcript"><i class="bi bi-journal-text"></i></a>`;
        }
        contentHTML += `</li>`;
      });
      contentHTML += '</ul>';
    }

    // Show images in preview grid after the file list
    if (imageFiles.length > 0) {
      contentHTML += '<div class="images-grid">';
      imageFiles.forEach(file => {
        const filePath = String(file.path || '');
        const fileName = String(file.name || '');
        const fileType = String(file.file_type || '');
        if (file.broken) {
          contentHTML += `
            <div class="image-item">
              <span class="directory-no-cache">
                <i class="bi bi-image text-secondary" style="font-size:2rem"></i>
                <span class="file-name text-secondary">${esc(fileName)}</span>
              </span>
            </div>`;
          return;
        }
        const encodedPath = encodeSubpath(filePath);
        const thumbUrl = `${encodedPath}?thumbnail=true`;
        contentHTML += `
          <div class="image-item">
            
            <a href="#" class="play-file image-link"
               data-url="${esc(filePath)}"
               data-file-type="${esc(fileType)}">
              <img
                src="/media/${thumbUrl}"
                data-thumb-url="/media/${thumbUrl}"
                data-full-url="/media/${encodedPath}"
                class="thumbnail"
                onload="handleThumbnailLoad(this)"
                onerror="handleThumbnailError(this)"
              />
            </a>
            <span class="file-name">${esc(fileName)}</span>
          </div>
        `;
      });
      contentHTML += '</div>';
    }
  }

  // Footer: a muted summary of what this folder holds (folders + file types).
  const musicCount = data.files.filter(f => f.file_type === 'music').length;
  const otherCount = data.files.filter(f => f.file_type !== 'music' && f.file_type !== 'image').length;
  const folderCount = data.directories.length;
  const summaryParts = [];
  if (folderCount) summaryParts.push(`${folderCount} Ordner`);
  if (imageFiles.length) summaryParts.push(`${imageFiles.length} ${imageFiles.length === 1 ? 'Bild' : 'Bilder'}`);
  if (musicCount) summaryParts.push(`${musicCount} ${musicCount === 1 ? 'Audiodatei' : 'Audiodateien'}`);
  if (otherCount) summaryParts.push(`${otherCount} ${otherCount === 1 ? 'Datei' : 'Dateien'}`);
  if (summaryParts.length) {
    contentHTML += `<div class="browse-footer">${summaryParts.join(' · ')}</div>`;
  }

  // Insert generated content
  if (!contentHTML && data.breadcrumbs && data.breadcrumbs.length > 0) {
    contentHTML = `<p class="text-muted text-center">Dieser Ordner ist leer.</p>`;
  }
  document.getElementById('content').innerHTML = contentHTML;

  // Attach event listeners for directories
  document.querySelectorAll('.directory-item').forEach(item => {
    item.addEventListener('click', function(e) {
      if (!e.target.closest('a')) {
        const anchor = item.querySelector('a.directory-link');
        if (anchor) anchor.click();
      }
    });
  });

  // Attach event listeners for file items (including images)
  if (isImageOnly || imageFiles.length > 0) {
    document.querySelectorAll('.image-item').forEach(item => {
      item.addEventListener('click', function(e) {
        if (!e.target.closest('a')) {
          const anchor = item.querySelector('a.image-link');
          if (anchor) anchor.click();
        }
      });
    });
  } else {
    document.querySelectorAll('li.file-item').forEach(item => {
      item.addEventListener('click', function(e) {
        if (!e.target.closest('a')) {
          const anchor = item.querySelector('a.play-file');
          if (anchor) anchor.click();
        }
      });
    });
  }

  // Update gallery images for lightbox or similar
  currentGalleryImages = imageFiles.map(f => f.path);

  attachEventListeners();
}

// Helper function to show the spinner
function showSpinner() {
  const overlay = document.getElementById('fullscreen-loader');
  if (overlay) overlay.style.display = 'flex';
}

function hideSpinner() {
  const overlay = document.getElementById('fullscreen-loader');
  if (overlay) overlay.style.display = 'none';
}

// Fetch directory data from the API.
function loadDirectory(subpath) {
  const spinnerTimer = setTimeout(showSpinner, 500);
  const encodedPath = encodeSubpath(subpath);
  const apiUrl = '/api/path/' + encodedPath;
  return fetch(apiUrl)
    .then(response => response.json())
    .then(data => {
      clearTimeout(spinnerTimer);
      hideSpinner();
      if (data.breadcrumbs) {
        renderContent(data);
      } else if (data.error) {
        document.getElementById('content').innerHTML = `<div class="alert alert-warning">${safeHtml(data.error)}</div>`;
        return;
      }
      if (data.playfile) {
        const playFileLink = findPlayFileByUrl(data.playfile);
        if (playFileLink) {
          playFileLink.click();
        }
      }
      paintFile();
      return data; // return data for further chaining
    })
    .catch(error => {
      clearTimeout(spinnerTimer);
      hideSpinner();
      console.error('Error loading directory:', error);
      document.getElementById('content').innerHTML = `<p>Error loading directory!</p><p>${safeHtml(String(error))}</p>`;
      throw error; // Propagate the error
    });
}

// preload the next audio file
function preload_audio() {
  // Prefetch the next file by triggering the backend diskcache.
  if (currentMusicIndex >= 0 && currentMusicIndex < currentMusicFiles.length - 1) {
    const nextFile = currentMusicFiles[currentMusicIndex + 1];
    const nextMediaUrl = '/media/' + encodeSubpath(nextFile.path);
    // Use a HEAD request so that the backend reads and caches the file without returning the full content.
    fetch(nextMediaUrl, {
      method: 'HEAD',
      headers: {
        'X-Cache-Request': 'true'
      }
    });
  }
}

const TRACK_CLICK_DEBOUNCE_MS = 3000;
let lastTrackClick = { url: null, ts: 0 };
let tokenModal = null;

function bindTokenModalActions(root) {
  const scope = root && typeof root.querySelector === 'function' ? root : document;
  const copyButton = scope.querySelector('#copyTokenButton');

  if (copyButton && !copyButton.dataset.bound) {
    copyButton.addEventListener('click', () => {
      const tokenUrl = copyButton.dataset.tokenUrl || '';
      if (typeof window.toClipboard === 'function') {
        window.toClipboard(tokenUrl);
      }
    });
    copyButton.dataset.bound = '1';
  }

  // Jump to the QR generator: close the modal first, then navigate via the router.
  const generatorButton = scope.querySelector('#tokenGeneratorButton');
  if (generatorButton && !generatorButton.dataset.bound) {
    generatorButton.addEventListener('click', (event) => {
      event.preventDefault();
      event.stopPropagation();
      const href = generatorButton.getAttribute('href');
      if (tokenModal && typeof tokenModal.hide === 'function') {
        tokenModal.hide();
      }
      if (window.PageRouter && typeof window.PageRouter.loadPage === 'function') {
        window.PageRouter.loadPage(href, { push: true, scroll: true });
      } else {
        window.location.href = href;
      }
    });
    generatorButton.dataset.bound = '1';
  }
}

function initTokenModal() {
  const modalElement = document.getElementById('tokenModal');
  if (!modalElement || !window.bootstrap) return null;

  tokenModal = bootstrap.Modal.getOrCreateInstance
    ? bootstrap.Modal.getOrCreateInstance(modalElement)
    : new bootstrap.Modal(modalElement);

  if (!modalElement.dataset.focusGuard) {
    modalElement.addEventListener('hide.bs.modal', () => {
      const active = document.activeElement;
      if (active && modalElement.contains(active)) {
        active.blur();
        requestAnimationFrame(() => {
          if (document.body) document.body.focus({ preventScroll: true });
        });
      }
    });
    modalElement.addEventListener('hidden.bs.modal', () => {
      const modalBody = document.getElementById('tokenModalBody');
      if (modalBody) {
        modalBody.innerHTML = '';
      }
    });
    modalElement.dataset.focusGuard = '1';
  }

  return tokenModal;
}

async function openTokenModal(relPath) {
  const modalInstance = initTokenModal();
  const modalBody = document.getElementById('tokenModalBody');
  if (!modalInstance || !modalBody) {
    window.location.href = '/create_token/' + encodeSubpath(relPath || '');
    return;
  }

  modalBody.innerHTML = `
    <div class="text-center py-4">
      <div class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></div>
    </div>
  `;
  modalInstance.show();

  try {
    const response = await fetch('/create_token/' + encodeSubpath(relPath || ''), {
      headers: {
        'Accept': 'text/html'
      },
      credentials: 'same-origin'
    });

    if (!response.ok) {
      throw new Error(`Token request failed (${response.status})`);
    }

    modalBody.innerHTML = await response.text();
    bindTokenModalActions(modalBody);
  } catch (error) {
    console.error('Error loading token modal:', error);
    modalBody.innerHTML = '<div class="alert alert-danger mb-0">Der Freigabelink konnte nicht geladen werden.</div>';
  }
}

// Attach event listeners for directory, breadcrumb, file, and transcript links.
function attachEventListeners() {
  // Broken mount clicks — show info modal instead of navigating.
  document.querySelectorAll('.broken-mount').forEach(link => {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      event.stopPropagation();
      const folderName = this.getAttribute('data-folder-name') || this.getAttribute('data-path') || '';
      const nameEl = document.getElementById('brokenMountName');
      if (nameEl) nameEl.textContent = folderName;
      const modalEl = document.getElementById('brokenMountModal');
      if (modalEl && window.bootstrap) {
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
      }
    });
  });

  // Directory link clicks.
  document.querySelectorAll('.directory-link:not(.broken-mount)').forEach(link => {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      const newPath = this.getAttribute('data-path');
      loadDirectory(newPath);
      history.pushState({ subpath: newPath }, '', newPath ? '/path/' + encodeSubpath(newPath) : '/');
      // Scroll to the top of the page after click:
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  });

  // Breadcrumb link clicks.
  document.querySelectorAll('.breadcrumb-link').forEach(link => {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      const newPath = this.getAttribute('data-path');
      loadDirectory(newPath);
      history.pushState({ subpath: newPath }, '', newPath ? '/path/' + encodeSubpath(newPath) : '/');
    });
  });




document.querySelectorAll('.play-file').forEach(link => {
  link.addEventListener('click', async function (event) {
    event.preventDefault();

    const { fileType, url: relUrl, index } = this.dataset;
    const now = Date.now();
    const lowerUrl = (relUrl || '').toLowerCase();

    if (lowerUrl.endsWith('.sng')) {
      openSngModal(relUrl);
      return;
    }

    if (fileType === 'music') {
      // If this is the same track already loaded, just show the player —
      // restart from the beginning if ended, otherwise resume if paused.
      if (player.currentRelUrl === relUrl) {
        if (typeof player.showPlayer === 'function') {
          player.showPlayer();
        }
        if (player.audio.ended || (player.audio.duration > 0 && player.audio.currentTime >= player.audio.duration - 0.25)) {
          player.audio.currentTime = 0;
          player.audio.play().catch(() => player._updatePlayState());
        } else if (player.audio.paused) {
          player.audio.play().catch(() => player._updatePlayState());
        } else {
          // Already playing — briefly pop the player to draw attention.
          const c = player.container;
          if (c) {
            c.classList.remove('pop');
            void c.offsetWidth; // reflow to restart animation
            c.classList.add('pop');
            c.addEventListener('animationend', () => c.classList.remove('pop'), { once: true });
          }
        }
        return;
      }

      // Remove the class from all file items.
      document.querySelectorAll('.file-item').forEach(item => {
        item.classList.remove('currently-playing');
      });

      // Debounce repeated clicks on the same track to avoid extra GETs.
      if (lastTrackClick.url === relUrl && now - lastTrackClick.ts < TRACK_CLICK_DEBOUNCE_MS) {
        return;
      }
      lastTrackClick = { url: relUrl, ts: now };

      // Update the current music index.
      currentMusicIndex = index !== undefined ? parseInt(index) : -1;
      currentTrackPath = relUrl;
      
      // Mark the clicked item as currently playing.
      this.closest('.file-item').classList.add('currently-playing');

      const reqId = crypto.randomUUID ? crypto.randomUUID() : (Date.now().toString(36) + Math.random().toString(36).slice(2));
      const isCollapsed = player.container && player.container.classList.contains('collapsed');
      player.loadTrack(relUrl, reqId, { expandPlayer: !isCollapsed });

      // Delay preloading to avoid blocking playback.
      setTimeout(preload_audio, 1000);
        
    } else if (fileType === 'image') {
      // Open the gallery modal for image files.
      openGalleryModal(relUrl);
    } else {
      // serve like a download
      const reqId = crypto.randomUUID ? crypto.randomUUID() : (Date.now().toString(36) + Math.random().toString(36).slice(2));
      const encodedRelUrl = encodeSubpath(relUrl);
      const urlWithReq = `/media/${encodedRelUrl}${encodedRelUrl.includes('?') ? '&' : '?'}req=${encodeURIComponent(reqId)}`;
      window.location.href = urlWithReq;
    }
  });
});


  // Transcript icon clicks.
  document.querySelectorAll('.show-transcript').forEach(link => {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      const url = this.getAttribute('data-url');
      const audioUrl = this.getAttribute('data-audio-url') || '';
      const highlight = this.getAttribute('highlight');
      activeTranscriptAudio = audioUrl;
      fetch(url)
        .then(response => {
          if (!response.ok) {
            throw new Error('Network response was not ok');
          }
          return response.text();
        })
        .then(data => {
          // Highlight words in the transcript (substring match, case-insensitive)
          if (highlight) {
            // Escape special regex chars
            const escapeRegExp = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

            // Split on whitespace, escape each word, and join with |
            const words = highlight
              .trim()
              .split(/\s+/)
              .map(escapeRegExp)
              .filter(Boolean);

          if (words.length) {
            const regex = new RegExp(`(${words.join('|')})`, 'gi');
            data = data.replace(regex, '<span class="highlight">$1</span>');
          }
        }
          const transcriptHtml = marked.parse(data);
          document.getElementById('transcriptContent').innerHTML = sanitizeMarkup(transcriptHtml);
          attachTranscriptTimecodes(audioUrl);
          document.getElementById('transcriptModal').style.display = 'block';
        })
        .catch(error => {
          activeTranscriptAudio = '';
          document.getElementById('transcriptContent').innerHTML = '<p>Error loading transcription.</p>';
          document.getElementById('transcriptModal').style.display = 'block';
        });
    });
  });

  // create token icon clicks.
  document.querySelectorAll('.create-share').forEach(link => {
    link.addEventListener('click', function (event) {
      event.preventDefault();
      const rel = this.getAttribute('data-url') || '';
      openTokenModal(rel);
    });
  });

  // Handle back/forward navigation (bind once).
  if (!window.__appPopstateBound) {
    window.addEventListener('popstate', function (event) {
      // The fullscreen gallery locks body scrolling but pushes no history entry,
      // so a Back press lands here with the modal still open. Close it first to
      // restore scrolling before re-rendering the file view.
      const galleryModal = document.getElementById('gallery-modal');
      if (galleryModal && galleryModal.style.display === 'flex' &&
          typeof window.closeGalleryModal === 'function') {
        window.closeGalleryModal();
      }
      const subpath = event.state ? event.state.subpath : '';
      loadDirectory(subpath);
    });
    window.__appPopstateBound = true;
  }

} // End of attachEventListeners function

function escapeHtml(text) {
  return safeHtml(text);
}

function formatSngLine(line) {
  let safe = escapeHtml(line);
  safe = safe.replace(/&lt;dfn&gt;/gi, '<span class="song-translation">');
  safe = safe.replace(/&lt;\/dfn&gt;/gi, '</span>');
  safe = safe.replace(/&lt;small&gt;/gi, '<span class="song-small">');
  safe = safe.replace(/&lt;\/small&gt;/gi, '</span>');
  return safe;
}

function parseSngText(rawText) {
  const text = (rawText || '').replace(/\r/g, '');
  const lines = text.split('\n');
  const meta = {};
  const sections = [];
  let current = null;
  let inBody = false;

  const pushCurrent = () => {
    if (!current) return;
    while (current.lines.length && current.lines[current.lines.length - 1].trim() === '') {
      current.lines.pop();
    }
    if (current.title || current.lines.length) {
      sections.push(current);
    }
    current = null;
  };

  for (const rawLine of lines) {
    const line = rawLine.replace(/\uFEFF/g, '');
    const trimmed = line.trim();

    if (!inBody && trimmed.startsWith('#')) {
      const idx = trimmed.indexOf('=');
      if (idx > 1) {
        const key = trimmed.slice(1, idx).trim();
        const value = trimmed.slice(idx + 1).trim();
        if (key) meta[key] = value;
      }
      continue;
    }

    if (trimmed === '---' || trimmed === '-----' || trimmed === '----') {
      inBody = true;
      pushCurrent();
      continue;
    }

    if (!inBody && trimmed === '') {
      continue;
    }

    inBody = true;
    if (!current) {
      if (!trimmed) continue;
      current = { title: trimmed, lines: [] };
      continue;
    }
    current.lines.push(line);
  }
  pushCurrent();

  if (!sections.length) {
    const bodyLines = lines
      .filter(l => l && !l.trim().startsWith('#') && !['---', '-----', '----'].includes(l.trim()));
    if (bodyLines.length) {
      sections.push({ title: '', lines: bodyLines });
    }
  }

  return { meta, sections };
}

function buildSngHtml(parsed, fallbackTitle) {
  const meta = parsed.meta || {};
  const sections = parsed.sections || [];
  const title = meta.Title || fallbackTitle || 'Liedtext';

  const metaRows = [];
  const pushMeta = (label, value, asChips = false) => {
    if (!value) return;
    if (asChips) {
      const chips = value
        .split(',')
        .map(v => v.trim())
        .filter(Boolean)
        .map(v => `<span class="song-chip">${escapeHtml(v)}</span>`)
        .join('');
      if (chips) {
        metaRows.push(`<div><div class="song-meta-label">${escapeHtml(label)}</div><div class="song-chip-row">${chips}</div></div>`);
      }
      return;
    }
    metaRows.push(`<div><div class="song-meta-label">${escapeHtml(label)}</div><div class="song-meta-value">${escapeHtml(value)}</div></div>`);
  };

  pushMeta('Liederbuch', meta.Songbook);
  pushMeta('ID', meta.ChurchSongID);
  pushMeta('Stichworte', meta.Keywords, true);
  pushMeta('Reihenfolge', meta.VerseOrder, true);
  pushMeta('Sprache', meta.LangCount);

  let html = '<div class="song-sheet">';
  html += `<div class="song-header"><h2>${escapeHtml(title)}</h2></div>`;
  if (metaRows.length) {
    html += `<div class="song-meta">${metaRows.join('')}</div>`;
  }

  sections.forEach(section => {
    const heading = section.title ? `<h4>${escapeHtml(section.title)}</h4>` : '';
    const body = section.lines.map(l => formatSngLine(l)).join('<br>');
    html += `<section class="song-section">${heading}<p>${body}</p></section>`;
  });

  html += '</div>';
  return html;
}

function openSngModal(relUrl) {
  if (!relUrl) return;
  const modal = document.getElementById('transcriptModal');
  const content = document.getElementById('transcriptContent');
  if (!modal || !content) return;

  const encodedPath = encodeSubpath(relUrl);
  const filename = decodeURIComponent(relUrl.split('/').pop() || '').replace(/\.sng$/i, '');
  content.innerHTML = '<p>Lade Liedtext…</p>';
  modal.style.display = 'block';

  fetch(`/media/${encodedPath}`)
    .then(response => {
      if (!response.ok) throw new Error('Laden fehlgeschlagen');
      return response.arrayBuffer();
    })
    .then(buffer => {
      let text = '';
      try {
        text = new TextDecoder('utf-8', { fatal: true }).decode(buffer);
      } catch (err) {
        text = new TextDecoder('windows-1252').decode(buffer);
      }
      const parsed = parseSngText(text);
      content.innerHTML = buildSngHtml(parsed, filename);
    })
    .catch(() => {
      content.innerHTML = '<p>Der Liedtext konnte nicht geladen werden.</p>';
    });
}

window.openSngModal = openSngModal;

function initTranscriptModal() {
  const modal = document.getElementById('transcriptModal');
  if (!modal || modal.dataset.bound) return;

  const closeBtn = modal.querySelector('.close');
  if (closeBtn) {
    closeBtn.addEventListener('click', function () {
      modal.style.display = 'none';
    });
  }
  window.addEventListener('click', function (event) {
    if (event.target === modal) {
      modal.style.display = 'none';
    }
  });
  modal.dataset.bound = '1';
}

const LIVESTREAM_STATUS_URL = '/api/livestream/status';
const LIVESTREAM_POLL_INTERVAL_MS = 60000;
let livestreamStatusIntervalId = null;
let livestreamStatusErrorLogged = false;

function setLivestreamAlertVisible(isVisible) {
  const alertEl = document.getElementById('livestream-alert');
  if (!alertEl) return;
  alertEl.classList.toggle('d-none', !isVisible);
  alertEl.setAttribute('aria-hidden', String(!isVisible));
}

async function checkLivestreamStatus() {
  const alertEl = document.getElementById('livestream-alert');
  if (!alertEl) return;

  try {
    const response = await fetch(LIVESTREAM_STATUS_URL, {
      cache: 'no-store',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    });
    if (!response.ok) throw new Error(`Livestream status request failed (${response.status})`);
    const contentType = response.headers.get('content-type') || '';
    if (!contentType.includes('application/json')) {
      const text = await response.text();
      throw new Error(`Livestream status returned non-JSON: ${text.slice(0, 120)}`);
    }
    const data = await response.json();
    const isLive = Boolean(data && (data.live || data.audio_live));
    setLivestreamAlertVisible(isLive);
  } catch (err) {
    if (!livestreamStatusErrorLogged) {
      console.warn('Livestream status check failed', err);
      livestreamStatusErrorLogged = true;
    }
    setLivestreamAlertVisible(false);
  }
}

function initLivestreamStatus() {
  const alertEl = document.getElementById('livestream-alert');
  if (!alertEl) return;

  checkLivestreamStatus();
  if (!livestreamStatusIntervalId) {
    livestreamStatusIntervalId = setInterval(checkLivestreamStatus, LIVESTREAM_POLL_INTERVAL_MS);
  }
}

function initAppPage() {
  attachEventListeners();
  initTranscriptModal();
  initTokenModal();
  initLivestreamStatus();
  if (typeof window.initSearch === 'function') window.initSearch();
  if (typeof window.initMessages === 'function') window.initMessages();
  if (typeof window.initGallery === 'function') window.initGallery();
  if (typeof window.initCalendar === 'function') window.initCalendar();

  syncThemeColor();

  // Load initial directory based on URL.
  let initialSubpath = '';
  const pendingFolderOpen = getPendingFolderOpen();
  if (window.location.pathname.indexOf('/path/') === 0) {
    initialSubpath = window.location.pathname.substring(6); // remove "/path/"
  }
  if (pendingFolderOpen?.folder !== undefined) {
    initialSubpath = pendingFolderOpen.folder || '';
  }
  loadDirectory(initialSubpath).then(() => {
    if (pendingFolderOpen?.file) {
      highlightPendingFile(pendingFolderOpen.file);
    }
    if (pendingFolderOpen) {
      clearPendingFolderOpen();
    }
  });
}



let isReloadButtonVisible = true; // Boolean to track the visibility of the reload button.

function reloadDirectory() {
  if (!isReloadButtonVisible) return Promise.resolve();

  // Extract the current path from the URL.
  let currentSubpath = '';
  if (window.location.pathname.indexOf('/path/') === 0) {
    currentSubpath = window.location.pathname.substring(6);
  }
  
  // Return the promise so that we can chain actions after the directory has reloaded.
  return loadDirectory(currentSubpath)
    .then(() => {
      // Animate the reload button as before.
      const reloadBtn = document.querySelector('#reload-button');
      const reloadBtnSVG = document.querySelector('#reload-button svg');

      void reloadBtnSVG.offsetWidth; // Force reflow to reset the animation
      reloadBtnSVG.classList.add("rotate");
      isReloadButtonVisible = false;

      setTimeout(() => {
        reloadBtnSVG.classList.remove("rotate");
        reloadBtn.style.transition = 'opacity 0.5s ease';
        reloadBtn.style.opacity = '1';
        reloadBtn.style.pointer = 'cursor';
        isReloadButtonVisible = true;
      }, 10000);
    });
}


if (!window.__appAudioEndedBound) {
  const globalAudio = document.getElementById('globalAudio');
  if (globalAudio) {
    globalAudio.addEventListener('ended', () => {
      const searchEl = document.querySelector('search');
      const inSearchMode = searchEl && searchEl.style.display !== 'none';

      if (inSearchMode) {
        // In search mode: play next from search playlist directly
        if (currentMusicIndex >= 0 && currentMusicIndex < currentMusicFiles.length - 1) {
          currentMusicIndex++;
          const nextFile = currentMusicFiles[currentMusicIndex];
          currentTrackPath = nextFile.path;
          // Mark the card as playing
          document.querySelectorAll('.result-card').forEach(card => card.classList.remove('currently-playing'));
          const nextCard = document.querySelector(`.result-card--audio[data-play-index="${currentMusicIndex}"]`);
          if (nextCard) {
            nextCard.classList.add('currently-playing');
            nextCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          }
          const reqId = crypto.randomUUID ? crypto.randomUUID() : (Date.now().toString(36) + Math.random().toString(36).slice(2));
          player.loadTrack(nextFile.path, reqId, { expandPlayer: false });
          setTimeout(preload_audio, 1000);
        }
        return;
      }

      reloadDirectory().then(() => {
        // If we had a track playing, try to find it in the updated list.
        if (currentTrackPath) {
          const newIndex = currentMusicFiles.findIndex(file => file.path === currentTrackPath);
          currentMusicIndex = newIndex;
        }

        // Now, if there's a next track, auto-play it.
        if (currentMusicIndex >= 0 && currentMusicIndex < currentMusicFiles.length - 1) {
          const nextFile = currentMusicFiles[currentMusicIndex + 1];
          const nextLink = findPlayFileByUrl(nextFile.path);
          if (nextLink) {
            nextLink.click();
          }
        }
      }).catch(error => {
        console.error('Error during reload:', error);
      });
    });
    window.__appAudioEndedBound = true;
  }
}

// document.addEventListener("DOMContentLoaded", function() {
//   // Automatically reload every 5 minutes (300,000 milliseconds)
//   setInterval(reloadDirectory, 300000);
// });


function syncThemeColor() {
  const cssVar = getComputedStyle(document.documentElement)
                       .getPropertyValue('--dark-background')
                       .trim();
  if (!cssVar) return;

  // sync the theme‑color meta tag
  document.querySelector('meta[name="theme-color"]')
          .setAttribute('content', cssVar);

  // apply fill to every <svg> inside elements with .icon-color
  document
    .querySelectorAll('.icon-color svg')
    .forEach(svg => svg.setAttribute('fill', cssVar));
}

// syncThemeColor is called during app init.

function getPendingFolderOpen() {
  try {
    const raw = sessionStorage.getItem('pendingFolderOpen');
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function clearPendingFolderOpen() {
  try {
    sessionStorage.removeItem('pendingFolderOpen');
  } catch {
    // ignore
  }
}

function highlightPendingFile(filePath) {
  if (!filePath) return;
  const target = findPlayFileByUrl(filePath);
  if (target) {
    target.classList.add('search-highlight');
    target.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}

if (window.PageRegistry && typeof window.PageRegistry.register === 'function') {
  window.PageRegistry.register('app', {
    init: initAppPage,
    // Ensure the gallery's body scroll-lock is released if the user navigates
    // to another page while the fullscreen viewer is still open.
    destroy: () => {
      const galleryModal = document.getElementById('gallery-modal');
      if (galleryModal && galleryModal.style.display === 'flex' &&
          typeof window.closeGalleryModal === 'function') {
        window.closeGalleryModal();
      }
    }
  });
} else {
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAppPage);
  } else {
    initAppPage();
  }
}
