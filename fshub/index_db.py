"""Derived local SQLite index for fshub.

All synced truth still lives as append-only / immutable files under
``data_path`` (snapshots, hashes, group rules, devices, backups). This module
maintains a disposable, rebuildable SQLite database under
``<data_path>/cache/index.sqlite3`` that powers fast queries across millions of
files and multiple devices:

- directory browsing & instant sorting / pagination
- global largest-file discovery
- snapshot-to-snapshot growth diffs
- cross-device search with rich filters
- incremental hash storage & cross-device replica health / retirement analysis
"""

import fnmatch
import gzip
import json
import os
import sqlite3
import threading
import time

from .config import get_config
from .utils import (
    UnsafePathError,
    encode_name_component,
    format_bytes,
    fsync_dir,
    get_machine_id,
    join_snapshot_path,
    safe_join,
    snapshot_dirname,
)

SCHEMA_VERSION = 4

_write_lock = threading.RLock()
_index_progress_lock = threading.Lock()
_index_progress = {}

SNAPSHOT_PREFIX = 'snapshot_'
SNAPSHOT_SUFFIX = '.jsonl.gz'
INDEX_SUFFIX = '_index.jsonl.gz'
HASH_PREFIX = 'hashes_'
HASH_SUFFIX = '.jsonl.gz'
GROUP_RULE_PREFIX = 'rules_'
GROUP_RULE_SUFFIX = '.jl'
LEDGER_PREFIX = 'ledger_'
LEDGER_SUFFIX = '.jl'
BATCH_SIZE = 2000


def owner_key_for_snapshot(device_id, media_id=''):
    """Return the canonical storage-owner key for a snapshot.

    Portable media snapshots are owned globally by ``media:<media_id>`` so
    scanning or hashing the same removable disk on different hosts shares one
    active snapshot slot, one hash cache, and one replica location.
    """
    if media_id:
        return f'media:{media_id}'
    return device_id or 'unknown'


def hash_owner_for_snapshot(device_id, media_id='', os_name=''):
    """Return the hash-cache namespace for a snapshot's paths.

    Hash records are keyed by path, and a path is only unique within the
    namespace it was recorded in: media-relative paths of a ``Portable``
    snapshot belong to the medium, while absolute host paths -- including
    media scanned before they had a portable binding -- stay under the device
    that scanned them, exactly as before portable media existed.
    """
    if media_id and os_name == 'Portable':
        return f'media:{media_id}'
    return device_id or 'unknown'


def snapshot_hash_owner(meta):
    """Hash-cache namespace of an indexed snapshot's ``meta`` row."""
    return meta.get('hash_owner') or hash_owner_for_snapshot(
        meta.get('device_id', ''), meta.get('media_id', ''), meta.get('os_name', ''),
    )


def parse_snapshot_filename_meta(snapshot_filename):
    """Extract ``(timestamp, expected_lines)`` from a snapshot filename."""
    base = snapshot_filename
    if base.endswith(INDEX_SUFFIX):
        base = base[: -len(INDEX_SUFFIX)]
    elif base.endswith(SNAPSHOT_SUFFIX):
        base = base[: -len(SNAPSHOT_SUFFIX)]
    parts = base.split('_')
    timestamp = int(parts[1]) if len(parts) >= 3 and parts[1].isdigit() else 0
    expected_lines = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
    return timestamp, expected_lines


def get_index_progress(filename=None):
    with _index_progress_lock:
        if filename is not None:
            item = _index_progress.get(filename)
            return dict(item) if item is not None else None
        return {k: dict(v) for k, v in _index_progress.items()}


def _set_index_progress(filename, **fields):
    with _index_progress_lock:
        state = _index_progress.get(filename)
        if state is None:
            _index_progress[filename] = {'filename': filename, **fields}
        else:
            state.update(fields)


def clear_index_progress(filename=None):
    with _index_progress_lock:
        if filename is None:
            _index_progress.clear()
        else:
            _index_progress.pop(filename, None)


