"""Device-scoped group and rule management API endpoints.

Groups belong to a device (not a single snapshot file), so taking a fresh
snapshot automatically inherits all previous group selections and glob rules.
"""

from flask import Blueprint, jsonify, request

from .. import index_db
from ..utils import UnsafePathError
from . import json_body
from .explorer import from_web_path, get_snapshot_device_id, get_snapshot_os

group_bp = Blueprint('group_bp', __name__)


def _resolve_device_and_os(snapshot_filename):
    device_id = get_snapshot_device_id(snapshot_filename)
    if device_id is None:
        return None, None
    return device_id, get_snapshot_os(snapshot_filename)


def _read_group_request(snapshot_filename):
    data = json_body()
    item_path = data.get('path', '')
    group_name = data.get('group_name', '')

    if not isinstance(item_path, str) or not isinstance(group_name, str):
        return None, None, None, ({'error': 'Path and group name must be strings'}, 400)
    if not item_path or not group_name:
        return None, None, None, ({'error': 'Path and group name are required'}, 400)

    device_id, snapshot_os = _resolve_device_and_os(snapshot_filename)
    if device_id is None:
        return None, None, None, ({'error': 'Snapshot not loaded'}, 400)

    item_path = from_web_path(item_path, snapshot_os)
    return device_id, item_path, group_name, None


def _mutate_group(snapshot_filename, rule_type, action_type):
    device_id, item_path, group_name, error = _read_group_request(snapshot_filename)
    if error:
        payload, status = error
        return jsonify(payload), status

    try:
        index_db.save_group_rule_action(device_id, group_name, rule_type, item_path, action=action_type)
    except UnsafePathError as e:
        return jsonify({'error': str(e)}), 400
    except OSError as e:
        return jsonify({'error': f'Could not persist group change: {e}'}), 500

    return jsonify({'success': True, 'device_id': device_id})


@group_bp.route('/api/v1/groups/<snapshot_filename>', methods=['GET'])
def get_groups(snapshot_filename):
    """Get all groups for the snapshot's device with rule counts."""
    device_id, _os = _resolve_device_and_os(snapshot_filename)
    if device_id is None:
        return jsonify({'error': 'Snapshot not loaded'}), 400

    rules_by_group = index_db.get_rules_by_group(device_id)
    groups_with_counts = []
    for group_name, rules in sorted(rules_by_group.items()):
        file_count = sum(1 for r in rules if r['rule_type'] == 'file')
        dir_count = sum(1 for r in rules if r['rule_type'] == 'dir')
        glob_count = sum(1 for r in rules if r['rule_type'] == 'glob')
        groups_with_counts.append({
            'name': group_name,
            'file_count': file_count,
            'dir_count': dir_count,
            'glob_count': glob_count,
            'total_count': len(rules),
        })

    return jsonify({'groups': groups_with_counts, 'device_id': device_id})


@group_bp.route('/api/v1/group/<snapshot_filename>/add_file', methods=['POST'])
def add_file_to_group(snapshot_filename):
    return _mutate_group(snapshot_filename, 'file', 'add')


@group_bp.route('/api/v1/group/<snapshot_filename>/add_dir', methods=['POST'])
def add_dir_to_group(snapshot_filename):
    return _mutate_group(snapshot_filename, 'dir', 'add')


@group_bp.route('/api/v1/group/<snapshot_filename>/add_rule', methods=['POST'])
def add_rule_to_group(snapshot_filename):
    """Add a file/dir/glob rule to a device-scoped group."""
    data = json_body()
    rule_type = data.get('rule_type', 'glob')
    pattern = data.get('pattern', '')
    group_name = data.get('group_name', '')

    if rule_type not in ('file', 'dir', 'glob'):
        return jsonify({'error': 'rule_type must be "file", "dir", or "glob"'}), 400
    if not isinstance(pattern, str) or not pattern or not isinstance(group_name, str) or not group_name:
        return jsonify({'error': 'pattern and group_name must be non-empty strings'}), 400

    device_id, snapshot_os = _resolve_device_and_os(snapshot_filename)
    if device_id is None:
        return jsonify({'error': 'Snapshot not loaded'}), 400

    if rule_type in ('file', 'dir'):
        pattern = from_web_path(pattern, snapshot_os)

    try:
        index_db.save_group_rule_action(device_id, group_name, rule_type, pattern, action='add')
    except UnsafePathError as e:
        return jsonify({'error': str(e)}), 400
    except OSError as e:
        return jsonify({'error': f'Could not persist rule: {e}'}), 500
    return jsonify({'success': True, 'device_id': device_id})


