"""Removable / portable storage media identity, detection, and global registry.

A removable disk (USB HDD, SSD, SD card, portable volume, or user-defined NAS
share) can be plugged into different machines and OSes under completely
different mount paths (``/media/user/Disk`` on Linux vs ``E:\\`` on Windows).

To give every portable medium a stable, cross-machine identity without coupling
it to any host:

1. **Deterministic cross-platform volume fingerprint** (``volume_fingerprint``):
   Derived from partition/filesystem metadata that stays byte-identical across
   Linux, Windows, and macOS:
   - GPT ``PARTUUID`` (128-bit GUID, canonical lowercase without braces), and/or
   - Normalized filesystem UUID (``ext4``/``xfs``/``btrfs`` 128-bit UUID,
     ``FAT32``/``exFAT`` 32-bit volume serial, or ``NTFS`` full 64-bit volume
     serial when readable — plus a low-32-bit NTFS fallback when Windows only
     exposes 32 bits),
   - Combined with normalized filesystem type and partition byte size.

2. **Optional on-media anchor file** (``.fshub_media.json`` at the media root):
   Written when the user registers a writable volume (can be disabled for
   read-only media). Guarantees 100% deterministic recognition across any OS,
   network mount, or disk clone/migration, with fingerprint mismatch warnings
   if a disk appears cloned.

3. **Global append-only registry** (``<data_path>/devices/media_registry.jl``):
   Host-independent JSONL log (replayed in write-stamp order) so all machines
   syncing ``data_path`` share the same media catalog. Legacy per-host
   ``media_<host>.jl`` records are still read transparently for backward
   compatibility.
"""

import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid

from .config import get_config

REGISTRY_FILENAME = 'media_registry.jl'
MARKER_FILENAME = '.fshub_media.json'
MEDIA_PREFIX = 'media_'
MEDIA_SUFFIX = '.jl'

_registry_lock = threading.RLock()
_stamp_lock = threading.Lock()
_last_stamp = 0.0

_HEX_RE = re.compile(r'^[0-9a-fA-F]+$')
_GPT_GUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
)


def _next_stamp():
    global _last_stamp
    with _stamp_lock:
        now = time.time()
        if now <= _last_stamp:
            now = _last_stamp + 1e-6
        _last_stamp = now
        return now


# --- Normalization & deterministic cross-platform fingerprinting ------------

def normalize_partuuid(value):
    """Canonical lowercase 128-bit GPT PARTUUID without braces, or '' if absent/MBR."""
    if not isinstance(value, str):
        return ''
    cleaned = value.strip().strip('{}').lower()
    if not cleaned or cleaned == '00000000-0000-0000-0000-000000000000':
        return ''
    if not _GPT_GUID_RE.match(cleaned):
        return ''
    return cleaned


def normalize_fs_type(value):
    """Canonical lowercase filesystem type (e.g. 'ntfs3' -> 'ntfs')."""
    if not isinstance(value, str):
        return ''
    fs = value.strip().lower()
    aliases = {
        'ntfs3': 'ntfs',
        'fuseblk': 'ntfs',
        'vfat': 'fat',
        'fat32': 'fat',
        'fat16': 'fat',
        'msdos': 'fat',
    }
    return aliases.get(fs, fs)


def normalize_fs_uuid(value, fs_type=''):
    """Normalize filesystem UUID / volume serial across Linux and Windows.

    - FAT / exFAT: 8 uppercase hex chars without hyphens (e.g. ``5DCF01B7``).
    - NTFS: uppercase hex without hyphens (16 chars full 64-bit, or 8 chars
      low-32-bit fallback when only 32-bit serial is available).
    - POSIX filesystems (ext4, xfs, btrfs, apfs, ...): lowercase UUID.
    """
    if not isinstance(value, str):
        return ''
    raw = value.strip().strip('{}')
    if not raw:
        return ''
    fs = normalize_fs_type(fs_type)
    compact = raw.replace('-', '')
    if fs in ('fat', 'exfat') and _HEX_RE.match(compact):
        return compact.upper()
    if fs == 'ntfs' and _HEX_RE.match(compact):
        return compact.upper()
    return raw.lower()


