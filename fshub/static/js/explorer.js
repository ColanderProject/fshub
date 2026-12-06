// File Explorer tab: snapshot selection, indexing progress, live BFS browsing,
// sorting, local/dedup stats, max_mtime, and quick group assignment.

const ExplorerState = {
    dirsVisible: true,
    filesVisible: true,
    originalDirs: [],
    originalFiles: [],
    dirsPage: 1,
    filesPage: 1,
    dirsPerPage: 20,
    filesPerPage: 20,
    dirsSortColumn: 'size',
    filesSortColumn: 'size',
    dirsSortDirection: 'desc',
    filesSortDirection: 'desc',
    liveAutoRefresh: true,
    liveScanId: null,
    loadSeq: 0,
    liveBootTimer: null,
};

function stopLiveExplorerRefresh() {
    if (FSHUB.liveRefreshTimer) {
        clearInterval(FSHUB.liveRefreshTimer);
        FSHUB.liveRefreshTimer = null;
    }
    if (ExplorerState.liveBootTimer) {
        clearTimeout(ExplorerState.liveBootTimer);
        ExplorerState.liveBootTimer = null;
    }
}

function updateLiveScanBanner(data) {
    const banner = document.getElementById('live-scan-banner');
    if (!banner) return;
    if (!data || !data.scanning) {
        banner.style.display = 'none';
        ExplorerState.liveScanId = null;
        stopLiveExplorerRefresh();
        return;
    }
    const prog = data.scan_progress || {};
    ExplorerState.liveScanId = prog.scan_id || null;
    banner.style.display = 'flex';
    const textEl = document.getElementById('live-scan-banner-text');
    if (textEl) {
        const dirs = Number(prog.scanned_dirs || 0).toLocaleString();
        const files = Number(prog.scanned_count || 0).toLocaleString();
        const sz = prog.scanned_size_formatted || formatBytes(prog.scanned_size || 0);
        textEl.textContent =
            `正在扫描中，当前内容还不完整 — 已扫描 ${dirs} 个目录 / ${files} 个文件 (${sz})，当前路径: ${prog.current_path || ''}`;
    }
    if (ExplorerState.liveAutoRefresh && !FSHUB.liveRefreshTimer) {
        FSHUB.liveRefreshTimer = setInterval(async () => {
            if (!FSHUB.currentSnapshot || !FSHUB.currentSnapshot.startsWith('live:')) {
                stopLiveExplorerRefresh();
                return;
            }
            const outcome = await loadPath(FSHUB.currentSnapshot, FSHUB.currentPath, { recordHistory: false, silent: true });
            if (outcome === 'error') {
                // Live scan finished — refresh snapshot list so user transitions cleanly
                stopLiveExplorerRefresh();
                await loadSnapshots();
            }
        }, 2000);
    }
}

function resetExplorerView() {
    FSHUB.currentPath = '/';
    FSHUB.pathHistory = [];
    ExplorerState.originalDirs = [];
    ExplorerState.originalFiles = [];
    FSHUB.currentPathStats = null;
    updateLiveScanBanner(null);
    updateLocalStatsDisplay();
    document.getElementById('current-path').textContent = '/';
    document.getElementById('back-btn').style.display = 'none';
    document.getElementById('dirs-tbody').innerHTML = '';
    document.getElementById('files-tbody').innerHTML = '';
    document.getElementById('dirs-pagination').innerHTML = '';
    document.getElementById('files-pagination').innerHTML = '';
}

function updateSnapshotStatus(selectedValue, isLoaded, isScanning = false) {
    const statusEl = document.getElementById('snapshot-status');
    const unloadBtn = document.getElementById('unload-snapshot-btn');
    const setActiveBtn = document.getElementById('set-active-snapshot-btn');
    if (unloadBtn) unloadBtn.style.display = (selectedValue && isLoaded && !isScanning) ? 'inline-block' : 'none';
    if (setActiveBtn) setActiveBtn.style.display = (selectedValue && isLoaded && !isScanning) ? 'inline-block' : 'none';
    if (!statusEl) return;

    statusEl.className = 'form-text';
    if (!selectedValue) {
        statusEl.textContent = FSHUB.currentSnapshot
            ? `Currently viewing: ${FSHUB.currentSnapshot}`
            : '';
        return;
    }
    if (isScanning) {
        statusEl.className = 'form-text text-primary';
        statusEl.textContent = 'Viewing live BFS scan in progress (updates automatically).';
        return;
    }
    if (isLoaded) {
        statusEl.textContent = `Active indexed snapshot: ${selectedValue}`;
        return;
    }
    statusEl.className = 'form-text text-warning';
    if (FSHUB.currentSnapshot && FSHUB.currentSnapshot !== selectedValue) {
        statusEl.textContent =
            `"${selectedValue}" is not indexed yet. Click "Index / Load Snapshot" to load it ` +
            `(currently viewing: ${FSHUB.currentSnapshot}).`;
    } else {
        statusEl.textContent =
            `"${selectedValue}" is not indexed yet. Click "Index / Load Snapshot" to load it.`;
    }
}

