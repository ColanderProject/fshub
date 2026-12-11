"""Device management API endpoints"""

import json
import os
import threading
import time

from flask import Blueprint, jsonify, request

from .. import media as media_mod
from ..config import get_config
from ..utils import UnsafePathError, encode_name_component, get_system_info, safe_join
from . import json_body

device_bp = Blueprint('device_bp', __name__)

DEVICE_PREFIX = 'devices_'
MEDIA_PREFIX = 'media_'
DEVICE_SUFFIX = '.jl'

_stamp_lock = threading.Lock()
_last_stamp = 0.0


def _next_stamp():
    """A strictly increasing write stamp.

    Deduplication needs a total order over device records. The wall clock
    alone is not enough: on Windows time.time() only ticks every ~15 ms, so
    two quick updates share a stamp and the tie-break falls back to file
    name order, which says nothing about recency.
    """
    global _last_stamp
    with _stamp_lock:
        now = time.time()
        if now <= _last_stamp:
            now = _last_stamp + 1e-6
        _last_stamp = now
        return now


def _legacy_file(hostname, prefix):
    """The pre-encoding file name, or None when it never could have been one."""
    if hostname in ('.', '..') or any(sep and sep in hostname
                                      for sep in (os.sep, os.altsep)):
        return None
    return os.path.join(get_config().devices_dir, f'{prefix}{hostname}{DEVICE_SUFFIX}')


def _device_file(hostname, prefix):
    """Resolve a per-host data file, refusing anything that escapes the dir.

    The host name is percent-encoded rather than rejected: names such as
    "Ann's MacBook Pro" or "办公室-PC" are perfectly normal and must stay
    registrable. Plain ASCII names encode to themselves, so files written by
    earlier versions keep being found; the ones that do not are migrated to
    the encoded name on first use.
    """
    encoded = encode_name_component(hostname, what='host name')
    path = safe_join(get_config().devices_dir,
                     f'{prefix}{encoded}{DEVICE_SUFFIX}', what='host name')

    if encoded != hostname and not os.path.exists(path):
        legacy = _legacy_file(hostname, prefix)
        if legacy and os.path.exists(legacy):
            os.replace(legacy, path)

    return path


def _read_jl(path):
    records = []
    if not os.path.exists(path):
        return records
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            if line.strip():
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
    return records


def _load_all_devices():
    """Yield (ordering_key, device) for every stored device record.

    The ordering key is (updated_at, file mtime, line number) so that records
    written before updated_at existed still fall back to something sensible
    rather than to file name order. Records that are not objects, or whose
    updated_at is not a number, must not break the whole endpoint.
    """
    devices_dir = get_config().devices_dir
    try:
        entries = os.listdir(devices_dir)
    except OSError:
        return []

    all_devices = []
    for name in sorted(entries):
        if not (name.startswith(DEVICE_PREFIX) and name.endswith(DEVICE_SUFFIX)):
            continue
        path = os.path.join(devices_dir, name)
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            mtime = 0
        for line_no, device in enumerate(_read_jl(path)):
            if not isinstance(device, dict):
                continue
            updated_at = device.get('updated_at', 0)
            if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
                updated_at = 0
            all_devices.append(((updated_at, mtime, line_no), device))
    return all_devices


def _device_key(device):
    """Identify a device by thumbprint, falling back to host name.

    Returns None for records that carry no usable identity, so a malformed
    file written by an older build cannot break the whole endpoint.
    """
    for candidate in (device.get('thumbprint'), device.get('host_name')):
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


@device_bp.route('/api/v1/devices', methods=['GET'])
def get_devices():
    """Get all devices"""
    # Records for one device may live in several files (host_name can change
    # while the thumbprint stays put), so file order says nothing about
    # recency. Keep the record with the highest ordering key instead.
    best = {}
    for order, device in _load_all_devices():
        key = _device_key(device)
        if key is None:
            continue
        if key not in best or order > best[key][0]:
            best[key] = (order, device)

    current_info = get_system_info()
    current_known = _device_key(current_info) in best

    return jsonify({
        'devices': [device for _order, device in best.values()],
        'current_device_known': current_known,
        'current_device_info': current_info
    })


