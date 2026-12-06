"""Shared, persistent, version-tolerant index for built static assets

Production apps serve a built directory (for example a Vite ``dist/``) whose
``manifest.json`` maps source entries to hashed output files. Reading that
manifest fresh inside every process on every restart causes five classes of
incidents: each machine builds its own in-memory view and drifts, the first
requests pay for a full directory scan, a new manifest layout is not
recognised, one corrupt entry takes the whole site down, and a deploy swaps
the old index out before the new one is healthy.

This module keeps the index in a shared on-disk store instead:

- ``parse_manifest`` understands both the legacy Vite manifest layout
  (``file``, ``css``, ``imports``) and the new build-manifest layout
  (``chunk``, ``cssFiles``, ``assetPaths``), and applies defaults so a missing
  optional field never breaks an otherwise valid entry.
- ``parse_manifest_text`` salvages every complete entry from a manifest that
  was truncated while being written, so a half-written record is dropped
  without losing the records around it.
- ``AssetIndex.traverse`` walks dependencies in declared order with an
  iterative DFS, so dependency cycles terminate and every chunk is emitted
  once, deterministically across machines and restarts.
- One unreadable or half-written entry is recorded in ``AssetIndex.errors``
  and skipped; the rest of the manifest stays live. A missing entry key
  resolves to a default entry pointing at the key itself.
- ``AssetIndexStore.publish`` writes a new revision beside the old one, runs
  a health check against a fresh directory snapshot, and only then flips the
  active pointer atomically under a cross-process lock. A failed publish
  leaves the previous revision serving, and every old revision stays on disk
  for inspection or ``rollback``.
- ``DirectoryIndex`` snapshots the files under the build directory once and
  reloads that snapshot on restart, so lookups never trigger a full scan.

The store is plain files (JSON plus an atomic ``active`` pointer and a lock
file), so any number of processes or machines sharing the same directory see
the same revision.
"""

__all__ = ['ManifestError', 'Entry', 'AssetIndex', 'AssetIndexStore',
           'DirectoryIndex', 'parse_manifest', 'parse_manifest_text',
           'load_manifest', 'load_manifest_lenient',
           'revision_id', 'atomic_write']

import contextlib
import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:  # POSIX file locking; on Windows the thread lock still serialises threads
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

# %% #manifest-schemas
# Legacy Vite manifest (`.vite/manifest.json`) keys and the new build-manifest
# keys map onto one canonical entry shape.
_ALIASES = {
    'file': ('file', 'chunk'),
    'src': ('src', 'source'),
    'css': ('css', 'cssFiles'),
    'imports': ('imports',),
    'assets': ('assets', 'assetPaths'),
    'is_entry': ('isEntry', 'entry'),
}
_SCHEMA_V2 = ('chunk', 'cssFiles', 'assetPaths')


class ManifestError(Exception):
    "Raised when a manifest document cannot be read or parsed as a whole"


@dataclass
class Entry:
    "One canonical asset entry, normalised from any supported manifest schema"
    key: str
    file: str
    src: str | None = None
    css: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    is_entry: bool = False

    @property
    def defaulted(self):
        "True when this entry was synthesised because the manifest had no such key"
        return self.file == self.key


def _first(d, names):
    for name in names:
        if name in d:
            return d[name]
    return None


def _as_list(value, key, errors, entry_key):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        errors[entry_key] = f'{key} must be a list of strings'
        return []
    return list(value)


def _normalise_entry(key, raw, errors):
    if not isinstance(raw, dict):
        errors[key] = 'entry must be an object'
        return None
    file = _first(raw, _ALIASES['file'])
    if not isinstance(file, str) or not file:
        errors[key] = 'missing output file'
        return None
    src = _first(raw, _ALIASES['src'])
    if src is not None and not isinstance(src, str):
        src = None
    is_entry = _first(raw, _ALIASES['is_entry']) or False
    return Entry(
        key=key,
        file=file,
        src=src,
        css=_as_list(_first(raw, _ALIASES['css']), 'css', errors, key),
        imports=_as_list(_first(raw, _ALIASES['imports']), 'imports', errors, key),
        assets=_as_list(_first(raw, _ALIASES['assets']), 'assets', errors, key),
        is_entry=bool(is_entry),
    )


