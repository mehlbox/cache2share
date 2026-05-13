function initSearch() {
    const form = document.getElementById('searchForm');
    if (!form || form.dataset.bound) return;
    form.dataset.bound = '1';
    const esc = (value) => {
        if (window.escapeHtml) return window.escapeHtml(value);
        return String(value ?? '').replace(/[&<>"']/g, (char) => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;'
        }[char]));
    };
    const encodePath = (path) => {
        const raw = String(path || '');
        if (typeof encodeSubpath === 'function') return encodeSubpath(raw);
        return encodeURI(raw);
    };
    // Function to render search results from a response object
    function renderResults(data) {
        const resultsDiv = document.getElementById('results');
        const results = Array.isArray(data.results) ? data.results : [];
        const total = Number.isFinite(data.total) ? data.total : results.length;
        const shown = results.length;
        const remaining = Math.max(0, total - shown);

        const badge = total > 0
          ? `<span class="results-count-badge">${total} Treffer</span>`
          : `<span class="results-count-badge zero">0 Treffer</span>`;
        resultsDiv.innerHTML = `<div class="results-header">${badge}</div>`;

        const audioExts = ['.mp3', '.wav', '.ogg', '.m4a', '.flac'];

        // Build a playlist from all audio results for sequential playback
        const searchPlaylist = [];

        if (results.length > 0) {
            results.forEach((file, resultIndex) => {
                const relativePath = String(file.relative_path || '');
                const filename = String(file.filename || '');
                const filenameWithoutExtension = filename.split('.').slice(0, -1).join('.');
                const parentFolder = relativePath.split('/').slice(0, -1).join('/');
                const transcriptURL = '/transcript/' + parentFolder + '/Transkription/' + filenameWithoutExtension + '.md';
                const isAudio = audioExts.includes((file.filetype || '').toLowerCase());
                const isSng = (file.filetype || '').toLowerCase() === '.sng' || filename.toLowerCase().endsWith('.sng');
                const encodedRelPath = encodePath(relativePath);
                const fulltextType = file.fulltext_type || 'transcript';
                const fulltextUrl = file.fulltext_url || transcriptURL;
                const fulltextAction = fulltextType === 'sng'
                  ? `<a href="#" class="open-sng-link result-fulltext-btn" data-path="${esc(relativePath)}" title="Liedtext öffnen"><i class="bi bi-journal-text me-1"></i>Liedtext</a>`
                  : `<a href="#" class="show-transcript result-fulltext-btn" data-url="${esc(fulltextUrl)}" data-audio-url="${esc(relativePath)}" highlight="${esc(file.query || '')}"><i class="bi bi-journal-text me-1"></i>Volltext</a>`;

                let fileIcon = 'bi-file-earmark';
                if (isSng) fileIcon = 'bi-music-note-list';
                else if (isAudio) fileIcon = 'bi-volume-up';
                else fileIcon = 'bi-download';

                // Audio gets a playlist index for sequential playback
                const playlistIndex = isAudio ? searchPlaylist.length : -1;
                if (isAudio) {
                    searchPlaylist.push({ path: relativePath, index: playlistIndex, title: filenameWithoutExtension });
                }

                let mainAction = '';
                if (isSng) {
                  mainAction = `<button class="result-main-btn open-sng-btn" data-path="${esc(relativePath)}"><i class="bi ${fileIcon} me-2"></i>${esc(filenameWithoutExtension)}</button>`;
                } else if (isAudio) {
                  mainAction = `<button class="result-main-btn play-audio-btn" data-path="${esc(relativePath)}" data-index="${playlistIndex}"><i class="bi ${fileIcon} me-2"></i>${esc(filenameWithoutExtension)}</button>`;
                } else {
                  mainAction = `<a class="result-main-btn download-btn" href="/media/${encodedRelPath}" download><i class="bi ${fileIcon} me-2"></i>${esc(filename)}</a>`;
                }

                const hitcount = Number(file.hitcount);
                const safeHitcount = Number.isFinite(hitcount) ? hitcount : 0;
                const transcriptHits = Number(file.transcript_hits);
                const safeTranscriptHits = Number.isFinite(transcriptHits) ? transcriptHits : 0;
                const perfDate = (file.performance_date !== undefined && file.performance_date !== null)
                  ? String(file.performance_date).trim() : '';

                const card = document.createElement('div');
                card.className = 'result-card' + (isAudio ? ' result-card--audio' : '');
                if (isAudio) {
                    card.dataset.playPath = relativePath;
                    card.dataset.playIndex = String(playlistIndex);
                }
                card.innerHTML = `
                  <div class="result-card-main">
                    ${mainAction}
                  </div>
                  <div class="result-card-meta">
                    <button class="result-folder-btn folder-open-btn btn btn-sm"
                            data-folder="${esc(parentFolder)}"
                            data-file="${esc(relativePath)}">
                      <i class="bi bi-folder2 me-1"></i>${esc(parentFolder || 'Ordner')}
                    </button>
                    <div class="result-meta-pills">
                      ${perfDate ? `<span class="result-meta-pill"><i class="bi bi-calendar3 me-1"></i>${esc(perfDate)}</span>` : ''}
                      <span class="result-meta-pill"><i class="bi bi-arrow-down-circle me-1"></i>${safeHitcount}×</span>
                      ${file.transcript_hits !== undefined ? `<span class="result-meta-pill fulltext">${fulltextAction} (${safeTranscriptHits})</span>` : ''}
                    </div>
                  </div>
                `;
                resultsDiv.appendChild(card);
            });

            // Register search results as the active playlist
            if (typeof currentMusicFiles !== 'undefined') {
                currentMusicFiles = searchPlaylist;
                currentMusicIndex = -1;
            }

            if (remaining > 0) {
                const more = document.createElement('p');
                more.className = 'text-muted';
                more.textContent = `und weitere ${remaining} Treffer`;
                resultsDiv.appendChild(more);
            }
            attachEventListeners();
            attachSearchFolderButtons();
            attachSearchAudioButtons();
            attachSearchSngButtons();
            attachSearchFulltextButtons();
        } else {
            resultsDiv.innerHTML = `<h5>${total} Treffer</h5><p>Keine Treffer gefunden.</p>`;
        }

        const hint = document.createElement('p');
        hint.className = 'text-muted small mt-3';
        hint.textContent = 'Nicht fündig geworden? Bitte beachte: Die Suche umfasst nur Ordner, für die du eine Freigabe hast.';
        resultsDiv.appendChild(hint);
    }

    // Restore previous search response if available from localStorage
    const previousResponse = localStorage.getItem("searchResponse");
    if (previousResponse) {
        try {
            const data = JSON.parse(previousResponse);
            renderResults(data);
        } catch (e) {
            console.error('Error parsing searchResponse from localStorage:', e);
        }
    }

    // Restore previous search word (Suchwort) if available
    const previousQuery = localStorage.getItem("searchQuery");
    if (previousQuery) {
        document.getElementById('query').value = previousQuery;
    }

    // Restore previous selected category if available, otherwise default remains "Alles"
    const previousCategory = localStorage.getItem("searchCategory");
    if (previousCategory !== null) {
        const radio = document.querySelector('input[name="category"][value="' + previousCategory + '"]');
        if (radio) {
            radio.checked = true;
        }
    }

    // Restore previously selected filetypes (multi-select). Default to audio if none stored.
    const previousFiletypes = localStorage.getItem("searchFiletypes");
    if (previousFiletypes) {
        try {
            const list = JSON.parse(previousFiletypes);
            document.querySelectorAll('input[name=\"filetype\"]').forEach(cb => {
                cb.checked = list.includes(cb.value);
            });
        } catch (e) {
            console.error('Error parsing stored filetypes', e);
            document.getElementById('filetype-audio').checked = true;
        }
    } else {
        document.getElementById('filetype-audio').checked = true;
    }

    // Restore the checkbox state for "Im Transkript suchen"
    const previousIncludeTranscript = localStorage.getItem("searchIncludeTranscript");
    if (previousIncludeTranscript !== null) {
        document.getElementById('includeTranscript').checked = (previousIncludeTranscript === 'true');
    }

    // Form submission event
    form.addEventListener('submit', function(e) {
        e.preventDefault();
        const query = document.getElementById('query').value.trim();
        if (query.length < 3) {
            const resultsDiv = document.getElementById('results');
            if (resultsDiv) resultsDiv.innerHTML = '<div class="alert alert-warning">Bitte mindestens 3 Zeichen eingeben.</div>';
            return;
        }
        const includeTranscript = document.getElementById('includeTranscript').checked;
        const spinnerTimer = setTimeout(() => {
            if (typeof showSpinner === 'function') showSpinner();
        }, 200);

        // Get the selected category radio button, if any
        const categoryRadio = document.querySelector('input[name="category"]:checked');
        const category = categoryRadio ? categoryRadio.value : '';

        // Get selected filetypes (allow multiple). Default to audio if none selected.
        const filetypeCheckboxes = document.querySelectorAll('input[name=\"filetype\"]');
        let filetypes = Array.from(filetypeCheckboxes).filter(cb => cb.checked).map(cb => cb.value);
        if (filetypes.length === 0) {
            // enforce audio as default when user unchecked all
            document.getElementById('filetype-audio').checked = true;
            filetypes = ['audio'];
        }

        // Prevent accidental re-selection of already selected radio buttons
        const radios = document.querySelectorAll('input[name="category"]');
        radios.forEach(radio => {
            radio.addEventListener('mousedown', function(e) {
                this.wasChecked = this.checked;
            });
            radio.addEventListener('click', function(e) {
                if (this.wasChecked) {
                    this.checked = false;
                    this.wasChecked = false;
                    e.preventDefault();
                }
            });
        });

        // Prepare form data for the fetch request
        // Send the query and the category as separate parameters.
        const formData = new FormData();
        formData.append('query', query);
        formData.append('category', category);
        formData.append('folder', document.getElementById('folder').value);
        formData.append('datefrom', document.getElementById('datefrom').value);
        formData.append('dateto', document.getElementById('dateto').value);
        formData.append('includeTranscript', includeTranscript);
        filetypes.forEach(ft => formData.append('filetype', ft));

        const settleSpinner = () => {
            clearTimeout(spinnerTimer);
            if (typeof hideSpinner === 'function') hideSpinner();
        };

        const fetchPromise = fetch('/searchcommand', {
            method: 'POST',
            body: formData
        })
        .then(async response => {
            let data = {};
            try {
                data = await response.json();
            } catch (err) {
                data = {};
            }
            if (!response.ok) {
                let message = (data && data.error) ? data.error : `Search failed (${response.status})`;
                if (response.status === 429) message = 'Zu viele Anfragen – bitte kurz warten und erneut versuchen.';
                throw new Error(message);
            }
            return data;
        })
        .then(data => {
            // Render the results
            renderResults(data);
            // Store the raw response in localStorage
            try {
                localStorage.setItem("searchResponse", JSON.stringify(data));
            } catch (e) {
                console.error('Error saving searchResponse to localStorage:', e);
            }
            // Save the search word, selected category, and checkbox state in localStorage
            localStorage.setItem("searchQuery", query);
            localStorage.setItem("searchCategory", category);
            localStorage.setItem("searchFiletypes", JSON.stringify(filetypes));
            localStorage.setItem("searchIncludeTranscript", includeTranscript);
        })
        .catch(error => {
            console.error('Error:', error);
            const resultsDiv = document.getElementById('results');
            if (resultsDiv) {
                resultsDiv.innerHTML = `<div class="alert alert-danger">${esc(error.message || 'Search failed')}</div>`;
            }
        });
        // Always clear/hide spinner once the request settles
        if (typeof fetchPromise.finally === 'function') {
            fetchPromise.finally(settleSpinner);
        } else {
            fetchPromise.then(settleSpinner, settleSpinner);
        }
    });

    // Clear button event handler
    document.getElementById('clearBtn').addEventListener('click', function() {
        // Remove stored items
        localStorage.removeItem("searchResponse");
        localStorage.removeItem("searchQuery");
        localStorage.removeItem("searchCategory");
        localStorage.removeItem("searchFiletypes");
        localStorage.removeItem("folder");
        localStorage.removeItem("datefrom");
        localStorage.removeItem("dateto");
        localStorage.removeItem("searchIncludeTranscript");
        // Reset form fields to defaults
        document.getElementById('query').value = '';
        document.querySelector('input[name="category"][value=""]').checked = true;
        const otherRadios = document.querySelectorAll('input[name="category"]:not([value=""])');
        otherRadios.forEach(radio => radio.checked = false);
        document.getElementById('filetype-audio').checked = true;
        const otherFiletypeBoxes = document.querySelectorAll('input[name=\"filetype\"]:not([value=\"audio\"])');
        otherFiletypeBoxes.forEach(cb => cb.checked = false);
        document.getElementById('folder').value = ''; // Reset to "Alle"
        document.getElementById('datefrom').value = ''; // Reset date from
        document.getElementById('dateto').value = ''; // Reset date to
        document.getElementById('includeTranscript').checked = false;
        // Clear the results div
        document.getElementById('results').innerHTML = '';
    });

    // Back button event handler - redirect to the root path
    document.getElementById('backBtn').addEventListener('click', function() {
        // window.location.href = '/';
        viewMain();
    });
}