function syncAllSnapshotDropdowns() {
    populateSnapshotDropdown('cleanup-snapshot-select', { indexedOnly: true });
    populateSnapshotDropdown('diff-base-select', { indexedOnly: true });
    populateSnapshotDropdown('diff-target-select', { indexedOnly: true });
    populateSnapshotDropdown('hash-snapshot-select', { indexedOnly: true });
    populateSnapshotDropdown('dup-snapshot-select', { indexedOnly: true });
    populateSnapshotDropdown('retire-snapshot-select', { indexedOnly: true });
    populateSnapshotDropdown('backup-snapshot-select', { indexedOnly: true });
}

async function loadSnapshots() {
    const { ok, data } = await apiJson('/api/v1/snapshots');
    if (!ok) return;
    FSHUB.allSnapshots = data.snapshots || [];

    const select = document.getElementById('snapshot-select');
    const loadBtn = document.getElementById('load-snapshot-btn');
    const previousSelection = select.value;
    select.innerHTML = '<option value="">Select a snapshot to show</option>';
    loadBtn.style.display = 'none';

    FSHUB.allSnapshots.forEach((snapshot) => {
        const option = document.createElement('option');
        option.value = snapshot.filename;
        option.textContent = snapshotOptionLabel(snapshot);
        option.dataset.loaded = snapshot.loaded ? 'true' : 'false';
        option.dataset.scanning = snapshot.scanning ? 'true' : 'false';
        select.appendChild(option);
    });

    syncAllSnapshotDropdowns();

    if (FSHUB.allSnapshots.length === 0) {
        select.innerHTML = '<option value="">No snapshots available</option>';
        FSHUB.currentSnapshot = null;
        resetExplorerView();
        updateSnapshotStatus('', false);
        return;
    }

    if (FSHUB.currentSnapshot) {
        const active = FSHUB.allSnapshots.find((s) => s.filename === FSHUB.currentSnapshot);
        if (!active || !active.loaded) {
            FSHUB.currentSnapshot = null;
            resetExplorerView();
        }
    }

    let target = previousSelection
        ? FSHUB.allSnapshots.find((s) => s.filename === previousSelection)
        : null;
    if (!target) {
        target = FSHUB.allSnapshots.find((s) => s.loaded) || FSHUB.allSnapshots[0];
    }

    select.value = target.filename;
    if (target.loaded) {
        const changed = FSHUB.currentSnapshot !== target.filename;
        FSHUB.currentSnapshot = target.filename;
        updateSnapshotStatus(target.filename, true, Boolean(target.scanning));
        if (changed) {
            await getFirstPathAndLoad(FSHUB.currentSnapshot);
            if (!target.scanning) await loadGroupsForTab('explorer', FSHUB.currentSnapshot);
        }
    } else {
        loadBtn.style.display = 'inline-block';
        updateSnapshotStatus(target.filename, false, false);
    }
}

async function openSnapshotInExplorer(snapshotFilename, targetPath = null) {
    activateTab('explorer-tab');
    await loadSnapshots();
    const select = document.getElementById('snapshot-select');
    const snap = FSHUB.allSnapshots.find((s) => s.filename === snapshotFilename);
    if (!snap) return;
    select.value = snapshotFilename;
    if (snap.loaded) {
        FSHUB.currentSnapshot = snapshotFilename;
        FSHUB.pathHistory = [];
        updateSnapshotStatus(snapshotFilename, true, Boolean(snap.scanning));
        if (targetPath) {
            await loadPath(snapshotFilename, targetPath, { recordHistory: false });
        } else {
            await getFirstPathAndLoad(snapshotFilename);
        }
        if (!snap.scanning) await loadGroupsForTab('explorer', snapshotFilename);
    } else {
        document.getElementById('load-snapshot-btn').style.display = 'inline-block';
        updateSnapshotStatus(snapshotFilename, false, false);
    }
}

