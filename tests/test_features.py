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
    from fshub.utils import get_machine_id
    local_dev_id = get_machine_id()
    make_snap(snap_a, local_dev_id, 'OldLaptop', dev_a_dir)
    make_snap(snap_b, 'device-bbb', 'HomeNAS', dev_b_dir)

    # Foreign-device snapshots must be rejected when hashing or backing up locally
    foreign_resp = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap_b})
    assert foreign_resp.status_code == 400
    assert 'another device' in foreign_resp.get_json()['error']
    foreign_bak = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap_b, 'target_path': str(tmp_path / 'foreign_out'),
    })
    assert foreign_bak.status_code == 400
    assert 'another device' in foreign_bak.get_json()['error']

    # Hash local device via API; simulate synced hash log from remote HomeNAS
    resp_a = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap_a})
    assert resp_a.status_code == 202
    res_a = wait_for_hash_task(client, resp_a.get_json()['task_id'])['result']
    shared_digest = next(r['hash'] for r in res_a['results'] if r['file_path'].endswith('shared.txt'))
    b_file = dev_b_dir / 'copy_of_shared.txt'
    b_stat = os.stat(b_file)
    index_db.append_hash_records('device-bbb', [{
        'full_path': str(b_file),
        'size': b_stat.st_size,
        'mtime': int(b_stat.st_mtime),
        'algorithm': 'sha256',
        'full_hash': shared_digest,
    }])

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


# --- PR #4 review regression tests ------------------------------------------


def test_folder_backup_rejects_same_file_destination(client, config, tmp_path):
    """Opening dest in 'wb' must not truncate a source file when dest == source."""
    from fshub.utils import snapshot_relative_path

    # Craft a source file inside target_path at the exact mirrored location.
    target = tmp_path / 'mirror'
    target.mkdir()
    src = target / 'self.txt'
    src.write_bytes(b'do-not-truncate-me')

    # Pick a target_path where snapshot_relative_path(src) resolves back to src
    # by placing src directly at target/<snapshot_relative_path>.
    snap_os = 'Windows' if os.name == 'nt' else 'Linux'
    rel = snapshot_relative_path(str(src), snap_os)
    mirror_dest = target.joinpath(*rel.split('/'))
    mirror_dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, mirror_dest)
    except OSError:
        return  # Hardlinks unavailable on this filesystem

    snap = run_scan_to_snapshot(str(src.parent))['result_file']
    client.post(f'/api/v1/group/{snap}/add_file',
                json={'path': str(src), 'group_name': 'one'})

    resp = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap,
        'target_path': str(target),
        'filter_in': ['one'],
    })
    assert resp.status_code == 200
    status = wait_for_task(client, resp.get_json()['task_id'])
    assert status['status'] == 'completed_with_errors'
    assert status['failed_files'] == 1
    assert src.read_bytes() == b'do-not-truncate-me'


def test_hash_does_not_attach_newer_digest_to_stale_snapshot_mtime(client, tmp_path):
    """If a file changes after scanning (even with identical size), its new digest
    must be stored under the real on-disk mtime, not the stale snapshot's mtime."""
    tree = _make_tree(tmp_path / 'stale_hash', {'doc.txt': b'version1'})
    doc = tree / 'doc.txt'
    old_mtime = 1700000100
    os.utime(doc, (old_mtime, old_mtime))

    snap = run_scan_to_snapshot(str(tree))['result_file']

    # Overwrite with same-length different content and a newer mtime
    doc.write_bytes(b'version2')
    new_mtime = 1700000200
    os.utime(doc, (new_mtime, new_mtime))

    resp = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap})
    status = wait_for_hash_task(client, resp.get_json()['task_id'])
    assert status['status'] == 'completed'

    # The stale snapshot's file row (mtime=old_mtime) must NOT be joined with version2's digest
    audit = client.post('/api/v1/retire/analyze', json={'snapshot_filename': snap}).get_json()
    assert audit['summary']['unhashed_files'] == 1
    assert audit['summary']['unique_files'] == 0


