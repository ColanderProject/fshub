"""Backup API endpoints with hash-based deduplication & backup history."""

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import traceback
import uuid
import zipfile

from flask import Blueprint, jsonify

from .. import index_db
from ..config import get_config
from ..utils import (
    UnsafePathError,
    encode_name_component,
    ensure_within,
    get_machine_id,
    snapshot_relative_path,
)
from . import json_body, validate_group_filters
from .explorer import get_filtered_files, get_snapshot_os

backup_bp = Blueprint('backup_bp', __name__)

backup_tasks = {}
backup_lock = threading.Lock()

FINISHED = ('completed', 'completed_with_errors', 'error', 'cancelled')
MAX_FINISHED_TASKS = 50
MAX_REPORTED_ERRORS = 20
DEFAULT_MAX_FILE_SIZE = 100 * 1024 * 1024
COPY_BUFFER = 1024 * 1024
STAGE_MEMORY_LIMIT = 8 * COPY_BUFFER


class BackupLog:
    """Append-only JSONL log kept open for the duration of a backup."""

    def __init__(self, path, meta):
        self.path = path
        self._file = open(path, 'x', encoding='utf-8')
        self.write(meta)

    def write(self, entry):
        self._file.write(json.dumps(entry) + '\n')
        self._file.flush()

    def record(self, src, dest, size, action, result, file_hash=None, algorithm='sha256'):
        entry = {
            'timestamp': int(time.time()),
            'src_path': src,
            'dest_path': dest,
            'filesize': size,
            'action': action,
            'result': result,
        }
        if file_hash:
            entry['file_hash'] = file_hash
            entry['algorithm'] = algorithm
        self.write(entry)

    def close(self):
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _prune_finished_tasks():
    finished = [
        (info['start_time'], task_id)
        for task_id, info in backup_tasks.items()
        if info['status'] in FINISHED
    ]
    if len(finished) <= MAX_FINISHED_TASKS:
        return
    finished.sort()
    for _, task_id in finished[: len(finished) - MAX_FINISHED_TASKS]:
        backup_tasks.pop(task_id, None)


def _update_task(task_id, **fields):
    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is not None:
            task.update(fields)


def _task_status(task_id):
    with backup_lock:
        task = backup_tasks.get(task_id)
        return task['status'] if task else None


def _create_task(total_files, skipped_duplicates=0):
    task_id = str(uuid.uuid4())
    with backup_lock:
        _prune_finished_tasks()
        backup_tasks[task_id] = {
            'status': 'started',
            'progress': 0,
            'total_files': total_files,
            'completed_files': 0,
            'failed_files': 0,
            'skipped_duplicates': skipped_duplicates,
            'current_file': None,
            'start_time': time.time(),
            'error': None,
            'errors': [],
        }
    return task_id


def _begin_task(task_id):
    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is None or task['status'] != 'started':
            return False
        task['status'] = 'running'
        return True


def _record(task_id, log, src, dest, size, error=None, file_hash=None):
    log.record(
        src, dest, size,
        'failed' if error else 'backup',
        str(error) if error else 'success',
        file_hash=file_hash,
    )

    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is None:
            return
        if error:
            task['failed_files'] += 1
            if len(task['errors']) < MAX_REPORTED_ERRORS:
                task['errors'].append({'path': src, 'error': str(error)})
        else:
            task['completed_files'] += 1
        done = task['completed_files'] + task['failed_files']
        task['progress'] = int(done / task['total_files'] * 100) if task['total_files'] else 100
        task['current_file'] = src


def _finish_task(task_id):
    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is None:
            return
        if task['status'] == 'stopped':
            task['status'] = 'cancelled'
            task['current_file'] = None
            return

        failed = task['failed_files']
        task['status'] = 'completed_with_errors' if failed else 'completed'
        task['progress'] = 100
        task['current_file'] = None
        if failed:
            task['error'] = f"{failed} of {task['total_files']} files failed"


def _open_log(backup_target_name, backup_name, file_count, meta):
    log_dir = get_config().backup_log_dir
    os.makedirs(log_dir, exist_ok=True)

    timestamp = int(time.time())
    target = encode_name_component(backup_target_name, what='backup_target_name')
    name = encode_name_component(backup_name, what='backup_name')
    run_id = f'{name}_{timestamp}_{uuid.uuid4().hex[:8]}'
    log_path = os.path.join(log_dir, f'{target}_{run_id}_{file_count}.jl')

    meta = dict(meta, timestamp=timestamp, run_id=run_id)
    return BackupLog(log_path, meta), run_id


