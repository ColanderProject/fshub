"""File explorer & analytics API endpoints.

Snapshots are indexed into the derived local SQLite database (``index_db``)
rather than held permanently in RAM, while running scans expose a live
in-memory BFS tree (``live:<scan_id>``) so users can browse directories as
they are discovered.
"""

import json
import os
import threading
from datetime import datetime

from flask import Blueprint, jsonify, request

from ..config import get_config
from .. import index_db
from ..utils import (
    UnsafePathError,
    format_bytes,
    join_snapshot_path,
    safe_join,
)
from . import json_body, validate_group_filters

explorer_bp = Blueprint('explorer_bp', __name__)

SNAPSHOT_PREFIX = 'snapshot_'
SNAPSHOT_SUFFIX = '.jsonl.gz'
INDEX_SUFFIX = '_index.jsonl.gz'
LIVE_PREFIX = 'live:'

# Running live scans exposed to Explorer as "live:<scan_id>"
live_scans = {}
live_scans_lock = threading.RLock()


def register_live_scan(scan_id, live_tree, counters):
    with live_scans_lock:
        live_scans[f'{LIVE_PREFIX}{scan_id}'] = {
            'scan_id': scan_id,
            'tree': live_tree,
            'counters': counters,
        }


def unregister_live_scan(scan_id):
    with live_scans_lock:
        live_scans.pop(f'{LIVE_PREFIX}{scan_id}', None)


def get_live_scan(virtual_name):
    with live_scans_lock:
        return live_scans.get(virtual_name)


def list_snapshot_files(snapshot_dir):
    """List snapshot files, tolerating a missing data directory."""
    try:
        entries = os.listdir(snapshot_dir)
    except OSError:
        return []
    return sorted(
        f for f in entries
        if f.startswith(SNAPSHOT_PREFIX) and f.endswith(SNAPSHOT_SUFFIX)
    )


def snapshot_path(snapshot_filename):
    """Resolve a snapshot filename to a path inside the snapshot directory."""
    if not snapshot_filename.endswith(SNAPSHOT_SUFFIX):
        raise UnsafePathError(f'Invalid snapshot name: {snapshot_filename!r}')
    return safe_join(get_config().snapshot_dir, snapshot_filename, what='snapshot name')


def get_snapshot_os(snapshot_filename):
    """Return the OS a snapshot was captured on, if known."""
    live = get_live_scan(snapshot_filename)
    if live is not None:
        return live['tree'].os_name
    meta = index_db.get_snapshot_meta(snapshot_filename)
    return meta['os_name'] if meta else None


def get_snapshot_device_id(snapshot_filename):
    """Return the device_id that owns a snapshot (or live scan)."""
    live = get_live_scan(snapshot_filename)
    if live is not None:
        return live['tree'].device_info.get('thumbprint') or 'unknown'
    meta = index_db.get_snapshot_meta(snapshot_filename)
    return meta['device_id'] if meta else None


def is_snapshot_available(snapshot_filename):
    """True if the snapshot is indexed in SQLite or is an active live scan."""
    if get_live_scan(snapshot_filename) is not None:
        return True
    return index_db.is_snapshot_indexed(snapshot_filename)


def to_web_path(path, snapshot_os):
    """Normalize a snapshot path for display/navigation in the browser."""
    if snapshot_os != 'Windows':
        return path

    if len(path) >= 2 and path[1] == ':':
        if path.rstrip('\\/') == path[:2]:
            return '/' + path[:2]
        return '/' + path.replace('\\', '/').rstrip('/')
    return path


def from_web_path(path, snapshot_os):
    """Inverse of to_web_path: turn a UI path back into a snapshot path."""
    if snapshot_os != 'Windows':
        return path

    lookup_path = path
    if lookup_path.startswith('/') and len(lookup_path) >= 3 and lookup_path[2] == ':':
        lookup_path = lookup_path[1:]

    if len(lookup_path) >= 2 and lookup_path[1] == ':':
        lookup_path = lookup_path.replace('/', '\\')
        while '\\\\' in lookup_path:
            lookup_path = lookup_path.replace('\\\\', '\\')
        if len(lookup_path) == 2:
            lookup_path += '\\'

    return lookup_path


