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

    # MBR NTFS (no PARTUUID, or Linux MBR pseudo-PARTUUID like 1234abcd-01):
    # Linux 64-bit serial vs Windows 32-bit low serial + exact size produce the same ID
    mbr_linux_fp, mbr_comps = media_mod.compute_volume_fingerprint(
        partuuid='1234abcd-01', fs_uuid='90FABB5CFABB3D72', fs_type='ntfs3', size_bytes=4000768327680,
    )
    assert mbr_comps['partuuid'] == ''
    mbr_win_fp, _ = media_mod.compute_volume_fingerprint(
        partuuid='', fs_uuid='FABB3D72', fs_type='NTFS', size_bytes=4000768327680,
    )
    assert mbr_linux_fp == mbr_win_fp and mbr_linux_fp.startswith('vol_')
    # Different partition size with same 32-bit serial does not collide
    mbr_other_fp, _ = media_mod.compute_volume_fingerprint(
        partuuid='', fs_uuid='FABB3D72', fs_type='NTFS', size_bytes=1000000000000,
    )
    assert mbr_other_fp != mbr_linux_fp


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


# --- PR #5 review regression tests ------------------------------------------


def test_register_rejects_markerless_non_block_mount(client, tmp_path):
    """Registering an arbitrary folder without a volume fingerprint or marker must fail clearly."""
    folder = tmp_path / 'plain_nas_dir'
    folder.mkdir()
    resp = client.post('/api/v1/media/register', json={
        'name': 'MarkerlessNAS',
        'mount_path': str(folder),
        'write_marker': False,
    })
    assert resp.status_code == 400
    assert 'Cannot bind' in resp.get_json()['error']


def test_portable_media_scan_rejects_subdirectory(client, tmp_path):
    """Portable media snapshots must start at the registered mount root, not a subdirectory."""
    usb = tmp_path / 'usb_root'
    sub = usb / 'models'
    sub.mkdir(parents=True)
    (sub / 'm.bin').write_bytes(b'data')

    media_id = client.post('/api/v1/media/register', json={
        'name': 'RootOnlyUSB', 'mount_path': str(usb), 'write_marker': True,
    }).get_json()['media']['media_id']

    resp = client.post('/api/v1/scan', json={
        'path': str(sub),
        'media_id': media_id,
    })
    assert resp.status_code == 400
    assert 'mount root' in resp.get_json()['error']


def test_explicit_paths_ignore_unrelated_snapshot_and_preserve_anchor(client, tmp_path):
    """Explicit local paths ignore incidental snapshot selection; media-to-media copy
    never overwrites the destination's .fshub_media.json anchor."""
    usb_a = tmp_path / 'usb_a'
    usb_b = tmp_path / 'usb_b'
    usb_a.mkdir()
    usb_b.mkdir()
    (usb_a / 'keep.bin').write_bytes(b'from-usb-a')

    id_a = client.post('/api/v1/media/register', json={
        'name': 'USB-A', 'mount_path': str(usb_a), 'write_marker': True,
    }).get_json()['media']['media_id']
    id_b = client.post('/api/v1/media/register', json={
        'name': 'USB-B', 'mount_path': str(usb_b), 'write_marker': True,
    }).get_json()['media']['media_id']

    snap_a = run_scan_to_snapshot(str(usb_a), media_id=id_a, media_name='USB-A')['result_file']

    # 1. Explicit local path succeeds even when a portable snapshot is still selected in UI
    local_file = tmp_path / 'local_only.bin'
    local_file.write_bytes(b'local-content')
    resp = client.post('/api/v1/transfer', json={
        'snapshot_filename': snap_a,
        'paths': [str(local_file)],
        'target_media_id': id_b,
        'target_subpath': 'from_local',
        'mode': 'copy',
    })
    assert resp.status_code == 200
    assert _wait_for_backup(client, resp.get_json()['task_id'])['status'] == 'completed'
    assert list((usb_b / 'from_local').rglob('local_only.bin'))

    # 2. Copying portable snapshot A onto portable medium B root never clobbers B's anchor
    resp2 = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap_a,
        'target_media_id': id_b,
        'target_subpath': '',
        'mode': 'copy',
    })
    assert resp2.status_code == 200
    assert _wait_for_backup(client, resp2.get_json()['task_id'])['status'] == 'completed'
    assert (usb_b / 'keep.bin').read_bytes() == b'from-usb-a'
    anchor_b = json.loads((usb_b / media_mod.MARKER_FILENAME).read_text(encoding='utf-8'))
    assert anchor_b['media_id'] == id_b


def test_move_keeps_source_on_fsync_failure(client, tmp_path, monkeypatch):
    """If os.fsync fails in move mode, the transfer must fail and keep the source file."""
    import fshub.api.backup as backup_module

    src = tmp_path / 'precious.bin'
    src.write_bytes(b'do-not-lose')
    usb = tmp_path / 'usb_fsync'
    usb.mkdir()
    media_id = client.post('/api/v1/media/register', json={
        'name': 'FsyncUSB', 'mount_path': str(usb), 'write_marker': True,
    }).get_json()['media']['media_id']

    def failing_fsync(_fd):
        raise OSError('simulated USB write flush failure')

    monkeypatch.setattr(backup_module.os, 'fsync', failing_fsync)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src)],
        'target_media_id': media_id,
        'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'completed_with_errors'
    assert st['failed_files'] == 1
    assert st['removed_source_files'] == 0
    assert src.read_bytes() == b'do-not-lose'


