"""Vite+ asset headers and development server integration for FastHTML

Import explicitly from `fasthtml.vite` rather than `fasthtml.common`. Production apps mount a built `dist/` directory and inject hashed asset tags from `.vite/manifest.json`. Pass `build=True` to run `vp run build` on startup before loading the manifest. Development mode (`dev=True`) runs `vp dev` inside the application lifespan for hot module replacement.

Production manifests are parsed by `fasthtml.asset_index` into a shared,
persistent, version-tolerant store: every machine reads the same revision, a
restart reloads the index and directory snapshot from disk without rescanning,
both legacy and new manifest layouts are accepted (missing fields fall back to
defaults), dependency cycles terminate in declared order, one corrupt entry
is isolated (and a half-written document is salvaged entry by entry), and a
new revision is only activated once its health check passes so a failed
deploy keeps the previous revision serving. The previous `vite_headers`
calling convention and tag order are preserved for the old direct mapping.

```python
from fasthtml.common import FastHTML
from fasthtml.vite import add_vite, vite_headers

app = FastHTML()
add_vite(app, directory='.')
```
"""

__all__ = ['vite_headers', 'legacy_vite_headers', 'add_vite']

import asyncio
import json
import logging
import subprocess
from pathlib import Path

from .asset_index import (
    AssetIndexStore,
    ManifestError,
    load_manifest,
    load_manifest_lenient,
)
from .components import Link, Script
from .core import FastHTML, StaticImmutable

logger = logging.getLogger('fasthtml.vite')


def _url(path, base):
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def _tags(index, entry, base):
    "Render stylesheet, entry script, and preload tags from a normalised index"
    chain = index.traverse(entry)
    root, deps = chain[0], chain[1:]
    css = dict.fromkeys([*root.css, *(path for dep in deps for path in dep.css)])
    return [
        *(Link(rel='stylesheet', href=_url(path, base)) for path in css),
        Script(type='module', src=_url(root.file, base)),
        *(Link(rel='modulepreload', href=_url(dep.file, base)) for dep in deps),
    ]


def _read_index(outdir):
    "Load the manifest strictly, then salvage complete entries from a truncated file"
    manifest_path = Path(outdir)/'.vite/manifest.json'
    try:
        return load_manifest(manifest_path)
    except ManifestError as exc:
        logger.warning('Strict manifest read failed (%s); salvaging complete entries', exc)
        return load_manifest_lenient(manifest_path)


def legacy_vite_headers(
    outdir,  # Build directory containing `.vite/manifest.json`
    entry='src/index.js',  # Entry key in the Vite manifest
    base='/',  # Public URL prefix, matching Vite's build `base`
):
    """Original direct manifest-to-tags mapping, kept for reference and parity checks.

    This is the pre-index implementation: it reads `.vite/manifest.json` on
    every call and walks `imports` with a cycle-guarded recursive DFS. New
    code should use `vite_headers` (backed by `fasthtml.asset_index`); this
    function remains unchanged so the old build-artifact relationship can
    still be reviewed and compared.
    """
    manifest = json.loads((Path(outdir)/'.vite/manifest.json').read_text())

    def _imported(name, seen):
        for imp in manifest[name].get('imports', []):
            if imp in seen:
                continue
            seen.add(imp)
            yield from _imported(imp, seen)
            yield manifest[imp]

    entry_chunk = manifest[entry]
    imported = list(_imported(entry, {entry}))
    css = dict.fromkeys([*entry_chunk.get('css', []),
                         *(path for chunk in imported for path in chunk.get('css', []))])
    return [
        *(Link(rel='stylesheet', href=_url(path, base)) for path in css),
        Script(type='module', src=_url(entry_chunk['file'], base)),
        *(Link(rel='modulepreload', href=_url(chunk['file'], base)) for chunk in imported),
    ]


def vite_headers(
    outdir,  # Build directory containing `.vite/manifest.json`
    entry='src/index.js',  # Entry key in the Vite manifest
    base='/',  # Public URL prefix, matching Vite's build `base`
    store=None,  # Optional `AssetIndexStore` to read the active revision from
):
    "Read a Vite manifest and return its stylesheets, entry script, and module preloads."
    if store is not None:
        active = store.active()
        if active is not None:
            return _tags(active, entry, base)
    index = _read_index(outdir)
    return _tags(index, entry, base)


def add_vite(
    app: FastHTML,  # FastHTML application to configure
    entry_file='index.js',  # Entry filename under `<dirname>/src/`
    dirname='frontend',  # Subdirectory holding the Vite project, also used as URL prefix
    directory='.',  # Base directory containing `dirname`
    dev=False,  # Own a localhost `vp dev` server with hot module replacement
    port=5173,  # Port for the `vp dev` server when `dev=True`
    build=False,  # Run `vp run build` on startup before loading the manifest
    index_dir=None,  # Shared index store root; defaults to the built `dist/` directory
):
    "Configure a FastHTML app to serve Vite+ assets or own a localhost `vp dev` server."
    pwd = Path(directory).resolve()/dirname
    if dev:
        url = f'http://127.0.0.1:{port}/{dirname}'
        previous = app.router.lifespan_context

        async def lifespan(app):
            proc = await asyncio.create_subprocess_exec(
                'vp', 'dev', '--host', '127.0.0.1', '--port', str(port), '--strictPort',
                '--base', f'/{dirname}/', '--logLevel', 'warn', cwd=pwd)
            try:
                async with asyncio.timeout(10):
                    while True:
                        if proc.returncode is not None:
                            raise RuntimeError(f'Vite exited with status {proc.returncode}')
                        try:
                            _, writer = await asyncio.open_connection('127.0.0.1', port)
                            writer.close()
                            await writer.wait_closed()
                            break
                        except OSError:
                            await asyncio.sleep(0.05)
                app.hdrs[0:0] = [Script(type='module', src=f'{url}/@vite/client'),
                    Script(type='module', src=f'{url}/src/{entry_file}')]
                async with previous(app) as state:
                    yield state
            finally:
                if proc.returncode is None:
                    proc.terminate()
                await proc.wait()

        app.set_lifespan(lifespan)
        return
    outdir = pwd/'dist'
    app.mount(f'/{dirname}', app=StaticImmutable(directory=outdir, check_dir=False), name=dirname)

    @app.startup
    def _():
        if build:
            subprocess.run(['vp', 'run', 'build'], cwd=pwd, check=True)
        entry = f'src/{entry_file}'
        store_root = Path(index_dir) if index_dir is not None else outdir
        store = AssetIndexStore(store_root, build_dir=outdir)
        store.directory_index()
        try:
            _rev, index = store.publish_file(outdir/'.vite/manifest.json', note='startup')
            app.hdrs[0:0] = _tags(index, entry, f'/{dirname}/')
        except (OSError, json.JSONDecodeError, ManifestError):
            # New revision did not come up healthy: keep serving the last good one.
            previous = store.active()
            if previous is None:
                raise
            logger.warning('New asset index failed to publish; keeping active revision %s',
                           store.active_id())
            app.hdrs[0:0] = _tags(previous, entry, f'/{dirname}/')