def load_snapshot_file(snapshot_filename):
    """Index a snapshot file into the local SQLite database."""
    return index_db.index_snapshot_file(snapshot_filename)


def get_snapshot_info(snapshot_filename):
    """Get summary stats for an indexed snapshot."""
    meta = index_db.get_snapshot_meta(snapshot_filename)
    if meta is None:
        return None
    return {
        'path_count': meta['dir_count'],
        'total_files': meta['file_count'],
        'total_dirs': max(0, meta['dir_count'] - 1) if meta['dir_count'] else 0,
        'total_size': meta['total_size'],
        'total_size_formatted': format_bytes(meta['total_size']),
        'local_files': meta['local_file_count'],
        'local_size': meta['local_size'],
        'local_size_formatted': format_bytes(meta['local_size']),
        'unique_local_size': meta['unique_local_size'],
        'unique_local_size_formatted': format_bytes(meta['unique_local_size']),
        'root_path': meta['root_path'],
        'device_id': meta['device_id'],
        'device_name': meta['device_name'],
        'os_name': meta['os_name'],
        'is_active': bool(meta['is_active']),
    }


def get_filtered_files(snapshot_filename, filter_in, filter_out,
                       local_only=False, min_size=0):
    """Return files matching group rules for an indexed snapshot."""
    return index_db.filter_snapshot_files_indexed(
        snapshot_filename,
        filter_in or [],
        filter_out or [],
        local_only=local_only,
        min_size=min_size,
    )


@explorer_bp.route('/api/v1/load_snapshot', methods=['POST'])
def load_snapshot():
    """Index a snapshot file into the local SQLite database."""
    data = json_body()
    snapshot_filename = data.get('filename', '')

    if not isinstance(snapshot_filename, str) or not snapshot_filename:
        return jsonify({'error': 'Snapshot filename must be a non-empty string'}), 400

    try:
        success = load_snapshot_file(snapshot_filename)
    except UnsafePathError as e:
        return jsonify({'error': str(e)}), 400
    except (OSError, EOFError, ValueError, TypeError, KeyError) as e:
        return jsonify({'error': f'Invalid snapshot file: {e}'}), 400

    if not success:
        return jsonify({'error': f'Failed to load snapshot: {snapshot_filename}'}), 400

    return jsonify({
        'success': True,
        'message': f'Snapshot {snapshot_filename} indexed successfully',
        'snapshot_info': get_snapshot_info(snapshot_filename),
    })


@explorer_bp.route('/api/v1/load_snapshot/status', methods=['GET'])
def get_load_snapshot_status():
    """Return current progress for indexing/loading a snapshot."""
    snapshot_filename = request.args.get('filename', '')
    if not snapshot_filename:
        return jsonify({'error': 'Snapshot filename is required'}), 400

    state = index_db.get_index_progress(snapshot_filename)
    if state is not None:
        return jsonify(state)

    meta = index_db.get_snapshot_meta(snapshot_filename)
    if meta is not None:
        total = meta['dir_count']
        return jsonify({
            'filename': snapshot_filename,
            'status': 'completed',
            'stage': 'completed',
            'loaded_lines': total,
            'total_lines': total,
            'progress': 100,
            'error': None,
        })

    return jsonify({
        'filename': snapshot_filename,
        'status': 'idle',
        'stage': 'idle',
        'loaded_lines': 0,
        'total_lines': None,
        'progress': 0,
        'error': None,
    })


@explorer_bp.route('/api/v1/unload_snapshot', methods=['POST'])
def unload_snapshot():
    """Remove a snapshot from the local SQLite index (does not delete the file)."""
    data = json_body()
    snapshot_filename = data.get('filename', '')
    if not isinstance(snapshot_filename, str) or not snapshot_filename:
        return jsonify({'error': 'Snapshot filename must be a non-empty string'}), 400

    if index_db.remove_snapshot_from_index(snapshot_filename):
        return jsonify({'success': True})
    return jsonify({'error': 'Snapshot not loaded'}), 400