def _copy_and_hash(source_path, dest_fileobj):
    """Stream source_path into dest_fileobj while computing its SHA-256 digest."""
    hasher = hashlib.sha256()
    with open(source_path, 'rb') as src:
        while True:
            chunk = src.read(COPY_BUFFER)
            if not chunk:
                break
            hasher.update(chunk)
            dest_fileobj.write(chunk)
    return hasher.hexdigest()


def _file_still_matches_snapshot(file_info):
    """True when the file on disk still matches the audited snapshot's size & mtime."""
    source_path = file_info.get('full_path')
    if not source_path:
        return False
    expected_size = file_info.get('size')
    expected_mtime = file_info.get('modified')
    if expected_size is None or expected_mtime is None:
        return False
    try:
        st = os.stat(source_path)
    except OSError:
        return False
    return st.st_size == expected_size and int(st.st_mtime) == int(expected_mtime)


def _prepare_backup(data, backup_type):
    snapshot_filename = data.get('snapshot_filename', '')
    target_path = data.get('target_path', '')

    if not isinstance(snapshot_filename, str) or not snapshot_filename:
        return None, ({'error': 'snapshot_filename must be a non-empty string'}, 400)
    if not isinstance(target_path, str) or not target_path:
        return None, ({'error': 'target_path must be a non-empty string'}, 400)

    dry_run = data.get('dry_run', False)
    if not isinstance(dry_run, bool):
        return None, ({'error': 'dry_run must be a boolean'}, 400)

    skip_existing_replicas = data.get('skip_existing_replicas', False)
    if not isinstance(skip_existing_replicas, bool):
        return None, ({'error': 'skip_existing_replicas must be a boolean'}, 400)

    meta = index_db.get_snapshot_meta(snapshot_filename)
    if meta is None:
        return None, ({'error': f'Snapshot not loaded: {snapshot_filename}'}, 400)

    local_device_id = get_machine_id()
    if meta['device_id'] and meta['device_id'] != local_device_id:
        return None, ({
            'error': (
                f"Snapshot belongs to another device ({meta['device_name']}); "
                f"run backup on that device instead"
            ),
        }, 400)

    if not os.path.isabs(target_path):
        return None, ({'error': 'target_path must be an absolute path'}, 400)

    if os.path.exists(target_path) and not os.path.isdir(target_path):
        return None, ({'error': 'target_path must be a directory'}, 400)

    filter_in = data.get('filter_in', [])
    filter_out = data.get('filter_out', [])
    filter_error = validate_group_filters(filter_in, filter_out)
    if filter_error:
        return None, ({'error': filter_error}, 400)

    snapshot_os = get_snapshot_os(snapshot_filename)
    skipped_files = []

    if skip_existing_replicas:
        report = index_db.analyze_retirement(
            snapshot_filename,
            filter_in=filter_in,
            filter_out=filter_out,
            local_only=bool(data.get('local_only', True)),
        )
        files_to_backup = list(report['unique']) + list(report['unhashed'])
        # Only skip a redundant file if the live file on disk still matches the
        # audited snapshot's (size, mtime); modified files are backed up safely.
        for candidate in report['redundant']:
            if _file_still_matches_snapshot(candidate):
                skipped_files.append(candidate)
            else:
                files_to_backup.append(candidate)
    else:
        files_to_backup = get_filtered_files(snapshot_filename, filter_in, filter_out)

    if not files_to_backup:
        msg = ('All selected files already exist on other devices/backups'
               if skipped_files else 'No files to backup with the given filters')
        return None, ({'error': msg, 'skipped_duplicates': len(skipped_files)}, 400)

    return {
        'snapshot_filename': snapshot_filename,
        'snapshot_os': snapshot_os,
        'source_device_id': meta['device_id'],
        'target_path': os.path.realpath(target_path),
        'files': files_to_backup,
        'skipped_files': skipped_files,
        'meta': {
            'backup_target_name': data.get('backup_target_name', 'backup_target'),
            'backup_name': data.get('backup_name', 'backup'),
            'filter_in': filter_in,
            'filter_out': filter_out,
            'snapshot': snapshot_filename,
            'source_device_id': meta['device_id'],
            'backup_type': backup_type,
            'target_path': target_path,
            'skip_existing_replicas': skip_existing_replicas,
        },
    }, None