async function handleSnapshotChange() {
    const select = document.getElementById('snapshot-select');
    const selectedValue = select.value;
    const selectedOption = select.options[select.selectedIndex];
    const loadBtn = document.getElementById('load-snapshot-btn');
    loadBtn.style.display = 'none';

    if (!selectedValue) {
        FSHUB.currentSnapshot = null;
        resetExplorerView();
        updateSnapshotStatus('', false);
        return;
    }

    const isLoaded = Boolean(selectedOption && selectedOption.dataset.loaded === 'true');
    const isScanning = Boolean(selectedOption && selectedOption.dataset.scanning === 'true');
    if (isLoaded) {
        const changed = selectedValue !== FSHUB.currentSnapshot;
        FSHUB.currentSnapshot = selectedValue;
        updateSnapshotStatus(selectedValue, true, isScanning);
        if (changed) {
            FSHUB.pathHistory = [];
            await getFirstPathAndLoad(FSHUB.currentSnapshot);
            if (!isScanning) await loadGroupsForTab('explorer', FSHUB.currentSnapshot);
        }
    } else {
        loadBtn.style.display = 'inline-block';
        updateSnapshotStatus(selectedValue, false, false);
    }
}

function renderSnapshotLoadProgress(state) {
    const box = document.getElementById('snapshot-load-progress');
    const bar = document.getElementById('snapshot-load-progress-bar');
    const text = document.getElementById('snapshot-load-progress-text');
    if (!box || !bar || !text) return;

    box.style.display = 'block';
    const stageLabels = {
        reading: 'Reading snapshot',
        computing_totals: 'Computing directory totals',
        indexing: 'Writing local SQLite index',
        completed: 'Indexed',
        error: 'Failed',
    };
    const label = stageLabels[state.stage] || 'Loading snapshot';
    const loaded = Number(state.loaded_lines || 0).toLocaleString();
    const total = state.total_lines != null ? Number(state.total_lines).toLocaleString() : null;
    const pct = typeof state.progress === 'number' ? Math.max(0, Math.min(100, state.progress)) : null;

    if (pct !== null) {
        bar.style.width = `${pct}%`;
        bar.textContent = `${pct}%`;
    } else {
        bar.style.width = '100%';
        bar.textContent = label;
    }

    if (total !== null) {
        text.textContent = `${label}: ${loaded} / ${total} dirs`;
    } else if (state.loaded_lines) {
        text.textContent = `${label}: ${loaded} dirs`;
    } else {
        text.textContent = `${label}...`;
    }
}

function hideSnapshotLoadProgress() {
    const box = document.getElementById('snapshot-load-progress');
    if (box) box.style.display = 'none';
}

async function loadSelectedSnapshot() {
    const select = document.getElementById('snapshot-select');
    const loadBtn = document.getElementById('load-snapshot-btn');
    const selectedValue = select.value;

    if (!selectedValue) {
        alert('Please select a snapshot first');
        return;
    }

    const originalText = loadBtn.textContent;
    loadBtn.disabled = true;
    loadBtn.textContent = 'Indexing...';
    renderSnapshotLoadProgress({ stage: 'reading', loaded_lines: 0, total_lines: null, progress: 0 });

    let polling = true;
    const pollTimer = setInterval(async () => {
        if (!polling) return;
        try {
            const params = new URLSearchParams({ filename: selectedValue });
            const { ok, data } = await apiJson(`/api/v1/load_snapshot/status?${params}`);
            if (polling && ok && data.status && data.status !== 'idle') {
                renderSnapshotLoadProgress(data);
            }
        } catch (_err) {
            // ignore transient polling failure
        }
    }, 400);

    try {
        const { ok, data } = await apiJson('/api/v1/load_snapshot', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filename: selectedValue }),
        });

        if (ok && data.success) {
            FSHUB.currentSnapshot = selectedValue;
            FSHUB.pathHistory = [];
            await loadSnapshots();
            select.value = selectedValue;
            updateSnapshotStatus(selectedValue, true, false);
            await getFirstPathAndLoad(selectedValue);
            await loadGroupsForTab('explorer', selectedValue);
        } else {
            alert('Failed to load snapshot: ' + (data.error || 'Unknown error'));
        }
    } catch (error) {
        alert('Failed to load snapshot: ' + error.message);
    } finally {
        polling = false;
        clearInterval(pollTimer);
        hideSnapshotLoadProgress();
        loadBtn.disabled = false;
        loadBtn.textContent = originalText;
    }
}

async function unloadSelectedSnapshot() {
    const select = document.getElementById('snapshot-select');
    const selectedValue = select.value;
    if (!selectedValue || selectedValue.startsWith('live:')) return;
    if (!confirm(`Remove "${selectedValue}" from the local SQLite index? (The .jsonl.gz file on disk will NOT be deleted.)`)) {
        return;
    }
    const { ok, data } = await apiJson('/api/v1/unload_snapshot', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: selectedValue }),
    });
    if (!ok) {
        alert('Failed to remove from index: ' + (data.error || 'Unknown error'));
        return;
    }
    if (FSHUB.currentSnapshot === selectedValue) {
        FSHUB.currentSnapshot = null;
        resetExplorerView();
    }
    await loadSnapshots();
}

