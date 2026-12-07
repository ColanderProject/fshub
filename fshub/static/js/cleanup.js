// Cleanup & Diff tab: Largest files, Stale/Largest dirs, Snapshot Diff,
// and dry-run cleanup script generator.

const CleanupState = {
    selectedPaths: new Set(),
    page: 1,
    pageSize: 50,
    lastItems: [],
    mode: 'files', // 'files' or 'dirs'
};

function updateCleanupSelectionCount() {
    const btn = document.getElementById('cleanup-export-script-btn');
    if (btn) {
        btn.textContent = `Generate Cleanup Script (${CleanupState.selectedPaths.size})`;
        btn.disabled = CleanupState.selectedPaths.size === 0;
    }
}

async function runLargestQuery(page = 1) {
    const snapshot = document.getElementById('cleanup-snapshot-select').value;
    if (!snapshot) {
        alert('Please select an indexed snapshot first.');
        return;
    }
    CleanupState.page = page;
    CleanupState.mode = document.getElementById('cleanup-mode-select').value;
    const minSizeMb = Number(document.getElementById('cleanup-min-mb').value || 0);
    const localOnly = document.getElementById('cleanup-local-only').checked;
    const ext = document.getElementById('cleanup-ext').value.trim();
    const pathPrefix = document.getElementById('cleanup-path-prefix').value.trim();
    const staleDays = Number(document.getElementById('cleanup-stale-days').value || 0);
    const offset = (page - 1) * CleanupState.pageSize;

    const container = document.getElementById('cleanup-results-content');
    container.textContent = 'Querying...';

    if (CleanupState.mode === 'files') {
        const params = new URLSearchParams({
            snapshot,
            limit: CleanupState.pageSize,
            offset,
            min_size: Math.max(0, Math.floor(minSizeMb * 1024 * 1024)),
            local_only: String(localOnly),
        });
        if (ext) params.append('ext', ext);
        if (pathPrefix) params.append('path_prefix', pathPrefix);

        const { ok, data } = await apiJson(`/api/v1/analytics/largest_files?${params}`);
        if (!ok) {
            showError('cleanup-results-content', data.error || 'Query failed');
            return;
        }
        renderLargestFilesTable(data, snapshot);
    } else {
        const params = new URLSearchParams({
            snapshot,
            limit: CleanupState.pageSize,
            offset,
            local_only: String(localOnly),
        });
        if (pathPrefix) params.append('path_prefix', pathPrefix);
        if (staleDays > 0) {
            const cutoff = Math.floor(Date.now() / 1000) - staleDays * 86400;
            params.append('stale_before', String(cutoff));
        }

        const { ok, data } = await apiJson(`/api/v1/analytics/largest_dirs?${params}`);
        if (!ok) {
            showError('cleanup-results-content', data.error || 'Query failed');
            return;
        }
        renderLargestDirsTable(data, snapshot);
    }
}

