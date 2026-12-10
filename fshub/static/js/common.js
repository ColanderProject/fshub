// Shared utilities, state, and modals for fshub UI.

const FSHUB = {
    currentSnapshot: null,
    currentPath: '/',
    currentPathStats: null,
    pathHistory: [],
    allSnapshots: [],
    allGroups: [],
    allDevices: [],
    defaultGroups: [],
    liveRefreshTimer: null,
};

async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
        credentials: 'same-origin',
        ...options,
    });
    const text = await resp.text();
    let data;
    try {
        data = text ? JSON.parse(text) : {};
    } catch (_err) {
        data = { error: `HTTP ${resp.status}: ${text.slice(0, 200)}` };
    }
    return { ok: resp.ok, status: resp.status, data };
}

function parseTimestamp(timestamp) {
    if (timestamp === null || timestamp === undefined || timestamp === '' || timestamp === 'N/A' || timestamp === 0) {
        return null;
    }
    if (timestamp instanceof Date) {
        return Number.isNaN(timestamp.getTime()) ? null : timestamp;
    }
    if (typeof timestamp === 'number') {
        if (!Number.isFinite(timestamp)) return null;
        const date = new Date(timestamp * 1000);
        return Number.isNaN(date.getTime()) ? null : date;
    }
    if (typeof timestamp === 'string') {
        const trimmed = timestamp.trim();
        if (!trimmed) return null;
        if (/^-?\d+(\.\d+)?$/.test(trimmed)) {
            const num = Number(trimmed);
            if (num === 0) return null;
            const date = new Date(num * 1000);
            return Number.isNaN(date.getTime()) ? null : date;
        }
        const date = new Date(trimmed);
        return Number.isNaN(date.getTime()) ? null : date;
    }
    const date = new Date(timestamp);
    return Number.isNaN(date.getTime()) ? null : date;
}

function timestampSortValue(timestamp) {
    const date = parseTimestamp(timestamp);
    return date ? date.getTime() : -Infinity;
}

function formatTimestamp(timestamp) {
    const date = parseTimestamp(timestamp);
    if (!date) return 'N/A';
    const pad = (n) => String(n).padStart(2, '0');
    return (
        `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
        `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    );
}

function formatBytes(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value < 0) return 'N/A';
    if (value === 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
    const i = Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1);
    return `${parseFloat((value / Math.pow(1024, i)).toFixed(2))} ${units[i]}`;
}

function formatDuration(seconds) {
    if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '';
    seconds = Math.floor(seconds);
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const rest = seconds % 60;
    if (hours > 0) return `${hours}h ${minutes}m ${rest}s`;
    if (minutes > 0) return `${minutes}m ${rest}s`;
    return `${rest}s`;
}

function createTextCell(text, className = '') {
    const cell = document.createElement('td');
    if (className) cell.className = className;
    cell.textContent = text;
    return cell;
}

function showError(elementId, message) {
    const el = document.getElementById(elementId);
    if (!el) return;
    el.textContent = '';
    const p = document.createElement('p');
    p.className = 'text-danger mb-0';
    p.textContent = message;
    el.appendChild(p);
}

function showTextPopup(title, text) {
    const titleEl = document.getElementById('filename-popup-title');
    const bodyEl = document.getElementById('full-filename-text');
    if (titleEl) titleEl.textContent = title || 'Details';
    if (bodyEl) bodyEl.textContent = text;
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('filename-popup'));
    modal.show();
}

function activateTab(tabButtonId) {
    const btn = document.getElementById(tabButtonId);
    if (!btn) return;
    bootstrap.Tab.getOrCreateInstance(btn).show();
}

function snapshotOptionLabel(snapshot) {
    if (snapshot.scanning) {
        const files = Number(snapshot.file_count || 0).toLocaleString();
        const dirs = Number(snapshot.dir_count || 0).toLocaleString();
        return `[SCANNING] ${snapshot.path || snapshot.filename} (${dirs} dirs, ${files} files, ${formatBytes(snapshot.size)})`;
    }
    const parts = [];
    if (snapshot.device_name) parts.push(snapshot.device_name);
    if (snapshot.media_name) parts.push(`media:${snapshot.media_name}`);
    if (snapshot.timestamp) parts.push(formatTimestamp(snapshot.timestamp));
    parts.push(formatBytes(snapshot.size));
    let label = `${snapshot.filename} (${parts.join(', ')})`;
    if (snapshot.is_active) label += ' [ACTIVE]';
    if (snapshot.loaded) label += ' [INDEXED]';
    return label;
}