async function setSelectedSnapshotActive() {
    const select = document.getElementById('snapshot-select');
    const selectedValue = select.value;
    if (!selectedValue || selectedValue.startsWith('live:')) return;
    const { ok, data } = await apiJson('/api/v1/snapshots/set_active', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: selectedValue }),
    });
    if (!ok) {
        alert('Failed to set active snapshot: ' + (data.error || 'Unknown error'));
        return;
    }
    await loadSnapshots();
}

function showLiveWaitingBanner(snapshot) {
    const scanId = snapshot.slice('live:'.length);
    ExplorerState.liveScanId = scanId;
    const banner = document.getElementById('live-scan-banner');
    const textEl = document.getElementById('live-scan-banner-text');
    if (banner) banner.style.display = 'flex';
    if (textEl) textEl.textContent = '正在扫描中，正在等待首批目录结果…';
}

async function getFirstPathAndLoad(snapshot) {
    const seq = ++ExplorerState.loadSeq;
    const isLive = String(snapshot).startsWith('live:');
    if (isLive) {
        resetExplorerView();
        showLiveWaitingBanner(snapshot);
    }

    const params = new URLSearchParams({ snapshot, index: 0 });
    const { ok, status, data } = await apiJson(`/api/v1/getPath?${params}`);
    if (seq !== ExplorerState.loadSeq || FSHUB.currentSnapshot !== snapshot) return;

    if (ok && data.current_path) {
        await loadPath(snapshot, data.current_path, { recordHistory: false });
        return;
    }

    if (isLive) {
        const scanId = snapshot.slice('live:'.length);
        // Check if scan is still running; retry once per second until the root record lands.
        const stResp = await apiJson(`/api/v1/scan/${encodeURIComponent(scanId)}`);
        if (seq !== ExplorerState.loadSeq || FSHUB.currentSnapshot !== snapshot) return;
        if (stResp.ok && stResp.data.status === 'running') {
            ExplorerState.liveBootTimer = setTimeout(() => {
                if (FSHUB.currentSnapshot === snapshot) {
                    getFirstPathAndLoad(snapshot);
                }
            }, 1000);
        } else {
            await loadSnapshots();
        }
        return;
    }

    if (status !== 404) {
        await loadPath(snapshot, '/', { recordHistory: false });
    }
}

async function loadPath(snapshot, path, { recordHistory = true, silent = false } = {}) {
    if (!snapshot) return false;
    const seq = ++ExplorerState.loadSeq;
    const prevPath = FSHUB.currentPath;

    const filterSelect = document.getElementById('filter-select');
    const filterOutSelect = document.getElementById('filter-out-select');
    const useFilterCheck = document.getElementById('use-filter-check');

    const filterIn = [];
    const filterOut = [];
    if (useFilterCheck && useFilterCheck.checked) {
        Array.from(filterSelect.options).forEach((o) => { if (o.selected) filterIn.push(o.value); });
        Array.from(filterOutSelect.options).forEach((o) => { if (o.selected) filterOut.push(o.value); });
    }

    const params = new URLSearchParams({
        snapshot,
        path,
        use_filter: Boolean(useFilterCheck && useFilterCheck.checked),
        recursive_calc: Boolean(document.getElementById('recursive-calc-check')?.checked),
    });
    if (filterIn.length) params.append('filter_in', JSON.stringify(filterIn));
    if (filterOut.length) params.append('filter_out', JSON.stringify(filterOut));

    const { ok, data } = await apiJson(`/api/v1/getPath?${params}`);
    // Discard stale responses superseded by a newer navigation or snapshot switch.
    if (seq !== ExplorerState.loadSeq || FSHUB.currentSnapshot !== snapshot) {
        return 'superseded';
    }
    if (!ok) {
        if (!silent) console.error('Failed to load path:', data.error);
        return 'error';
    }

    if (recordHistory && prevPath !== data.current_path) {
        FSHUB.pathHistory.push(prevPath);
    }

    FSHUB.currentPath = data.current_path;
    FSHUB.currentPathStats = data;
    updateLiveScanBanner(data);
    updateBreadcrumb(FSHUB.currentPath);

    ExplorerState.originalDirs = [...(data.dirs || [])];
    ExplorerState.originalFiles = [...(data.files || [])];
    updateLocalStatsDisplay();

    if (!silent) {
        ExplorerState.dirsPage = 1;
        ExplorerState.filesPage = 1;
    }

    sortDirectories(ExplorerState.dirsSortColumn, true);
    sortFiles(ExplorerState.filesSortColumn, true);
    return 'ok';
}

