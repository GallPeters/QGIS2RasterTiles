<div align="center">

<img width="64" alt="icon" src="icon.png" />

# QGIS2RasterTiles

**XYZ raster tiles in a GeoPackage, using the whole CPU.**

</div>

## Why

QGIS's *Generate XYZ tiles (GeoPackage)* keeps only a few CPU cores busy and renders every metatile, even empty ones.
QGIS2RasterTiles runs the same tool on a copy of your project, at normal priority, either once or as several parallel workers.
The output file is built like the built-in tool's: the same tables, tile matrix, extent and SQLite settings.
By default the rendering processes read a local copy of the layers, so databases are read only once (see *Layer data*).

## How it works

1. **Copy** the project into a temp folder.
2. **Layer data** (*Local copy*, the default): every vector layer the tiles need (the visible layers and the layers they join)
   is read once, in your QGIS, with its filter applied and only where the tiles can show it (the area of the tiles at the
   lowest requested zoom where the layer is drawn; nothing from a layer that none of the requested zooms draws), and written to a GeoPackage in
   the temp folder. The project copy points at these files: the rendering processes never open the original data, so a
   production database is read once instead of by every worker, and layers from plugins (e.g. ST Geometry for Esri
   ST_Geometry in Oracle) work too. Styles, labels, rules, joins, virtual fields and feature ids stay.
   *Original data* skips this step: every process reads the layers' own data.
3. **Run** *Generate XYZ tiles (GeoPackage)* on the copy, at normal priority, with the chosen method:
   - **Built-in tool:** one process.
   - **Parallel workers:** several processes at once, each on its own part of the map, only where something can be drawn:
     where there are features, and only at zooms and scales inside the layers' scale ranges (layer, renderer rules, labels).
     Scales are computed with the built-in tool's own map settings; a zoom skipped because nothing is visible there still gets a
     one-tile built-in job that must come back empty.
     Before rendering, the plan is checked: every metatile is in exactly one job (no overlap, no gap).
     After rendering, each part is checked to hold only its own tiles, the parts are merged with zero duplicates allowed, and the result must open in GDAL with every zoom level.

## Requirements

QGIS 4.3 or later (the first version with *Generate XYZ tiles (GeoPackage)*).

## Usage

Processing Toolbox → **QGIS2RasterTiles**

**Generate XYZ tiles (GPKG) - full speed**

| Parameter | |
|---|---|
| Extent | area to tile |
| Minimum / maximum zoom | 0–25 |
| CPU usage limit (%) | share of the CPU cores to use |
| Tile generation method | *Built-in tool* (one process) or *Parallel workers* (faster, especially for sparse data) |
| Layer data | *Local copy* (default): each vector layer read once, the workers read the copy; *Original data*: every worker reads the layers' own data |
| Metatile size | tiles rendered together (default 8). Larger, e.g. 16, is faster where the whole map has features; 8 or less skips more where features are scattered. Don't merge outputs made with different sizes. |
| Output directory | every run creates `tiles_<date>_<time>/` with `tiles.gpkg` and `log.txt` (parameters, settings, duration of each step) |

**Merge XYZ tiles (GPKG)** merges tile GeoPackages into one, e.g. a zooms 0–18 result and a zoom 19 result.
The inputs must share the same tile matrix; a tile present in several inputs is taken from the first one.

## Settings

[`defaults.json`](defaults.json) holds fixed values for the built-in tool's parameters, by their real names:
`TARGET_CRS`, `Z0_EXTENT`, `Z0_MATRIX_WIDTH`, `Z0_MATRIX_HEIGHT`, `TILE_WIDTH`, `TILE_HEIGHT`, `DPI`,
`BACKGROUND_COLOR`, `ANTIALIAS`, `TILE_FORMAT`, `QUALITY`, `SKIP_EMPTY_TILES`.
Parameters not listed keep the built-in default.

**Local copy or original data.** A copy has a new spatial index, so QGIS may read overlapping features in another order
than from the original data: where features overlap, a symbol or label on top can differ from the built-in tool's on the
original data (parallel and single runs on the same copy are identical). Choose *Original data* when the tiles must be
identical to the built-in tool's; then every process reads the layers' own data, so layers from plugins need the plugin
to be started by `qgis_process` (`hasProcessingProvider=yes` and `initProcessing()`, checked before rendering) and
database passwords must be saved.

**Project functions** (Python expression functions stored in the project, used by symbols, labels or geometry
generators) are loaded by the QGIS window only, not by the rendering processes. When your QGIS has loaded them (trusted
project), the plugin runs the same code in every rendering process before it reads the project, so they draw as in QGIS.

Unsaved edits are refused (the copy and the rendering processes read saved data). Temporary (memory) layers work only with
*Local copy*. If the Parallel workers draw nothing where the layers have features, the run stops with an error and keeps
the worker logs.

## License

[GPL-2.0](LICENSE)