def parse_manifest(raw, errors=None):
    "Normalise a raw manifest mapping into an `AssetIndex`, dropping only bad entries"
    if not isinstance(raw, dict):
        raise ManifestError('manifest root must be an object')
    errors = {} if errors is None else errors
    entries = {}
    for key, raw_entry in raw.items():
        if not isinstance(key, str) or not key:
            errors[repr(key)] = 'entry key must be a non-empty string'
            continue
        entry = _normalise_entry(key, raw_entry, errors)
        if entry is not None:
            entries[key] = entry
    return AssetIndex(entries, errors=errors)


def parse_manifest_text(text, errors=None):
    "Parse manifest JSON text, salvaging complete entries from a truncated document"
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        raw = _salvage_entries(text)
    return parse_manifest(raw, errors=errors)


def _salvage_entries(text):
    "Recover every complete top-level entry from a possibly half-written manifest object"
    decoder = json.JSONDecoder()
    start = text.find('{')
    if start < 0:
        return {}
    pos = start + 1
    salvaged = {}
    n = len(text)
    while pos < n:
        while pos < n and text[pos] in ' \t\r\n,':
            pos += 1
        if pos >= n or text[pos] == '}':
            break
        try:
            key, key_end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            break
        pos = key_end
        while pos < n and text[pos] in ' \t\r\n:':
            pos += 1
        try:
            value, value_end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            break  # the entry being written is incomplete; keep the complete prefix
        if isinstance(key, str):
            salvaged[key] = value
        pos = value_end
    return salvaged


def load_manifest(path, errors=None):
    "Read `path` as JSON and parse it strictly; a broken document raises `ManifestError`"
    try:
        text = Path(path).read_text()
    except OSError as exc:
        raise ManifestError(f'cannot read {path}: {exc}') from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f'invalid JSON in {path}: {exc}') from exc
    index = parse_manifest(raw, errors=errors)
    index.source_path = str(path)
    return index


def load_manifest_lenient(path, errors=None):
    "Read `path` and salvage complete entries if the document itself is half-written"
    try:
        text = Path(path).read_text()
    except OSError as exc:
        raise ManifestError(f'cannot read {path}: {exc}') from exc
    index = parse_manifest_text(text, errors=errors)
    index.source_path = str(path)
    return index


def revision_id(index):
    "Stable content hash of a normalised index, identical on every machine"
    payload = json.dumps(index.to_dict(), sort_keys=True, separators=(',', ':'))
    return hashlib.blake2b(payload.encode(), digest_size=8).hexdigest()


def atomic_write(path, data):
    "Write `data` to `path` via a temp file and `os.replace`, so readers never see a partial file"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{threading.get_ident()}')
    tmp.write_text(data)
    os.replace(tmp, path)


