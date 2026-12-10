"""Tests for portable storage media identity, cross-machine fingerprinting,
portable snapshot isolation, single-pass move/offload, and global replica ledger."""

import hashlib
import json
import os
import time

import pytest

from fshub import index_db, media as media_mod
from fshub.api.explorer import get_filtered_files
from fshub.scanning import run_scan_to_snapshot


def _wait_for_backup(client, task_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f'/api/v1/backup/status/{task_id}')
        data = resp.get_json()
        if data['status'] in ('completed', 'completed_with_errors', 'error', 'cancelled'):
            return data
        time.sleep(0.02)
    raise AssertionError(f'Backup task {task_id} timed out')


def _wait_for_hash(client, task_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f'/api/v1/hash/status/{task_id}')
        data = resp.get_json()
        if data['status'] in ('completed', 'error', 'cancelled'):
            return data
        time.sleep(0.02)
    raise AssertionError(f'Hash task {task_id} timed out')


def test_cross_platform_volume_fingerprint_stability():
    """Linux and Windows metadata for the same GPT/NTFS disk yield identical fingerprints."""
    # Same disk seen on Linux (lsblk) vs Windows (Get-Partition + GetVolumeInformation)
    linux_fp, linux_comps = media_mod.compute_volume_fingerprint(
        partuuid='d05e75d4-3ad8-4a76-a0d7-8dc6e7c0a0ee',
        fs_uuid='90FABB5CFABB3D72',
        fs_type='ntfs3',
        size_bytes=4000768327680,
    )
    win_fp, win_comps = media_mod.compute_volume_fingerprint(
        partuuid='{D05E75D4-3AD8-4A76-A0D7-8DC6E7C0A0EE}',
        fs_uuid='FABB3D72',
        fs_type='NTFS',
        size_bytes=4000768327680,
    )
    assert linux_fp.startswith('vol_')
    assert linux_fp == win_fp
    assert media_mod.derive_stable_media_id(linux_fp) == media_mod.derive_stable_media_id(win_fp)
    assert linux_comps['ntfs_low32'] == 'FABB3D72'
    assert win_comps['ntfs_low32'] == 'FABB3D72'

    # FAT32 / exFAT UUID normalization across hyphenated Linux vs compact Windows
    fat_linux, _ = media_mod.compute_volume_fingerprint(fs_uuid='5DCF-01B7', fs_type='vfat')
    fat_win, _ = media_mod.compute_volume_fingerprint(fs_uuid='5dcf01b7', fs_type='FAT32')
    assert fat_linux == fat_win and fat_linux.startswith('vol_')


def test_media_register_anchor_and_online_resolution(client, tmp_path):
    """Registering a mounted path writes .fshub_media.json and resolves online across lookups."""
    usb_mount = tmp_path / 'usb_4tb'
    usb_mount.mkdir()

    resp = client.post('/api/v1/media/register', json={
        'name': 'Seagate-4TB',
        'mount_path': str(usb_mount),
        'media_type': 'External HDD',
        'portable': True,
        'write_marker': True,
    })
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload['success'] is True
    assert payload['marker_written'] is True
    media_id = payload['media']['media_id']
    assert media_id.startswith('media_')

    # On-disk marker file exists and carries the same media_id
    marker_path = usb_mount / media_mod.MARKER_FILENAME
    assert marker_path.is_file()
    marker_data = json.loads(marker_path.read_text(encoding='utf-8'))
    assert marker_data['media_id'] == media_id
    assert marker_data['name'] == 'Seagate-4TB'

    # Re-registering the same mount updates the existing record instead of duplicating
    resp2 = client.post('/api/v1/media/register', json={
        'name': 'Seagate-4TB-Renamed',
        'mount_path': str(usb_mount),
        'media_type': 'External HDD',
    })
    assert resp2.status_code == 200
    assert resp2.get_json()['media']['media_id'] == media_id

    listed = client.get('/api/v1/media').get_json()['media']
    assert len(listed) == 1
    assert listed[0]['name'] == 'Seagate-4TB-Renamed'
    assert listed[0]['online'] is True
    assert os.path.realpath(listed[0]['mount_path']) == os.path.realpath(str(usb_mount))

    # Tombstone deletion removes it from the registry
    del_resp = client.delete(f'/api/v1/media/{media_id}')
    assert del_resp.status_code == 200
    assert client.get('/api/v1/media').get_json()['media'] == []