def compute_volume_fingerprint(partuuid='', fs_uuid='', fs_type='', size_bytes=0):
    """Compute a deterministic cross-platform volume fingerprint.

    Returns ``(fingerprint_id, components_dict)``.
    ``fingerprint_id`` is ``'vol_<24 hex chars>'`` when at least one durable
    identifier (``partuuid`` or ``fs_uuid``) is present, otherwise ``''``.
    """
    norm_partuuid = normalize_partuuid(partuuid)
    norm_fs_type = normalize_fs_type(fs_type)
    norm_fs_uuid = normalize_fs_uuid(fs_uuid, norm_fs_type)
    size_int = int(size_bytes) if isinstance(size_bytes, (int, float)) and size_bytes > 0 else 0

    ntfs_low32 = ''
    if norm_fs_type == 'ntfs' and len(norm_fs_uuid) >= 8:
        ntfs_low32 = norm_fs_uuid[-8:]

    components = {
        'partuuid': norm_partuuid,
        'fs_uuid': norm_fs_uuid,
        'fs_type': norm_fs_type,
        'size_bytes': size_int,
        'ntfs_low32': ntfs_low32,
    }

    # Prefer GPT PARTUUID first because Linux and Windows expose the exact same
    # 128-bit GUID. For MBR NTFS disks (no PARTUUID), Windows' standard Win32
    # API exposes only the low 32 bits of the 64-bit NTFS serial while Linux
    # exposes all 64 bits, so pair the shared low-32 serial with exact partition
    # size to keep the fingerprint identical across both OSes.
    if norm_partuuid:
        material = f'v1|partuuid|{norm_partuuid}'
    elif norm_fs_type == 'ntfs' and ntfs_low32:
        material = f'v1|ntfs_low32|{ntfs_low32}|size={size_int}'
    elif norm_fs_uuid:
        material = f'v1|fsuuid|{norm_fs_type}|{norm_fs_uuid}'
    else:
        return '', components

    digest = hashlib.sha256(material.encode('utf-8')).hexdigest()[:24]
    return f'vol_{digest}', components


def derive_stable_media_id(fingerprint='', fallback_seed=''):
    """Generate a stable media_id from a volume fingerprint, or a random UUID."""
    if fingerprint:
        digest = hashlib.sha256(f'fshub-media:{fingerprint}'.encode('utf-8')).hexdigest()[:24]
        return f'media_{digest}'
    if fallback_seed:
        digest = hashlib.sha256(f'fshub-media-seed:{fallback_seed}'.encode('utf-8')).hexdigest()[:24]
        return f'media_{digest}'
    return f'media_{uuid.uuid4().hex[:24]}'


# --- On-media anchor file (.fshub_media.json) -------------------------------

def read_media_marker(mount_path):
    """Read ``.fshub_media.json`` from ``mount_path``, or return ``None``."""
    if not mount_path or not os.path.isdir(mount_path):
        return None
    marker_path = os.path.join(mount_path, MARKER_FILENAME)
    if not os.path.isfile(marker_path):
        return None
    try:
        with open(marker_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('media_id'), str) or not data['media_id']:
        return None
    return data


def write_media_marker(mount_path, record):
    """Write ``.fshub_media.json`` atomically at ``mount_path``."""
    if not mount_path or not os.path.isdir(mount_path):
        raise OSError(f'Mount path does not exist or is not a directory: {mount_path}')
    payload = {
        'version': 1,
        'media_id': record['media_id'],
        'name': record.get('name', ''),
        'media_type': record.get('media_type', 'External HDD'),
        'volume_fingerprint': record.get('volume_fingerprint', ''),
        'partuuid': record.get('partuuid', ''),
        'fs_uuid': record.get('fs_uuid', ''),
        'fs_type': record.get('fs_type', ''),
        'size_bytes': int(record.get('size_bytes') or record.get('size') or 0),
        'created_at': int(record.get('created_at') or time.time()),
    }
    marker_path = os.path.join(mount_path, MARKER_FILENAME)
    tmp_path = os.path.join(mount_path, f'.fshub_media_tmp_{uuid.uuid4().hex[:8]}.json')
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, marker_path)
        if platform.system() == 'Windows':
            try:
                FILE_ATTRIBUTE_HIDDEN = 0x02
                ctypes.windll.kernel32.SetFileAttributesW(marker_path, FILE_ATTRIBUTE_HIDDEN)
            except Exception:  # noqa: BLE001
                pass
    except OSError:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return marker_path


# --- OS-specific mounted volume detection -----------------------------------