def test_ledger_overwrite_rescan_cutoff_and_media_to_media_move_accounting(client, tmp_path):
    """Verify replica accuracy across:
    1) overwriting a path with a new hash supersedes the old hash,
    2) moving from USB-A to USB-B leaves location_count == 1 (no stale backup_copies ghost),
    3) deleting a file on USB and rescanning supersedes old ledger adds in both
       replica queries and retirement analysis -- even within the same second,
       because additions are tied to the snapshot they were made on top of."""
    src_dir = tmp_path / 'src_acct'
    src_dir.mkdir()
    f = src_dir / 'data.bin'
    v1 = b'version-1-payload'
    v2 = b'version-2-payload-updated'
    h1 = hashlib.sha256(v1).hexdigest()
    h2 = hashlib.sha256(v2).hexdigest()
    f.write_bytes(v1)

    usb_a = tmp_path / 'usb_acct_a'
    usb_b = tmp_path / 'usb_acct_b'
    usb_a.mkdir()
    usb_b.mkdir()
    id_a = client.post('/api/v1/media/register', json={
        'name': 'USB-A', 'mount_path': str(usb_a), 'write_marker': True,
    }).get_json()['media']['media_id']
    id_b = client.post('/api/v1/media/register', json={
        'name': 'USB-B', 'mount_path': str(usb_b), 'write_marker': True,
    }).get_json()['media']['media_id']

    # Copy v1 to USB-A, then overwrite with v2 at the same destination path
    r1 = client.post('/api/v1/transfer', json={
        'paths': [str(f)], 'target_media_id': id_a, 'target_subpath': 'slot', 'mode': 'copy',
    })
    assert _wait_for_backup(client, r1.get_json()['task_id'])['status'] == 'completed'
    assert client.get(f'/api/v1/replicas/{h1}').get_json()['location_count'] == 1

    f.write_bytes(v2)
    r2 = client.post('/api/v1/transfer', json={
        'paths': [str(f)], 'target_media_id': id_a, 'target_subpath': 'slot', 'mode': 'copy',
    })
    assert _wait_for_backup(client, r2.get_json()['task_id'])['status'] == 'completed'
    # Overwritten v1 must no longer appear as a live replica on USB-A
    assert client.get(f'/api/v1/replicas/{h1}').get_json()['location_count'] == 0
    assert client.get(f'/api/v1/replicas/{h2}').get_json()['location_count'] == 1

    # Scan USB-A and move its copy of v2 to USB-B
    snap_a = run_scan_to_snapshot(str(usb_a), media_id=id_a, media_name='USB-A')['result_file']
    mv_ab = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap_a, 'target_media_id': id_b, 'target_subpath': 'migrated', 'mode': 'move',
    })
    assert _wait_for_backup(client, mv_ab.get_json()['task_id'])['status'] == 'completed'
    rep_after_ab = client.get(f'/api/v1/replicas/{h2}').get_json()
    assert rep_after_ab['location_count'] == 1
    assert rep_after_ab['snapshot_copies'] == []
    assert rep_after_ab['backup_copies'] == []
    assert len(rep_after_ab['ledger_copies']) == 1
    assert rep_after_ab['ledger_copies'][0]['media_id'] == id_b

    # Now delete the file from USB-B and take a newer snapshot of USB-B -> ledger add is superseded
    for p in (usb_b / 'migrated').rglob('data.bin'):
        p.unlink()
    run_scan_to_snapshot(str(usb_b), media_id=id_b, media_name='USB-B')

    # Local host snapshot of src_dir (which still has v2) should see 0 external copies
    host_snap = run_scan_to_snapshot(str(src_dir))['result_file']
    ht = client.post('/api/v1/hash/calculate', json={'snapshot_filename': host_snap})
    assert _wait_for_hash(client, ht.get_json()['task_id'])['status'] == 'completed'

    assert client.get(f'/api/v1/replicas/{h2}').get_json()['location_count'] == 1  # only host
    audit = client.post('/api/v1/retire/analyze', json={'snapshot_filename': host_snap}).get_json()
    assert audit['summary']['unique_files'] == 1
    assert audit['summary']['redundant_files'] == 0


def test_posix_literal_backslash_preserved_in_portable_paths(tmp_path):
    if os.name == 'nt':
        pytest.skip('Backslash is a path separator on Windows')
    mount = tmp_path / 'posix_usb'
    sub = mount / 'dir\\with\\backslash'
    sub.mkdir(parents=True)
    fp = sub / 'odd\\name.bin'
    fp.write_bytes(b'x')

    rel = media_mod.to_media_relative_path(str(mount), str(fp))
    assert rel == '/dir\\with\\backslash/odd\\name.bin'
    resolved = media_mod.from_media_relative_path(str(mount), rel)
    assert os.path.realpath(resolved) == os.path.realpath(str(fp))


def test_offline_bound_media_rejects_arbitrary_path_scan(client, tmp_path):
    """An offline bound portable medium must not accept an unrelated local path."""
    usb = tmp_path / 'usb_offline'
    usb.mkdir()
    media_id = client.post('/api/v1/media/register', json={
        'name': 'OfflineUSB', 'mount_path': str(usb), 'write_marker': True,
    }).get_json()['media']['media_id']

    # Unmount / remove the media directory so it is offline
    (usb / media_mod.MARKER_FILENAME).unlink()
    usb.rmdir()

    unrelated = tmp_path / 'local_dir'
    unrelated.mkdir()
    resp = client.post('/api/v1/scan', json={'path': str(unrelated), 'media_id': media_id})
    assert resp.status_code == 400
    assert 'offline' in resp.get_json()['error'].lower()


def test_explicit_paths_resolve_portable_owner_skip_anchor_and_reject_overlap(client, tmp_path):
    """Explicit paths inside an online portable medium resolve ownership to media:<id>,
    never delete .fshub_media.json, and reject overlapping source/destination transfers."""
    usb_a = tmp_path / 'exp_usb_a'
    usb_b = tmp_path / 'exp_usb_b'
    (usb_a / 'models').mkdir(parents=True)
    usb_b.mkdir()
    payload = b'explicit-media-weights'
    h = hashlib.sha256(payload).hexdigest()
    (usb_a / 'models' / 'w.bin').write_bytes(payload)

    id_a = client.post('/api/v1/media/register', json={
        'name': 'ExpA', 'mount_path': str(usb_a), 'write_marker': True,
    }).get_json()['media']['media_id']
    id_b = client.post('/api/v1/media/register', json={
        'name': 'ExpB', 'mount_path': str(usb_b), 'write_marker': True,
    }).get_json()['media']['media_id']

    snap_a = run_scan_to_snapshot(str(usb_a), media_id=id_a, media_name='ExpA')['result_file']
    ht = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap_a})
    assert _wait_for_hash(client, ht.get_json()['task_id'])['status'] == 'completed'
    assert client.get(f'/api/v1/replicas/{h}').get_json()['location_count'] == 1

    # Move entire usb_a via explicit path to usb_b: anchor must survive on usb_a,
    # and removal must be recorded under media:id_a (so location_count stays 1, on id_b).
    mv = client.post('/api/v1/transfer', json={
        'paths': [str(usb_a)],
        'target_media_id': id_b,
        'target_subpath': 'migrated',
        'mode': 'move',
    })
    assert mv.status_code == 200
    st = _wait_for_backup(client, mv.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert (usb_a / media_mod.MARKER_FILENAME).is_file()
    assert not (usb_a / 'models' / 'w.bin').exists()

    rep = client.get(f'/api/v1/replicas/{h}').get_json()
    assert rep['location_count'] == 1
    assert rep['snapshot_copies'] == []
    assert len(rep['ledger_copies']) == 1
    assert rep['ledger_copies'][0]['media_id'] == id_b

    # Overlapping transfer rejection: /foo.bin + /archive/foo.bin into /archive
    ov_usb = tmp_path / 'ov_usb'
    (ov_usb / 'archive').mkdir(parents=True)
    (ov_usb / 'foo.bin').write_bytes(b'first')
    (ov_usb / 'archive' / 'foo.bin').write_bytes(b'second')
    ov_id = client.post('/api/v1/media/register', json={
        'name': 'OvUSB', 'mount_path': str(ov_usb), 'write_marker': True,
    }).get_json()['media']['media_id']
    ov_snap = run_scan_to_snapshot(str(ov_usb), media_id=ov_id, media_name='OvUSB')['result_file']

    bad_ov = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': ov_snap,
        'target_media_id': ov_id,
        'target_subpath': 'archive',
        'mode': 'move',
    })
    assert bad_ov.status_code == 400
    assert 'Overlapping' in bad_ov.get_json()['error']
    assert (ov_usb / 'archive' / 'foo.bin').read_bytes() == b'second'


