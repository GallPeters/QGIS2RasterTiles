# Development

## Layout

| Path | Contents |
|---|---|
| `__init__.py`, `metadata.txt`, `defaults.json`, `icon.*` | plugin root (the repository root is the plugin folder) |
| `src/algorithm.py` | *Generate XYZ tiles (GPKG) - full speed* |
| `src/merge_algorithm.py`, `src/merger.py` | *Merge XYZ tiles (GPKG)* |
| `src/builtin_alg.py` | finds `native:tilesxyzgpkg`, reads and checks `defaults.json` |
| `src/qgis_process.py` | runs `qgis_process` at normal priority (progress, cancel, CPU limit) |
| `src/parallel.py`, `src/partition.py`, `src/tile_grid.py`, `src/occupancy_scan.py`, `src/job_runner.py`, `src/sysload.py` | the *Parallel workers* method: occupancy, plan, verification, adaptive process pool |
| `src/run_log.py` | log panel messages and `log.txt` |
| `src/scale_visibility.py` | scale ranges of the styles, metatile scales from `QgsMapSettings`, symbol extent buffers |
| `tests/` | QGIS and plain-Python tests, integration comparisons |
| `tools/build_release.py` | builds `releases/QGIS2RasterTiles-<version>.zip` |

## Steps (`src/algorithm.py`)

1. **Copy the project** to the temp folder (absolute paths; `.qgs` with *Local copy*) without changing the open project. Unsaved edits are refused (`check_readable`); temporary layers only with *Original data*.
2. **Layer data, *Local copy*** (`local_copy.py`, default): the visible vector layers and, recursively, the layers they join are read once through their data provider's feature source (created in the main thread, read in the worker thread; the provider applies the layer filter) and written with `QgsVectorFileWriter` to `data/layerN.gpkg` (table `data`) in the layer's CRS, not reprojected. Feature ids are kept in the GeoPackage fid column (a GeoPackage source's `fid` field is copied; other sources get a new `fid` column, `fid_1`… when a field already has that name), so auxiliary storage and fid-based expressions keep working. Only features intersecting `drawn_area` are copied: the tile range of the lowest requested zoom where the layer is drawn (`_first_drawn_zoom`: its scale ranges against QGIS's scale of each metatile row; metatiles are clipped to the range, and it covers every higher zoom's) grown by the layer's symbol extent buffer + 2 px; a layer that no requested zoom draws gets an empty copy (fields only); joined layers, unbounded renderers and unknown reach copy everything. `point_project_to_copies` then rewrites only `<datasource>`/`<provider>` of these layers (and the layer tree's `source`/`providerKey`) in the `.qgs`. The parallel scan reads the copies.
   With *Original data*, layers whose data provider is written in Python (`type(layer.dataProvider()).__module__` is a plugin package) are refused unless `qgis_process` starts that plugin (`check_providers`: `hasProcessingProvider=yes` and `initProcessing()`, as `qgis.utils.startProcessingPlugin` requires); otherwise every worker would draw nothing and still succeed. After rendering, `check_drawn` fails the run when all parts are empty although the plan has features.
   **Project functions** (`project_functions.py`): the QGIS window runs a trusted project's `ExpressionFunctions/pythonCode`; `qgis_process` never does, so symbols, labels or geometry generators calling them drew nothing. When the functions are registered here, the code is written to `project_functions.py` in the temp folder and its path passed in `QGIS2RASTERTILES_PROJECT_FUNCTIONS` to every `qgis_process` (`qgis_process.set_environment`); this plugin's `initProcessing` (started by `qgis_process`: `hasProcessingProvider=yes`) runs it in a module kept in `sys.modules` (the registered function objects must stay alive) before the project is read.
3. **Run the built-in tool** on the copy at normal priority, with the `defaults.json` values and the user's extent and zooms:
   - *Built-in tool*: one `qgis_process`.
   - *Parallel workers* (`parallel.py`): the layers are scanned as the renderer reads them (`QgsVectorLayerFeatureSource`, filter applied, geometries in `TARGET_CRS`); two probe jobs measure the job start-up and the cost of an empty metatile; the plan has full-extent jobs for cheap low zooms and, per zoom, rectangles of the single run's own metatiles where there are features. `verify_plan` proves every metatile is in exactly one job and every job extent selects exactly its tiles; `verify_parts` checks each part after rendering; the merge must find zero duplicates; the result is left in WAL journal mode with a `last_change` without fractions of a second, as the built-in tool writes it, and must open in GDAL with every zoom in its tile matrix.

**Local copy vs original data:** QGIS reads the features of a metatile through the layer's spatial index, and the order it returns them in decides which overlapping symbol is on top and which label wins. A rebuilt copy of the data (Package Layers, versions up to 0.9) has a new index and returns another order: on a project with dense buildings 424 of 1,246 tiles differed from the built-in tool's, also with one single built-in run on the package. With the layers' own data the tiles are identical (`integration_compare.py --project --layer-data 1`). *Local copy* is still the default (user decision, 0.11): the workers must not read a production database (dozens of processes with parallel sessions each), layers from Python providers (e.g. ST Geometry) do not exist in `qgis_process`, and some providers have no fixed read order anyway (ST Geometry reads with parallel Oracle sessions). Parallel and single runs on the same copy are identical.

**What can be skipped (exactly):** QGIS draws a layer in a metatile only if the metatile's scale (from its own `QgsMapSettings`: extent, output size, DPI, CRS, ellipsoid, the project's scale method, as in the built-in `mapSettingsForTile`) is inside the layer's, a renderer rule's or a label setting's scale range, and only features intersecting the metatile grown by the largest symbol *extent buffer* (`QgsFeatureRenderer::modifyRequestExtent`). `scale_visibility.py` reads both from the styles (`drawable_scale_ranges`, `symbol_reach`; anything unknown counts as "may draw everywhere") and `parallel.py` drops zooms and metatile rows outside every range (5 % margin) and uses the extent buffer plus 1 pixel as the occupancy margin: QGIS fetches, per metatile, only the features whose geometry intersects the metatile (checked: the OGR provider tests the geometry, not its bounding box), so symbols and labels of other features are never drawn there. Heatmaps widen the request by their radius and, like inverted polygons and non-vector layers, turn empty-area skipping off. Each run of skipped zooms gets one `expect_empty` job (one tile) that writes the zooms' tile matrix rows as the built-in tool does and must produce no tile.

The built-in tool anchors metatiles at the first tile of the requested range at every zoom, so partitioned jobs cover one zoom each and start on the single run's metatile origins: tiles are identical to one run.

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
    python-qgis-dev.bat tests/integration_compare.py --zmin 12 --zmax 17 --method 1 --same-names
    python-qgis-dev.bat tests/integration_compare.py --project <your.qgz> --extent 34.77,34.79,32.07,32.09 --zmin 14 --zmax 18 --method 1
    python-qgis-dev.bat tests/integration_merge.py

## Release

Bump `version` and `changelog` in `metadata.txt`, then run:

    python tools/build_release.py

Upload the zip from `releases/` to plugins.qgis.org.