function populateSnapshotDropdown(selectId, { includeLive = false, indexedOnly = false, preserveValue = true } = {}) {
    const select = document.getElementById(selectId);
    if (!select) return;
    const prev = preserveValue ? select.value : '';
    select.innerHTML = '<option value="">-- Select a snapshot --</option>';
    FSHUB.allSnapshots.forEach((snap) => {
        if (!includeLive && snap.scanning) return;
        if (indexedOnly && !snap.loaded) return;
        const opt = document.createElement('option');
        opt.value = snap.filename;
        opt.textContent = snapshotOptionLabel(snap);
        opt.dataset.loaded = snap.loaded ? 'true' : 'false';
        opt.dataset.scanning = snap.scanning ? 'true' : 'false';
        select.appendChild(opt);
    });
    if (prev && Array.from(select.options).some((o) => o.value === prev)) {
        select.value = prev;
    } else if (FSHUB.currentSnapshot && Array.from(select.options).some((o) => o.value === FSHUB.currentSnapshot)) {
        select.value = FSHUB.currentSnapshot;
    }
}

async function openCleanupScriptModal(paths) {
    if (!paths || paths.length === 0) {
        alert('Please select at least one file or directory first.');
        return;
    }
    const shell = document.getElementById('cleanup-shell-select')?.value || 'powershell';
    const { ok, data } = await apiJson('/api/v1/cleanup/script', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths, shell }),
    });
    if (!ok) {
        alert('Failed to generate script: ' + (data.error || 'Unknown error'));
        return;
    }
    const modalEl = document.getElementById('cleanup-script-modal');
    modalEl.dataset.paths = JSON.stringify(paths);
    document.getElementById('cleanup-script-summary').textContent =
        `${data.count} path(s) — dry-run flags included by default (-WhatIf / echo). Review carefully before running.`;
    document.getElementById('cleanup-script-output').textContent = data.script;
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
}

async function openReplicasModal(fileHash) {
    if (!fileHash) return;
    const { ok, data } = await apiJson(`/api/v1/replicas/${encodeURIComponent(fileHash)}`);
    if (!ok) {
        alert('Failed to load replicas: ' + (data.error || 'Unknown error'));
        return;
    }
    document.getElementById('replicas-modal-hash').textContent =
        `${data.algorithm.toUpperCase()}: ${data.hash} — ${data.location_count} distinct location(s)`;

    const tbody = document.getElementById('replicas-modal-tbody');
    tbody.innerHTML = '';

    (data.snapshot_copies || []).forEach((copy) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell('Device'));
        row.appendChild(createTextCell(
            copy.media_name ? `${copy.device_name} (${copy.media_name})` : copy.device_name
        ));
        const pcell = createTextCell(copy.full_path, 'path-cell');
        pcell.title = copy.full_path;
        row.appendChild(pcell);
        row.appendChild(createTextCell(formatBytes(copy.size)));
        row.appendChild(createTextCell(formatTimestamp(copy.mtime)));
        tbody.appendChild(row);
    });

    (data.ledger_copies || []).forEach((copy) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(copy.owner_type === 'media' ? 'Portable Media (Ledger)' : 'Device (Ledger)'));
        row.appendChild(createTextCell(copy.owner_name || copy.owner_id || copy.owner_key));
        const pcell = createTextCell(copy.full_path, 'path-cell');
        pcell.title = copy.full_path;
        row.appendChild(pcell);
        row.appendChild(createTextCell(formatBytes(copy.size)));
        row.appendChild(createTextCell(formatTimestamp(copy.timestamp)));
        tbody.appendChild(row);
    });

    (data.backup_copies || []).forEach((copy) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(`Backup (${copy.backup_type})`));
        row.appendChild(createTextCell(`${copy.target_name} / ${copy.backup_name}`));
        const pcell = createTextCell(copy.dest_path, 'path-cell');
        pcell.title = copy.dest_path;
        row.appendChild(pcell);
        row.appendChild(createTextCell(formatBytes(copy.size)));
        row.appendChild(createTextCell(formatTimestamp(copy.backed_up_at)));
        tbody.appendChild(row);
    });

    if (tbody.children.length === 0) {
        const row = document.createElement('tr');
        const cell = createTextCell('No copies recorded.');
        cell.colSpan = 5;
        row.appendChild(cell);
        tbody.appendChild(row);
    }

    bootstrap.Modal.getOrCreateInstance(document.getElementById('replicas-modal')).show();
}

function initSharedModals() {
    const shellSelect = document.getElementById('cleanup-shell-select');
    if (shellSelect) {
        shellSelect.addEventListener('change', async () => {
            const modalEl = document.getElementById('cleanup-script-modal');
            const paths = JSON.parse(modalEl.dataset.paths || '[]');
            if (paths.length) await openCleanupScriptModal(paths);
        });
    }
    const copyBtn = document.getElementById('cleanup-script-copy');
    if (copyBtn) {
        copyBtn.addEventListener('click', async () => {
            const text = document.getElementById('cleanup-script-output').textContent;
            try {
                await navigator.clipboard.writeText(text);
                copyBtn.textContent = 'Copied!';
                setTimeout(() => { copyBtn.textContent = 'Copy Script'; }, 1500);
            } catch (_e) {
                alert('Could not copy automatically; please select and copy the text.');
            }
        });
    }
}
