import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from fasthtml.asset_index import (
    AssetIndex, AssetIndexStore, DirectoryIndex, Entry, ManifestError,
    atomic_write, load_manifest, load_manifest_lenient, parse_manifest,
    parse_manifest_text, revision_id,
)

V1_MANIFEST = {
    'src/index.js': dict(file='assets/index.js', css=['assets/app.css'],
                         imports=['_a.js', '_b.js'], isEntry=True),
    '_a.js': dict(file='assets/a.js', css=['assets/shared.css', 'assets/app.css'],
                  imports=['_shared.js', 'src/index.js']),
    '_b.js': dict(file='assets/b.js', imports=['_shared.js']),
    '_shared.js': dict(file='assets/shared.js', css=['assets/shared.css'], imports=['_a.js']),
    'unused.js': dict(file='assets/unused.js', css=['assets/unused.css']),
}

V2_MANIFEST = {
    'src/index.js': dict(chunk='assets/index.js', source='src/index.js',
                         cssFiles=['assets/app.css'], imports=['_a.js', '_b.js'], entry=True),
    '_a.js': dict(chunk='assets/a.js', cssFiles=['assets/shared.css', 'assets/app.css'],
                  assetPaths=['assets/logo.svg'], imports=['_shared.js', 'src/index.js']),
    '_b.js': dict(chunk='assets/b.js', imports=['_shared.js']),
    '_shared.js': dict(chunk='assets/shared.js', cssFiles=['assets/shared.css'], imports=['_a.js']),
}


def _write_manifest(tmp_path, manifest, name='manifest.json'):
    mdir = tmp_path/'.vite'
    mdir.mkdir(parents=True, exist_ok=True)
    path = mdir/name
    path.write_text(json.dumps(manifest))
    return path


def _materialise(build, manifest):
    for entry in manifest.values():
        if not isinstance(entry, dict):
            continue
        for key in ('file', 'chunk'):
            if key in entry:
                target = build/entry[key]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
        for css in entry.get('css', entry.get('cssFiles', [])):
            target = build/css
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
        for asset in entry.get('assets', entry.get('assetPaths', [])):
            target = build/asset
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()


def test_parse_accepts_legacy_and_new_manifest_layouts():
    v1 = parse_manifest(V1_MANIFEST)
    v2 = parse_manifest(V2_MANIFEST)
    assert v1.entries['src/index.js'].file == 'assets/index.js'
    assert v2.entries['src/index.js'].file == 'assets/index.js'
    assert v2.version is None
    assert v1.get('src/index.js').css == v2.get('src/index.js').css
    assert v2.get('_a.js').assets == ['assets/logo.svg']
    assert v2.get('src/index.js').is_entry is True


def test_missing_optional_fields_get_defaults():
    index = parse_manifest({'x.js': dict(file='assets/x.js')})
    entry = index.get('x.js')
    assert entry.css == [] and entry.imports == [] and entry.assets == []
    assert index.errors == {}


def test_missing_entry_key_resolves_to_default():
    index = parse_manifest(V1_MANIFEST)
    fallback = index.get('missing/thing.js')
    assert isinstance(fallback, Entry)
    assert fallback.defaulted and fallback.file == 'missing/thing.js'


def test_traverse_follows_declared_order_and_terminates_cycles():
    index = parse_manifest(V1_MANIFEST)
    order = [entry.key for entry in index.traverse('src/index.js')]
    assert order == ['src/index.js', '_shared.js', '_a.js', '_b.js']


def test_traverse_is_deterministic_across_instances():
    first = parse_manifest(V1_MANIFEST)
    second = parse_manifest(json.loads(json.dumps(V1_MANIFEST)))
    assert [entry.key for entry in first.traverse('src/index.js')] == \
        [entry.key for entry in second.traverse('src/index.js')]
    assert revision_id(first) == revision_id(second)


def test_self_referential_dependency_does_not_loop():
    index = parse_manifest({'x.js': dict(file='x.out.js', imports=['x.js'])})
    assert [entry.key for entry in index.traverse('x.js')] == ['x.js']


def test_corrupt_entry_is_isolated_not_fatal():
    raw = {
        'good.js': dict(file='assets/good.js', imports=['bad.js', 'half.js']),
        'bad.js': 'not-an-object',
        'half.js': dict(css=['assets/half.css']),
        42: dict(file='nope.js'),
    }
    index = parse_manifest(raw)
    good = index.get('good.js')
    assert good.file == 'assets/good.js'
    assert 'bad.js' in index.errors and 'half.js' in index.errors
    assert set(index.errors) == {'bad.js', 'half.js', repr(42)}
    order = [entry.key for entry in index.traverse('good.js')]
    assert order == ['good.js', 'bad.js', 'half.js']
    assert index.get('half.js').defaulted


