"""Utility functions for fshub"""

import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import uuid


class UnsafePathError(ValueError):
    """Raised when a user supplied name would escape its base directory."""


# '%' is allowed so percent-encoded components (see encode_name_component)
# stay valid; it can never be used to escape a directory.
_SAFE_NAME_RE = re.compile(r'^[A-Za-z0-9._%-]+$')
_SAFE_CHAR_RE = re.compile(r'[A-Za-z0-9._-]')

# Keep generated file names well below the 255 byte limit of common file
# systems, leaving room for the caller's prefix and suffix.
MAX_NAME_LENGTH = 120


def encode_name_component(value, what='name'):
    """Turn arbitrary text into a safe, reversible-enough file name part.

    Host names may legitimately contain spaces, quotes or non-ASCII
    characters ("Ann's MacBook Pro", "办公室-PC"), so rejecting them would
    make the device registry unusable on perfectly normal machines. Instead
    every character outside the safe set is percent-encoded, which keeps the
    mapping injective (distinct values never share a file) while guaranteeing
    the result cannot escape its directory.
    """
    if not isinstance(value, str) or not value:
        raise UnsafePathError(f'Invalid {what}: value is required')

    encoded = ''.join(
        ch if _SAFE_CHAR_RE.fullmatch(ch)
        else ''.join(f'%{byte:02X}' for byte in ch.encode('utf-8'))
        for ch in value
    )

    # '.'/'..' are valid host names but not valid file names, and an overly
    # long name would fail at open() time; both fall back to a deterministic
    # digest. The '%-' marker cannot appear in normal output (a '%' is only
    # ever emitted as part of a '%XX' escape), so a fallback name can never
    # collide with an ordinary one.
    if encoded in ('.', '..') or len(encoded) > MAX_NAME_LENGTH:
        digest = hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]
        encoded = encoded[: MAX_NAME_LENGTH - len(digest) - 2] + '%-' + digest

    return encoded


def sanitize_name(name, what='name'):
    """Validate a user supplied file name component.

    Only a conservative character set is allowed so the value can never be
    used to escape its base directory.
    """
    if not name or not isinstance(name, str):
        raise UnsafePathError(f'Invalid {what}: value is required')
    if name in ('.', '..') or not _SAFE_NAME_RE.match(name):
        raise UnsafePathError(f'Invalid {what}: {name!r}')
    return name


def safe_join(base_dir, *names, what='name'):
    """Join validated name components onto base_dir, refusing to escape it."""
    for name in names:
        sanitize_name(name, what=what)
    return ensure_within(base_dir, os.path.join(base_dir, *names), what=what)


def ensure_within(base_dir, target_path, what='path'):
    """Return the realpath of target_path, ensuring it stays under base_dir."""
    base_real = os.path.realpath(base_dir)
    candidate = os.path.realpath(target_path)

    # rstrip so a filesystem root stays usable as a base: '/' + os.sep would
    # be '//' and 'E:\\' + os.sep would be 'E:\\\\', matching nothing.
    if candidate != base_real and not candidate.startswith(base_real.rstrip(os.sep) + os.sep):
        raise UnsafePathError(f'Invalid {what}: path escapes {base_dir}')
    return candidate