def _flatten_lsblk(nodes, parent_tran=None, parent_model=None, parent_serial=None,
                   parent_rm=False, parent_hotplug=False):
    """Flatten nested lsblk JSON children while inheriting disk-level metadata."""
    out = []
    for node in nodes or []:
        tran = node.get('tran') or parent_tran
        model = (node.get('model') or parent_model or '').strip()
        serial = (node.get('serial') or parent_serial or '').strip()
        rm = bool(node.get('rm')) or bool(parent_rm)
        hotplug = bool(node.get('hotplug')) or bool(parent_hotplug)

        item = dict(node)
        item['_tran'] = tran or ''
        item['_model'] = model
        item['_serial'] = serial
        item['_rm'] = rm
        item['_hotplug'] = hotplug
        out.append(item)

        children = node.get('children')
        if children:
            out.extend(_flatten_lsblk(
                children,
                parent_tran=tran,
                parent_model=model,
                parent_serial=serial,
                parent_rm=rm,
                parent_hotplug=hotplug,
            ))
    return out


def _detect_linux_volumes():
    """Inspect mounted block volumes via ``lsblk`` on Linux."""
    lsblk_bin = shutil.which('lsblk')
    if not lsblk_bin:
        return []
    cols = 'NAME,PATH,TYPE,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINT,RM,HOTPLUG,TRAN,SIZE,SERIAL,MODEL'
    try:
        proc = subprocess.run(
            [lsblk_bin, '-b', '-J', '-o', cols],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return []

    volumes = []
    seen_mounts = set()
    for node in _flatten_lsblk(payload.get('blockdevices', [])):
        mount = node.get('mountpoint')
        if not mount or mount in seen_mounts:
            continue
        dev_type = (node.get('type') or '').lower()
        if dev_type == 'loop':
            continue
        fstype = normalize_fs_type(node.get('fstype') or '')
        if fstype in ('squashfs', 'swap', 'tmpfs', 'devtmpfs'):
            continue

        seen_mounts.add(mount)
        size_bytes = int(node.get('size') or 0)
        try:
            usage = shutil.disk_usage(mount)
            total_bytes = usage.total
            free_bytes = usage.free
        except OSError:
            total_bytes = size_bytes
            free_bytes = 0

        partuuid = normalize_partuuid(node.get('partuuid') or '')
        fs_uuid = normalize_fs_uuid(node.get('uuid') or '', fstype)
        fp, comps = compute_volume_fingerprint(
            partuuid=partuuid,
            fs_uuid=fs_uuid,
            fs_type=fstype,
            size_bytes=size_bytes or total_bytes,
        )
        is_removable = bool(
            node['_rm']
            or node['_hotplug']
            or str(node['_tran']).lower() in ('usb', 'mmc', 'firewire', 'thunderbolt')
            or mount.startswith('/media/')
            or mount.startswith('/run/media/')
        )
        marker = read_media_marker(mount)
        volumes.append({
            'mount_path': mount,
            'device_node': node.get('path') or '',
            'label': (node.get('label') or '').strip() or os.path.basename(mount.rstrip('/')) or mount,
            'fs_type': fstype,
            'partuuid': comps['partuuid'],
            'fs_uuid': comps['fs_uuid'],
            'ntfs_low32': comps['ntfs_low32'],
            'volume_fingerprint': fp,
            'size_bytes': size_bytes or total_bytes,
            'free_bytes': free_bytes,
            'transport': (node['_tran'] or '').lower(),
            'model': node['_model'],
            'serial': node['_serial'],
            'is_removable': is_removable,
            'is_system_root': mount in ('/', '/boot', '/boot/efi', '/home'),
            'marker': marker,
        })
    return volumes


def _detect_windows_volumes():
    """Inspect mounted drive volumes on Windows using Win32 APIs & PowerShell."""
    volumes = []
    if platform.system() != 'Windows':
        return volumes

    # Try PowerShell Get-Volume + Get-Partition to get GPT PARTUUID and NTFS serial.
    ps_script = (
        "Get-Partition | Where-Object { $_.DriveLetter } | ForEach-Object { "
        "$v = Get-Volume -Partition $_ -ErrorAction SilentlyContinue; "
        "[PSCustomObject]@{ "
        "DriveLetter = [string]$_.DriveLetter; "
        "PartGuid = [string]$_.Guid; "
        "Size = [int64]$_.Size; "
        "FsType = if ($v) { [string]$v.FileSystemType } else { '' }; "
        "Label = if ($v) { [string]$v.FileSystemLabel } else { '' }; "
        "DriveType = if ($v) { [string]$v.DriveType } else { '' }; "
        "Free = if ($v) { [int64]$v.SizeRemaining } else { 0 } "
        "} } | ConvertTo-Json -Compress"
    )
    ps_rows = {}
    try:
        proc = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', ps_script],
            capture_output=True, text=True, timeout=8, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, dict):
                parsed = [parsed]
            for row in parsed or []:
                dl = (row.get('DriveLetter') or '').upper()
                if dl:
                    ps_rows[dl] = row
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    kernel32 = getattr(ctypes, 'windll', None)
    kernel32 = kernel32.kernel32 if kernel32 is not None else None
    sys_drive = os.environ.get('SystemDrive', 'C:').rstrip('\\').upper()

    for letter_ord in range(ord('A'), ord('Z') + 1):
        letter = chr(letter_ord)
        root = f'{letter}:\\'
        if not os.path.exists(root):
            continue
        ps = ps_rows.get(letter, {})
        vol_label = ps.get('Label') or ''
        fs_type = normalize_fs_type(ps.get('FsType') or '')
        serial_hex = ''
        drive_type_num = None

        if kernel32 is not None:
            try:
                drive_type_num = kernel32.GetDriveTypeW(root)
                label_buf = ctypes.create_unicode_buffer(261)
                fs_buf = ctypes.create_unicode_buffer(261)
                serial = ctypes.c_ulong(0)
                max_comp = ctypes.c_ulong(0)
                flags = ctypes.c_ulong(0)
                if kernel32.GetVolumeInformationW(
                    root, label_buf, 261,
                    ctypes.byref(serial), ctypes.byref(max_comp),
                    ctypes.byref(flags), fs_buf, 261,
                ):
                    if not vol_label:
                        vol_label = label_buf.value
                    if not fs_type:
                        fs_type = normalize_fs_type(fs_buf.value)
                    if serial.value:
                        serial_hex = f'{serial.value:08X}'
            except Exception:  # noqa: BLE001
                pass

        try:
            usage = shutil.disk_usage(root)
            total_bytes = usage.total
            free_bytes = usage.free
        except OSError:
            total_bytes = int(ps.get('Size') or 0)
            free_bytes = int(ps.get('Free') or 0)

        partuuid = normalize_partuuid(ps.get('PartGuid') or '')
        fs_uuid = normalize_fs_uuid(serial_hex, fs_type)
        fp, comps = compute_volume_fingerprint(
            partuuid=partuuid,
            fs_uuid=fs_uuid,
            fs_type=fs_type,
            size_bytes=int(ps.get('Size') or total_bytes),
        )
        # DRIVE_REMOVABLE = 2, DRIVE_CDROM = 5; external USB HDDs often report
        # DRIVE_FIXED (3) on Windows, so users can register any non-system drive.
        ps_dtype = (ps.get('DriveType') or '').lower()
        is_removable = (drive_type_num in (2, 5)) or (ps_dtype in ('removable', 'cd-rom'))
        marker = read_media_marker(root)
        volumes.append({
            'mount_path': root,
            'device_node': f'{letter}:',
            'label': vol_label or f'{letter}:',
            'fs_type': fs_type,
            'partuuid': comps['partuuid'],
            'fs_uuid': comps['fs_uuid'],
            'ntfs_low32': comps['ntfs_low32'],
            'volume_fingerprint': fp,
            'size_bytes': int(ps.get('Size') or total_bytes),
            'free_bytes': free_bytes,
            'transport': ps_dtype,
            'model': '',
            'serial': '',
            'is_removable': is_removable,
            'is_system_root': f'{letter}:' == sys_drive,
            'marker': marker,
        })
    return volumes