def test_load_manifest_raises_on_broken_document(tmp_path):
    path = tmp_path/'manifest.json'
    path.write_text('{"half": ')
    with pytest.raises(ManifestError):
        load_manifest(path)
    with pytest.raises(ManifestError):
        load_manifest(tmp_path/'missing.json')


def test_parse_manifest_text_salvages_complete_entries():
    truncated = (
        '{"src/index.js": {"file": "assets/index.js", "css": ["assets/app.css"], "imports": []},'
        ' "_half": {"file": "assets/half.js", "imports": ['
    )
    index = parse_manifest_text(truncated)
    assert list(index.entries) == ['src/index.js']
    assert index.get('src/index.js').file == 'assets/index.js'
    assert index.errors == {}
    assert parse_manifest_text('not json at all').entries == {}


def test_load_manifest_lenient_recovers_entries(tmp_path):
    path = tmp_path/'.vite'/'manifest.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"a.js": {"file": "assets/a.js"}, "b.js": {"file":')
    index = load_manifest_lenient(path)
    assert index.get('a.js').file == 'assets/a.js'


def test_directory_index_persists_and_reloads_without_rescan(tmp_path):
    build = tmp_path/'dist'
    (build/'assets').mkdir(parents=True)
    (build/'assets'/'a.js').write_text('a')
    (build/'index.html').write_text('html')
    first = DirectoryIndex.load_or_scan(build)
    assert len(first) == 2 and first.has('assets/a.js')
    (build/'assets'/'a.js').unlink()
    second = DirectoryIndex.load_or_scan(build)
    assert second.has('assets/a.js')
    assert second.built_at == first.built_at


def test_directory_index_ignores_its_own_store(tmp_path):
    build = tmp_path/'dist'
    (build/'.asset-index').mkdir(parents=True)
    (build/'.asset-index'/'active').write_text('rev')
    (build/'app.js').write_text('x')
    index = DirectoryIndex.load_or_scan(build)
    assert set(index.files) == {'app.js'}


