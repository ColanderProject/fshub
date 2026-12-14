"""Persistent incremental hashing, duplicate detection, and replica health API."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import os
import threading
import time
import uuid

from flask import Blueprint, jsonify, request

from .. import index_db, media as media_mod
from ..utils import get_machine_id
from . import json_body, validate_group_filters
from .explorer import get_filtered_files

hash_bp = Blueprint('hash_bp', __name__)

ALLOWED_ALGORITHMS = {'md5', 'sha1', 'sha256', 'sha512', 'blake2b'}
MAX_WORKERS = 4
MAX_FINISHED_TASKS = 50
CHUNK_SIZE = 1024 * 1024
QUICK_SAMPLE_SIZE = 64 * 1024
FLUSH_BATCH_SIZE = 100
FINISHED = ('completed', 'error', 'cancelled')

_pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix='fshub-hash')

hash_tasks = {}
hash_lock = threading.Lock()


def calculate_quick_hash(file_path, size):
    """Hash first 64KB + last 64KB + size for fast pre-filtering."""
    try:
        h = hashlib.sha256()
        h.update(str(size).encode('ascii'))
        with open(file_path, 'rb') as f:
            head = f.read(QUICK_SAMPLE_SIZE)
            h.update(head)
            if size > QUICK_SAMPLE_SIZE:
                f.seek(max(0, size - QUICK_SAMPLE_SIZE))
                tail = f.read(QUICK_SAMPLE_SIZE)
                h.update(tail)
        return h.hexdigest(), None
    except OSError as e:
        return None, str(e)


def calculate_file_hash(file_path, algorithm='sha256', stop_event=None):
    """Calculate a full file hash, returning ``(hex_digest, error_message)``."""
    try:
        hash_func = hashlib.new(algorithm)
    except ValueError:
        return None, f'Unsupported algorithm: {algorithm}'

    try:
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(CHUNK_SIZE), b''):
                if stop_event is not None and stop_event.is_set():
                    return None, 'cancelled'
                hash_func.update(chunk)
    except OSError as e:
        return None, str(e)

    return hash_func.hexdigest(), None


def _hash_one_with_stat(path, algorithm, stop_event=None):
    """Hash ``path`` and capture consistent ``(size, mtime)`` around the read."""
    try:
        st_before = os.stat(path)
    except OSError as e:
        return path, (None, str(e), None, None)

    digest, error = calculate_file_hash(path, algorithm, stop_event=stop_event)
    if error:
        return path, (None, error, None, None)

    try:
        st_after = os.stat(path)
    except OSError as e:
        return path, (None, str(e), None, None)

    if st_before.st_size != st_after.st_size or st_before.st_mtime_ns != st_after.st_mtime_ns:
        return path, (None, 'File modified while hashing', None, None)

    return path, (digest, None, st_after.st_size, int(st_after.st_mtime))


def _hash_files(file_paths, algorithm, stop_event=None, on_done=None):
    """Hash paths with at most ``MAX_WORKERS`` futures queued per task."""
    results = []
    errors = []
    paths = iter(enumerate(file_paths))
    pending = {}

    def work(path):
        if stop_event is not None and stop_event.is_set():
            return path, (None, 'cancelled', None, None)
        return _hash_one_with_stat(path, algorithm, stop_event=stop_event)

    def submit_one():
        if stop_event is not None and stop_event.is_set():
            return False
        try:
            index, path = next(paths)
        except StopIteration:
            return False
        pending[_pool.submit(work, path)] = index
        return True

    for _ in range(MAX_WORKERS):
        if not submit_one():
            break

    while pending:
        done, _not_done = wait(tuple(pending), return_when=FIRST_COMPLETED)
        for future in done:
            index = pending.pop(future)
            path, outcome = future.result()
            if len(outcome) == 4:
                file_hash, error, sz, mt = outcome
            else:
                # Tolerate simplified 2-tuples from mocked test pools.
                file_hash, error = outcome
                try:
                    st = os.stat(path)
                    sz, mt = st.st_size, int(st.st_mtime)
                except OSError:
                    sz, mt = None, None
            if error == 'cancelled':
                continue
            if error:
                item = {'file_path': path, 'error': error}
                errors.append((index, item))
                if on_done:
                    on_done(None, item)
            else:
                item = {
                    'file_path': path,
                    'hash': file_hash,
                    'algorithm': algorithm,
                    'size': sz,
                    'mtime': mt,
                }
                results.append((index, item))
                if on_done:
                    on_done(item, None)
            submit_one()

    results.sort(key=lambda item: item[0])
    errors.sort(key=lambda item: item[0])
    return [item for _index, item in results], [item for _index, item in errors]


def _validate_request(data):
    snapshot_filename = data.get('snapshot_filename', '')
    if not isinstance(snapshot_filename, str) or not snapshot_filename:
        return 'Snapshot filename is required', 400

    algorithm = data.get('algorithm', 'sha256')
    if not isinstance(algorithm, str) or algorithm not in ALLOWED_ALGORITHMS:
        return f'Unsupported algorithm: {algorithm}', 400

    filter_error = validate_group_filters(
        data.get('filter_in', []), data.get('filter_out', []),
    )
    if filter_error:
        return filter_error, 400

    meta = index_db.get_snapshot_meta(snapshot_filename)
    if meta is None:
        return f'Snapshot not loaded: {snapshot_filename}', 400

    is_portable = bool(meta.get('media_id') and meta.get('os_name') == 'Portable')
    if is_portable:
        mount_root = media_mod.resolve_media_mount_path(meta['media_id'])
        if not mount_root:
            return (
                f"Portable media '{meta.get('media_name') or meta['media_id']}' "
                f"is not currently mounted on this machine"
            ), 400
    else:
        local_device_id = get_machine_id()
        if meta['device_id'] and meta['device_id'] != local_device_id:
            return (
                f"Snapshot belongs to another device ({meta['device_name']}); "
                f"run hashing on that device instead"
            ), 400

    return None


def _prune_finished_tasks():
    finished = [
        (task['start_time'], task_id)
        for task_id, task in hash_tasks.items()
        if task['status'] in FINISHED
    ]
    if len(finished) <= MAX_FINISHED_TASKS:
        return
    finished.sort()
    for _started, task_id in finished[:len(finished) - MAX_FINISHED_TASKS]:
        hash_tasks.pop(task_id, None)


def _create_task(kind, algorithm, snapshot_filename):
    task_id = str(uuid.uuid4())
    stop_event = threading.Event()
    with hash_lock:
        _prune_finished_tasks()
        hash_tasks[task_id] = {
            'task_id': task_id,
            'kind': kind,
            'snapshot_filename': snapshot_filename,
            'algorithm': algorithm,
            'status': 'started',
            'start_time': time.time(),
            'finish_time': None,
            'total_files': 0,
            'processed_files': 0,
            'cached_files': 0,
            'skipped_cloud_files': 0,
            'failed_files': 0,
            'hashed_bytes': 0,
            'total_bytes': 0,
            'current_file': None,
            'progress': 0,
            'error': None,
            'result': None,
            '_stop_event': stop_event,
        }
    return task_id, stop_event


def _public_task(task):
    return {k: v for k, v in task.items() if not k.startswith('_')}


def _update_task(task_id, **fields):
    with hash_lock:
        task = hash_tasks.get(task_id)
        if task is not None:
            task.update(fields)


def _select_candidates(data, only_size_collisions=False):
    """Select files from snapshot, skipping cloud-only files by default."""
    snapshot_filename = data['snapshot_filename']
    skip_cloud = bool(data.get('skip_cloud', True))
    min_size = int(data.get('min_size', 0) or 0)
    path_prefix = (data.get('path_prefix') or '').strip()

    all_files = get_filtered_files(
        snapshot_filename,
        data.get('filter_in', []),
        data.get('filter_out', []),
        local_only=False,
        min_size=min_size,
    )

    if path_prefix:
        norm_pref = path_prefix.replace('\\', '/').lower().rstrip('/')
        all_files = [
            f for f in all_files
            if f['full_path'].replace('\\', '/').lower() == norm_pref
            or f['full_path'].replace('\\', '/').lower().startswith(norm_pref + '/')
        ]

    skipped_cloud = 0
    local_files = []
    for f in all_files:
        if skip_cloud and f.get('cloud_state') == 'not_fully_local':
            skipped_cloud += 1
            continue
        local_files.append(f)

    if only_size_collisions:
        by_size = {}
        for f in local_files:
            by_size.setdefault(f['size'], []).append(f)
        local_files = [f for group in by_size.values() if len(group) > 1 for f in group]

    return local_files, skipped_cloud


def _execute_persistent_hash(task_id, stop_event, data, only_size_collisions=False,
                             two_phase=False):
    """Hash files incrementally, reusing cached (size, mtime) digests and persisting new ones."""
    snapshot_filename = data['snapshot_filename']
    algorithm = data.get('algorithm', 'sha256')
    meta = index_db.get_snapshot_meta(snapshot_filename)
    if meta is None:
        raise ValueError(f'Snapshot not loaded: {snapshot_filename}')

    # Hash records live in the snapshot's path namespace: the medium for
    # portable (media-relative) snapshots, otherwise the scanning device.
    owner_key = index_db.snapshot_hash_owner(meta)
    media_mount_root = None
    if meta.get('media_id') and meta.get('os_name') == 'Portable':
        media_mount_root = media_mod.resolve_media_mount_path(meta['media_id'])
        if not media_mount_root:
            raise ValueError(
                f"Portable media '{meta.get('media_name') or meta['media_id']}' is offline"
            )

    def _disk_path(snap_path):
        if media_mount_root is not None:
            return media_mod.from_media_relative_path(media_mount_root, snap_path)
        return snap_path

    files, skipped_cloud = _select_candidates(data, only_size_collisions=only_size_collisions)
    cached_map = index_db.lookup_cached_hashes(owner_key, algorithm=algorithm)

    reused_results = []
    to_hash = []
    path_errors = []
    for f in files:
        fp = f['full_path']
        sz = f['size']
        mt = int(f.get('modified') or 0)
        cached = cached_map.get(fp)
        if cached and cached[0] == sz and cached[1] == mt:
            reused_results.append({
                'file_path': fp,
                'hash': cached[2],
                'algorithm': algorithm,
                'size': sz,
                'mtime': mt,
                'cached': True,
            })
        else:
            f = dict(f)
            try:
                f['_disk_path'] = _disk_path(fp)
            except ValueError as e:
                path_errors.append({'file_path': fp, 'error': str(e)})
                continue
            to_hash.append(f)

    # Optional quick-hash pre-filter for duplicate mode on large files
    quick_skipped = []
    if two_phase and len(to_hash) > 1:
        by_size = {}
        for f in to_hash:
            by_size.setdefault(f['size'], []).append(f)
        # Also include sizes that already had a cached entry so cross-cache matches aren't lost
        cached_sizes = {r['size'] for r in reused_results}
        filtered_to_hash = []
        for sz, grp in by_size.items():
            if len(grp) == 1 and sz not in cached_sizes:
                continue
            if sz <= QUICK_SAMPLE_SIZE * 2 or sz in cached_sizes:
                filtered_to_hash.extend(grp)
                continue
            by_quick = {}
            for f in grp:
                if stop_event.is_set():
                    break
                qh, err = calculate_quick_hash(f['_disk_path'], sz)
                if err or qh is None:
                    filtered_to_hash.append(f)
                else:
                    f['_quick_hash'] = qh
                    by_quick.setdefault(qh, []).append(f)
            for qgrp in by_quick.values():
                if len(qgrp) > 1:
                    filtered_to_hash.extend(qgrp)
                else:
                    quick_skipped.extend(qgrp)
        to_hash = filtered_to_hash

    total_files = len(reused_results) + len(to_hash)
    total_bytes = sum(f['size'] for f in to_hash)
    _update_task(
        task_id,
        total_files=total_files,
        cached_files=len(reused_results),
        processed_files=len(reused_results),
        skipped_cloud_files=skipped_cloud,
        total_bytes=total_bytes,
        progress=int(len(reused_results) * 100 / total_files) if total_files else 100,
    )

    if not only_size_collisions and total_files == 0 and skipped_cloud == 0:
        raise ValueError('No files to process with the given filters')

    meta_by_disk_path = {f['_disk_path']: f for f in to_hash}
    pending_persist = []
    persist_lock = threading.Lock()
    state_counter = {
        'processed': len(reused_results),
        'failed': 0,
        'hashed_bytes': 0,
    }

    def flush_batch(force=False):
        with persist_lock:
            if not pending_persist or (not force and len(pending_persist) < FLUSH_BATCH_SIZE):
                return
            batch = list(pending_persist)
            pending_persist.clear()
        index_db.append_hash_records(owner_key, batch)

    def on_done(ok_item, err_item):
        state_counter['processed'] += 1
        if ok_item is not None:
            disk_fp = ok_item['file_path']
            fmeta = meta_by_disk_path.get(disk_fp, {})
            snap_fp = fmeta.get('full_path', disk_fp)
            ok_item['file_path'] = snap_fp
            # Persist the real on-disk (size, mtime) verified around the hash read,
            # never attaching a newer file's digest to an older snapshot's mtime.
            sz = ok_item['size']
            mt = ok_item['mtime']
            state_counter['hashed_bytes'] += sz or 0
            if sz is not None and mt is not None:
                with persist_lock:
                    pending_persist.append({
                        'full_path': snap_fp,
                        'size': sz,
                        'mtime': int(mt),
                        'algorithm': algorithm,
                        'quick_hash': fmeta.get('_quick_hash'),
                        'full_hash': ok_item['hash'],
                    })
                flush_batch(force=False)
            current = snap_fp
        else:
            state_counter['failed'] += 1
            if err_item:
                disk_fp = err_item['file_path']
                fmeta = meta_by_disk_path.get(disk_fp, {})
                err_item['file_path'] = fmeta.get('full_path', disk_fp)
            current = err_item['file_path'] if err_item else None

        pct = int(state_counter['processed'] * 100 / total_files) if total_files else 100
        _update_task(
            task_id,
            processed_files=state_counter['processed'],
            failed_files=state_counter['failed'],
            hashed_bytes=state_counter['hashed_bytes'],
            current_file=current,
            progress=min(100, pct),
        )

    new_results, errors = _hash_files(
        [f['_disk_path'] for f in to_hash],
        algorithm,
        stop_event=stop_event,
        on_done=on_done,
    )
    errors = path_errors + errors
    flush_batch(force=True)

    all_results = reused_results + new_results
    return {
        'all_results': all_results,
        'new_count': len(new_results),
        'cached_count': len(reused_results),
        'skipped_cloud': skipped_cloud,
        'errors': errors,
        'algorithm': algorithm,
    }


def _run_task(task_id, stop_event, data, kind):
    _update_task(task_id, status='running')
    try:
        if kind == 'calculate':
            out = _execute_persistent_hash(
                task_id, stop_event, data,
                only_size_collisions=bool(data.get('only_size_collisions', False)),
                two_phase=False,
            )
            result = {
                'success': True,
                'algorithm': out['algorithm'],
                'files_processed': len(out['all_results']),
                'files_newly_hashed': out['new_count'],
                'files_reused_from_cache': out['cached_count'],
                'files_skipped_cloud': out['skipped_cloud'],
                'files_failed': len(out['errors']),
                'results': out['all_results'][:500],
                'errors': out['errors'][:50],
            }
        else:
            out = _execute_persistent_hash(
                task_id, stop_event, data,
                only_size_collisions=True,
                two_phase=True,
            )
            by_hash = {}
            for item in out['all_results']:
                by_hash.setdefault(item['hash'], []).append(item)
            duplicates = [
                {
                    'hash': fh,
                    'size': items[0]['size'],
                    'count': len(items),
                    'files': [item['file_path'] for item in items],
                }
                for fh, items in by_hash.items()
                if len(items) > 1
            ]
            duplicates.sort(key=lambda item: (item['size'] or 0) * item['count'], reverse=True)
            result = {
                'duplicates': duplicates,
                'algorithm': out['algorithm'],
                'files_compared': len(out['all_results']),
                'files_newly_hashed': out['new_count'],
                'files_reused_from_cache': out['cached_count'],
                'files_skipped': len(out['errors']),
                'files_skipped_cloud': out['skipped_cloud'],
                'errors': out['errors'][:50],
            }
    except Exception as e:  # noqa: BLE001
        _update_task(task_id, status='error', error=str(e), finish_time=time.time())
        return

    final_status = 'cancelled' if stop_event.is_set() else 'completed'
    _update_task(
        task_id,
        status=final_status,
        progress=100 if final_status == 'completed' else None,
        current_file=None,
        finish_time=time.time(),
        result=result,
    )


def _start_task(data, kind):
    error = _validate_request(data)
    if error:
        message, status = error
        return jsonify({'error': message}), status

    task_data = dict(data)
    task_data['filter_in'] = list(data.get('filter_in', []))
    task_data['filter_out'] = list(data.get('filter_out', []))
    task_id, stop_event = _create_task(
        kind,
        task_data.get('algorithm', 'sha256'),
        task_data['snapshot_filename'],
    )
    threading.Thread(
        target=_run_task,
        args=(task_id, stop_event, task_data, kind),
        daemon=True,
    ).start()

    return jsonify({
        'success': True,
        'task_id': task_id,
        'status': 'started',
    }), 202


@hash_bp.route('/api/v1/hash/calculate', methods=['POST'])
def start_hash_calculation():
    """Start persistent incremental hashing for filtered files."""
    return _start_task(json_body(), 'calculate')


@hash_bp.route('/api/v1/hash/duplicates', methods=['POST'])
def find_duplicates():
    """Start two-phase duplicate detection (persisting computed hashes)."""
    return _start_task(json_body(), 'duplicates')


@hash_bp.route('/api/v1/hash/tasks', methods=['GET'])
def list_hash_tasks():
    """Return recent hash tasks."""
    with hash_lock:
        items = [_public_task(t) for t in hash_tasks.values()]
    items.sort(key=lambda t: t['start_time'], reverse=True)
    return jsonify({'tasks': items})


@hash_bp.route('/api/v1/hash/status/<task_id>', methods=['GET'])
def get_hash_status(task_id):
    with hash_lock:
        task = hash_tasks.get(task_id)
        if task is None:
            return jsonify({'error': 'Task not found'}), 404
        return jsonify(_public_task(task))


@hash_bp.route('/api/v1/hash/stop/<task_id>', methods=['POST'])
def stop_hash_task(task_id):
    with hash_lock:
        task = hash_tasks.get(task_id)
        if task is None:
            return jsonify({'error': 'Task not found'}), 404
        if task['status'] in FINISHED:
            return jsonify({'success': False, 'message': f"Task already {task['status']}"})
        task['_stop_event'].set()
    return jsonify({'success': True, 'message': 'Stop requested'})


@hash_bp.route('/api/v1/hash/coverage', methods=['GET'])
def hash_coverage():
    """Return hash coverage statistics across all active device snapshots."""
    algorithm = request.args.get('algorithm', 'sha256')
    if algorithm not in ALLOWED_ALGORITHMS:
        return jsonify({'error': f'Unsupported algorithm: {algorithm}'}), 400
    return jsonify({'coverage': index_db.get_hash_coverage_stats(algorithm=algorithm)})


@hash_bp.route('/api/v1/duplicates', methods=['GET'])
def list_persisted_duplicates():
    """Query persisted hash duplicates (within one snapshot or across all active devices)."""
    scope = request.args.get('scope', 'all')
    snapshot = request.args.get('snapshot', '').strip() or None
    algorithm = request.args.get('algorithm', 'sha256')
    if algorithm not in ALLOWED_ALGORITHMS:
        return jsonify({'error': f'Unsupported algorithm: {algorithm}'}), 400
    try:
        min_size = max(0, int(request.args.get('min_size', 1)))
        limit = max(1, min(int(request.args.get('limit', 100)), 500))
        offset = max(0, int(request.args.get('offset', 0)))
    except ValueError:
        return jsonify({'error': 'min_size, limit, offset must be integers'}), 400

    result = index_db.query_duplicates_indexed(
        scope=scope,
        snapshot_filename=snapshot,
        min_size=min_size,
        algorithm=algorithm,
        limit=limit,
        offset=offset,
    )
    if result is None:
        return jsonify({'error': f'Snapshot not indexed: {snapshot}'}), 404
    return jsonify(result)


@hash_bp.route('/api/v1/replicas/<file_hash>', methods=['GET'])
def get_file_replicas(file_hash):
    """Show every device, media, and backup copy holding ``file_hash``."""
    algorithm = request.args.get('algorithm', 'sha256')
    if algorithm not in ALLOWED_ALGORITHMS:
        return jsonify({'error': f'Unsupported algorithm: {algorithm}'}), 400
    return jsonify(index_db.query_hash_replicas(file_hash, algorithm=algorithm))


@hash_bp.route('/api/v1/retire/analyze', methods=['POST'])
def retire_analyze():
    """Audit a snapshot/device for retirement: split into unique / redundant / unhashed."""
    data = json_body()
    snapshot_filename = data.get('snapshot_filename', '')
    if not isinstance(snapshot_filename, str) or not snapshot_filename:
        return jsonify({'error': 'snapshot_filename is required'}), 400

    algorithm = data.get('algorithm', 'sha256')
    if algorithm not in ALLOWED_ALGORITHMS:
        return jsonify({'error': f'Unsupported algorithm: {algorithm}'}), 400

    filter_in = data.get('filter_in', [])
    filter_out = data.get('filter_out', [])
    filter_error = validate_group_filters(filter_in, filter_out)
    if filter_error:
        return jsonify({'error': filter_error}), 400

    exclude_device_ids = data.get('exclude_device_ids', [])
    if not isinstance(exclude_device_ids, list):
        return jsonify({'error': 'exclude_device_ids must be a list'}), 400

    local_only = bool(data.get('local_only', True))
    max_items = max(1, min(int(data.get('limit', 200) or 200), 2000))

    report = index_db.analyze_retirement(
        snapshot_filename,
        filter_in=filter_in,
        filter_out=filter_out,
        exclude_device_ids=exclude_device_ids,
        algorithm=algorithm,
        local_only=local_only,
    )
    if report is None:
        return jsonify({'error': f'Snapshot not indexed: {snapshot_filename}'}), 404

    report['unique'] = report['unique'][:max_items]
    report['redundant'] = report['redundant'][:max_items]
    report['unhashed'] = report['unhashed'][:max_items]
    return jsonify(report)
