from fasthtml.common import *
from fasthtml.sessions import parse_session_handle
from starlette.testclient import TestClient
from itsdangerous import TimestampSigner


def _cookie_value(response):
    return response.headers['set-cookie'].split(';', 1)[0].split('=', 1)[1]


def _client_with_cookie(app, value):
    client = TestClient(app)
    client.cookies.set('session_', value, domain='testserver.local')
    return client


def test_large_session_spills_to_short_handle(tmp_path):
    app,rt = fast_app(secret_key='secret', session_dir=tmp_path)
    draft = 'x' * 5000

    @rt('/put')
    def get(session):
        session['draft'] = draft
        return 'ok'

    @rt('/get')
    def get(session): return session.get('draft', '')

    with TestClient(app) as client:
        res = client.get('/put')
        cookie = _cookie_value(res)
        assert cookie.startswith('fhss1:')
        assert len(res.headers['set-cookie']) < 4096
        assert client.get('/get').text == draft


def test_server_session_shared_by_app_instances(tmp_path):
    app,rt = fast_app(secret_key='secret', session_dir=tmp_path)

    @rt('/put')
    def get(session):
        session['draft'] = 'x' * 5000
        return 'ok'

    with TestClient(app) as client:
        handle = _cookie_value(client.get('/put'))

    app2,rt2 = fast_app(secret_key='secret', session_dir=tmp_path)

    @rt2('/get')
    def get(session): return str(len(session.get('draft', '')))

    with _client_with_cookie(app2, handle) as client:
        assert client.get('/get').text == '5000'


def test_stale_tab_write_does_not_overwrite_newer_revision(tmp_path):
    app,rt = fast_app(secret_key='secret', session_dir=tmp_path)

    @rt('/seed')
    def get(session):
        session.update(draft='x' * 5000, value='base')
        return 'ok'

    @rt('/write')
    def get(session, value:str):
        session['value'] = value
        return 'ok'

    @rt('/read')
    def get(session): return session.get('value', '')

    with TestClient(app) as seed:
        handle = _cookie_value(seed.get('/seed'))

    with _client_with_cookie(app, handle) as newer, _client_with_cookie(app, handle) as stale:
        newer.get('/write', params=dict(value='new'))
        stale.get('/write', params=dict(value='old'))
        assert stale.get('/read').text == 'new'


def test_corrupt_revision_falls_back_or_starts_empty(tmp_path):
    app,rt = fast_app(secret_key='secret', session_dir=tmp_path)

    @rt('/seed')
    def get(session):
        session.update(draft='x' * 5000, value='one')
        return 'ok'

    @rt('/update')
    def get(session):
        session['value'] = 'two'
        return 'ok'

    @rt('/read')
    def get(session): return session.get('value', 'MISSING')

    with TestClient(app) as client:
        client.get('/seed')
        client.get('/update')
        handle = client.cookies.get('session_')
        unsigned = TimestampSigner('secret').unsign(handle, max_age=None)
        session_id,_ = parse_session_handle(unsigned)
        d = tmp_path/session_id
        (d/'current.json').write_bytes(b'{broken')
        assert client.get('/read').text == 'one'
        (d/'previous.json').write_bytes(b'nope')
        for path in (d/'revisions').glob('*.json'): path.write_bytes(b'bad')
        res = client.get('/read')
        assert res.status_code == 200
        assert res.text == 'MISSING'


def test_write_failure_keeps_previous_session_and_request_succeeds(tmp_path, monkeypatch):
    app,rt = fast_app(secret_key='secret', session_dir=tmp_path)

    @rt('/seed')
    def get(session):
        session.update(draft='x' * 5000, value='one')
        return 'ok'

    @rt('/update')
    def get(session):
        session['value'] = 'two'
        return 'ok'

    @rt('/read')
    def get(session): return session.get('value', '')

    with TestClient(app) as client:
        client.get('/seed')
        def fail(*args): raise OSError('killed')
        monkeypatch.setattr(app.session_store, '_atomic_write', fail)
        res = client.get('/update')
        assert res.status_code == 200
        assert 'set-cookie' not in res.headers
        monkeypatch.undo()
        assert client.get('/read').text == 'one'