@explorer_bp.route('/api/v1/snapshots/set_active', methods=['POST'])
def set_active_snapshot_endpoint():
    """Set a snapshot as the active snapshot for its (device, media)."""
    data = json_body()
    snapshot_filename = data.get('filename', '')
    if not isinstance(snapshot_filename, str) or not snapshot_filename:
        return jsonify({'error': 'Snapshot filename must be a non-empty string'}), 400

    if not index_db.set_active_snapshot(snapshot_filename):
        return jsonify({'error': 'Snapshot not indexed'}), 404
    return jsonify({'success': True})


@explorer_bp.route('/api/v1/snapshots', methods=['GET'])
def get_snapshots():
    """List live running scans first, followed by all snapshot files on disk."""
    snapshot_dir = get_config().snapshot_dir
    indexed = index_db.get_indexed_snapshots()

    available_snapshots = []

    with live_scans_lock:
        for vname, entry in live_scans.items():
            tree = entry['tree']
            counters = entry['counters']
            available_snapshots.append({
                'filename': vname,
                'scan_id': entry['scan_id'],
                'scanning': True,
                'loaded': True,
                'is_active': False,
                'path': tree.scan_path,
                'size': counters.get('scanned_size', 0),
                'file_count': counters.get('scanned_count', 0),
                'dir_count': counters.get('scanned_dirs', len(tree.records)),
                'current_path': counters.get('current_path', tree.scan_path),
                'device_id': tree.device_info.get('thumbprint', ''),
                'device_name': tree.device_info.get('device_name', ''),
                'media_id': tree.media_id,
                'media_name': tree.media_name,
                'timestamp': tree.start_time,
                'modified': datetime.fromtimestamp(tree.start_time).isoformat(),
            })

    file_items = []
    for file in list_snapshot_files(snapshot_dir):
        filepath = os.path.join(snapshot_dir, file)
        try:
            stat = os.stat(filepath)
        except OSError:
            continue

        timestamp, expected_lines = index_db.parse_snapshot_filename_meta(file)
        meta = indexed.get(file)
        item = {
            'filename': file,
            'scanning': False,
            'size': stat.st_size,
            'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
            'loaded': meta is not None,
            'indexed': meta is not None,
            'timestamp': timestamp,
            'expected_dirs': expected_lines,
        }
        if meta is not None:
            item.update({
                'device_id': meta['device_id'],
                'device_name': meta['device_name'],
                'media_id': meta['media_id'],
                'media_name': meta['media_name'],
                'os_name': meta['os_name'],
                'root_path': meta['root_path'],
                'dir_count': meta['dir_count'],
                'file_count': meta['file_count'],
                'total_size': meta['total_size'],
                'local_size': meta['local_size'],
                'unique_local_size': meta['unique_local_size'],
                'is_active': bool(meta['is_active']),
            })
        file_items.append(item)

    file_items.sort(key=lambda x: x['timestamp'], reverse=True)
    available_snapshots.extend(file_items)

    return jsonify({'snapshots': available_snapshots})