@backup_bp.route('/api/v1/backup/history', methods=['GET'])
def get_backup_history():
    """Return past backup runs from ``backups/*.jl``."""
    return jsonify({'backups': index_db.list_backup_runs()})


@backup_bp.route('/api/v1/backup/zip', methods=['POST'])
def create_zip_backup():
    data = json_body()
    ctx, error = _prepare_backup(data, 'zip')
    if error:
        payload, status = error
        return jsonify(payload), status

    if data.get('dry_run', False):
        return jsonify({
            'success': True,
            'files_found': len(ctx['files']),
            'skipped_duplicates': len(ctx['skipped_files']),
            'files_to_backup': ctx['files'],
            'dry_run': True,
        })

    try:
        compress_level = int(data.get('compress_level', 6))
        max_file_size = int(data.get('max_file_size', DEFAULT_MAX_FILE_SIZE))
    except (TypeError, ValueError):
        return jsonify({'error': 'compress_level and max_file_size must be integers'}), 400

    if not 0 <= compress_level <= 9:
        return jsonify({'error': 'compress_level must be between 0 and 9'}), 400
    if max_file_size <= 0:
        return jsonify({'error': 'max_file_size must be positive'}), 400

    try:
        log, run_id = _open_log(
            ctx['meta']['backup_target_name'], ctx['meta']['backup_name'],
            len(ctx['files']), ctx['meta'],
        )
    except (UnsafePathError, OSError) as e:
        return jsonify({'error': str(e)}), 400

    for sf in ctx['skipped_files']:
        log.record(sf['full_path'], '', sf.get('size', 0), 'skipped_duplicate',
                   'exists_elsewhere', file_hash=sf.get('hash'))

    task_id = _create_task(len(ctx['files']), skipped_duplicates=len(ctx['skipped_files']))
    threading.Thread(
        target=perform_zip_backup,
        args=(task_id, ctx['files'], ctx['target_path'], compress_level,
              max_file_size, log, ctx['snapshot_os'], run_id),
        daemon=True,
    ).start()

    return jsonify({
        'success': True,
        'task_id': task_id,
        'message': 'Backup started',
        'files_to_backup': len(ctx['files']),
        'skipped_duplicates': len(ctx['skipped_files']),
    })


@backup_bp.route('/api/v1/backup/folder', methods=['POST'])
def create_folder_backup():
    data = json_body()
    ctx, error = _prepare_backup(data, 'folder')
    if error:
        payload, status = error
        return jsonify(payload), status

    if data.get('dry_run', False):
        return jsonify({
            'success': True,
            'files_found': len(ctx['files']),
            'skipped_duplicates': len(ctx['skipped_files']),
            'files_to_backup': ctx['files'],
            'dry_run': True,
        })

    try:
        log, _run_id = _open_log(
            ctx['meta']['backup_target_name'], ctx['meta']['backup_name'],
            len(ctx['files']), ctx['meta'],
        )
    except (UnsafePathError, OSError) as e:
        return jsonify({'error': str(e)}), 400

    for sf in ctx['skipped_files']:
        log.record(sf['full_path'], '', sf.get('size', 0), 'skipped_duplicate',
                   'exists_elsewhere', file_hash=sf.get('hash'))

    task_id = _create_task(len(ctx['files']), skipped_duplicates=len(ctx['skipped_files']))
    threading.Thread(
        target=perform_folder_backup,
        args=(task_id, ctx['files'], ctx['target_path'], log, ctx['snapshot_os']),
        daemon=True,
    ).start()

    return jsonify({
        'success': True,
        'task_id': task_id,
        'message': 'Backup started',
        'files_to_backup': len(ctx['files']),
        'skipped_duplicates': len(ctx['skipped_files']),
    })


@backup_bp.route('/api/v1/backup/status/<task_id>', methods=['GET'])
def get_backup_status(task_id):
    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is None:
            return jsonify({'error': 'Task not found'}), 404
        return jsonify(dict(task))


@backup_bp.route('/api/v1/backup/stop/<task_id>', methods=['POST'])
def stop_backup_task(task_id):
    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is None:
            return jsonify({'error': 'Task not found'}), 404
        if task['status'] in FINISHED:
            return jsonify({'success': False, 'message': f"Task already {task['status']}"})
        task['status'] = 'stopped'

    return jsonify({'success': True, 'message': 'Backup task stopped'})