function updateBreadcrumb(path) {
    const pathElement = document.getElementById('current-path');
    pathElement.innerHTML = '';

    const backBtn = document.getElementById('back-btn');
    backBtn.style.display = FSHUB.pathHistory.length > 0 ? 'inline-block' : 'none';

    if (path === '/') {
        pathElement.textContent = '/';
        return;
    }

    const segments = path.split('/').filter((s) => s !== '');
    const rootLink = document.createElement('a');
    rootLink.href = '#';
    rootLink.textContent = 'root';
    rootLink.addEventListener('click', (e) => {
        e.preventDefault();
        loadPath(FSHUB.currentSnapshot, '/');
    });
    pathElement.appendChild(rootLink);

    segments.forEach((segment, index) => {
        pathElement.appendChild(document.createTextNode(' / '));
        const link = document.createElement('a');
        link.href = '#';
        link.textContent = segment;
        const pathToSegment = '/' + segments.slice(0, index + 1).join('/');
        link.addEventListener('click', (e) => {
            e.preventDefault();
            loadPath(FSHUB.currentSnapshot, pathToSegment);
        });
        pathElement.appendChild(link);
    });
}

function goBack() {
    if (FSHUB.pathHistory.length > 0) {
        const prev = FSHUB.pathHistory.pop();
        loadPath(FSHUB.currentSnapshot, prev, { recordHistory: false });
    }
}

function useLocalStats() {
    return Boolean(document.getElementById('local-only-stats-check')?.checked);
}

function useDedupStats() {
    return Boolean(document.getElementById('dedup-hardlinks-check')?.checked);
}

function displayedDirectorySize(directory) {
    if (useDedupStats() && directory.unique_local_size != null) return directory.unique_local_size;
    return useLocalStats() ? directory.local_size : directory.S;
}

function displayedDirectoryCount(directory) {
    return useLocalStats() ? directory.local_file_count : directory.C;
}

function updateLocalStatsDisplay() {
    const localOnly = useLocalStats();
    const dedup = useDedupStats();
    document.getElementById('dirs-size-heading').textContent = dedup
        ? 'Unique Local Size'
        : (localOnly ? 'Fully Local Size' : 'Total Size');
    document.getElementById('dirs-files-heading').textContent =
        localOnly ? 'Fully Local Files' : 'Total Files';

    const stats = document.getElementById('path-stats');
    const data = FSHUB.currentPathStats;
    if (!data) {
        stats.textContent = '';
        return;
    }
    const parts = [
        `All: ${Number(data.C || 0).toLocaleString()} files (${formatBytes(data.S || 0)})`,
        `Local: ${Number(data.local_file_count || 0).toLocaleString()} files (${formatBytes(data.local_size || 0)})`,
    ];
    if (data.unique_local_size != null && data.unique_local_size !== data.local_size) {
        parts.push(`Hardlink-deduped local: ${formatBytes(data.unique_local_size)}`);
    }
    if (data.max_mtime) {
        parts.push(`Latest activity: ${formatTimestamp(data.max_mtime)}`);
    }
    stats.textContent = parts.join(' | ');
}

function updateSortIndicators(container, activeColumn, direction) {
    document.querySelectorAll(`${container} .sort-indicator`).forEach((el) => { el.textContent = ''; });
    const active = document.querySelector(`${container} th[data-column="${activeColumn}"] .sort-indicator`);
    if (active) active.textContent = direction === 'asc' ? '↑' : '↓';
}

function sortDirectories(column, preserveDirection = false) {
    if (!preserveDirection) {
        if (column === ExplorerState.dirsSortColumn) {
            ExplorerState.dirsSortDirection = ExplorerState.dirsSortDirection === 'asc' ? 'desc' : 'asc';
        } else {
            ExplorerState.dirsSortColumn = column;
            ExplorerState.dirsSortDirection = column === 'name' ? 'asc' : 'desc';
        }
    }
    ExplorerState.dirsSortColumn = column;
    const dir = ExplorerState.dirsSortDirection;
    updateSortIndicators('#dirs-container', column, dir);

    ExplorerState.originalDirs.sort((a, b) => {
        let va, vb;
        switch (column) {
            case 'name':
                return dir === 'asc'
                    ? a.name.toLowerCase().localeCompare(b.name.toLowerCase())
                    : b.name.toLowerCase().localeCompare(a.name.toLowerCase());
            case 'size':
                va = displayedDirectorySize(a) || 0;
                vb = displayedDirectorySize(b) || 0;
                return dir === 'asc' ? va - vb : vb - va;
            case 'files':
                va = displayedDirectoryCount(a) || 0;
                vb = displayedDirectoryCount(b) || 0;
                return dir === 'asc' ? va - vb : vb - va;
            case 'max_mtime':
                va = timestampSortValue(a.max_mtime || a.modified);
                vb = timestampSortValue(b.max_mtime || b.modified);
                return dir === 'asc' ? va - vb : vb - va;
            case 'created':
            case 'modified':
            case 'accessed':
                va = timestampSortValue(a[column]);
                vb = timestampSortValue(b[column]);
                return dir === 'asc' ? va - vb : vb - va;
            default:
                return 0;
        }
    });

    document.getElementById('dirs-sort').value = column;
    renderDirectoryTable();
}