def detect_mounted_volumes():
    """Return currently mounted storage volumes on the local machine."""
    sys_name = platform.system()
    if sys_name == 'Linux':
        return _detect_linux_volumes()
    if sys_name == 'Windows':
        return _detect_windows_volumes()
    return []


def inspect_mount_path(mount_path):
    """Inspect a user-supplied directory/mount path for volume identity metadata.

    Works for both detected block devices (returns exact ``partuuid`` /
    ``fs_uuid`` / ``volume_fingerprint``) and arbitrary mount points such as
    network shares or local folders (returns marker + disk usage).
    """
    if not mount_path or not isinstance(mount_path, str):
        raise ValueError('mount_path must be a non-empty string')
    real = os.path.realpath(mount_path)
    if not os.path.isdir(real):
        raise ValueError(f'Mount path is not an existing directory: {mount_path}')

    detected = detect_mounted_volumes()
    norm_real = os.path.normcase(real).rstrip(os.sep) or os.sep
    best = None
    best_len = -1
    for vol in detected:
        mp = vol.get('mount_path') or ''
        norm_mp = os.path.normcase(os.path.realpath(mp)).rstrip(os.sep) or os.sep
        if norm_real == norm_mp:
            best = dict(vol)
            best['exact_mount_root'] = True
            break
        if norm_real.startswith(norm_mp.rstrip(os.sep) + os.sep) and len(norm_mp) > best_len:
            best = dict(vol)
            best['exact_mount_root'] = False
            best_len = len(norm_mp)

    marker = read_media_marker(real)
    try:
        usage = shutil.disk_usage(real)
        total_bytes = usage.total
        free_bytes = usage.free
    except OSError:
        total_bytes = 0
        free_bytes = 0

    if best is not None and best.get('exact_mount_root'):
        best['mount_path'] = real
        best['marker'] = marker
        return best

    # Arbitrary subfolder or undetected filesystem (e.g. SMB/NFS/folder)
    return {
        'mount_path': real,
        'exact_mount_root': False,
        'device_node': '',
        'label': os.path.basename(real.rstrip(os.sep)) or real,
        'fs_type': best.get('fs_type', '') if best else '',
        'partuuid': '',
        'fs_uuid': '',
        'ntfs_low32': '',
        'volume_fingerprint': '',
        'size_bytes': total_bytes,
        'free_bytes': free_bytes,
        'transport': '',
        'model': '',
        'serial': '',
        'is_removable': True,
        'is_system_root': False,
        'marker': marker,
    }