def _format_live_path_response(live_entry, path=None, index=None):
    tree = live_entry['tree']
    counters = live_entry['counters']
    snapshot_os = tree.os_name

    lookup_path = from_web_path(path, snapshot_os) if path is not None else None
    rec = tree.get_record(path=lookup_path, index=index)
    if rec is None:
        return None

    files = []
    for i, fname in enumerate(rec['f']):
        sz = rec['s'][i] if i < len(rec['s']) else 0
        ts = rec['t'][i] if i < len(rec['t']) and rec['t'][i] else [None, None, None]
        cs = rec['c'][i] if i < len(rec['c']) else None
        files.append({
            'name': fname,
            'size': sz,
            'size_formatted': format_bytes(sz),
            'cloud_state': cs,
            'created': ts[0],
            'modified': ts[1],
            'accessed': ts[2],
            'sha256': None,
        })

    dirs = []
    for i, dname in enumerate(rec['d']):
        ts = rec['T'][i] if i < len(rec['T']) and rec['T'][i] else [None, None, None]
        ct = rec['child_totals'].get(dname, {})
        sz = ct.get('S', 0)
        cnt = ct.get('C', 0)
        dirs.append({
            'name': dname,
            'created': ts[0],
            'modified': ts[1],
            'accessed': ts[2],
            'max_mtime': ct.get('MM', 0) or ts[1],
            'S': sz,
            'C': cnt,
            'file_count': cnt,
            'size_formatted': format_bytes(sz),
            'local_size': ct.get('LS', sz),
            'local_file_count': ct.get('LC', cnt),
            'unique_local_size': ct.get('US', ct.get('LS', sz)),
            'scanned': ct.get('scanned', False),
        })

    return {
        'current_path': to_web_path(rec['p'], snapshot_os),
        'files': files,
        'dirs': dirs,
        'S': rec['S'],
        'C': rec['C'],
        'local_size': rec['LS'],
        'local_file_count': rec['LC'],
        'unique_local_size': rec['US'],
        'max_mtime': rec['MM'],
        'total_size_formatted': format_bytes(rec['S']),
        'scanning': True,
        'scan_progress': {
            'scan_id': live_entry['scan_id'],
            'scanned_count': counters.get('scanned_count', 0),
            'scanned_size': counters.get('scanned_size', 0),
            'scanned_size_formatted': format_bytes(counters.get('scanned_size', 0)),
            'scanned_dirs': counters.get('scanned_dirs', rec['scanned_dirs']),
            'current_path': counters.get('current_path', tree.scan_path),
            'error_count': counters.get('error_count', 0),
        },
    }


