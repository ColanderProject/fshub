"""Tests for the new SQLite-indexed, live-BFS, analytics, hashing, and retirement features."""

import os
import threading
import time

from conftest import wait_for_hash_task, wait_for_task, write_snapshot

from fshub import index_db
from fshub.api import scans as scans_module
from fshub.scanning import run_scan_to_snapshot


def _make_tree(base, files_spec):
    """Create files given a dict of relative_path -> bytes."""
    base.mkdir(parents=True, exist_ok=True)
    for rel, content in files_spec.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    return base


def test_live_bfs_scan_can_be_browsed_and_stopped(client, tmp_path, monkeypatch):
    """A running BFS scan exposes live:<scan_id> in Explorer and honours Stop."""
    root = _make_tree(tmp_path / 'live_root', {
        'top.txt': b'a' * 100,
        'dir_a/sub1.txt': b'b' * 200,
        'dir_b/deep/sub2.txt': b'c' * 300,
    })

    entered_deep = threading.Event()
    release_deep = threading.Event()
    real_scandir = os.scandir

    def slowed_scandir(path):
        if os.path.basename(str(path)) == 'dir_b':
            entered_deep.set()
            release_deep.wait(timeout=3.0)
        return real_scandir(path)

    monkeypatch.setattr('fshub.scanning.os.scandir', slowed_scandir)

    resp = client.post('/api/v1/scan', json={'path': str(root)})
    assert resp.status_code == 200
    payload = resp.get_json()
    scan_id = payload['scan_id']
    live_name = payload['live_snapshot']
    assert live_name == f'live:{scan_id}'

    assert entered_deep.wait(timeout=2.0)

    # /api/v1/snapshots lists the running live scan at the top
    snaps = client.get('/api/v1/snapshots').get_json()['snapshots']
    live_snap = next(s for s in snaps if s['filename'] == live_name)
    assert live_snap['scanning'] is True
    assert live_snap['loaded'] is True

    # /api/v1/getPath serves the live BFS root immediately while scan is running
    root_view = client.get('/api/v1/getPath', query_string={
        'snapshot': live_name, 'index': 0,
    }).get_json()
    assert root_view['scanning'] is True
    assert root_view['scan_progress']['scan_id'] == scan_id
    assert [f['name'] for f in root_view['files']] == ['top.txt']
    dir_names = sorted(d['name'] for d in root_view['dirs'])
    assert dir_names == ['dir_a', 'dir_b']
    # dir_a already scanned (BFS before dir_b), so its size rolled up to root
    assert root_view['S'] >= 300

    # Stop the scan gracefully
    stop_resp = client.post(f'/api/v1/scan/{scan_id}/stop')
    assert stop_resp.status_code == 200
    assert stop_resp.get_json()['success'] is True
    release_deep.set()

    for _ in range(100):
        status = client.get(f'/api/v1/scan/{scan_id}').get_json()
        if status['status'] != 'running':
            break
        time.sleep(0.02)
    assert status['status'] == 'cancelled'
    assert status['result_file'] is None


