// Hashes & Duplicates tab: persistent incremental hashing, coverage dashboard,
// and single-snapshot or cross-device duplicate explorer with cleanup script export.

const HashState = {
    pollTimer: null,
    selectedDups: new Map(), // key: `${device_id}\0${media_name}\0${full_path}` -> { device, path }
};

function updateDupSelectionCount() {
    const btn = document.getElementById('dup-export-script-btn');
    if (btn) {
        btn.textContent = `Generate Cleanup Script (${HashState.selectedDups.size})`;
        btn.disabled = HashState.selectedDups.size === 0;
    }
}

function selectedHashAlgorithm() {
    return document.getElementById('hash-algorithm-select')?.value || 'sha256';
}

async function loadHashCoverage() {
    const algorithm = selectedHashAlgorithm();
    const params = new URLSearchParams({ algorithm });
    const { ok, data } = await apiJson(`/api/v1/hash/coverage?${params}`);
    if (!ok) return;
    const tbody = document.getElementById('hash-coverage-tbody');
    if (!tbody) return;
    tbody.innerHTML = '';

    const items = data.coverage || [];
    if (!items.length) {
        const row = document.createElement('tr');
        const cell = createTextCell('No indexed active snapshots yet.', 'text-muted');
        cell.colSpan = 5;
        row.appendChild(cell);
        tbody.appendChild(row);
        return;
    }

    items.forEach((item) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(
            item.media_name ? `${item.device_name} (${item.media_name})` : item.device_name
        ));
        const fcell = createTextCell(item.filename, 'filename-cell');
        fcell.title = item.filename;
        row.appendChild(fcell);
        const pct = item.local_file_count
            ? Math.round((item.hashed_files / item.local_file_count) * 100)
            : 0;
        row.appendChild(createTextCell(
            `${Number(item.hashed_files).toLocaleString()} / ${Number(item.local_file_count).toLocaleString()} (${pct}%)`
        ));
        row.appendChild(createTextCell(`${item.hashed_size_formatted} / ${item.local_size_formatted}`));
        row.appendChild(createTextCell(formatTimestamp(item.scan_finish)));
        tbody.appendChild(row);
    });
}

async function startHashJob(kind) {
    const snapshot = document.getElementById('hash-snapshot-select').value;
    if (!snapshot) {
        alert('Please select an indexed snapshot first.');
        return;
    }
    const algorithm = document.getElementById('hash-algorithm-select').value || 'sha256';
    const minSizeMb = Number(document.getElementById('hash-min-mb').value || 0);
    const pathPrefix = document.getElementById('hash-path-prefix').value.trim();
    const skipCloud = document.getElementById('hash-skip-cloud').checked;
    const onlyCollisions = document.getElementById('hash-only-collisions').checked;

    const endpoint = kind === 'duplicates' ? '/api/v1/hash/duplicates' : '/api/v1/hash/calculate';
    const { ok, data } = await apiJson(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            snapshot_filename: snapshot,
            algorithm,
            min_size: Math.max(0, Math.floor(minSizeMb * 1024 * 1024)),
            path_prefix: pathPrefix,
            skip_cloud: skipCloud,
            only_size_collisions: onlyCollisions,
        }),
    });

    if (!ok) {
        alert('Failed to start hashing: ' + (data.error || 'Unknown error'));
        return;
    }
    startHashTaskPolling();
}

async function stopHashTask(taskId) {
    await apiJson(`/api/v1/hash/stop/${encodeURIComponent(taskId)}`, { method: 'POST' });
    await loadHashTasks();
}

