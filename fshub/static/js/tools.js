// Search, Groups (device-scoped with glob rules), Devices & Media,
// Backup (with dedup & history), and Device Retirement Audit tabs.

const DevicesState = {
    onboardingShown: false,
    currentDeviceInfo: null,
};

const BackupState = {
    previewData: null,
    previewRequest: null, // JSON of the exact request the visible preview describes
    previewPage: 1,
    previewPerPage: 50,
    taskId: null,
    interval: null,
    type: null,
};

const GroupModalState = {
    data: null,
    page: 1,
    perPage: 10,
};

// ---------------- Devices & Media ----------------

function refreshDeviceStatus(data) {
    const el = document.getElementById('device-status');
    if (!el) return;
    if (!data) {
        el.textContent = '';
        return;
    }
    el.textContent = data.current_device_known
        ? (data.current_device_info?.device_name || '')
        : 'Unregistered device';
}

async function loadDevices() {
    const { ok, data } = await apiJson('/api/v1/devices');
    if (!ok) return;
    FSHUB.allDevices = data.devices || [];
    DevicesState.currentDeviceInfo = data.current_device_info || null;

    const tbody = document.getElementById('devices-tbody');
    tbody.innerHTML = '';

    FSHUB.allDevices.forEach((device) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(device.device_name || ''));
        row.appendChild(createTextCell(device.device_type || ''));
        row.appendChild(createTextCell(`${device.os_name || ''} ${device.os_release || ''}`.trim()));
        row.appendChild(createTextCell(device.host_name || ''));
        row.appendChild(createTextCell(device.device_model || ''));
        row.appendChild(createTextCell(formatBytes(device.storage_space)));
        tbody.appendChild(row);
    });

    // Populate search device filter dropdown
    const searchDevSel = document.getElementById('search-device-select');
    if (searchDevSel) {
        const prev = searchDevSel.value;
        searchDevSel.innerHTML = '<option value="">All devices</option>';
        FSHUB.allDevices.forEach((d) => {
            const opt = document.createElement('option');
            opt.value = d.thumbprint || d.device_id || d.host_name;
            opt.textContent = `${d.device_name} (${d.host_name})`;
            searchDevSel.appendChild(opt);
        });
        if (prev) searchDevSel.value = prev;
    }

    const currentDeviceDiv = document.getElementById('current-device-info');
    currentDeviceDiv.textContent = '';
    refreshDeviceStatus(data);

    if (data.current_device_info) {
        const info = data.current_device_info;
        const fields = [
            ['Name', info.device_name],
            ['Type', info.device_type],
            ['Model', info.device_model],
            ['OS', `${info.os_name || ''} ${info.os_release || ''}`.trim()],
            ['Host', info.host_name],
            ['Device ID', info.thumbprint],
            ['IP', info.ip_addr],
            ['Storage', formatBytes(info.storage_space)],
            ['Known', data.current_device_known ? 'Yes' : 'No'],
        ];
        fields.forEach(([label, value]) => {
            const p = document.createElement('p');
            p.className = 'mb-1 small';
            const strong = document.createElement('strong');
            strong.textContent = `${label}: `;
            p.appendChild(strong);
            p.appendChild(document.createTextNode(value == null ? '' : String(value)));
            currentDeviceDiv.appendChild(p);
        });

        if (!data.current_device_known) {
            const warning = document.createElement('p');
            warning.className = 'text-warning mt-2';
            warning.textContent = 'This device is not in the known devices list. Please register it below.';
            currentDeviceDiv.appendChild(warning);
            showAddDeviceForm(info);
            if (!DevicesState.onboardingShown) {
                DevicesState.onboardingShown = true;
                activateTab('devices-tab');
            }
        }
    }

    await loadMediaList();
}

function showAddDeviceForm(info) {
    document.getElementById('device-name').value = info.device_name || '';
    document.getElementById('device-model').value = info.device_model || '';
    document.getElementById('os-name').value = info.os_name || '';
    document.getElementById('os-version').value = info.os_version || '';
    document.getElementById('host-name').value = info.host_name || '';
    document.getElementById('device-ip').value = info.ip_addr || '';
    document.getElementById('device-storage').value = info.storage_space || 0;
    document.getElementById('device-storage-human').textContent = formatBytes(info.storage_space);
    document.getElementById('add-device-section').style.display = 'block';
}

