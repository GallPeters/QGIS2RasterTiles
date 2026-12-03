"""Step 6 with the "Parallel workers" method.

The built-in tool keeps only a few cores busy per run, so this method runs many
copies of it at once, each on its own part of the map, and merges the parts.

Exactness (no overlap, no gap):
* The built-in tool anchors metatiles at the first tile of the requested range,
  per zoom. Every job is either a FULL-extent job (some zooms, exactly the single
  run's metatiles) or a rectangle of the single run's own metatiles at ONE zoom.
* :func:`verify_plan` proves before rendering that, at every zoom, each metatile
  belongs to exactly one job (only metatiles without features may be left out,
  and only when empty tiles are skipped) and that each job's extent selects
  exactly its tiles.
* :func:`verify_parts` checks after rendering that every part holds only its own
  tiles; the merge must then find zero duplicates, and the result must open in
  GDAL with every zoom level.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .job_runner import Concurrency, JobSpec, run_jobs, run_one
from .merger import merge_parts
from .run_log import fmt_duration
from .occupancy_scan import scan_source
from .partition import (CostModel, Job, Occupancy, PlanError, build_plan, choose_split_zoom,
                        parse_extent, verify_parts, verify_plan)
from .scale_visibility import ALL, Interval, drawable_rows, metatile_row_scales
from .sysload import available_memory_gb
from .tile_grid import Rect, TileGrid, TileRange

#: QGIS fetches, for each metatile, the features whose geometry intersects the metatile's
#: extent (QgsMapRendererJob::prepareJobs, QgsVectorLayerRenderer: setFilterRect, the OGR
#: provider tests the geometry), grown only by QgsFeatureRenderer::modifyRequestExtent
#: (the symbols' extent buffer, see scale_visibility.symbol_reach). Symbols and labels of
#: other features are never drawn in it, so the margin is that buffer plus 1 pixel of rounding.
EDGE_MARGIN_PX = 1
SPLIT_TILE_THRESHOLD = 20000  # zooms with fewer tiles than this run as full-extent jobs
RAM_PER_JOB_GB = 2.0
COST_PER_FEATURE_S = 0.0005
#: renderers that draw outside their features or widen the request by their own setting
UNBOUNDED_RENDERERS = {"invertedPolygonRenderer", "heatmapRenderer"}


def grid_for(xyz, defaults: Dict[str, Any], crs_authid: str) -> TileGrid:
    """The built-in tool's tile grid for these settings."""
    def value(key):
        return defaults.get(key, xyz.parameterDefinition(key).defaultValue())

    z0 = value("Z0_EXTENT")
    return TileGrid.for_target(crs_authid, parse_extent(str(z0)) if z0 else (0, 1, 0, 1),
                               int(value("Z0_MATRIX_WIDTH")), int(value("Z0_MATRIX_HEIGHT")),
                               int(value("TILE_WIDTH")), int(value("TILE_HEIGHT")))