# %% #asset-index
class AssetIndex:
    "In-memory view of one parsed manifest with deterministic dependency traversal"

    def __init__(self, entries=None, errors=None, source_path=None, version=None):
        self.entries = entries or {}
        self.errors = dict(errors or {})
        self.source_path = source_path
        self.version = version

    @classmethod
    def from_dict(cls, data):
        entries = {key: Entry(**value) for key, value in data.get('entries', {}).items()}
        return cls(entries, errors=data.get('errors'), source_path=data.get('source_path'),
                   version=data.get('version'))

    def to_dict(self):
        return {
            'entries': {key: asdict(entry) for key, entry in sorted(self.entries.items())},
            'errors': dict(sorted(self.errors.items())),
            'source_path': self.source_path,
            'version': self.version,
        }

    def get(self, key):
        "Return the entry for `key`, or a default entry when the manifest omits it"
        entry = self.entries.get(key)
        return entry if entry is not None else Entry(key=key, file=key)

    def traverse(self, entry_key):
        "DFS following declared imports; root first, then dependencies in post-order; cycles end"
        root = self.get(entry_key)
        ordered, seen, stack = [], {root.key}, [(root, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                ordered.append(node)
                continue
            stack.append((node, True))
            for dep_key in reversed(node.imports):
                if dep_key in seen:
                    continue
                seen.add(dep_key)
                stack.append((self.get(dep_key), False))
        deps = [node for node in ordered if node.key != root.key]
        return [root, *deps]

    def css_for(self, entry_key):
        "Stylesheet files for `entry_key` and its imports, entry CSS first, deduplicated in order"
        chain = self.traverse(entry_key)
        root, deps = chain[0], chain[1:]
        return list(dict.fromkeys([*root.css, *(path for dep in deps for path in dep.css)]))

    def preloads(self, entry_key):
        "Imported chunk output files in declared dependency order, each emitted once"
        return [dep.file for dep in self.traverse(entry_key)[1:]]


# %% #directory-index
class DirectoryIndex:
    "Persistent snapshot of the files inside a build directory, reloaded without rescanning"

    def __init__(self, root, cache_path=None):
        self.root = Path(root)
        self.cache_path = Path(cache_path) if cache_path else self.root/'.asset-index'/'directory.json'
        self.files = {}
        self.built_at = 0.0

    def scan(self):
        "Walk the build directory once and record each file's relative path and size"
        files = {}
        base = self.root
        if base.exists():
            for dirpath, _, names in os.walk(base):
                rel_dir = Path(dirpath).relative_to(base)
                if '.asset-index' in rel_dir.parts:
                    continue
                for name in names:
                    path = Path(dirpath)/name
                    rel = path.relative_to(base).as_posix()
                    try:
                        files[rel] = path.stat().st_size
                    except OSError:
                        continue
        self.files, self.built_at = files, time.time()
        return self

    def save(self):
        atomic_write(self.cache_path, json.dumps(
            {'root': str(self.root), 'built_at': self.built_at, 'files': self.files}))
        return self

    @classmethod
    def load_or_scan(cls, root, cache_path=None):
        "Load the cached snapshot when present, otherwise scan once and persist it"
        index = cls(root, cache_path)
        try:
            data = json.loads(index.cache_path.read_text())
            if data.get('root') == str(index.root) and isinstance(data.get('files'), dict):
                index.files, index.built_at = data['files'], data.get('built_at', 0.0)
                return index
        except (OSError, json.JSONDecodeError):
            pass
        return index.scan().save()

    def has(self, rel_path):
        return rel_path in self.files

    def __contains__(self, rel_path):
        return self.has(rel_path)

    def __len__(self):
        return len(self.files)


# %% #store
@dataclass
class Revision:
    "One immutable published manifest revision"
    id: str
    version: str | None
    created_at: float
    status: str
    errors: dict
    entry_count: int
    note: str = ''


class AssetIndexStore:
    """Versioned, multi-revision index store on shared storage

    Layout under ``root/.asset-index/``:

    - ``revisions/<id>/manifest.json``  raw manifest as published
    - ``revisions/<id>/index.json``     normalised, machine-independent index
    - ``revisions/<id>/meta.json``      revision metadata
    - ``active``                        single line, the active revision id
    - ``history.json``                  every revision ever published, newest last
    - ``store.lock``                    cross-process publish lock

    ``root`` is the shared index directory; ``build_dir`` is the directory the
    referenced output files are served from (defaults to ``root``). Pointing
    several machines at the same ``root`` (a shared mount or uploaded asset
    volume) makes them share one revision and one history.
    """

    def __init__(self, root, build_dir=None):
        self.root = Path(root)
        self.build_dir = Path(build_dir) if build_dir else self.root
        self.dir = self.root/'.asset-index'
        self.rev_dir = self.dir/'revisions'
        self.active_file = self.dir/'active'
        self.history_file = self.dir/'history.json'
        self.lock_file = self.dir/'store.lock'
        self._dir_index = None
        self._thread_lock = threading.RLock()

    @contextlib.contextmanager
    def _locked(self):
        "Serialise commits across threads in this process and across processes on one filesystem"
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            handle = open(self.lock_file, 'a+')
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()

    def _meta_path(self, rev):
        return self.rev_dir/rev/'meta.json'

    def _index_path(self, rev):
        return self.rev_dir/rev/'index.json'

    def _manifest_path(self, rev):
        return self.rev_dir/rev/'manifest.json'

    def _load_revision(self, rev):
        data = json.loads(self._index_path(rev).read_text())
        return AssetIndex.from_dict(data)

    def active_id(self):
        try:
            return self.active_file.read_text().strip() or None
        except OSError:
            return None

    def active(self):
        "Return the active `AssetIndex`, or `None` before the first successful publish"
        rev = self.active_id()
        return self._load_revision(rev) if rev else None

    def directory_index(self, refresh=False):
        "Snapshot of the build directory; loaded from cache on restart, rescanned when asked"
        cache_path = self.dir/'directory.json'
        if refresh:
            self._dir_index = DirectoryIndex(self.build_dir, cache_path=cache_path).scan().save()
        elif self._dir_index is None:
            self._dir_index = DirectoryIndex.load_or_scan(
                self.build_dir, cache_path=cache_path)
        return self._dir_index

    def health_check(self, index, refresh=False):
        "Return the sorted list of referenced files missing from the build directory snapshot"
        files = self.directory_index(refresh=refresh).files
        missing = []
        for entry in index.entries.values():
            for rel in (entry.file, *entry.css, *entry.assets):
                if rel not in files:
                    missing.append(rel)
        return sorted(set(missing))

    def publish(self, raw_manifest, *, activate=True, note=''):
        """Publish a new revision and, when healthy, atomically activate it

        Returns ``(revision_id, index)``. When the health check fails the new
        revision is marked ``failed``, the previous active revision keeps
        serving, and `ManifestError` is raised.
        """
        index = parse_manifest(raw_manifest)
        index.version = _detect_version(raw_manifest)
        rev = revision_id(index)
        rdir = self.rev_dir/rev
        rdir.mkdir(parents=True, exist_ok=True)
        atomic_write(self._manifest_path(rev), json.dumps(raw_manifest, indent=2))
        atomic_write(self._index_path(rev), json.dumps(index.to_dict(), indent=2))
        missing = self.health_check(index, refresh=True)
        status = 'ready' if not missing else 'failed'
        meta = Revision(id=rev, version=index.version, created_at=time.time(), status=status,
                        errors=dict(index.errors), entry_count=len(index.entries), note=note)
        atomic_write(self._meta_path(rev), json.dumps(asdict(meta), indent=2))
        with self._locked():
            self._append_history(meta)
            if not missing and activate:
                self._set_active(rev)
        if missing:
            raise ManifestError(f'revision {rev} health check failed, missing files: {missing}')
        return rev, index

    def publish_file(self, manifest_path, **kwargs):
        "Publish a manifest read from `manifest_path`"
        raw = json.loads(Path(manifest_path).read_text())
        return self.publish(raw, **kwargs)

    def _set_active(self, rev):
        # Caller holds `_locked`.
        atomic_write(self.active_file, rev)
        meta_path = self._meta_path(rev)
        meta = json.loads(meta_path.read_text())
        meta['status'] = 'active'
        meta['activated_at'] = time.time()
        atomic_write(meta_path, json.dumps(meta, indent=2))

    def activate(self, rev):
        "Atomically point `active` at an existing healthy revision"
        with self._locked():
            if not self._index_path(rev).exists():
                raise ManifestError(f'unknown revision {rev}')
            meta = json.loads(self._meta_path(rev).read_text())
            if meta.get('status') == 'failed':
                raise ManifestError(f'refusing to activate failed revision {rev}')
            self._set_active(rev)
        return rev

    def rollback(self, rev=None):
        "Reactivate a previous healthy revision; defaults to the newest earlier healthy one"
        if rev is None:
            candidates = [meta for meta in reversed(self.history()) if meta['status'] != 'failed']
            if len(candidates) < 2:
                raise ManifestError('no previous healthy revision')
            rev = candidates[1]['id']
        return self.activate(rev)

    def get(self, rev):
        "Load any revision's index, including inactive ones, for inspection"
        return self._load_revision(rev)

    def history(self):
        try:
            return json.loads(self.history_file.read_text())
        except (OSError, json.JSONDecodeError):
            return []

    def _append_history(self, meta):
        # Caller holds `_locked`.
        history = self.history()
        history = [item for item in history if item['id'] != meta.id]
        history.append(asdict(meta))
        atomic_write(self.history_file, json.dumps(history, indent=2))


def _detect_version(raw):
    if not isinstance(raw, dict) or not raw:
        return None
    sample = next(iter(raw.values()))
    if isinstance(sample, dict) and any(key in sample for key in _SCHEMA_V2):
        return 'v2'
    return 'v1'