@device_bp.route('/api/v1/devices', methods=['POST'])
def add_device():
    """Add or update a device"""
    device = json_body()

    hostname = device.get('host_name')
    if not isinstance(hostname, str) or not hostname:
        return jsonify({'error': 'host_name must be a non-empty string'}), 400

    # A non-string thumbprint would later be used as a dict key and break
    # every read of this endpoint, permanently: the bad record is durable.
    thumbprint = device.get('thumbprint')
    if thumbprint is not None and (not isinstance(thumbprint, str) or not thumbprint):
        return jsonify({'error': 'thumbprint must be a non-empty string'}), 400

    media = device.get('media')
    if media is not None and not isinstance(media, list):
        return jsonify({'error': 'media must be a list'}), 400

    try:
        devices_path = _device_file(hostname, DEVICE_PREFIX)
        media_path = _device_file(hostname, MEDIA_PREFIX)
    except UnsafePathError as e:
        return jsonify({'error': str(e)}), 400

    media = device.pop('media', None)

    # Stamped on write so deduplication has a reliable ordering key.
    device['updated_at'] = _next_stamp()

    with open(devices_path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(device) + '\n')

    if media is not None:
        with open(media_path, 'w', encoding='utf-8') as f:
            for item in media:
                f.write(json.dumps(item) + '\n')

    return jsonify({'success': True})


@device_bp.route('/api/v1/device/<hostname>/media', methods=['GET', 'POST'])
def device_media(hostname):
    """Get or update media information for a specific device."""
    try:
        media_path = _device_file(hostname, MEDIA_PREFIX)
    except UnsafePathError as e:
        return jsonify({'error': str(e)}), 400

    if request.method == 'GET':
        return jsonify({'media': _read_jl(media_path)})

    data = json_body()
    media = data.get('media')
    if not isinstance(media, list) or not all(isinstance(item, dict) for item in media):
        return jsonify({'error': 'media must be a list of objects'}), 400

    os.makedirs(get_config().devices_dir, exist_ok=True)
    with open(media_path, 'w', encoding='utf-8') as f:
        for item in media:
            f.write(json.dumps(item) + '\n')

    return jsonify({'success': True, 'media': media})


@device_bp.route('/api/v1/media', methods=['GET'])
def list_all_media():
    """Return all registered storage media enriched with live online mount status."""
    registered, _detected = media_mod.get_online_media_status()
    return jsonify({'media': registered})


@device_bp.route('/api/v1/media/detected', methods=['GET'])
def list_detected_media():
    """Return currently mounted local volumes correlated against registered media."""
    registered, detected = media_mod.get_online_media_status()
    return jsonify({
        'detected': detected,
        'registered': registered,
    })


@device_bp.route('/api/v1/media/register', methods=['POST'])
def register_storage_media():
    """Register or update a portable/storage medium with a cross-machine stable ID."""
    data = json_body()
    name = data.get('name', '')
    mount_path = data.get('mount_path', '')
    media_type = data.get('media_type', 'External HDD')
    portable = data.get('portable', True)
    write_marker = data.get('write_marker', True)
    size_bytes = data.get('size_bytes', data.get('size', 0))
    media_id = data.get('media_id', '')
    notes = data.get('notes', '')

    if not isinstance(name, str) or not name.strip():
        return jsonify({'error': 'name must be a non-empty string'}), 400
    if not isinstance(mount_path, str):
        return jsonify({'error': 'mount_path must be a string'}), 400
    if not isinstance(portable, bool) or not isinstance(write_marker, bool):
        return jsonify({'error': 'portable and write_marker must be booleans'}), 400
    if isinstance(size_bytes, bool):
        return jsonify({'error': 'size_bytes must be a number'}), 400
    try:
        size_bytes = int(size_bytes or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'size_bytes must be an integer'}), 400
    if size_bytes < 0:
        return jsonify({'error': 'size_bytes must be non-negative'}), 400

    host_name = get_system_info().get('host_name', '')
    try:
        out = media_mod.register_media(
            name=name,
            mount_path=mount_path,
            media_type=media_type if isinstance(media_type, str) else 'External HDD',
            portable=portable,
            write_marker=write_marker,
            size_bytes=size_bytes,
            media_id=media_id if isinstance(media_id, str) else '',
            host_name=host_name,
            notes=notes if isinstance(notes, str) else '',
        )
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except OSError as e:
        return jsonify({'error': str(e)}), 400

    return jsonify({'success': True, **out})


@device_bp.route('/api/v1/media/<media_id>', methods=['DELETE'])
def remove_storage_media(media_id):
    """Remove a medium from the global media registry (append-only tombstone)."""
    try:
        deleted = media_mod.delete_registered_media(media_id)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not deleted:
        return jsonify({'error': f'Media not found: {media_id}'}), 404
    return jsonify({'success': True, 'media_id': media_id})