function sortFiles(column, preserveDirection = false) {
    if (!preserveDirection) {
        if (column === ExplorerState.filesSortColumn) {
            ExplorerState.filesSortDirection = ExplorerState.filesSortDirection === 'asc' ? 'desc' : 'asc';
        } else {
            ExplorerState.filesSortColumn = column;
            ExplorerState.filesSortDirection = column === 'name' ? 'asc' : 'desc';
        }
    }
    ExplorerState.filesSortColumn = column;
    const dir = ExplorerState.filesSortDirection;
    updateSortIndicators('#files-container', column, dir);

    ExplorerState.originalFiles.sort((a, b) => {
        let va, vb;
        switch (column) {
            case 'name':
                return dir === 'asc'
                    ? a.name.toLowerCase().localeCompare(b.name.toLowerCase())
                    : b.name.toLowerCase().localeCompare(a.name.toLowerCase());
            case 'size':
                va = a.size || 0;
                vb = b.size || 0;
                return dir === 'asc' ? va - vb : vb - va;
            case 'created':
            case 'modified':
            case 'accessed':
                va = timestampSortValue(a[column]);
                vb = timestampSortValue(b[column]);
                return dir === 'asc' ? va - vb : vb - va;
            default:
                return 0;
        }
    });

    document.getElementById('files-sort').value = column;
    renderFileTable();
}

function renderPaginationBar(containerId, currentPage, totalPages, onPage) {
    const ul = document.getElementById(containerId);
    ul.innerHTML = '';
    if (totalPages <= 1) return;

    const addItem = (label, page, disabled, active) => {
        const li = document.createElement('li');
        li.className = `page-item${disabled ? ' disabled' : ''}${active ? ' active' : ''}`;
        const a = document.createElement('a');
        a.className = 'page-link';
        a.href = '#';
        a.textContent = label;
        if (!disabled) {
            a.addEventListener('click', (e) => {
                e.preventDefault();
                onPage(page);
            });
        }
        li.appendChild(a);
        ul.appendChild(li);
    };

    addItem('Previous', currentPage - 1, currentPage === 1, false);
    const start = Math.max(1, currentPage - 2);
    const end = Math.min(totalPages, currentPage + 2);
    if (start > 1) {
        addItem('1', 1, false, false);
        if (start > 2) addItem('...', currentPage, true, false);
    }
    for (let i = start; i <= end; i++) {
        addItem(String(i), i, false, i === currentPage);
    }
    if (end < totalPages) {
        if (end < totalPages - 1) addItem('...', currentPage, true, false);
        addItem(String(totalPages), totalPages, false, false);
    }
    addItem('Next', currentPage + 1, currentPage === totalPages, false);
}

function renderDirectoryTable() {
    const filterText = (document.getElementById('dirs-filter').value || '').toLowerCase();
    const filtered = ExplorerState.originalDirs.filter((d) => d.name.toLowerCase().includes(filterText));
    const totalPages = Math.max(1, Math.ceil(filtered.length / ExplorerState.dirsPerPage));
    if (ExplorerState.dirsPage > totalPages) ExplorerState.dirsPage = totalPages;

    const start = (ExplorerState.dirsPage - 1) * ExplorerState.dirsPerPage;
    const slice = filtered.slice(start, start + ExplorerState.dirsPerPage);

    const tbody = document.getElementById('dirs-tbody');
    tbody.innerHTML = '';

    if (slice.length === 0) {
        const row = document.createElement('tr');
        const cell = createTextCell('No directories match the filter.', 'text-center text-muted');
        cell.colSpan = 8;
        row.appendChild(cell);
        tbody.appendChild(row);
    } else {
        slice.forEach((dir) => {
            const row = document.createElement('tr');
            const nameCell = document.createElement('td');
            nameCell.className = 'filename-cell';
            const link = document.createElement('a');
            link.href = '#';
            link.textContent = dir.name;
            link.title = dir.name;
            link.addEventListener('click', (e) => {
                e.preventDefault();
                const next = FSHUB.currentPath === '/' ? `/${dir.name}` : `${FSHUB.currentPath}/${dir.name}`;
                loadPath(FSHUB.currentSnapshot, next);
            });
            nameCell.appendChild(link);
            if (dir.scanned === false) {
                const badge = document.createElement('span');
                badge.className = 'badge text-bg-secondary ms-1';
                badge.textContent = 'queued';
                nameCell.appendChild(badge);
            }
            row.appendChild(nameCell);

            row.appendChild(createTextCell(formatBytes(displayedDirectorySize(dir) || 0)));
            row.appendChild(createTextCell(Number(displayedDirectoryCount(dir) || 0).toLocaleString()));
            row.appendChild(createTextCell(formatTimestamp(dir.max_mtime || dir.modified)));
            row.appendChild(createTextCell(formatTimestamp(dir.created)));
            row.appendChild(createTextCell(formatTimestamp(dir.modified)));
            row.appendChild(createTextCell(formatTimestamp(dir.accessed)));

            const groupsCell = document.createElement('td');
            const fullDirPath = FSHUB.currentPath === '/' ? `/${dir.name}` : `${FSHUB.currentPath}/${dir.name}`;
            if (FSHUB.defaultGroups.length > 0 && !String(FSHUB.currentSnapshot).startsWith('live:')) {
                FSHUB.defaultGroups.forEach((g, idx) => {
                    const a = document.createElement('a');
                    a.href = '#';
                    a.textContent = `+${g}`;
                    a.className = 'me-1';
                    a.addEventListener('click', (e) => {
                        e.preventDefault();
                        addItemToGroup(fullDirPath, 'd', g);
                    });
                    groupsCell.appendChild(a);
                    if (idx < FSHUB.defaultGroups.length - 1) {
                        groupsCell.appendChild(document.createTextNode(' '));
                    }
                });
            } else {
                groupsCell.textContent = '—';
            }
            row.appendChild(groupsCell);
            tbody.appendChild(row);
        });
    }

    renderPaginationBar('dirs-pagination', ExplorerState.dirsPage, totalPages, (p) => {
        ExplorerState.dirsPage = p;
        renderDirectoryTable();
    });
}