async function submitAddDevice(event) {
    event.preventDefault();
    const info = DevicesState.currentDeviceInfo;
    if (!info) return;

    const payload = {
        ...info,
        device_name: document.getElementById('device-name').value,
        device_type: document.getElementById('device-type').value,
        device_model: document.getElementById('device-model').value,
        host_name: document.getElementById('host-name').value,
        ip_addr: document.getElementById('device-ip').value,
        storage_space: parseInt(document.getElementById('device-storage').value, 10) || 0,
    };
    const { ok, data } = await apiJson('/api/v1/devices', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    if (ok && data.success) {
        document.getElementById('add-device-section').style.display = 'none';
        await loadDevices();
    } else {
        alert('Failed to add device: ' + (data.error || 'Unknown error'));
    }
}

async function loadMediaList() {
    const { ok, data } = await apiJson('/api/v1/media/detected');
    if (!ok) return;
    const media = data.registered || [];
    const detected = data.detected || [];

    const detBody = document.getElementById('detected-media-tbody');
    if (detBody) {
        detBody.innerHTML = '';
        const interesting = detected.filter((v) => !v.is_system_root);
        if (!interesting.length) {
            const row = document.createElement('tr');
            const cell = createTextCell('No external/non-system mounted volumes detected.', 'text-muted');
            cell.colSpan = 5;
            row.appendChild(cell);
            detBody.appendChild(row);
        } else {
            interesting.forEach((v) => {
                const row = document.createElement('tr');
                const mcell = createTextCell(v.mount_path || '', 'path-cell');
                mcell.title = v.mount_path || '';
                row.appendChild(mcell);
                row.appendChild(createTextCell(`${v.label || ''} (${v.fs_type || '?'})`));
                row.appendChild(createTextCell(v.size_bytes ? formatBytes(v.size_bytes) : '—'));
                const fpCell = createTextCell(v.volume_fingerprint || v.partuuid || v.fs_uuid || '—', 'small');
                fpCell.title = `PARTUUID: ${v.partuuid || '-'} | FSUUID: ${v.fs_uuid || '-'}`;
                row.appendChild(fpCell);

                const stCell = document.createElement('td');
                if (v.registered_media_id) {
                    const badge = document.createElement('span');
                    badge.className = v.warning ? 'badge text-bg-warning' : 'badge text-bg-success';
                    badge.textContent = `${v.registered_name} (${v.match_method})`;
                    if (v.warning) badge.title = v.warning;
                    stCell.appendChild(badge);
                } else {
                    const btn = document.createElement('button');
                    btn.className = 'btn btn-sm btn-outline-primary';
                    btn.type = 'button';
                    btn.textContent = 'Use';
                    btn.addEventListener('click', () => {
                        document.getElementById('media-name').value = v.label || 'External-Disk';
                        document.getElementById('media-mount-path').value = v.mount_path || '';
                        document.getElementById('media-type').value = 'External HDD';
                        document.getElementById('media-name').focus();
                    });
                    stCell.appendChild(btn);
                }
                row.appendChild(stCell);
                detBody.appendChild(row);
            });
        }
    }

    const tbody = document.getElementById('media-tbody');
    if (tbody) {
        tbody.innerHTML = '';
        if (!media.length) {
            const row = document.createElement('tr');
            const cell = createTextCell('No external/storage media registered yet.', 'text-muted');
            cell.colSpan = 5;
            row.appendChild(cell);
            tbody.appendChild(row);
        } else {
            media.forEach((m) => {
                const row = document.createElement('tr');
                row.appendChild(createTextCell(m.name || ''));
                row.appendChild(createTextCell(m.media_type || 'Disk'));

                const onlineCell = document.createElement('td');
                if (m.online) {
                    const badge = document.createElement('span');
                    badge.className = 'badge text-bg-success me-1';
                    badge.textContent = 'Online';
                    onlineCell.appendChild(badge);
                    const mp = document.createElement('span');
                    mp.className = 'small';
                    mp.textContent = m.mount_path || '';
                    onlineCell.appendChild(mp);
                } else {
                    const badge = document.createElement('span');
                    badge.className = 'badge text-bg-secondary';
                    badge.textContent = 'Offline';
                    onlineCell.appendChild(badge);
                }
                row.appendChild(onlineCell);

                const idCell = createTextCell(m.volume_fingerprint || m.media_id || '—', 'small');
                idCell.title = `media_id: ${m.media_id || ''} | PARTUUID: ${m.partuuid || '-'} | FSUUID: ${m.fs_uuid || '-'}`;
                row.appendChild(idCell);

                row.appendChild(createTextCell(m.size_bytes || m.size ? formatBytes(m.size_bytes || m.size) : '—'));
                tbody.appendChild(row);
            });
        }
    }

    // Media without a volume fingerprint or anchor (e.g. registered by older
    // versions) can be bound to a disk while keeping their id.
    const bindSel = document.getElementById('media-bind-existing');
    if (bindSel) {
        const prev = bindSel.value;
        bindSel.innerHTML = '<option value="">Register as a new medium</option>';
        media.filter((m) => m.media_id && !m.volume_fingerprint && !m.has_marker).forEach((m) => {
            const opt = document.createElement('option');
            opt.value = m.media_id;
            opt.dataset.mediaName = m.name || '';
            opt.textContent = `Bind to existing unbound medium: ${m.name || m.media_id}`;
            bindSel.appendChild(opt);
        });
        if (prev) bindSel.value = prev;
    }

    const scanMediaSel = document.getElementById('scan-media-select');
    if (scanMediaSel) {
        const prev = scanMediaSel.value;
        scanMediaSel.innerHTML = '<option value="">(Internal / default storage)</option>';
        media.forEach((m) => {
            const opt = document.createElement('option');
            opt.value = m.media_id || m.name;
            opt.dataset.mediaName = m.name;
            opt.dataset.mountPath = m.mount_path || '';
            opt.textContent = `${m.name} (${m.online ? `Online: ${m.mount_path}` : 'Offline'})`;
            scanMediaSel.appendChild(opt);
        });
        if (prev) scanMediaSel.value = prev;
    }

    const backupMediaSel = document.getElementById('backup-target-media-select');
    if (backupMediaSel) {
        const prev = backupMediaSel.value;
        backupMediaSel.innerHTML = '<option value="">(Use local path below)</option>';
        media.forEach((m) => {
            const opt = document.createElement('option');
            opt.value = m.media_id;
            opt.dataset.mediaName = m.name;
            opt.textContent = `${m.name} (${m.online ? `Online: ${m.mount_path}` : 'Offline'})`;
            opt.disabled = !m.online;
            backupMediaSel.appendChild(opt);
        });
        if (prev) backupMediaSel.value = prev;
    }
}

async function addStorageMedia(event) {
    event.preventDefault();
    const name = document.getElementById('media-name').value.trim();
    const mountPath = (document.getElementById('media-mount-path')?.value || '').trim();
    const mediaType = document.getElementById('media-type').value;
    const sizeGb = Number(document.getElementById('media-size-gb').value || 0);
    const writeMarker = document.getElementById('media-write-marker')?.checked ?? true;
    if (!name) {
        alert('Media name is required');
        return;
    }

    const payload = {
        name,
        mount_path: mountPath,
        media_type: mediaType,
        portable: mediaType !== 'Internal Disk',
        write_marker: writeMarker,
        size_bytes: sizeGb > 0 ? Math.round(sizeGb * 1024 * 1024 * 1024) : 0,
    };

    const bindSel = document.getElementById('media-bind-existing');
    const bindId = bindSel ? bindSel.value : '';
    if (bindId) {
        payload.media_id = bindId;
    } else if (mountPath && bindSel && bindSel.options.length > 1) {
        const proceed = confirm(
            'Some media registered earlier have no volume binding yet. If this disk is one of them, '
            + 'choose it under "Bind to existing" instead; registering it as new makes its old and '
            + 'new scans count as two separate locations.\n\nRegister as a new medium anyway?',
        );
        if (!proceed) return;
    }

    const { ok, data } = await apiJson('/api/v1/media/register', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    if (!ok) {
        alert('Failed to register media: ' + (data.error || 'Unknown error'));
        return;
    }
    if (data.marker_error) {
        alert(`Media registered (${data.media.media_id}), but anchor file could not be written: ${data.marker_error}`);
    }
    document.getElementById('media-name').value = '';
    if (document.getElementById('media-mount-path')) document.getElementById('media-mount-path').value = '';
    document.getElementById('media-size-gb').value = '';
    if (bindSel) bindSel.value = '';
    await loadMediaList();
}

// ---------------- Cross-device Search ----------------

async function performSearch() {
    const query = document.getElementById('search-query').value.trim();
    const ext = document.getElementById('search-ext').value.trim();
    const hash = document.getElementById('search-hash').value.trim();
    const minMb = document.getElementById('search-min-mb').value;
    const deviceId = document.getElementById('search-device-select').value;
    const searchAll = document.getElementById('search-all-snapshots').checked;
    const activeOnly = document.getElementById('search-active-only').checked;
    const localOnly = document.getElementById('search-local-only').checked;

    const payload = {
        query,
        ext,
        hash,
        local_only: localOnly,
        active_only: activeOnly,
        snapshots: (!searchAll && FSHUB.currentSnapshot && !FSHUB.currentSnapshot.startsWith('live:'))
            ? [FSHUB.currentSnapshot]
            : [],
        device_ids: deviceId ? [deviceId] : [],
        limit: 200,
    };
    if (minMb !== '' && Number(minMb) > 0) {
        payload.min_size = Math.floor(Number(minMb) * 1024 * 1024);
    }

    const { ok, data } = await apiJson('/api/v1/search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });

    if (!ok || data.error) {
        showError('search-results-content', data.error || 'Search failed');
        return;
    }

    const resultsDiv = document.getElementById('search-results-content');
    resultsDiv.innerHTML = '';

    const items = data.results || [];
    if (!items.length) {
        resultsDiv.innerHTML = '<p class="text-muted">No matching files found.</p>';
        return;
    }

    const info = document.createElement('p');
    info.className = 'small text-muted';
    info.textContent = `Showing ${items.length} result(s)${data.truncated ? ' (truncated to limit)' : ''}.`;
    resultsDiv.appendChild(info);

    const table = document.createElement('table');
    table.className = 'table table-sm table-striped align-middle';
    table.innerHTML = `
        <thead>
            <tr>
                <th>Device</th>
                <th>Name</th>
                <th>Path</th>
                <th>Size</th>
                <th>Modified</th>
                <th>Replicas</th>
            </tr>
        </thead>
    `;
    const tbody = document.createElement('tbody');
    items.forEach((r) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(r.media_name ? `${r.device_name}/${r.media_name}` : (r.device_name || '')));

        const nameCell = createTextCell(r.name, 'filename-cell');
        nameCell.title = r.name;
        nameCell.addEventListener('click', () => showTextPopup('Full Filename', r.name));
        row.appendChild(nameCell);

        const pathCell = document.createElement('td');
        pathCell.className = 'path-cell';
        const link = document.createElement('a');
        link.href = '#';
        link.textContent = r.path;
        link.title = r.full_path;
        link.addEventListener('click', (e) => {
            e.preventDefault();
            openSnapshotInExplorer(r.snapshot, r.path);
        });
        pathCell.appendChild(link);
        row.appendChild(pathCell);

        row.appendChild(createTextCell(r.size_formatted || formatBytes(r.size)));
        const mtime = r.modified ?? (Array.isArray(r.timestamps) ? r.timestamps[1] : null);
        row.appendChild(createTextCell(formatTimestamp(mtime)));

        const repCell = document.createElement('td');
        if (r.sha256) {
            const btn = document.createElement('button');
            btn.className = `btn btn-sm ${r.replica_devices <= 1 ? 'btn-outline-warning' : 'btn-outline-success'}`;
            btn.textContent = `${r.replica_devices ?? '?'} loc`;
            btn.addEventListener('click', () => openReplicasModal(r.sha256));
            repCell.appendChild(btn);
        } else {
            repCell.textContent = 'unhashed';
        }
        row.appendChild(repCell);
        tbody.appendChild(row);
    });
    table.appendChild(tbody);
    resultsDiv.appendChild(table);
}

// ---------------- Device-scoped Groups & Rules ----------------

const TAB_GROUP_SELECTS = {
    explorer: ['filter-select', 'filter-out-select'],
    backup: ['backup-filter-in-select', 'backup-filter-out-select'],
    retire: ['retire-filter-in-select', 'retire-filter-out-select'],
};

const _tabGroupSeq = { explorer: 0, backup: 0, retire: 0 };

function _fillGroupSelects(selectIds, groups, preserveSelection = true) {
    selectIds.forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        const selected = preserveSelection
            ? new Set(Array.from(el.selectedOptions).map((o) => o.value))
            : new Set();
        el.innerHTML = '';
        groups.forEach((g) => {
            const opt = document.createElement('option');
            opt.value = g.name;
            opt.textContent = `${g.name} (${g.total_count})`;
            opt.selected = selected.has(g.name);
            el.appendChild(opt);
        });
    });
}

