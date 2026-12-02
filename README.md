<div align="center">

<img width="64" alt="icon" src="icon.png" />

# QGIS2RasterTiles

**XYZ raster tiles in a GeoPackage, using the whole CPU.**

</div>

## Why

QGIS's *Generate XYZ tiles (GeoPackage)* keeps only a few CPU cores busy and renders every metatile, even empty ones.
QGIS2RasterTiles runs the same tool on a copy of your project, at normal priority, either once or as several parallel workers.
The output is identical to the built-in tool's: the same tiles, tables, tile matrix, extent and SQLite settings.

## How it works

1. **Copy** the project into a temp folder. The layers keep their own data, filters, joins and virtual fields:
   repackaging the data would change the order in which QGIS reads overlapping features, and with it the tiles.
2. **Run** *Generate XYZ tiles (GeoPackage)* on the copy, at normal priority, with the chosen method:
   - **Built-in tool:** one process.
   - **Parallel workers:** several processes at once, each on its own part of the map, only where something can be drawn:
     where there are features, and only at zooms and scales inside the layers' scale ranges (layer, renderer rules, labels).
     Scales are computed with the built-in tool's own map settings; a zoom skipped because nothing is visible there still gets a
     one-tile built-in job that must come back empty.
     All workers read the layers' own data at the same time.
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
| Metatile size | tiles rendered together (default 8). Larger, e.g. 16, is faster where the whole map has features; 8 or less skips more where features are scattered. Don't merge outputs made with different sizes. |
| Output directory | every run creates `tiles_<date>_<time>/` with `tiles.gpkg` and `log.txt` (parameters, settings, duration of each step) |

**Merge XYZ tiles (GPKG)** merges tile GeoPackages into one, e.g. a zooms 0–18 result and a zoom 19 result.
The inputs must share the same tile matrix; a tile present in several inputs is taken from the first one.

## Settings

[`defaults.json`](defaults.json) holds fixed values for the built-in tool's parameters, by their real names:
`TARGET_CRS`, `Z0_EXTENT`, `Z0_MATRIX_WIDTH`, `Z0_MATRIX_HEIGHT`, `TILE_WIDTH`, `TILE_HEIGHT`, `DPI`,
`BACKGROUND_COLOR`, `ANTIALIAS`, `TILE_FORMAT`, `QUALITY`, `SKIP_EMPTY_TILES`.
Parameters not listed keep the built-in default.

Temporary (memory) layers and unsaved edits are refused: the tiles are rendered in a separate process, which only reads saved data.

## License

[GPL-2.0](LICENSE)