def run_parallel(*, xyz, defaults: Dict[str, Any], crs_authid: str, extent: Rect, zmin: int, zmax: int,
                 make_args: Callable[[Rect, int, int, str], List[str]], layers: List[Tuple[str, Any, str]],
                 dest_crs, transform_context, feature_estimate: int, has_non_vector: bool, output: str,
                 work: str, cpu_percent: int, feedback, info: Callable[[str], None],
                 scale_ranges: Optional[List[Interval]] = None, scale_method=None,
                 ellipsoid: str = "", reach: Optional[Tuple[float, float]] = (0.0, 0.0)) -> Dict[str, Any]:
    """Plan, verify, render in parallel, verify, merge. Returns summary values.

    ``layers``: (name, QgsVectorLayerFeatureSource, renderer type) of every visible vector
    layer, read as the renderer reads them (original data, layer filter applied).
    ``reach``: (pixels, map units) beyond a metatile from which QGIS still draws a
    layer's features (largest symbol extent buffer); None = unknown.
    """
    def value(key):
        return defaults.get(key, xyz.parameterDefinition(key).defaultValue())

    grid = grid_for(xyz, defaults, crs_authid)
    metatile = int(value("METATILESIZE"))
    skip_empty = bool(value("SKIP_EMPTY_TILES"))
    split = choose_split_zoom(grid, extent, zmin, zmax, SPLIT_TILE_THRESHOLD)
    total_features = feature_estimate
    logs = os.path.join(work, "logs")
    os.makedirs(logs, exist_ok=True)

    # where features are (zooms from split up)
    occ = None
    if skip_empty and split <= zmax:
        # QGIS draws a feature in a metatile only if it intersects the metatile grown by the
        # symbols' extent buffer; the margin must be at least that wide.
        margin_px, margin_units = EDGE_MARGIN_PX, 0.0
        if reach is not None:
            margin_px, margin_units = reach[0] + EDGE_MARGIN_PX, reach[1] * 1.001
        occ = Occupancy(grid, extent, range(split, zmax + 1), metatile, margin_px, margin_units)
        if has_non_vector or any(kind in UNBOUNDED_RENDERERS for _, _, kind in layers):
            info("   a visible layer draws everywhere (raster, inverted polygons, heatmap): no empty areas skipped")
            occ.mark_all()
        elif reach is None:
            info("   a symbol has a data-defined extent buffer: no empty areas skipped")
            occ.mark_all()
        else:
            total_features = 0
            for name, source, _ in layers:
                read, _, all_transformed = scan_source(source, dest_crs, transform_context, occ, feedback.isCanceled)
                if feedback.isCanceled():
                    return {}
                total_features += read
                if not all_transformed:
                    info(f"   '{name}': some geometries cannot be transformed to the target CRS: "
                         f"no empty areas skipped")
                    occ.mark_all()
                    break
            info(f"   scanned {total_features} features of {len(layers)} layer(s)")

    # where nothing can be drawn at the metatile's scale (layer, rule and label scale ranges)
    skip_zooms = set()
    if skip_empty and scale_ranges is not None and ALL not in scale_ranges:
        skip_zooms, rows_skipped = _apply_scale_ranges(grid, extent, zmin, zmax, metatile, occ, scale_ranges,
                                                       crs_authid, float(value("DPI")), scale_method, ellipsoid)
        if skip_zooms:
            info(f"   zooms {_format_zooms(skip_zooms)}: no layer is visible at their scale; not rendered")
        if rows_skipped:
            info(f"   {rows_skipped} metatiles outside every layer's scale range; not rendered")
        if feedback.isCanceled():
            return {}

    # measure: job start-up and the cost of an empty metatile (two probe jobs)
    cancel = threading.Event()
    one = grid.tile_range(extent, zmin)
    one = TileRange(one.zoom, one.min_col, one.min_col, one.min_row, one.min_row)

    def probe(name: str, r: TileRange) -> float:
        out = os.path.join(work, f"{name}.gpkg")
        t0 = time.monotonic()
        run_one(JobSpec(name, make_args(grid.job_extent(r), r.zoom, r.zoom, out), out), cancel, logs, 0)
        os.remove(out)
        return time.monotonic() - t0

    startup = min(probe("probe_startup", one) for _ in range(2))
    per_metatile = 0.03
    block = _empty_block(occ)
    if block is not None:
        per_metatile = max(0.002, (probe("probe_metatiles", block[0]) - startup) / (block[1] - 1))
    info(f"   measured: job start-up {startup:.1f}s, empty metatile {per_metatile * 1000:.0f} ms")
    cm = CostModel(per_metatile, COST_PER_FEATURE_S, startup)

    # how many processes
    cpus = os.cpu_count() or 2
    usable = max(1, int(cpus * cpu_percent / 100))
    maximum = usable
    mem = available_memory_gb()
    if mem is not None:
        maximum = max(1, min(maximum, int(mem // RAM_PER_JOB_GB)))
    conc = Concurrency(max(1, min(usable // 2, maximum)), maximum, adaptive=True, cpu_target=float(min(95, cpu_percent)),
                       ram_per_job_gb=RAM_PER_JOB_GB)

    plan = build_plan(grid, extent, zmin, zmax, metatile, split, occ, cm, maximum, total_features, skip_zooms)
    if not plan.jobs:  # nothing to draw: one tile still makes a valid, empty GeoPackage
        plan.jobs.append(Job(f"z{one.zoom}_c{one.min_col}_r{one.min_row}", one.zoom, one.zoom,
                             grid.job_extent(one), 1, 0, cm.per_metatile, one))
    else:
        verify_plan(grid, extent, zmin, zmax, metatile, plan, occ, skip_zooms)
    info(f"   plan: {len(plan.jobs)} jobs, {100 * plan.stats.get('work_saved_share', 0):.0f}% of the map empty "
         f"and skipped; verified: every metatile in exactly one job")

    outputs = {j.job_id: os.path.join(work, "parts", f"{j.job_id}.gpkg") for j in plan.jobs}
    os.makedirs(os.path.join(work, "parts"), exist_ok=True)
    specs = [JobSpec(j.job_id, make_args(j.extent, j.zoom_min, j.zoom_max, outputs[j.job_id]),
                     outputs[j.job_id], j.workload + 1e-6) for j in plan.jobs]
    stats: Dict[str, Any] = {}
    t0 = time.monotonic()
    run_jobs(specs, conc, logs, feedback.isCanceled, lambda f: feedback.setProgress(95 * f), stats=stats)
    cpu = stats.get("avg_cpu")
    info(f"   rendered in {fmt_duration(time.monotonic() - t0)} with up to {stats.get('peak_processes')} processes"
         + (f", average CPU {cpu:.0f}%" if cpu is not None else ""))

    verify_parts(plan.jobs, outputs)
    check_drawn(plan.jobs, outputs, logs)
    order = [j.job_id for j in plan.jobs if j.tile_range is None and not j.expect_empty] + \
            [j.job_id for j in plan.jobs if j.tile_range is not None] + \
            [j.job_id for j in plan.jobs if j.expect_empty]

    def matrix_row(z: int):
        cols, rows = grid.matrix_size(z)
        px, py = grid.pixel_size(z)
        return cols, rows, grid.tile_width_px, grid.tile_height_px, px, py

    info(f"   merging {len(order)} parts into one GeoPackage...")
    t_merge = time.monotonic()
    rep = merge_parts([outputs[i] for i in order], output, (extent.xmin, extent.ymin, extent.xmax, extent.ymax),
                      zmin, zmax, matrix_row, progress=lambda f: feedback.setProgress(95 + 5 * f),
                      is_canceled=feedback.isCanceled)
    if rep.ignored_duplicates:
        raise PlanError(f"{rep.ignored_duplicates} tiles were rendered by two jobs")
    info(f"   merged: {rep.total_tiles} tiles, no tile in two parts ({fmt_duration(time.monotonic() - t_merge)})")
    return {"jobs": len(plan.jobs), "tiles": rep.total_tiles}


def _apply_scale_ranges(grid: TileGrid, extent: Rect, zmin: int, zmax: int, metatile: int,
                        occ: Optional[Occupancy], ranges: List[Interval], crs_authid: str, dpi: float,
                        scale_method, ellipsoid: str):
    """Zooms where nothing can be drawn, and drop occupied metatile rows where nothing can be drawn.

    The scale of every metatile row comes from QgsMapSettings set up like the built-in
    tool's (see scale_visibility). Returns (zooms to skip, metatiles dropped).
    """
    from qgis.core import QgsCoordinateReferenceSystem
    crs = QgsCoordinateReferenceSystem(crs_authid)
    skip, dropped = set(), 0
    for z in range(zmin, zmax + 1):
        mg = grid.metatile_grid(extent, z, metatile)
        rows = drawable_rows(metatile_row_scales(grid, mg, crs, dpi, scale_method, ellipsoid), ranges)
        if not rows:
            skip.add(z)
        elif occ is not None and z in occ.zooms and len(rows) < mg.meta_rows:
            zo = occ.zooms[z]
            before = zo.occupied_count
            zo.keep_rows(rows)
            dropped += max(0, before - zo.occupied_count)
    return skip, dropped


def _format_zooms(zooms) -> str:
    """{0, 1, 2, 5} -> '0-2, 5'."""
    runs: List[List[int]] = []
    for z in sorted(zooms):
        if runs and z == runs[-1][1] + 1:
            runs[-1][1] = z
        else:
            runs.append([z, z])
    return ", ".join(f"{a}-{b}" if a != b else f"{a}" for a, b in runs)


def _empty_block(occ: Optional[Occupancy], size: int = 16):
    """(tile range, metatile count) of a square block without features at the highest zoom, or None."""
    if occ is None:
        return None
    zo = occ.zooms[max(occ.zooms)]
    if zo.all_occupied:
        return None
    g = zo.mgrid
    for k in (size, 8, 4):
        if g.meta_cols < k or g.meta_rows < k:
            continue
        for i0 in range(0, g.meta_cols - k + 1, k):
            for j0 in range(0, g.meta_rows - k + 1, k):
                if not any((i, j) in zo.cells for i in range(i0, i0 + k) for j in range(j0, j0 + k)):
                    return g.tile_span(i0, i0 + k - 1, j0, j0 + k - 1), k * k
    return None


def check_drawn(jobs: List[Job], outputs: Dict[str, str], log_dir: str) -> None:
    """Some tile must be drawn where the scan found features.

    The scan reads the layers in this QGIS session; the workers read them in qgis_process.
    When a layer opens here but not there (a data provider from a plugin that qgis_process
    does not start, a database password typed in this session only) every worker draws
    nothing and still succeeds: without this check the run would end with an empty file.
    """
    features = sum(j.features for j in jobs)
    if features == 0:
        return
    for j in jobs:
        con = sqlite3.connect(f"file:{outputs[j.job_id]}?mode=ro", uri=True)
        try:
            if con.execute("SELECT 1 FROM tiles LIMIT 1").fetchone() is not None:
                return
        finally:
            con.close()
    raise PlanError(
        f"the workers drew nothing: all {len(jobs)} parts are empty, although {features} features were "
        f"found in the area. The layers open in this QGIS but probably not in qgis_process (the separate "
        f"process that renders the tiles): a layer read by a plugin that qgis_process does not start, or a "
        f"database password that is not saved (typed in this session only). Worker logs: {log_dir}")


def check_output(path: str, zmin: int, zmax: int) -> None:
    """The output GeoPackage must open in GDAL, its tiles must be readable, and its
    tile matrix must list every requested zoom (as the built-in tool writes it).

    Only a small window is read: when the layers draw only at the highest zooms, the
    file has no coarse levels and reading the whole extent would read every tile.
    """
    from osgeo import gdal
    gdal.UseExceptions()
    try:
        ds = gdal.Open(path)
        ds.ReadRaster(0, 0, min(256, ds.RasterXSize), min(256, ds.RasterYSize))
        ds = None
    except RuntimeError as e:
        raise PlanError(f"the output GeoPackage cannot be read by GDAL: {e}") from e
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        zooms = [r[0] for r in con.execute("SELECT zoom_level FROM gpkg_tile_matrix ORDER BY 1")]
    finally:
        con.close()
    if zooms != list(range(zmin, zmax + 1)):
        raise PlanError(f"the output's tile matrix has zooms {zooms}, expected {zmin}-{zmax}")