async function loadHashTasks() {
    const { ok, data } = await apiJson('/api/v1/hash/tasks');
    if (!ok) return false;

    const tbody = document.getElementById('hash-tasks-tbody');
    tbody.innerHTML = '';

    const tasks = data.tasks || [];
    if (!tasks.length) {
        const row = document.createElement('tr');
        const cell = createTextCell('No hash tasks started in this session.', 'text-muted');
        cell.colSpan = 7;
        row.appendChild(cell);
        tbody.appendChild(row);
        return false;
    }

    tasks.forEach((task) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(`${task.kind} (${task.algorithm})`));
        const scell = createTextCell(task.snapshot_filename || '', 'filename-cell');
        scell.title = task.snapshot_filename || '';
        row.appendChild(scell);

        const stCell = document.createElement('td');
        const badge = document.createElement('span');
        const cls = {
            started: 'text-bg-info',
            running: 'text-bg-primary',
            completed: 'text-bg-success',
            cancelled: 'text-bg-secondary',
            error: 'text-bg-danger',
        }[task.status] || 'text-bg-secondary';
        badge.className = `badge ${cls}`;
        badge.textContent = task.status;
        if (task.error) badge.title = task.error;
        stCell.appendChild(badge);
        row.appendChild(stCell);

        const pct = task.progress != null ? `${task.progress}%` : '';
        row.appendChild(createTextCell(
            `${task.processed_files}/${task.total_files} ${pct} (cached: ${task.cached_files}, cloud skipped: ${task.skipped_cloud_files}, failed: ${task.failed_files})`
        ));
        row.appendChild(createTextCell(formatBytes(task.hashed_bytes || 0)));

        const curCell = createTextCell(task.current_file || (task.error || ''), 'path-cell');
        curCell.title = task.current_file || (task.error || '');
        row.appendChild(curCell);

        const actCell = document.createElement('td');
        if (task.status === 'started' || task.status === 'running') {
            const btn = document.createElement('button');
            btn.className = 'btn btn-sm btn-outline-danger';
            btn.textContent = 'Stop';
            btn.addEventListener('click', () => stopHashTask(task.task_id));
            actCell.appendChild(btn);
        } else {
            actCell.textContent = '—';
        }
        row.appendChild(actCell);
        tbody.appendChild(row);
    });

    return tasks.some((t) => t.status === 'started' || t.status === 'running');
}

function stopHashTaskPolling() {
    if (HashState.pollTimer) {
        clearInterval(HashState.pollTimer);
        HashState.pollTimer = null;
    }
}

async function startHashTaskPolling() {
    stopHashTaskPolling();
    const running = await loadHashTasks();
    if (running) {
        HashState.pollTimer = setInterval(async () => {
            const still = await loadHashTasks();
            if (!still) {
                stopHashTaskPolling();
                loadHashCoverage();
                loadPersistedDuplicates();
            }
        }, 1500);
    }
}