def _connect():
    cfg = get_config()
    os.makedirs(cfg.cache_dir, exist_ok=True)
    con = sqlite3.connect(cfg.index_db_path, timeout=60.0, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('PRAGMA temp_store=MEMORY')
    con.execute('PRAGMA cache_size=-32768')
    con.execute('PRAGMA foreign_keys=ON')
    return con


def init_db():
    """Ensure the SQLite schema exists and matches SCHEMA_VERSION."""
    with _write_lock:
        con = _connect()
        try:
            current = con.execute('PRAGMA user_version').fetchone()[0]
            if current != SCHEMA_VERSION:
                con.executescript('''
                    DROP TABLE IF EXISTS files;
                    DROP TABLE IF EXISTS dirs;
                    DROP TABLE IF EXISTS snapshots;
                    DROP TABLE IF EXISTS file_hashes;
                    DROP TABLE IF EXISTS backup_copies;
                    DROP TABLE IF EXISTS ledger_events;
                    DROP TABLE IF EXISTS group_rules;
                    DROP TABLE IF EXISTS synced_sources;
                ''')
                con.executescript('''
                    CREATE TABLE snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        filename TEXT NOT NULL UNIQUE,
                        owner_key TEXT NOT NULL DEFAULT '',
                        hash_owner TEXT NOT NULL DEFAULT '',
                        device_id TEXT NOT NULL,
                        device_name TEXT NOT NULL,
                        media_id TEXT NOT NULL DEFAULT '',
                        media_name TEXT NOT NULL DEFAULT '',
                        os_name TEXT NOT NULL DEFAULT 'Linux',
                        root_path TEXT NOT NULL DEFAULT '/',
                        scan_start INTEGER DEFAULT 0,
                        scan_finish INTEGER DEFAULT 0,
                        file_mtime REAL DEFAULT 0,
                        file_size INTEGER DEFAULT 0,
                        dir_count INTEGER DEFAULT 0,
                        file_count INTEGER DEFAULT 0,
                        total_size INTEGER DEFAULT 0,
                        local_file_count INTEGER DEFAULT 0,
                        local_size INTEGER DEFAULT 0,
                        unique_local_size INTEGER DEFAULT 0,
                        is_active INTEGER DEFAULT 0,
                        indexed_at INTEGER DEFAULT 0
                    );
                    CREATE INDEX idx_snapshots_owner ON snapshots(owner_key, is_active);

                    CREATE TABLE dirs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
                        path TEXT NOT NULL,
                        parent_path TEXT,
                        name TEXT NOT NULL,
                        ctime INTEGER,
                        mtime INTEGER,
                        atime INTEGER,
                        max_mtime INTEGER DEFAULT 0,
                        total_size INTEGER DEFAULT 0,
                        total_files INTEGER DEFAULT 0,
                        local_size INTEGER DEFAULT 0,
                        local_files INTEGER DEFAULT 0,
                        unique_local_size INTEGER DEFAULT 0,
                        direct_files INTEGER DEFAULT 0,
                        direct_dirs INTEGER DEFAULT 0
                    );
                    CREATE UNIQUE INDEX idx_dirs_snap_path ON dirs(snapshot_id, path);
                    CREATE INDEX idx_dirs_snap_parent ON dirs(snapshot_id, parent_path);
                    CREATE INDEX idx_dirs_snap_size ON dirs(snapshot_id, total_size DESC);
                    CREATE INDEX idx_dirs_snap_local_size ON dirs(snapshot_id, local_size DESC);

                    CREATE TABLE files (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
                        dir_path TEXT NOT NULL,
                        full_path TEXT NOT NULL,
                        name TEXT NOT NULL,
                        ext TEXT NOT NULL DEFAULT '',
                        size INTEGER NOT NULL DEFAULT 0,
                        ctime INTEGER,
                        mtime INTEGER,
                        atime INTEGER,
                        cloud_state TEXT,
                        inode TEXT,
                        nlink INTEGER DEFAULT 1,
                        is_hardlink_dup INTEGER DEFAULT 0
                    );
                    CREATE INDEX idx_files_snap_dir ON files(snapshot_id, dir_path);
                    CREATE INDEX idx_files_snap_size ON files(snapshot_id, size DESC);
                    CREATE INDEX idx_files_snap_fullpath ON files(snapshot_id, full_path);
                    CREATE INDEX idx_files_name_nocase ON files(name COLLATE NOCASE);
                    CREATE INDEX idx_files_ext ON files(ext);

                    CREATE TABLE file_hashes (
                        device_id TEXT NOT NULL,
                        full_path TEXT NOT NULL,
                        size INTEGER NOT NULL,
                        mtime INTEGER NOT NULL,
                        algorithm TEXT NOT NULL DEFAULT 'sha256',
                        quick_hash TEXT,
                        full_hash TEXT NOT NULL,
                        hashed_at INTEGER NOT NULL,
                        PRIMARY KEY (device_id, full_path, algorithm)
                    );
                    CREATE INDEX idx_hashes_full ON file_hashes(algorithm, full_hash);
                    CREATE INDEX idx_hashes_device_path ON file_hashes(device_id, full_path);

                    CREATE TABLE backup_copies (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        backup_name TEXT NOT NULL,
                        target_name TEXT NOT NULL,
                        target_media_id TEXT NOT NULL DEFAULT '',
                        target_owner_key TEXT NOT NULL DEFAULT '',
                        target_path TEXT NOT NULL,
                        backup_type TEXT NOT NULL,
                        source_device_id TEXT NOT NULL DEFAULT '',
                        source_snapshot TEXT NOT NULL DEFAULT '',
                        src_path TEXT NOT NULL,
                        dest_path TEXT NOT NULL,
                        dest_rel_path TEXT NOT NULL DEFAULT '',
                        size INTEGER NOT NULL DEFAULT 0,
                        file_hash TEXT,
                        algorithm TEXT NOT NULL DEFAULT 'sha256',
                        backed_up_at INTEGER NOT NULL
                    );
                    CREATE INDEX idx_backups_hash ON backup_copies(file_hash);
                    CREATE INDEX idx_backups_run ON backup_copies(run_id);

                    CREATE TABLE ledger_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT NOT NULL UNIQUE,
                        timestamp INTEGER NOT NULL,
                        action TEXT NOT NULL,
                        owner_key TEXT NOT NULL,
                        owner_type TEXT NOT NULL,
                        owner_id TEXT NOT NULL,
                        owner_name TEXT NOT NULL DEFAULT '',
                        path TEXT NOT NULL,
                        size INTEGER NOT NULL DEFAULT 0,
                        mtime INTEGER NOT NULL DEFAULT 0,
                        file_hash TEXT,
                        algorithm TEXT NOT NULL DEFAULT 'sha256',
                        run_id TEXT NOT NULL DEFAULT '',
                        related_owner_key TEXT NOT NULL DEFAULT '',
                        related_path TEXT NOT NULL DEFAULT '',
                        base_snapshot TEXT NOT NULL DEFAULT '',
                        writer TEXT NOT NULL DEFAULT '',
                        seq INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX idx_ledger_hash ON ledger_events(algorithm, file_hash);
                    CREATE INDEX idx_ledger_owner_path ON ledger_events(owner_key, path, timestamp);

                    CREATE TABLE group_rules (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        group_name TEXT NOT NULL,
                        rule_type TEXT NOT NULL,
                        pattern TEXT NOT NULL,
                        updated_at INTEGER NOT NULL,
                        UNIQUE(device_id, group_name, rule_type, pattern)
                    );
                    CREATE INDEX idx_group_rules_device ON group_rules(device_id);

                    CREATE TABLE synced_sources (
                        source_key TEXT PRIMARY KEY,
                        mtime REAL NOT NULL,
                        size INTEGER NOT NULL
                    );
                ''')
                con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
                con.commit()
        finally:
            con.close()


def _extract_ext(filename):
    dot = filename.rfind('.')
    if dot <= 0 or dot == len(filename) - 1:
        return ''
    return filename[dot + 1:].lower()[:24]


def _extract_basename(path, snapshot_os):
    if path == '/':
        return '/'
    sep = '\\' if snapshot_os == 'Windows' else '/'
    stripped = path.rstrip(sep)
    if not stripped:
        return sep
    if snapshot_os == 'Windows' and len(stripped) == 2 and stripped[1] == ':':
        return stripped
    idx = stripped.rfind(sep)
    return stripped[idx + 1:] if idx >= 0 else stripped


def _read_snapshot_file_records(snapshot_filename, progress_cb=None):
    """Read raw directory records from a .jsonl.gz or _index.jsonl.gz snapshot."""
    cfg = get_config()
    if not snapshot_filename.endswith(SNAPSHOT_SUFFIX):
        raise UnsafePathError(f'Invalid snapshot name: {snapshot_filename!r}')
    path = safe_join(cfg.snapshot_dir, snapshot_filename, what='snapshot name')
    if not os.path.exists(path):
        return None

    from itertools import zip_longest

    def validate(rec):
        if not isinstance(rec, dict) or not isinstance(rec.get('p'), str):
            raise ValueError('snapshot records must be objects with a string path')
        for field in ('f', 'd'):
            vals = rec.get(field, [])
            if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
                raise ValueError(f'snapshot field {field!r} must be a list of strings')
        for field in ('s', 't', 'T', 'c', 'i', 'l', 'v'):
            if not isinstance(rec.get(field, []), list):
                raise ValueError(f'snapshot field {field!r} must be a list')
        return rec

    records = []
    if not snapshot_filename.endswith(INDEX_SUFFIX):
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    records.append(validate(json.loads(line)))
                    if progress_cb and len(records) % BATCH_SIZE == 0:
                        progress_cb(len(records))
        if progress_cb:
            progress_cb(len(records))
        return records

    base_name = snapshot_filename[: -len(INDEX_SUFFIX)]
    data_path = safe_join(cfg.snapshot_dir, f'{base_name}.bin.gz', what='snapshot name')
    if not os.path.exists(data_path):
        return None
    with gzip.open(path, 'rt', encoding='utf-8') as idx_f, \
            gzip.open(data_path, 'rt', encoding='utf-8') as dat_f:
        for idx_line, dat_line in zip_longest(idx_f, dat_f):
            if not idx_line or not dat_line or not idx_line.strip():
                raise ValueError('index and data files do not match')
            rec = json.loads(dat_line)
            irec = json.loads(idx_line)
            if not isinstance(rec, dict) or not isinstance(irec, dict):
                raise ValueError('index and data records must be objects')
            rec['p'] = irec.get('p')
            records.append(validate(rec))
            if progress_cb and len(records) % BATCH_SIZE == 0:
                progress_cb(len(records))
    if progress_cb:
        progress_cb(len(records))
    return records


def compute_snapshot_aggregates(records, snapshot_os=None):
    """Compute bottom-up totals without mutating ``records``.

    Returns ``(path_index, parent_of, hardlink_dups, totals)`` where
    ``totals[i]`` is ``[S, C, LS, LC, US, MM]`` for ``records[i]`` and
    ``hardlink_dups`` is the set of ``(dir_idx, file_idx)`` pairs that share
    an already-counted ``(volume, inode)``.
    """
    if not records:
        return {}, {}, set(), []

    if snapshot_os is None:
        snapshot_os = records[0].get('os_name') or 'Linux'

    path_index = {rec['p']: i for i, rec in enumerate(records)}
    seen_inodes = set()
    hardlink_dups = set()
    totals = []

    for dir_idx, rec in enumerate(records):
        files = rec.get('f', [])
        sizes = rec.get('s', [])
        states = rec.get('c', [])
        times = rec.get('t', [])
        inodes = rec.get('i', [])
        nlinks = rec.get('l', [])
        devs = rec.get('v', [])
        path_str = rec['p']
        fallback_vol = (
            path_str[:2].upper()
            if snapshot_os == 'Windows' and len(path_str) >= 2 and path_str[1] == ':'
            else ''
        )

        total_s = 0
        local_s = 0
        local_c = 0
        unique_local_s = 0
        max_mtime = 0

        for fi in range(len(files)):
            sz = sizes[fi] if fi < len(sizes) else 0
            st = states[fi] if fi < len(states) else None
            mt = times[fi][1] if fi < len(times) and times[fi] and len(times[fi]) > 1 else 0
            ino = inodes[fi] if fi < len(inodes) else None
            nl = nlinks[fi] if fi < len(nlinks) else 1
            vol = devs[fi] if fi < len(devs) and devs[fi] else fallback_vol

            total_s += sz
            if mt and mt > max_mtime:
                max_mtime = mt

            is_local = st != 'not_fully_local'
            if is_local:
                local_s += sz
                local_c += 1
                is_dup = False
                if ino and nl and nl > 1:
                    inode_key = (vol, ino)
                    if inode_key in seen_inodes:
                        is_dup = True
                        hardlink_dups.add((dir_idx, fi))
                    else:
                        seen_inodes.add(inode_key)
                if not is_dup:
                    unique_local_s += sz

        totals.append([total_s, len(files), local_s, local_c, unique_local_s, max_mtime])

    parent_of = {}
    for i, rec in enumerate(records):
        for dirname in rec.get('d', []):
            child_path = join_snapshot_path(rec['p'], dirname, snapshot_os=snapshot_os)
            child_idx = path_index.get(child_path)
            if child_idx is not None and child_idx != i and child_idx not in parent_of:
                parent_of[child_idx] = i

    depth = {}

    def depth_of(idx):
        stack = []
        cur = idx
        while cur is not None and cur not in depth and cur not in stack:
            stack.append(cur)
            cur = parent_of.get(cur)
        base = depth[cur] if cur is not None and cur in depth else -1
        for node in reversed(stack):
            base += 1
            depth[node] = base
        return depth[idx]

    for idx in sorted(range(len(records)), key=depth_of, reverse=True):
        parent_idx = parent_of.get(idx)
        if parent_idx is None:
            continue
        pt = totals[parent_idx]
        ct = totals[idx]
        pt[0] += ct[0]
        pt[1] += ct[1]
        pt[2] += ct[2]
        pt[3] += ct[3]
        pt[4] += ct[4]
        if ct[5] > pt[5]:
            pt[5] = ct[5]

    return path_index, parent_of, hardlink_dups, totals


def refresh_active_snapshots(con=None):
    """Ensure the newest snapshot per storage owner is marked active.

    Portable media snapshots share ``owner_key = 'media:<media_id>'`` across
    hosts, so scanning the same USB drive on another machine supersedes its
    previous snapshot rather than creating a duplicate location.
    """
    close_after = con is None
    if con is None:
        init_db()
        con = _connect()
    try:
        rows = con.execute('''
            SELECT id, owner_key, device_id, media_id, scan_finish, file_mtime
            FROM snapshots
            ORDER BY scan_finish DESC, file_mtime DESC, id DESC
        ''').fetchall()
        active_ids = set()
        seen_keys = set()
        for row in rows:
            key = row['owner_key'] or owner_key_for_snapshot(row['device_id'], row['media_id'])
            if key not in seen_keys:
                seen_keys.add(key)
                active_ids.add(row['id'])
        con.execute('UPDATE snapshots SET is_active = 0')
        if active_ids:
            placeholders = ','.join('?' for _ in active_ids)
            con.execute(
                f'UPDATE snapshots SET is_active = 1 WHERE id IN ({placeholders})',
                tuple(active_ids),
            )
        if close_after:
            con.commit()
    finally:
        if close_after:
            con.close()


def set_active_snapshot(snapshot_filename):
    """Explicitly mark one snapshot active for its storage owner."""
    init_db()
    with _write_lock:
        con = _connect()
        try:
            row = con.execute(
                'SELECT id, owner_key, device_id, media_id FROM snapshots WHERE filename = ?',
                (snapshot_filename,),
            ).fetchone()
            if row is None:
                return False
            owner_key = row['owner_key'] or owner_key_for_snapshot(row['device_id'], row['media_id'])
            con.execute(
                'UPDATE snapshots SET is_active = 0 WHERE owner_key = ?',
                (owner_key,),
            )
            con.execute('UPDATE snapshots SET is_active = 1 WHERE id = ?', (row['id'],))
            con.commit()
            return True
        finally:
            con.close()


def is_snapshot_indexed(snapshot_filename):
    init_db()
    con = _connect()
    try:
        row = con.execute(
            'SELECT 1 FROM snapshots WHERE filename = ?',
            (snapshot_filename,),
        ).fetchone()
        return row is not None
    finally:
        con.close()


def index_snapshot_records(snapshot_filename, records, file_mtime=0, file_size=0,
                           progress_cb=None):
    """Write an already-read list of snapshot records into SQLite."""
    init_db()
    root = records[0] if records else {}
    snapshot_os = root.get('os_name') or 'Linux'
    device_id = root.get('device_id') or root.get('host_name') or 'unknown'
    device_name = root.get('device_name') or root.get('host_name') or device_id
    media_id = root.get('media_id') or ''
    media_name = root.get('media_name') or ''
    owner_key = owner_key_for_snapshot(device_id, media_id)
    hash_owner = hash_owner_for_snapshot(device_id, media_id, snapshot_os)
    root_path = root.get('p') or '/'
    ts_from_name, _ = parse_snapshot_filename_meta(snapshot_filename)
    scan_start = int(root.get('start_scan_time') or ts_from_name or 0)
    scan_finish = int(root.get('finish_scan_time') or ts_from_name or 0)

    if progress_cb:
        progress_cb('computing_totals', len(records), len(records), 65)

    path_index, parent_of, hardlink_dups, totals = compute_snapshot_aggregates(records, snapshot_os)

    # Map dir path -> timestamps from parent's 'T' array
    dir_timestamps = {}
    for rec in records:
        parent_p = rec['p']
        t_arr = rec.get('T', [])
        for idx, dname in enumerate(rec.get('d', [])):
            child_p = join_snapshot_path(parent_p, dname, snapshot_os=snapshot_os)
            if idx < len(t_arr) and t_arr[idx]:
                dir_timestamps[child_p] = t_arr[idx]

    total_dirs = len(records)
    root_t = totals[0] if totals else [0, 0, 0, 0, 0, 0]
    total_size, total_files, local_size, local_files, unique_local_size, _root_mm = root_t

    with _write_lock:
        con = _connect()
        try:
            con.execute('DELETE FROM snapshots WHERE filename = ?', (snapshot_filename,))
            cur = con.execute('''
                INSERT INTO snapshots (
                    filename, owner_key, hash_owner, device_id, device_name, media_id, media_name,
                    os_name, root_path, scan_start, scan_finish,
                    file_mtime, file_size, dir_count, file_count,
                    total_size, local_file_count, local_size, unique_local_size,
                    indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                snapshot_filename, owner_key, hash_owner, device_id, device_name, media_id, media_name,
                snapshot_os, root_path, scan_start, scan_finish,
                file_mtime, file_size, total_dirs, total_files,
                total_size, local_files, local_size, unique_local_size,
                int(time.time()),
            ))
            snapshot_id = cur.lastrowid

            dir_batch = []
            file_batch = []

            for di, rec in enumerate(records):
                p = rec['p']
                parent_idx = parent_of.get(di)
                parent_p = records[parent_idx]['p'] if parent_idx is not None else None
                dt = dir_timestamps.get(p) or [None, None, None]
                t_s, t_c, t_ls, t_lc, t_us, t_mm = totals[di]
                dir_batch.append((
                    snapshot_id,
                    p,
                    parent_p,
                    _extract_basename(p, snapshot_os),
                    dt[0] if len(dt) > 0 else None,
                    dt[1] if len(dt) > 1 else None,
                    dt[2] if len(dt) > 2 else None,
                    t_mm,
                    t_s,
                    t_c,
                    t_ls,
                    t_lc,
                    t_us,
                    len(rec.get('f', [])),
                    len(rec.get('d', [])),
                ))

                fnames = rec.get('f', [])
                sizes = rec.get('s', [])
                times = rec.get('t', [])
                states = rec.get('c', [])
                inodes = rec.get('i', [])
                nlinks = rec.get('l', [])

                for fi, fname in enumerate(fnames):
                    full_p = join_snapshot_path(p, fname, snapshot_os=snapshot_os)
                    ft = times[fi] if fi < len(times) and times[fi] else [None, None, None]
                    file_batch.append((
                        snapshot_id,
                        p,
                        full_p,
                        fname,
                        _extract_ext(fname),
                        sizes[fi] if fi < len(sizes) else 0,
                        ft[0] if len(ft) > 0 else None,
                        ft[1] if len(ft) > 1 else None,
                        ft[2] if len(ft) > 2 else None,
                        states[fi] if fi < len(states) else None,
                        str(inodes[fi]) if fi < len(inodes) and inodes[fi] else None,
                        nlinks[fi] if fi < len(nlinks) else 1,
                        1 if (di, fi) in hardlink_dups else 0,
                    ))

                if len(dir_batch) >= BATCH_SIZE:
                    con.executemany('''
                        INSERT INTO dirs (
                            snapshot_id, path, parent_path, name,
                            ctime, mtime, atime, max_mtime,
                            total_size, total_files, local_size, local_files,
                            unique_local_size, direct_files, direct_dirs
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', dir_batch)
                    dir_batch.clear()

                if len(file_batch) >= BATCH_SIZE * 4:
                    con.executemany('''
                        INSERT INTO files (
                            snapshot_id, dir_path, full_path, name, ext, size,
                            ctime, mtime, atime, cloud_state, inode, nlink, is_hardlink_dup
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', file_batch)
                    file_batch.clear()

                if progress_cb and (di + 1) % BATCH_SIZE == 0:
                    pct = 70 + int((di + 1) * 28 / max(total_dirs, 1))
                    progress_cb('indexing', di + 1, total_dirs, min(98, pct))

            if dir_batch:
                con.executemany('''
                    INSERT INTO dirs (
                        snapshot_id, path, parent_path, name,
                        ctime, mtime, atime, max_mtime,
                        total_size, total_files, local_size, local_files,
                        unique_local_size, direct_files, direct_dirs
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', dir_batch)

            if file_batch:
                con.executemany('''
                    INSERT INTO files (
                        snapshot_id, dir_path, full_path, name, ext, size,
                        ctime, mtime, atime, cloud_state, inode, nlink, is_hardlink_dup
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', file_batch)

            refresh_active_snapshots(con)
            con.commit()
            return snapshot_id
        finally:
            con.close()


def index_snapshot_file(snapshot_filename):
    """Index a snapshot file from disk into SQLite with live progress tracking."""
    cfg = get_config()
    if not snapshot_filename.endswith(SNAPSHOT_SUFFIX):
        raise UnsafePathError(f'Invalid snapshot name: {snapshot_filename!r}')
    path = safe_join(cfg.snapshot_dir, snapshot_filename, what='snapshot name')
    if not os.path.exists(path):
        _set_index_progress(
            snapshot_filename,
            status='error',
            stage='error',
            error=f'Snapshot file not found: {snapshot_filename}',
        )
        return False

    st = os.stat(path)
    _ts, expected_lines = parse_snapshot_filename_meta(snapshot_filename)

    _set_index_progress(
        snapshot_filename,
        status='loading',
        stage='reading',
        loaded_lines=0,
        total_lines=expected_lines,
        progress=0 if expected_lines else None,
        error=None,
    )

    def on_read(loaded):
        pct = min(60, int(loaded * 60 / expected_lines)) if expected_lines else None
        _set_index_progress(snapshot_filename, loaded_lines=loaded, progress=pct)

    def on_stage(stage, loaded, total, pct):
        _set_index_progress(
            snapshot_filename,
            stage=stage,
            loaded_lines=loaded,
            total_lines=total,
            progress=pct,
        )

    try:
        records = _read_snapshot_file_records(snapshot_filename, progress_cb=on_read)
        if records is None:
            _set_index_progress(
                snapshot_filename,
                status='error',
                stage='error',
                error=f'Snapshot file not found: {snapshot_filename}',
            )
            return False

        index_snapshot_records(
            snapshot_filename,
            records,
            file_mtime=st.st_mtime,
            file_size=st.st_size,
            progress_cb=on_stage,
        )
        # Also import any legacy per-snapshot group log into device group rules
        import_legacy_snapshot_groups(snapshot_filename, records)
        _set_index_progress(
            snapshot_filename,
            status='completed',
            stage='completed',
            loaded_lines=len(records),
            total_lines=len(records),
            progress=100,
            error=None,
        )
        return True
    except Exception as e:
        _set_index_progress(
            snapshot_filename,
            status='error',
            stage='error',
            error=str(e),
        )
        raise


def remove_snapshot_from_index(snapshot_filename):
    init_db()
    with _write_lock:
        con = _connect()
        try:
            cur = con.execute('DELETE FROM snapshots WHERE filename = ?', (snapshot_filename,))
            refresh_active_snapshots(con)
            con.commit()
            clear_index_progress(snapshot_filename)
            return cur.rowcount > 0
        finally:
            con.close()


def get_indexed_snapshots():
    """Return metadata for all indexed snapshots keyed by filename."""
    init_db()
    con = _connect()
    try:
        rows = con.execute('SELECT * FROM snapshots ORDER BY scan_finish DESC, id DESC').fetchall()
        return {row['filename']: dict(row) for row in rows}
    finally:
        con.close()


def get_snapshot_meta(snapshot_filename):
    init_db()
    con = _connect()
    try:
        row = con.execute(
            'SELECT * FROM snapshots WHERE filename = ?',
            (snapshot_filename,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        con.close()


def get_dir_record(snapshot_id, path=None, index=None):
    init_db()
    con = _connect()
    try:
        if path is not None:
            row = con.execute(
                'SELECT * FROM dirs WHERE snapshot_id = ? AND path = ?',
                (snapshot_id, path),
            ).fetchone()
        elif index is not None:
            row = con.execute(
                'SELECT * FROM dirs WHERE snapshot_id = ? ORDER BY id ASC LIMIT 1 OFFSET ?',
                (snapshot_id, index),
            ).fetchone()
        else:
            row = None
        return dict(row) if row is not None else None
    finally:
        con.close()


def list_dir_children(snapshot_id, dir_path):
    """Return ``(child_dirs, child_files)`` directly under ``dir_path``."""
    init_db()
    con = _connect()
    try:
        dirs = [dict(r) for r in con.execute(
            'SELECT * FROM dirs WHERE snapshot_id = ? AND parent_path = ?',
            (snapshot_id, dir_path),
        ).fetchall()]
        files = [dict(r) for r in con.execute(
            '''SELECT f.*, h.full_hash AS sha256
               FROM files f
               LEFT JOIN snapshots s ON s.id = f.snapshot_id
               LEFT JOIN file_hashes h
                 ON h.device_id = s.hash_owner
                AND h.full_path = f.full_path
                AND h.size = f.size
                AND h.mtime = COALESCE(f.mtime, 0)
                AND h.algorithm = 'sha256'
               WHERE f.snapshot_id = ? AND f.dir_path = ?''',
            (snapshot_id, dir_path),
        ).fetchall()]
        return dirs, files
    finally:
        con.close()


# --- Group rules (device-scoped, persisted as synced append-only JSONL) ----

def _group_rules_file(device_id):
    encoded = encode_name_component(device_id, what='device_id')
    return safe_join(
        get_config().groups_dir,
        f'{GROUP_RULE_PREFIX}{encoded}{GROUP_RULE_SUFFIX}',
        what='device_id',
    )


def _normalize_match_path(path):
    return path.replace('\\', '/').rstrip('/').lower()


def match_rule(path, item_type, rule_type, pattern):
    """Return True if a file/dir path matches one group rule."""
    norm_path = _normalize_match_path(path)
    norm_pat = _normalize_match_path(pattern)
    if rule_type == 'file':
        return item_type == 'f' and norm_path == norm_pat
    if rule_type == 'dir':
        if norm_path == norm_pat:
            return True
        return norm_path.startswith(norm_pat + '/')
    if rule_type == 'glob':
        # Support **/foo and standard fnmatch globs
        if fnmatch.fnmatch(norm_path, norm_pat):
            return True
        if norm_pat.startswith('**/'):
            tail = norm_pat[3:]
            if fnmatch.fnmatch(norm_path, tail) or fnmatch.fnmatch(os.path.basename(norm_path), tail):
                return True
            if '/' + tail.strip('/') + '/' in norm_path + '/':
                return True
        return False
    return False


def save_group_rule_action(device_id, group_name, rule_type, pattern, action='add'):
    """Persist a group rule change to disk and SQLite."""
    init_db()
    ts = int(time.time())
    os.makedirs(get_config().groups_dir, exist_ok=True)
    log_path = _group_rules_file(device_id)
    record = {
        'device_id': device_id,
        'group_name': group_name,
        'rule_type': rule_type,
        'pattern': pattern,
        'action': action,
        'timestamp': ts,
    }
    with _write_lock:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(record) + '\n')
        con = _connect()
        try:
            if action == 'add':
                con.execute('''
                    INSERT INTO group_rules (device_id, group_name, rule_type, pattern, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(device_id, group_name, rule_type, pattern)
                    DO UPDATE SET updated_at = excluded.updated_at
                ''', (device_id, group_name, rule_type, pattern, ts))
            else:
                con.execute('''
                    DELETE FROM group_rules
                    WHERE device_id = ? AND group_name = ? AND rule_type = ? AND pattern = ?
                ''', (device_id, group_name, rule_type, pattern))
            con.commit()
        finally:
            con.close()


def delete_group_for_device(device_id, group_name):
    """Remove every rule in ``group_name`` for ``device_id``."""
    rules = list_group_rules(device_id, group_name=group_name)
    for r in rules:
        save_group_rule_action(device_id, group_name, r['rule_type'], r['pattern'], action='del')
    return len(rules)


def list_group_rules(device_id, group_name=None):
    sync_group_rules_from_disk()
    con = _connect()
    try:
        if group_name:
            rows = con.execute(
                '''SELECT * FROM group_rules
                   WHERE device_id = ? AND group_name = ?
                   ORDER BY rule_type, pattern''',
                (device_id, group_name),
            ).fetchall()
        else:
            rows = con.execute(
                '''SELECT * FROM group_rules
                   WHERE device_id = ?
                   ORDER BY group_name, rule_type, pattern''',
                (device_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def sync_group_rules_from_disk():
    """Ingest any new or modified ``groups/rules_*.jl`` files into SQLite."""
    init_db()
    groups_dir = get_config().groups_dir
    try:
        names = sorted(
            n for n in os.listdir(groups_dir)
            if n.startswith(GROUP_RULE_PREFIX) and n.endswith(GROUP_RULE_SUFFIX)
        )
    except OSError:
        return

    with _write_lock:
        con = _connect()
        try:
            for name in names:
                full = os.path.join(groups_dir, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                key = f'group:{name}'
                prev = con.execute(
                    'SELECT mtime, size FROM synced_sources WHERE source_key = ?',
                    (key,),
                ).fetchone()
                if prev and prev['mtime'] == st.st_mtime and prev['size'] == st.st_size:
                    continue

                actions = []
                with open(full, 'r', encoding='utf-8') as f:
                    for line in f:
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        dev = rec.get('device_id')
                        grp = rec.get('group_name')
                        rtype = rec.get('rule_type')
                        pat = rec.get('pattern')
                        act = rec.get('action')
                        ts = int(rec.get('timestamp') or 0)
                        if not (isinstance(dev, str) and dev and isinstance(grp, str) and grp
                                and rtype in ('file', 'dir', 'glob')
                                and isinstance(pat, str) and pat
                                and act in ('add', 'del')):
                            continue
                        actions.append((dev, grp, rtype, pat, act, ts))

                devices_in_file = {a[0] for a in actions}
                for dev in devices_in_file:
                    con.execute('DELETE FROM group_rules WHERE device_id = ?', (dev,))
                for dev, grp, rtype, pat, act, ts in actions:
                    if act == 'add':
                        con.execute('''
                            INSERT INTO group_rules (device_id, group_name, rule_type, pattern, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(device_id, group_name, rule_type, pattern)
                            DO UPDATE SET updated_at = excluded.updated_at
                        ''', (dev, grp, rtype, pat, ts))
                    else:
                        con.execute('''
                            DELETE FROM group_rules
                            WHERE device_id = ? AND group_name = ? AND rule_type = ? AND pattern = ?
                        ''', (dev, grp, rtype, pat))
                con.execute('''
                    INSERT INTO synced_sources (source_key, mtime, size)
                    VALUES (?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
                ''', (key, st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


def import_legacy_snapshot_groups(snapshot_filename, records=None):
    """Import old ``<snapshot>_groups.jl`` actions into device-scoped rules."""
    if not snapshot_filename.endswith(SNAPSHOT_SUFFIX):
        return
    base = snapshot_filename[: -len(SNAPSHOT_SUFFIX)]
    legacy_path = os.path.join(get_config().snapshot_dir, f'{base}_groups.jl')
    if not os.path.exists(legacy_path):
        return

    meta = get_snapshot_meta(snapshot_filename)
    if meta:
        device_id = meta['device_id']
    elif records:
        device_id = records[0].get('device_id') or records[0].get('host_name') or 'unknown'
    else:
        return

    key = f'legacy_group:{snapshot_filename}'
    st = os.stat(legacy_path)
    init_db()
    with _write_lock:
        con = _connect()
        try:
            prev = con.execute(
                'SELECT mtime, size FROM synced_sources WHERE source_key = ?',
                (key,),
            ).fetchone()
            if prev and prev['mtime'] == st.st_mtime and prev['size'] == st.st_size:
                return
            with open(legacy_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        action = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(action, list) or len(action) != 5:
                        continue
                    item_path, item_type, group_name, act, ts = action
                    if not (isinstance(item_path, str) and item_path
                            and isinstance(group_name, str) and group_name
                            and item_type in ('f', 'd') and act in ('add', 'del')):
                        continue
                    rtype = 'file' if item_type == 'f' else 'dir'
                    if act == 'add':
                        con.execute('''
                            INSERT INTO group_rules (device_id, group_name, rule_type, pattern, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(device_id, group_name, rule_type, pattern)
                            DO UPDATE SET updated_at = excluded.updated_at
                        ''', (device_id, group_name, rtype, item_path, int(ts or 0)))
                    else:
                        con.execute('''
                            DELETE FROM group_rules
                            WHERE device_id = ? AND group_name = ? AND rule_type = ? AND pattern = ?
                        ''', (device_id, group_name, rtype, item_path))
            con.execute('''
                INSERT INTO synced_sources (source_key, mtime, size)
                VALUES (?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
            ''', (key, st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


def item_matches_groups(path, item_type, rules_by_group, group_names):
    for gname in group_names:
        for rule in rules_by_group.get(gname, ()):
            if match_rule(path, item_type, rule['rule_type'], rule['pattern']):
                return True
    return False


def get_rules_by_group(device_id):
    rules = list_group_rules(device_id)
    grouped = {}
    for r in rules:
        grouped.setdefault(r['group_name'], []).append(r)
    return grouped


def filter_snapshot_files_indexed(snapshot_filename, filter_in, filter_out,
                                  local_only=False, min_size=0):
    """Return matching files from an indexed snapshot honouring device group rules."""
    meta = get_snapshot_meta(snapshot_filename)
    if meta is None:
        return []
    rules_by_group = get_rules_by_group(meta['device_id'])
    has_in = bool(filter_in)
    has_out = bool(filter_out)

    con = _connect()
    try:
        where = ['snapshot_id = ?']
        params = [meta['id']]
        if local_only:
            where.append("(cloud_state IS NULL OR cloud_state != 'not_fully_local')")
        if min_size and min_size > 0:
            where.append('size >= ?')
            params.append(int(min_size))

        query = f'''
            SELECT name, dir_path, full_path, size, ctime, mtime, atime, cloud_state
            FROM files
            WHERE {' AND '.join(where)}
            ORDER BY id ASC
        '''
        results = []
        for row in con.execute(query, params):
            fp = row['full_path']
            if has_out and item_matches_groups(fp, 'f', rules_by_group, filter_out):
                continue
            if has_in and not item_matches_groups(fp, 'f', rules_by_group, filter_in):
                continue
            results.append({
                'name': row['name'],
                'dir_path': row['dir_path'],
                'full_path': fp,
                'size': row['size'],
                'created': row['ctime'],
                'modified': row['mtime'],
                'accessed': row['atime'],
                'cloud_state': row['cloud_state'],
            })
        return results
    finally:
        con.close()


# --- Persistent incremental hash store -------------------------------------

def _hash_store_file(device_id):
    encoded = encode_name_component(device_id, what='device_id')
    return safe_join(
        get_config().hashes_dir,
        f'{HASH_PREFIX}{encoded}{HASH_SUFFIX}',
        what='device_id',
    )


def append_hash_records(device_id, entries):
    """Persist computed hashes to the synced per-device hash log and SQLite."""
    if not entries:
        return
    init_db()
    os.makedirs(get_config().hashes_dir, exist_ok=True)
    log_path = _hash_store_file(device_id)
    now = int(time.time())

    with _write_lock:
        # Import any remote/synced hash records already on disk before appending
        # and advancing the file watermark so remote entries are never skipped.
        sync_hashes_from_disk()
        with gzip.open(log_path, 'at', encoding='utf-8') as f:
            for item in entries:
                rec = {
                    'device_id': device_id,
                    'full_path': item['full_path'],
                    'size': int(item['size']),
                    'mtime': int(item.get('mtime') or 0),
                    'algorithm': item.get('algorithm', 'sha256'),
                    'quick_hash': item.get('quick_hash'),
                    'full_hash': item['full_hash'],
                    'hashed_at': int(item.get('hashed_at') or now),
                }
                f.write(json.dumps(rec) + '\n')

        con = _connect()
        try:
            con.executemany('''
                INSERT INTO file_hashes (
                    device_id, full_path, size, mtime, algorithm,
                    quick_hash, full_hash, hashed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id, full_path, algorithm) DO UPDATE SET
                    size = excluded.size,
                    mtime = excluded.mtime,
                    quick_hash = COALESCE(excluded.quick_hash, file_hashes.quick_hash),
                    full_hash = excluded.full_hash,
                    hashed_at = excluded.hashed_at
            ''', [
                (
                    device_id,
                    item['full_path'],
                    int(item['size']),
                    int(item.get('mtime') or 0),
                    item.get('algorithm', 'sha256'),
                    item.get('quick_hash'),
                    item['full_hash'],
                    int(item.get('hashed_at') or now),
                )
                for item in entries
            ])
            st = os.stat(log_path)
            con.execute('''
                INSERT INTO synced_sources (source_key, mtime, size)
                VALUES (?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
            ''', (f'hash:{os.path.basename(log_path)}', st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


def sync_hashes_from_disk():
    """Ingest any new or updated ``hashes/hashes_*.jsonl.gz`` files into SQLite."""
    init_db()
    hashes_dir = get_config().hashes_dir
    try:
        names = sorted(
            n for n in os.listdir(hashes_dir)
            if n.startswith(HASH_PREFIX) and n.endswith(HASH_SUFFIX)
        )
    except OSError:
        return

    with _write_lock:
        con = _connect()
        try:
            for name in names:
                full = os.path.join(hashes_dir, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                key = f'hash:{name}'
                prev = con.execute(
                    'SELECT mtime, size FROM synced_sources WHERE source_key = ?',
                    (key,),
                ).fetchone()
                if prev and prev['mtime'] == st.st_mtime and prev['size'] == st.st_size:
                    continue

                batch = []
                try:
                    with gzip.open(full, 'rt', encoding='utf-8') as f:
                        for line in f:
                            if not line.strip():
                                continue
                            try:
                                rec = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(rec, dict):
                                continue
                            dev = rec.get('device_id')
                            fp = rec.get('full_path')
                            fh = rec.get('full_hash')
                            if not (dev and fp and fh):
                                continue
                            batch.append((
                                dev, fp, int(rec.get('size') or 0), int(rec.get('mtime') or 0),
                                rec.get('algorithm') or 'sha256',
                                rec.get('quick_hash'), fh, int(rec.get('hashed_at') or 0),
                            ))
                            if len(batch) >= BATCH_SIZE:
                                _upsert_hash_batch(con, batch)
                                batch.clear()
                except OSError:
                    continue
                if batch:
                    _upsert_hash_batch(con, batch)
                con.execute('''
                    INSERT INTO synced_sources (source_key, mtime, size)
                    VALUES (?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
                ''', (key, st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


def _upsert_hash_batch(con, batch):
    con.executemany('''
        INSERT INTO file_hashes (
            device_id, full_path, size, mtime, algorithm,
            quick_hash, full_hash, hashed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, full_path, algorithm) DO UPDATE SET
            size = excluded.size,
            mtime = excluded.mtime,
            quick_hash = COALESCE(excluded.quick_hash, file_hashes.quick_hash),
            full_hash = excluded.full_hash,
            hashed_at = excluded.hashed_at
    ''', batch)


def lookup_cached_hashes(device_id, algorithm='sha256'):
    """Return ``{full_path: (size, mtime, full_hash, quick_hash)}`` for reuse."""
    sync_hashes_from_disk()
    con = _connect()
    try:
        rows = con.execute(
            '''SELECT full_path, size, mtime, full_hash, quick_hash
               FROM file_hashes WHERE device_id = ? AND algorithm = ?''',
            (device_id, algorithm),
        ).fetchall()
        return {
            r['full_path']: (r['size'], r['mtime'], r['full_hash'], r['quick_hash'])
            for r in rows
        }
    finally:
        con.close()


# --- Backup logs ingestion --------------------------------------------------

def sync_backups_from_disk():
    """Ingest ``backups/*.jl`` logs into ``backup_copies`` for replica accounting.

    Folder backups overwrite destination paths in place, so logs are replayed
    in chronological order and newer folder writes replace any older replica
    record at the same ``dest_path``.
    """
    init_db()
    backup_dir = get_config().backup_log_dir
    try:
        names = sorted(n for n in os.listdir(backup_dir) if n.endswith('.jl'))
    except OSError:
        return

    with _write_lock:
        con = _connect()
        try:
            changed = []
            for name in names:
                full = os.path.join(backup_dir, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                key = f'backup:{name}'
                prev = con.execute(
                    'SELECT mtime, size FROM synced_sources WHERE source_key = ?',
                    (key,),
                ).fetchone()
                if not prev or prev['mtime'] != st.st_mtime or prev['size'] != st.st_size:
                    changed.append((name, full, st))

            if not changed:
                return

            parsed = []
            for name in names:
                full = os.path.join(backup_dir, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                meta = None
                rows = []
                try:
                    with open(full, 'r', encoding='utf-8') as f:
                        for idx, line in enumerate(f):
                            if not line.strip():
                                continue
                            try:
                                obj = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            if idx == 0 and 'backup_type' in obj:
                                meta = obj
                                continue
                            if obj.get('action') == 'backup' and obj.get('result') == 'success':
                                rows.append(obj)
                except OSError:
                    continue
                if meta is not None:
                    parsed.append((int(meta.get('timestamp') or 0), st.st_mtime, name, st, meta, rows))

            parsed.sort(key=lambda item: (item[0], item[1], item[2]))
            con.execute('DELETE FROM backup_copies')

            for _ts, _mtime, name, st, meta, rows in parsed:
                run_id = meta.get('run_id') or name
                backup_type = meta.get('backup_type', 'folder')
                target_media_id = meta.get('target_media_id', '')
                if rows:
                    if backup_type == 'folder':
                        # Overwriting a folder destination invalidates any older
                        # content previously stored at the same path.
                        for r in rows:
                            dest = r.get('dest_path', '')
                            dest_rel = r.get('dest_rel_path', '')
                            if target_media_id and dest_rel:
                                # Also invalidate records written to the same absolute
                                # path before the disk was registered as a medium.
                                con.execute(
                                    "DELETE FROM backup_copies WHERE backup_type = 'folder' "
                                    "AND ((target_media_id = ? AND dest_rel_path = ?) "
                                    "OR (? != '' AND dest_path = ?))",
                                    (target_media_id, dest_rel, dest, dest),
                                )
                            elif dest:
                                con.execute(
                                    "DELETE FROM backup_copies WHERE backup_type = 'folder' AND dest_path = ?",
                                    (dest,),
                                )
                    con.executemany('''
                        INSERT INTO backup_copies (
                            run_id, backup_name, target_name, target_media_id, target_owner_key,
                            target_path, backup_type, source_device_id, source_snapshot, src_path,
                            dest_path, dest_rel_path, size, file_hash, algorithm, backed_up_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', [
                        (
                            run_id,
                            meta.get('backup_name', 'backup'),
                            meta.get('backup_target_name', 'backup_target'),
                            target_media_id,
                            meta.get('target_owner_key', ''),
                            meta.get('target_path', ''),
                            backup_type,
                            meta.get('source_device_id', ''),
                            meta.get('snapshot', ''),
                            r.get('src_path', ''),
                            r.get('dest_path', ''),
                            r.get('dest_rel_path', ''),
                            int(r.get('filesize') or 0),
                            r.get('file_hash'),
                            r.get('algorithm', 'sha256'),
                            int(r.get('timestamp') or meta.get('timestamp') or 0),
                        )
                        for r in rows
                    ])

                con.execute('''
                    INSERT INTO synced_sources (source_key, mtime, size)
                    VALUES (?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
                ''', (f'backup:{name}', st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


# --- Global replica ledger (append-only transfer / move events) -------------

def _ledger_file(owner_key):
    encoded = encode_name_component(owner_key or 'global', what='owner_key')
    return safe_join(
        get_config().ledger_dir,
        f'{LEDGER_PREFIX}{encoded}{LEDGER_SUFFIX}',
        what='owner_key',
    )


_ledger_seq_last = {}  # (index db path, writer) -> last allocated sequence


def _next_ledger_seq(con, writer):
    """Strictly increasing sequence for ``writer``; call with ``_write_lock`` held.

    Continues from the writer's highest recorded sequence, so it keeps increasing
    across restarts even if the wall clock was corrected backwards meanwhile.
    """
    key = (get_config().index_db_path, writer)
    last = _ledger_seq_last.get(key)
    if last is None:
        row = con.execute('SELECT MAX(seq) FROM ledger_events WHERE writer = ?', (writer,)).fetchone()
        last = int(row[0] or 0)
    seq = max(time.time_ns(), last + 1)
    _ledger_seq_last[key] = seq
    return seq


def append_ledger_events(owner_key, events, durable=False):
    """Append replica lifecycle events (``add`` / ``remove``) to synced JSONL & SQLite.

    Events keep global replica accounting accurate immediately after a copy or
    move without requiring a full rescan of either the host or removable disk.
    With ``durable`` the JSONL log (the source of truth; SQLite is a rebuildable
    cache) is fsynced before returning, and failures propagate to the caller.
    """
    if not events:
        return
    init_db()
    os.makedirs(get_config().ledger_dir, exist_ok=True)
    log_path = _ledger_file(owner_key)
    now = int(time.time())
    writer = get_machine_id()

    normalized = []
    for ev in events:
        eid = ev.get('event_id') or f'ev_{now}_{os.urandom(6).hex()}'
        normalized.append({
            'event_id': eid,
            'timestamp': int(ev.get('timestamp') or now),
            'action': ev['action'],  # 'add' or 'remove'
            'owner_key': ev['owner_key'],
            'owner_type': ev['owner_type'],  # 'device' or 'media'
            'owner_id': ev['owner_id'],
            'owner_name': ev.get('owner_name', ''),
            'path': ev['path'],
            'size': int(ev.get('size') or 0),
            'mtime': int(ev.get('mtime') or 0),
            'file_hash': ev.get('file_hash'),
            'algorithm': ev.get('algorithm', 'sha256'),
            'run_id': ev.get('run_id', ''),
            'related_owner_key': ev.get('related_owner_key', ''),
            'related_path': ev.get('related_path', ''),
            'base_snapshot': ev.get('base_snapshot', ''),
            # Orders events of one writer reliably; events of different writers
            # are never ordered against each other (see _LedgerView).
            'writer': ev.get('writer') or writer,
            'seq': int(ev.get('seq') or 0),  # allocated below, under the lock
        })

    with _write_lock:
        # Import any remote/synced ledger events already on disk before appending
        # and advancing the file watermark so remote events are never skipped.
        sync_ledger_from_disk()
        con = _connect()
        try:
            for item in normalized:
                if not item['seq']:
                    item['seq'] = _next_ledger_seq(con, item['writer'])

            is_new_file = not os.path.exists(log_path)
            with open(log_path, 'a', encoding='utf-8') as f:
                for item in normalized:
                    f.write(json.dumps(item, ensure_ascii=False) + '\n')
                f.flush()
                if durable:
                    os.fsync(f.fileno())
            if durable and is_new_file:
                fsync_dir(os.path.dirname(log_path))

            con.executemany('''
                INSERT OR IGNORE INTO ledger_events (
                    event_id, timestamp, action, owner_key, owner_type, owner_id,
                    owner_name, path, size, mtime, file_hash, algorithm,
                    run_id, related_owner_key, related_path, base_snapshot, writer, seq
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', [
                (
                    e['event_id'], e['timestamp'], e['action'], e['owner_key'],
                    e['owner_type'], e['owner_id'], e['owner_name'], e['path'],
                    e['size'], e['mtime'], e['file_hash'], e['algorithm'],
                    e['run_id'], e['related_owner_key'], e['related_path'],
                    e['base_snapshot'], e['writer'], e['seq'],
                )
                for e in normalized
            ])
            st = os.stat(log_path)
            con.execute('''
                INSERT INTO synced_sources (source_key, mtime, size)
                VALUES (?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
            ''', (f'ledger:{os.path.basename(log_path)}', st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


def sync_ledger_from_disk():
    """Ingest ``ledger/ledger_*.jl`` files into SQLite ``ledger_events``."""
    init_db()
    ledger_dir = get_config().ledger_dir
    try:
        names = sorted(
            n for n in os.listdir(ledger_dir)
            if n.startswith(LEDGER_PREFIX) and n.endswith(LEDGER_SUFFIX)
        )
    except OSError:
        return

    with _write_lock:
        con = _connect()
        try:
            for name in names:
                full = os.path.join(ledger_dir, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                key = f'ledger:{name}'
                prev = con.execute(
                    'SELECT mtime, size FROM synced_sources WHERE source_key = ?',
                    (key,),
                ).fetchone()
                if prev and prev['mtime'] == st.st_mtime and prev['size'] == st.st_size:
                    continue

                batch = []
                try:
                    with open(full, 'r', encoding='utf-8') as f:
                        for line in f:
                            if not line.strip():
                                continue
                            try:
                                e = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(e, dict) or not e.get('event_id') or not e.get('owner_key'):
                                continue
                            batch.append((
                                e['event_id'],
                                int(e.get('timestamp') or 0),
                                e.get('action', 'add'),
                                e['owner_key'],
                                e.get('owner_type', 'device'),
                                e.get('owner_id', ''),
                                e.get('owner_name', ''),
                                e.get('path', ''),
                                int(e.get('size') or 0),
                                int(e.get('mtime') or 0),
                                e.get('file_hash'),
                                e.get('algorithm', 'sha256'),
                                e.get('run_id', ''),
                                e.get('related_owner_key', ''),
                                e.get('related_path', ''),
                                e.get('base_snapshot', ''),
                                e.get('writer', ''),
                                int(e.get('seq') or 0),
                            ))
                except OSError:
                    continue
                if batch:
                    con.executemany('''
                        INSERT OR IGNORE INTO ledger_events (
                            event_id, timestamp, action, owner_key, owner_type, owner_id,
                            owner_name, path, size, mtime, file_hash, algorithm,
                            run_id, related_owner_key, related_path, base_snapshot, writer, seq
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', batch)
                con.execute('''
                    INSERT INTO synced_sources (source_key, mtime, size)
                    VALUES (?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET mtime=excluded.mtime, size=excluded.size
                ''', (key, st.st_mtime, st.st_size))
            con.commit()
        finally:
            con.close()


def get_active_snapshot_filename(owner_key):
    """Return the active snapshot filename of ``owner_key`` ('' when none).

    Recorded as ``base_snapshot`` on ledger additions; see ``_LedgerView``.
    """
    init_db()
    con = _connect()
    try:
        row = con.execute(
            'SELECT filename FROM snapshots WHERE owner_key = ? AND is_active = 1 '
            'ORDER BY id DESC LIMIT 1',
            (owner_key,),
        ).fetchone()
        return row['filename'] if row else ''
    finally:
        con.close()


# Ledger overlay: identity- and lineage-based, never clock-based.
#
# Snapshots are the authoritative picture of a location at scan time; ledger
# events describe what fshub itself changed afterwards. Ordering events against
# scans by timestamp breaks under clock skew between machines, 1-second
# resolution, and scans running while files change. So the overlay never
# compares clocks, and every ambiguity resolves towards *fewer* replicas:
# over-counting can make retirement analysis call the last copy redundant,
# while under-counting only costs an extra backup.
#
# * ``remove`` events match by file identity -- location, path, size and either
#   the hash (same algorithm) or an mtime within LEDGER_MTIME_TOLERANCE. The
#   matching snapshot row, ledger addition or folder-backup record is the file
#   that was removed, whatever order the scan and the removal happened in.
# * ``add`` events carry ``base_snapshot``: the location's active snapshot when
#   the file was written. An addition counts only while that snapshot is still
#   active; any newer snapshot of the location is authoritative instead.
# * Several additions for one path under the same base: if one writer made them
#   all, its sequence order decides; additions from different writers cannot be
#   ordered without comparing clocks, so contradicting ones count as nothing.
LEDGER_MTIME_TOLERANCE = 2  # FAT stores mtimes with 2-second resolution


class _LedgerView:
    """Replica overlay of ``ledger_events`` on top of the active snapshots."""

    def __init__(self, con, algorithm='sha256'):
        self.algorithm = algorithm
        self.active = {
            r['owner_key']: r['filename']
            for r in con.execute('SELECT owner_key, filename FROM snapshots WHERE is_active = 1')
        }
        self._removed = {}
        adds = {}
        rows = con.execute(
            '''SELECT action, owner_key, owner_type, owner_id, owner_name, path,
                      size, mtime, file_hash, algorithm, run_id, timestamp, base_snapshot,
                      writer, seq
               FROM ledger_events ORDER BY id'''
        )
        for row in rows:
            ev = dict(row)
            ev['size'] = int(ev['size'] or 0)
            if ev['action'] == 'remove':
                self._removed.setdefault(
                    (ev['owner_key'], ev['path'], ev['size']), [],
                ).append(ev)
            elif ev['action'] == 'add':
                if (ev['base_snapshot'] or '') == self.active.get(ev['owner_key'], ''):
                    adds.setdefault((ev['owner_key'], ev['path']), []).append(ev)

        # (owner_key, path) -> (algorithm, hash) written there after the active
        # snapshot, or None when contradicting additions make it unknown.
        self._rewritten = {}
        # (owner_key, path) -> addition event counted as a live replica.
        self.additions = {}
        for loc, evs in adds.items():
            identities = {(e['algorithm'], e['file_hash'], e['size']) for e in evs}
            writers = {e['writer'] for e in evs}
            if len(identities) == 1:
                ev = evs[-1]
            elif len(writers) == 1 and '' not in writers:
                ev = max(evs, key=lambda e: int(e['seq'] or 0))
            else:
                self._rewritten[loc] = None
                continue
            self._rewritten[loc] = (ev['algorithm'], ev['file_hash'])
            if (
                ev['algorithm'] == algorithm and ev['file_hash']
                and not self.is_removed(loc[0], loc[1], ev['size'], ev['file_hash'], ev['mtime'])
            ):
                self.additions[loc] = ev

    def is_removed(self, owner_key, path, size, file_hash=None, mtime=None, algorithm=None):
        """True when a removal event matches this file's identity."""
        algorithm = algorithm or self.algorithm
        for ev in self._removed.get((owner_key, path, int(size or 0)), ()):
            if file_hash and ev['file_hash'] and ev['algorithm'] == algorithm:
                if ev['file_hash'] == file_hash:
                    return True
                continue  # comparable hashes differ: a different file
            if mtime is not None and abs(int(mtime) - int(ev['mtime'] or 0)) <= LEDGER_MTIME_TOLERANCE:
                return True
        return False

    def snapshot_row_live(self, owner_key, path, size, file_hash, mtime):
        """True when an active-snapshot row still counts as a replica."""
        if self.is_removed(owner_key, path, size, file_hash, mtime):
            return False
        loc = (owner_key, path)
        if loc in self._rewritten:
            # The path was rewritten after this snapshot; the row only stays
            # valid if the rewrite provably put identical content there.
            return self._rewritten[loc] == (self.algorithm, file_hash)
        return True

    def backup_row_live(self, row):
        """False when a folder-backup destination was later moved away."""
        if row['backup_type'] != 'folder' or not row['dest_path']:
            return True
        owner_key = row['target_owner_key'] or row['source_device_id'] or ''
        if not owner_key:
            return True
        return not self.is_removed(owner_key, row['dest_path'], row['size'], row['file_hash'])


def sync_all_auxiliary_sources():
    """Sync hashes, group rules, backup logs, and replica ledger into SQLite."""
    sync_group_rules_from_disk()
    sync_hashes_from_disk()
    sync_backups_from_disk()
    sync_ledger_from_disk()


# --- Analytical queries (Largest files, Diff, Search, Replicas) ------------

def query_largest_files(snapshot_filename, limit=50, offset=0, min_size=0,
                        local_only=True, ext=None, path_prefix=None,
                        filter_in=None, filter_out=None):
    """Return paginated largest files in an indexed snapshot."""
    meta = get_snapshot_meta(snapshot_filename)
    if meta is None:
        return None
    sync_all_auxiliary_sources()

    filter_in = filter_in or []
    filter_out = filter_out or []
    rules_by_group = get_rules_by_group(meta['device_id']) if (filter_in or filter_out) else {}

    where = ['f.snapshot_id = ?']
    params = [meta['id']]
    if local_only:
        where.append("(f.cloud_state IS NULL OR f.cloud_state != 'not_fully_local')")
    if min_size and min_size > 0:
        where.append('f.size >= ?')
        params.append(int(min_size))
    if ext:
        where.append('f.ext = ?')
        params.append(ext.lstrip('.').lower())
    if path_prefix:
        where.append('LOWER(f.full_path) LIKE ?')
        params.append(path_prefix.lower() + '%')

    con = _connect()
    try:
        where_sql = ' AND '.join(where)
        base_select = f'''
            SELECT f.name, f.dir_path, f.full_path, f.ext, f.size,
                   f.ctime, f.mtime, f.atime, f.cloud_state, f.is_hardlink_dup,
                   h.full_hash AS sha256
            FROM files f
            LEFT JOIN file_hashes h
              ON h.device_id = ?
             AND h.full_path = f.full_path
             AND h.size = f.size
             AND h.mtime = COALESCE(f.mtime, 0)
             AND h.algorithm = 'sha256'
            WHERE {where_sql}
            ORDER BY f.size DESC, f.id ASC
        '''

        hash_owner = snapshot_hash_owner(meta)
        if not filter_in and not filter_out:
            rows = con.execute(
                base_select + ' LIMIT ? OFFSET ?',
                [hash_owner, *params, int(limit) + 1, int(offset)],
            ).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            items = [_format_file_row(r, meta) for r in rows]
            if not ext and not path_prefix and (not min_size or min_size <= 0):
                total = meta['local_file_count'] if local_only else meta['file_count']
            elif has_more:
                # Avoid a full-table COUNT(*) scan over millions of rows
                total = offset + len(items) + 1
            else:
                total = offset + len(items)
            return {'total': total, 'has_more': has_more, 'items': items, 'snapshot': snapshot_filename}

        # Group filters require pattern evaluation; stream ordered rows.
        matched = []
        skipped = 0
        total = 0
        for row in con.execute(base_select, [hash_owner, *params]):
            fp = row['full_path']
            if filter_out and item_matches_groups(fp, 'f', rules_by_group, filter_out):
                continue
            if filter_in and not item_matches_groups(fp, 'f', rules_by_group, filter_in):
                continue
            total += 1
            if skipped < offset:
                skipped += 1
                continue
            if len(matched) < limit:
                matched.append(_format_file_row(row, meta))
        return {'total': total, 'items': matched, 'snapshot': snapshot_filename}
    finally:
        con.close()


def _format_file_row(row, meta):
    return {
        'name': row['name'],
        'dir_path': row['dir_path'],
        'full_path': row['full_path'],
        'ext': row['ext'],
        'size': row['size'],
        'size_formatted': format_bytes(row['size']),
        'created': row['ctime'],
        'modified': row['mtime'],
        'accessed': row['atime'],
        'cloud_state': row['cloud_state'],
        'is_hardlink_dup': bool(row['is_hardlink_dup']),
        'sha256': row['sha256'],
        'device_id': meta['device_id'],
        'device_name': meta['device_name'],
        'snapshot': meta['filename'],
    }


def query_largest_dirs(snapshot_filename, limit=50, offset=0, local_only=True,
                       parent_prefix=None, stale_before=None):
    """Return top directories by size (optionally filtered by subtree max_mtime)."""
    meta = get_snapshot_meta(snapshot_filename)
    if meta is None:
        return None
    size_col = 'local_size' if local_only else 'total_size'
    files_col = 'local_files' if local_only else 'total_files'

    where = ['snapshot_id = ?', 'parent_path IS NOT NULL']
    params = [meta['id']]
    if parent_prefix:
        where.append('LOWER(path) LIKE ?')
        params.append(parent_prefix.lower() + '%')
    if stale_before:
        where.append('max_mtime > 0 AND max_mtime <= ?')
        params.append(int(stale_before))

    con = _connect()
    try:
        where_sql = ' AND '.join(where)
        total = con.execute(f'SELECT COUNT(*) FROM dirs WHERE {where_sql}', params).fetchone()[0]
        rows = con.execute(
            f'''SELECT path, parent_path, name, total_size, total_files,
                       local_size, local_files, unique_local_size, max_mtime,
                       direct_files, direct_dirs
                FROM dirs
                WHERE {where_sql}
                ORDER BY {size_col} DESC, id ASC
                LIMIT ? OFFSET ?''',
            [*params, int(limit), int(offset)],
        ).fetchall()
        items = [
            {
                'path': r['path'],
                'parent_path': r['parent_path'],
                'name': r['name'],
                'size': r[size_col],
                'size_formatted': format_bytes(r[size_col]),
                'total_size': r['total_size'],
                'local_size': r['local_size'],
                'unique_local_size': r['unique_local_size'],
                'file_count': r[files_col],
                'max_mtime': r['max_mtime'],
                'direct_files': r['direct_files'],
                'direct_dirs': r['direct_dirs'],
            }
            for r in rows
        ]
        return {'total': total, 'items': items, 'snapshot': snapshot_filename}
    finally:
        con.close()


def diff_snapshots(base_filename, target_filename, path_prefix=None,
                   local_only=False, limit=100, min_delta=0):
    """Compare directory sizes between an older base snapshot and a newer target."""
    base_meta = get_snapshot_meta(base_filename)
    target_meta = get_snapshot_meta(target_filename)
    if base_meta is None or target_meta is None:
        return None

    size_col = 'local_size' if local_only else 'total_size'
    files_col = 'local_files' if local_only else 'total_files'

    con = _connect()
    try:
        def load_map(snap_id):
            if path_prefix:
                rows = con.execute(
                    f'''SELECT path, parent_path, {size_col} AS sz, {files_col} AS cnt, max_mtime
                        FROM dirs WHERE snapshot_id = ? AND parent_path = ?''',
                    (snap_id, path_prefix),
                ).fetchall()
            else:
                rows = con.execute(
                    f'''SELECT path, parent_path, {size_col} AS sz, {files_col} AS cnt, max_mtime
                        FROM dirs WHERE snapshot_id = ?''',
                    (snap_id,),
                ).fetchall()
            return {r['path']: (r['sz'], r['cnt'], r['parent_path'], r['max_mtime']) for r in rows}

        base_map = load_map(base_meta['id'])
        target_map = load_map(target_meta['id'])

        all_paths = set(base_map) | set(target_map)
        changes = []
        for p in all_paths:
            old_sz, old_cnt, old_par, old_mm = base_map.get(p, (0, 0, None, 0))
            new_sz, new_cnt, new_par, new_mm = target_map.get(p, (0, 0, None, 0))
            delta = new_sz - old_sz
            if abs(delta) < min_delta:
                continue
            status = 'changed'
            if p not in base_map:
                status = 'added'
            elif p not in target_map:
                status = 'removed'
            changes.append({
                'path': p,
                'parent_path': new_par if new_par is not None else old_par,
                'status': status,
                'old_size': old_sz,
                'new_size': new_sz,
                'delta_size': delta,
                'old_size_formatted': format_bytes(old_sz),
                'new_size_formatted': format_bytes(new_sz),
                'delta_formatted': ('+' if delta >= 0 else '-') + format_bytes(abs(delta)),
                'old_files': old_cnt,
                'new_files': new_cnt,
                'delta_files': new_cnt - old_cnt,
                'max_mtime': new_mm or old_mm,
            })

        grown = sorted((c for c in changes if c['delta_size'] > 0),
                       key=lambda c: c['delta_size'], reverse=True)[:limit]
        shrunk = sorted((c for c in changes if c['delta_size'] < 0),
                        key=lambda c: c['delta_size'])[:limit]

        return {
            'base': base_meta,
            'target': target_meta,
            'net_delta': (target_meta[size_col] if size_col in target_meta else target_meta['total_size'])
                         - (base_meta[size_col] if size_col in base_meta else base_meta['total_size']),
            'grown': grown,
            'shrunk': shrunk,
        }
    finally:
        con.close()


def search_indexed(query='', snapshots=None, device_ids=None, ext=None,
                   min_size=None, max_size=None, mtime_after=None, mtime_before=None,
                   file_hash=None, local_only=False, active_only=False,
                   limit=200, offset=0):
    """Rich cross-device search over indexed snapshots in SQLite."""
    init_db()
    sync_all_auxiliary_sources()

    con = _connect()
    try:
        where = ['1=1']
        params = []

        if snapshots:
            placeholders = ','.join('?' for _ in snapshots)
            where.append(f's.filename IN ({placeholders})')
            params.extend(snapshots)
        elif active_only:
            where.append('s.is_active = 1')

        if device_ids:
            placeholders = ','.join('?' for _ in device_ids)
            where.append(f's.device_id IN ({placeholders})')
            params.extend(device_ids)

        if query:
            q = query.strip()
            if q.lower().startswith('ends:'):
                term = q[5:]
                where.append('LOWER(f.name) LIKE ?')
                params.append('%' + term.lower())
            elif q.lower().startswith('starts:'):
                term = q[7:]
                where.append('LOWER(f.name) LIKE ?')
                params.append(term.lower() + '%')
            elif q.lower().startswith('path:'):
                term = q[5:]
                where.append('LOWER(f.full_path) LIKE ?')
                params.append('%' + term.lower() + '%')
            else:
                where.append('LOWER(f.name) LIKE ?')
                params.append('%' + q.lower() + '%')

        if ext:
            where.append('f.ext = ?')
            params.append(ext.lstrip('.').lower())
        if min_size is not None:
            where.append('f.size >= ?')
            params.append(int(min_size))
        if max_size is not None:
            where.append('f.size <= ?')
            params.append(int(max_size))
        if mtime_after is not None:
            where.append('f.mtime >= ?')
            params.append(int(mtime_after))
        if mtime_before is not None:
            where.append('f.mtime <= ?')
            params.append(int(mtime_before))
        if local_only:
            where.append("(f.cloud_state IS NULL OR f.cloud_state != 'not_fully_local')")
        if file_hash:
            where.append('h.full_hash = ?')
            params.append(file_hash.strip().lower())

        where_sql = ' AND '.join(where)
        sql = f'''
            SELECT f.name, f.dir_path, f.full_path, f.ext, f.size,
                   f.ctime, f.mtime, f.atime, f.cloud_state,
                   s.filename AS snapshot, s.owner_key, s.device_id, s.device_name,
                   s.media_id, s.media_name, s.os_name,
                   h.full_hash AS sha256
            FROM files f
            JOIN snapshots s ON s.id = f.snapshot_id
            LEFT JOIN file_hashes h
              ON h.device_id = s.hash_owner
             AND h.full_path = f.full_path
             AND h.size = f.size
             AND h.mtime = COALESCE(f.mtime, 0)
             AND h.algorithm = 'sha256'
            WHERE {where_sql}
            ORDER BY f.size DESC, f.id ASC
            LIMIT ? OFFSET ?
        '''
        rows = con.execute(sql, [*params, int(limit) + 1, int(offset)]).fetchall()
        truncated = len(rows) > limit
        rows = rows[:limit]

        # Collect replica counts for any returned hashes in one query
        hashes = {r['sha256'] for r in rows if r['sha256']}
        replica_counts = _replica_counts_for_hashes(con, hashes) if hashes else {}

        from .api.explorer import to_web_path
        results = []
        for r in rows:
            web_dir = to_web_path(r['dir_path'], r['os_name'])
            results.append({
                'type': 'file',
                'name': r['name'],
                'path': web_dir,
                'full_path': r['full_path'],
                'ext': r['ext'],
                'size': r['size'],
                'size_formatted': format_bytes(r['size']),
                'timestamps': [r['ctime'], r['mtime'], r['atime']],
                'modified': r['mtime'],
                'cloud_state': r['cloud_state'],
                'snapshot': r['snapshot'],
                'device_id': r['device_id'],
                'device_name': r['device_name'],
                'media_name': r['media_name'],
                'sha256': r['sha256'],
                'replica_devices': replica_counts.get(r['sha256'], 0) if r['sha256'] else None,
            })

        return {
            'results': results,
            'count': len(results),
            'truncated': truncated,
            'limit': limit,
        }
    finally:
        con.close()


def _replica_counts_for_hashes(con, hashes, algorithm='sha256'):
    """Return ``{hash: distinct_location_count}`` across active snapshots, ledger, and backups."""
    if not hashes:
        return {}
    placeholders = ','.join('?' for _ in hashes)
    locs = {h: set() for h in hashes}

    view = _LedgerView(con, algorithm=algorithm)

    snap_rows = con.execute(
        f'''SELECT h.full_hash, s.owner_key, f.full_path, f.size, f.mtime
            FROM files f
            JOIN snapshots s ON s.id = f.snapshot_id AND s.is_active = 1
            JOIN file_hashes h
              ON h.device_id = s.hash_owner
             AND h.full_path = f.full_path
             AND h.size = f.size
             AND h.mtime = COALESCE(f.mtime, 0)
             AND h.algorithm = ?
            WHERE h.full_hash IN ({placeholders})''',
        [algorithm, *hashes],
    ).fetchall()
    for r in snap_rows:
        if view.snapshot_row_live(r['owner_key'], r['full_path'], r['size'],
                                  r['full_hash'], r['mtime']):
            locs[r['full_hash']].add(('owner', r['owner_key']))

    for (owner_key, _path), ev in view.additions.items():
        if ev['file_hash'] in locs:
            locs[ev['file_hash']].add(('owner', owner_key))

    # Folder transfers targeting a registered portable medium are tracked authoritatively
    # by snapshots + ledger_events above; backup_copies covers ZIP archives and
    # non-media folder targets so there is one source of truth per medium.
    bak_rows = con.execute(
        f'''SELECT file_hash, target_name, target_path, backup_type, target_owner_key,
                   source_device_id, dest_path, size, backed_up_at
            FROM backup_copies
            WHERE algorithm = ? AND file_hash IN ({placeholders})
              AND NOT (backup_type = 'folder' AND target_media_id != '')''',
        [algorithm, *hashes],
    ).fetchall()
    for r in bak_rows:
        if not view.backup_row_live(r):
            continue
        locs[r['file_hash']].add(('backup', r['target_name'], r['target_path']))

    return {h: len(v) for h, v in locs.items()}


def query_hash_replicas(file_hash, algorithm='sha256'):
    """Return every known live copy of ``file_hash`` across snapshots, ledger, and backups."""
    init_db()
    sync_all_auxiliary_sources()
    con = _connect()
    try:
        view = _LedgerView(con, algorithm=algorithm)

        raw_snap_copies = [dict(r) for r in con.execute(
            '''SELECT s.owner_key, s.device_id, s.device_name, s.media_id, s.media_name,
                      s.filename AS snapshot, s.os_name, s.scan_finish,
                      f.full_path, f.dir_path, f.name, f.size, f.mtime, f.cloud_state
               FROM files f
               JOIN snapshots s ON s.id = f.snapshot_id AND s.is_active = 1
               JOIN file_hashes h
                 ON h.device_id = s.hash_owner
                AND h.full_path = f.full_path
                AND h.size = f.size
                AND h.mtime = COALESCE(f.mtime, 0)
                AND h.algorithm = ?
               WHERE h.full_hash = ?
               ORDER BY s.device_name, f.full_path''',
            (algorithm, file_hash),
        ).fetchall()]

        snap_copies = []
        seen_owner_paths = set()
        for c in raw_snap_copies:
            owner_key = c['owner_key']
            if not view.snapshot_row_live(owner_key, c['full_path'], c['size'],
                                          file_hash, c['mtime']):
                continue
            snap_copies.append(c)
            seen_owner_paths.add((owner_key, c['full_path']))

        # Ledger additions made on top of the owner's still-active snapshot
        # (or on a medium that has not been scanned yet).
        ledger_copies = []
        for (owner_key, path), ev in view.additions.items():
            if ev['file_hash'] != file_hash:
                continue
            if (owner_key, path) in seen_owner_paths:
                continue
            ledger_copies.append({
                'owner_key': owner_key,
                'owner_type': ev['owner_type'],
                'owner_id': ev['owner_id'],
                'owner_name': ev['owner_name'],
                'media_id': ev['owner_id'] if ev['owner_type'] == 'media' else '',
                'media_name': ev['owner_name'] if ev['owner_type'] == 'media' else '',
                'device_id': ev['owner_id'] if ev['owner_type'] == 'device' else '',
                'device_name': ev['owner_name'] if ev['owner_type'] == 'device' else '',
                'full_path': path,
                'size': ev['size'],
                'mtime': ev['mtime'],
                'timestamp': ev['timestamp'],
                'run_id': ev['run_id'],
            })
            seen_owner_paths.add((owner_key, path))

        # Only include non-media folder backups and ZIP archives in backup_copies;
        # registered portable media folder copies are tracked via snapshots + ledger_events.
        raw_backup_copies = con.execute(
            '''SELECT run_id, backup_name, target_name, target_media_id, target_owner_key,
                      target_path, backup_type, source_device_id, src_path, dest_path,
                      dest_rel_path, size, file_hash, backed_up_at
               FROM backup_copies
               WHERE algorithm = ? AND file_hash = ?
                 AND NOT (backup_type = 'folder' AND target_media_id != '')
               ORDER BY backed_up_at DESC''',
            (algorithm, file_hash),
        ).fetchall()
        backup_copies = [dict(r) for r in raw_backup_copies if view.backup_row_live(r)]

        distinct_locations = set()
        for c in snap_copies:
            distinct_locations.add(('owner', c['owner_key']))
        for lc in ledger_copies:
            distinct_locations.add(('owner', lc['owner_key']))
        for b in backup_copies:
            distinct_locations.add(('backup', b['target_name'], b['target_path']))

        return {
            'hash': file_hash,
            'algorithm': algorithm,
            'location_count': len(distinct_locations),
            'snapshot_copies': snap_copies,
            'ledger_copies': ledger_copies,
            'backup_copies': backup_copies,
        }
    finally:
        con.close()


def query_duplicates_indexed(scope='all', snapshot_filename=None, min_size=1,
                             algorithm='sha256', limit=100, offset=0):
    """Query persisted hash duplicates within one snapshot or across all active devices."""
    init_db()
    sync_all_auxiliary_sources()
    con = _connect()
    try:
        if scope == 'snapshot' and snapshot_filename:
            meta = get_snapshot_meta(snapshot_filename)
            if meta is None:
                return None
            rows = con.execute(
                '''SELECT h.full_hash AS file_hash, MAX(f.size) AS size,
                          COUNT(*) AS copy_count,
                          COUNT(DISTINCT s.owner_key) AS location_count
                   FROM files f
                   JOIN snapshots s ON s.id = f.snapshot_id
                   JOIN file_hashes h
                     ON h.device_id = s.hash_owner
                    AND h.full_path = f.full_path
                    AND h.size = f.size
                    AND h.mtime = COALESCE(f.mtime, 0)
                    AND h.algorithm = ?
                   WHERE s.id = ? AND f.size >= ? AND f.is_hardlink_dup = 0
                   GROUP BY h.full_hash
                   HAVING COUNT(*) > 1
                   ORDER BY (MAX(f.size) * (COUNT(*) - 1)) DESC
                   LIMIT ? OFFSET ?''',
                (algorithm, meta['id'], int(min_size), int(limit), int(offset)),
            ).fetchall()
        else:
            rows = con.execute(
                '''SELECT h.full_hash AS file_hash, MAX(f.size) AS size,
                          COUNT(*) AS copy_count,
                          COUNT(DISTINCT s.owner_key) AS location_count
                   FROM files f
                   JOIN snapshots s ON s.id = f.snapshot_id AND s.is_active = 1
                   JOIN file_hashes h
                     ON h.device_id = s.hash_owner
                    AND h.full_path = f.full_path
                    AND h.size = f.size
                    AND h.mtime = COALESCE(f.mtime, 0)
                    AND h.algorithm = ?
                   WHERE f.size >= ? AND f.is_hardlink_dup = 0
                   GROUP BY h.full_hash
                   HAVING COUNT(*) > 1
                   ORDER BY (MAX(f.size) * (COUNT(*) - 1)) DESC
                   LIMIT ? OFFSET ?''',
                (algorithm, int(min_size), int(limit), int(offset)),
            ).fetchall()

        groups = []
        total_reclaimable = 0
        for r in rows:
            fh = r['file_hash']
            sz = r['size'] or 0
            reclaimable = sz * max(0, r['copy_count'] - 1)
            total_reclaimable += reclaimable

            if scope == 'snapshot' and snapshot_filename:
                copies = [dict(c) for c in con.execute(
                    '''SELECT s.owner_key, s.device_id, s.device_name, s.media_id, s.media_name,
                              s.filename AS snapshot, f.full_path, f.name, f.size, f.mtime, f.cloud_state
                       FROM files f
                       JOIN snapshots s ON s.id = f.snapshot_id
                       JOIN file_hashes h
                         ON h.device_id = s.hash_owner
                        AND h.full_path = f.full_path
                        AND h.size = f.size
                        AND h.mtime = COALESCE(f.mtime, 0)
                        AND h.algorithm = ?
                       WHERE s.filename = ? AND h.full_hash = ? AND f.is_hardlink_dup = 0
                       ORDER BY f.full_path''',
                    (algorithm, snapshot_filename, fh),
                ).fetchall()]
            else:
                copies = [dict(c) for c in con.execute(
                    '''SELECT s.owner_key, s.device_id, s.device_name, s.media_id, s.media_name,
                              s.filename AS snapshot, f.full_path, f.name, f.size, f.mtime, f.cloud_state
                       FROM files f
                       JOIN snapshots s ON s.id = f.snapshot_id AND s.is_active = 1
                       JOIN file_hashes h
                         ON h.device_id = s.hash_owner
                        AND h.full_path = f.full_path
                        AND h.size = f.size
                        AND h.mtime = COALESCE(f.mtime, 0)
                        AND h.algorithm = ?
                       WHERE h.full_hash = ? AND f.is_hardlink_dup = 0
                       ORDER BY s.device_name, f.full_path''',
                    (algorithm, fh),
                ).fetchall()]

            groups.append({
                'hash': fh,
                'size': sz,
                'size_formatted': format_bytes(sz),
                'count': r['copy_count'],
                'location_count': r['location_count'],
                'reclaimable_bytes': reclaimable,
                'reclaimable_formatted': format_bytes(reclaimable),
                'files': copies,
            })

        return {
            'scope': scope,
            'algorithm': algorithm,
            'groups': groups,
            'total_reclaimable_bytes': total_reclaimable,
            'total_reclaimable_formatted': format_bytes(total_reclaimable),
        }
    finally:
        con.close()


def analyze_retirement(snapshot_filename, filter_in=None, filter_out=None,
                       exclude_device_ids=None, algorithm='sha256',
                       local_only=True):
    """Classify a snapshot's files for safe device retirement / risk auditing.

    Returns counts and file lists for:
    - ``unhashed``: no persisted hash yet (must be hashed before skipping)
    - ``unique``: hashed, but NO copy exists on any other active device/media or backup
    - ``redundant``: hashed, and at least one copy already exists elsewhere
    """
    meta = get_snapshot_meta(snapshot_filename)
    if meta is None:
        return None
    sync_all_auxiliary_sources()

    filter_in = filter_in or []
    filter_out = filter_out or []
    source_owner_key = meta.get('owner_key') or owner_key_for_snapshot(
        meta['device_id'], meta.get('media_id', ''),
    )
    source_hash_owner = snapshot_hash_owner(meta)
    exclude_owners = set(exclude_device_ids or [])
    exclude_owners.add(source_owner_key)
    rules_by_group = get_rules_by_group(meta['device_id']) if (filter_in or filter_out) else {}

    con = _connect()
    try:
        view = _LedgerView(con, algorithm=algorithm)
        other_locations = {}

        snap_rows = con.execute(
            '''SELECT h.full_hash, s.owner_key, f.size, f.mtime,
                      s.device_id, s.device_name, s.media_id, s.media_name, f.full_path
               FROM files f
               JOIN snapshots s ON s.id = f.snapshot_id AND s.is_active = 1
               JOIN file_hashes h
                 ON h.device_id = s.hash_owner
                AND h.full_path = f.full_path
                AND h.size = f.size
                AND h.mtime = COALESCE(f.mtime, 0)
                AND h.algorithm = ?
               WHERE s.id != ?''',
            (algorithm, meta['id']),
        ).fetchall()
        for r in snap_rows:
            if r['owner_key'] in exclude_owners:
                continue
            if not view.snapshot_row_live(r['owner_key'], r['full_path'], r['size'],
                                          r['full_hash'], r['mtime']):
                continue
            other_locations.setdefault(r['full_hash'], []).append({
                'kind': 'media' if r['media_id'] else 'device',
                'owner_key': r['owner_key'],
                'device_id': r['device_id'],
                'device_name': r['device_name'],
                'media_id': r['media_id'],
                'media_name': r['media_name'],
                'path': r['full_path'],
            })

        # Ledger additions on other owners made on top of their active snapshot
        for (owner_key, path), ev in view.additions.items():
            if owner_key in exclude_owners:
                continue
            other_locations.setdefault(ev['file_hash'], []).append({
                'kind': ev['owner_type'],
                'owner_key': owner_key,
                'media_id': ev['owner_id'] if ev['owner_type'] == 'media' else '',
                'media_name': ev['owner_name'] if ev['owner_type'] == 'media' else '',
                'device_name': ev['owner_name'] if ev['owner_type'] == 'device' else '',
                'path': path,
            })

        bak_rows = con.execute(
            '''SELECT file_hash, backup_name, target_name, target_media_id, target_owner_key,
                      target_path, backup_type, source_device_id, dest_path,
                      dest_rel_path, size, backed_up_at
               FROM backup_copies
               WHERE algorithm = ? AND file_hash IS NOT NULL
                 AND NOT (backup_type = 'folder' AND target_media_id != '')''',
            (algorithm,),
        ).fetchall()
        for r in bak_rows:
            if not view.backup_row_live(r):
                continue
            other_locations.setdefault(r['file_hash'], []).append({
                'kind': 'backup',
                'target_name': r['target_name'],
                'target_media_id': r['target_media_id'],
                'backup_name': r['backup_name'],
                'path': r['dest_rel_path'] or r['dest_path'],
            })

        where = ['f.snapshot_id = ?']
        params = [meta['id']]
        if local_only:
            where.append("(f.cloud_state IS NULL OR f.cloud_state != 'not_fully_local')")

        rows = con.execute(
            f'''SELECT f.name, f.dir_path, f.full_path, f.size, f.ctime, f.mtime,
                       f.cloud_state, h.full_hash AS file_hash
                FROM files f
                LEFT JOIN file_hashes h
                  ON h.device_id = ?
                 AND h.full_path = f.full_path
                 AND h.size = f.size
                 AND h.mtime = COALESCE(f.mtime, 0)
                 AND h.algorithm = ?
                WHERE {' AND '.join(where)}
                ORDER BY f.size DESC, f.id ASC''',
            [source_hash_owner, algorithm, *params],
        ).fetchall()

        unhashed = []
        unique = []
        redundant = []
        summary = {
            'total_files': 0, 'total_size': 0,
            'unhashed_files': 0, 'unhashed_size': 0,
            'unique_files': 0, 'unique_size': 0,
            'redundant_files': 0, 'redundant_size': 0,
        }

        for r in rows:
            fp = r['full_path']
            # Removals only lower *replica counts* elsewhere. They never drop rows
            # from this list: a file restored to its old path with identical content
            # would otherwise be omitted here and from skip_existing_replicas backups.
            # A file that really was moved away is listed as redundant (its content
            # now lives at the destination), which is harmless.
            if filter_out and item_matches_groups(fp, 'f', rules_by_group, filter_out):
                continue
            if filter_in and not item_matches_groups(fp, 'f', rules_by_group, filter_in):
                continue

            sz = r['size'] or 0
            summary['total_files'] += 1
            summary['total_size'] += sz
            item = {
                'name': r['name'],
                'full_path': fp,
                'size': sz,
                'size_formatted': format_bytes(sz),
                'modified': r['mtime'],
                'cloud_state': r['cloud_state'],
                'hash': r['file_hash'],
            }
            if not r['file_hash']:
                summary['unhashed_files'] += 1
                summary['unhashed_size'] += sz
                unhashed.append(item)
            elif r['file_hash'] in other_locations:
                summary['redundant_files'] += 1
                summary['redundant_size'] += sz
                item['other_copies'] = other_locations[r['file_hash']][:5]
                redundant.append(item)
            else:
                summary['unique_files'] += 1
                summary['unique_size'] += sz
                unique.append(item)

        for key in ('total_size', 'unhashed_size', 'unique_size', 'redundant_size'):
            summary[key + '_formatted'] = format_bytes(summary[key])

        return {
            'snapshot': meta,
            'algorithm': algorithm,
            'summary': summary,
            'unique': unique,
            'redundant': redundant,
            'unhashed': unhashed,
        }
    finally:
        con.close()


def list_backup_runs():
    """Return summary of persisted backup runs from ``backups/*.jl``."""
    sync_backups_from_disk()
    backup_dir = get_config().backup_log_dir
    runs = []
    try:
        names = sorted(
            (n for n in os.listdir(backup_dir) if n.endswith('.jl')),
            reverse=True,
        )
    except OSError:
        return []

    for name in names:
        full = os.path.join(backup_dir, name)
        try:
            with open(full, 'r', encoding='utf-8') as f:
                first = f.readline().strip()
                if not first:
                    continue
                meta = json.loads(first)
                if not isinstance(meta, dict):
                    continue
                copied = 0
                failed = 0
                skipped = 0
                total_bytes = 0
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    act = rec.get('action')
                    if act == 'backup' and rec.get('result') == 'success':
                        copied += 1
                        total_bytes += int(rec.get('filesize') or 0)
                    elif act == 'skipped_duplicate':
                        skipped += 1
                    elif act == 'failed':
                        failed += 1
                runs.append({
                    'log_file': name,
                    'run_id': meta.get('run_id', name),
                    'backup_name': meta.get('backup_name', 'backup'),
                    'backup_target_name': meta.get('backup_target_name', 'backup_target'),
                    'backup_type': meta.get('backup_type', 'folder'),
                    'target_path': meta.get('target_path', ''),
                    'snapshot': meta.get('snapshot', ''),
                    'timestamp': meta.get('timestamp', 0),
                    'copied_files': copied,
                    'skipped_duplicates': skipped,
                    'failed_files': failed,
                    'total_bytes': total_bytes,
                    'total_bytes_formatted': format_bytes(total_bytes),
                })
        except (OSError, ValueError):
            continue

    runs.sort(key=lambda r: r['timestamp'], reverse=True)
    return runs


def get_hash_coverage_stats(algorithm='sha256'):
    """Return per-active-snapshot hash coverage statistics."""
    init_db()
    sync_all_auxiliary_sources()
    con = _connect()
    try:
        rows = con.execute(
            '''SELECT s.id, s.filename, s.device_id, s.device_name,
                      s.media_id, s.media_name, s.local_file_count, s.local_size,
                      s.file_count, s.total_size, s.scan_finish,
                      COUNT(h.full_hash) AS hashed_files,
                      COALESCE(SUM(CASE WHEN h.full_hash IS NOT NULL THEN f.size ELSE 0 END), 0) AS hashed_size
               FROM snapshots s
               LEFT JOIN files f
                 ON f.snapshot_id = s.id
                AND (f.cloud_state IS NULL OR f.cloud_state != 'not_fully_local')
               LEFT JOIN file_hashes h
                 ON h.device_id = s.hash_owner
                AND h.full_path = f.full_path
                AND h.size = f.size
                AND h.mtime = COALESCE(f.mtime, 0)
                AND h.algorithm = ?
               WHERE s.is_active = 1
               GROUP BY s.id
               ORDER BY s.scan_finish DESC''',
            (algorithm,),
        ).fetchall()
        return [
            {
                'filename': r['filename'],
                'device_id': r['device_id'],
                'device_name': r['device_name'],
                'media_id': r['media_id'],
                'media_name': r['media_name'],
                'local_file_count': r['local_file_count'],
                'local_size': r['local_size'],
                'local_size_formatted': format_bytes(r['local_size']),
                'hashed_files': r['hashed_files'],
                'hashed_size': r['hashed_size'],
                'hashed_size_formatted': format_bytes(r['hashed_size']),
                'scan_finish': r['scan_finish'],
            }
            for r in rows
        ]
    finally:
        con.close()