def test_media_register_validation_errors(client, tmp_path):
    assert client.post('/api/v1/media/register', json={'name': ''}).status_code == 400
    assert client.post('/api/v1/media/register', json={
        'name': 'Bad', 'mount_path': str(tmp_path / 'missing'),
    }).status_code == 400
    assert client.post('/api/v1/media/register', json={
        'name': 'Bad', 'portable': 'yes',
    }).status_code == 400
    assert client.delete('/api/v1/media/nonexistent-id').status_code == 404


def test_portable_media_scan_uses_relative_paths_and_host_scan_skips_it(client, tmp_path):
    """Portable media snapshots store mount-independent paths and host scans exclude portable mounts."""
    host_root = tmp_path / 'host_root'
    host_root.mkdir()
    (host_root / 'local_doc.txt').write_bytes(b'belongs-to-host')

    usb_mount = host_root / 'mounted_usb'
    usb_mount.mkdir()
    (usb_mount / 'models').mkdir()
    (usb_mount / 'models' / 'qwen.bin').write_bytes(b'model-weights-data')

    reg = client.post('/api/v1/media/register', json={
        'name': 'USB-Models',
        'mount_path': str(usb_mount),
        'portable': True,
        'write_marker': True,
    }).get_json()
    media_id = reg['media']['media_id']

    # 1. Host scan automatically skips the registered portable mount!
    host_snap = run_scan_to_snapshot(str(host_root))['result_file']
    host_files = get_filtered_files(host_snap, [], [])
    assert [f['name'] for f in host_files] == ['local_doc.txt']

    # 2. Portable media scan records '/' relative paths and os_name='Portable'
    media_snap = run_scan_to_snapshot(str(usb_mount), media_id=media_id, media_name='USB-Models')['result_file']
    meta = index_db.get_snapshot_meta(media_snap)
    assert meta['owner_key'] == f'media:{media_id}'
    assert meta['os_name'] == 'Portable'
    assert meta['root_path'] == '/'

    media_files = get_filtered_files(media_snap, [], [])
    paths = sorted(f['full_path'] for f in media_files)
    assert '/models/qwen.bin' in paths
    # Never leaks the host-specific mount path prefix
    assert all(str(usb_mount) not in p for p in paths)

    # 3. Hashing the portable snapshot resolves files via its live mount and stores hashes under media:<id>
    h_resp = client.post('/api/v1/hash/calculate', json={'snapshot_filename': media_snap})
    assert h_resp.status_code == 202
    h_status = _wait_for_hash(client, h_resp.get_json()['task_id'])
    assert h_status['status'] == 'completed'
    expected_hash = hashlib.sha256(b'model-weights-data').hexdigest()
    replicas = client.get(f'/api/v1/replicas/{expected_hash}').get_json()
    assert replicas['location_count'] == 1
    assert replicas['snapshot_copies'][0]['media_id'] == media_id
    assert replicas['snapshot_copies'][0]['full_path'] == '/models/qwen.bin'


