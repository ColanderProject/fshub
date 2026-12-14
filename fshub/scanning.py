"""Shared scan logic for API and CLI usage.

Uses breadth-first traversal (BFS) built on ``os.scandir`` so top-level
directories appear immediately and can be browsed live while the scan is still
in progress.
"""

from collections import deque
from datetime import datetime
import gzip
import json
import os
import platform
import stat as stat_mod
import string
import threading
import time
import uuid

from . import media as media_mod
from .config import get_config
from .scan_logs import MAX_REPORTED_ERRORS, ScanRunLog, scan_duration
from .utils import get_system_info, join_snapshot_path


# These values are returned in os.stat_result.st_file_attributes on Windows.
_FILE_ATTRIBUTE_OFFLINE = 0x00001000
_FILE_ATTRIBUTE_PINNED = 0x00080000
_FILE_ATTRIBUTE_UNPINNED = 0x00100000
_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat_mod, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003)


def get_cloud_state(stat_result):
    """Return a coarse Windows cloud-file state without another system call."""
    attributes = getattr(stat_result, 'st_file_attributes', 0)
    if attributes & (_FILE_ATTRIBUTE_OFFLINE |
                     _FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
        return 'not_fully_local'
    if attributes & _FILE_ATTRIBUTE_PINNED:
        return 'pinned'
    if attributes & _FILE_ATTRIBUTE_UNPINNED:
        return 'evictable'
    return None


def _stat_entry(entry):
    """Stat a scandir entry without following symlinks."""
    return entry.stat(follow_symlinks=False)


def is_reparse_path(path):
    """Path-based twin of ``_is_reparse_dir``: symlinks and Windows directory junctions.

    ``os.walk(followlinks=False)`` still descends into junctions on Windows.
    """
    try:
        if os.path.islink(path):
            return True
    except OSError:
        return True
    if platform.system() == 'Windows':
        is_junction = getattr(os.path, 'isjunction', None)
        try:
            if is_junction is not None:
                return is_junction(path)
            return getattr(os.lstat(path), 'st_reparse_tag', 0) == _IO_REPARSE_TAG_MOUNT_POINT
        except OSError:
            return True
    return False


def _is_reparse_dir(entry):
    """True for symlinks / Windows directory junctions (not OneDrive cloud roots)."""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    if platform.system() == 'Windows':
        is_junction = getattr(os.path, 'isjunction', None)
        if is_junction is not None:
            try:
                return is_junction(entry.path)
            except OSError:
                return True
        # Python 3.8-3.11 fallback: inspect the reparse tag directly so
        # mount-point junctions are skipped while OneDrive cloud roots stay intact.
        try:
            st = os.lstat(entry.path)
            return getattr(st, 'st_reparse_tag', 0) == _IO_REPARSE_TAG_MOUNT_POINT
        except OSError:
            return True
    return False


def _normalize_prefix(path):
    """Normalize a path for prefix comparisons (no symlink resolution)."""
    return os.path.normcase(os.path.abspath(path))


def _canonical_path(path):
    """Like _normalize_prefix, but resolves symlinks so aliases compare equal."""
    return os.path.normcase(os.path.realpath(path))


def is_related_path(path_a, path_b):
    """True when one path is the other, or contains it."""
    if platform.system() == 'Windows' and '/' in (path_a, path_b):
        return True

    a = _canonical_path(path_a).rstrip(os.sep)
    b = _canonical_path(path_b).rstrip(os.sep)
    if a == b:
        return True
    return a.startswith(b + os.sep) or b.startswith(a + os.sep)


def _init_counters(counters, current_path):
    """Initialise shared counters once per scan run."""
    counters.setdefault('scanned_count', 0)
    counters.setdefault('scanned_size', 0)
    counters.setdefault('scanned_dirs', 0)
    counters.setdefault('errors', [])
    counters.setdefault('error_count', len(counters['errors']))
    counters['current_path'] = current_path


def _normalize_skip_prefixes(skip_prefixes):
    """Normalize configured skip prefixes."""
    return [_normalize_prefix(path).rstrip(os.sep) or os.sep
            for path in skip_prefixes if path]


def _should_skip_path(path, normalized_skip_prefixes):
    """Return True when a path is, or lives under, a configured skip prefix."""
    normalized_path = _normalize_prefix(path)
    for prefix in normalized_skip_prefixes:
        if normalized_path == prefix:
            return True
        if normalized_path.startswith(prefix.rstrip(os.sep) + os.sep):
            return True
    return False


def _record_error(counters, message, error_callback=None):
    """Count every error but keep only a bounded sample in task status."""
    counters['error_count'] += 1
    if len(counters['errors']) < MAX_REPORTED_ERRORS:
        counters['errors'].append(message)
    if error_callback:
        error_callback(message, counters)


class LiveScanTree:
    """Thread-safe in-memory tree populated incrementally during a BFS scan.

    Every discovered directory is indexed immediately and its file counts,
    logical/local/hardlink-deduped sizes, and subtree ``max_mtime`` are
    propagated upward to every ancestor so the File Explorer can browse a scan
    while it is still running.
    """

    def __init__(self, scan_id, scan_path, os_name, device_info=None,
                 media_id='', media_name=''):
        self.scan_id = scan_id
        self.virtual_name = f'live:{scan_id}'
        self.scan_path = scan_path
        self.os_name = os_name
        self.device_info = dict(device_info or {})
        self.media_id = media_id or ''
        self.media_name = media_name or ''
        self.start_time = int(time.time())
        self.lock = threading.RLock()
        self.records = []
        self.index = {}
        self.parent_of = {}
        self._seen_inodes = set()
        self.complete = False
        self.stopped = False

    def add_record(self, path_obj, parent_path=None):
        """Append one scanned directory and roll its deltas up to ancestors."""
        sizes = path_obj.get('s', [])
        files = path_obj.get('f', [])
        states = path_obj.get('c', [])
        times = path_obj.get('t', [])
        inodes = path_obj.get('i', [])
        nlinks = path_obj.get('l', [])
        devs = path_obj.get('v', [])
        path_str = path_obj.get('p', '')
        fallback_vol = (
            path_str[:2].upper()
            if self.os_name == 'Windows' and len(path_str) >= 2 and path_str[1] == ':'
            else ''
        )

        delta_s = 0
        delta_c = len(files)
        delta_ls = 0
        delta_lc = 0
        delta_us = 0
        max_mtime = 0

        for fi in range(delta_c):
            sz = sizes[fi] if fi < len(sizes) else 0
            st = states[fi] if fi < len(states) else None
            mt = times[fi][1] if fi < len(times) and times[fi] and len(times[fi]) > 1 else 0
            ino = inodes[fi] if fi < len(inodes) else None
            nl = nlinks[fi] if fi < len(nlinks) else 1
            vol = devs[fi] if fi < len(devs) and devs[fi] else fallback_vol

            delta_s += sz
            if mt and mt > max_mtime:
                max_mtime = mt
            if st != 'not_fully_local':
                delta_ls += sz
                delta_lc += 1
                is_dup = False
                if ino and nl and nl > 1:
                    inode_key = (vol, ino)
                    if inode_key in self._seen_inodes:
                        is_dup = True
                    else:
                        self._seen_inodes.add(inode_key)
                if not is_dup:
                    delta_us += sz

        path_obj['S'] = delta_s
        path_obj['C'] = delta_c
        path_obj['LS'] = delta_ls
        path_obj['LC'] = delta_lc
        path_obj['US'] = delta_us
        path_obj['MM'] = max_mtime

        with self.lock:
            idx = len(self.records)
            if idx == 0:
                path_obj.setdefault('os_name', self.os_name)
                if self.device_info:
                    path_obj.setdefault('device_name', self.device_info.get('device_name', ''))
                    path_obj.setdefault('device_id', self.device_info.get('thumbprint', ''))
                    path_obj.setdefault('host_name', self.device_info.get('host_name', ''))
                if self.media_id:
                    path_obj['media_id'] = self.media_id
                if self.media_name:
                    path_obj['media_name'] = self.media_name

            self.records.append(path_obj)
            self.index[path_obj['p']] = idx

            if parent_path is not None and parent_path in self.index:
                parent_idx = self.index[parent_path]
                if parent_idx != idx:
                    self.parent_of[idx] = parent_idx
                    cur = parent_idx
                    while cur is not None:
                        anc = self.records[cur]
                        anc['S'] += delta_s
                        anc['C'] += delta_c
                        anc['LS'] += delta_ls
                        anc['LC'] += delta_lc
                        anc['US'] += delta_us
                        if max_mtime > anc['MM']:
                            anc['MM'] = max_mtime
                        cur = self.parent_of.get(cur)

    def get_record(self, path=None, index=None):
        with self.lock:
            if path is not None:
                idx = self.index.get(path)
                if idx is None:
                    return None
                rec = self.records[idx]
            elif index is not None:
                if not (0 <= index < len(self.records)):
                    return None
                rec = self.records[index]
            else:
                return None

            # Return a shallow copy of the record + child summaries under the lock
            child_totals = {}
            for dname in rec.get('d', []):
                cp = join_snapshot_path(rec['p'], dname, snapshot_os=self.os_name)
                cidx = self.index.get(cp)
                if cidx is not None:
                    cobj = self.records[cidx]
                    child_totals[dname] = {
                        'scanned': True,
                        'S': cobj.get('S', 0),
                        'C': cobj.get('C', 0),
                        'LS': cobj.get('LS', 0),
                        'LC': cobj.get('LC', 0),
                        'US': cobj.get('US', 0),
                        'MM': cobj.get('MM', 0),
                    }
                else:
                    child_totals[dname] = {
                        'scanned': False,
                        'S': 0, 'C': 0, 'LS': 0, 'LC': 0, 'US': 0, 'MM': 0,
                    }

            return {
                'p': rec['p'],
                'f': list(rec.get('f', [])),
                's': list(rec.get('s', [])),
                't': list(rec.get('t', [])),
                'c': list(rec.get('c', [])),
                'd': list(rec.get('d', [])),
                'T': list(rec.get('T', [])),
                'S': rec.get('S', 0),
                'C': rec.get('C', 0),
                'LS': rec.get('LS', 0),
                'LC': rec.get('LC', 0),
                'US': rec.get('US', 0),
                'MM': rec.get('MM', 0),
                'child_totals': child_totals,
                'scanned_dirs': len(self.records),
            }


def _scan_bfs(roots, counters, result_callback=None, skip_prefixes=None,
              error_callback=None, stop_event=None, live_tree=None,
              root_parent_map=None):
    """Breadth-first scan built on ``os.scandir``."""
    result = []
    normalized_skip_prefixes = _normalize_skip_prefixes(skip_prefixes or [])
    queue = deque()
    for root_path in roots:
        if _should_skip_path(root_path, normalized_skip_prefixes):
            continue
        parent = root_parent_map.get(root_path) if root_parent_map else None
        queue.append((root_path, parent))

    last_cb_time = 0.0

    def maybe_callback(force=False):
        nonlocal last_cb_time
        if not result_callback:
            return
        now = time.monotonic()
        if force or (now - last_cb_time) >= 0.25:
            last_cb_time = now
            result_callback(counters)

    while queue:
        if stop_event is not None and stop_event.is_set():
            break

        current_dir, parent_path = queue.popleft()
        if _should_skip_path(current_dir, normalized_skip_prefixes):
            continue

        counters['current_path'] = current_dir
        maybe_callback()

        path_obj = {
            'p': current_dir,
            'f': [],
            'd': [],
            't': [],
            'T': [],
            's': [],
            'c': [],
            'i': [],
            'l': [],
            'v': [],
        }

        child_dirs_to_enqueue = []
        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    if stop_event is not None and stop_event.is_set():
                        break
                    entry_path = entry.path
                    if _should_skip_path(entry_path, normalized_skip_prefixes):
                        continue
                    # Skip symlinks and Windows junctions uniformly so neither
                    # directory loops nor symlink targets are miscounted.
                    if _is_reparse_dir(entry):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError as e:
                        _record_error(
                            counters,
                            f"Error accessing {entry_path}: {str(e)}",
                            error_callback,
                        )
                        continue

                    if is_dir:
                        try:
                            stat = _stat_entry(entry)
                            path_obj['d'].append(entry.name)
                            path_obj['T'].append([
                                int(stat.st_ctime),
                                int(stat.st_mtime),
                                int(stat.st_atime),
                            ])
                            child_dirs_to_enqueue.append(entry_path)
                        except OSError as e:
                            _record_error(
                                counters,
                                f"Error accessing directory {entry_path}: {str(e)}",
                                error_callback,
                            )
                    else:
                        try:
                            stat = _stat_entry(entry)
                            st_ino = getattr(stat, 'st_ino', 0) or 0
                            st_nlink = getattr(stat, 'st_nlink', 1) or 1
                            st_dev = getattr(stat, 'st_dev', 0) or 0
                            # On Windows, DirEntry.stat() uses FindFirstFile data
                            # where st_ino/st_nlink/st_dev are 0. Query os.stat() only for
                            # non-trivial files (>= 4KB) when st_ino is missing so
                            # NTFS hardlink dedup stays accurate without stalling on
                            # millions of tiny files.
                            if st_ino == 0 and stat.st_size >= 4096 and platform.system() == 'Windows':
                                try:
                                    full_stat = os.stat(entry_path, follow_symlinks=False)
                                    st_ino = getattr(full_stat, 'st_ino', 0) or 0
                                    st_nlink = getattr(full_stat, 'st_nlink', 1) or 1
                                    st_dev = getattr(full_stat, 'st_dev', 0) or 0
                                except OSError:
                                    pass
                            path_obj['f'].append(entry.name)
                            path_obj['s'].append(stat.st_size)
                            path_obj['c'].append(get_cloud_state(stat))
                            path_obj['t'].append([
                                int(stat.st_ctime),
                                int(stat.st_mtime),
                                int(stat.st_atime),
                            ])
                            path_obj['i'].append(st_ino)
                            path_obj['l'].append(st_nlink)
                            path_obj['v'].append(st_dev)
                            counters['scanned_count'] += 1
                            counters['scanned_size'] += stat.st_size
                        except OSError as e:
                            _record_error(
                                counters,
                                f"Error accessing file {entry_path}: {str(e)}",
                                error_callback,
                            )
        except OSError as e:
            _record_error(
                counters,
                f"Error accessing directory {current_dir}: {str(e)}",
                error_callback,
            )
            continue

        # Sort entries deterministically for cleaner browsing & reproducible tests
        if path_obj['f']:
            order = sorted(range(len(path_obj['f'])), key=lambda k: path_obj['f'][k])
            for key in ('f', 's', 'c', 't', 'i', 'l', 'v'):
                path_obj[key] = [path_obj[key][k] for k in order]

        if path_obj['d']:
            order = sorted(range(len(path_obj['d'])), key=lambda k: path_obj['d'][k])
            path_obj['d'] = [path_obj['d'][k] for k in order]
            path_obj['T'] = [path_obj['T'][k] for k in order]
            child_dirs_to_enqueue = [child_dirs_to_enqueue[k] for k in order]

        counters['scanned_dirs'] = counters.get('scanned_dirs', 0) + 1
        result.append(path_obj)
        if live_tree is not None:
            live_tree.add_record(path_obj, parent_path=parent_path)

        for child_path in child_dirs_to_enqueue:
            queue.append((child_path, current_dir))

        maybe_callback()

    maybe_callback(force=True)
    return result


def scan_windows_drives(counters, result_callback=None, skip_prefixes=None,
                        error_callback=None, stop_event=None, live_tree=None):
    """Scan all Windows drives when path is '/' on Windows (BFS)."""
    normalized_skip_prefixes = _normalize_skip_prefixes(skip_prefixes or [])
    _init_counters(counters, '/')

    drives = [f'{letter}:\\' for letter in string.ascii_uppercase
              if os.path.exists(f'{letter}:\\')
              and not _should_skip_path(f'{letter}:\\', normalized_skip_prefixes)]

    root_obj = {
        'p': '/',
        'f': [],
        'd': [drive[:2] for drive in drives],
        't': [],
        'T': [],
        's': [],
        'c': [],
        'i': [],
        'l': [],
    }

    for drive in drives:
        try:
            stat = os.stat(drive)
            root_obj['T'].append([
                int(stat.st_ctime),
                int(stat.st_mtime),
                int(stat.st_atime),
            ])
        except OSError as e:
            root_obj['T'].append([0, 0, 0])
            _record_error(
                counters,
                f"Error accessing directory {drive}: {str(e)}",
                error_callback,
            )

    all_results = [root_obj]
    if live_tree is not None:
        live_tree.add_record(root_obj, parent_path=None)

    root_parent_map = {drive: '/' for drive in drives}
    drive_results = _scan_bfs(
        drives,
        counters,
        result_callback=result_callback,
        skip_prefixes=skip_prefixes,
        error_callback=error_callback,
        stop_event=stop_event,
        live_tree=live_tree,
        root_parent_map=root_parent_map,
    )
    all_results.extend(drive_results)
    return all_results


def scan(path, counters, result_callback=None, skip_prefixes=None,
         error_callback=None, stop_event=None, live_tree=None):
    """Scan a directory in BFS order and return structured directory records."""
    _init_counters(counters, path)
    return _scan_bfs(
        [path],
        counters,
        result_callback=result_callback,
        skip_prefixes=skip_prefixes,
        error_callback=error_callback,
        stop_event=stop_event,
        live_tree=live_tree,
    )


def _strip_runtime_fields(item):
    """Return a clean dict for JSON serialization (without computed S/C/LS/...)."""
    return {k: v for k, v in item.items() if k not in ('S', 'C', 'LS', 'LC', 'US', 'MM')}


def save_scan_result(scan_result, use_index=False):
    """Save scan results to the configured snapshot directory."""
    config = get_config()
    snapshot_dir = config.snapshot_dir
    os.makedirs(snapshot_dir, exist_ok=True)

    filename_base = f'snapshot_{int(time.time())}_{len(scan_result)}_{uuid.uuid4().hex[:8]}'

    if use_index:
        index_filename = f"{filename_base}_index.jsonl.gz"
        bin_filename = f"{filename_base}.bin.gz"

        index_filepath = os.path.join(snapshot_dir, index_filename)
        bin_filepath = os.path.join(snapshot_dir, bin_filename)

        index_data = []
        with gzip.open(bin_filepath, 'wt', encoding='utf-8') as bin_file:
            for item in scan_result:
                clean = _strip_runtime_fields(item)
                compressed_item = {k: v for k, v in clean.items() if k != 'p'}
                original_path = clean['p']
                compressed_str = json.dumps(compressed_item)
                bin_file.write(compressed_str + '\n')
                index_data.append({
                    'p': original_path,
                    'compressed_length': len(compressed_str),
                })

        with gzip.open(index_filepath, 'wt', encoding='utf-8') as index_file:
            for idx_item in index_data:
                index_file.write(json.dumps(idx_item) + '\n')

        return {
            'result_file': index_filename,
            'result_path': index_filepath,
            'data_file': bin_filename,
            'data_path': bin_filepath,
        }

    filename = f"{filename_base}.jsonl.gz"
    filepath = os.path.join(snapshot_dir, filename)

    with gzip.open(filepath, 'wt', encoding='utf-8') as f:
        for item in scan_result:
            f.write(json.dumps(_strip_runtime_fields(item)) + '\n')

    return {
        'result_file': filename,
        'result_path': filepath,
    }


def _default_host_skip_paths(scan_path):
    """Return pseudo-filesystems and online portable media mounts to skip on host scans."""
    skips = []
    if platform.system() == 'Linux':
        norm_scan = os.path.normcase(os.path.realpath(scan_path)).rstrip(os.sep) or os.sep
        if norm_scan == '/':
            skips.extend(['/proc', '/sys', '/dev', '/run'])
    try:
        skips.extend(media_mod.get_portable_mount_paths(exclude_mount=scan_path))
    except Exception:  # noqa: BLE001
        pass
    return skips


def _rewrite_records_for_portable_media(scan_result, mount_root):
    """Convert absolute mount paths inside ``scan_result`` to ``/``-prefixed portable paths."""
    mount_real = os.path.realpath(mount_root)
    rewritten = []
    for rec in scan_result:
        copy = dict(rec)
        raw_p = rec.get('p', '')
        try:
            copy['p'] = media_mod.to_media_relative_path(mount_real, raw_p)
        except ValueError:
            copy['p'] = '/' if raw_p == mount_root else raw_p
        rewritten.append(copy)
    return rewritten


def run_scan_to_snapshot(scan_path, use_index=False, counters=None,
                         result_callback=None, skip_prefixes=None, scan_id=None,
                         run_log=None, stop_event=None, live_tree=None,
                         media_id='', media_name='', auto_index=True,
                         skip_portable_mounts=True):
    """Run a scan, save its snapshot, optionally index it into SQLite, and log."""
    counters = counters if counters is not None else {}
    start_time = datetime.now()

    is_portable_media = False
    if media_id:
        reg_media = media_mod.get_media_by_id(media_id)
        if not media_name and reg_media:
            media_name = reg_media.get('name', '')
        # Only a medium recognizable on any machine gets mount-independent
        # (portable) paths. Unbound or legacy media keep host paths, as before
        # portable media existed, so their snapshots stay hashable and
        # backup-able on the scanning device.
        if media_mod.has_portable_binding(reg_media):
            resolved_mount = media_mod.resolve_media_mount_path(media_id)
            if not resolved_mount:
                raise ValueError(
                    f"Portable media '{media_name or media_id}' is currently offline"
                )
            norm_scan = os.path.normcase(os.path.realpath(scan_path)).rstrip(os.sep) or os.sep
            norm_mount = os.path.normcase(os.path.realpath(resolved_mount)).rstrip(os.sep) or os.sep
            if norm_scan != norm_mount:
                raise ValueError(
                    f"Portable media '{media_name or media_id}' must be scanned from "
                    f"its mount root ({resolved_mount}), not {scan_path}"
                )
            is_portable_media = True

    effective_skips = list(skip_prefixes or [])
    if skip_portable_mounts and not media_id:
        for auto_skip in _default_host_skip_paths(scan_path):
            if auto_skip not in effective_skips:
                effective_skips.append(auto_skip)

    counters['skip_prefixes'] = list(effective_skips)
    _init_counters(counters, scan_path)

    if run_log is None:
        run_log = ScanRunLog(scan_id)
        run_log.started(scan_path, use_index=use_index, skip_paths=effective_skips)

    def report_progress(current_counters):
        run_log.progress(current_counters)
        if result_callback:
            result_callback(current_counters)

    try:
        if platform.system() == 'Windows' and scan_path == '/':
            scan_result = scan_windows_drives(
                counters,
                report_progress,
                skip_prefixes=effective_skips,
                error_callback=run_log.scan_error,
                stop_event=stop_event,
                live_tree=live_tree,
            )
        else:
            scan_result = scan(
                scan_path,
                counters,
                report_progress,
                skip_prefixes=effective_skips,
                error_callback=run_log.scan_error,
                stop_event=stop_event,
                live_tree=live_tree,
            )

        was_cancelled = bool(stop_event is not None and stop_event.is_set())
        if was_cancelled:
            if live_tree is not None:
                live_tree.stopped = True
            finish_time = run_log.cancelled(counters)
            return {
                'scan_id': run_log.scan_id,
                'scan_log': run_log.path,
                'result_file': None,
                'result_path': None,
                'entry_count': len(scan_result),
                'counters': counters,
                'start_time': run_log.start_time,
                'finish_time': finish_time,
                'duration': scan_duration(run_log.start_time, finish_time),
                'cancelled': True,
            }

        traversal_finish_time = datetime.now()

        if scan_result:
            system_info = get_system_info()
            if is_portable_media:
                scan_result = _rewrite_records_for_portable_media(scan_result, scan_path)

            scan_result[0]['device_name'] = system_info['device_name']
            scan_result[0]['device_id'] = system_info['thumbprint']
            scan_result[0]['cpu_model'] = system_info['cpu_model']
            scan_result[0]['cpu_name'] = system_info['cpu_model']
            scan_result[0]['memory_size'] = system_info['memory_size']
            scan_result[0]['host_name'] = system_info['host_name']
            scan_result[0]['ip_addr'] = system_info['ip_addr']
            scan_result[0]['mac_addr'] = system_info['mac_addr']
            scan_result[0]['os_name'] = 'Portable' if is_portable_media else system_info['os_name']
            scan_result[0]['start_scan_time'] = int(start_time.timestamp())
            scan_result[0]['finish_scan_time'] = int(traversal_finish_time.timestamp())
            if media_id:
                scan_result[0]['media_id'] = media_id
                scan_result[0]['portable_media'] = is_portable_media
                scan_result[0]['scanned_mount_path'] = scan_path
            if media_name:
                scan_result[0]['media_name'] = media_name

        saved_result = save_scan_result(scan_result, use_index=use_index)

        if auto_index:
            from .index_db import index_snapshot_records
            try:
                st = os.stat(saved_result['result_path'])
                index_snapshot_records(
                    saved_result['result_file'],
                    scan_result,
                    file_mtime=st.st_mtime,
                    file_size=st.st_size,
                )
            except Exception as index_error:  # noqa: BLE001 - indexing can be rebuilt
                run_log.scan_error(f'Index update warning: {index_error}', counters)

        if live_tree is not None:
            live_tree.complete = True

        counters['current_path'] = scan_path
        finish_time = run_log.completed(counters, saved_result['result_file'])
    except Exception as error:
        run_log.failed(error, counters)
        raise

    return {
        'scan_id': run_log.scan_id,
        'scan_log': run_log.path,
        'result_file': saved_result['result_file'],
        'result_path': saved_result['result_path'],
        'entry_count': len(scan_result),
        'counters': counters,
        'start_time': run_log.start_time,
        'finish_time': finish_time,
        'duration': scan_duration(run_log.start_time, finish_time),
        'cancelled': False,
        **{k: v for k, v in saved_result.items() if k not in {'result_file', 'result_path'}},
    }
