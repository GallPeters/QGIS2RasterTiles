# Development

## Layout

| Path | Contents |
|---|---|
| `__init__.py`, `metadata.txt`, `defaults.json`, `icon.*` | plugin root (the repository root is the plugin folder) |
| `src/algorithm.py` | *Generate XYZ tiles (GPKG) - full speed* |
| `src/merge_algorithm.py`, `src/merger.py` | *Merge XYZ tiles (GPKG)* |
| `src/field_analysis.py` | fields a layer's style uses |
| `src/builtin_alg.py` | finds `native:tilesxyzgpkg`, reads and checks `defaults.json` |
| `src/qgis_process.py` | runs `qgis_process` at normal priority (progress, cancel, CPU limit) |
| `src/parallel.py`, `src/partition.py`, `src/tile_grid.py`, `src/occupancy_scan.py`, `src/job_runner.py`, `src/sysload.py` | the *Parallel workers* method: occupancy, plan, verification, adaptive process pool |
| `src/run_log.py` | log panel messages and `log.txt` |
| `src/scale_visibility.py` | scale ranges of the styles, metatile scales from `QgsMapSettings`, symbol extent buffers |
| `tests/` | QGIS and plain-Python tests, integration comparisons |
| `tools/build_release.py` | builds `releases/QGIS2RasterTiles-<version>.zip` |

## Steps (`src/algorithm.py`)

1. **Package Layers** (`native:package`): visible vector layers, in render order, to one GeoPackage in `TARGET_CRS`; layer filters applied; styles saved. Feature counts are checked against the layers.
2. **Copy the project** to the temp folder (absolute paths) without changing the open project.
3. **Point the copy's layers** to the packaged tables (`setDataSource`, style kept). The copy is read without resolving its original sources, so the original data is not opened again.
4. **Remove filters**, joins and virtual fields: their values are real columns in the package.
5. **Remove unused fields** from the package (`field_analysis.py`).
6. **Run the built-in tool** on the copy at normal priority, with the `defaults.json` values and the user's extent and zooms:
   - *Built-in tool*: one `qgis_process`.
   - *Parallel workers* (`parallel.py`): two probe jobs measure the job start-up and the cost of an empty metatile; the plan has full-extent jobs for cheap low zooms and, per zoom, rectangles of the single run's own metatiles where there are features. `verify_plan` proves every metatile is in exactly one job and every job extent selects exactly its tiles; `verify_parts` checks each part after rendering; the merge must find zero duplicates; the result is left in WAL journal mode with a `last_change` without fractions of a second, as the built-in tool writes it, and must open in GDAL with every zoom in its tile matrix.

**What can be skipped (exactly):** QGIS draws a layer in a metatile only if the metatile's scale (from its own `QgsMapSettings`: extent, output size, DPI, CRS, ellipsoid, the project's scale method, as in the built-in `mapSettingsForTile`) is inside the layer's, a renderer rule's or a label setting's scale range, and only features intersecting the metatile grown by the largest symbol *extent buffer* (`QgsFeatureRenderer::modifyRequestExtent`). `scale_visibility.py` reads both from the styles (`drawable_scale_ranges`, `symbol_reach`; anything unknown counts as "may draw everywhere") and `parallel.py` drops zooms and metatile rows outside every range (5 % margin) and uses the extent buffer plus 1 pixel as the occupancy margin: QGIS fetches, per metatile, only the features whose geometry intersects the metatile (checked: the OGR provider tests the geometry, not its bounding box), so symbols and labels of other features are never drawn there. Heatmaps widen the request by their radius and, like inverted polygons and non-vector layers, turn empty-area skipping off. Each run of skipped zooms gets one `expect_empty` job (one tile) that writes the zooms' tile matrix rows as the built-in tool does and must produce no tile.

The built-in tool anchors metatiles at the first tile of the requested range at every zoom, so partitioned jobs cover one zoom each and start on the single run's metatile origins: tiles are identical to one run.

Hidden layers are removed from the copy; visible non-vector layers keep their original source.

## Tests

Plain Python:

    python -m unittest discover -s tests -p "test_[mpst]*.py"

QGIS, on Windows with OSGeo4W:

    cd tests
    python-qgis-dev.bat -m unittest test_qgis_components -v

Plugin vs built-in (tile bytes, file structure, timing, priority of the rendering process; `--visible-from 10000` makes the low zooms empty):

    python-qgis-dev.bat tests/integration_compare.py --zmin 12 --zmax 19 --method 0
    python-qgis-dev.bat tests/integration_compare.py --zmin 12 --zmax 19 --method 1
    python-qgis-dev.bat tests/integration_compare.py --zmin 12 --zmax 18 --method 1 --metatile 16
    python-qgis-dev.bat tests/integration_compare.py --zmin 10 --zmax 16 --method 1 --visible-from 10000
    python-qgis-dev.bat tests/integration_compare.py --zmin 10 --zmax 16 --method 1 --rules-visible-from 10000
    python-qgis-dev.bat tests/integration_merge.py

## Release

Bump `version` and `changelog` in `metadata.txt`, then run:

    python tools/build_release.py

Upload the zip from `releases/` to plugins.qgis.org.