function renderFileTable() {
    const filterText = (document.getElementById('files-filter').value || '').toLowerCase();
    const filtered = ExplorerState.originalFiles.filter((f) => f.name.toLowerCase().includes(filterText));
    const totalPages = Math.max(1, Math.ceil(filtered.length / ExplorerState.filesPerPage));
    if (ExplorerState.filesPage > totalPages) ExplorerState.filesPage = totalPages;

    const start = (ExplorerState.filesPage - 1) * ExplorerState.filesPerPage;
    const slice = filtered.slice(start, start + ExplorerState.filesPerPage);

    const tbody = document.getElementById('files-tbody');
    tbody.innerHTML = '';

    const cloudLabels = {
        pinned: 'Pinned',
        not_fully_local: 'Not fully local',
        evictable: 'Evictable',
    };

    if (slice.length === 0) {
        const row = document.createElement('tr');
        const cell = createTextCell('No files match the filter.', 'text-center text-muted');
        cell.colSpan = 8;
        row.appendChild(cell);
        tbody.appendChild(row);
    } else {
        slice.forEach((file) => {
            const row = document.createElement('tr');
            const nameCell = createTextCell(file.name, 'filename-cell');
            nameCell.title = file.name;
            nameCell.addEventListener('click', () => showTextPopup('Full Filename', file.name));
            row.appendChild(nameCell);

            const sizeText = file.is_hardlink_dup
                ? `${file.size_formatted} (hardlink)`
                : file.size_formatted;
            row.appendChild(createTextCell(sizeText));
            row.appendChild(createTextCell(cloudLabels[file.cloud_state] || '—'));
            row.appendChild(createTextCell(formatTimestamp(file.created)));
            row.appendChild(createTextCell(formatTimestamp(file.modified)));
            row.appendChild(createTextCell(formatTimestamp(file.accessed)));

            // Hash / replicas cell
            const hashCell = document.createElement('td');
            if (file.sha256) {
                const a = document.createElement('a');
                a.href = '#';
                a.className = 'hash-code';
                a.textContent = file.sha256.slice(0, 10) + '…';
                a.title = `${file.sha256} (click to view replicas)`;
                a.addEventListener('click', (e) => {
                    e.preventDefault();
                    openReplicasModal(file.sha256);
                });
                hashCell.appendChild(a);
            } else {
                hashCell.textContent = '—';
            }
            row.appendChild(hashCell);

            const groupsCell = document.createElement('td');
            const fullFilePath = FSHUB.currentPath === '/' ? `/${file.name}` : `${FSHUB.currentPath}/${file.name}`;
            if (FSHUB.defaultGroups.length > 0 && !String(FSHUB.currentSnapshot).startsWith('live:')) {
                FSHUB.defaultGroups.forEach((g) => {
                    const a = document.createElement('a');
                    a.href = '#';
                    a.textContent = `+${g}`;
                    a.className = 'me-1';
                    a.addEventListener('click', (e) => {
                        e.preventDefault();
                        addItemToGroup(fullFilePath, 'f', g);
                    });
                    groupsCell.appendChild(a);
                });
            } else {
                groupsCell.textContent = '—';
            }
            row.appendChild(groupsCell);
            tbody.appendChild(row);
        });
    }

    renderPaginationBar('files-pagination', ExplorerState.filesPage, totalPages, (p) => {
        ExplorerState.filesPage = p;
        renderFileTable();
    });
}

