"""Shared, versioned server-side session storage.

`ServerSideSessionMiddleware` keeps the Starlette session API, but moves large
sessions out of the cookie automatically.  Each server-side session has a
revision number, and writes are serialized with a file lock so that separate
processes sharing the same directory cannot overwrite each other.
"""

import base64, binascii, hashlib, json, logging, os, re, secrets, tempfile, threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from itsdangerous import BadSignature, TimestampSigner
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.middleware.sessions import Session
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

try: import fcntl
except ImportError: fcntl = None

__all__ = ['DEFAULT_SESSION_COOKIE_SIZE', 'FileSessionStore', 'SessionRecord', 'ServerSideSessionMiddleware',
           'SERVER_SESSION_PREFIX', 'make_session_handle', 'parse_session_handle']

DEFAULT_SESSION_COOKIE_SIZE = 3800
SERVER_SESSION_PREFIX = b'fhss1:'
_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]{16,128}$')
_STORE_VERSION = 1
_log = logging.getLogger('fasthtml')


@dataclass(frozen=True)
class SessionRecord:
    "A server-side session snapshot and its monotonically increasing revision."
    id: str
    revision: int
    data: dict[str, Any]


def make_session_handle(signer: TimestampSigner, session_id: str, revision: int) -> bytes:
    "Create a signed, short cookie value pointing at a server-side session revision."
    if not _SESSION_ID_RE.fullmatch(session_id): raise ValueError('Invalid session id')
    payload = SERVER_SESSION_PREFIX + f'{session_id}:{int(revision)}'.encode()
    return signer.sign(payload)


def parse_session_handle(unsigned: bytes) -> tuple[str, int] | None:
    "Parse an unsigned server-session handle, returning `(id, revision)`."
    if not unsigned.startswith(SERVER_SESSION_PREFIX): return None
    try:
        session_id, revision = unsigned[len(SERVER_SESSION_PREFIX):].decode('ascii').split(':')
        if not _SESSION_ID_RE.fullmatch(session_id): return None
        revision = int(revision)
        if revision < 0: return None
    except (UnicodeDecodeError, ValueError): return None
    return session_id, revision