def test_largest_files_dirs_diff_and_cleanup_script(client, config, tmp_path):
    """Analytics endpoints cover largest files, stale dirs, snapshot diff, and safe scripts."""
    tree = _make_tree(tmp_path / 'disk', {
        'big.bin': b'x' * 5000,
        'old_dir/archive.zip': b'y' * 3000,
        'small.txt': b'z' * 50,
    })
    # Make old_dir/archive.zip genuinely stale
    old_ts = 1600000000
    os.utime(tree / 'old_dir' / 'archive.zip', (old_ts, old_ts))

    snap1 = run_scan_to_snapshot(str(tree))['result_file']

    # Grow tree and take second snapshot
    (tree / 'new_dir').mkdir()
    (tree / 'new_dir' / 'huge.dat').write_bytes(b'w' * 8000)
    (tree / 'small.txt').unlink()
    snap2 = run_scan_to_snapshot(str(tree))['result_file']

    # Largest files
    lf = client.get('/api/v1/analytics/largest_files', query_string={
        'snapshot': snap2, 'min_size': 1000, 'limit': 10,
    }).get_json()
    assert [i['name'] for i in lf['items']] == ['huge.dat', 'big.bin', 'archive.zip']

    # Extension filter
    lf_zip = client.get('/api/v1/analytics/largest_files', query_string={
        'snapshot': snap2, 'ext': 'zip',
    }).get_json()
    assert [i['name'] for i in lf_zip['items']] == ['archive.zip']

    # Stale dirs filter
    stale = client.get('/api/v1/analytics/largest_dirs', query_string={
        'snapshot': snap2, 'stale_before': 1650000000,
    }).get_json()
    assert [d['name'] for d in stale['items']] == ['old_dir']

    # Snapshot diff
    diff = client.get('/api/v1/analytics/diff', query_string={
        'base': snap1, 'target': snap2,
    }).get_json()
    assert diff['net_delta'] == 8000 - 50
    assert any(c['path'].endswith('new_dir') and c['delta_size'] == 8000 for c in diff['grown'])

    # Safe cleanup script generation (does not delete anything)
    ps = client.post('/api/v1/cleanup/script', json={
        'paths': [str(tree / 'big.bin')], 'shell': 'powershell',
    }).get_json()
    assert '-WhatIf' in ps['script']
    assert (tree / 'big.bin').exists()

    sh = client.post('/api/v1/cleanup/script', json={
        'paths': [str(tree / 'big.bin')], 'shell': 'bash',
    }).get_json()
    assert 'echo rm -rf' in sh['script']


def test_unsigned_64bit_ntfs_inode_indexes_cleanly(client, config):
    """Windows NTFS st_ino values can exceed signed 64-bit SQLite INTEGER."""
    huge_ino = (1 << 63) + 123456789
    name = 'snapshot_1700000099_1_hugeino.jsonl.gz'
    write_snapshot(config, name, [{
        'p': 'C:\\',
        'f': ['a.bin', 'b.bin'],
        's': [4096, 4096],
        't': [[1700000000, 1700000000, 1700000000]] * 2,
        'c': [None, None],
        'i': [huge_ino, huge_ino],
        'l': [2, 2],
        'd': [],
        'T': [],
        'os_name': 'Windows',
        'device_id': 'dev-win',
        'device_name': 'WinBox',
    }])

    resp = client.post('/api/v1/load_snapshot', json={'filename': name})
    assert resp.status_code == 200
    info = resp.get_json()['snapshot_info']
    assert info['local_size'] == 8192
    assert info['unique_local_size'] == 4096


def test_hardlink_dedup_in_snapshot_totals(client, tmp_path):
    """Two hardlinks to the same file only count once in unique_local_size."""
    tree = tmp_path / 'hl'
    tree.mkdir()
    src = tree / 'orig.bin'
    src.write_bytes(b'1' * 4096)
    link = tree / 'link.bin'
    try:
        os.link(src, link)
    except OSError:
        return  # Hardlinks unsupported on this filesystem

    snap = run_scan_to_snapshot(str(tree))['result_file']
    info = client.get('/api/v1/getPath', query_string={'snapshot': snap, 'index': 0}).get_json()
    assert info['local_size'] == 8192
    assert info['unique_local_size'] == 4096