# --- Global media registry (devices/media_registry.jl + legacy fallback) ----

def _registry_path():
    return os.path.join(get_config().devices_dir, REGISTRY_FILENAME)


def _read_jl(path):
    records = []
    if not os.path.exists(path):
        return records
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        records.append(obj)
    except OSError:
        return []
    return records


def load_registered_media():
    """Load all registered storage media across ``media_registry.jl`` and legacy files.

    Returns a list of deduplicated media dicts keyed by ``media_id`` (falling
    back to ``name`` for ancient records without ``media_id``). Deleted records
    (``deleted: true``) are omitted.
    """
    devices_dir = get_config().devices_dir
    records = {}

    # 1. Legacy per-host media_<host>.jl files (lower priority than registry).
    try:
        entries = sorted(os.listdir(devices_dir))
    except OSError:
        entries = []
    for name in entries:
        if name == REGISTRY_FILENAME:
            continue
        if not (name.startswith(MEDIA_PREFIX) and name.endswith(MEDIA_SUFFIX)):
            continue
        for item in _read_jl(os.path.join(devices_dir, name)):
            mid = item.get('media_id') or item.get('name')
            if not isinstance(mid, str) or not mid:
                continue
            normalized = dict(item)
            normalized.setdefault('media_id', mid)
            normalized.setdefault('portable', True)
            normalized.setdefault('size_bytes', int(item.get('size_bytes') or item.get('size') or 0))
            normalized.setdefault('size', normalized['size_bytes'])
            records[mid] = normalized

    # 2. Global append-only media_registry.jl (authoritative).
    for item in _read_jl(_registry_path()):
        mid = item.get('media_id')
        if not isinstance(mid, str) or not mid:
            continue
        if item.get('deleted'):
            records.pop(mid, None)
            continue
        merged = dict(records.get(mid, {}))
        merged.update(item)
        size_b = int(merged.get('size_bytes') or merged.get('size') or 0)
        merged['size_bytes'] = size_b
        merged['size'] = size_b
        merged.setdefault('portable', True)
        records[mid] = merged

    result = list(records.values())
    result.sort(key=lambda m: (m.get('name') or m.get('media_id') or '').lower())
    return result


def get_media_by_id(media_id):
    if not media_id:
        return None
    for item in load_registered_media():
        if item.get('media_id') == media_id:
            return item
    return None