def test_publish_activates_and_is_shared_across_store_instances(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    rev, index = store.publish(V2_MANIFEST, note='first')
    assert store.active_id() == rev
    assert 'assets/index.js' in store.directory_index().files
    other = AssetIndexStore(build, build_dir=build)
    shared = other.active()
    assert shared is not None and shared.get('src/index.js').file == 'assets/index.js'
    assert revision_id(shared) == rev
    assert (build/'.asset-index'/'revisions'/rev/'manifest.json').exists()


def test_unhealthy_publish_keeps_previous_revision_serving(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    first_rev, _ = store.publish(V2_MANIFEST)
    broken = json.loads(json.dumps(V2_MANIFEST))
    broken['src/index.js']['chunk'] = 'assets/gone.js'
    with pytest.raises(ManifestError):
        store.publish(broken, note='broken')
    assert store.active_id() == first_rev
    assert store.active().get('src/index.js').file == 'assets/index.js'


def test_failed_revision_cannot_be_activated(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    good_rev, _ = store.publish(V2_MANIFEST)
    broken = json.loads(json.dumps(V2_MANIFEST))
    broken['src/index.js']['chunk'] = 'assets/gone.js'
    with pytest.raises(ManifestError):
        store.publish(broken)
    failed = [meta for meta in store.history() if meta['status'] == 'failed'][0]['id']
    with pytest.raises(ManifestError):
        store.activate(failed)
    assert store.active_id() == good_rev


def test_rollback_reactivates_older_revision(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    first, _ = store.publish(V2_MANIFEST)
    second_manifest = json.loads(json.dumps(V2_MANIFEST))
    second_manifest['_b.js']['chunk'] = 'assets/b-v2.js'
    (build/'assets'/'b-v2.js').touch()
    second, _ = store.publish(second_manifest)
    assert store.active_id() == second
    assert store.rollback(first) == first
    assert store.active_id() == first
    assert store.get(second).get('_b.js').file == 'assets/b-v2.js'


def test_history_keeps_every_old_revision(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    first, _ = store.publish(V2_MANIFEST)
    changed = json.loads(json.dumps(V2_MANIFEST))
    changed['_b.js']['chunk'] = 'assets/b-v2.js'
    (build/'assets'/'b-v2.js').touch()
    second, _ = store.publish(changed)
    ids = [meta['id'] for meta in store.history()]
    assert ids == [first, second]
    assert store.get(first).get('_b.js').file == 'assets/b.js'


def test_republish_same_content_reuses_revision_id(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V1_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    first, _ = store.publish(V1_MANIFEST)
    second, _ = store.publish(json.loads(json.dumps(V1_MANIFEST)))
    assert first == second
    assert len(store.history()) == 1


def test_health_check_uses_persisted_directory_snapshot(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    store.publish(V2_MANIFEST)
    (build/'assets'/'index.js').unlink()
    reloaded = AssetIndexStore(build, build_dir=build)
    assert reloaded.health_check(reloaded.active()) == []
    assert reloaded.health_check(reloaded.active(), refresh=True) == ['assets/index.js']


def test_concurrent_publishers_keep_history_and_active_consistent(tmp_path):
    build = tmp_path/'dist'
    _materialise(build, V2_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    store.publish(V2_MANIFEST)

    def publish_one(index):
        manifest = json.loads(json.dumps(V2_MANIFEST))
        chunk = f'assets/b-{index}.js'
        manifest['_b.js']['chunk'] = chunk
        (build/chunk).parent.mkdir(parents=True, exist_ok=True)
        (build/chunk).touch()
        local = AssetIndexStore(build, build_dir=build)
        rev, _ = local.publish(manifest, note=f'worker-{index}')
        return rev

    with ThreadPoolExecutor(max_workers=8) as pool:
        revs = list(pool.map(publish_one, range(12)))
    assert len(set(revs)) == 12
    history = store.history()
    assert len(history) == 13
    assert all(isinstance(meta['id'], str) for meta in history)
    assert store.active_id() in {meta['id'] for meta in history}
    # The history file must still be valid JSON after interleaved read-modify-writes.
    assert json.loads((build/'.asset-index'/'history.json').read_text())


def test_publish_file_end_to_end_with_vite_headers(tmp_path):
    from fasthtml.vite import vite_headers
    build = tmp_path/'dist'
    _materialise(build, V1_MANIFEST)
    _write_manifest(build, V1_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    store.publish_file(build/'.vite'/'manifest.json')
    tags = [(tag.tag, tag.attrs) for tag in vite_headers(build, base='/frontend/', store=store)]
    assert tags == [
        ('link', {'rel': 'stylesheet', 'href': '/frontend/assets/app.css'}),
        ('link', {'rel': 'stylesheet', 'href': '/frontend/assets/shared.css'}),
        ('script', {'type': 'module', 'src': '/frontend/assets/index.js'}),
        ('link', {'rel': 'modulepreload', 'href': '/frontend/assets/shared.js'}),
        ('link', {'rel': 'modulepreload', 'href': '/frontend/assets/a.js'}),
        ('link', {'rel': 'modulepreload', 'href': '/frontend/assets/b.js'}),
    ]


def test_vite_headers_reads_active_revision_before_manifest(tmp_path):
    from fasthtml.vite import vite_headers
    build = tmp_path/'dist'
    _materialise(build, V1_MANIFEST)
    store = AssetIndexStore(build, build_dir=build)
    store.publish(V1_MANIFEST)
    (build/'.vite').mkdir(exist_ok=True)
    (build/'.vite'/'manifest.json').write_text('{"broken": ')
    tags = vite_headers(build, base='/', store=store)
    script = next(tag for tag in tags if tag.tag == 'script')
    assert script.attrs['src'] == '/assets/index.js'


def test_vite_headers_salvages_half_written_manifest(tmp_path):
    from fasthtml.vite import vite_headers
    build = tmp_path/'dist'
    mdir = build/'.vite'
    mdir.mkdir(parents=True)
    (build/'assets').mkdir(parents=True)
    (build/'assets'/'index.js').write_text('// chunk')
    (mdir/'manifest.json').write_text(
        '{"src/index.js": {"file": "assets/index.js", "imports": []},'
        ' "_half": {"file": "assets/half.js", "imports": ['
    )
    tags = vite_headers(build, base='/')
    script = next(tag for tag in tags if tag.tag == 'script')
    assert script.attrs['src'] == '/assets/index.js'


def test_legacy_vite_headers_parity_with_new_mapping(tmp_path):
    from fasthtml.vite import legacy_vite_headers, vite_headers
    build = tmp_path/'dist'
    _write_manifest(build, V1_MANIFEST)
    legacy = [(tag.tag, tag.attrs) for tag in legacy_vite_headers(build, base='/frontend/')]
    current = [(tag.tag, tag.attrs) for tag in vite_headers(build, base='/frontend/')]
    assert legacy == current
    assert legacy == [
        ('link', {'rel': 'stylesheet', 'href': '/frontend/assets/app.css'}),
        ('link', {'rel': 'stylesheet', 'href': '/frontend/assets/shared.css'}),
        ('script', {'type': 'module', 'src': '/frontend/assets/index.js'}),
        ('link', {'rel': 'modulepreload', 'href': '/frontend/assets/shared.js'}),
        ('link', {'rel': 'modulepreload', 'href': '/frontend/assets/a.js'}),
        ('link', {'rel': 'modulepreload', 'href': '/frontend/assets/b.js'}),
    ]


def test_asset_index_roundtrip(tmp_path):
    index = parse_manifest(V2_MANIFEST)
    restored = AssetIndex.from_dict(index.to_dict())
    assert revision_id(restored) == revision_id(index)
    assert restored.get('_a.js').assets == ['assets/logo.svg']


def test_atomic_write_never_leaves_partial(tmp_path):
    target = tmp_path/'nested'/'file.json'
    atomic_write(target, '{"ok": true}')
    assert target.read_text() == '{"ok": true}'
    assert not list(target.parent.glob('.*.tmp.*'))


def _vite_project(tmp_path, manifest):
    project = tmp_path/'proj'
    dist = project/'frontend'/'dist'
    _materialise(dist, manifest)
    _write_manifest(dist, manifest)
    return project, dist


def test_add_vite_startup_publishes_and_serves_files(tmp_path):
    from fasthtml.common import FastHTML
    from fasthtml.vite import add_vite
    from starlette.testclient import TestClient

    project, dist = _vite_project(tmp_path, V1_MANIFEST)
    app = FastHTML(sess_cls=None)
    add_vite(app, directory=str(project), dirname='frontend')
    with TestClient(app) as client:
        hrefs = [tag.attrs.get('href') for tag in app.hdrs if tag.tag == 'link']
        srcs = [tag.attrs.get('src') for tag in app.hdrs if tag.tag == 'script']
        assert '/frontend/assets/app.css' in hrefs
        assert '/frontend/assets/shared.css' in hrefs
        assert '/frontend/assets/index.js' in srcs
        response = client.get('/frontend/assets/index.js')
        assert response.status_code == 200
        assert response.text == '' or response.status_code == 200
        css = client.get('/frontend/assets/app.css')
        assert css.status_code == 200
        assert css.headers['cache-control'].endswith('immutable')
    assert (dist/'.asset-index'/'active').read_text()


def test_add_vite_broken_new_manifest_keeps_last_good_revision(tmp_path):
    from fasthtml.common import FastHTML
    from fasthtml.vite import add_vite

    project, dist = _vite_project(tmp_path, V1_MANIFEST)
    app = FastHTML(sess_cls=None)
    add_vite(app, directory=str(project), dirname='frontend')
    startup = app.lifespan.startup[-1]

    startup()
    good_scripts = [tag.attrs.get('src') for tag in app.hdrs if tag.tag == 'script']
    assert '/frontend/assets/index.js' in good_scripts

    (dist/'.vite'/'manifest.json').write_text('{"src/index.js": ')
    startup()  # must not raise: the previous active revision stays in service
    web_scripts = [tag.attrs.get('src') for tag in app.hdrs
                   if tag.tag == 'script' and str(tag.attrs.get('src', '')).startswith('/frontend/')]
    assert '/frontend/assets/index.js' in web_scripts
    assert (dist/'.asset-index'/'active').read_text()


def test_add_vite_index_dir_can_live_outside_dist(tmp_path):
    from fasthtml.common import FastHTML
    from fasthtml.vite import add_vite

    project, dist = _vite_project(tmp_path, V1_MANIFEST)
    index_dir = tmp_path/'shared-index'
    app = FastHTML(sess_cls=None)
    add_vite(app, directory=str(project), dirname='frontend', index_dir=str(index_dir))
    app.lifespan.startup[-1]()
    assert (index_dir/'.asset-index'/'active').exists()
    assert not (dist/'.asset-index').exists()