def test_device_scoped_group_rules_and_glob_inheritance(client, tmp_path):
    """Rules belong to the device so a new snapshot inherits them, including globs."""
    tree = _make_tree(tmp_path / 'proj', {
        'keep.txt': b'hello',
        'node_modules/pkg/index.js': b'js' * 100,
        'cache.tmp': b'tmp',
    })
    snap1 = run_scan_to_snapshot(str(tree))['result_file']

    # Add glob rules on snap1
    r1 = client.post(f'/api/v1/group/{snap1}/add_rule', json={
        'group_name': 'ignore', 'rule_type': 'glob', 'pattern': '**/node_modules',
    })
    r2 = client.post(f'/api/v1/group/{snap1}/add_rule', json={
        'group_name': 'ignore', 'rule_type': 'glob', 'pattern': '*.tmp',
    })
    assert r1.status_code == 200 and r2.status_code == 200

    # Take a brand-new snapshot on the same device — rules must inherit automatically
    (tree / 'keep2.txt').write_bytes(b'world')
    snap2 = run_scan_to_snapshot(str(tree))['result_file']

    groups = client.get(f'/api/v1/groups/{snap2}').get_json()['groups']
    assert groups[0]['name'] == 'ignore'
    assert groups[0]['glob_count'] == 2

    kept = index_db.filter_snapshot_files_indexed(snap2, [], ['ignore'])
    assert sorted(f['name'] for f in kept) == ['keep.txt', 'keep2.txt']

    # Delete group
    del_resp = client.post(f'/api/v1/group/{snap2}/delete', json={'group_name': 'ignore'})
    assert del_resp.status_code == 200
    assert client.get(f'/api/v1/groups/{snap2}').get_json()['groups'] == []


def test_persistent_incremental_hashing_and_cloud_skip(client, config, tmp_path):
    """Hashes persist across reloads, reuse cached (size, mtime), and skip cloud-only files."""
    tree = _make_tree(tmp_path / 'hash_tree', {
        'dup1.bin': b'same-content' * 20,
        'dup2.bin': b'same-content' * 20,
        'unique.bin': b'different-content',
    })
    snap = run_scan_to_snapshot(str(tree))['result_file']

    # Mark unique.bin as not_fully_local directly in SQLite to simulate OneDrive placeholder
    con = index_db._connect()
    try:
        con.execute("UPDATE files SET cloud_state = 'not_fully_local' WHERE name = 'unique.bin'")
        con.commit()
    finally:
        con.close()

    # First run: hashes dup1 & dup2, skips cloud-only unique.bin
    r1 = client.post('/api/v1/hash/calculate', json={
        'snapshot_filename': snap, 'skip_cloud': True,
    })
    assert r1.status_code == 202
    st1 = wait_for_hash_task(client, r1.get_json()['task_id'])
    assert st1['status'] == 'completed'
    assert st1['result']['files_newly_hashed'] == 2
    assert st1['result']['files_reused_from_cache'] == 0
    assert st1['result']['files_skipped_cloud'] == 1

    # Second run: reuses both from persistent cache (0 newly hashed!)
    r2 = client.post('/api/v1/hash/calculate', json={
        'snapshot_filename': snap, 'skip_cloud': True,
    })
    st2 = wait_for_hash_task(client, r2.get_json()['task_id'])
    assert st2['result']['files_newly_hashed'] == 0
    assert st2['result']['files_reused_from_cache'] == 2

    # Persisted duplicate query finds dup1 & dup2 without touching disk again
    dups = client.get('/api/v1/duplicates', query_string={
        'scope': 'snapshot', 'snapshot': snap, 'min_size': 1,
    }).get_json()
    assert len(dups['groups']) == 1
    assert dups['groups'][0]['count'] == 2