def test_append_ledger_imports_remote_events_before_advancing_watermark(config):
    """Remote events synced onto disk before a local append must not be skipped."""
    owner_key = 'media:media_remote_sync'
    ledger_path = index_db._ledger_file(owner_key)
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    remote_ev = {
        'event_id': 'ev_remote_001',
        'timestamp': 1700000010,
        'action': 'add',
        'owner_key': owner_key,
        'owner_type': 'media',
        'owner_id': 'media_remote_sync',
        'owner_name': 'RemoteUSB',
        'path': '/remote.bin',
        'size': 123,
        'mtime': 1700000000,
        'file_hash': 'a' * 64,
        'algorithm': 'sha256',
    }
    with open(ledger_path, 'w', encoding='utf-8') as f:
        f.write(json.dumps(remote_ev) + '\n')

    # Local append occurs without a prior query calling sync_ledger_from_disk()
    index_db.append_ledger_events(owner_key, [{
        'event_id': 'ev_local_002',
        'timestamp': 1700000020,
        'action': 'add',
        'owner_key': owner_key,
        'owner_type': 'media',
        'owner_id': 'media_remote_sync',
        'owner_name': 'RemoteUSB',
        'path': '/local.bin',
        'size': 456,
        'mtime': 1700000000,
        'file_hash': 'b' * 64,
        'algorithm': 'sha256',
    }])

    assert index_db.query_hash_replicas('a' * 64)['location_count'] == 1
    assert index_db.query_hash_replicas('b' * 64)['location_count'] == 1




def _register_usb(client, tmp_path, name):
    usb = tmp_path / name
    usb.mkdir()
    media_id = client.post('/api/v1/media/register', json={
        'name': name, 'mount_path': str(usb), 'write_marker': True,
    }).get_json()['media']['media_id']
    return usb, media_id


def test_batched_move_persists_metadata_per_batch_and_removes_all_sources(
        client, tmp_path, monkeypatch):
    """Move metadata is persisted per batch (not per file) and every source is removed."""
    import fshub.api.backup as backup_module

    src_dir = tmp_path / 'batch_src'
    src_dir.mkdir()
    payloads = {f'f{i}.bin': f'payload-{i}'.encode() * 100 for i in range(5)}
    for name, data in payloads.items():
        (src_dir / name).write_bytes(data)
    usb, media_id = _register_usb(client, tmp_path, 'BatchUSB')

    monkeypatch.setattr(backup_module, 'METADATA_BATCH_FILES', 2)
    # Only the size threshold may split batches, so the assertion below is deterministic.
    monkeypatch.setattr(backup_module, 'METADATA_BATCH_SECONDS', 3600)
    ledger_calls = []
    real_append = index_db.append_ledger_events

    def spy_append(owner_key, events, durable=False):
        ledger_calls.append([e['action'] for e in events])
        return real_append(owner_key, events, durable=durable)

    monkeypatch.setattr(index_db, 'append_ledger_events', spy_append)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert st['completed_files'] == 5
    assert st['removed_source_files'] == 5
    assert not any(src_dir.iterdir())

    # 5 files in batches of 2 -> 3 'add' appends + 3 'remove' appends (not 5 + 5).
    assert sorted(ledger_calls) == sorted([['add', 'add'], ['add', 'add'], ['add'],
                                           ['remove', 'remove'], ['remove', 'remove'], ['remove']])
    for data in payloads.values():
        rep = index_db.query_hash_replicas(hashlib.sha256(data).hexdigest())
        assert rep['location_count'] == 1
        assert rep['ledger_copies'][0]['media_id'] == media_id


def test_batched_move_keeps_whole_batch_when_metadata_fails(client, tmp_path, monkeypatch):
    """If a batch's replica metadata cannot be persisted, none of its sources are deleted."""
    src_dir = tmp_path / 'meta_fail_src'
    src_dir.mkdir()
    for i in range(3):
        (src_dir / f'k{i}.bin').write_bytes(b'keep' * (i + 1))
    _usb, media_id = _register_usb(client, tmp_path, 'MetaFailUSB')

    def failing_append(_owner_key, _events, durable=False):
        raise OSError('simulated ledger write failure')

    monkeypatch.setattr(index_db, 'append_ledger_events', failing_append)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'completed_with_errors'
    assert st['failed_files'] == 3
    assert st['removed_source_files'] == 0
    assert sorted(p.name for p in src_dir.iterdir()) == ['k0.bin', 'k1.bin', 'k2.bin']


def test_batched_move_keeps_source_when_destination_replaced_before_unlink(
        client, tmp_path, monkeypatch):
    """A destination overwritten between copy and batch flush must not cost the source."""
    import fshub.api.backup as backup_module

    # Keep both files in one batch regardless of runner speed.
    monkeypatch.setattr(backup_module, 'METADATA_BATCH_SECONDS', 3600)
    src_dir = tmp_path / 'dest_race_src'
    src_dir.mkdir()
    (src_dir / 'a.bin').write_bytes(b'A' * 64)
    (src_dir / 'b.bin').write_bytes(b'B' * 64)
    usb, media_id = _register_usb(client, tmp_path, 'RaceUSB')

    real_append = index_db.append_ledger_events
    replaced = []

    def append_then_clobber(owner_key, events, durable=False):
        result = real_append(owner_key, events, durable=durable)
        if not replaced:
            victim = next(e for e in events if e['action'] == 'add' and e['path'].endswith('/a.bin'))
            dest = os.path.join(str(usb), *victim['path'].strip('/').split('/'))
            other = dest + '.other'
            with open(other, 'wb') as f:
                f.write(b'someone else')
            os.replace(other, dest)
            replaced.append(dest)
        return result

    monkeypatch.setattr(index_db, 'append_ledger_events', append_then_clobber)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert replaced
    assert st['status'] == 'completed_with_errors'
    assert st['failed_files'] == 1
    assert st['removed_source_files'] == 1
    assert (src_dir / 'a.bin').read_bytes() == b'A' * 64
    assert not (src_dir / 'b.bin').exists()
    # Our already-published addition for the replaced destination is retracted
    # (identity-matched), so it no longer counts as a replica.
    assert index_db.query_hash_replicas(hashlib.sha256(b'A' * 64).hexdigest())['location_count'] == 0
    assert index_db.query_hash_replicas(hashlib.sha256(b'B' * 64).hexdigest())['location_count'] == 1


def test_transfer_rejects_duplicate_destinations_from_two_media(client, tmp_path):
    """A/foo.bin and B/foo.bin on two media map to one destination: reject up front."""
    usb_a, _ = _register_usb(client, tmp_path, 'DupA')
    usb_b, _ = _register_usb(client, tmp_path, 'DupB')
    (usb_a / 'foo.bin').write_bytes(b'from A')
    (usb_b / 'foo.bin').write_bytes(b'from B')

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(usb_a / 'foo.bin'), str(usb_b / 'foo.bin')],
        'target_path': str(tmp_path / 'dup_target'),
        'mode': 'move',
    })
    assert resp.status_code == 400
    assert 'Duplicate destination' in resp.get_json()['error']
    assert (usb_a / 'foo.bin').read_bytes() == b'from A'
    assert (usb_b / 'foo.bin').read_bytes() == b'from B'