function attachSearchFolderButtons() {
    document.querySelectorAll('.folder-open-btn').forEach(btn => {
        btn.addEventListener('click', (e) => {
            e.preventDefault();
            const folder = btn.dataset.folder;
            const file = btn.dataset.file;
            openFolderAndHighlight(folder, file);
        });
    });
}

function _playSearchTrack(path, index, card) {
    if (typeof player === 'undefined' || !player || typeof player.loadTrack !== 'function') return;

    // Same-track guard
    if (player.currentRelUrl === path) {
        if (player.audio.ended || (player.audio.duration > 0 && player.audio.currentTime >= player.audio.duration - 0.25)) {
            player.audio.currentTime = 0;
            player.audio.play().catch(() => player._updatePlayState());
        } else if (player.audio.paused) {
            player.audio.play().catch(() => player._updatePlayState());
        } else {
            const c = player.container;
            if (c) {
                c.classList.remove('pop');
                void c.offsetWidth;
                c.classList.add('pop');
                c.addEventListener('animationend', () => c.classList.remove('pop'), { once: true });
            }
        }
        return;
    }

    document.querySelectorAll('.result-card').forEach(c => c.classList.remove('currently-playing'));
    card?.classList.add('currently-playing');

    if (typeof currentMusicIndex !== 'undefined') currentMusicIndex = index;
    if (typeof currentTrackPath !== 'undefined') currentTrackPath = path;

    const isCollapsed = player.container && player.container.classList.contains('collapsed');
    const reqId = crypto.randomUUID ? crypto.randomUUID() : (Date.now().toString(36) + Math.random().toString(36).slice(2));
    player.loadTrack(path, reqId, { expandPlayer: !isCollapsed });
    setTimeout(preload_audio, 1000);
}