function renderLargestFilesTable(data, snapshot) {
    const container = document.getElementById('cleanup-results-content');
    container.innerHTML = '';

    const summary = document.createElement('p');
    summary.className = 'small text-muted';
    summary.textContent = `Showing ${data.items.length} of ${Number(data.total || 0).toLocaleString()} matching files.`;
    container.appendChild(summary);

    if (!data.items.length) {
        container.appendChild(createTextCell('No files matched.'));
        document.getElementById('cleanup-pagination').innerHTML = '';
        return;
    }

    const table = document.createElement('table');
    table.className = 'table table-sm table-striped align-middle';
    table.innerHTML = `
        <thead>
            <tr>
                <th style="width:32px;"></th>
                <th>Size</th>
                <th>Name</th>
                <th>Full Path</th>
                <th>Modified</th>
                <th>Hash / Replicas</th>
            </tr>
        </thead>
    `;
    const tbody = document.createElement('tbody');
    data.items.forEach((item) => {
        const row = document.createElement('tr');
        const cbCell = document.createElement('td');
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.className = 'form-check-input';
        cb.checked = CleanupState.selectedPaths.has(item.full_path);
        cb.addEventListener('change', () => {
            if (cb.checked) CleanupState.selectedPaths.add(item.full_path);
            else CleanupState.selectedPaths.delete(item.full_path);
            updateCleanupSelectionCount();
        });
        cbCell.appendChild(cb);
        row.appendChild(cbCell);

        row.appendChild(createTextCell(item.size_formatted));
        const nameCell = createTextCell(item.name, 'filename-cell');
        nameCell.title = item.name;
        row.appendChild(nameCell);

        const pathCell = document.createElement('td');
        pathCell.className = 'path-cell';
        const link = document.createElement('a');
        link.href = '#';
        link.textContent = item.full_path;
        link.title = item.full_path;
        link.addEventListener('click', (e) => {
            e.preventDefault();
            openSnapshotInExplorer(snapshot, item.dir_path);
        });
        pathCell.appendChild(link);
        row.appendChild(pathCell);

        row.appendChild(createTextCell(formatTimestamp(item.modified)));

        const hcell = document.createElement('td');
        if (item.sha256) {
            const a = document.createElement('a');
            a.href = '#';
            a.className = 'hash-code';
            a.textContent = item.sha256.slice(0, 10) + '…';
            a.addEventListener('click', (e) => {
                e.preventDefault();
                openReplicasModal(item.sha256);
            });
            hcell.appendChild(a);
        } else {
            hcell.textContent = '—';
        }
        row.appendChild(hcell);
        tbody.appendChild(row);
    });
    table.appendChild(tbody);
    container.appendChild(table);

    const totalPages = Math.max(1, Math.ceil((data.total || 0) / CleanupState.pageSize));
    renderPaginationBar('cleanup-pagination', CleanupState.page, totalPages, (p) => runLargestQuery(p));
}

function renderLargestDirsTable(data, snapshot) {
    const container = document.getElementById('cleanup-results-content');
    container.innerHTML = '';

    const summary = document.createElement('p');
    summary.className = 'small text-muted';
    summary.textContent = `Showing ${data.items.length} of ${Number(data.total || 0).toLocaleString()} directories.`;
    container.appendChild(summary);

    const table = document.createElement('table');
    table.className = 'table table-sm table-striped align-middle';
    table.innerHTML = `
        <thead>
            <tr>
                <th style="width:32px;"></th>
                <th>Size</th>
                <th>Unique Local</th>
                <th>Files</th>
                <th>Latest Activity</th>
                <th>Directory Path</th>
            </tr>
        </thead>
    `;
    const tbody = document.createElement('tbody');
    data.items.forEach((item) => {
        const row = document.createElement('tr');
        const cbCell = document.createElement('td');
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.className = 'form-check-input';
        cb.checked = CleanupState.selectedPaths.has(item.path);
        cb.addEventListener('change', () => {
            if (cb.checked) CleanupState.selectedPaths.add(item.path);
            else CleanupState.selectedPaths.delete(item.path);
            updateCleanupSelectionCount();
        });
        cbCell.appendChild(cb);
        row.appendChild(cbCell);

        row.appendChild(createTextCell(item.size_formatted));
        row.appendChild(createTextCell(formatBytes(item.unique_local_size)));
        row.appendChild(createTextCell(Number(item.file_count || 0).toLocaleString()));
        row.appendChild(createTextCell(formatTimestamp(item.max_mtime)));

        const pcell = document.createElement('td');
        pcell.className = 'path-cell';
        const link = document.createElement('a');
        link.href = '#';
        link.textContent = item.path;
        link.title = item.path;
        link.addEventListener('click', (e) => {
            e.preventDefault();
            openSnapshotInExplorer(snapshot, item.path);
        });
        pcell.appendChild(link);
        row.appendChild(pcell);
        tbody.appendChild(row);
    });
    table.appendChild(tbody);
    container.appendChild(table);

    const totalPages = Math.max(1, Math.ceil((data.total || 0) / CleanupState.pageSize));
    renderPaginationBar('cleanup-pagination', CleanupState.page, totalPages, (p) => runLargestQuery(p));
}