def test_dedup_backup_does_not_skip_file_modified_after_snapshot(client, config, tmp_path):
    """A redundant file modified on disk after scanning must be backed up, not skipped."""
    dev_a = _make_tree(tmp_path / 'devA2', {'shared.txt': b'identical-v1'})
    dev_b = _make_tree(tmp_path / 'devB2', {'shared.txt': b'identical-v1'})
    old_ts = 1700000100
    os.utime(dev_a / 'shared.txt', (old_ts, old_ts))
    os.utime(dev_b / 'shared.txt', (old_ts, old_ts))

    from fshub.utils import get_machine_id
    local_dev_id = get_machine_id()
    snap_os = 'Windows' if os.name == 'nt' else 'Linux'
    for fname, dev_id, name, folder in (
        ('snapshot_1700000101_1_a2.jsonl.gz', local_dev_id, 'Laptop', dev_a),
        ('snapshot_1700000102_1_b2.jsonl.gz', 'dev-b2', 'NAS', dev_b),
    ):
        st = os.stat(folder / 'shared.txt')
        write_snapshot(config, fname, [{
            'p': str(folder), 'f': ['shared.txt'], 's': [st.st_size],
            't': [[int(st.st_ctime), int(st.st_mtime), int(st.st_atime)]],
            'c': [None], 'd': [], 'T': [],
            'os_name': snap_os, 'device_id': dev_id, 'device_name': name, 'host_name': name,
        }])
        assert client.post('/api/v1/load_snapshot', json={'filename': fname}).status_code == 200

    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': 'snapshot_1700000101_1_a2.jsonl.gz'})
    digest = wait_for_hash_task(client, h.get_json()['task_id'])['result']['results'][0]['hash']
    b_stat = os.stat(dev_b / 'shared.txt')
    index_db.append_hash_records('dev-b2', [{
        'full_path': str(dev_b / 'shared.txt'),
        'size': b_stat.st_size,
        'mtime': int(b_stat.st_mtime),
        'algorithm': 'sha256',
        'full_hash': digest,
    }])

    # Modify devA's file after the snapshot/hash so it now holds new unbacked content
    (dev_a / 'shared.txt').write_bytes(b'new-unique-v2-content')
    new_ts = 1700000500
    os.utime(dev_a / 'shared.txt', (new_ts, new_ts))

    resp = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': 'snapshot_1700000101_1_a2.jsonl.gz',
        'target_path': str(tmp_path / 'out'),
        'skip_existing_replicas': True,
        'dry_run': True,
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['files_found'] == 1
    assert data['skipped_duplicates'] == 0


def test_folder_backup_overwrite_invalidates_replaced_replica_hash(client, config, tmp_path):
    """Overwriting a folder backup target invalidates the previous content's replica record."""
    tree = _make_tree(tmp_path / 'overwrite_src', {'data.txt': b'content-v1'})
    snap1 = run_scan_to_snapshot(str(tree))['result_file']
    h1 = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap1})
    v1_hash = wait_for_hash_task(client, h1.get_json()['task_id'])['result']['results'][0]['hash']

    target = tmp_path / 'folder_bak'
    b1 = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap1, 'target_path': str(target),
        'backup_name': 'run1', 'backup_target_name': 'usb',
    })
    assert wait_for_task(client, b1.get_json()['task_id'])['status'] == 'completed'
    assert len(client.get(f'/api/v1/replicas/{v1_hash}').get_json()['backup_copies']) == 1

    # Update the file and overwrite the same folder backup target
    (tree / 'data.txt').write_bytes(b'content-v2-updated')
    snap2 = run_scan_to_snapshot(str(tree))['result_file']
    h2 = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap2})
    v2_hash = wait_for_hash_task(client, h2.get_json()['task_id'])['result']['results'][0]['hash']

    b2 = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap2, 'target_path': str(target),
        'backup_name': 'run2', 'backup_target_name': 'usb',
    })
    assert wait_for_task(client, b2.get_json()['task_id'])['status'] == 'completed'

    # v1 was overwritten at that destination and must no longer count as a backup replica
    assert len(client.get(f'/api/v1/replicas/{v1_hash}').get_json()['backup_copies']) == 0
    assert len(client.get(f'/api/v1/replicas/{v2_hash}').get_json()['backup_copies']) == 1