def test_concurrent_transfers_to_same_destination_are_rejected(client, tmp_path, monkeypatch):
    """A running transfer reserves its destinations until it finishes."""
    import threading

    import fshub.api.backup as backup_module

    src = tmp_path / 'shared.bin'
    src.write_bytes(b'shared payload')
    target = tmp_path / 'shared_target'

    release = threading.Event()
    real_copy = backup_module._copy_and_hash

    def blocking_copy(source_path, dest_fileobj):
        release.wait(timeout=10)
        return real_copy(source_path, dest_fileobj)

    monkeypatch.setattr(backup_module, '_copy_and_hash', blocking_copy)
    body = {'paths': [str(src)], 'target_path': str(target), 'mode': 'copy'}

    first = client.post('/api/v1/transfer', json=body)
    assert first.status_code == 200
    second = client.post('/api/v1/transfer', json=body)
    assert second.status_code == 409
    assert 'another running transfer' in second.get_json()['error']

    release.set()
    assert _wait_for_backup(client, first.get_json()['task_id'])['status'] == 'completed'
    third = client.post('/api/v1/transfer', json=body)
    assert third.status_code == 200
    assert _wait_for_backup(client, third.get_json()['task_id'])['status'] == 'completed'


def test_copy_mode_reports_metadata_failures(client, tmp_path, monkeypatch):
    """Copied files whose replica metadata failed must not finish as a clean success."""
    src_dir = tmp_path / 'copy_meta_src'
    src_dir.mkdir()
    (src_dir / 'x.bin').write_bytes(b'x' * 10)
    (src_dir / 'y.bin').write_bytes(b'y' * 10)
    usb, media_id = _register_usb(client, tmp_path, 'CopyMetaUSB')

    def failing_append(_owner_key, _events, durable=False):
        raise OSError('simulated ledger write failure')

    monkeypatch.setattr(index_db, 'append_ledger_events', failing_append)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'copy',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'completed_with_errors'
    assert st['failed_files'] == 0
    assert st['completed_files'] == 2
    assert st['metadata_failed_files'] == 2
    assert 'rescan the target' in st['error']
    assert len(list(usb.rglob('*.bin'))) == 2


def test_zip_backup_of_portable_snapshot_uses_media_relative_member_names(client, tmp_path):
    """ZIP members of a portable snapshot must not carry the host mount path."""
    import zipfile

    usb, media_id = _register_usb(client, tmp_path, 'ZipUSB')
    (usb / 'models').mkdir()
    (usb / 'models' / 'a.bin').write_bytes(b'model bytes')
    snap = run_scan_to_snapshot(str(usb), media_id=media_id)['result_file']

    out_dir = tmp_path / 'zip_out'
    resp = client.post('/api/v1/backup/zip', json={
        'snapshot_filename': snap, 'target_path': str(out_dir),
    })
    assert resp.status_code == 200
    assert _wait_for_backup(client, resp.get_json()['task_id'])['status'] == 'completed'

    archives = list(out_dir.glob('*.zip'))
    assert len(archives) == 1
    with zipfile.ZipFile(archives[0]) as zf:
        assert zf.namelist() == ['models/a.bin']


def test_move_removal_hides_replica_in_other_algorithms(client, tmp_path):
    """SHA-256 removal events from a move also apply to MD5 replica queries."""
    src_dir = tmp_path / 'md5_src'
    src_dir.mkdir()
    payload = b'md5 tracked payload'
    (src_dir / 'm.bin').write_bytes(payload)
    md5_hex = hashlib.md5(payload).hexdigest()

    snap = run_scan_to_snapshot(str(src_dir))['result_file']
    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap, 'algorithm': 'md5'})
    assert _wait_for_hash(client, h.get_json()['task_id'])['status'] == 'completed'
    assert index_db.query_hash_replicas(md5_hex, algorithm='md5')['location_count'] == 1

    mv = client.post('/api/v1/transfer', json={
        'snapshot_filename': snap, 'target_path': str(tmp_path / 'md5_target'), 'mode': 'move',
    })
    assert mv.status_code == 200
    st = _wait_for_backup(client, mv.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert st['removed_source_files'] == 1

    rep = index_db.query_hash_replicas(md5_hex, algorithm='md5')
    assert rep['snapshot_copies'] == []
    assert rep['location_count'] == 0


def test_batched_move_does_not_publish_metadata_for_replaced_destination(
        client, tmp_path, monkeypatch):
    """A destination replaced before the batch flush gets no replica metadata."""
    import fshub.api.backup as backup_module

    src_dir = tmp_path / 'prepublish_src'
    src_dir.mkdir()
    (src_dir / 'a.bin').write_bytes(b'A' * 32)
    (src_dir / 'b.bin').write_bytes(b'B' * 32)
    _usb, media_id = _register_usb(client, tmp_path, 'PrePublishUSB')
    monkeypatch.setattr(backup_module, 'METADATA_BATCH_SECONDS', 3600)

    real_flush = backup_module._TransferBatch.flush

    def clobber_then_flush(self):
        for it in self._pending:
            if it['dest_full_path'].endswith('a.bin'):
                with open(it['dest_full_path'] + '.other', 'wb') as f:
                    f.write(b'someone else wrote this')
                os.replace(it['dest_full_path'] + '.other', it['dest_full_path'])
        return real_flush(self)

    monkeypatch.setattr(backup_module._TransferBatch, 'flush', clobber_then_flush)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['failed_files'] == 1
    assert st['removed_source_files'] == 1
    assert (src_dir / 'a.bin').read_bytes() == b'A' * 32
    assert not (src_dir / 'b.bin').exists()
    assert index_db.query_hash_replicas(hashlib.sha256(b'A' * 32).hexdigest())['location_count'] == 0
    assert index_db.query_hash_replicas(hashlib.sha256(b'B' * 32).hexdigest())['location_count'] == 1


def test_move_fsyncs_parents_of_new_destination_directories(client, tmp_path, monkeypatch):
    """Every directory created for a move is linked durably into its parent."""
    import fshub.api.backup as backup_module

    src = tmp_path / 'durable.bin'
    src.write_bytes(b'durable')
    usb, media_id = _register_usb(client, tmp_path, 'DurableUSB')

    synced = set()
    monkeypatch.setattr(backup_module, '_fsync_dir',
                        lambda d: synced.add(os.path.normcase(os.path.abspath(d))))

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src)], 'target_media_id': media_id,
        'target_subpath': 'deep/er', 'mode': 'move',
    })
    assert resp.status_code == 200
    assert _wait_for_backup(client, resp.get_json()['task_id'])['status'] == 'completed'

    created_dirs = [os.path.join(root, d) for root, dirs, _files in os.walk(usb) for d in dirs]
    assert created_dirs
    for d in created_dirs:
        assert os.path.normcase(os.path.abspath(os.path.dirname(d))) in synced, d