@explorer_bp.route('/api/v1/getPath', methods=['GET'])
def get_path():
    """Get the content of a specific path from an indexed snapshot or live scan."""
    snapshot_filename = request.args.get('snapshot', '')
    path = request.args.get('path', None)
    index = request.args.get('index', None, type=int)
    use_filter = request.args.get('use_filter', default=False, type=lambda x: x.lower() == 'true')
    recursive_calc = request.args.get('recursive_calc', default=False, type=lambda x: x.lower() == 'true')
    filter_in = request.args.get('filter_in', default='[]')
    filter_out = request.args.get('filter_out', default='[]')

    try:
        filter_in = json.loads(filter_in) if filter_in else []
        filter_out = json.loads(filter_out) if filter_out else []
    except json.JSONDecodeError:
        return jsonify({'error': 'Invalid filter format'}), 400

    filter_error = validate_group_filters(filter_in, filter_out)
    if filter_error:
        return jsonify({'error': filter_error}), 400

    if not snapshot_filename:
        return jsonify({'error': 'Snapshot filename is required'}), 400

    if path is not None and index is not None:
        return jsonify({'error': 'Cannot specify both path and index'}), 400

    # Live scan path
    live = get_live_scan(snapshot_filename)
    if live is not None:
        payload = _format_live_path_response(live, path=path, index=index)
        if payload is None:
            return jsonify({'error': 'Path not yet scanned'}), 404
        return jsonify(payload)

    meta = index_db.get_snapshot_meta(snapshot_filename)
    if meta is None:
        return jsonify({'error': f'Snapshot not found: {snapshot_filename}'}), 400

    snapshot_os = meta['os_name']
    lookup_path = from_web_path(path, snapshot_os) if path is not None else None
    dir_rec = index_db.get_dir_record(meta['id'], path=lookup_path, index=index)
    if dir_rec is None:
        return jsonify({'error': 'Path not found'}), 404

    child_dirs, child_files = index_db.list_dir_children(meta['id'], dir_rec['path'])

    rules_by_group = index_db.get_rules_by_group(meta['device_id']) if use_filter else {}

    files = []
    for f in child_files:
        if use_filter:
            if filter_out and index_db.item_matches_groups(f['full_path'], 'f', rules_by_group, filter_out):
                continue
            if filter_in and not index_db.item_matches_groups(f['full_path'], 'f', rules_by_group, filter_in):
                continue
        files.append({
            'name': f['name'],
            'size': f['size'],
            'size_formatted': format_bytes(f['size']),
            'cloud_state': f['cloud_state'],
            'created': f['ctime'],
            'modified': f['mtime'],
            'accessed': f['atime'],
            'is_hardlink_dup': bool(f['is_hardlink_dup']),
            'sha256': f['sha256'],
        })

    dirs = []
    for d in child_dirs:
        if use_filter:
            if filter_out and index_db.item_matches_groups(d['path'], 'd', rules_by_group, filter_out):
                continue
            if filter_in and not index_db.item_matches_groups(d['path'], 'd', rules_by_group, filter_in):
                continue
        dirs.append({
            'name': d['name'],
            'created': d['ctime'],
            'modified': d['mtime'],
            'accessed': d['atime'],
            'max_mtime': d['max_mtime'] or d['mtime'],
            'S': d['total_size'],
            'C': d['total_files'],
            'file_count': d['total_files'],
            'size_formatted': format_bytes(d['total_size']),
            'local_size': d['local_size'],
            'local_file_count': d['local_files'],
            'unique_local_size': d['unique_local_size'],
            'scanned': True,
        })

    if use_filter:
        total_s = sum(f['size'] for f in files) + sum(d['S'] for d in dirs)
        total_c = len(files) + sum(d['C'] for d in dirs)
        local_files = [f for f in files if f['cloud_state'] != 'not_fully_local']
        local_s = sum(f['size'] for f in local_files) + sum(d['local_size'] for d in dirs)
        local_c = len(local_files) + sum(d['local_file_count'] for d in dirs)
        unique_s = sum(f['size'] for f in local_files if not f.get('is_hardlink_dup')) + sum(
            d['unique_local_size'] for d in dirs)
    else:
        total_s = dir_rec['total_size']
        total_c = dir_rec['total_files']
        local_s = dir_rec['local_size']
        local_c = dir_rec['local_files']
        unique_s = dir_rec['unique_local_size']

    return jsonify({
        'current_path': to_web_path(dir_rec['path'], snapshot_os),
        'files': files,
        'dirs': dirs,
        'S': total_s,
        'C': total_c,
        'local_size': local_s,
        'local_file_count': local_c,
        'unique_local_size': unique_s,
        'max_mtime': dir_rec['max_mtime'] or dir_rec['mtime'],
        'total_size_formatted': format_bytes(total_s),
        'filtered': bool(use_filter),
        'scanning': False,
        'device_id': meta['device_id'],
        'device_name': meta['device_name'],
    })


# --- Disk Cleanup Analytics Endpoints ---------------------------------------

@explorer_bp.route('/api/v1/analytics/largest_files', methods=['GET'])
def analytics_largest_files():
    """Return global largest files in a snapshot, with rich filters."""
    snapshot = request.args.get('snapshot', '')
    if not snapshot:
        return jsonify({'error': 'snapshot is required'}), 400

    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 500))
        offset = max(0, int(request.args.get('offset', 0)))
        min_size = max(0, int(request.args.get('min_size', 0)))
    except ValueError:
        return jsonify({'error': 'limit, offset, min_size must be integers'}), 400

    local_only = request.args.get('local_only', 'true').lower() == 'true'
    ext = request.args.get('ext', '').strip() or None
    path_prefix = request.args.get('path_prefix', '').strip() or None

    try:
        filter_in = json.loads(request.args.get('filter_in', '[]') or '[]')
        filter_out = json.loads(request.args.get('filter_out', '[]') or '[]')
    except json.JSONDecodeError:
        return jsonify({'error': 'Invalid filter format'}), 400

    filter_error = validate_group_filters(filter_in, filter_out)
    if filter_error:
        return jsonify({'error': filter_error}), 400

    result = index_db.query_largest_files(
        snapshot,
        limit=limit,
        offset=offset,
        min_size=min_size,
        local_only=local_only,
        ext=ext,
        path_prefix=path_prefix,
        filter_in=filter_in,
        filter_out=filter_out,
    )
    if result is None:
        return jsonify({'error': f'Snapshot not indexed: {snapshot}'}), 404
    return jsonify(result)