def _match_volume_to_registry(vol, registry):
    """Find a registered media record matching ``vol``.

    Matching priority:
    1. On-media ``.fshub_media.json`` ``media_id`` (with fingerprint-mismatch check)
    2. Exact ``volume_fingerprint``
    3. Exact GPT ``partuuid``
    4. Exact ``fs_uuid`` (or NTFS low-32-bit + exact ``size_bytes`` fallback)

    Returns ``(matched_record, match_method, warning_message)``.
    """
    by_id = {m['media_id']: m for m in registry if m.get('media_id')}
    vol_fp = vol.get('volume_fingerprint') or ''
    vol_part = vol.get('partuuid') or ''
    vol_fsuuid = vol.get('fs_uuid') or ''
    vol_low32 = vol.get('ntfs_low32') or ''
    vol_size = int(vol.get('size_bytes') or 0)

    marker = vol.get('marker')
    if isinstance(marker, dict) and marker.get('media_id'):
        mid = marker['media_id']
        reg = by_id.get(mid)
        if reg is not None:
            reg_fp = reg.get('volume_fingerprint') or ''
            warning = ''
            if reg_fp and vol_fp and reg_fp != vol_fp:
                warning = (
                    'Marker file matches registered media, but volume fingerprint '
                    'changed (possible cloned or replaced disk).'
                )
            return reg, 'marker', warning

    if vol_fp:
        for reg in registry:
            if reg.get('volume_fingerprint') and reg['volume_fingerprint'] == vol_fp:
                return reg, 'fingerprint', ''

    if vol_part:
        for reg in registry:
            if reg.get('partuuid') and reg['partuuid'] == vol_part:
                return reg, 'partuuid', ''

    if vol_fsuuid:
        for reg in registry:
            if reg.get('fs_uuid') and reg['fs_uuid'] == vol_fsuuid:
                return reg, 'fs_uuid', ''

    if vol_low32 and vol_size:
        for reg in registry:
            if (
                reg.get('fs_type') == 'ntfs'
                and reg.get('ntfs_low32') == vol_low32
                and int(reg.get('size_bytes') or 0) == vol_size
            ):
                return reg, 'ntfs_low32', ''

    return None, '', ''


def get_online_media_status():
    """Correlate registered media with currently mounted local volumes.

    Returns ``(registered_enriched, detected_enriched)`` where:
    - each registered item gains ``online``, ``mount_path``, ``match_method``,
      ``warning``, ``free_bytes``;
    - each detected volume gains ``registered_media_id``, ``registered_name``,
      ``match_method``, ``warning``.
    """
    registry = load_registered_media()
    detected = detect_mounted_volumes()

    online_by_id = {}
    candidates = {}
    detected_out = []
    for vol in detected:
        reg, method, warning = _match_volume_to_registry(vol, registry)
        v = dict(vol)
        if reg is not None:
            v['registered_media_id'] = reg['media_id']
            v['registered_name'] = reg.get('name', '')
            v['match_method'] = method
            v['warning'] = warning
            candidates.setdefault(reg['media_id'], []).append({
                'mount_path': vol['mount_path'],
                'match_method': method,
                'warning': warning,
                'free_bytes': vol.get('free_bytes', 0),
                'fs_type': vol.get('fs_type', ''),
            })
        else:
            v['registered_media_id'] = ''
            v['registered_name'] = ''
            v['match_method'] = ''
            v['warning'] = ''
        detected_out.append(v)

    # Several mounted volumes claiming one medium (e.g. the original and a clone
    # with the same anchor/fingerprint): never pick one silently, because scans,
    # hashing and moves would then act on an arbitrary disk.
    ambiguous = {}
    for mid, claims in candidates.items():
        if len(claims) == 1:
            online_by_id[mid] = claims[0]
        else:
            mounts = ', '.join(c['mount_path'] for c in claims)
            ambiguous[mid] = (
                f'Several mounted volumes claim this medium ({mounts}), e.g. a clone. '
                f'Unplug all but one; scans and transfers are refused until then.'
            )
    for v in detected_out:
        if v['registered_media_id'] in ambiguous:
            v['warning'] = ambiguous[v['registered_media_id']]

    # Also check registered media whose mount_path is a non-block directory
    # (e.g. user-registered folder/NAS or temp dir in tests) via last_seen_mount.
    for reg in registry:
        mid = reg['media_id']
        if mid in online_by_id or mid in ambiguous:
            continue
        last_mount = reg.get('last_seen_mount') or ''
        if last_mount and os.path.isdir(last_mount):
            marker = read_media_marker(last_mount)
            if marker and marker.get('media_id') == mid:
                try:
                    free_b = shutil.disk_usage(last_mount).free
                except OSError:
                    free_b = 0
                online_by_id[mid] = {
                    'mount_path': last_mount,
                    'match_method': 'marker',
                    'warning': '',
                    'free_bytes': free_b,
                    'fs_type': reg.get('fs_type', ''),
                }

    registered_out = []
    for reg in registry:
        item = dict(reg)
        live = online_by_id.get(reg['media_id'])
        item['online'] = live is not None
        item['mount_path'] = live['mount_path'] if live else ''
        item['match_method'] = live['match_method'] if live else ''
        item['warning'] = live['warning'] if live else ambiguous.get(reg['media_id'], '')
        if live:
            item['free_bytes'] = live['free_bytes']
        registered_out.append(item)

    return registered_out, detected_out


def has_portable_binding(record):
    """True when a registered portable medium can be recognized on any machine.

    That needs a volume fingerprint or an on-media anchor. Name-only (legacy)
    registrations can never be resolved to a mount, so they keep host paths.
    """
    return bool(
        record
        and record.get('portable', True)
        and (record.get('volume_fingerprint') or record.get('has_marker'))
    )