def _canonical(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def _checksum(session_id: str, revision: int, data: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(dict(id=session_id, revision=revision, data=data))).hexdigest()


def _pack(session_id: str, revision: int, data: dict[str, Any]) -> bytes:
    envelope = dict(v=_STORE_VERSION, id=session_id, revision=revision, checksum=_checksum(session_id, revision, data), data=data)
    return json.dumps(envelope, separators=(',', ':'), ensure_ascii=False).encode()


def _unpack(raw: bytes, session_id: str) -> SessionRecord:
    try: envelope = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as e: raise ValueError('Corrupt session') from e
    if not isinstance(envelope, dict) or envelope.get('v') != _STORE_VERSION: raise ValueError('Corrupt session')
    if envelope.get('id') != session_id: raise ValueError('Session id mismatch')
    revision,data,checksum = envelope.get('revision'),envelope.get('data'),envelope.get('checksum')
    if not isinstance(revision, int) or revision < 0 or not isinstance(data, dict): raise ValueError('Corrupt session')
    if checksum != _checksum(session_id, revision, data): raise ValueError('Session checksum mismatch')
    return SessionRecord(session_id, revision, data)


def _merge_session(base: dict[str, Any], local: dict[str, Any], latest: dict[str, Any]) -> dict[str, Any]:
    "Three-way merge: local changes win only when the latest revision didn't change the same key."
    merged = dict(latest)
    for key, value in local.items():
        if key in base and base[key] == value: continue
        if key not in latest or key in base and latest[key] == base[key]: merged[key] = value
    for key in base.keys() - local.keys():
        if key in latest and latest[key] == base[key]: merged.pop(key, None)
    return merged


class FileSessionStore:
    "A process-shared session store using atomic files, a previous-version backup, and per-session file locks."

    def __init__(self, root:str|Path='.sessions', max_revisions:int=32):
        self.root = Path(root)
        self.max_revisions = max(2, int(max_revisions))

    def _dir(self, session_id: str) -> Path:
        if not _SESSION_ID_RE.fullmatch(session_id): raise ValueError('Invalid session id')
        return self.root / session_id

    @contextmanager
    def _lock(self, session_id: str):
        d = self._dir(session_id)
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = d / 'lock'
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'a+b') as lock_file:
            if fcntl is not None: fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            else:
                with _path_lock(lock_path): yield
                return
            try: yield
            finally: fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _read(self, path: Path, session_id: str) -> SessionRecord | None:
        try: return _unpack(path.read_bytes(), session_id)
        except (OSError, ValueError): return None

    def _revision_path(self, d: Path, revision: int) -> Path:
        return d/'revisions'/f'{revision}.json'

    def _read_revision(self, d: Path, session_id: str, revision: int) -> SessionRecord | None:
        record = self._read(self._revision_path(d, revision), session_id)
        return record if record is not None and record.revision == revision else None

    def _latest_revision(self, d: Path, session_id: str) -> SessionRecord | None:
        try: names = sorted((p.stem for p in (d/'revisions').glob('*.json') if p.stem.isdigit()), key=int, reverse=True)
        except OSError: return None
        for name in names:
            if (record := self._read_revision(d, session_id, int(name))): return record
        return None

    def load(self, session_id: str, revision: int | None=None) -> SessionRecord | None:
        "Load the current revision, falling back to the last good revision when the current copy is corrupt."
        d = self._dir(session_id)
        if revision is not None:
            for path in (d/'current.json', d/'previous.json'):
                if record := self._read(path, session_id):
                    if record.revision == revision: return record
            return self._read_revision(d, session_id, revision)
        return (self._read(d/'current.json', session_id) or self._read(d/'previous.json', session_id)
                or self._latest_revision(d, session_id))

    def _latest_locked(self, session_id: str) -> tuple[SessionRecord | None, bytes | None]:
        d = self._dir(session_id)
        try: raw = (d/'current.json').read_bytes()
        except OSError: raw = None
        current = None
        if raw is not None:
            try: current = _unpack(raw, session_id)
            except ValueError: current = None
        return current or self._read(d/'previous.json', session_id) or self._latest_revision(d, session_id), raw

    def _atomic_write(self, path: Path, raw: bytes):
        fd,tmp = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            try:
                dir_fd = os.open(path.parent, os.O_RDONLY)
                try: os.fsync(dir_fd)
                finally: os.close(dir_fd)
            except OSError: pass
        except BaseException:
            try: os.unlink(tmp)
            except OSError: pass
            raise

    def commit(self, session_id: str, expected_revision: int, base_data: dict[str, Any],
               data: dict[str, Any]) -> SessionRecord | None:
        """Atomically persist a revision.

        If another process wrote after `expected_revision`, the local changes are
        merged into the latest data instead of replacing it.  A `None` result
        means the session became empty and was removed.
        """
        with self._lock(session_id):
            d = self._dir(session_id)
            latest,current_raw = self._latest_locked(session_id)
            if latest is None:
                if not data: return None
                revision = max(0, int(expected_revision)) + 1
                merged = dict(data)
            elif latest.revision == expected_revision:
                if not data:
                    self._remove_locked(d)
                    return None
                revision = latest.revision + 1
                merged = dict(data)
            else:
                merged = _merge_session(base_data, data, latest.data)
                if not merged:
                    self._remove_locked(d)
                    return None
                revision = latest.revision + 1
            if current_raw is not None and latest is not None:
                try: _unpack(current_raw, session_id)
                except ValueError: pass
                else:
                    self._atomic_write(d/'previous.json', current_raw)
                    self._save_revision(d, latest.revision, current_raw, session_id)
            elif latest is not None: self._save_revision(d, latest.revision, _pack(session_id, latest.revision, latest.data), session_id)
            record = SessionRecord(session_id, revision, merged)
            new_raw = _pack(session_id, revision, merged)
            self._atomic_write(d/'current.json', new_raw)
            self._prune_revisions(d)
            return record

    def _save_revision(self, d: Path, revision: int, raw: bytes, session_id: str):
        path = self._revision_path(d, revision)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists(): self._atomic_write(path, raw)

    def _prune_revisions(self, d: Path):
        try: names = sorted((p for p in (d/'revisions').glob('*.json') if p.stem.isdigit()), key=lambda p:int(p.stem), reverse=True)
        except OSError: return
        for path in names[self.max_revisions:]:
            try: path.unlink()
            except OSError: pass

    def save(self, session_id: str, data: dict[str, Any], expected_revision: int = 0,
             base_data: dict[str, Any] | None = None) -> SessionRecord | None:
        "Alias for `commit` with the base snapshot defaulting to an empty dict."
        return self.commit(session_id, expected_revision, base_data or {}, data)

    def _remove_locked(self, d: Path):
        for name in ('current.json', 'previous.json'):
            try: (d/name).unlink()
            except OSError: pass
        try:
            for path in (d/'revisions').glob('*.json'):
                try: path.unlink()
                except OSError: pass
        except OSError: pass

    def delete(self, session_id: str):
        "Remove the current copy, backups, and revision history of a session."
        with self._lock(session_id): self._remove_locked(self._dir(session_id))


_path_locks: dict[str, threading.Lock] = {}
_path_locks_guard = threading.Lock()

@contextmanager
def _path_lock(path: Path):
    "Thread lock fallback for platforms without `fcntl`."
    with _path_locks_guard: lock = _path_locks.setdefault(str(path), threading.Lock())
    with lock: yield