def test_cross_device_retirement_and_dedup_backup(client, config, tmp_path):
    """Retiring Device A skips files already on Device B, backs up unique ones, and records replicas."""
    dev_a_dir = _make_tree(tmp_path / 'devA', {
        'shared.txt': b'shared-across-devices',
        'only_on_a.txt': b'precious-unique-data',
    })
    dev_b_dir = _make_tree(tmp_path / 'devB', {
        'copy_of_shared.txt': b'shared-across-devices',
    })

    # Write synthetic snapshots for two distinct devices pointing to the real files
    def make_snap(filename, dev_id, dev_name, root_dir):
        entries = sorted(os.listdir(root_dir))
        sizes = [os.path.getsize(root_dir / n) for n in entries]
        times = [[int(os.stat(root_dir / n).st_ctime),
                  int(os.stat(root_dir / n).st_mtime),
                  int(os.stat(root_dir / n).st_atime)] for n in entries]
        records = [{
            'p': str(root_dir),
            'f': entries,
            's': sizes,
            't': times,
            'c': [None] * len(entries),
            'd': [],
            'T': [],
            'os_name': 'Windows' if os.name == 'nt' else 'Linux',
            'device_id': dev_id,
            'device_name': dev_name,
            'host_name': dev_name,
        }]
        write_snapshot(config, filename, records)
        assert client.post('/api/v1/load_snapshot', json={'filename': filename}).status_code == 200

    snap_a = 'snapshot_1700000010_1_deva.jsonl.gz'
    snap_b = 'snapshot_1700000020_1_devb.jsonl.gz'
    make_snap(snap_a, 'device-aaa', 'OldLaptop', dev_a_dir)
    make_snap(snap_b, 'device-bbb', 'HomeNAS', dev_b_dir)

    # Hash both snapshots so hashes are persisted
    for s in (snap_a, snap_b):
        resp = client.post('/api/v1/hash/calculate', json={'snapshot_filename': s})
        assert wait_for_hash_task(client, resp.get_json()['task_id'])['status'] == 'completed'

    # Audit retirement of OldLaptop
    audit = client.post('/api/v1/retire/analyze', json={
        'snapshot_filename': snap_a,
    }).get_json()
    assert audit['summary']['unique_files'] == 1
    assert audit['summary']['redundant_files'] == 1
    assert audit['summary']['unhashed_files'] == 0
    assert [f['name'] for f in audit['unique']] == ['only_on_a.txt']
    assert [f['name'] for f in audit['redundant']] == ['shared.txt']

    # Cross-device replica lookup for shared file
    shared_hash = audit['redundant'][0]['hash']
    replicas = client.get(f'/api/v1/replicas/{shared_hash}').get_json()
    assert replicas['location_count'] == 2

    # Deduplicated backup of OldLaptop: should only copy only_on_a.txt and skip shared.txt
    backup_target = tmp_path / 'archive_out'
    b_resp = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap_a,
        'target_path': str(backup_target),
        'backup_name': 'RetireOldLaptop',
        'backup_target_name': 'USB-Archive',
        'skip_existing_replicas': True,
    })
    assert b_resp.status_code == 200
    assert b_resp.get_json()['files_to_backup'] == 1
    assert b_resp.get_json()['skipped_duplicates'] == 1
    status = wait_for_task(client, b_resp.get_json()['task_id'])
    assert status['status'] == 'completed'
    assert status['completed_files'] == 1

    # Re-running retirement audit now sees 0 unique files because the backup copy is registered!
    audit_after = client.post('/api/v1/retire/analyze', json={
        'snapshot_filename': snap_a,
    }).get_json()
    assert audit_after['summary']['unique_files'] == 0
    assert audit_after['summary']['redundant_files'] == 2

    # Backup history lists the run
    history = client.get('/api/v1/backup/history').get_json()['backups']
    assert len(history) == 1
    assert history[0]['copied_files'] == 1
    assert history[0]['skipped_duplicates'] == 1


def test_cross_device_search_and_media_registration(client, config, tmp_path):
    """Media can be saved & listed, and search filters by ext/size/hash across active devices."""
    # Register storage media
    m_post = client.post('/api/v1/device/myhost/media', json={
        'media': [{'media_id': 'usb-1', 'name': 'SanDisk 2TB', 'media_type': 'USB', 'size': 2000}],
    })
    assert m_post.status_code == 200
    all_media = client.get('/api/v1/media').get_json()['media']
    assert len(all_media) == 1
    assert all_media[0]['name'] == 'SanDisk 2TB'

    tree = _make_tree(tmp_path / 'search_tree', {
        'report.pdf': b'p' * 2048,
        'notes.txt': b'n' * 100,
    })
    snap = run_scan_to_snapshot(str(tree), media_id='usb-1', media_name='SanDisk 2TB')['result_file']

    res = client.post('/api/v1/search', json={
        'ext': 'pdf', 'min_size': 1000, 'active_only': True,
    }).get_json()
    assert res['count'] == 1
    assert res['results'][0]['name'] == 'report.pdf'
    assert res['results'][0]['media_name'] == 'SanDisk 2TB'
