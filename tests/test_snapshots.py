"""Tests for snapshot loading: formats, deep trees and Windows paths."""

import json
import os

from fshub import index_db
from fshub.api.explorer import (
    get_filtered_files,
    load_snapshot_file,
    to_web_path,
)

from conftest import write_snapshot


def _windows_snapshot():
    """A minimal 'This PC' snapshot: / -> C:\\ -> C:\\Users."""
    return [
        {'p': '/', 'f': [], 's': [], 't': [], 'd': ['C:'], 'T': [[0, 0, 0]],
         'os_name': 'Windows'},
        {'p': 'C:\\', 'f': ['boot.ini'], 's': [100], 't': [[0, 0, 0]],
         'd': ['Users'], 'T': [[0, 0, 0]]},
        {'p': 'C:\\Users', 'f': ['a.txt', 'b.txt'], 's': [1, 2],
         't': [[0, 0, 0], [0, 0, 0]], 'd': [], 'T': []},
    ]


def test_windows_totals_roll_up_to_this_pc(config, app):
    write_snapshot(config, 'snapshot_1_3.jsonl.gz', _windows_snapshot())
    assert load_snapshot_file('snapshot_1_3.jsonl.gz')

    meta = index_db.get_snapshot_meta('snapshot_1_3.jsonl.gz')
    root = index_db.get_dir_record(meta['id'], path='/')
    drive = index_db.get_dir_record(meta['id'], path='C:\\')
    users = index_db.get_dir_record(meta['id'], path='C:\\Users')

    assert users['total_size'] == 3 and users['total_files'] == 2
    assert drive['total_size'] == 103 and drive['total_files'] == 3
    assert drive['local_size'] == drive['total_size'] and drive['local_files'] == drive['total_files']
    assert root['total_size'] == 103 and root['total_files'] == 3
    assert root['local_size'] == root['total_size'] and root['local_files'] == root['total_files']


def test_windows_paths_are_web_normalized(client, config):
    write_snapshot(config, 'snapshot_1_3.jsonl.gz', _windows_snapshot())
    client.post('/api/v1/load_snapshot', json={'filename': 'snapshot_1_3.jsonl.gz'})

    listing = client.get('/api/v1/getPath', query_string={
        'snapshot': 'snapshot_1_3.jsonl.gz', 'path': '/C:'}).get_json()
    assert listing['current_path'] == '/C:'
    assert [f['name'] for f in listing['files']] == ['boot.ini']
    # Snapshots created before cloud-state support remain loadable.
    assert listing['files'][0]['cloud_state'] is None

    # The filtered response uses the same path format as the plain one.
    filtered = client.get('/api/v1/getPath', query_string={
        'snapshot': 'snapshot_1_3.jsonl.gz', 'path': '/C:', 'use_filter': 'true'}).get_json()
    assert filtered['current_path'] == listing['current_path']


def test_cloud_state_is_returned_with_file_entries(client, config):
    records = _windows_snapshot()
    records[1]['c'] = ['not_fully_local']
    write_snapshot(config, 'snapshot_cloud.jsonl.gz', records)
    client.post('/api/v1/load_snapshot', json={'filename': 'snapshot_cloud.jsonl.gz'})

    listing = client.get('/api/v1/getPath', query_string={
        'snapshot': 'snapshot_cloud.jsonl.gz', 'path': '/C:'}).get_json()
    assert listing['files'][0]['cloud_state'] == 'not_fully_local'
    assert listing['S'] == 103 and listing['C'] == 3
    assert listing['local_size'] == 3
    assert listing['local_file_count'] == 2
    assert listing['dirs'][0]['local_size'] == 3
    assert listing['dirs'][0]['local_file_count'] == 2


def test_filtered_totals_include_fully_local_values(client, config):
    records = _windows_snapshot()
    records[1]['c'] = ['not_fully_local']
    filename = 'snapshot_cloud_filter.jsonl.gz'
    write_snapshot(config, filename, records)
    client.post('/api/v1/load_snapshot', json={'filename': filename})
    listing = client.get('/api/v1/getPath', query_string={
        'snapshot': filename,
        'path': '/',
        'use_filter': 'true',
        'recursive_calc': 'true',
        'filter_in': json.dumps([]),
    }).get_json()
    assert listing['dirs'][0]['S'] == 103
    assert listing['dirs'][0]['local_size'] == 3
    assert listing['local_size'] == 3
    assert listing['local_file_count'] == 2


def test_to_web_path_is_noop_for_posix():
    assert to_web_path('/home/u', 'Linux') == '/home/u'


