// Scanner tab: BFS scan launcher (with skip_paths & media tagging),
// Stop Scan, Browse Live button, and bounded scan log viewer.

const ScannerState = {
    pollInterval: null,
    currentScanLogId: null,
    scanLogCursor: 0,
    scanLogGeneration: 0,
};

function scanStatusBadge(status) {
    const classes = {
        running: 'text-bg-primary',
        completed: 'text-bg-success',
        completed_with_errors: 'text-bg-warning',
        cancelled: 'text-bg-secondary',
        error: 'text-bg-danger',
        interrupted: 'text-bg-warning',
    };
    const badge = document.createElement('span');
    badge.className = `badge ${classes[status] || 'text-bg-secondary'}`;
    badge.textContent = status;
    return badge;
}

function scanDurationSeconds(scan) {
    if (typeof scan.duration === 'number') return scan.duration;
    if (!scan.start_time) return null;
    const end = scan.finish_time || (scan.status === 'running' ? Math.floor(Date.now() / 1000) : null);
    if (end == null) return null;
    return Math.max(0, end - scan.start_time);
}

async function startScan() {
    const scanPath = document.getElementById('scan-path').value.trim();
    if (!scanPath) {
        alert('Please enter a path to scan');
        return;
    }

    const skipRaw = document.getElementById('scan-skip-paths').value || '';
    const skipPaths = skipRaw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);

    const mediaSelect = document.getElementById('scan-media-select');
    const mediaId = mediaSelect ? mediaSelect.value : '';
    const mediaName = (mediaSelect && mediaSelect.selectedIndex > 0)
        ? mediaSelect.options[mediaSelect.selectedIndex].dataset.mediaName || ''
        : '';

    const { ok, data } = await apiJson('/api/v1/scan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            path: scanPath,
            skip_paths: skipPaths,
            media_id: mediaId,
            media_name: mediaName,
        }),
    });

    if (!ok) {
        alert('Scan failed: ' + (data.error || 'Unknown error'));
        return;
    }

    startScanPolling();
    await loadSnapshots();
    if (document.getElementById('scan-browse-immediately')?.checked && data.live_snapshot) {
        await openSnapshotInExplorer(data.live_snapshot);
    }
}

async function stopScanById(scanId) {
    const { ok, data } = await apiJson(`/api/v1/scan/${encodeURIComponent(scanId)}/stop`, {
        method: 'POST',
    });
    if (!ok) {
        alert('Failed to stop scan: ' + (data.error || 'Unknown error'));
        return;
    }
    await loadScanTasks();
}

async function startScanPolling() {
    stopScanPolling();
    const hasRunning = await loadScanTasks();
    loadScanResults();
    if (hasRunning) {
        ScannerState.pollInterval = setInterval(async () => {
            const stillRunning = await loadScanTasks();
            if (!stillRunning) {
                loadScanResults();
                loadSnapshots();
                stopScanPolling();
            }
        }, 2500);
    }
}

function stopScanPolling() {
    if (ScannerState.pollInterval) {
        clearInterval(ScannerState.pollInterval);
        ScannerState.pollInterval = null;
    }
}

async function loadScanTasks() {
    const { ok, data } = await apiJson('/api/v1/scan-tasks');
    if (!ok) return false;

    const tbody = document.getElementById('scan-tasks-tbody');
    tbody.innerHTML = '';

    (data.scans || []).forEach((scan) => {
        const counters = scan.counters || {};
        const row = document.createElement('tr');

        const pathCell = createTextCell(scan.path || '', 'filename-cell');
        pathCell.title = scan.path || '';
        row.appendChild(pathCell);

        const statusCell = document.createElement('td');
        statusCell.appendChild(scanStatusBadge(scan.status));
        if (scan.error) statusCell.title = scan.error;
        row.appendChild(statusCell);

        const dirs = counters.scanned_dirs ? `${Number(counters.scanned_dirs).toLocaleString()} dirs / ` : '';
        row.appendChild(createTextCell(
            `${dirs}${Number(counters.scanned_count || 0).toLocaleString()} files / ${formatBytes(counters.scanned_size || 0)}`
        ));
        row.appendChild(createTextCell(String(counters.error_count ?? (counters.errors || []).length)));

        const currentCell = createTextCell(counters.current_path || '', 'filename-cell');
        currentCell.title = counters.current_path || '';
        row.appendChild(currentCell);

        row.appendChild(createTextCell(scan.start_time ? formatTimestamp(scan.start_time) : ''));
        row.appendChild(createTextCell(scan.finish_time ? formatTimestamp(scan.finish_time) : ''));
        row.appendChild(createTextCell(formatDuration(scanDurationSeconds(scan))));

        const actionCell = document.createElement('td');
        actionCell.className = 'text-nowrap';

        if (scan.status === 'running' && scan.live_snapshot) {
            const browseBtn = document.createElement('button');
            browseBtn.className = 'btn btn-sm btn-outline-success me-1';
            browseBtn.textContent = 'Browse Live';
            browseBtn.addEventListener('click', () => openSnapshotInExplorer(scan.live_snapshot));
            actionCell.appendChild(browseBtn);

            const stopBtn = document.createElement('button');
            stopBtn.className = 'btn btn-sm btn-outline-danger me-1';
            stopBtn.textContent = 'Stop';
            stopBtn.addEventListener('click', () => stopScanById(scan.scan_id));
            actionCell.appendChild(stopBtn);
        } else if (scan.result_file) {
            const openBtn = document.createElement('button');
            openBtn.className = 'btn btn-sm btn-outline-secondary me-1';
            openBtn.textContent = 'Open';
            openBtn.addEventListener('click', () => openSnapshotInExplorer(scan.result_file));
            actionCell.appendChild(openBtn);
        }

        const logButton = document.createElement('button');
        logButton.className = 'btn btn-sm btn-outline-primary';
        logButton.textContent = 'Log';
        logButton.disabled = !scan.log_available;
        logButton.addEventListener('click', () => showScanLog(scan.scan_id));
        actionCell.appendChild(logButton);

        row.appendChild(actionCell);
        tbody.appendChild(row);
    });

    return (data.scans || []).some((s) => s.status === 'running');
}