def test_zip_backup_does_not_publish_replicas_if_archive_close_fails(client, tmp_path, monkeypatch):
    """If closing a ZIP archive fails, none of its entries may be logged as replicas."""
    import zipfile
    import fshub.api.backup as backup_module

    tree = _make_tree(tmp_path / 'zip_fail', {'a.txt': b'payload-a'})
    snap = run_scan_to_snapshot(str(tree))['result_file']
    h = client.post('/api/v1/hash/calculate', json={'snapshot_filename': snap})
    file_hash = wait_for_hash_task(client, h.get_json()['task_id'])['result']['results'][0]['hash']

    real_zip = zipfile.ZipFile

    class FailingCloseZip(real_zip):
        def __exit__(self, exc_type, exc_val, exc_tb):
            super().__exit__(exc_type, exc_val, exc_tb)
            raise OSError('simulated central directory write failure')

    monkeypatch.setattr(backup_module.zipfile, 'ZipFile', FailingCloseZip)

    resp = client.post('/api/v1/backup/zip', json={
        'snapshot_filename': snap, 'target_path': str(tmp_path / 'zips'),
    })
    status = wait_for_task(client, resp.get_json()['task_id'])
    assert status['status'] == 'error'
    assert client.get(f'/api/v1/replicas/{file_hash}').get_json()['backup_copies'] == []


def test_inode_dedup_distinguishes_volumes_and_preserves_live_records():
    """Same inode on different volumes counts separately; aggregates don't mutate records."""
    records = [
        {'p': '/', 'f': [], 's': [], 't': [], 'c': [], 'i': [], 'l': [], 'v': [],
         'd': ['C:', 'D:'], 'T': [[0, 0, 0], [0, 0, 0]], 'os_name': 'Windows'},
        {'p': 'C:\\', 'f': ['a.bin'], 's': [1000], 't': [[0, 10, 0]], 'c': [None],
         'i': [999], 'l': [2], 'v': [101], 'd': [], 'T': [], 'S': 12345},
        {'p': 'D:\\', 'f': ['b.bin'], 's': [1000], 't': [[0, 20, 0]], 'c': [None],
         'i': [999], 'l': [2], 'v': [202], 'd': [], 'T': [], 'S': 67890},
    ]
    _idx, _par, dups, totals = index_db.compute_snapshot_aggregates(records, 'Windows')
    assert dups == set()
    # Root unique_local_size is 2000 (not 1000) because the two inodes are on different volumes
    assert totals[0][4] == 2000
    # Original records were NOT mutated in place
    assert records[1]['S'] == 12345
    assert records[2]['S'] == 67890


def test_folder_backup_preserves_existing_backup_when_copy_fails(client, tmp_path, monkeypatch):
    """A mid-copy read error must not truncate a previously written folder backup."""
    import fshub.api.backup as backup_module

    tree = _make_tree(tmp_path / 'atomic_src', {'a.txt': b'good-v1-backup'})
    snap = run_scan_to_snapshot(str(tree))['result_file']
    target = tmp_path / 'atomic_out'

    b1 = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap, 'target_path': str(target),
    })
    assert wait_for_task(client, b1.get_json()['task_id'])['status'] == 'completed'
    copied = list(target.rglob('a.txt'))
    assert len(copied) == 1 and copied[0].read_bytes() == b'good-v1-backup'

    # Simulate a mid-read I/O error on the second backup into the same destination
    def failing_copy_and_hash(_src, dst):
        dst.write(b'partial')
        raise OSError('simulated read failure')

    monkeypatch.setattr(backup_module, '_copy_and_hash', failing_copy_and_hash)

    b2 = client.post('/api/v1/backup/folder', json={
        'snapshot_filename': snap, 'target_path': str(target),
    })
    st2 = wait_for_task(client, b2.get_json()['task_id'])
    assert st2['status'] == 'completed_with_errors'
    # Previous good backup is untouched and no stray temp files remain
    assert copied[0].read_bytes() == b'good-v1-backup'
    assert not list(target.rglob('.fshub_tmp_*'))


def test_completed_scan_releases_live_tree_reference(client, sample_tree):
    """running_scans must not retain the LiveScanTree after the scan finishes."""
    resp = client.post('/api/v1/scan', json={'path': str(sample_tree)})
    scan_id = resp.get_json()['scan_id']
    for _ in range(100):
        st = client.get(f'/api/v1/scan/{scan_id}').get_json()
        if st['status'] != 'running':
            break
        time.sleep(0.02)
    assert st['status'] == 'completed'
    with scans_module.scan_lock:
        assert 'live_tree' not in scans_module.running_scans[scan_id]