def test_single_pass_move_to_portable_media_updates_ledger_and_deletes_source(client, tmp_path):
    """Moving files to a registered portable medium hashes in a single pass,
    writes atomically, records the global replica on media:<id>, removes the source,
    and updates replica accounting immediately without rescanning."""
    src_dir = tmp_path / 'local_models'
    src_dir.mkdir()
    weight_file = src_dir / 'qwen_9b.safetensors'
    payload = b'Q' * (256 * 1024)
    weight_file.write_bytes(payload)
    expected_hash = hashlib.sha256(payload).hexdigest()

    # Take a snapshot of the local machine and hash it so the file is initially on host
    local_snap = run_scan_to_snapshot(str(src_dir))['result_file']
    h_resp = client.post('/api/v1/hash/calculate', json={'snapshot_filename': local_snap})
    assert _wait_for_hash(client, h_resp.get_json()['task_id'])['status'] == 'completed'

    before_rep = client.get(f'/api/v1/replicas/{expected_hash}').get_json()
    assert before_rep['location_count'] == 1
    assert len(before_rep['snapshot_copies']) == 1

    # Register portable external disk
    usb_mount = tmp_path / 'ext_usb'
    usb_mount.mkdir()
    reg = client.post('/api/v1/media/register', json={
        'name': 'Backup-4TB',
        'mount_path': str(usb_mount),
        'portable': True,
        'write_marker': True,
    }).get_json()
    media_id = reg['media']['media_id']

    # Dry run move by explicit path to target_media_id + subpath
    dry = client.post('/api/v1/transfer', json={
        'snapshot_filename': local_snap,
        'paths': [str(src_dir)],
        'target_media_id': media_id,
        'target_subpath': 'offloaded_models',
        'mode': 'move',
        'backup_name': 'MoveModels',
        'dry_run': True,
    })
    assert dry.status_code == 200
    assert dry.get_json()['files_found'] == 1
    assert dry.get_json()['total_bytes'] == len(payload)
    assert weight_file.exists()  # dry run never touches disk

    # Execute actual move
    mv = client.post('/api/v1/transfer', json={
        'snapshot_filename': local_snap,
        'paths': [str(src_dir)],
        'target_media_id': media_id,
        'target_subpath': 'offloaded_models',
        'mode': 'move',
        'backup_name': 'MoveModels',
    })
    assert mv.status_code == 200
    st = _wait_for_backup(client, mv.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert st['completed_files'] == 1
    assert st['removed_source_files'] == 1

    # Source file is removed from local disk; destination file exists with exact content
    assert not weight_file.exists()
    dest_matches = list((usb_mount / 'offloaded_models').rglob('qwen_9b.safetensors'))
    assert len(dest_matches) == 1
    assert dest_matches[0].read_bytes() == payload

    # Immediately (without rescanning either host or USB), replica lookup reflects:
    # - host copy removed by ledger
    # - 1 live copy on portable media:<media_id> (NOT double-counted as 2!)
    after_rep = client.get(f'/api/v1/replicas/{expected_hash}').get_json()
    assert after_rep['location_count'] == 1
    assert after_rep['snapshot_copies'] == []
    assert len(after_rep['ledger_copies']) == 1
    assert after_rep['ledger_copies'][0]['media_id'] == media_id
    assert after_rep['ledger_copies'][0]['full_path'].startswith('/offloaded_models/')
    assert after_rep['ledger_copies'][0]['full_path'].endswith('/qwen_9b.safetensors')

    # Target media hash cache already has the hash, so scanning USB later reuses it with 0 disk reads
    usb_snap = run_scan_to_snapshot(str(usb_mount), media_id=media_id, media_name='Backup-4TB')['result_file']
    h2 = client.post('/api/v1/hash/calculate', json={'snapshot_filename': usb_snap})
    h2_st = _wait_for_hash(client, h2.get_json()['task_id'])
    assert h2_st['status'] == 'completed'
    assert h2_st['result']['files_reused_from_cache'] >= 1

    # Even after scanning the USB, replica count stays 1 (not double-counted with backup_copies!)
    post_scan_rep = client.get(f'/api/v1/replicas/{expected_hash}').get_json()
    assert post_scan_rep['location_count'] == 1
    assert len(post_scan_rep['snapshot_copies']) == 1
    assert post_scan_rep['snapshot_copies'][0]['media_id'] == media_id


def test_transfer_rejects_path_traversal_and_invalid_modes(client, tmp_path):
    usb_mount = tmp_path / 'usb_guard'
    usb_mount.mkdir()
    reg = client.post('/api/v1/media/register', json={
        'name': 'GuardUSB', 'mount_path': str(usb_mount),
    }).get_json()
    media_id = reg['media']['media_id']

    src = tmp_path / 'f.txt'
    src.write_bytes(b'hello')

    # Path traversal in target_subpath must be rejected
    bad_sub = client.post('/api/v1/transfer', json={
        'paths': [str(src)],
        'target_media_id': media_id,
        'target_subpath': '../../etc',
        'mode': 'copy',
    })
    assert bad_sub.status_code == 400

    # Invalid mode rejected
    bad_mode = client.post('/api/v1/transfer', json={
        'paths': [str(src)],
        'target_media_id': media_id,
        'mode': 'teleport',
    })
    assert bad_mode.status_code == 400

    # move is forbidden on zip backups
    bad_zip = client.post('/api/v1/backup/zip', json={
        'paths': [str(src)],
        'target_path': str(tmp_path / 'zips'),
        'mode': 'move',
    })
    assert bad_zip.status_code == 400