# --- Legacy media: hash namespace by path format, binding keeps the id -------

def _write_legacy_media(config, media_id, name):
    """A name-only medium as registered by versions before portable media."""
    path = os.path.join(config.devices_dir, 'media_oldhost.jl')
    with open(path, 'a', encoding='utf-8') as f:
        f.write(json.dumps({'media_id': media_id, 'name': name, 'media_type': 'External HDD'}) + '\n')


def test_legacy_media_snapshot_keeps_its_hashes(config):
    """Pre-portable media snapshots (host paths) keep joining their device-keyed hashes."""
    import gzip

    dev = 'dev_host_a'
    root = {
        'p': '/mnt/usb', 'device_id': dev, 'device_name': 'A',
        'media_id': 'legacy_media_1', 'media_name': 'USB', 'os_name': 'Linux',
        'start_scan_time': 1000, 'finish_scan_time': 1001,
        'f': ['a.bin'], 's': [5], 't': [[900, 900, 900]], 'd': [],
    }
    fn = 'snapshot_1000_1_abcd.jsonl.gz'
    with gzip.open(os.path.join(config.snapshot_dir, fn), 'wt') as f:
        f.write(json.dumps(root) + '\n')
    index_db.append_hash_records(dev, [{
        'full_path': '/mnt/usb/a.bin', 'size': 5, 'mtime': 900,
        'algorithm': 'sha256', 'full_hash': 'h1',
    }])
    index_db.index_snapshot_records(fn, [root])

    meta = index_db.get_snapshot_meta(fn)
    assert meta['owner_key'] == 'media:legacy_media_1'
    assert meta['hash_owner'] == dev
    coverage = {c['filename']: c for c in index_db.get_hash_coverage_stats()}
    assert coverage[fn]['hashed_files'] == 1


def test_unbound_media_scan_keeps_host_paths_and_is_hashable(client, config, tmp_path):
    """Scanning a name-only (legacy) medium must not produce an unhashable portable snapshot."""
    _write_legacy_media(config, 'media_legacy_unbound', 'OldDisk')
    disk = tmp_path / 'old_disk'
    disk.mkdir()
    (disk / 'photo.jpg').write_bytes(b'jpeg bytes')

    snap = run_scan_to_snapshot(str(disk), media_id='media_legacy_unbound')['result_file']
    meta = index_db.get_snapshot_meta(snap)
    assert meta['os_name'] != 'Portable'
    assert meta['owner_key'] == 'media:media_legacy_unbound'
    files = get_filtered_files(snap, [], [])
    assert files[0]['full_path'] == os.path.join(str(disk), 'photo.jpg')

    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap})
    assert h.status_code == 202
    st = _wait_for_hash(client, h.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert st['result']['files_newly_hashed'] == 1


def test_bind_legacy_media_keeps_id_and_supersedes_legacy_snapshot(client, config, tmp_path):
    """Binding a disk to its legacy entry keeps the id, so old and new scans are one location."""
    _write_legacy_media(config, 'media_legacy_bind', 'OldDisk')
    disk = tmp_path / 'bind_disk'
    disk.mkdir()
    payload = b'legacy archive payload'
    (disk / 'archive.bin').write_bytes(payload)
    file_hash = hashlib.sha256(payload).hexdigest()

    legacy_snap = run_scan_to_snapshot(str(disk), media_id='media_legacy_bind')['result_file']
    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': legacy_snap})
    assert _wait_for_hash(client, h.get_json()['task_id'])['status'] == 'completed'
    assert index_db.query_hash_replicas(file_hash)['location_count'] == 1

    reg = client.post('/api/v1/media/register', json={
        'name': 'OldDisk', 'mount_path': str(disk), 'media_id': 'media_legacy_bind',
        'write_marker': True,
    })
    assert reg.status_code == 200, reg.get_json()
    assert reg.get_json()['media']['media_id'] == 'media_legacy_bind'
    assert media_mod.has_portable_binding(media_mod.get_media_by_id('media_legacy_bind'))

    portable_snap = run_scan_to_snapshot(str(disk), media_id='media_legacy_bind')['result_file']
    assert index_db.get_snapshot_meta(portable_snap)['os_name'] == 'Portable'
    assert index_db.get_snapshot_meta(legacy_snap)['is_active'] == 0
    h2 = client.post('/api/v1/hash/calculate', json={'snapshot_filename': portable_snap})
    assert _wait_for_hash(client, h2.get_json()['task_id'])['status'] == 'completed'

    rep = index_db.query_hash_replicas(file_hash)
    assert rep['location_count'] == 1
    assert [c['snapshot'] for c in rep['snapshot_copies']] == [portable_snap]


def test_register_rejects_binding_a_volume_registered_under_another_id(client, config, tmp_path):
    _write_legacy_media(config, 'media_legacy_conflict', 'OldDisk')
    disk = tmp_path / 'conflict_disk'
    disk.mkdir()
    first = client.post('/api/v1/media/register', json={
        'name': 'NewDisk', 'mount_path': str(disk), 'write_marker': True,
    })
    assert first.status_code == 200

    second = client.post('/api/v1/media/register', json={
        'name': 'OldDisk', 'mount_path': str(disk), 'media_id': 'media_legacy_conflict',
        'write_marker': True,
    })
    assert second.status_code == 400
    assert 'already registered' in second.get_json()['error']


def test_metadata_only_update_preserves_marker_binding(client, tmp_path):
    usb, media_id = _register_usb(client, tmp_path, 'RenameUSB')
    resp = client.post('/api/v1/media/register', json={'name': 'Renamed', 'media_id': media_id})
    assert resp.status_code == 200
    record = media_mod.get_media_by_id(media_id)
    assert record['name'] == 'Renamed'
    assert record['has_marker'] is True
    assert media_mod.has_portable_binding(record)


# --- Ledger overlay: identity- and lineage-based, never clock-based ----------

def _ledger_add(owner_key, path, file_hash, **extra):
    ev = {
        'action': 'add', 'owner_key': owner_key, 'owner_type': 'media',
        'owner_id': owner_key.split(':', 1)[-1], 'owner_name': 'X',
        'path': path, 'size': 5, 'mtime': 1700000000,
        'file_hash': file_hash, 'algorithm': 'sha256', 'base_snapshot': '',
    }
    ev.update(extra)
    return ev


def test_ledger_addition_is_superseded_by_newer_snapshot_despite_clock_skew(client, tmp_path):
    """A future-dated addition (fast clock on another host) must not outlive a newer scan."""
    usb, media_id = _register_usb(client, tmp_path, 'SkewUSB')
    owner = f'media:{media_id}'
    ghost = 'c' * 64
    index_db.append_ledger_events(owner, [
        _ledger_add(owner, '/ghost.bin', ghost, timestamp=int(time.time()) + 3600),
    ])
    assert index_db.query_hash_replicas(ghost)['location_count'] == 1

    run_scan_to_snapshot(str(usb), media_id=media_id)  # the file is not on the medium
    assert index_db.query_hash_replicas(ghost)['location_count'] == 0


def test_removal_matches_snapshot_rows_regardless_of_timestamps(client, tmp_path):
    """A removal recorded with an 'older' clock still removes the matching snapshot row."""
    src = tmp_path / 'identity_src'
    src.mkdir()
    payload = b'identity matched'
    (src / 'i.bin').write_bytes(payload)
    file_hash = hashlib.sha256(payload).hexdigest()

    snap = run_scan_to_snapshot(str(src))['result_file']
    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap})
    assert _wait_for_hash(client, h.get_json()['task_id'])['status'] == 'completed'
    assert index_db.query_hash_replicas(file_hash)['location_count'] == 1

    meta = index_db.get_snapshot_meta(snap)
    row = get_filtered_files(snap, [], [])[0]
    index_db.append_ledger_events(meta['owner_key'], [{
        'timestamp': 1,  # far older than the scan: must not matter
        'action': 'remove', 'owner_key': meta['owner_key'], 'owner_type': 'device',
        'owner_id': meta['device_id'], 'owner_name': '', 'path': row['full_path'],
        'size': row['size'], 'mtime': row['modified'], 'file_hash': file_hash,
        'algorithm': 'sha256',
    }])
    rep = index_db.query_hash_replicas(file_hash)
    assert rep['snapshot_copies'] == []
    assert rep['location_count'] == 0


