"""Versioned bearer-token API for reading and synchronizing LANStream's catalog."""

from functools import wraps
import ipaddress
import json
import re

from flask import Blueprint, g, jsonify, request
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException

from directory_index import root_id
from plugin_catalog import token_digest


CURSOR_MAX_AGE = 7 * 24 * 60 * 60
KINDS = {'video', 'image', 'pdf', 'comic', 'text'}
TOKEN_PATTERN = re.compile(r'ls1_[0-9a-f]{32}\.[A-Za-z0-9_-]{43}')
FILE_ID_PATTERN = re.compile(r'[0-9a-f]{32}')


def secure_transport():
    if request.is_secure:
        return True
    try:
        peer = ipaddress.ip_address(request.remote_addr or '')
    except ValueError:
        return False
    host = request.host.lower()
    return peer.is_loopback and bool(re.fullmatch(r'(localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?', host))


def error(message, status, **fields):
    return jsonify(error=message, **fields), status


def resync():
    return error('Start a new full catalog sync.', 409, code='resync_required')


def page_limit():
    try:
        value = int(request.args.get('limit', '100'))
    except ValueError:
        return None
    return value if 1 <= value <= 200 else None


def register_plugins(server):
    bp = Blueprint('plugins', __name__, url_prefix='/api/plugins/v1')

    @bp.before_request
    def authenticate():
        if not secure_transport():
            return error('Use HTTPS or connect directly over loopback.', 403)
        scheme, _, token = request.headers.get('Authorization', '').partition(' ')
        credential = None
        if scheme.lower() == 'bearer' and TOKEN_PATTERN.fullmatch(token):
            index = server.directory_index
            with index._lock:
                credential = index.plugin_catalog.credential(token)
        if credential:
            profile = next((item for item in server.load_profiles() if item['id'] == credential['profile']), None)
            if profile:
                g.plugin = credential
                g.plugin_profile = profile
                g.plugin_roots = {}
                granted = set(json.loads(credential['libraries']))
                for number, root in enumerate(profile['roots']):
                    identifier = root_id(root)
                    if identifier not in granted:
                        continue
                    try:
                        _, _, _, excluded = server.explorer_context(number, profile=profile)
                    except HTTPException as exc:
                        if exc.code != 404:
                            raise
                        continue
                    g.plugin_roots[identifier] = (root, tuple(sorted({value.casefold() for value in excluded})), number)
                return
        response, code = error('A valid plugin bearer token is required.', 401)
        response.headers['WWW-Authenticate'] = 'Bearer realm="LANStream plugin API"'
        return response, code

    def catalog_endpoint(view):
        @wraps(view)
        def locked_view(*args, **kwargs):
            index = server.directory_index
            with index._lock:
                catalog = index.plugin_catalog
                signing_key = catalog.enable(index._visible_sql())
                serializer = URLSafeTimedSerializer(signing_key, salt='plugin-catalog-v1')
                return view(index, catalog, serializer, *args, **kwargs)
        return locked_view

    def request_scope(library):
        return {key: entry[1] for key, entry in sorted(g.plugin_roots.items()) if not library or key == library}

    def cursor_scope(libraries):
        return token_digest(json.dumps(libraries, sort_keys=True, separators=(',', ':')))

    def parse_cursor(serializer, value, purpose):
        if not value or len(value) > 2048:
            return None
        try:
            state = serializer.loads(value, max_age=CURSOR_MAX_AGE)
        except BadData:
            return None
        if state['plugin'] == g.plugin['id'] and state['purpose'] == purpose:
            return state
        return None

    def file_records(index, rows):
        items = [dict(row) for row in rows]
        roots = {key: entry[0] for key, entry in g.plugin_roots.items()}
        tags = index.indexed_file_tags(items, roots)
        details = index.indexed_video_details(items, roots)
        for item, names, metadata in zip(items, tags, details):
            item['library_id'] = item.pop('root_id')
            item['name'] = item['rel'].rsplit('/', 1)[-1]
            item['tags'] = names
            if item['kind'] == 'video':
                item['metadata'] = metadata or dict(title='', performers=[], studio='')
        return items

    @bp.get('/libraries')
    def libraries():
        index = server.directory_index
        states = {state['root_id']: state for state in index.crawl_status(
            g.plugin_profile['id'], [entry[0] for entry in g.plugin_roots.values()])}
        return jsonify(libraries=[
            dict(id=identifier, name=server.root_label(root, number), indexing=states.get(identifier))
            for identifier, (root, _, number) in g.plugin_roots.items()
        ], can_refresh=bool(g.plugin['refresh']), automatic_indexing=index.profiles is not None)

    @bp.get('/files')
    @catalog_endpoint
    def files(index, catalog, serializer):
        limit = page_limit()
        if limit is None:
            return error('Limit must be between 1 and 200.', 400)
        floor, head = catalog.bounds()
        cursor = request.args.get('cursor')
        if cursor is not None:
            state = parse_cursor(serializer, cursor, 'list')
            if (state is None or not floor <= state['watermark'] <= head
                    or state['scope'] != cursor_scope(request_scope(state['library']))):
                return resync()
            for name in ('kind', 'library'):
                if name in request.args and request.args[name] != state[name]:
                    return error('Use the same filters for each catalog page.', 400)
        else:
            library = request.args.get('library', '')
            kind = request.args.get('kind', '')
            if kind and kind not in KINDS:
                return error('Unknown file kind.', 400)
            if library and library not in g.plugin_roots:
                return error('Library is unavailable.', 404)
            state = dict(plugin=g.plugin['id'], purpose='list', library=library, kind=kind,
                         scope=cursor_scope(request_scope(library)), watermark=head, position='')
        scope = request_scope(state['library'])
        rows = catalog.files(scope, state['kind'], after=state['position'], limit=limit + 1)
        next_cursor = (serializer.dumps(state | {'position': rows[limit - 1]['id']})
                       if len(rows) > limit else None)
        change_cursor = serializer.dumps(state | {'purpose': 'changes', 'position': state['watermark']})
        return jsonify(files=file_records(index, rows[:limit]), next_cursor=next_cursor, change_cursor=change_cursor)

    @bp.get('/files/<identifier>')
    @catalog_endpoint
    def get_file(index, catalog, serializer, identifier):
        if FILE_ID_PATTERN.fullmatch(identifier):
            rows = catalog.files(request_scope(''), '', identifiers=[identifier], limit=1)
            if rows:
                return jsonify(file_records(index, rows)[0])
        return error('File is unavailable.', 404)

    @bp.get('/changes')
    @catalog_endpoint
    def changes(index, catalog, serializer):
        limit = page_limit()
        if limit is None:
            return error('Limit must be between 1 and 200.', 400)
        if not request.args.get('cursor'):
            return error('A change cursor is required.', 400)
        state = parse_cursor(serializer, request.args['cursor'], 'changes')
        floor, head = catalog.bounds()
        if (state is None or not floor <= state['position'] <= head
                or state['scope'] != cursor_scope(request_scope(state['library']))):
            return resync()
        scope = request_scope(state['library'])
        rows = catalog.changes(scope, state['kind'], state['position'], limit + 1)
        more = len(rows) > limit
        identifiers = list(dict.fromkeys(row['file_id'] for row in rows[:limit]))
        current = catalog.files(scope, state['kind'], identifiers=identifiers, limit=limit)
        records = {item['id']: item for item in file_records(index, current)}
        events = [dict(type='upsert', file=records[item]) if item in records else dict(type='remove', id=item)
                  for item in identifiers]
        position = rows[limit - 1]['seq'] if more else head
        return jsonify(changes=events, next_cursor=serializer.dumps(state | {'position': position}), has_more=more)

    @bp.post('/index/refresh')
    def refresh():
        if not g.plugin['refresh']:
            return error('This token cannot request a refresh.', 403)
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) != {'library'} or not isinstance(data['library'], str):
            return error('Send the library ID to refresh.', 400)
        library = data['library']
        if library not in g.plugin_roots:
            return error('Library is unavailable.', 404)
        status = server.directory_index.plugin_refresh(g.plugin_profile, g.plugin_roots[library][0])
        if status['paused']:
            return error('Indexing for this library is paused.', 409)
        return jsonify(job_id=library, indexing=status), 202

    @bp.get('/index/jobs/<identifier>')
    def refresh_status(identifier):
        if not g.plugin['refresh']:
            return error('This token cannot read a refresh job.', 403)
        if identifier in g.plugin_roots:
            states = server.directory_index.crawl_status(g.plugin_profile['id'], [g.plugin_roots[identifier][0]])
            if states:
                return jsonify(job_id=identifier, indexing=states[0])
        return error('Refresh job is unavailable.', 404)

    server.app.register_blueprint(bp)