function scanLogDetails(record) {
    const counters = record.counters || {};
    if (record.event === 'started') {
        return `Path: ${record.path}; skipped: ${(record.skip_paths || []).join(', ') || 'none'}`;
    }
    if (record.event === 'scan_error') return record.message || '';
    if (record.event === 'failed') return record.error || '';
    if (record.event === 'cancelled') {
        return `Cancelled after ${counters.scanned_count || 0} files (${formatBytes(counters.scanned_size || 0)})`;
    }
    if (record.event === 'completed') {
        return `Snapshot: ${record.result_file}; files: ${counters.scanned_count || 0}; size: ${formatBytes(counters.scanned_size || 0)}; errors: ${counters.error_count || 0}`;
    }
    return `Current: ${counters.current_path || ''}; files: ${counters.scanned_count || 0}; size: ${formatBytes(counters.scanned_size || 0)}; errors: ${counters.error_count || 0}`;
}

function setScanLogPager(hasMore) {
    document.getElementById('scan-log-more').hidden = !hasMore;
}

async function loadScanLogPage(limit = 200, generation = ScannerState.scanLogGeneration) {
    const scanId = ScannerState.currentScanLogId;
    const cursor = ScannerState.scanLogCursor;
    if (!scanId) return false;

    const moreButton = document.getElementById('scan-log-more');
    moreButton.disabled = true;
    try {
        const params = new URLSearchParams({ cursor, limit });
        const { ok, data } = await apiJson(`/api/v1/scan/${encodeURIComponent(scanId)}/log?${params}`);
        if (generation !== ScannerState.scanLogGeneration || scanId !== ScannerState.currentScanLogId) {
            return false;
        }
        if (!ok) {
            alert('Failed to load scan log: ' + (data.error || 'Unknown error'));
            return false;
        }
        const tbody = document.getElementById('scan-log-tbody');
        (data.records || []).forEach((record) => {
            const row = document.createElement('tr');
            [formatTimestamp(record.timestamp), record.event, scanLogDetails(record)].forEach((val) => {
                row.appendChild(createTextCell(val));
            });
            tbody.appendChild(row);
        });
        ScannerState.scanLogCursor = data.next_cursor;
        setScanLogPager(Boolean(data.has_more));
        return true;
    } finally {
        if (generation === ScannerState.scanLogGeneration) moreButton.disabled = false;
    }
}

async function showScanLog(scanId) {
    const generation = ++ScannerState.scanLogGeneration;
    ScannerState.currentScanLogId = scanId;
    ScannerState.scanLogCursor = 0;
    document.getElementById('scan-log-id').textContent = scanId;
    document.getElementById('scan-log-tbody').innerHTML = '';
    setScanLogPager(false);
    if (await loadScanLogPage(200, generation) && generation === ScannerState.scanLogGeneration) {
        bootstrap.Modal.getOrCreateInstance(document.getElementById('scan-log-modal')).show();
    }
}

async function loadScanResults() {
    const { ok, data } = await apiJson('/api/v1/scans');
    if (!ok) return;
    const tbody = document.getElementById('scan-results-tbody');
    tbody.innerHTML = '';

    (data.scan_files || []).forEach((file) => {
        const row = document.createElement('tr');
        const nameCell = createTextCell(file.filename, 'filename-cell');
        nameCell.title = file.filename;
        nameCell.addEventListener('click', () => showTextPopup('Snapshot Filename', file.filename));
        row.appendChild(nameCell);
        row.appendChild(createTextCell(formatBytes(file.size)));
        row.appendChild(createTextCell(formatTimestamp(file.modified)));
        tbody.appendChild(row);
    });
}

function initScannerTab() {
    document.getElementById('start-scan').addEventListener('click', startScan);
    document.getElementById('scan-log-more').addEventListener('click', () => loadScanLogPage());
    document.getElementById('scan-log-modal').addEventListener('hidden.bs.modal', () => {
        ScannerState.scanLogGeneration++;
        ScannerState.currentScanLogId = null;
        setScanLogPager(false);
    });
    document.getElementById('refresh-scan-tasks').addEventListener('click', () => {
        loadScanTasks();
        loadScanResults();
    });
    document.getElementById('scanner-tab').addEventListener('shown.bs.tab', startScanPolling);
    document.getElementById('scanner-tab').addEventListener('hidden.bs.tab', stopScanPolling);
}