def test_contradicting_additions_are_ordered_only_within_one_writer(config):
    owner = 'media:writer_test'
    h1, h2, h3, h4 = ('1' * 64), ('2' * 64), ('3' * 64), ('4' * 64)
    index_db.append_ledger_events(owner, [
        # Same writer: its sequence decides, the later write wins.
        _ledger_add(owner, '/same.bin', h1, writer='hostA', seq=1),
        _ledger_add(owner, '/same.bin', h2, writer='hostA', seq=2),
        # Different writers: cannot be ordered without clocks -> nothing counts.
        _ledger_add(owner, '/split.bin', h3, writer='hostA', seq=3),
        _ledger_add(owner, '/split.bin', h4, writer='hostB', seq=1),
    ])
    counts = {h: index_db.query_hash_replicas(h)['location_count'] for h in (h1, h2, h3, h4)}
    assert counts == {h1: 0, h2: 1, h3: 0, h4: 0}


def test_folder_backup_removal_matches_the_destination_owner(config):
    """A backup made from another host's snapshot is retired by removals on the target's owner."""
    from fshub.utils import get_machine_id

    local = get_machine_id()
    dest = '/data/backups/x.bin'
    file_hash = 'd' * 64
    log_path = os.path.join(config.backup_log_dir, 'target_run1_1.jl')
    with open(log_path, 'w', encoding='utf-8') as f:
        f.write(json.dumps({
            'backup_type': 'folder', 'run_id': 'run1', 'timestamp': 1000,
            'source_device_id': 'other-host', 'target_owner_key': local,
            'target_path': '/data/backups', 'backup_target_name': 'target',
        }) + '\n')
        f.write(json.dumps({
            'timestamp': 1000, 'src_path': '/models/x.bin', 'dest_path': dest,
            'filesize': 5, 'action': 'backup', 'result': 'success',
            'file_hash': file_hash, 'algorithm': 'sha256',
        }) + '\n')
    assert index_db.query_hash_replicas(file_hash)['location_count'] == 1

    index_db.append_ledger_events(local, [{
        'action': 'remove', 'owner_key': local, 'owner_type': 'device', 'owner_id': local,
        'path': dest, 'size': 5, 'mtime': 0, 'file_hash': file_hash, 'algorithm': 'sha256',
    }])
    rep = index_db.query_hash_replicas(file_hash)
    assert rep['backup_copies'] == []
    assert rep['location_count'] == 0


def test_move_records_removal_before_unlink(client, tmp_path, monkeypatch):
    """If unlinking fails after the removal was recorded, replicas are under-counted, never over."""
    import fshub.api.backup as backup_module

    src = tmp_path / 'unlink_src'
    src.mkdir()
    payload = b'stubborn file'
    (src / 's.bin').write_bytes(payload)
    file_hash = hashlib.sha256(payload).hexdigest()
    snap = run_scan_to_snapshot(str(src))['result_file']
    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap})
    assert _wait_for_hash(client, h.get_json()['task_id'])['status'] == 'completed'

    real_unlink = os.unlink
    victim = os.path.normcase(str(src / 's.bin'))

    def failing_unlink(path, *args, **kwargs):
        if os.path.normcase(str(path)) == victim:
            raise PermissionError('simulated: file is locked')
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(backup_module.os, 'unlink', failing_unlink)
    mv = client.post('/api/v1/transfer', json={
        'snapshot_filename': snap, 'target_path': str(tmp_path / 'unlink_target'), 'mode': 'move',
    })
    assert mv.status_code == 200
    st = _wait_for_backup(client, mv.get_json()['task_id'])
    assert st['status'] == 'completed_with_errors'
    assert st['removed_source_files'] == 0
    assert (src / 's.bin').exists()

    rep = index_db.query_hash_replicas(file_hash)
    assert rep['snapshot_copies'] == []      # recorded as removed: under-count
    assert rep['location_count'] == 1        # only the destination copy


def test_move_makes_ledger_and_log_durable_before_unlinking(client, tmp_path, monkeypatch):
    """Records of where moved content now lives are fsynced before any source is deleted."""
    import fshub.api.backup as backup_module

    src_dir = tmp_path / 'durable_meta_src'
    src_dir.mkdir()
    (src_dir / 'd1.bin').write_bytes(b'one')
    (src_dir / 'd2.bin').write_bytes(b'two')
    _usb, media_id = _register_usb(client, tmp_path, 'DurableMetaUSB')

    trace = []
    real_append = index_db.append_ledger_events
    real_sync = backup_module.BackupLog.sync
    real_unlink = os.unlink
    sources = {os.path.normcase(str(src_dir / n)) for n in ('d1.bin', 'd2.bin')}

    def spy_append(owner_key, events, durable=False):
        trace.append(('ledger', events[0]['action'], durable))
        return real_append(owner_key, events, durable=durable)

    def spy_sync(self):
        trace.append(('log-sync',))
        return real_sync(self)

    def spy_unlink(path, *args, **kwargs):
        if os.path.normcase(str(path)) in sources:
            trace.append(('unlink',))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(index_db, 'append_ledger_events', spy_append)
    monkeypatch.setattr(backup_module.BackupLog, 'sync', spy_sync)
    monkeypatch.setattr(backup_module.os, 'unlink', spy_unlink)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert st['removed_source_files'] == 2

    first_unlink = trace.index(('unlink',))
    before = trace[:first_unlink]
    assert ('ledger', 'add', True) in before
    assert ('log-sync',) in before
    assert ('ledger', 'remove', True) in before