def resolve_media_mount_path(media_id):
    """Return the current local mount path for ``media_id``, or ``None`` if offline."""
    if not media_id:
        return None
    registered, _ = get_online_media_status()
    for item in registered:
        if item.get('media_id') == media_id and item.get('online') and item.get('mount_path'):
            return item['mount_path']
    return None


def register_media(name, mount_path='', media_type='External HDD', portable=True,
                   write_marker=True, size_bytes=0, media_id='', host_name='',
                   notes=''):
    """Create or update a storage medium in the global registry.

    When ``mount_path`` is provided:
    - Inspects the mounted volume for cross-platform ``partuuid`` / ``fs_uuid`` /
      ``volume_fingerprint`` and existing ``.fshub_media.json``.
    - Reuses an existing registered ``media_id`` if the volume already matches
      a registered medium (updating its name / metadata instead of duplicating).
    - Optionally writes ``.fshub_media.json`` at ``mount_path``.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError('name must be a non-empty string')
    name = name.strip()

    registry = load_registered_media()
    vol_info = None
    existing = None
    marker_written = False
    marker_error = ''

    if mount_path:
        vol_info = inspect_mount_path(mount_path)
        existing, _method, _warn = _match_volume_to_registry(vol_info, registry)

    if media_id:
        # Binding a volume to an existing (e.g. legacy, name-only) medium keeps
        # its id, so its snapshots stay one location instead of two.
        requested = next((m for m in registry if m.get('media_id') == media_id), None)
        if vol_info is not None:
            if existing is not None and existing['media_id'] != media_id:
                raise ValueError(
                    f"This volume is already registered as "
                    f"'{existing.get('name') or existing['media_id']}' ({existing['media_id']})"
                )
            req_fp = (requested or {}).get('volume_fingerprint') or ''
            vol_fp = vol_info.get('volume_fingerprint') or ''
            if req_fp and vol_fp and req_fp != vol_fp:
                raise ValueError(
                    f"Medium '{requested.get('name') or media_id}' is already bound "
                    f"to a different volume"
                )
        if requested is not None:
            existing = requested

    now = int(time.time())
    if existing is not None:
        resolved_id = existing['media_id']
        created_at = int(existing.get('created_at') or now)
    else:
        fp = vol_info.get('volume_fingerprint', '') if vol_info else ''
        marker = vol_info.get('marker') if vol_info else None
        if media_id:
            resolved_id = media_id
        elif isinstance(marker, dict) and marker.get('media_id'):
            resolved_id = marker['media_id']
        else:
            resolved_id = derive_stable_media_id(fingerprint=fp)
        created_at = now

    resolved_size = int(size_bytes or 0)
    if resolved_size <= 0 and vol_info:
        resolved_size = int(vol_info.get('size_bytes') or 0)
    if resolved_size <= 0 and existing:
        resolved_size = int(existing.get('size_bytes') or 0)

    record = {
        'media_id': resolved_id,
        'name': name,
        'media_type': media_type or 'External HDD',
        'portable': bool(portable),
        'volume_fingerprint': (vol_info.get('volume_fingerprint') if vol_info else '') or (
            existing.get('volume_fingerprint', '') if existing else ''
        ),
        'partuuid': (vol_info.get('partuuid') if vol_info else '') or (
            existing.get('partuuid', '') if existing else ''
        ),
        'fs_uuid': (vol_info.get('fs_uuid') if vol_info else '') or (
            existing.get('fs_uuid', '') if existing else ''
        ),
        'ntfs_low32': (vol_info.get('ntfs_low32') if vol_info else '') or (
            existing.get('ntfs_low32', '') if existing else ''
        ),
        'fs_type': (vol_info.get('fs_type') if vol_info else '') or (
            existing.get('fs_type', '') if existing else ''
        ),
        'size_bytes': resolved_size,
        'size': resolved_size,
        'model': (vol_info.get('model') if vol_info else '') or (
            existing.get('model', '') if existing else ''
        ),
        'serial': (vol_info.get('serial') if vol_info else '') or (
            existing.get('serial', '') if existing else ''
        ),
        'last_seen_host': host_name or (existing.get('last_seen_host', '') if existing else ''),
        'last_seen_mount': (vol_info.get('mount_path') if vol_info else '') or (
            existing.get('last_seen_mount', '') if existing else ''
        ),
        'notes': notes if notes else (existing.get('notes', '') if existing else ''),
        'created_at': created_at,
        'updated_at': _next_stamp(),
    }

    if mount_path and write_marker:
        try:
            write_media_marker(vol_info['mount_path'], record)
            marker_written = True
        except OSError as e:
            marker_error = str(e)

    if vol_info is not None:
        record['has_marker'] = marker_written or bool(vol_info.get('marker'))
    else:
        # Metadata-only update: the anchor on the medium is unchanged.
        record['has_marker'] = bool(existing and existing.get('has_marker'))

    if mount_path and not record['volume_fingerprint'] and not record['has_marker']:
        detail = f' ({marker_error})' if marker_error else ''
        raise ValueError(
            'Cannot bind this mount path reliably across machines: no partition '
            'fingerprint was detected and no .fshub_media.json anchor is present'
            f'{detail}. Enable write_marker or select a block-device mount root.'
        )

    os.makedirs(get_config().devices_dir, exist_ok=True)
    with _registry_lock:
        with open(_registry_path(), 'a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False) + '\n')

    return {
        'media': record,
        'marker_written': marker_written,
        'marker_error': marker_error,
    }


def delete_registered_media(media_id):
    """Tombstone a media entry in ``media_registry.jl``."""
    if not media_id or not isinstance(media_id, str):
        raise ValueError('media_id is required')
    if get_media_by_id(media_id) is None:
        return False
    os.makedirs(get_config().devices_dir, exist_ok=True)
    with _registry_lock:
        with open(_registry_path(), 'a', encoding='utf-8') as f:
            f.write(json.dumps({
                'media_id': media_id,
                'deleted': True,
                'updated_at': _next_stamp(),
            }) + '\n')
    return True


def get_portable_mount_paths(exclude_mount=None):
    """Return mount paths of online registered portable media (auto-skipped on host scans).

    Only media the user registered (with a portable binding) are skipped: an
    unregistered volume is ordinary host storage, and lsblk's removable/hotplug
    flags also mark many internal disks. Without such media there is nothing to
    skip, so the (slow) volume detection is not run at all.
    """
    if not any(has_portable_binding(m) for m in load_registered_media()):
        return []
    registered, detected = get_online_media_status()
    exclude_norm = (
        os.path.normcase(os.path.realpath(exclude_mount)).rstrip(os.sep) or os.sep
        if exclude_mount else None
    )
    candidates = [
        item['mount_path'] for item in registered
        if item.get('portable', True) and item.get('online') and item.get('mount_path')
    ]
    # Volumes claiming a registered medium are media, not host storage, even
    # when several claim it (original + clone) and it is therefore not resolved.
    bound_ids = {m['media_id'] for m in registered if has_portable_binding(m)}
    candidates += [
        v['mount_path'] for v in detected
        if v.get('registered_media_id') in bound_ids and v.get('mount_path')
    ]
    mounts = set()
    for mount in candidates:
        mp = os.path.realpath(mount)
        if exclude_norm and (os.path.normcase(mp).rstrip(os.sep) or os.sep) == exclude_norm:
            continue
        mounts.add(mp)
    return sorted(mounts)


def to_media_relative_path(mount_root, full_path):
    """Convert an on-disk path under ``mount_root`` to a portable ``/``-prefixed relative path.

    Example: ``('/media/medivh/Disk', '/media/medivh/Disk/models/a.bin') -> '/models/a.bin'``
    ``('/media/medivh/Disk', '/media/medivh/Disk') -> '/'``
    """
    root_real = os.path.realpath(mount_root)
    path_real = os.path.realpath(full_path)
    rel = os.path.relpath(path_real, root_real)
    if rel in ('.', ''):
        return '/'
    if rel == '..' or rel.startswith('..' + os.sep):
        raise ValueError(f'Path {full_path!r} is outside media root {mount_root!r}')
    if os.sep == '\\':
        rel = rel.replace('\\', '/')
    return '/' + rel.lstrip('/')


def from_media_relative_path(mount_root, rel_path):
    """Resolve a portable ``/``-prefixed media path onto the local ``mount_root``."""
    raw = rel_path or ''
    if os.sep == '\\':
        raw = raw.replace('\\', '/')
    parts = [p for p in raw.split('/') if p and p != '.']
    # '..' escapes upwards; on Windows a drive-qualified component such as 'C:'
    # makes os.path.join switch drives.
    if any(p == '..' or (os.name == 'nt' and ':' in p) for p in parts):
        raise ValueError(f'Invalid media relative path: {rel_path!r}')
    root = os.path.realpath(mount_root)
    if not parts:
        return root
    return os.path.join(root, *parts)
