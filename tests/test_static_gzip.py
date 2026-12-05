import gzip, os, struct, time
from pathlib import Path
from fasthtml.common import fast_app
from starlette.testclient import TestClient

CSS = "body { color: red; }\n" * 100  # Compressible and over the min size
PNG = bytes(range(256)) * 4

def make_app(tmp_path):
    (tmp_path / 'style.css').write_text(CSS)
    (tmp_path / 'tiny.css').write_text('x')
    (tmp_path / 'img.png').write_bytes(PNG)
    app, rt = fast_app(static_path=str(tmp_path))
    return TestClient(app)

def test_gzip_when_accepted(tmp_path):
    cli = make_app(tmp_path)
    r = cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    assert r.status_code == 200
    assert r.headers['content-encoding'] == 'gzip'
    assert r.headers['vary'] == 'Accept-Encoding'
    assert r.headers['etag'].endswith('-gz"')
    assert int(r.headers['content-length']) < len(CSS)
    assert r.text == CSS  # httpx decompresses; a corrupt body would fail here

def test_plain_when_not_accepted(tmp_path):
    cli = make_app(tmp_path)
    r = cli.get('/style.css', headers={'accept-encoding': 'identity'})
    assert r.status_code == 200
    assert 'content-encoding' not in r.headers
    assert r.headers['vary'] == 'Accept-Encoding'
    assert r.headers['etag'].endswith('"') and '-gz"' not in r.headers['etag']
    assert r.text == CSS
    assert int(r.headers['content-length']) == len(CSS)

def test_binary_untouched(tmp_path):
    cli = make_app(tmp_path)
    r = cli.get('/img.png', headers={'accept-encoding': 'gzip'})
    assert 'content-encoding' not in r.headers
    assert 'vary' not in r.headers
    assert r.content == PNG

def test_small_file_untouched(tmp_path):
    cli = make_app(tmp_path)
    r = cli.get('/tiny.css', headers={'accept-encoding': 'gzip'})
    assert 'content-encoding' not in r.headers
    assert r.text == 'x'

def test_head_matches_get(tmp_path):
    cli = make_app(tmp_path)
    g = cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    h = cli.head('/style.css', headers={'accept-encoding': 'gzip'})
    assert h.headers['content-encoding'] == 'gzip'
    for k in ('content-length', 'etag', 'last-modified', 'content-type'):
        assert h.headers[k] == g.headers[k]
    assert not h.content

def test_range_unchanged(tmp_path):
    cli = make_app(tmp_path)
    r = cli.get('/style.css', headers={'accept-encoding': 'gzip', 'range': 'bytes=10-29'})
    assert r.status_code == 206
    assert 'content-encoding' not in r.headers
    assert r.headers['content-range'] == f'bytes 10-29/{len(CSS)}'
    assert r.content == CSS.encode()[10:30]

def test_cache_shared_and_reused(tmp_path):
    cli = make_app(tmp_path)
    cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    caches = list(tmp_path.glob('style.css.*.fhgz'))
    assert len(caches) == 1
    mtime = caches[0].stat().st_mtime_ns
    cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    assert caches[0].stat().st_mtime_ns == mtime  # Reused, not recompressed

def test_corrupt_cache_regenerated(tmp_path):
    cli = make_app(tmp_path)
    cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    cache = next(tmp_path.glob('style.css.*.fhgz'))
    cache.write_bytes(b'garbage, not gzip')
    r = cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    assert r.headers['content-encoding'] == 'gzip'
    assert r.text == CSS
    assert gzip.decompress(cache.read_bytes()).decode() == CSS  # Healed on disk too

def test_source_change_new_cache(tmp_path):
    cli = make_app(tmp_path)
    cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    old = next(tmp_path.glob('style.css.*.fhgz'))
    time.sleep(0.01)
    (tmp_path / 'style.css').write_text(CSS + "a { b: c; }\n" * 50)
    r = cli.get('/style.css', headers={'accept-encoding': 'gzip'})
    assert r.text == CSS + "a { b: c; }\n" * 50
    caches = list(tmp_path.glob('style.css.*.fhgz'))
    assert len(caches) == 1 and caches[0] != old  # Stale cache cleaned up

def test_concurrent_processes_share(tmp_path):
    make_app(tmp_path)
    import multiprocessing
    qs = [multiprocessing.Queue() for _ in range(4)]
    ps = [multiprocessing.Process(target=_worker, args=(q, str(tmp_path))) for q in qs]
    for p in ps: p.start()
    results = [q.get(timeout=30) for q in qs]
    for p in ps: p.join()
    assert len(set(results)) == 1  # All processes share one cache file
    assert gzip.decompress(Path(results[0]).read_bytes()).decode() == CSS

def _worker(q, d):
    from fasthtml.core import _gzip_cache
    q.put(str(_gzip_cache(Path(d) / 'style.css')))