def test_media_write_invalidates_unbound_backup_record_at_same_path(client, tmp_path):
    """A disk first used as a plain target path, then registered, must not keep stale records."""
    src = tmp_path / 'reg_later_src'
    src.mkdir()
    f = src / 'doc.bin'
    v1, v2 = b'first version', b'second, different version'
    h1, h2 = hashlib.sha256(v1).hexdigest(), hashlib.sha256(v2).hexdigest()
    disk = tmp_path / 'reg_later_disk'
    disk.mkdir()

    f.write_bytes(v1)
    r1 = client.post('/api/v1/transfer', json={
        'paths': [str(f)], 'target_path': str(disk / 'sub'), 'mode': 'copy',
    })
    assert _wait_for_backup(client, r1.get_json()['task_id'])['status'] == 'completed'
    assert index_db.query_hash_replicas(h1)['location_count'] == 1

    media_id = client.post('/api/v1/media/register', json={
        'name': 'RegLater', 'mount_path': str(disk), 'write_marker': True,
    }).get_json()['media']['media_id']
    f.write_bytes(v2)
    r2 = client.post('/api/v1/transfer', json={
        'paths': [str(f)], 'target_media_id': media_id, 'target_subpath': 'sub', 'mode': 'copy',
    })
    assert _wait_for_backup(client, r2.get_json()['task_id'])['status'] == 'completed'

    assert index_db.query_hash_replicas(h1)['location_count'] == 0
    assert index_db.query_hash_replicas(h2)['location_count'] == 1


def test_host_scans_only_skip_registered_portable_media(client, tmp_path, monkeypatch):
    """Unregistered 'removable' volumes are ordinary host storage, and with no bound media
    registered the (slow) volume detection is not run at all."""
    calls = []
    fake_volume = {
        'mount_path': str(tmp_path / 'unregistered_usb'), 'is_removable': True,
        'is_system_root': False, 'marker': None, 'volume_fingerprint': '',
    }

    def fake_detect():
        calls.append(1)
        return [dict(fake_volume)]

    monkeypatch.setattr(media_mod, 'detect_mounted_volumes', fake_detect)
    assert media_mod.get_portable_mount_paths() == []
    assert calls == []

    usb, _media_id = _register_usb(client, tmp_path, 'SkipMeUSB')
    calls.clear()
    assert media_mod.get_portable_mount_paths() == [os.path.realpath(str(usb))]
    assert calls  # detection runs once bound media exist


@pytest.mark.skipif(os.name != 'nt', reason='directory junctions are Windows-only')
def test_explicit_folder_move_does_not_follow_junctions(client, tmp_path):
    """A junction inside a moved folder must not drag in (and delete) files outside it."""
    import _winapi

    outside = tmp_path / 'outside_tree'
    outside.mkdir()
    (outside / 'keep.bin').write_bytes(b'not selected')
    src = tmp_path / 'junction_src'
    src.mkdir()
    (src / 'mine.bin').write_bytes(b'selected')
    _winapi.CreateJunction(str(outside), str(src / 'link'))

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src)], 'target_path': str(tmp_path / 'junction_target'), 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'completed'
    assert st['removed_source_files'] == 1
    assert (outside / 'keep.bin').read_bytes() == b'not selected'
    assert not (src / 'mine.bin').exists()


def test_plain_target_path_inside_registered_media_is_bound_to_it(client, tmp_path):
    """Copying to A by its mount path, then moving A's copy to B, leaves one location."""
    src = tmp_path / 'bind_target_src'
    src.mkdir()
    payload = b'bound by path'
    (src / 'b.bin').write_bytes(payload)
    file_hash = hashlib.sha256(payload).hexdigest()
    usb_a, id_a = _register_usb(client, tmp_path, 'PathBoundA')
    _usb_b, id_b = _register_usb(client, tmp_path, 'PathBoundB')

    dry = client.post('/api/v1/transfer', json={
        'paths': [str(src / 'b.bin')], 'target_path': str(usb_a / 'sub'), 'dry_run': True,
    })
    assert dry.get_json()['target_media_id'] == id_a
    cp = client.post('/api/v1/transfer', json={
        'paths': [str(src / 'b.bin')], 'target_path': str(usb_a / 'sub'), 'mode': 'copy',
    })
    assert _wait_for_backup(client, cp.get_json()['task_id'])['status'] == 'completed'

    snap_a = run_scan_to_snapshot(str(usb_a), media_id=id_a)['result_file']
    mv = client.post('/api/v1/transfer', json={
        'snapshot_filename': snap_a, 'target_media_id': id_b, 'mode': 'move',
    })
    assert _wait_for_backup(client, mv.get_json()['task_id'])['status'] == 'completed'

    rep = index_db.query_hash_replicas(file_hash)
    assert rep['backup_copies'] == []
    assert rep['location_count'] == 1
    assert rep['ledger_copies'][0]['media_id'] == id_b


def test_case_variant_sources_are_rejected_as_duplicate_destinations(client, tmp_path):
    """A.bin and a.bin are one file on FAT/exFAT targets, even from a case-sensitive source."""
    usb_a, _ = _register_usb(client, tmp_path, 'CaseA')
    usb_b, _ = _register_usb(client, tmp_path, 'CaseB')
    (usb_a / 'Report.bin').write_bytes(b'upper')
    (usb_b / 'report.bin').write_bytes(b'lower')

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(usb_a / 'Report.bin'), str(usb_b / 'report.bin')],
        'target_path': str(tmp_path / 'case_target'), 'mode': 'move',
    })
    assert resp.status_code == 400
    assert 'Duplicate destination' in resp.get_json()['error']


def test_destination_replaced_during_removal_recording_is_retracted(client, tmp_path, monkeypatch):
    """The last check before unlinking also retracts our addition for a replaced destination."""
    import fshub.api.backup as backup_module

    src_dir = tmp_path / 'late_clobber_src'
    src_dir.mkdir()
    (src_dir / 'a.bin').write_bytes(b'a' * 40)
    _usb, media_id = _register_usb(client, tmp_path, 'LateClobberUSB')
    monkeypatch.setattr(backup_module, 'METADATA_BATCH_SECONDS', 3600)

    real_append = index_db.append_ledger_events
    dests = []

    def spy(owner_key, events, durable=False):
        if events[0]['action'] == 'add':
            dests.append(events[0]['path'])
        result = real_append(owner_key, events, durable=durable)
        if events[0]['action'] == 'remove' and events[0]['path'].endswith('a.bin') and dests:
            dest = os.path.join(str(_usb), *dests[0].strip('/').split('/'))
            with open(dest + '.x', 'wb') as f:
                f.write(b'replaced late')
            os.replace(dest + '.x', dest)
        return result

    monkeypatch.setattr(index_db, 'append_ledger_events', spy)
    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src_dir)], 'target_media_id': media_id, 'mode': 'move',
    })
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['failed_files'] == 1
    assert (src_dir / 'a.bin').exists()
    assert index_db.query_hash_replicas(hashlib.sha256(b'a' * 40).hexdigest())['location_count'] == 0