async function loadPersistedDuplicates() {
    const scope = document.getElementById('dup-scope-select').value;
    const snapshot = document.getElementById('dup-snapshot-select').value;
    const minMb = Number(document.getElementById('dup-min-mb').value || 0);
    const algorithm = selectedHashAlgorithm();
    const params = new URLSearchParams({
        scope,
        algorithm,
        min_size: String(Math.max(0, Math.floor(minMb * 1024 * 1024))),
        limit: '100',
    });
    if (scope === 'snapshot') {
        if (!snapshot) {
            alert('Please select a snapshot when scope is Single Snapshot.');
            return;
        }
        params.append('snapshot', snapshot);
    }

    const out = document.getElementById('dup-results-content');
    out.textContent = 'Loading duplicate groups...';

    const { ok, data } = await apiJson(`/api/v1/duplicates?${params}`);
    if (!ok) {
        showError('dup-results-content', data.error || 'Failed to load duplicates');
        return;
    }

    out.innerHTML = '';
    const groups = data.groups || [];
    const header = document.createElement('div');
    header.className = 'alert alert-secondary py-2';
    header.textContent =
        `Found ${groups.length} duplicate hash group(s). Potential reclaimable space: ${data.total_reclaimable_formatted}.`;
    out.appendChild(header);

    if (!groups.length) {
        const p = document.createElement('p');
        p.className = 'text-muted';
        p.textContent = 'No duplicate hashes persisted yet. Run hashing above first.';
        out.appendChild(p);
        return;
    }

    groups.forEach((grp) => {
        const card = document.createElement('div');
        card.className = 'card mb-2';

        const cardHeader = document.createElement('div');
        cardHeader.className = 'card-header py-2 d-flex justify-content-between align-items-center';
        const left = document.createElement('span');
        left.innerHTML = `<strong class="text-danger">Save ${grp.reclaimable_formatted}</strong> ` +
            `(${grp.count} copies × ${grp.size_formatted}, ${grp.location_count} location(s))`;
        const right = document.createElement('span');
        right.className = 'hash-code text-muted';
        right.textContent = grp.hash.slice(0, 16) + '…';
        right.title = grp.hash;
        cardHeader.appendChild(left);
        cardHeader.appendChild(right);
        card.appendChild(cardHeader);

        const list = document.createElement('ul');
        list.className = 'list-group list-group-flush';
        (grp.files || []).forEach((f, idx) => {
            const li = document.createElement('li');
            li.className = 'list-group-item py-1 d-flex align-items-center justify-content-between';

            const label = document.createElement('label');
            label.className = 'd-flex align-items-center mb-0 gap-2 flex-grow-1';
            const cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.className = 'form-check-input mt-0';
            const sourceId = `${f.device_id || ''}\0${f.media_name || ''}`;
            const sourceLabel = f.media_name ? `${f.device_name}/${f.media_name}` : (f.device_name || 'local');
            const selKey = `${sourceId}\0${f.full_path}`;
            cb.checked = HashState.selectedDups.has(selKey);
            cb.addEventListener('change', () => {
                if (cb.checked) HashState.selectedDups.set(selKey, { sourceId, device: sourceLabel, path: f.full_path });
                else HashState.selectedDups.delete(selKey);
                updateDupSelectionCount();
            });
            const devBadge = document.createElement('span');
            devBadge.className = 'badge text-bg-light border';
            devBadge.textContent = sourceLabel;
            const pathSpan = document.createElement('span');
            pathSpan.className = 'small text-break';
            pathSpan.textContent = f.full_path;
            label.appendChild(cb);
            label.appendChild(devBadge);
            label.appendChild(pathSpan);

            const metaSpan = document.createElement('span');
            metaSpan.className = 'small text-muted text-nowrap ms-2';
            metaSpan.textContent = `${idx === 0 ? '[keep candidate] ' : ''}${formatTimestamp(f.mtime)}`;

            li.appendChild(label);
            li.appendChild(metaSpan);
            list.appendChild(li);
        });
        card.appendChild(list);
        out.appendChild(card);
    });
}

function initHashesTab() {
    document.getElementById('hash-start-all-btn').addEventListener('click', () => startHashJob('calculate'));
    document.getElementById('hash-start-dups-btn').addEventListener('click', () => startHashJob('duplicates'));
    document.getElementById('hash-algorithm-select').addEventListener('change', () => {
        loadHashCoverage();
    });
    document.getElementById('hash-refresh-btn').addEventListener('click', () => {
        loadHashCoverage();
        loadHashTasks();
        loadPersistedDuplicates();
    });
    document.getElementById('dup-load-btn').addEventListener('click', loadPersistedDuplicates);
    document.getElementById('dup-clear-sel-btn').addEventListener('click', () => {
        HashState.selectedDups.clear();
        updateDupSelectionCount();
        document.querySelectorAll('#dup-results-content input[type="checkbox"]').forEach((cb) => { cb.checked = false; });
    });
    document.getElementById('dup-export-script-btn').addEventListener('click', () => {
        const entries = Array.from(HashState.selectedDups.values());
        const sourceIds = new Set(entries.map((e) => e.sourceId));
        if (sourceIds.size > 1) {
            const labels = Array.from(new Set(entries.map((e) => e.device)));
            alert(`Selected duplicates span multiple devices/media (${labels.join(', ')}). Please select files from one source at a time so the script runs safely on that machine.`);
            return;
        }
        openCleanupScriptModal(entries.map((e) => e.path));
    });

    document.getElementById('hashes-tab').addEventListener('shown.bs.tab', () => {
        syncAllSnapshotDropdowns();
        loadHashCoverage();
        startHashTaskPolling();
    });
    document.getElementById('hashes-tab').addEventListener('hidden.bs.tab', stopHashTaskPolling);
}