def perform_zip_backup(task_id, files_to_backup, target_path, compress_level,
                       max_file_size, log, snapshot_os, run_id):
    try:
        if not _begin_task(task_id):
            _update_task(task_id, status='cancelled')
            return

        os.makedirs(target_path, exist_ok=True)

        total = len(files_to_backup)
        files_processed = 0
        zip_index = 0
        cancelled = False

        while files_processed < total and not cancelled:
            zip_filename = os.path.join(target_path, f'{run_id}_{zip_index:03d}.zip')
            pending_volume = []

            with zipfile.ZipFile(zip_filename, 'x', compression=zipfile.ZIP_DEFLATED,
                                 compresslevel=compress_level) as zipf:
                chunk_size = 0

                while files_processed < total:
                    if _task_status(task_id) == 'stopped':
                        cancelled = True
                        break

                    source_path = files_to_backup[files_processed]['full_path']

                    try:
                        file_size = os.path.getsize(source_path)
                    except OSError as e:
                        _record(task_id, log, source_path, zip_filename, 0, e)
                        files_processed += 1
                        continue

                    if chunk_size > 0 and chunk_size + file_size > max_file_size:
                        break

                    arcname = snapshot_relative_path(source_path, snapshot_os)

                    try:
                        with tempfile.SpooledTemporaryFile(
                                max_size=STAGE_MEMORY_LIMIT, mode='w+b') as staged:
                            file_hash = _copy_and_hash(source_path, staged)
                            staged.seek(0)
                            with zipf.open(arcname, 'w') as dst:
                                shutil.copyfileobj(staged, dst, COPY_BUFFER)
                    except OSError as e:
                        _record(task_id, log, source_path, zip_filename, file_size, e)
                        files_processed += 1
                        continue

                    pending_volume.append((source_path, file_size, file_hash))
                    chunk_size += file_size
                    files_processed += 1

            # Publish successful replica records only after the ZIP archive has
            # cleanly finalized its central directory on disk.
            for source_path, file_size, file_hash in pending_volume:
                _record(task_id, log, source_path, zip_filename, file_size,
                        file_hash=file_hash)

            zip_index += 1

        if cancelled:
            _update_task(task_id, status='cancelled', current_file=None)
            return

        _finish_task(task_id)

    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _update_task(task_id, status='error', error=str(e))
    finally:
        log.close()
        try:
            index_db.sync_backups_from_disk()
        except Exception:  # noqa: BLE001
            pass


def perform_folder_backup(task_id, files_to_backup, target_path, log, snapshot_os):
    try:
        if not _begin_task(task_id):
            _update_task(task_id, status='cancelled')
            return

        os.makedirs(target_path, exist_ok=True)

        for file_info in files_to_backup:
            if _task_status(task_id) == 'stopped':
                _update_task(task_id, status='cancelled')
                return

            source_path = file_info['full_path']
            size = file_info.get('size', 0) or 0

            relative_path = snapshot_relative_path(source_path, snapshot_os)
            dest_full_path = os.path.join(target_path, *relative_path.split('/'))
            dest_dir = os.path.dirname(dest_full_path)

            tmp_dest = None
            try:
                ensure_within(target_path, dest_dir, what='destination')
                os.makedirs(dest_dir, exist_ok=True)
                ensure_within(target_path, dest_full_path, what='destination')
                if os.path.islink(dest_full_path):
                    raise UnsafePathError(f'Destination is a symlink: {dest_full_path}')
                if os.path.exists(dest_full_path) and os.path.samefile(source_path, dest_full_path):
                    raise UnsafePathError(f'Destination is the same file as source: {dest_full_path}')
                # Stage into a sibling temp file and atomically replace so an
                # interrupted copy never truncates a previous good backup.
                with tempfile.NamedTemporaryFile(
                        mode='wb', dir=dest_dir, prefix='.fshub_tmp_', delete=False) as dst:
                    tmp_dest = dst.name
                    file_hash = _copy_and_hash(source_path, dst)
                try:
                    shutil.copystat(source_path, tmp_dest)
                except OSError:
                    pass
                os.replace(tmp_dest, dest_full_path)
                tmp_dest = None
                try:
                    size = os.path.getsize(dest_full_path)
                except OSError:
                    pass
            except (OSError, UnsafePathError) as e:
                if tmp_dest:
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
                _record(task_id, log, source_path, dest_full_path, size, e)
                continue

            _record(task_id, log, source_path, dest_full_path, size, file_hash=file_hash)

        _finish_task(task_id)

    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _update_task(task_id, status='error', error=str(e))
    finally:
        log.close()
        try:
            index_db.sync_backups_from_disk()
        except Exception:  # noqa: BLE001
            pass