async function runSnapshotDiff() {
    const base = document.getElementById('diff-base-select').value;
    const target = document.getElementById('diff-target-select').value;
    if (!base || !target) {
        alert('Please select both a base (older) and target (newer) indexed snapshot.');
        return;
    }
    const minDeltaMb = Number(document.getElementById('diff-min-mb').value || 0);
    const localOnly = document.getElementById('diff-local-only').checked;
    const pathPrefix = document.getElementById('diff-path-prefix').value.trim();

    const params = new URLSearchParams({
        base,
        target,
        min_delta: Math.max(0, Math.floor(minDeltaMb * 1024 * 1024)),
        local_only: String(localOnly),
        limit: '50',
    });
    if (pathPrefix) params.append('path_prefix', pathPrefix);

    const out = document.getElementById('diff-results-content');
    out.textContent = 'Comparing snapshots...';

    const { ok, data } = await apiJson(`/api/v1/analytics/diff?${params}`);
    if (!ok) {
        showError('diff-results-content', data.error || 'Diff failed');
        return;
    }

    out.innerHTML = '';
    const netSign = data.net_delta >= 0 ? '+' : '-';
    const summary = document.createElement('div');
    summary.className = 'alert alert-info py-2';
    summary.textContent =
        `Net change: ${netSign}${formatBytes(Math.abs(data.net_delta))} ` +
        `(${data.grown.length} grown dirs shown, ${data.shrunk.length} shrunk dirs shown)`;
    out.appendChild(summary);

    const buildTable = (title, items, badgeClass) => {
        const h = document.createElement('h6');
        h.className = 'mt-3';
        h.textContent = title;
        out.appendChild(h);
        if (!items.length) {
            const p = document.createElement('p');
            p.className = 'text-muted small';
            p.textContent = 'None above threshold.';
            out.appendChild(p);
            return;
        }
        const table = document.createElement('table');
        table.className = 'table table-sm table-striped';
        table.innerHTML = `
            <thead><tr>
                <th>Delta</th><th>Old</th><th>New</th><th>Files Δ</th><th>Latest Activity</th><th>Path</th>
            </tr></thead>
        `;
        const tbody = document.createElement('tbody');
        items.forEach((c) => {
            const row = document.createElement('tr');
            const dcell = document.createElement('td');
            const b = document.createElement('span');
            b.className = `badge ${badgeClass}`;
            b.textContent = c.delta_formatted;
            dcell.appendChild(b);
            row.appendChild(dcell);
            row.appendChild(createTextCell(c.old_size_formatted));
            row.appendChild(createTextCell(c.new_size_formatted));
            row.appendChild(createTextCell((c.delta_files >= 0 ? '+' : '') + c.delta_files));
            row.appendChild(createTextCell(formatTimestamp(c.max_mtime)));
            const pcell = document.createElement('td');
            pcell.className = 'path-cell';
            const a = document.createElement('a');
            a.href = '#';
            a.textContent = c.path;
            a.title = c.path;
            a.addEventListener('click', (e) => {
                e.preventDefault();
                openSnapshotInExplorer(c.status === 'removed' ? base : target, c.path);
            });
            pcell.appendChild(a);
            row.appendChild(pcell);
            tbody.appendChild(row);
        });
        table.appendChild(tbody);
        out.appendChild(table);
    };

    buildTable('Biggest Growth', data.grown, 'text-bg-danger');
    buildTable('Biggest Shrinkage', data.shrunk, 'text-bg-success');
}

function initCleanupTab() {
    document.getElementById('cleanup-snapshot-select').addEventListener('change', () => {
        CleanupState.selectedPaths.clear();
        updateCleanupSelectionCount();
        document.getElementById('cleanup-results-content').innerHTML = '';
        document.getElementById('cleanup-pagination').innerHTML = '';
    });
    document.getElementById('cleanup-run-btn').addEventListener('click', () => runLargestQuery(1));
    document.getElementById('cleanup-clear-sel-btn').addEventListener('click', () => {
        CleanupState.selectedPaths.clear();
        updateCleanupSelectionCount();
        document.querySelectorAll('#cleanup-results-content input[type="checkbox"]').forEach((cb) => { cb.checked = false; });
    });
    document.getElementById('cleanup-export-script-btn').addEventListener('click', () => {
        openCleanupScriptModal(Array.from(CleanupState.selectedPaths));
    });
    document.getElementById('diff-run-btn').addEventListener('click', runSnapshotDiff);
    document.getElementById('cleanup-tab').addEventListener('shown.bs.tab', () => {
        syncAllSnapshotDropdowns();
    });
}