def test_restored_file_stays_in_retirement_analysis(client, tmp_path):
    """A file moved away and restored with identical content is still analysed (and backed up)."""
    import shutil

    src = tmp_path / 'restore_src'
    src.mkdir()
    (src / 'r.bin').write_bytes(b'restore me')
    _usb, media_id = _register_usb(client, tmp_path, 'RestoreUSB')
    snap = run_scan_to_snapshot(str(src))['result_file']
    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap})
    assert _wait_for_hash(client, h.get_json()['task_id'])['status'] == 'completed'

    mv = client.post('/api/v1/transfer', json={
        'snapshot_filename': snap, 'target_media_id': media_id, 'mode': 'move',
    })
    assert _wait_for_backup(client, mv.get_json()['task_id'])['status'] == 'completed'
    moved = next(_usb.rglob('r.bin'))
    shutil.copy2(moved, src / 'r.bin')  # restore identical bytes and mtime

    snap2 = run_scan_to_snapshot(str(src))['result_file']
    h2 = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap2})
    assert _wait_for_hash(client, h2.get_json()['task_id'])['status'] == 'completed'
    audit = index_db.analyze_retirement(snap2)
    assert audit['summary']['total_files'] == 1


def test_media_claimed_by_two_mounted_volumes_is_not_resolved(client, tmp_path, monkeypatch):
    """Original + clone mounted together: refuse to pick one for scans and transfers."""
    usb, media_id = _register_usb(client, tmp_path, 'CloneUSB')
    clone = tmp_path / 'clone_usb'
    clone.mkdir()
    marker = media_mod.read_media_marker(str(usb))

    def fake_detect():
        return [
            {'mount_path': str(usb), 'marker': marker, 'volume_fingerprint': ''},
            {'mount_path': str(clone), 'marker': marker, 'volume_fingerprint': ''},
        ]

    monkeypatch.setattr(media_mod, 'detect_mounted_volumes', fake_detect)
    assert media_mod.resolve_media_mount_path(media_id) is None
    registered, detected = media_mod.get_online_media_status()
    item = next(m for m in registered if m['media_id'] == media_id)
    assert item['online'] is False
    assert 'Several mounted volumes' in item['warning']
    assert all('Several mounted volumes' in v['warning'] for v in detected)


def test_explicit_paths_reject_snapshot_only_options(client, tmp_path):
    """Filters / skip_existing_replicas cannot apply to explicit paths: fail instead of ignoring them."""
    src = tmp_path / 'explicit_filter_src'
    src.mkdir()
    (src / 'x.bin').write_bytes(b'x')
    for extra in ({'filter_out': ['Media']}, {'skip_existing_replicas': True}):
        resp = client.post('/api/v1/transfer', json={
            'paths': [str(src)], 'target_path': str(tmp_path / 'explicit_filter_target'),
            'mode': 'move', **extra,
        })
        assert resp.status_code == 400
        assert 'snapshot sources only' in resp.get_json()['error']
    assert (src / 'x.bin').exists()


def test_transfer_stops_when_target_medium_is_unmounted(client, tmp_path, monkeypatch):
    """Once the medium's device changes, nothing more is written and no source is deleted."""
    import fshub.api.backup as backup_module

    src = tmp_path / 'unmount_src'
    src.mkdir()
    (src / 'u.bin').write_bytes(b'unmounted')
    usb, media_id = _register_usb(client, tmp_path, 'UnmountUSB')

    real_device_of = backup_module._device_of
    calls = []

    def device_changes_after_prepare(path):
        calls.append(path)
        dev = real_device_of(path)
        return dev if len(calls) == 1 else dev + 1  # "another filesystem" from now on

    monkeypatch.setattr(backup_module, '_device_of', device_changes_after_prepare)
    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src)], 'target_media_id': media_id, 'mode': 'move',
    })
    assert resp.status_code == 200
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['status'] == 'error'
    assert 'no longer mounted' in st['error']
    assert (src / 'u.bin').exists()
    assert not list(usb.rglob('u.bin'))


def test_files_written_off_the_medium_are_not_published_or_moved(client, tmp_path, monkeypatch):
    """A destination that is not on the medium's device keeps its source and gets no metadata."""
    import fshub.api.backup as backup_module

    src = tmp_path / 'offdev_src'
    src.mkdir()
    payload = b'landed on the wrong device'
    (src / 'o.bin').write_bytes(payload)
    _usb, media_id = _register_usb(client, tmp_path, 'OffDeviceUSB')
    # The mount always reports a device the written files are not on.
    monkeypatch.setattr(backup_module, '_device_of', lambda path: -12345)

    resp = client.post('/api/v1/transfer', json={
        'paths': [str(src)], 'target_media_id': media_id, 'mode': 'move',
    })
    st = _wait_for_backup(client, resp.get_json()['task_id'])
    assert st['failed_files'] == 1
    assert st['removed_source_files'] == 0
    assert (src / 'o.bin').exists()
    assert index_db.query_hash_replicas(hashlib.sha256(payload).hexdigest())['location_count'] == 0


def test_writer_sequence_survives_restart_and_backward_clock(config, monkeypatch):
    """A later overwrite by the same writer wins even if the clock went back across a restart."""
    owner = 'media:seq_restart'
    old_hash, new_hash = '5' * 64, '6' * 64
    # Recorded by a (fast-clock) earlier run: above today's time_ns, within SQLite's int64.
    index_db.append_ledger_events(owner, [_ledger_add(owner, '/f.bin', old_hash, seq=4 * 10 ** 18)])

    monkeypatch.setattr(index_db, '_ledger_seq_last', {})  # process restart
    monkeypatch.setattr(index_db.time, 'time_ns', lambda: 1)  # clock corrected backwards
    index_db.append_ledger_events(owner, [_ledger_add(owner, '/f.bin', new_hash)])

    assert index_db.query_hash_replicas(new_hash)['location_count'] == 1
    assert index_db.query_hash_replicas(old_hash)['location_count'] == 0


def test_host_scans_skip_both_mounts_of_an_ambiguous_medium(client, tmp_path, monkeypatch):
    """Original + clone both stay out of host scans although the medium is unresolved."""
    usb, _media_id = _register_usb(client, tmp_path, 'AmbiguousSkipUSB')
    clone = tmp_path / 'ambiguous_clone'
    clone.mkdir()
    marker = media_mod.read_media_marker(str(usb))
    monkeypatch.setattr(media_mod, 'detect_mounted_volumes', lambda: [
        {'mount_path': str(usb), 'marker': marker, 'volume_fingerprint': ''},
        {'mount_path': str(clone), 'marker': marker, 'volume_fingerprint': ''},
    ])
    assert media_mod.get_portable_mount_paths() == sorted(
        [os.path.realpath(str(usb)), os.path.realpath(str(clone))]
    )


@pytest.mark.skipif(os.name != 'nt', reason='drive-qualified components only switch drives on Windows')
def test_portable_paths_cannot_switch_drives(tmp_path):
    with pytest.raises(ValueError):
        media_mod.from_media_relative_path(str(tmp_path), '/C:/Windows/win.ini')
    assert media_mod.from_media_relative_path(str(tmp_path), '/a/b.bin') == os.path.join(
        os.path.realpath(str(tmp_path)), 'a', 'b.bin')