async function loadGroupsForTab(tabName, snapshot, { preserveSelection = true } = {}) {
    const selectIds = TAB_GROUP_SELECTS[tabName] || [];
    const seq = (_tabGroupSeq[tabName] = (_tabGroupSeq[tabName] || 0) + 1);

    if (!snapshot || snapshot.startsWith('live:')) {
        _fillGroupSelects(selectIds, [], false);
        if (tabName === 'explorer') {
            FSHUB.allGroups = [];
            renderGroupsList();
        }
        return;
    }

    const { ok, data } = await apiJson(`/api/v1/groups/${encodeURIComponent(snapshot)}`);
    if (!ok || seq !== _tabGroupSeq[tabName]) return;

    const groups = data.groups || [];
    _fillGroupSelects(selectIds, groups, preserveSelection);
    if (tabName === 'explorer') {
        FSHUB.allGroups = groups;
        renderGroupsList();
    }
}

async function loadGroups(snapshot) {
    await loadGroupsForTab('explorer', snapshot);
}

function renderGroupsList() {
    const container = document.getElementById('groups-list-content');
    if (!container) return;
    container.innerHTML = '';
    if (!FSHUB.allGroups.length) {
        container.innerHTML = '<p class="text-muted">No groups defined for this device yet.</p>';
        return;
    }

    const ul = document.createElement('ul');
    ul.className = 'list-group';
    FSHUB.allGroups.forEach((group) => {
        const li = document.createElement('li');
        li.className = 'list-group-item d-flex justify-content-between align-items-center';

        const info = document.createElement('div');
        const name = document.createElement('strong');
        name.textContent = group.name;
        const counts = document.createElement('small');
        counts.className = 'text-muted d-block';
        counts.textContent = `Files: ${group.file_count} | Dirs: ${group.dir_count} | Globs: ${group.glob_count || 0}`;
        info.appendChild(name);
        info.appendChild(counts);

        const actions = document.createElement('div');
        [
            ['View Rules', 'btn-outline-primary me-1', () => viewGroup(FSHUB.currentSnapshot, group.name)],
            ['Quick Action', 'btn-outline-secondary me-1', () => addGroupAsDefault(group.name)],
            ['Delete', 'btn-outline-danger', () => deleteGroup(FSHUB.currentSnapshot, group.name)],
        ].forEach(([label, cls, fn]) => {
            const btn = document.createElement('button');
            btn.className = `btn btn-sm ${cls}`;
            btn.textContent = label;
            btn.addEventListener('click', fn);
            actions.appendChild(btn);
        });
        li.appendChild(info);
        li.appendChild(actions);
        ul.appendChild(li);
    });
    container.appendChild(ul);
}