@explorer_bp.route('/api/v1/analytics/largest_dirs', methods=['GET'])
def analytics_largest_dirs():
    """Return largest directories (optionally filtered by stale_before)."""
    snapshot = request.args.get('snapshot', '')
    if not snapshot:
        return jsonify({'error': 'snapshot is required'}), 400
    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 500))
        offset = max(0, int(request.args.get('offset', 0)))
        stale_before = request.args.get('stale_before', None)
        stale_before = int(stale_before) if stale_before else None
    except ValueError:
        return jsonify({'error': 'Invalid numeric parameter'}), 400

    local_only = request.args.get('local_only', 'true').lower() == 'true'
    parent_prefix = request.args.get('path_prefix', '').strip() or None

    result = index_db.query_largest_dirs(
        snapshot,
        limit=limit,
        offset=offset,
        local_only=local_only,
        parent_prefix=parent_prefix,
        stale_before=stale_before,
    )
    if result is None:
        return jsonify({'error': f'Snapshot not indexed: {snapshot}'}), 404
    return jsonify(result)


@explorer_bp.route('/api/v1/analytics/diff', methods=['GET'])
def analytics_diff():
    """Compare two indexed snapshots and show biggest growth & shrinkage."""
    base = request.args.get('base', '')
    target = request.args.get('target', '')
    if not base or not target:
        return jsonify({'error': 'base and target snapshots are required'}), 400

    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 500))
        min_delta = max(0, int(request.args.get('min_delta', 0)))
    except ValueError:
        return jsonify({'error': 'limit and min_delta must be integers'}), 400

    local_only = request.args.get('local_only', 'false').lower() == 'true'
    path_prefix = request.args.get('path_prefix', '').strip() or None
    if path_prefix:
        snap_os = get_snapshot_os(target) or get_snapshot_os(base)
        path_prefix = from_web_path(path_prefix, snap_os)

    result = index_db.diff_snapshots(
        base,
        target,
        path_prefix=path_prefix,
        local_only=local_only,
        limit=limit,
        min_delta=min_delta,
    )
    if result is None:
        return jsonify({'error': 'Both base and target snapshots must be indexed'}), 404
    return jsonify(result)


@explorer_bp.route('/api/v1/cleanup/script', methods=['POST'])
def generate_cleanup_script():
    """Generate a reviewable cleanup script (PowerShell or Bash) without deleting anything."""
    data = json_body()
    paths = data.get('paths', [])
    shell = data.get('shell', 'powershell')

    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return jsonify({'error': 'paths must be a non-empty list of strings'}), 400
    if shell not in ('powershell', 'bash'):
        return jsonify({'error': 'shell must be "powershell" or "bash"'}), 400

    if shell == 'powershell':
        lines = [
            '# fshub generated cleanup script (review carefully before running!)',
            '# Change -WhatIf to actually delete after verifying each path.',
            '$ErrorActionPreference = "Continue"',
            '',
        ]
        for p in paths:
            escaped = p.replace("'", "''")
            lines.append(f"Remove-Item -LiteralPath '{escaped}' -Recurse -Force -WhatIf")
    else:
        lines = [
            '#!/usr/bin/env bash',
            '# fshub generated cleanup script (review carefully before running!)',
            '# Remove the leading "echo" to execute.',
            'set -u',
            '',
        ]
        for p in paths:
            escaped = p.replace("'", "'\"'\"'")
            lines.append(f"echo rm -rf -- '{escaped}'")

    return jsonify({
        'shell': shell,
        'count': len(paths),
        'script': '\n'.join(lines) + '\n',
    })