def fsync_dir(dir_path):
    """Fsync a directory on POSIX so new/renamed entries survive sudden power loss.

    A no-op on Windows, where directory handles cannot be fsynced this way.
    """
    if os.name != 'posix' or not hasattr(os, 'O_DIRECTORY'):
        return
    fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _get_linux_os_release():
    """Return freedesktop os-release data across Python versions."""
    if platform.system() != 'Linux':
        return {}

    freedesktop_os_release = getattr(platform, 'freedesktop_os_release', None)
    if freedesktop_os_release is not None:
        try:
            return freedesktop_os_release()
        except OSError:
            return {}

    for candidate in (Path('/etc/os-release'), Path('/usr/lib/os-release')):
        if not candidate.exists():
            continue

        os_release = {}
        try:
            with open(candidate, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    key, value = line.split('=', 1)
                    os_release[key] = value.strip().strip('"').strip("'")
        except OSError:
            return {}

        if os_release:
            return os_release

    return {}


def _get_memory_size():
    """Return total memory size, without requiring psutil."""
    try:
        import psutil
    except ModuleNotFoundError:
        psutil = None

    if psutil is not None:
        return psutil.virtual_memory().total

    if hasattr(os, 'sysconf'):
        try:
            page_size = os.sysconf('SC_PAGE_SIZE')
            phys_pages = os.sysconf('SC_PHYS_PAGES')
            if isinstance(page_size, int) and isinstance(phys_pages, int):
                return page_size * phys_pages
        except (OSError, ValueError):
            pass

    return None


def _get_storage_space():
    """Return total storage size for the default root path."""
    root_path = 'C:\\' if platform.system() == 'Windows' else '/'
    try:
        return shutil.disk_usage(root_path).total
    except OSError:
        return None

def get_machine_id():
    """Return a stable per-machine device ID persisted outside synced files.

    First checks ``<data_path>/cache/device_id`` (creating it on first run
    using a deterministic hardware thumbprint or random UUID so OS upgrades
    or NIC/MAC changes never turn one machine into a new device).
    """
    from ..config import get_config

    id_path = get_config().machine_id_path
    try:
        if os.path.exists(id_path):
            with open(id_path, 'r', encoding='utf-8') as f:
                existing = f.read().strip()
            if existing:
                return existing
    except OSError:
        pass

    machine_id = calculate_thumbprint()
    try:
        os.makedirs(os.path.dirname(id_path), exist_ok=True)
        with open(id_path, 'w', encoding='utf-8') as f:
            f.write(machine_id + '\n')
    except OSError:
        pass
    return machine_id


def get_system_info():
    """Get system information for the current device"""
    # Get MAC address
    mac = ':'.join(['{:02x}'.format((uuid.getnode() >> elements) & 0xff)
                   for elements in range(0,2*6,2)][::-1])

    device_id = get_machine_id()
    device_info = {
        'device_id': device_id,
        'device_name': platform.node(),  # Default to hostname
        'device_type': 'PC',  # Will be updated by user
        'device_model': platform.machine(),
        'host_name': platform.node(),
        'cpu_model': platform.processor(),
        'memory_size': _get_memory_size(),
        'storage_space': _get_storage_space(),
        'ip_addr': socket.gethostbyname(socket.gethostname()),
        'mac_addr': mac,
        'os_name': platform.system(),  # OS name (e.g., Linux, Windows, Darwin)
        'os_version': platform.version(),  # OS version
        'os_release': platform.release(),  # OS release (e.g., kernel version on Linux)
        'freedesktop_os_release': _get_linux_os_release(),
        'thumbprint': device_id,
    }
    return device_info


def calculate_thumbprint():
    """Calculate a unique thumbprint for the current machine"""
    import hashlib

    # Combine various system identifiers to create a unique thumbprint
    identifiers = [
        platform.node(),  # hostname
        platform.machine(),  # architecture
        platform.processor(),  # CPU
        platform.system(),  # OS name
        platform.release(),  # OS release
        str(uuid.getnode()),  # MAC address
    ]

    combined = ''.join(identifiers).encode('utf-8')
    return hashlib.sha256(combined).hexdigest()


def format_bytes(bytes_value):
    """Format bytes to human readable format"""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_value < 1024.0:
            return f"{bytes_value:.2f} {unit}"
        bytes_value /= 1024.0
    return f"{bytes_value:.2f} PB"


def join_snapshot_path(base_path, *paths, snapshot_os=None):
    """
    Join paths based on the snapshot's OS platform.
    
    Args:
        base_path: The base path from the snapshot
        *paths: Additional path components to join
        snapshot_os: The OS of the snapshot (Windows, Linux, Darwin, etc.)
                    If None, will try to detect from path format
    
    Returns:
        Joined path using the appropriate separator for the snapshot's OS
    """
    if snapshot_os is None:
        # Try to detect OS from path format
        if base_path.startswith('/'):
            # Unix-like path (Linux/Darwin)
            snapshot_os = 'Linux'
        elif len(base_path) >= 2 and base_path[1] == ':':
            # Windows path (e.g., C:\ or C:/)
            snapshot_os = 'Windows'
        else:
            # Default to Unix-like
            snapshot_os = 'Linux'
    
    # Choose separator based on snapshot's OS
    if snapshot_os == 'Windows':
        # Special case: Windows root "/" with drive letters
        if base_path == '/' and paths:
            # Check if the first path component is a drive letter (e.g., "C:")
            first_path = paths[0]
            if len(first_path) >= 2 and first_path[1] == ':':
                # This is a drive letter, use it directly
                if len(first_path) == 2:
                    result = first_path + '\\'
                else:
                    result = first_path.replace('/', '\\')
                # Append remaining paths
                for path in paths[1:]:
                    if path:
                        result = result.rstrip('\\') + '\\' + path.lstrip('\\/')
                return result
        
        # For consistency, convert any forward slashes to backslashes
        result = base_path.replace('/', '\\')
        for path in paths:
            if path:
                result = result.rstrip('\\') + '\\' + path.lstrip('\\/')
    else:
        # Unix-like systems (Linux, Darwin, etc.). Backslashes are ordinary
        # file name characters here, so they must be left alone: rewriting
        # them would rename "a\b" to "a/b" and collide with a real "a/b".
        result = base_path
        for path in paths:
            if path:
                result = result.rstrip('/') + '/' + path.lstrip('/')

    return result


def detect_snapshot_os(path):
    """Best-effort detection of the OS a snapshot path came from."""
    if len(path) >= 2 and path[1] == ':':
        return 'Windows'
    if path.startswith('\\\\'):
        return 'Windows'
    return 'Linux'


def snapshot_separator(snapshot_os):
    """Return the path separator used by a snapshot's OS."""
    return '\\' if snapshot_os == 'Windows' else '/'


def snapshot_dirname(path, snapshot_os=None):
    """Return the parent directory of a snapshot path, or None at the root.

    The result is always a key that can appear in a snapshot index, which
    means separators are preserved at a root: the parent of ``C:\\Users`` is
    ``C:\\`` (not ``C:``) and the parent of ``/home`` is ``/``.
    """
    if snapshot_os is None:
        snapshot_os = detect_snapshot_os(path)

    separator = snapshot_separator(snapshot_os)

    if snapshot_os == 'Windows':
        # A bare drive root has no parent inside the snapshot itself.
        if len(path.rstrip(separator)) <= 2 and path[1:2] == ':':
            return None
    elif path == separator:
        return None

    stripped = path.rstrip(separator)
    idx = stripped.rfind(separator)
    if idx < 0:
        return None
    if idx == 0:
        # Direct child of the POSIX root.
        return separator

    parent = stripped[:idx]
    # Keep the trailing separator on a Windows drive root so the result
    # matches the indexed path: "C:\\Users" -> "C:\\", never "C:".
    if snapshot_os == 'Windows' and len(parent) == 2 and parent[1] == ':':
        return parent + separator
    return parent


def snapshot_relative_path(full_path, snapshot_os=None):
    """Convert an absolute snapshot path into a safe *relative* POSIX path.

    Used when mirroring files into a backup target so that neither Windows
    drive letters nor leading separators can escape the target directory.
    """
    if snapshot_os is None:
        snapshot_os = detect_snapshot_os(full_path)

    # Backslashes are only separators on Windows; POSIX allows them inside
    # file names, so touching them there would merge distinct files.
    path = full_path.replace('\\', '/') if snapshot_os == 'Windows' else full_path

    # Strip a Windows drive letter: "C:/Users/x" -> "C/Users/x"
    if snapshot_os == 'Windows' and len(path) >= 2 and path[1] == ':':
        path = path[0] + path[2:]

    parts = []
    for part in path.split('/'):
        if not part or part == '.':
            continue
        if part == '..':
            # Never allow traversal in a generated destination path.
            continue
        # Other components are kept verbatim: a trailing ':' is a legal
        # POSIX file name character and stripping it would let two distinct
        # sources collide on one destination.
        parts.append(part)

    return '/'.join(parts)
