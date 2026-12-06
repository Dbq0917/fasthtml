---
title: Asset Index
description: Shared, persistent, version-tolerant index for built static assets
module: fasthtml.asset_index
---

`fasthtml.asset_index` keeps a built asset directory's manifest in a shared on-disk store so every machine serves the same revision, restarts reload without rescanning, and deploys switch atomically only after a health check passes.

```python
from fasthtml.asset_index import AssetIndexStore
```

## Publishing and activating revisions

`AssetIndexStore` writes each normalised manifest as a content-addressed revision under `<root>/.asset-index/revisions/<id>/`, keeps the raw manifest and normalised index alongside each other, and points the `active` file at the healthy revision with an atomic replace under a cross-process lock. Failed revisions stay on disk marked `failed` but never become active; earlier revisions remain available for `rollback`.

```python
store = AssetIndexStore('frontend/dist', build_dir='frontend/dist')
rev, index = store.publish_file('frontend/dist/.vite/manifest.json')
```

Point the store `root` at a shared upload/asset volume (or pass `index_dir` to `add_vite`) so several machines and worker processes read and publish the same revision. The `DirectoryIndex` snapshot under `<root>/.asset-index/directory.json` records the build directory contents once and is reloaded on restart, so the first requests after a restart do not scan the whole tree; `health_check(refresh=True)` rescans at publish time.

{{< doc AssetIndexStore >}}

## Manifest compatibility and fault isolation

`parse_manifest` accepts both the legacy Vite layout (`file`, `css`, `imports`) and the new build-manifest layout (`chunk`, `cssFiles`, `assetPaths`), normalising them onto one entry shape. Missing optional fields default to empty lists, a missing entry key resolves to a default entry, and one corrupt entry is recorded in `AssetIndex.errors` and skipped instead of breaking the whole site. `parse_manifest_text` (and `load_manifest_lenient`) salvage every complete entry from a manifest truncated mid-write.

{{< doc parse_manifest >}}

{{< doc parse_manifest_text >}}

{{< doc load_manifest >}}

## Dependency ordering

`AssetIndex.traverse` performs an iterative DFS following declared `imports`, returning the entry first and its dependencies afterwards in deterministic post-order, so import cycles terminate, every chunk appears once, and the order is identical across machines and restarts.

{{< doc AssetIndex >}}

{{< doc DirectoryIndex >}}

{{< doc Entry >}}

{{< doc Revision >}}

{{< doc revision_id >}}

{{< doc atomic_write >}}
