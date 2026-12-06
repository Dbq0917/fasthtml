---
title: Vite
description: Vite+ asset headers and development server integration for FastHTML
module: fasthtml.vite
---

Import `add_vite` and `vite_headers` explicitly from `fasthtml.vite` rather than `fasthtml.common`.

```python
from fasthtml.vite import add_vite, vite_headers
```

## Configuring an app

`add_vite` wires a Vite+ project under `<directory>/<dirname>` into a `FastHTML` app.

```python
app = FastHTML()
add_vite(app, directory='.')
```

In production mode (`dev=False`), `add_vite` mounts `<dirname>/dist` at `/<dirname>` with `StaticImmutable` and prepends the asset tags from `.vite/manifest.json` to `app.hdrs` on startup. Pass `build=True` to run `vp run build` before loading the manifest.

The manifest is published through `fasthtml.asset_index.AssetIndexStore`, which writes a normalised, content-addressed revision under the index directory (default `<dirname>/dist/.asset-index/`, override with `index_dir`) and atomically points `active` at it once every referenced output file exists. Every machine pointed at the same shared index directory therefore reads the same revision, a restart reloads the index and directory snapshot from disk instead of rescanning, and a deploy whose health check fails keeps the previous revision serving. Old revisions are retained for inspection or rollback via `AssetIndexStore.rollback`.

In development mode (`dev=True`), `add_vite` runs `vp dev` inside the app lifespan on `127.0.0.1:<port>`, waits up to 10 seconds for the server to listen, injects `/@vite/client` and `/src/<entry_file>` scripts for hot module replacement, and terminates the process on shutdown.

{{< doc add_vite >}}

## Reading manifest tags manually

Use `vite_headers` directly when you manage static serving yourself and only need the stylesheet, entry script, and modulepreload tags from `.vite/manifest.json`.

```python
hdrs = vite_headers('frontend/dist', entry='src/index.js', base='/frontend/')
```

{{< doc vite_headers >}}

`legacy_vite_headers` preserves the original direct manifest-to-tags mapping (read the manifest on every call with a cycle-guarded recursive walk) as a reference; its output matches the store-backed `vite_headers` for the same manifest.

## Index storage and manifest compatibility

The lower-level `fasthtml.asset_index` module powers the store and can be used without the Vite tag rendering:

- `parse_manifest` accepts both the legacy Vite layout (`file`, `css`, `imports`) and the new build-manifest layout (`chunk`, `cssFiles`, `assetPaths`), normalising them onto one entry shape; missing optional fields default to empty lists and a missing entry key resolves to a default entry pointing at the key itself.
- `AssetIndex.traverse` walks dependencies in declared order with an iterative DFS, so import cycles terminate and each chunk is emitted once with deterministic output.
- One corrupt or half-written manifest entry is recorded in `AssetIndex.errors` and skipped while the rest of the site keeps working; a document truncated mid-write is salvaged entry by entry via `parse_manifest_text`, and a document that is not valid JSON raises `ManifestError` from the strict `load_manifest`.
- `AssetIndexStore.publish` writes the new revision beside the old one, runs a health check against a fresh `DirectoryIndex` snapshot, and only then flips the active pointer with an atomic replace under a lock. `rollback` reactivates any earlier healthy revision.