async function addItemToGroup(itemPath, itemType, groupName) {
    if (!FSHUB.currentSnapshot || FSHUB.currentSnapshot.startsWith('live:')) {
        alert('Please select an indexed snapshot first.');
        return;
    }
    const endpoint = itemType === 'f'
        ? `/api/v1/group/${encodeURIComponent(FSHUB.currentSnapshot)}/add_file`
        : `/api/v1/group/${encodeURIComponent(FSHUB.currentSnapshot)}/add_dir`;
    const { ok, data } = await apiJson(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: itemPath, group_name: groupName }),
    });
    if (!ok) {
        alert('Failed to add to group: ' + (data.error || 'Unknown error'));
        return;
    }
    await loadGroups(FSHUB.currentSnapshot);
}

async function addGroupRuleFromForm() {
    if (!FSHUB.currentSnapshot || FSHUB.currentSnapshot.startsWith('live:')) {
        alert('Please select an indexed snapshot first.');
        return;
    }
    const groupName = document.getElementById('rule-group-name').value.trim();
    const ruleType = document.getElementById('rule-type-select').value;
    const pattern = document.getElementById('rule-pattern-input').value.trim();
    if (!groupName || !pattern) {
        alert('Group name and pattern/path are required.');
        return;
    }
    const { ok, data } = await apiJson(
        `/api/v1/group/${encodeURIComponent(FSHUB.currentSnapshot)}/add_rule`,
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ group_name: groupName, rule_type: ruleType, pattern }),
        }
    );
    if (!ok) {
        alert('Failed to add rule: ' + (data.error || 'Unknown error'));
        return;
    }
    document.getElementById('rule-pattern-input').value = '';
    await loadGroups(FSHUB.currentSnapshot);
}

