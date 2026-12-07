"""Cross-device search API endpoints backed by the local SQLite index."""

from flask import Blueprint, jsonify

from .. import index_db
from . import json_body

search_bp = Blueprint('search_bp', __name__)

DEFAULT_LIMIT = 200
MAX_LIMIT = 5000


def _optional_int(value, name):
    if value is None or value == '':
        return None, None
    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, f'{name} must be an integer'


@search_bp.route('/api/v1/search', methods=['POST'])
def search_files():
    """Search files across indexed snapshots & devices with rich filters."""
    data = json_body()
    query = data.get('query', '')
    snapshot_files = data.get('snapshots', [])
    device_ids = data.get('device_ids', [])
    ext = data.get('ext', '')
    file_hash = data.get('hash', '')
    local_only = data.get('local_only', False)
    active_only = data.get('active_only', False)

    if not isinstance(query, str):
        return jsonify({'error': 'Query must be a string'}), 400
    if not isinstance(ext, str) or not isinstance(file_hash, str):
        return jsonify({'error': 'ext and hash must be strings'}), 400
    if not isinstance(local_only, bool) or not isinstance(active_only, bool):
        return jsonify({'error': 'local_only and active_only must be booleans'}), 400
    if not isinstance(snapshot_files, list) or not all(isinstance(n, str) for n in snapshot_files):
        return jsonify({'error': 'snapshots must be a list of strings'}), 400
    if not isinstance(device_ids, list) or not all(isinstance(n, str) for n in device_ids):
        return jsonify({'error': 'device_ids must be a list of strings'}), 400

    min_size, err = _optional_int(data.get('min_size'), 'min_size')
    if err:
        return jsonify({'error': err}), 400
    max_size, err = _optional_int(data.get('max_size'), 'max_size')
    if err:
        return jsonify({'error': err}), 400
    mtime_after, err = _optional_int(data.get('mtime_after'), 'mtime_after')
    if err:
        return jsonify({'error': err}), 400
    mtime_before, err = _optional_int(data.get('mtime_before'), 'mtime_before')
    if err:
        return jsonify({'error': err}), 400

    # At least one filter criterion is required so an empty query doesn't dump everything by mistake
    if not (query.strip() or ext.strip() or file_hash.strip()
            or min_size is not None or max_size is not None
            or mtime_after is not None or mtime_before is not None):
        return jsonify({'error': 'Query or filter criteria is required'}), 400

    try:
        limit = int(data.get('limit', DEFAULT_LIMIT))
        offset = int(data.get('offset', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'limit and offset must be integers'}), 400
    limit = max(1, min(limit, MAX_LIMIT))
    offset = max(0, offset)

    if snapshot_files:
        indexed = index_db.get_indexed_snapshots()
        missing = [s for s in snapshot_files if s not in indexed]
        if missing:
            return jsonify({
                'error': f'The following snapshots are not loaded: {", ".join(missing)}'
            }), 400

    result = index_db.search_indexed(
        query=query,
        snapshots=snapshot_files or None,
        device_ids=device_ids or None,
        ext=ext.strip() or None,
        min_size=min_size,
        max_size=max_size,
        mtime_after=mtime_after,
        mtime_before=mtime_before,
        file_hash=file_hash.strip() or None,
        local_only=local_only,
        active_only=active_only,
        limit=limit,
        offset=offset,
    )
    return jsonify(result)