@group_bp.route('/api/v1/group/<snapshot_filename>/remove_rule', methods=['POST'])
def remove_rule_from_group(snapshot_filename):
    data = json_body()
    rule_type = data.get('rule_type', 'glob')
    pattern = data.get('pattern', '')
    group_name = data.get('group_name', '')

    if rule_type not in ('file', 'dir', 'glob'):
        return jsonify({'error': 'rule_type must be "file", "dir", or "glob"'}), 400
    if not isinstance(pattern, str) or not pattern or not isinstance(group_name, str) or not group_name:
        return jsonify({'error': 'pattern and group_name must be non-empty strings'}), 400

    device_id, snapshot_os = _resolve_device_and_os(snapshot_filename)
    if device_id is None:
        return jsonify({'error': 'Snapshot not loaded'}), 400

    if rule_type in ('file', 'dir'):
        pattern = from_web_path(pattern, snapshot_os)

    try:
        index_db.save_group_rule_action(device_id, group_name, rule_type, pattern, action='del')
    except UnsafePathError as e:
        return jsonify({'error': str(e)}), 400
    except OSError as e:
        return jsonify({'error': f'Could not persist rule removal: {e}'}), 500
    return jsonify({'success': True, 'device_id': device_id})


@group_bp.route('/api/v1/group/<snapshot_filename>/remove_file', methods=['POST'])
def remove_file_from_group(snapshot_filename):
    return _mutate_group(snapshot_filename, 'file', 'del')


@group_bp.route('/api/v1/group/<snapshot_filename>/remove_dir', methods=['POST'])
def remove_dir_from_group(snapshot_filename):
    return _mutate_group(snapshot_filename, 'dir', 'del')


@group_bp.route('/api/v1/group/<snapshot_filename>/delete', methods=['POST'])
def delete_group(snapshot_filename):
    """Delete an entire group (all its rules) for the snapshot's device."""
    data = json_body()
    group_name = data.get('group_name', '')
    if not isinstance(group_name, str) or not group_name:
        return jsonify({'error': 'group_name is required'}), 400

    device_id, _os = _resolve_device_and_os(snapshot_filename)
    if device_id is None:
        return jsonify({'error': 'Snapshot not loaded'}), 400

    removed = index_db.delete_group_for_device(device_id, group_name)
    return jsonify({'success': True, 'removed_rules': removed})


@group_bp.route('/api/v1/group/<snapshot_filename>/files', methods=['GET'])
def get_files_in_group(snapshot_filename):
    """Get all file/dir/glob rules in a specific group for the snapshot's device."""
    group_name = request.args.get('group_name', '')
    if not group_name:
        return jsonify({'error': 'Group name is required'}), 400

    device_id, _os = _resolve_device_and_os(snapshot_filename)
    if device_id is None:
        return jsonify({'error': 'Snapshot not loaded'}), 400

    rules = index_db.list_group_rules(device_id, group_name=group_name)
    files = [r['pattern'] for r in rules if r['rule_type'] == 'file']
    dirs = [r['pattern'] for r in rules if r['rule_type'] == 'dir']
    globs = [r['pattern'] for r in rules if r['rule_type'] == 'glob']

    return jsonify({
        'group_name': group_name,
        'device_id': device_id,
        'files': files,
        'dirs': dirs,
        'globs': globs,
        'rules': rules,
    })