class ServerSideSessionMiddleware:
    """Starlette-compatible sessions: small values stay in the signed cookie, large values move server-side."""

    def __init__(self, app: ASGIApp, secret_key: str, session_cookie: str='session', max_age: int | None=14*24*60*60,
                 path: str='/', same_site: str='lax', https_only: bool=False, domain: str | None=None,
                 partitioned: bool=False, session_dir: str | Path | None=None, session_store: FileSessionStore | None=None,
                 session_cookie_size: int=DEFAULT_SESSION_COOKIE_SIZE, **kwargs):
        session_dir = kwargs.pop('sess_dir', session_dir)
        session_cookie_size = kwargs.pop('max_cookie_size', session_cookie_size)
        if kwargs: raise TypeError(f'Unexpected session middleware arguments: {", ".join(kwargs)}')
        self.app = app
        self.signer = TimestampSigner(str(secret_key))
        self.session_cookie = session_cookie
        self.max_age = max_age
        self.session_cookie_size = int(session_cookie_size)
        self.session_store = session_store or FileSessionStore(session_dir or '.sessions')
        self.session_dir = Path(getattr(self.session_store, 'root', session_dir or '.sessions'))
        self.path = path
        self.security_flags = 'httponly; samesite=' + same_site
        if https_only: self.security_flags += '; secure'
        if domain is not None: self.security_flags += f'; domain={domain}'
        if partitioned: self.security_flags += '; partitioned'

    def _set_cookie(self, headers: MutableHeaders, value: str, *, expire: bool=False):
        expires = 'expires=Thu, 01 Jan 1970 00:00:00 GMT; ' if expire else ''
        max_age = '' if expire or self.max_age is None else f'Max-Age={self.max_age}; '
        headers.append('Set-Cookie', f'{self.session_cookie}={value}; path={self.path}; {max_age}{expires}{self.security_flags}')

    def _inline_cookie(self, session: Session) -> bytes:
        return self.signer.sign(base64.b64encode(json.dumps(session).encode('utf-8')))

    def _load_cookie(self, raw: str | None) -> tuple[Session, bool, bool, str | None, int, dict[str, Any], int]:
        "Return `(session, initial_nonempty, server_side, id, revision, base, raw_cookie_size)`."
        if not raw: return Session(), False, False, None, 0, {}, 0
        raw_size = len(raw)
        try: unsigned = self.signer.unsign(raw.encode('utf-8'), max_age=self.max_age)
        except BadSignature: return Session(), False, False, None, 0, {}, raw_size
        handle = parse_session_handle(unsigned)
        if handle:
            session_id,revision = handle
            try: record = self.session_store.load(session_id, revision)
            except Exception:
                _log.warning('Could not load server-side session', exc_info=True)
                record = None
            if record:
                return Session(record.data), True, True, record.id, record.revision, dict(record.data), raw_size
            try: latest = self.session_store.load(session_id)
            except Exception:
                _log.warning('Could not load server-side session', exc_info=True)
                latest = None
            if latest:
                # The old revision is unavailable.  Keep the latest data visible,
                # but submit with an empty base so only new keys can merge and
                # the newer value of any existing key always wins.
                return Session(latest.data), True, True, latest.id, revision, {}, raw_size
            return Session(), False, False, None, 0, {}, raw_size
        try:
            data = json.loads(base64.b64decode(unsigned).decode('utf-8'))
            if not isinstance(data, dict): raise ValueError('Session is not an object')
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return Session(), False, False, None, 0, {}, raw_size
        return Session(data), True, False, None, 0, dict(data), raw_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return

        connection = HTTPConnection(scope)
        session,initial_nonempty,server_side,session_id,revision,base,raw_size = self._load_cookie(
            connection.cookies.get(self.session_cookie))
        scope['session'] = session
        spill_pending = not server_side and raw_size > self.session_cookie_size

        async def send_wrapper(message: Message):
            if message['type'] == 'http.response.start':
                message.setdefault('headers', [])
                headers = MutableHeaders(scope=message)
                if session.accessed: headers.add_vary_header('Cookie')
                if session.modified or spill_pending: await self._persist(session, headers, server_side, session_id,
                    revision, base, spill_pending, initial_nonempty)
            await send(message)

        await self.app(scope, receive, send_wrapper)

    async def _persist(self, session: Session, headers: MutableHeaders, server_side: bool, session_id: str | None,
                       revision: int, base: dict[str, Any], spill_pending: bool, initial_nonempty: bool):
        try:
            if session:
                if server_side or spill_pending:
                    sid = session_id or secrets.token_urlsafe(32)
                    record = await run_in_threadpool(self.session_store.commit, sid, revision, base, dict(session))
                    if record is None: self._set_cookie(headers, 'null', expire=True)
                    else: self._set_cookie(headers, make_session_handle(self.signer, record.id, record.revision).decode())
                    return
                cookie = self._inline_cookie(session)
                if len(cookie) <= self.session_cookie_size:
                    self._set_cookie(headers, cookie.decode())
                else:
                    sid = secrets.token_urlsafe(32)
                    record = await run_in_threadpool(self.session_store.commit, sid, 0, base, dict(session))
                    if record is not None:
                        self._set_cookie(headers, make_session_handle(self.signer, record.id, record.revision).decode())
                return
            if server_side and session_id:
                record = await run_in_threadpool(self.session_store.commit, session_id, revision, base, {})
                if record is None: self._set_cookie(headers, 'null', expire=True)
                else: self._set_cookie(headers, make_session_handle(self.signer, record.id, record.revision).decode())
            elif initial_nonempty:
                self._set_cookie(headers, 'null', expire=True)
        except Exception:
            _log.warning('Could not persist session; keeping the previous cookie', exc_info=True)