function attachSearchAudioButtons() {
    document.querySelectorAll('.result-card--audio').forEach(card => {
        card.addEventListener('click', (e) => {
            // Ignore clicks on the folder button or fulltext links
            if (e.target.closest('.folder-open-btn, .result-fulltext-btn, .show-transcript, .open-sng-link')) return;
            e.preventDefault();
            const path = card.dataset.playPath;
            const index = parseInt(card.dataset.playIndex ?? '-1', 10);
            _playSearchTrack(path, index, card);
        });
    });
}

function attachSearchSngButtons() {
    document.querySelectorAll('.open-sng-btn').forEach(btn => {
        btn.addEventListener('click', (e) => {
            e.preventDefault();
            const path = btn.dataset.path;
            if (typeof window.openSngModal === 'function') {
                window.openSngModal(path);
            }
        });
    });
}

function attachSearchFulltextButtons() {
    document.querySelectorAll('.open-sng-link').forEach(link => {
        link.addEventListener('click', (e) => {
            e.preventDefault();
            const path = link.dataset.path;
            if (typeof window.openSngModal === 'function') {
                window.openSngModal(path);
            }
        });
    });
}

function openFolderAndHighlight(folderPath, filePath) {
    const targetFolder = folderPath || '';
    // Switch back to main view before loading folder
    viewMain();
    loadDirectory(targetFolder).then(() => {
        const cssValue = (window.CSS && typeof window.CSS.escape === 'function')
          ? window.CSS.escape(String(filePath || ''))
          : String(filePath || '').replace(/\\/g, '\\\\').replace(/"/g, '\\"');
        const target = document.querySelector(`.play-file[data-url="${cssValue}"]`);
        if (target) {
            target.classList.add('search-highlight');
            target.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
    });
}

function syncThemeColor() {
    // read the CSS variable from :root (or any selector)
    const cssVar = getComputedStyle(document.documentElement)
                       .getPropertyValue('--dark-background').trim();
    if (cssVar) {
      document
        .querySelector('meta[name="theme-color"]')
        .setAttribute('content', cssVar);
    }
  }
  
  // sync once on load
  // syncThemeColor handled by app init.


window.initSearch = initSearch;