function initExplorerTab() {
    document.getElementById('refresh-snapshots').addEventListener('click', loadSnapshots);
    document.getElementById('snapshot-select').addEventListener('change', handleSnapshotChange);
    document.getElementById('load-snapshot-btn').addEventListener('click', loadSelectedSnapshot);
    document.getElementById('unload-snapshot-btn').addEventListener('click', unloadSelectedSnapshot);
    document.getElementById('set-active-snapshot-btn').addEventListener('click', setSelectedSnapshotActive);
    document.getElementById('back-btn').addEventListener('click', goBack);

    document.getElementById('toggle-dirs').addEventListener('click', () => {
        ExplorerState.dirsVisible = !ExplorerState.dirsVisible;
        document.getElementById('dirs-container').classList.toggle('hidden', !ExplorerState.dirsVisible);
        document.getElementById('toggle-dirs').textContent = ExplorerState.dirsVisible ? 'Hide Directories' : 'Show Directories';
    });
    document.getElementById('toggle-files').addEventListener('click', () => {
        ExplorerState.filesVisible = !ExplorerState.filesVisible;
        document.getElementById('files-container').classList.toggle('hidden', !ExplorerState.filesVisible);
        document.getElementById('toggle-files').textContent = ExplorerState.filesVisible ? 'Hide Files' : 'Show Files';
    });

    document.getElementById('live-auto-refresh-check').addEventListener('change', (e) => {
        ExplorerState.liveAutoRefresh = e.target.checked;
        if (!ExplorerState.liveAutoRefresh) {
            stopLiveExplorerRefresh();
        } else if (FSHUB.currentPathStats?.scanning) {
            updateLiveScanBanner(FSHUB.currentPathStats);
        }
    });
    document.getElementById('live-stop-scan-btn').addEventListener('click', async () => {
        if (!ExplorerState.liveScanId) return;
        await stopScanById(ExplorerState.liveScanId);
    });

    const refreshStats = () => {
        updateLocalStatsDisplay();
        sortDirectories(ExplorerState.dirsSortColumn, true);
    };
    document.getElementById('local-only-stats-check').addEventListener('change', refreshStats);
    document.getElementById('dedup-hardlinks-check').addEventListener('change', refreshStats);

    document.getElementById('use-filter-check').addEventListener('change', function () {
        const rec = document.getElementById('recursive-calc-check');
        rec.disabled = !this.checked;
        if (!this.checked) rec.checked = false;
        if (FSHUB.currentSnapshot) loadPath(FSHUB.currentSnapshot, FSHUB.currentPath, { recordHistory: false });
    });
    document.getElementById('apply-explorer-filter-btn').addEventListener('click', () => {
        if (FSHUB.currentSnapshot) loadPath(FSHUB.currentSnapshot, FSHUB.currentPath, { recordHistory: false });
    });

    document.getElementById('dirs-sort').value = ExplorerState.dirsSortColumn;
    document.getElementById('files-sort').value = ExplorerState.filesSortColumn;
    document.getElementById('dirs-pagesize').value = String(ExplorerState.dirsPerPage);
    document.getElementById('files-pagesize').value = String(ExplorerState.filesPerPage);

    document.querySelectorAll('#dirs-container .sortable-header').forEach((header) => {
        header.addEventListener('click', () => sortDirectories(header.getAttribute('data-column')));
    });
    document.querySelectorAll('#files-container .sortable-header').forEach((header) => {
        header.addEventListener('click', () => sortFiles(header.getAttribute('data-column')));
    });

    document.getElementById('dirs-filter').addEventListener('input', () => {
        ExplorerState.dirsPage = 1;
        renderDirectoryTable();
    });
    document.getElementById('files-filter').addEventListener('input', () => {
        ExplorerState.filesPage = 1;
        renderFileTable();
    });
    document.getElementById('dirs-sort').addEventListener('change', (e) => sortDirectories(e.target.value));
    document.getElementById('files-sort').addEventListener('change', (e) => sortFiles(e.target.value));
    document.getElementById('dirs-pagesize').addEventListener('change', (e) => {
        ExplorerState.dirsPerPage = parseInt(e.target.value, 10);
        ExplorerState.dirsPage = 1;
        renderDirectoryTable();
    });
    document.getElementById('files-pagesize').addEventListener('change', (e) => {
        ExplorerState.filesPerPage = parseInt(e.target.value, 10);
        ExplorerState.filesPage = 1;
        renderFileTable();
    });
}