async function deleteGroup(snapshot, groupName) {
    if (!confirm(`Delete group "${groupName}" and all of its rules for this device?`)) return;
    const { ok, data } = await apiJson(`/api/v1/group/${encodeURIComponent(snapshot)}/delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ group_name: groupName }),
    });
    if (!ok) {
        alert('Failed to delete group: ' + (data.error || 'Unknown error'));
        return;
    }
    await loadGroups(snapshot);
}

function addGroupAsDefault(groupName) {
    if (!FSHUB.defaultGroups.includes(groupName)) {
        FSHUB.defaultGroups.push(groupName);
        renderDefaultGroups();
        renderDirectoryTable();
        renderFileTable();
    }
}

function renderDefaultGroups() {
    const container = document.getElementById('default-groups-content');
    if (!container) return;
    container.innerHTML = '';
    if (!FSHUB.defaultGroups.length) {
        container.innerHTML = '<p class="text-muted small">No quick-action groups configured.</p>';
        return;
    }
    FSHUB.defaultGroups.forEach((g) => {
        const badge = document.createElement('span');
        badge.className = 'badge text-bg-secondary me-2 mb-1 p-2';
        badge.textContent = g + ' ';
        const rm = document.createElement('button');
        rm.type = 'button';
        rm.className = 'btn-close btn-close-white ms-1';
        rm.style.fontSize = '0.6rem';
        rm.addEventListener('click', () => {
            FSHUB.defaultGroups = FSHUB.defaultGroups.filter((x) => x !== g);
            renderDefaultGroups();
            renderDirectoryTable();
            renderFileTable();
        });
        badge.appendChild(rm);
        container.appendChild(badge);
    });
}

async function viewGroup(snapshot, groupName) {
    const { ok, data } = await apiJson(
        `/api/v1/group/${encodeURIComponent(snapshot)}/files?group_name=${encodeURIComponent(groupName)}`
    );
    if (!ok) {
        alert('Error loading group: ' + (data.error || 'Unknown error'));
        return;
    }
    GroupModalState.data = { name: groupName, snapshot, rules: data.rules || [] };
    GroupModalState.page = 1;
    document.getElementById('group-modal-title').textContent = `Group: ${groupName}`;
    renderGroupModalRows();
    bootstrap.Modal.getOrCreateInstance(document.getElementById('group-modal')).show();
}

function renderGroupModalRows() {
    const state = GroupModalState.data;
    if (!state) return;
    const filter = (document.getElementById('group-modal-filter').value || '').toLowerCase();
    const items = state.rules.filter((r) => r.pattern.toLowerCase().includes(filter));
    const totalPages = Math.max(1, Math.ceil(items.length / GroupModalState.perPage));
    if (GroupModalState.page > totalPages) GroupModalState.page = totalPages;
    const start = (GroupModalState.page - 1) * GroupModalState.perPage;
    const slice = items.slice(start, start + GroupModalState.perPage);

    const tbody = document.getElementById('group-modal-tbody');
    tbody.innerHTML = '';
    if (!slice.length) {
        const row = document.createElement('tr');
        const cell = createTextCell('No rules match.', 'text-muted text-center');
        cell.colSpan = 3;
        row.appendChild(cell);
        tbody.appendChild(row);
    } else {
        slice.forEach((rule) => {
            const row = document.createElement('tr');
            row.appendChild(createTextCell(rule.rule_type));
            row.appendChild(createTextCell(rule.pattern, 'text-break'));
            const act = document.createElement('td');
            const btn = document.createElement('button');
            btn.className = 'btn btn-sm btn-outline-danger';
            btn.textContent = 'Remove';
            btn.addEventListener('click', async () => {
                await apiJson(`/api/v1/group/${encodeURIComponent(state.snapshot)}/remove_rule`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        group_name: state.name,
                        rule_type: rule.rule_type,
                        pattern: rule.pattern,
                    }),
                });
                await loadGroups(state.snapshot);
                await viewGroup(state.snapshot, state.name);
            });
            act.appendChild(btn);
            row.appendChild(act);
            tbody.appendChild(row);
        });
    }
    renderPaginationBar('group-modal-pagination', GroupModalState.page, totalPages, (p) => {
        GroupModalState.page = p;
        renderGroupModalRows();
    });
}

// ---------------- Retirement & Replica Risk Audit ----------------

async function runRetirementAudit() {
    const snapshot = document.getElementById('retire-snapshot-select').value;
    if (!snapshot) {
        alert('Please select an indexed snapshot to audit.');
        return;
    }
    const filterIn = Array.from(document.getElementById('retire-filter-in-select').selectedOptions).map((o) => o.value);
    const filterOut = Array.from(document.getElementById('retire-filter-out-select').selectedOptions).map((o) => o.value);

    const out = document.getElementById('retire-results-content');
    out.textContent = 'Auditing cross-device replicas...';

    const { ok, data } = await apiJson('/api/v1/retire/analyze', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            snapshot_filename: snapshot,
            filter_in: filterIn,
            filter_out: filterOut,
            local_only: true,
            limit: 200,
        }),
    });
    if (!ok) {
        showError('retire-results-content', data.error || 'Audit failed');
        return;
    }

    const s = data.summary;
    out.innerHTML = `
        <div class="row g-2 mb-3">
            <div class="col-md-3"><div class="stat-card">
                <div class="stat-label">Total Selected</div>
                <div class="stat-value">${s.total_files.toLocaleString()}</div>
                <div class="small text-muted">${s.total_size_formatted}</div>
            </div></div>
            <div class="col-md-3"><div class="stat-card border-danger">
                <div class="stat-label text-danger">Unique (MUST BACKUP)</div>
                <div class="stat-value text-danger">${s.unique_files.toLocaleString()}</div>
                <div class="small text-muted">${s.unique_size_formatted}</div>
            </div></div>
            <div class="col-md-3"><div class="stat-card border-warning">
                <div class="stat-label text-warning">Unhashed (Needs Hash)</div>
                <div class="stat-value text-warning">${s.unhashed_files.toLocaleString()}</div>
                <div class="small text-muted">${s.unhashed_size_formatted}</div>
            </div></div>
            <div class="col-md-3"><div class="stat-card border-success">
                <div class="stat-label text-success">Safe Redundant (Can Skip)</div>
                <div class="stat-value text-success">${s.redundant_files.toLocaleString()}</div>
                <div class="small text-muted">${s.redundant_size_formatted}</div>
            </div></div>
        </div>
    `;

    const actionBar = document.createElement('div');
    actionBar.className = 'mb-3 d-flex gap-2';
    const goBackupBtn = document.createElement('button');
    goBackupBtn.className = 'btn btn-sm btn-primary';
    goBackupBtn.textContent = 'Backup Only Missing Files (Open Backup Tab)';
    goBackupBtn.addEventListener('click', async () => {
        document.getElementById('backup-snapshot-select').value = snapshot;
        document.getElementById('backup-skip-replicas').checked = true;
        activateTab('backup-tab');
        await loadGroupsForTab('backup', snapshot, { preserveSelection: false });
        const inSet = new Set(filterIn);
        const outSet = new Set(filterOut);
        Array.from(document.getElementById('backup-filter-in-select').options).forEach((o) => {
            o.selected = inSet.has(o.value);
        });
        Array.from(document.getElementById('backup-filter-out-select').options).forEach((o) => {
            o.selected = outSet.has(o.value);
        });
    });
    actionBar.appendChild(goBackupBtn);
    out.appendChild(actionBar);

    const renderSection = (title, items, showCopies) => {
        const h = document.createElement('h6');
        h.className = 'mt-3';
        h.textContent = `${title} (top ${items.length})`;
        out.appendChild(h);
        if (!items.length) {
            const p = document.createElement('p');
            p.className = 'small text-muted';
            p.textContent = 'None.';
            out.appendChild(p);
            return;
        }
        const table = document.createElement('table');
        table.className = 'table table-sm table-striped';
        table.innerHTML = `<thead><tr><th>Size</th><th>Path</th><th>Modified</th>${showCopies ? '<th>Other Copies</th>' : ''}</tr></thead>`;
        const tbody = document.createElement('tbody');
        items.forEach((item) => {
            const row = document.createElement('tr');
            row.appendChild(createTextCell(item.size_formatted));
            const pcell = createTextCell(item.full_path, 'path-cell');
            pcell.title = item.full_path;
            row.appendChild(pcell);
            row.appendChild(createTextCell(formatTimestamp(item.modified)));
            if (showCopies) {
                const desc = (item.other_copies || []).map((c) =>
                    c.kind === 'backup' ? `[Backup:${c.target_name}] ${c.path}` : `[${c.device_name}] ${c.path}`
                ).join('; ');
                const ccell = createTextCell(desc, 'path-cell');
                ccell.title = desc;
                row.appendChild(ccell);
            }
            tbody.appendChild(row);
        });
        table.appendChild(tbody);
        out.appendChild(table);
    };

    renderSection('Unique Files (Only on this device)', data.unique || [], false);
    renderSection('Unhashed Files', data.unhashed || [], false);
    renderSection('Redundant Files (Safely exists elsewhere)', data.redundant || [], true);
}

// ---------------- Backup & History ----------------

function _backupPayload(backupTypeParam, dryRun) {
    const snapshot = document.getElementById('backup-snapshot-select').value || FSHUB.currentSnapshot;
    const targetMediaSel = document.getElementById('backup-target-media-select');
    const targetMediaId = (backupTypeParam === 'folder' && targetMediaSel) ? targetMediaSel.value : '';
    const folderInput = document.getElementById('backup-folder-path').value.trim();
    const targetPath = backupTypeParam === 'zip'
        ? document.getElementById('backup-zip-path').value.trim()
        : (targetMediaId ? '' : folderInput);
    const filterIn = Array.from(document.getElementById('backup-filter-in-select').selectedOptions).map((o) => o.value);
    const filterOut = Array.from(document.getElementById('backup-filter-out-select').selectedOptions).map((o) => o.value);
    const parsedCompress = parseInt(document.getElementById('backup-zip-compress').value, 10);
    const parsedMaxMb = parseInt(document.getElementById('max-zip-size').value, 10);
    const mode = (backupTypeParam === 'folder' && document.getElementById('backup-folder-mode'))
        ? document.getElementById('backup-folder-mode').value
        : 'copy';
    const explicitRaw = (backupTypeParam === 'folder' && document.getElementById('backup-explicit-paths'))
        ? document.getElementById('backup-explicit-paths').value.trim()
        : '';
    const explicitPaths = explicitRaw
        ? explicitRaw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)
        : null;

    const payload = {
        snapshot_filename: snapshot,
        target_path: targetPath,
        filter_in: filterIn,
        filter_out: filterOut,
        compress_level: Number.isNaN(parsedCompress) ? 6 : parsedCompress,
        max_file_size: (Number.isNaN(parsedMaxMb) ? 100 : parsedMaxMb) * 1024 * 1024,
        backup_name: document.getElementById('backup-name').value.trim() || 'backup',
        backup_target_name: document.getElementById('backup-target-name').value.trim() || '',
        skip_existing_replicas: document.getElementById('backup-skip-replicas').checked,
        mode,
        dry_run: dryRun,
    };
    if (targetMediaId) {
        payload.target_media_id = targetMediaId;
        payload.target_subpath = folderInput;
    }
    if (explicitPaths && explicitPaths.length) {
        payload.paths = explicitPaths;
    }
    return payload;
}

async function performBackupDryRun(backupTypeParam) {
    BackupState.type = backupTypeParam;
    const payload = _backupPayload(backupTypeParam, true);
    const hasSource = Boolean(payload.snapshot_filename || (payload.paths && payload.paths.length));
    const hasTarget = Boolean(payload.target_path || payload.target_media_id);
    if (!hasSource || !hasTarget) {
        alert('Please select a source (snapshot or explicit paths) and specify a target path or portable media.');
        return;
    }

    const { ok, data } = await apiJson(`/api/v1/backup/${backupTypeParam}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    if (!ok) {
        alert('Preview failed: ' + (data.error || 'Unknown error'));
        return;
    }
    BackupState.previewData = data.files_to_backup || [];
    BackupState.previewRequest = JSON.stringify({ ...payload, dry_run: false });
    BackupState.previewPage = 1;
    const modeLabel = payload.mode === 'move' ? 'MOVED (source deleted after verified write)' : 'copied';
    document.getElementById('backup-preview-summary').textContent =
        `${data.files_found} file(s)` +
        (data.total_bytes ? ` (${formatBytes(data.total_bytes)})` : '') +
        ` will be ${modeLabel}` +
        (data.target_path ? ` → ${data.target_path}` : '') +
        (data.skipped_duplicates ? ` (${data.skipped_duplicates} already replicated elsewhere — skipped)` : '');
    document.getElementById('backup-preview').style.display = 'block';
    renderBackupPreviewTable();
}

function renderBackupPreviewTable() {
    if (!BackupState.previewData) return;
    const filterText = (document.getElementById('preview-filter').value || '').toLowerCase();
    const sortOpt = document.getElementById('preview-sort').value;

    let items = BackupState.previewData.filter((f) =>
        f.name.toLowerCase().includes(filterText) || f.full_path.toLowerCase().includes(filterText)
    );
    if (sortOpt === 'name') items.sort((a, b) => a.name.localeCompare(b.name));
    else items.sort((a, b) => (b.size || 0) - (a.size || 0));

    const totalPages = Math.max(1, Math.ceil(items.length / BackupState.previewPerPage));
    if (BackupState.previewPage > totalPages) BackupState.previewPage = totalPages;
    const start = (BackupState.previewPage - 1) * BackupState.previewPerPage;
    const slice = items.slice(start, start + BackupState.previewPerPage);

    const tbody = document.getElementById('preview-tbody');
    tbody.innerHTML = '';
    slice.forEach((f) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(f.name));
        row.appendChild(createTextCell(f.full_path, 'path-cell'));
        row.appendChild(createTextCell(formatBytes(f.size || 0)));
        tbody.appendChild(row);
    });
    renderPaginationBar('preview-pagination', BackupState.previewPage, totalPages, (p) => {
        BackupState.previewPage = p;
        renderBackupPreviewTable();
    });
}

