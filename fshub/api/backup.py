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

from .. import index_db, media as media_mod
from ..config import get_config
from ..scanning import is_reparse_path
from ..utils import (
    UnsafePathError,
    encode_name_component,
    ensure_within,
    fsync_dir as _fsync_dir,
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
        self._dir_synced = False
        self.write(meta)

    def write(self, entry):
        self._file.write(json.dumps(entry) + '\n')
        self._file.flush()

    def sync(self):
        """Make everything written so far durable (move mode, before deleting sources)."""
        self._file.flush()
        os.fsync(self._file.fileno())
        if not self._dir_synced:
            _fsync_dir(os.path.dirname(self.path))
            self._dir_synced = True

    def record(self, src, dest, size, action, result, file_hash=None,
               algorithm='sha256', dest_rel_path=None):
        entry = {
            'timestamp': int(time.time()),
            'src_path': src,
            'dest_path': dest,
            'filesize': size,
            'action': action,
            'result': result,
        }
        if dest_rel_path:
            entry['dest_rel_path'] = dest_rel_path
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


def _create_task(total_files, skipped_duplicates=0, mode='copy'):
    task_id = str(uuid.uuid4())
    with backup_lock:
        _prune_finished_tasks()
        backup_tasks[task_id] = {
            'status': 'started',
            'mode': mode,
            'progress': 0,
            'total_files': total_files,
            'completed_files': 0,
            'removed_source_files': 0,
            'failed_files': 0,
            'skipped_duplicates': skipped_duplicates,
            'bytes_transferred': 0,
            'metadata_failed_files': 0,
            'warnings': [],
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


def _record(task_id, log, src, dest, size, error=None, file_hash=None,
            dest_rel_path=None, source_removed=False):
    log.record(
        src, dest, size,
        'failed' if error else 'backup',
        str(error) if error else 'success',
        file_hash=file_hash,
        dest_rel_path=dest_rel_path,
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
            task['bytes_transferred'] = task.get('bytes_transferred', 0) + (size or 0)
            if source_removed:
                task['removed_source_files'] = task.get('removed_source_files', 0) + 1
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
        metadata_failed = task.get('metadata_failed_files', 0)
        task['status'] = 'completed_with_errors' if (failed or metadata_failed) else 'completed'
        task['progress'] = 100
        task['current_file'] = None
        messages = []
        if failed:
            messages.append(f"{failed} of {task['total_files']} files failed")
        if metadata_failed:
            messages.append(
                f'{metadata_failed} copied file(s) have no replica metadata recorded; '
                f'rescan the target to account for them'
            )
        if messages:
            task['error'] = '; '.join(messages)


def _record_metadata_warning(task_id, items, message):
    """Flag copied files whose replica metadata was not recorded (copy mode)."""
    with backup_lock:
        task = backup_tasks.get(task_id)
        if task is None:
            return
        task['metadata_failed_files'] = task.get('metadata_failed_files', 0) + len(items)
        warnings = task.setdefault('warnings', [])
        for it in items:
            if len(warnings) >= MAX_REPORTED_ERRORS:
                break
            warnings.append({'path': it['source_logical_path'], 'warning': message})


# Destinations being written by running folder transfers, so two concurrent
# transfers can never overwrite each other's output before metadata
# persistence and (move mode) source removal finish.
_dest_reservations = {}   # normalized destination path -> reservation id
_reservation_paths = {}   # reservation id -> normalized destination paths


def _reserve_destinations(dest_keys):
    """Atomically reserve ``dest_keys``; return ``(reservation_id, conflicting_path)``."""
    with backup_lock:
        for key in dest_keys:
            if key in _dest_reservations:
                return None, key
        reservation_id = uuid.uuid4().hex
        for key in dest_keys:
            _dest_reservations[key] = reservation_id
        _reservation_paths[reservation_id] = list(dest_keys)
        return reservation_id, None


def _release_destinations(reservation_id):
    if not reservation_id:
        return
    with backup_lock:
        for key in _reservation_paths.pop(reservation_id, []):
            if _dest_reservations.get(key) == reservation_id:
                del _dest_reservations[key]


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


def _makedirs(path, durable=False):
    """``os.makedirs(path, exist_ok=True)``; when ``durable``, also fsync the
    parent of every directory it created so the new entries survive power loss."""
    created = []
    probe = path
    while probe and not os.path.isdir(probe):
        created.append(probe)
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    os.makedirs(path, exist_ok=True)
    if durable:
        for new_dir in reversed(created):
            _fsync_dir(os.path.dirname(new_dir))


def _is_media_anchor_path(path, snapshot_os):
    """True when ``path`` refers to the reserved ``.fshub_media.json`` anchor file."""
    sep = '\\' if snapshot_os == 'Windows' else '/'
    return path.rstrip(sep).rsplit(sep, 1)[-1] == media_mod.MARKER_FILENAME


def _online_media_mounts():
    """Online registered portable media as ``(norm_mount, real_mount, record)``, longest first."""
    if not any(media_mod.has_portable_binding(m) for m in media_mod.load_registered_media()):
        return []  # nothing can be online; skip the slow volume detection
    try:
        registered, _ = media_mod.get_online_media_status()
    except Exception:  # noqa: BLE001
        return []
    mounts = []
    for m in registered:
        if m.get('portable', True) and m.get('online') and m.get('mount_path'):
            mp = os.path.realpath(m['mount_path'])
            mounts.append((os.path.normcase(mp).rstrip(os.sep) or os.sep, mp, m))
    # Longest mount prefix first for nested mounts
    mounts.sort(key=lambda item: len(item[1]), reverse=True)
    return mounts


def _media_containing(real_path, online_media):
    """Return ``(record, real_mount)`` of the online medium holding ``real_path``, or None."""
    norm = os.path.normcase(real_path)
    for norm_mp, raw_mp, m in online_media:
        if norm == norm_mp or norm.startswith(norm_mp.rstrip(os.sep) + os.sep):
            return m, raw_mp
    return None


def _resolve_explicit_paths(paths, snapshot_os, local_owner):
    """Expand explicit file/directory paths on the local filesystem into file_info dicts.

    Skips reserved ``.fshub_media.json`` anchor files and resolves per-file
    storage ownership when a path lives inside an online registered portable medium.
    """
    online_media = _online_media_mounts()

    def _owner_for_path(real_file):
        hit = _media_containing(real_file, online_media)
        if hit:
            m, raw_mp = hit
            rel = media_mod.to_media_relative_path(raw_mp, real_file)
            return {
                'owner_key': f"media:{m['media_id']}",
                'hash_owner_key': f"media:{m['media_id']}",
                'owner_type': 'media',
                'owner_id': m['media_id'],
                'owner_name': m.get('name') or m['media_id'],
            }, rel, 'Portable'
        return local_owner, real_file, snapshot_os

    selected = []
    seen = set()

    def _add_file(fp):
        if os.path.basename(fp) == media_mod.MARKER_FILENAME:
            return
        real = os.path.realpath(fp)
        if real in seen:
            return
        seen.add(real)
        st = os.stat(fp, follow_symlinks=False)
        owner, logical_path, item_os = _owner_for_path(real)
        selected.append({
            'name': os.path.basename(fp),
            'dir_path': os.path.dirname(fp),
            'full_path': fp,
            '_snap_path': logical_path,
            '_source_owner': owner,
            '_snapshot_os': item_os,
            'size': st.st_size,
            'created': int(st.st_ctime),
            'modified': int(st.st_mtime),
            'accessed': int(st.st_atime),
            'cloud_state': None,
        })

    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError('Each path in paths must be a non-empty string')
        p = os.path.abspath(raw)
        if not os.path.exists(p):
            raise ValueError(f'Source path does not exist: {raw}')
        if is_reparse_path(p):
            raise ValueError(f'Refusing to transfer a symlink or junction directly: {raw}')
        if os.path.isfile(p):
            _add_file(p)
        elif os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
                # Never leave the selected tree: os.walk(followlinks=False) still
                # descends into Windows directory junctions.
                dirnames[:] = sorted(
                    d for d in dirnames
                    if not is_reparse_path(os.path.join(dirpath, d))
                )
                for fname in sorted(filenames):
                    fp = os.path.join(dirpath, fname)
                    if os.path.islink(fp):
                        continue
                    try:
                        _add_file(fp)
                    except OSError:
                        continue
    return selected


def _resolve_target(data):
    """Resolve destination directory and optional portable media binding.

    Supports either:
    - ``target_media_id`` (+ optional ``target_subpath``) for portable disks
    - ``target_path`` (absolute local directory path)
    """
    target_media_id = (data.get('target_media_id') or '').strip() if isinstance(
        data.get('target_media_id', ''), str) else None
    if target_media_id is None:
        return None, ({'error': 'target_media_id must be a string'}, 400)

    target_subpath = data.get('target_subpath', '')
    if not isinstance(target_subpath, str):
        return None, ({'error': 'target_subpath must be a string'}, 400)

    target_path = data.get('target_path', '')
    if not isinstance(target_path, str):
        return None, ({'error': 'target_path must be a string'}, 400)

    target_media = None
    target_media_mount = ''

    if target_media_id:
        target_media = media_mod.get_media_by_id(target_media_id)
        if target_media is None:
            return None, ({'error': f'Unknown target_media_id: {target_media_id}'}, 400)
        target_media_mount = media_mod.resolve_media_mount_path(target_media_id) or ''
        if not target_media_mount:
            return None, ({
                'error': (
                    f"Target media '{target_media.get('name') or target_media_id}' "
                    f"is not currently mounted on this machine"
                ),
            }, 400)
        try:
            resolved_dir = media_mod.from_media_relative_path(target_media_mount, target_subpath)
            ensure_within(target_media_mount, resolved_dir, what='target_subpath')
        except (ValueError, UnsafePathError) as e:
            return None, ({'error': str(e)}, 400)
        target_path = resolved_dir
    else:
        if not target_path:
            return None, ({'error': 'target_path must be a non-empty string'}, 400)
        if not os.path.isabs(target_path):
            return None, ({'error': 'target_path must be an absolute path'}, 400)
        # A plain path inside an online registered medium *is* that medium:
        # record it as such, or later moves off the medium cannot retire it.
        hit = _media_containing(os.path.realpath(target_path), _online_media_mounts())
        if hit:
            target_media, target_media_mount = hit
            target_media_id = target_media['media_id']

    if os.path.exists(target_path) and not os.path.isdir(target_path):
        return None, ({'error': 'target_path must be a directory'}, 400)

    target_media_dev = None
    if target_media_mount:
        try:
            target_media_dev = _device_of(target_media_mount)
        except OSError as e:
            return None, ({'error': f'Target media mount is not accessible: {e}'}, 400)

    return {
        'target_path': os.path.realpath(target_path),
        'raw_target_path': target_path,
        'target_media_id': target_media_id,
        'target_media_name': (target_media.get('name') if target_media else '') or '',
        'target_media_mount': os.path.realpath(target_media_mount) if target_media_mount else '',
        'target_media_dev': target_media_dev,
    }, None


def _device_of(path):
    return os.stat(path).st_dev


def _check_target_mounted(mount, dev):
    """Fail closed once the target medium is unmounted or replaced: writing on
    would land in the bare mountpoint directory on the host disk."""
    if dev is None:
        return
    try:
        current = _device_of(mount)
    except OSError:
        current = None
    if current != dev:
        raise OSError(f'Target medium is no longer mounted at {mount}; transfer stopped')


def _prepare_backup(data, backup_type):
    snapshot_filename = data.get('snapshot_filename', '')
    explicit_paths = data.get('paths', None)

    if explicit_paths is not None:
        if not isinstance(explicit_paths, list) or not explicit_paths:
            return None, ({'error': 'paths must be a non-empty list of file/directory paths'}, 400)
    elif not isinstance(snapshot_filename, str) or not snapshot_filename:
        return None, ({'error': 'snapshot_filename must be a non-empty string'}, 400)

    mode = data.get('mode', 'copy')
    if mode not in ('copy', 'move'):
        return None, ({'error': "mode must be 'copy' or 'move'"}, 400)
    if mode == 'move' and backup_type != 'folder':
        return None, ({'error': "mode='move' is only supported for folder transfers"}, 400)

    dry_run = data.get('dry_run', False)
    if not isinstance(dry_run, bool):
        return None, ({'error': 'dry_run must be a boolean'}, 400)

    skip_existing_replicas = data.get('skip_existing_replicas', False)
    if not isinstance(skip_existing_replicas, bool):
        return None, ({'error': 'skip_existing_replicas must be a boolean'}, 400)

    target_info, target_err = _resolve_target(data)
    if target_err:
        return None, target_err

    local_device_id = get_machine_id()
    source_owner_key = local_device_id
    source_hash_owner = local_device_id
    source_owner_type = 'device'
    source_owner_id = local_device_id
    source_owner_name = ''
    source_media_mount = ''
    snapshot_os = 'Windows' if os.name == 'nt' else 'Linux'

    filter_in = data.get('filter_in', [])
    filter_out = data.get('filter_out', [])
    filter_error = validate_group_filters(filter_in, filter_out)
    if filter_error:
        return None, ({'error': filter_error}, 400)

    skipped_files = []
    meta = None

    if explicit_paths is not None and (filter_in or filter_out or skip_existing_replicas):
        # Fail closed: these options select from a snapshot. Silently ignoring
        # them would transfer -- and in move mode delete -- excluded files.
        return None, ({
            'error': (
                'filter_in, filter_out and skip_existing_replicas apply to snapshot '
                'sources only; clear them to transfer explicit paths'
            ),
        }, 400)

    if explicit_paths is not None:
        # Explicit paths always refer to live local filesystem paths; never let
        # an incidental snapshot selection rebase or reject them.
        snapshot_filename = ''
        from ..utils import get_system_info
        source_owner_name = get_system_info().get('device_name', local_device_id)
        local_owner = {
            'owner_key': local_device_id,
            'hash_owner_key': local_device_id,
            'owner_type': 'device',
            'owner_id': local_device_id,
            'owner_name': source_owner_name,
        }
        try:
            files_to_backup = _resolve_explicit_paths(explicit_paths, snapshot_os, local_owner)
        except ValueError as e:
            return None, ({'error': str(e)}, 400)
    else:
        meta = index_db.get_snapshot_meta(snapshot_filename)
        if meta is None:
            return None, ({'error': f'Snapshot not loaded: {snapshot_filename}'}, 400)
        snapshot_os = get_snapshot_os(snapshot_filename)
        is_portable_snap = bool(meta.get('media_id') and snapshot_os == 'Portable')

        if is_portable_snap:
            source_media_mount = media_mod.resolve_media_mount_path(meta['media_id']) or ''
            if not source_media_mount:
                return None, ({
                    'error': (
                        f"Source media '{meta.get('media_name') or meta['media_id']}' "
                        f"is not currently mounted on this machine"
                    ),
                }, 400)
            source_owner_key = f"media:{meta['media_id']}"
            source_owner_type = 'media'
            source_owner_id = meta['media_id']
            source_owner_name = meta.get('media_name') or meta['media_id']
        else:
            if meta['device_id'] and meta['device_id'] != local_device_id:
                return None, ({
                    'error': (
                        f"Snapshot belongs to another device ({meta['device_name']}); "
                        f"run backup on that device instead"
                    ),
                }, 400)
            if meta.get('media_id'):
                source_owner_key = f"media:{meta['media_id']}"
                source_owner_type = 'media'
                source_owner_id = meta['media_id']
                source_owner_name = meta.get('media_name') or meta['media_id']
            else:
                source_owner_key = meta['device_id'] or local_device_id
                source_owner_id = source_owner_key
                source_owner_name = meta.get('device_name') or ''
        # Absolute host paths (incl. media scanned before they had a portable
        # binding) hash under the device; portable snapshots under the medium.
        source_hash_owner = index_db.snapshot_hash_owner(meta)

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
                disk_candidate = dict(candidate)
                if source_media_mount:
                    try:
                        disk_candidate['full_path'] = media_mod.from_media_relative_path(
                            source_media_mount, candidate['full_path'],
                        )
                    except ValueError as e:
                        return None, ({'error': f'Invalid portable path in snapshot: {e}'}, 400)
                if _file_still_matches_snapshot(disk_candidate):
                    skipped_files.append(candidate)
                else:
                    files_to_backup.append(candidate)
        else:
            files_to_backup = get_filtered_files(snapshot_filename, filter_in, filter_out)

        # Resolve portable source paths to local disk paths and exclude the
        # reserved .fshub_media.json anchor so transfers never clobber target identity.
        if source_media_mount:
            resolved = []
            for f in files_to_backup:
                if _is_media_anchor_path(f['full_path'], snapshot_os):
                    continue
                item = dict(f)
                item['_snap_path'] = f['full_path']
                try:
                    item['full_path'] = media_mod.from_media_relative_path(
                        source_media_mount, f['full_path'],
                    )
                except ValueError as e:
                    return None, ({'error': f'Invalid portable path in snapshot: {e}'}, 400)
                resolved.append(item)
            files_to_backup = resolved

    if not files_to_backup:
        msg = ('All selected files already exist on other devices/backups'
               if skipped_files else 'No files to backup with the given filters')
        return None, ({'error': msg, 'skipped_duplicates': len(skipped_files)}, 400)

    # Guard against overlapping folder transfers where writing one file's
    # destination would overwrite another selected source before it is read.
    # Also reject two selected files mapping to one destination (e.g. A/foo.bin
    # and B/foo.bin on two portable media): the second would silently replace
    # the first, and in move mode both sources would be deleted.
    # Keys are case-folded: the target may be case-insensitive (FAT/exFAT/NTFS)
    # even when the source is not, so A.bin and a.bin would be one file there.
    # On a case-sensitive target this only rejects a rare transfer, never loses data.
    dest_keys = []
    if backup_type == 'folder':
        src_set = {
            os.path.normcase(os.path.realpath(f['full_path'])).casefold() for f in files_to_backup
        }
        dest_owner = {}
        for f in files_to_backup:
            src_real = os.path.normcase(os.path.realpath(f['full_path'])).casefold()
            logical = f.get('_snap_path') or f['full_path']
            item_os = f.get('_snapshot_os') or snapshot_os
            rel = snapshot_relative_path(logical, item_os)
            dest_real = os.path.normcase(
                os.path.realpath(os.path.join(target_info['target_path'], *rel.split('/')))
            ).casefold()
            if dest_real in src_set and dest_real != src_real:
                return None, ({
                    'error': (
                        f"Overlapping transfer rejected: destination '{dest_real}' "
                        f"collides with another selected source file"
                    ),
                }, 400)
            if dest_real in dest_owner:
                return None, ({
                    'error': (
                        f"Duplicate destination rejected: '{dest_owner[dest_real]}' and "
                        f"'{f['full_path']}' would both be written to '{dest_real}'"
                    ),
                }, 400)
            dest_owner[dest_real] = f['full_path']
        dest_keys = list(dest_owner)

    target_name = (
        data.get('backup_target_name')
        or target_info['target_media_name']
        or 'backup_target'
    )

    return {
        'snapshot_filename': snapshot_filename,
        'snapshot_os': snapshot_os,
        'mode': mode,
        'source_device_id': meta['device_id'] if meta else local_device_id,
        'source_owner_key': source_owner_key,
        'source_hash_owner': source_hash_owner,
        'source_owner_type': source_owner_type,
        'source_owner_id': source_owner_id,
        'source_owner_name': source_owner_name,
        'target_path': target_info['target_path'],
        'target_media_id': target_info['target_media_id'],
        'target_media_name': target_info['target_media_name'],
        'target_media_mount': target_info['target_media_mount'],
        'target_media_dev': target_info['target_media_dev'],
        'files': files_to_backup,
        'dest_keys': dest_keys,
        'skipped_files': skipped_files,
        'meta': {
            'backup_target_name': target_name,
            'backup_name': data.get('backup_name', 'backup'),
            'mode': mode,
            'filter_in': filter_in,
            'filter_out': filter_out,
            'snapshot': snapshot_filename,
            'source_device_id': meta['device_id'] if meta else local_device_id,
            'source_owner_key': source_owner_key,
            'target_media_id': target_info['target_media_id'],
            'target_media_name': target_info['target_media_name'],
            # Location holding the destination paths: the medium, or this machine
            # for a plain target_path. Used to match later moves of those files.
            'target_owner_key': (
                f"media:{target_info['target_media_id']}"
                if target_info['target_media_id'] else local_device_id
            ),
            'backup_type': backup_type,
            'target_path': target_info['raw_target_path'],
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
        total_bytes = sum(int(f.get('size') or 0) for f in ctx['files'])
        return jsonify({
            'success': True,
            'mode': ctx['mode'],
            'target_path': ctx['target_path'],
            'target_media_id': ctx['target_media_id'],
            'target_media_name': ctx['target_media_name'],
            'files_found': len(ctx['files']),
            'total_bytes': total_bytes,
            'skipped_duplicates': len(ctx['skipped_files']),
            'files_to_backup': ctx['files'],
            'dry_run': True,
        })

    reservation_id, conflict = _reserve_destinations(ctx['dest_keys'])
    if conflict:
        return jsonify({
            'error': f"Destination '{conflict}' is being written by another running transfer",
        }), 409

    try:
        log, run_id = _open_log(
            ctx['meta']['backup_target_name'], ctx['meta']['backup_name'],
            len(ctx['files']), ctx['meta'],
        )
    except (UnsafePathError, OSError) as e:
        _release_destinations(reservation_id)
        return jsonify({'error': str(e)}), 400

    for sf in ctx['skipped_files']:
        log.record(sf['full_path'], '', sf.get('size', 0), 'skipped_duplicate',
                   'exists_elsewhere', file_hash=sf.get('hash'))

    task_id = _create_task(
        len(ctx['files']),
        skipped_duplicates=len(ctx['skipped_files']),
        mode=ctx['mode'],
    )
    threading.Thread(
        target=perform_folder_backup,
        args=(
            task_id,
            ctx['files'],
            ctx['target_path'],
            log,
            ctx['snapshot_os'],
            ctx['mode'],
            run_id,
            {
                'owner_key': ctx['source_owner_key'],
                'hash_owner_key': ctx['source_hash_owner'],
                'owner_type': ctx['source_owner_type'],
                'owner_id': ctx['source_owner_id'],
                'owner_name': ctx['source_owner_name'],
            },
            {
                'media_id': ctx['target_media_id'],
                'media_name': ctx['target_media_name'],
                'mount_path': ctx['target_media_mount'],
                'dev': ctx['target_media_dev'],
            } if ctx['target_media_id'] else None,
            reservation_id,
        ),
        daemon=True,
    ).start()

    return jsonify({
        'success': True,
        'task_id': task_id,
        'mode': ctx['mode'],
        'message': 'Move started' if ctx['mode'] == 'move' else 'Backup started',
        'files_to_backup': len(ctx['files']),
        'skipped_duplicates': len(ctx['skipped_files']),
    })


@backup_bp.route('/api/v1/transfer', methods=['POST'])
def create_transfer():
    """Single-pass copy or move (offload) of files/directories to a target path or portable media."""
    return create_folder_backup()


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

                    file_info = files_to_backup[files_processed]
                    source_path = file_info['full_path']

                    try:
                        file_size = os.path.getsize(source_path)
                    except OSError as e:
                        _record(task_id, log, source_path, zip_filename, 0, e)
                        files_processed += 1
                        continue

                    if chunk_size > 0 and chunk_size + file_size > max_file_size:
                        break

                    # Name members after the snapshot path (portable media paths
                    # are mount-independent), while still reading the disk path.
                    arcname = snapshot_relative_path(
                        file_info.get('_snap_path') or source_path,
                        file_info.get('_snapshot_os') or snapshot_os,
                    )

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


# Persisting hash records and ledger events one file at a time cost roughly a
# dozen SQLite connections and several commits per file, which dominated
# small-file transfers. Metadata is therefore buffered and persisted per batch.
# In move mode, a batch's sources are only unlinked after that batch's metadata
# has been persisted, so the "metadata before source removal" ordering holds.
METADATA_BATCH_FILES = 256
METADATA_BATCH_SECONDS = 2.0


def _same_file_state(a, b):
    return (
        a.st_ino == b.st_ino
        and a.st_dev == b.st_dev
        and a.st_size == b.st_size
        and a.st_mtime_ns == b.st_mtime_ns
    )


class _TransferBatch:
    """Buffer per-file replica metadata of a folder transfer and persist it in batches."""

    def __init__(self, task_id, log, mode, run_id, target_owner, target_dev=None):
        self.task_id = task_id
        self.log = log
        self.mode = mode
        self.run_id = run_id
        self.target_owner = target_owner
        self.target_dev = target_dev  # device of the target medium, if any
        self._pending = []
        self._last_flush = time.monotonic()

    def add(self, item):
        self._pending.append(item)
        if (len(self._pending) >= METADATA_BATCH_FILES
                or time.monotonic() - self._last_flush >= METADATA_BATCH_SECONDS):
            self.flush()

    def flush(self):
        items, self._pending = self._pending, []
        self._last_flush = time.monotonic()
        items = self._drop_changed_destinations(items)
        if not items:
            return
        try:
            self._persist_metadata(items)
        except Exception as meta_err:  # noqa: BLE001
            if self.mode == 'move':
                # Never delete sources if replica accounting failed to persist.
                for it in items:
                    _record(self.task_id, self.log, it['source_logical_path'],
                            it['dest_full_path'], it['size'],
                            error=f'Failed to persist replica metadata (source kept): {meta_err}',
                            file_hash=it['file_hash'], dest_rel_path=it['dest_rel_path'])
            else:
                # Files were copied, but replica accounting may not see them.
                _record_metadata_warning(
                    self.task_id, items,
                    f'Copied, but replica metadata could not be recorded: {meta_err}',
                )
            return
        if self.mode == 'move':
            self._remove_sources(items)

    def _drop_changed_destinations(self, items):
        """Never publish metadata for a destination that no longer holds our bytes."""
        kept = []
        changed = []
        for it in items:
            try:
                ok = _same_file_state(
                    os.stat(it['dest_full_path'], follow_symlinks=False), it['dest_stat'])
                # Written somewhere other than the medium (it was unmounted mid-copy).
                if self.target_dev is not None and it['dest_stat'].st_dev != self.target_dev:
                    ok = False
            except OSError:
                ok = False
            (kept if ok else changed).append(it)
        if not changed:
            return kept
        if self.mode == 'move':
            for it in changed:
                _record(self.task_id, self.log, it['source_logical_path'], it['dest_full_path'],
                        it['size'],
                        error=(
                            'Destination changed before replica metadata was recorded; '
                            'kept source intact'
                        ),
                        file_hash=it['file_hash'], dest_rel_path=it['dest_rel_path'])
        else:
            _record_metadata_warning(
                self.task_id, changed,
                'Destination changed after copying; replica metadata not recorded',
            )
        return kept

    def _persist_metadata(self, items):
        target_owner_key = self.target_owner['owner_key'] if self.target_owner else ''
        # Additions only count while the target's active snapshot is still the
        # one they were made on top of (see index_db._LedgerView).
        base_snapshot = (
            index_db.get_active_snapshot_filename(target_owner_key) if target_owner_key else ''
        )
        hashes_by_owner = {}
        add_events = []
        for it in items:
            src_owner_key = it['source_owner']['owner_key']
            src_hash_owner = it['source_owner'].get('hash_owner_key') or src_owner_key
            if self.mode == 'copy' and src_hash_owner:
                hashes_by_owner.setdefault(src_hash_owner, []).append({
                    'full_path': it['source_logical_path'],
                    'size': it['size'],
                    'mtime': it['src_mtime'],
                    'algorithm': 'sha256',
                    'full_hash': it['file_hash'],
                    'hashed_at': it['copied_at'],
                })
            if target_owner_key and it['dest_rel_path']:
                hashes_by_owner.setdefault(target_owner_key, []).append({
                    'full_path': it['dest_rel_path'],
                    'size': it['size'],
                    'mtime': it['dest_mtime'],
                    'algorithm': 'sha256',
                    'full_hash': it['file_hash'],
                    'hashed_at': it['copied_at'],
                })
                add_events.append({
                    'timestamp': it['copied_at'],
                    'action': 'add',
                    'owner_key': target_owner_key,
                    'owner_type': 'media',
                    'owner_id': self.target_owner['owner_id'],
                    'owner_name': self.target_owner['owner_name'],
                    'path': it['dest_rel_path'],
                    'size': it['size'],
                    'mtime': it['dest_mtime'],
                    'file_hash': it['file_hash'],
                    'algorithm': 'sha256',
                    'run_id': self.run_id,
                    'related_owner_key': src_owner_key,
                    'related_path': it['source_logical_path'],
                    'base_snapshot': base_snapshot,
                })

        for owner_key, entries in hashes_by_owner.items():
            index_db.append_hash_records(owner_key, entries)
        # Move mode deletes the sources next, so the records of where their
        # content now lives must be durable first (one fsync per batch). Hash
        # records are a recomputable cache and stay best-effort.
        durable = self.mode == 'move'
        if add_events:
            index_db.append_ledger_events(target_owner_key, add_events, durable=durable)

        if self.mode == 'move':
            # Persist destination backup log entries before deleting sources
            # (especially critical for non-media target_path moves).
            for it in items:
                self.log.record(
                    it['source_logical_path'], it['dest_full_path'], it['size'],
                    'backup', 'success', file_hash=it['file_hash'],
                    dest_rel_path=it['dest_rel_path'],
                )
            self.log.sync()

    @staticmethod
    def _removal_blocker(it):
        """Reason the source must be kept, or None when it may be unlinked."""
        try:
            if not _same_file_state(
                    os.stat(it['source_path'], follow_symlinks=False), it['src_stat']):
                return f"Source file changed before removal; kept source intact: {it['source_path']}"
        except OSError as e:
            return f'Cannot verify source before removal: {e}'
        try:
            if not _same_file_state(
                    os.stat(it['dest_full_path'], follow_symlinks=False), it['dest_stat']):
                return (
                    'Destination changed before source removal; kept source intact: '
                    f"{it['dest_full_path']}"
                )
        except OSError as e:
            return f'Destination missing before source removal; kept source intact: {e}'
        return None

    def _removal_event(self, it):
        owner = it['source_owner']
        return {
            'timestamp': int(time.time()),
            'action': 'remove',
            'owner_key': owner['owner_key'],
            'owner_type': owner['owner_type'],
            'owner_id': owner['owner_id'],
            'owner_name': owner['owner_name'],
            'path': it['source_logical_path'],
            'size': it['size'],
            'mtime': it['src_mtime'],
            'file_hash': it['file_hash'],
            'algorithm': 'sha256',
            'run_id': self.run_id,
            'related_owner_key': self.target_owner['owner_key'] if self.target_owner else '',
            'related_path': it['dest_rel_path'] or it['dest_full_path'],
        }

    def _retract_additions(self, items):
        """Cancel our own ledger additions for destinations replaced after publication.

        Removals match by file identity, so this cancels exactly our addition and
        never whatever another writer put at the same path.
        """
        if not self.target_owner:
            return
        events = []
        for it in items:
            if not it['dest_rel_path']:
                continue
            events.append({
                'timestamp': int(time.time()),
                'action': 'remove',
                'owner_key': self.target_owner['owner_key'],
                'owner_type': 'media',
                'owner_id': self.target_owner['owner_id'],
                'owner_name': self.target_owner['owner_name'],
                'path': it['dest_rel_path'],
                'size': it['size'],
                'mtime': it['dest_mtime'],
                'file_hash': it['file_hash'],
                'algorithm': 'sha256',
                'run_id': self.run_id,
            })
        if events:
            try:
                index_db.append_ledger_events(self.target_owner['owner_key'], events)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def _remove_sources(self, items):
        # 1. Batching widens the window between writing a destination and
        #    unlinking its source, so verify both again first.
        ready = []
        replaced = []
        for it in items:
            blocker = self._removal_blocker(it)
            if blocker:
                if blocker.startswith('Destination'):
                    replaced.append(it)
                _record(self.task_id, self.log, it['source_logical_path'], it['dest_full_path'],
                        it['size'], error=f'Copied to destination, but {blocker}',
                        file_hash=it['file_hash'], dest_rel_path=it['dest_rel_path'])
                continue
            ready.append(it)
        self._retract_additions(replaced)

        # 2. Record removals BEFORE unlinking. A recorded removal whose unlink
        #    then fails only under-counts replicas; an unlink whose record is
        #    lost would leave a phantom replica behind.
        recorded = []
        by_owner = {}
        for it in ready:
            owner_key = it['source_owner']['owner_key']
            if owner_key:
                by_owner.setdefault(owner_key, []).append(it)
            else:
                recorded.append(it)
        for owner_key, group in by_owner.items():
            try:
                index_db.append_ledger_events(
                    owner_key, [self._removal_event(it) for it in group], durable=True,
                )
            except Exception as ledger_err:  # noqa: BLE001
                for it in group:
                    _record(self.task_id, self.log, it['source_logical_path'],
                            it['dest_full_path'], it['size'],
                            error=f'Failed to record source removal (source kept): {ledger_err}',
                            file_hash=it['file_hash'], dest_rel_path=it['dest_rel_path'])
                continue
            recorded.extend(group)

        # 3. Unlink, re-verifying immediately before each unlink.
        completed = []
        replaced = []
        for it in recorded:
            try:
                blocker = self._removal_blocker(it)
                if blocker:
                    if blocker.startswith('Destination'):
                        replaced.append(it)
                    raise OSError(blocker)
                os.unlink(it['source_path'])
            except OSError as rm_err:
                _record(self.task_id, self.log, it['source_logical_path'], it['dest_full_path'],
                        it['size'],
                        error=f'Copied to destination, but failed to remove source: {rm_err}',
                        file_hash=it['file_hash'], dest_rel_path=it['dest_rel_path'])
                continue
            completed.append(it)
        self._retract_additions(replaced)

        if not completed:
            return
        with backup_lock:
            task = backup_tasks.get(self.task_id)
            if task is not None:
                for it in completed:
                    task['completed_files'] += 1
                    task['removed_source_files'] = task.get('removed_source_files', 0) + 1
                    task['bytes_transferred'] = task.get('bytes_transferred', 0) + (it['size'] or 0)
                done = task['completed_files'] + task['failed_files']
                task['progress'] = int(done / task['total_files'] * 100) if task['total_files'] else 100
                task['current_file'] = completed[-1]['source_logical_path']


def perform_folder_backup(task_id, files_to_backup, target_path, log, snapshot_os,
                          mode='copy', run_id='', source_owner=None, target_media=None,
                          reservation_id=None):
    source_owner = source_owner or {}
    source_owner_key = source_owner.get('owner_key', '')
    source_owner_type = source_owner.get('owner_type', 'device')
    source_owner_id = source_owner.get('owner_id', source_owner_key)
    source_owner_name = source_owner.get('owner_name', '')

    target_media_id = (target_media or {}).get('media_id', '')
    target_media_name = (target_media or {}).get('media_name', '')
    target_media_mount = (target_media or {}).get('mount_path', '')
    target_media_dev = (target_media or {}).get('dev')
    target_owner_key = f'media:{target_media_id}' if target_media_id else ''

    batch = _TransferBatch(
        task_id, log, mode, run_id,
        {
            'owner_key': target_owner_key,
            'owner_id': target_media_id,
            'owner_name': target_media_name,
        } if target_owner_key else None,
        target_dev=target_media_dev,
    )

    try:
        if not _begin_task(task_id):
            _update_task(task_id, status='cancelled')
            return

        _check_target_mounted(target_media_mount, target_media_dev)
        _makedirs(target_path, durable=(mode == 'move'))

        for file_info in files_to_backup:
            if _task_status(task_id) == 'stopped':
                # Finalize files that were already copied before honoring the stop.
                batch.flush()
                _update_task(task_id, status='cancelled')
                return
            _check_target_mounted(target_media_mount, target_media_dev)

            item_owner = file_info.get('_source_owner') or source_owner
            item_owner_key = item_owner.get('owner_key', source_owner_key)
            item_owner_type = item_owner.get('owner_type', source_owner_type)
            item_owner_id = item_owner.get('owner_id', source_owner_id)
            item_owner_name = item_owner.get('owner_name', source_owner_name)
            item_hash_owner = item_owner.get('hash_owner_key') or item_owner_key
            item_snapshot_os = file_info.get('_snapshot_os') or snapshot_os

            source_path = file_info['full_path']
            source_logical_path = file_info.get('_snap_path') or source_path
            size = file_info.get('size', 0) or 0

            relative_path = snapshot_relative_path(source_logical_path, item_snapshot_os)
            dest_full_path = os.path.join(target_path, *relative_path.split('/'))
            dest_dir = os.path.dirname(dest_full_path)

            dest_rel_path = ''
            if target_media_mount:
                try:
                    dest_rel_path = media_mod.to_media_relative_path(
                        target_media_mount, dest_full_path,
                    )
                except ValueError:
                    dest_rel_path = ''

            tmp_dest = None
            dest_mtime = 0
            src_mtime = 0
            try:
                ensure_within(target_path, dest_dir, what='destination')
                _makedirs(dest_dir, durable=(mode == 'move'))
                ensure_within(target_path, dest_full_path, what='destination')
                if target_media_mount and dest_rel_path == '/' + media_mod.MARKER_FILENAME:
                    raise UnsafePathError(
                        f'Refusing to overwrite reserved media anchor: {dest_full_path}'
                    )
                if os.path.islink(dest_full_path):
                    raise UnsafePathError(f'Destination is a symlink: {dest_full_path}')
                if os.path.exists(dest_full_path) and os.path.samefile(source_path, dest_full_path):
                    raise UnsafePathError(f'Destination is the same file as source: {dest_full_path}')

                st_before = os.stat(source_path, follow_symlinks=False)
                src_mtime = int(st_before.st_mtime)

                # Single-pass read: stream source once while computing SHA-256
                # and writing into a sibling temp file.
                with tempfile.NamedTemporaryFile(
                        mode='wb', dir=dest_dir, prefix='.fshub_tmp_', delete=False) as dst:
                    tmp_dest = dst.name
                    file_hash = _copy_and_hash(source_path, dst)
                    dst.flush()
                    if mode == 'move':
                        # Never swallow fsync errors in move mode: source deletion
                        # requires durable destination data.
                        os.fsync(dst.fileno())

                # Verify source did not change mid-copy BEFORE replacing any
                # existing backup or persisting hashes.
                st_after = os.stat(source_path, follow_symlinks=False)
                if (
                    st_after.st_ino != st_before.st_ino
                    or st_after.st_dev != st_before.st_dev
                    or st_after.st_size != st_before.st_size
                    or st_after.st_mtime_ns != st_before.st_mtime_ns
                ):
                    raise OSError(
                        f'Source file changed during transfer; kept source intact: {source_path}'
                    )

                try:
                    shutil.copystat(source_path, tmp_dest)
                except OSError:
                    pass
                os.replace(tmp_dest, dest_full_path)
                tmp_dest = None
                if mode == 'move':
                    _fsync_dir(dest_dir)

                st_dest = os.stat(dest_full_path, follow_symlinks=False)
                size = st_dest.st_size
                dest_mtime = int(st_dest.st_mtime)
            except (OSError, UnsafePathError) as e:
                if tmp_dest:
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
                _record(task_id, log, source_logical_path, dest_full_path, size, e,
                        dest_rel_path=dest_rel_path)
                continue

            if mode == 'copy':
                _record(task_id, log, source_logical_path, dest_full_path, size,
                        file_hash=file_hash, dest_rel_path=dest_rel_path,
                        source_removed=False)
            else:
                _update_task(task_id, current_file=source_logical_path)

            # Hash records, ledger events and (move mode) the success log entry
            # plus source removal are persisted per batch by _TransferBatch.
            batch.add({
                'source_path': source_path,
                'source_logical_path': source_logical_path,
                'source_owner': {
                    'owner_key': item_owner_key,
                    'owner_type': item_owner_type,
                    'owner_id': item_owner_id,
                    'owner_name': item_owner_name,
                    'hash_owner_key': item_hash_owner,
                },
                'dest_full_path': dest_full_path,
                'dest_rel_path': dest_rel_path,
                'size': size,
                'src_mtime': src_mtime,
                'dest_mtime': dest_mtime,
                'src_stat': st_before,
                'dest_stat': st_dest,
                'file_hash': file_hash,
                'copied_at': int(time.time()),
            })

        batch.flush()
        _finish_task(task_id)

    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _update_task(task_id, status='error', error=str(e))
    finally:
        try:
            # No-op unless an unexpected error interrupted the loop: finalize
            # files whose copy already completed and verified.
            batch.flush()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        _release_destinations(reservation_id)
        log.close()
        try:
            index_db.sync_backups_from_disk()
            index_db.sync_ledger_from_disk()
        except Exception:  # noqa: BLE001
            pass