def test_deep_tree_does_not_hit_recursion_limit(config, app):
    """A 3000-level tree used to blow the Python stack while loading."""
    depth = 3000
    records = []
    for level in range(depth):
        node_path = '/' + '/'.join(f'd{i}' for i in range(level + 1))
        children = [f'd{level + 1}'] if level + 1 < depth else []
        records.append({
            'p': node_path,
            'f': ['leaf'] if not children else [],
            's': [7] if not children else [],
            't': [[0, 0, 0]] if not children else [],
            'd': children,
            'T': [[0, 0, 0]] if children else [],
        })
    records[0]['os_name'] = 'Linux'

    write_snapshot(config, f'snapshot_2_{depth}.jsonl.gz', records)
    assert load_snapshot_file(f'snapshot_2_{depth}.jsonl.gz')

    meta = index_db.get_snapshot_meta(f'snapshot_2_{depth}.jsonl.gz')
    assert meta['file_count'] == 1
    assert meta['total_size'] == 7


def test_index_format_snapshot_is_loadable(config, app, sample_tree):
    from fshub.scanning import run_scan_to_snapshot

    result = run_scan_to_snapshot(str(sample_tree), use_index=True)
    filename = result['result_file']
    assert filename.endswith('_index.jsonl.gz')

    assert load_snapshot_file(filename)
    meta = index_db.get_snapshot_meta(filename)
    assert meta['root_path'] == str(sample_tree)
    assert meta['file_count'] == 3
    assert meta['total_size'] == 60


def test_filter_in_reaches_files_in_subdirectories(client, scanned_snapshot, sample_tree):
    """Selecting a single deep file must not be swallowed by the traversal."""
    client.post('/api/v1/load_snapshot', json={'filename': scanned_snapshot})
    deep_file = os.path.join(str(sample_tree), 'sub', 'deep', 'c.txt')
    client.post(f'/api/v1/group/{scanned_snapshot}/add_file',
                json={'path': deep_file, 'group_name': 'pick'})

    files = get_filtered_files(scanned_snapshot, ['pick'], [])
    assert [f['full_path'] for f in files] == [deep_file]


def test_filter_in_on_directory_selects_whole_subtree(client, scanned_snapshot, sample_tree):
    client.post('/api/v1/load_snapshot', json={'filename': scanned_snapshot})
    client.post(f'/api/v1/group/{scanned_snapshot}/add_dir',
                json={'path': os.path.join(str(sample_tree), 'sub'), 'group_name': 'pick'})

    files = get_filtered_files(scanned_snapshot, ['pick'], [])
    assert sorted(f['name'] for f in files) == ['b.txt', 'c.txt']


def test_filter_out_removes_a_subtree(client, scanned_snapshot, sample_tree):
    client.post('/api/v1/load_snapshot', json={'filename': scanned_snapshot})
    client.post(f'/api/v1/group/{scanned_snapshot}/add_dir',
                json={'path': os.path.join(str(sample_tree), 'sub'), 'group_name': 'skip'})

    files = get_filtered_files(scanned_snapshot, [], ['skip'])
    assert [f['name'] for f in files] == ['a.txt']


def test_group_paths_from_the_ui_match_a_windows_snapshot(client, config):
    """The UI sends /C:/Users/a.txt; the snapshot is indexed as C:\\Users\\a.txt."""
    filename = 'snapshot_1_3.jsonl.gz'
    write_snapshot(config, filename, _windows_snapshot())
    client.post('/api/v1/load_snapshot', json={'filename': filename})

    added = client.post(f'/api/v1/group/{filename}/add_file',
                        json={'path': '/C:/Users/a.txt', 'group_name': 'keep'})
    assert added.status_code == 200

    selected = [f['full_path'] for f in get_filtered_files(filename, ['keep'], [])]
    assert selected == ['C:\\Users\\a.txt']


def test_truncated_index_snapshot_is_rejected(client, config, sample_tree):
    """A half-written pair of files must not load as a shorter snapshot."""
    import gzip

    from fshub.scanning import run_scan_to_snapshot

    filename = run_scan_to_snapshot(str(sample_tree), use_index=True, auto_index=False)['result_file']
    data_path = os.path.join(config.snapshot_dir,
                             filename.replace('_index.jsonl.gz', '.bin.gz'))

    with gzip.open(data_path, 'rt', encoding='utf-8') as f:
        lines = f.readlines()
    with gzip.open(data_path, 'wt', encoding='utf-8') as f:
        f.writelines(lines[:-1])

    response = client.post('/api/v1/load_snapshot', json={'filename': filename})

    assert response.status_code == 400
    assert not index_db.is_snapshot_indexed(filename)