async function confirmAndStartBackup() {
    const payload = _backupPayload(BackupState.type, false);
    // Only run what was previewed: e.g. previewing Copy and then switching the
    // mode to Move must not delete sources under a preview that said "copied".
    if (JSON.stringify(payload) !== BackupState.previewRequest) {
        alert('Backup settings changed after the preview. Please preview again before starting.');
        document.getElementById('backup-preview').style.display = 'none';
        BackupState.previewData = null;
        BackupState.previewRequest = null;
        return;
    }
    BackupState.previewRequest = null;
    document.getElementById('backup-preview').style.display = 'none';
    document.getElementById('backup-progress').style.display = 'block';
    document.getElementById('backup-progress-bar').style.width = '0%';
    document.getElementById('backup-status').textContent = 'Starting...';

    const { ok, data } = await apiJson(`/api/v1/backup/${BackupState.type}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    if (!ok) {
        alert('Backup failed: ' + (data.error || 'Unknown error'));
        document.getElementById('backup-progress').style.display = 'none';
        return;
    }
    BackupState.taskId = data.task_id;
    if (BackupState.interval) clearInterval(BackupState.interval);
    BackupState.interval = setInterval(async () => {
        if (!BackupState.taskId) return;
        const res = await apiJson(`/api/v1/backup/status/${encodeURIComponent(BackupState.taskId)}`);
        if (!res.ok) {
            clearInterval(BackupState.interval);
            return;
        }
        const st = res.data;
        document.getElementById('backup-progress-bar').style.width = `${st.progress}%`;
        document.getElementById('backup-status').textContent = st.status;
        document.getElementById('backup-progress-text').textContent =
            `${st.completed_files}/${st.total_files}` +
            (st.skipped_duplicates ? ` (${st.skipped_duplicates} dedup-skipped)` : '') +
            (st.failed_files ? ` (${st.failed_files} failed)` : '');
        document.getElementById('current-file').textContent = st.current_file || 'None';

        if (['completed', 'completed_with_errors', 'error', 'cancelled'].includes(st.status)) {
            clearInterval(BackupState.interval);
            loadBackupHistory();
        }
    }, 1000);
}

async function stopBackup() {
    if (!BackupState.taskId) return;
    await apiJson(`/api/v1/backup/stop/${encodeURIComponent(BackupState.taskId)}`, { method: 'POST' });
    if (BackupState.interval) clearInterval(BackupState.interval);
    document.getElementById('backup-progress').style.display = 'none';
    BackupState.taskId = null;
}

async function loadBackupHistory() {
    const { ok, data } = await apiJson('/api/v1/backup/history');
    if (!ok) return;
    const tbody = document.getElementById('backup-history-tbody');
    if (!tbody) return;
    tbody.innerHTML = '';

    const runs = data.backups || [];
    if (!runs.length) {
        const row = document.createElement('tr');
        const cell = createTextCell('No backup runs recorded yet.', 'text-muted');
        cell.colSpan = 7;
        row.appendChild(cell);
        tbody.appendChild(row);
        return;
    }

    runs.forEach((r) => {
        const row = document.createElement('tr');
        row.appendChild(createTextCell(formatTimestamp(r.timestamp)));
        row.appendChild(createTextCell(`${r.backup_target_name} / ${r.backup_name}`));
        row.appendChild(createTextCell(r.backup_type));
        row.appendChild(createTextCell(r.target_path, 'path-cell'));
        row.appendChild(createTextCell(
            `${r.copied_files} copied` +
            (r.skipped_duplicates ? `, ${r.skipped_duplicates} skipped` : '') +
            (r.failed_files ? `, ${r.failed_files} failed` : '')
        ));
        row.appendChild(createTextCell(r.total_bytes_formatted));
        const scell = createTextCell(r.snapshot, 'filename-cell');
        scell.title = r.snapshot;
        row.appendChild(scell);
        tbody.appendChild(row);
    });
}

function initOtherTabs() {
    // Devices & Media
    document.getElementById('add-device-form').addEventListener('submit', submitAddDevice);
    document.getElementById('cancel-add-device').addEventListener('click', () => {
        document.getElementById('add-device-section').style.display = 'none';
    });
    document.getElementById('add-media-form').addEventListener('submit', addStorageMedia);
    document.getElementById('media-bind-existing')?.addEventListener('change', (e) => {
        const opt = e.target.selectedOptions[0];
        const nameInput = document.getElementById('media-name');
        if (opt && opt.value && nameInput && !nameInput.value.trim()) {
            nameInput.value = opt.dataset.mediaName || '';
        }
    });
    const mediaRefreshBtn = document.getElementById('media-refresh-btn');
    if (mediaRefreshBtn) {
        mediaRefreshBtn.addEventListener('click', loadMediaList);
    }
    const scanMediaSel = document.getElementById('scan-media-select');
    if (scanMediaSel) {
        scanMediaSel.addEventListener('change', () => {
            const opt = scanMediaSel.options[scanMediaSel.selectedIndex];
            const mp = opt?.dataset?.mountPath || '';
            if (mp) document.getElementById('scan-path').value = mp;
        });
    }

    // Search
    document.getElementById('search-btn').addEventListener('click', performSearch);
    document.getElementById('search-query').addEventListener('keyup', (e) => {
        if (e.key === 'Enter') performSearch();
    });

    // Groups
    document.getElementById('create-group').addEventListener('click', () => {
        const name = document.getElementById('new-group-name').value.trim();
        if (!name) return;
        addGroupAsDefault(name);
        document.getElementById('new-group-name').value = '';
    });
    document.getElementById('add-rule-btn').addEventListener('click', addGroupRuleFromForm);
    document.getElementById('group-modal-filter').addEventListener('input', () => {
        GroupModalState.page = 1;
        renderGroupModalRows();
    });
    document.getElementById('groups-tab').addEventListener('shown.bs.tab', () => {
        if (FSHUB.currentSnapshot) loadGroupsForTab('explorer', FSHUB.currentSnapshot);
        renderDefaultGroups();
    });

    // Retirement
    document.getElementById('retire-analyze-btn').addEventListener('click', runRetirementAudit);
    document.getElementById('retire-tab').addEventListener('shown.bs.tab', () => {
        syncAllSnapshotDropdowns();
        const snap = document.getElementById('retire-snapshot-select').value;
        loadGroupsForTab('retire', snap);
    });
    document.getElementById('retire-snapshot-select').addEventListener('change', (e) => {
        loadGroupsForTab('retire', e.target.value, { preserveSelection: false });
    });

    // Backup
    document.getElementById('dry-run-zip').addEventListener('click', () => performBackupDryRun('zip'));
    document.getElementById('dry-run-folder').addEventListener('click', () => performBackupDryRun('folder'));
    document.getElementById('preview-filter').addEventListener('input', () => {
        BackupState.previewPage = 1;
        renderBackupPreviewTable();
    });
    document.getElementById('preview-sort').addEventListener('change', renderBackupPreviewTable);
    document.getElementById('preview-pagesize').addEventListener('change', (e) => {
        BackupState.previewPerPage = parseInt(e.target.value, 10) || 50;
        BackupState.previewPage = 1;
        renderBackupPreviewTable();
    });
    document.getElementById('confirm-backup').addEventListener('click', confirmAndStartBackup);
    document.getElementById('cancel-preview').addEventListener('click', () => {
        document.getElementById('backup-preview').style.display = 'none';
        BackupState.previewData = null;
        BackupState.previewRequest = null;
    });
    document.getElementById('stop-backup').addEventListener('click', stopBackup);
    document.getElementById('backup-tab').addEventListener('shown.bs.tab', () => {
        syncAllSnapshotDropdowns();
        const snap = document.getElementById('backup-snapshot-select').value;
        loadGroupsForTab('backup', snap);
        loadBackupHistory();
    });
    document.getElementById('backup-snapshot-select').addEventListener('change', (e) => {
        loadGroupsForTab('backup', e.target.value, { preserveSelection: false });
    });
}