def test_corrupt_snapshot_is_a_client_error(client, config):
    """A snapshot from a killed scan is an operator problem, not a 500."""
    path = os.path.join(config.snapshot_dir, 'snapshot_1_1.jsonl.gz')
    with open(path, 'wb') as f:
        f.write(b'not gzip at all')

    response = client.post('/api/v1/load_snapshot', json={'filename': 'snapshot_1_1.jsonl.gz'})

    assert response.status_code == 400
    assert 'Invalid snapshot file' in response.get_json()['error']


def test_non_object_snapshot_record_is_a_client_error(client, config):
    """A JSON value of the wrong shape must not escape as a TypeError 500."""
    import gzip
    import json

    name = 'snapshot_2_1.jsonl.gz'
    with gzip.open(os.path.join(config.snapshot_dir, name), 'wt', encoding='utf-8') as f:
        f.write(json.dumps(['not', 'an', 'object']) + '\n')

    response = client.post('/api/v1/load_snapshot', json={'filename': name})
    assert response.status_code == 400
    assert not index_db.is_snapshot_indexed(name)


def test_malformed_group_records_are_ignored(client, config):
    """Old or hand-edited group logs cannot poison snapshot loading."""
    import json

    name = 'snapshot_3_3.jsonl.gz'
    write_snapshot(config, name, _windows_snapshot())
    groups_path = os.path.join(config.snapshot_dir, 'snapshot_3_3_groups.jl')
    with open(groups_path, 'w', encoding='utf-8') as f:
        f.write(json.dumps(['/x', 'f', [], 'add', 0]) + '\n')
        f.write(json.dumps([[], 'f', 'bad', 'add', 0]) + '\n')
        f.write(json.dumps(['/x', 'wrong', 'bad', 'add', 0]) + '\n')

    response = client.post('/api/v1/load_snapshot', json={'filename': name})
    assert response.status_code == 200
    meta = index_db.get_snapshot_meta(name)
    assert index_db.list_group_rules(meta['device_id']) == []


def test_load_snapshot_status_reports_progress_and_completion(client, config, monkeypatch):
    name = 'snapshot_1700000000_3_deadbeef.jsonl.gz'
    write_snapshot(config, name, _windows_snapshot())

    idle = client.get('/api/v1/load_snapshot/status', query_string={'filename': name})
    assert idle.status_code == 200
    assert idle.get_json()['status'] == 'idle'

    assert client.get('/api/v1/load_snapshot/status').status_code == 400

    seen = []
    real_set = index_db._set_index_progress

    def recording_set(filename, **fields):
        real_set(filename, **fields)
        if filename == name:
            seen.append(dict(index_db.get_index_progress(filename)))

    monkeypatch.setattr(index_db, 'BATCH_SIZE', 1)
    monkeypatch.setattr(index_db, '_set_index_progress', recording_set)

    response = client.post('/api/v1/load_snapshot', json={'filename': name})
    assert response.status_code == 200

    stages = [entry['stage'] for entry in seen]
    assert 'reading' in stages
    assert 'computing_totals' in stages
    assert 'indexing' in stages
    assert stages[-1] == 'completed'
    assert any(entry['stage'] == 'reading' and entry['loaded_lines'] == 2
               and entry['total_lines'] == 3 for entry in seen)

    done = client.get('/api/v1/load_snapshot/status', query_string={'filename': name}).get_json()
    assert done['status'] == 'completed'
    assert done['progress'] == 100
    assert done['loaded_lines'] == 3
    assert done['total_lines'] == 3

    client.post('/api/v1/unload_snapshot', json={'filename': name})
    after_unload = client.get('/api/v1/load_snapshot/status',
                              query_string={'filename': name}).get_json()
    assert after_unload['status'] == 'idle'


def test_load_snapshot_status_records_error_on_corrupt_file(client, config):
    name = 'snapshot_1700000000_5.jsonl.gz'
    path = os.path.join(config.snapshot_dir, name)
    with open(path, 'wb') as f:
        f.write(b'not gzip')

    response = client.post('/api/v1/load_snapshot', json={'filename': name})
    assert response.status_code == 400

    status = client.get('/api/v1/load_snapshot/status',
                        query_string={'filename': name}).get_json()
    assert status['status'] == 'error'
    assert status['error']

