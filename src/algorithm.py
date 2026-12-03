"""Generate XYZ tiles (GeoPackage) at full speed.

1. Copy the project into the temp folder (absolute paths).
2. Layer data "Local copy" (default): read every vector layer the tiles need once,
   here, and write it to a GeoPackage in the temp folder; the project copy points at
   these files, so the workers never open the original data (databases, plugin
   providers). See local_copy.py. "Original data": the layers keep their own data.
3. Run the built-in "Generate XYZ tiles (GeoPackage)" on the project copy with the
   fixed parameters from defaults.json, in qgis_process at normal priority: once, or
   as parallel workers, each on its own part of the map (see parallel.py).

A local copy has a new spatial index: QGIS may read overlapping features in another
order than from the original data, so where features overlap the tiles can differ
from the built-in tool's on the original data. "Original data" gives identical tiles.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingMultiStepFeedback,
    QgsProcessingOutputFile,
    QgsProcessingOutputNumber,
    QgsProcessingParameterEnum,
    QgsProcessingParameterExtent,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterNumber,
    QgsProcessingUtils,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
    QgsVectorLayerFeatureSource,
)
from qgis.PyQt.QtCore import QCoreApplication

from . import qgis_process
from .builtin_alg import ConfigError, as_argument, find_xyz_gpkg_algorithm, load_defaults
from .job_runner import JobsCanceled
from .local_copy import (LayerToCopy, copy_folder, copy_layer, copy_layers_needed, copy_source, drawn_area,
                         layer_rect, point_project_to_copies)
from .project_functions import ENV as FUNCTIONS_ENV
from .project_functions import function_names, loaded_project_code, write_code
from .parallel import UNBOUNDED_RENDERERS, check_output, grid_for, run_parallel
from .run_log import RunLog, fmt_duration
from .scale_visibility import ALL, drawable_rows, drawable_scale_ranges, metatile_row_scales, symbol_reach
from .tile_grid import Rect

OUTPUT_NAME = "tiles.gpkg"
LOG_NAME = "log.txt"


def plugin_version() -> str:
    meta = Path(__file__).resolve().parent.parent / "metadata.txt"
    try:
        for line in meta.read_text(encoding="utf-8").splitlines():
            if line.startswith("version="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "?"


class XyzTilesAlgorithm(QgsProcessingAlgorithm):
    EXTENT = "EXTENT"
    ZOOM_MIN = "ZOOM_MIN"
    ZOOM_MAX = "ZOOM_MAX"
    CPU_PERCENT = "CPU_PERCENT"
    METHOD = "METHOD"
    METATILESIZE = "METATILESIZE"
    OUTPUT_DIR = "OUTPUT_DIR"
    METHODS = ["Built-in tool (one process)", "Parallel workers (several processes, empty areas skipped)"]
    LAYER_DATA = "LAYER_DATA"
    LAYER_DATA_OPTIONS = ["Local copy (each vector layer read once; workers never open the original data)",
                          "Original data (every worker reads the layers' own data)"]
    OUTPUT_FILE = "OUTPUT_FILE"
    TILE_COUNT = "TILE_COUNT"

    def tr(self, s: str) -> str:
        return QCoreApplication.translate("QGIS2RasterTiles", s)

    def createInstance(self):  # noqa: N802
        return XyzTilesAlgorithm()

    def name(self) -> str:
        return "xyztilesgpkg"

    def displayName(self) -> str:  # noqa: N802
        return self.tr("Generate XYZ tiles (GPKG) - full speed")

    def shortHelpString(self) -> str:  # noqa: N802
        return self.tr(
            "Runs the built-in 'Generate XYZ tiles (GeoPackage)' on a copy of the project, at normal priority.\n\n"
            "Layer data: 'Local copy' reads every vector layer the tiles need once, in this QGIS, and the "
            "rendering processes read that copy: databases are read once, and layers from plugins (e.g. "
            "ST Geometry) work. Where features overlap, the tiles can differ from the built-in tool's on the "
            "original data (another drawing order). 'Original data' gives tiles identical to the built-in "
            "tool's, but every process reads the layers' own data.\n\n"
            "Tile generation method: 'Built-in tool' runs it once. 'Parallel workers' runs several copies "
            "at once, each on its own part of the map, and only where something can be drawn; the parts are "
            "verified (no overlap, no gap) and merged into one GeoPackage.\n\n"
            "Metatile size: tiles rendered together as one image. Larger (e.g. 16) is faster where the whole "
            "map has features; 8 or smaller skips more where features are scattered. Tiles near metatile edges "
            "depend on it, so do not merge outputs made with different sizes.\n\n"
            "Unsaved edits are not read: save them first. Temporary (memory) layers work only with "
            "'Local copy'.\n\n"
            "Fixed tile settings are in defaults.json in the plugin folder. Every run writes a new folder "
            f"'tiles_<date>_<time>' in the output directory with '{OUTPUT_NAME}' and '{LOG_NAME}' (the "
            "parameters, the settings and how long each step took).")

    def initAlgorithm(self, config: Optional[Dict[str, Any]] = None) -> None:  # noqa: N802
        self.addParameter(QgsProcessingParameterExtent(self.EXTENT, self.tr("Extent")))
        self.addParameter(QgsProcessingParameterNumber(
            self.ZOOM_MIN, self.tr("Minimum zoom"), Qgis.ProcessingNumberParameterType.Integer, 12, False, 0, 25))
        self.addParameter(QgsProcessingParameterNumber(
            self.ZOOM_MAX, self.tr("Maximum zoom"), Qgis.ProcessingNumberParameterType.Integer, 12, False, 0, 25))
        self.addParameter(QgsProcessingParameterNumber(
            self.CPU_PERCENT, self.tr("CPU usage limit (%)"), Qgis.ProcessingNumberParameterType.Integer,
            100, False, 1, 100))
        self.addParameter(QgsProcessingParameterEnum(
            self.METHOD, self.tr("Tile generation method"), [self.tr(m) for m in self.METHODS], defaultValue=0))
        self.addParameter(QgsProcessingParameterEnum(
            self.LAYER_DATA, self.tr("Layer data"), [self.tr(m) for m in self.LAYER_DATA_OPTIONS], defaultValue=0))
        meta = QgsProcessingParameterNumber(
            self.METATILESIZE, self.tr("Metatile size (tiles per side)"), Qgis.ProcessingNumberParameterType.Integer,
            8, False, 1, 20)
        meta.setHelp(self.tr("Tiles rendered together as one image (the built-in tool's METATILESIZE). Larger is "
                             "faster where the whole map has features; smaller skips more where features are "
                             "scattered (Parallel workers). Labels and symbols near metatile edges depend on it."))
        self.addParameter(meta)
        self.addParameter(QgsProcessingParameterFolderDestination(self.OUTPUT_DIR, self.tr("Output directory")))
        self.addOutput(QgsProcessingOutputFile(self.OUTPUT_FILE, self.tr("Tiles GeoPackage")))
        self.addOutput(QgsProcessingOutputNumber(self.TILE_COUNT, self.tr("Number of tiles")))

    def checkParameterValues(self, parameters, context):  # noqa: N802
        if self.parameterAsInt(parameters, self.ZOOM_MIN, context) > self.parameterAsInt(parameters, self.ZOOM_MAX,
                                                                                         context):
            return False, self.tr("Maximum zoom must be greater than or equal to minimum zoom")
        return super().checkParameterValues(parameters, context)

    # -- main thread: everything that needs the open project ---------------------------
    def prepareAlgorithm(self, parameters, context, feedback) -> bool:  # noqa: N802
        try:
            self.xyz = find_xyz_gpkg_algorithm()
            self.defaults = load_defaults(self.xyz)
        except ConfigError as e:
            raise QgsProcessingException(str(e)) from e
        project = context.project()
        if project is None:
            raise QgsProcessingException(self.tr("This algorithm needs a project"))
        crs_value = self.defaults.get("TARGET_CRS", self.xyz.parameterDefinition("TARGET_CRS").defaultValue())
        self.crs = QgsCoordinateReferenceSystem(str(crs_value))
        if not self.crs.isValid():
            raise QgsProcessingException(f"TARGET_CRS '{crs_value}' in defaults.json is not a valid CRS")

        # the layers the built-in renders: render order, visible layer-tree nodes only
        root = project.layerTreeRoot()
        visible = {n.layerId() for n in root.findLayers() if n.isVisible() and n.layer() is not None}
        visible_layers = [lyr for lyr in root.layerOrder() if lyr.id() in visible]
        if not visible_layers:
            raise QgsProcessingException(self.tr("The project has no visible layers"))
        vectors = [lyr for lyr in visible_layers if isinstance(lyr, QgsVectorLayer)]
        self.local_copy = self.parameterAsEnum(parameters, self.LAYER_DATA, context) == 0
        to_copy = copy_layers_needed(vectors) if self.local_copy else []
        copied = {lyr.id() for lyr in to_copy}
        check_readable(visible_layers + [lyr for lyr in to_copy if lyr not in visible_layers],
                       allow_memory=self.local_copy)
        check_providers([lyr for lyr in visible_layers if lyr.id() not in copied])
        self.non_vector = len(vectors) != len(visible_layers)

        rect = self.parameterAsExtent(parameters, self.EXTENT, context, self.crs)
        self.extent = f"{rect.xMinimum()!r},{rect.xMaximum()!r},{rect.yMinimum()!r},{rect.yMaximum()!r} " \
                      f"[{self.crs.authid()}]"
        self.zoom_min = self.parameterAsInt(parameters, self.ZOOM_MIN, context)
        self.zoom_max = self.parameterAsInt(parameters, self.ZOOM_MAX, context)
        self.cpu_percent = self.parameterAsInt(parameters, self.CPU_PERCENT, context)
        self.method = self.parameterAsEnum(parameters, self.METHOD, context)
        self.defaults["METATILESIZE"] = self.parameterAsInt(parameters, self.METATILESIZE, context)
        self.extent_rect = Rect(rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
        self.out_dir = self.parameterAsString(parameters, self.OUTPUT_DIR, context)
        self.ellipsoid = project.ellipsoid()
        self.scale_method = project.scaleMethod()
        self.transform_context = project.transformContext()
        self.prefix = QgsApplication.prefixPath()
        self.settings_dir = QgsApplication.qgisSettingsDirPath()
        self.functions_code = loaded_project_code(project)  # project functions loaded in this QGIS

        # what the parallel plan needs from the styles, and the layers as the renderer reads them
        dpi = float(self.defaults.get("DPI", self.xyz.parameterDefinition("DPI").defaultValue()))
        self.scale_ranges = [r for lyr in visible_layers for r in drawable_scale_ranges(lyr)]
        self.reach: Optional[tuple] = (0.0, 0.0)
        for lyr in vectors:
            r = symbol_reach(lyr, dpi)
            self.reach = None if r is None or self.reach is None else \
                (max(self.reach[0], r[0]), max(self.reach[1], r[1]))
        kinds = {lyr.id(): lyr.renderer().type() if lyr.renderer() else "" for lyr in vectors}
        self.vector_ids = [(lyr.id(), lyr.name(), kinds[lyr.id()]) for lyr in vectors]
        self.layers = [] if self.local_copy else \
            [(name, QgsVectorLayerFeatureSource(project.mapLayer(lid)), kind) for lid, name, kind in self.vector_ids]
        self.feature_estimate = sum(max(0, lyr.featureCount()) for lyr in vectors)
        self.copies = [self._layer_to_copy(lyr, kinds.get(lyr.id()), dpi) for lyr in to_copy]
        self.layer_names = [lyr.name() + ("" if isinstance(lyr, QgsVectorLayer) else " (not vector)")
                            for lyr in visible_layers]

        self.temp = os.path.join(QgsProcessingUtils.tempFolder(context), f"qgis2rastertiles_{uuid.uuid4().hex[:8]}")
        os.makedirs(self.temp)
        # a .qgs file, so the copied layers' data sources can be changed in it after copying
        self.project_copy = os.path.join(self.temp, "project.qgs" if self.local_copy else "project.qgz")
        self.project_path = project.fileName()
        t = time.monotonic()
        write_project_copy(project, self.project_copy)  # step 1 (needs the live project)
        self.copy_seconds = time.monotonic() - t
        return True

    def _layer_to_copy(self, lyr: QgsVectorLayer, kind: Optional[str], dpi: float) -> LayerToCopy:
        """What the copy of a layer needs, read here in the main thread (the provider's
        feature source is then read in the worker thread)."""
        dp = lyr.dataProvider()
        rect, empty = None, False
        if kind is not None:  # visible (not only joined)
            first = self._first_drawn_zoom(drawable_scale_ranges(lyr), dpi)
            if first is None:
                empty = True  # no requested zoom draws it
            elif kind not in UNBOUNDED_RENDERERS:  # drawn only near its features
                grid = grid_for(self.xyz, self.defaults, self.crs.authid())
                area = drawn_area(grid, self.extent_rect, first, symbol_reach(lyr, dpi))
                if area is not None:
                    rect = layer_rect(QgsRectangle(area.xmin, area.ymin, area.xmax, area.ymax), self.crs,
                                      lyr.crs(), self.transform_context)
        return LayerToCopy(lyr.id(), lyr.name(), dp.featureSource(), dp.fields(), dp.wkbType(), lyr.crs(),
                           dp.name(), max(0, dp.featureCount()), rect=rect, empty=empty)

    def _first_drawn_zoom(self, ranges, dpi: float) -> Optional[int]:
        """Lowest requested zoom with a metatile row inside one of ``ranges`` (QGIS's own scale of the
        row, as the parallel plan computes it), or None when no requested zoom draws them."""
        if not ranges:
            return None
        if ALL in ranges:
            return self.zoom_min
        grid = grid_for(self.xyz, self.defaults, self.crs.authid())
        cache = self.__dict__.setdefault("_row_scales", {})
        ellipsoid = self.ellipsoid if self.ellipsoid and self.ellipsoid.upper() != "NONE" else ""
        for z in range(self.zoom_min, self.zoom_max + 1):
            if z not in cache:
                mg = grid.metatile_grid(self.extent_rect, z, int(self.defaults["METATILESIZE"]))
                cache[z] = metatile_row_scales(grid, mg, self.crs, dpi, self.scale_method, ellipsoid,
                                               self.transform_context)
            if drawable_rows(cache[z], ranges):
                return z
        return None

    # -- worker thread ----------------------------------------------------------------
    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        self.n_steps = 3 if self.local_copy else 2
        steps = QgsProcessingMultiStepFeedback(self.n_steps, feedback)
        run_dir = os.path.join(self.out_dir, "tiles_" + time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(run_dir, exist_ok=True)
        output = os.path.join(run_dir, OUTPUT_NAME)
        log = RunLog(feedback, os.path.join(run_dir, LOG_NAME))
        self._write_header(log, run_dir)
        try:
            result = self._run(feedback, steps, log, output)
        except Exception as e:
            log.line(f"FAILED after {log.elapsed()}: {e}")
            raise
        if not result:
            log.line(f"Canceled after {log.elapsed()}")
            return {}
        log.line(f"Finished in {log.elapsed()}: {result[self.TILE_COUNT]} tiles -> {output}")
        return result

    def _write_header(self, log: RunLog, run_dir: str) -> None:
        log.file_only(f"QGIS2RasterTiles {plugin_version()} - {self.displayName()}")
        log.file_only(f"QGIS {Qgis.version()}")
        log.file_only("Started " + time.strftime("%Y-%m-%d %H:%M:%S"))
        log.file_only(f"Project: {self.project_path or '(not saved)'}")
        log.file_only(f"Output folder: {run_dir}")
        log.file_only("")
        log.file_only("Parameters")
        log.file_only(f"  Extent: {self.extent}")
        log.file_only(f"  Zooms: {self.zoom_min}-{self.zoom_max}")
        log.file_only(f"  CPU usage limit: {self.cpu_percent}%")
        log.file_only(f"  Tile generation method: {self.METHODS[self.method]}")
        log.file_only(f"  Layer data: {self.LAYER_DATA_OPTIONS[0 if self.local_copy else 1]}")
        log.file_only(f"  Metatile size: {self.defaults['METATILESIZE']}")
        log.file_only("Built-in tool settings (defaults.json)")
        for k, v in self.defaults.items():
            if k == "METATILESIZE":
                continue
            d = self.xyz.parameterDefinition(k)
            if isinstance(d, QgsProcessingParameterEnum) and isinstance(v, int) and 0 <= v < len(d.options()):
                v = d.options()[v]
            log.file_only(f"  {k}: {v}")
        log.file_only("Visible layers (top to bottom): " + ", ".join(self.layer_names))
        log.file_only("")
        n = self.n_steps
        log.line(f"[1/{n}] Copying the project...")
        log.line(f"[1/{n}] Project copied ({fmt_duration(self.copy_seconds)})")

    def _copy_data(self, feedback, steps, log: RunLog) -> bool:
        """Step 2 with "Local copy": copy the layers, point the project copy at them, and let the
        parallel scan read the copies. False when canceled."""
        n = self.n_steps
        log.start(f"[2/{n}] Copying the data of {len(self.copies)} vector layer(s), each read once...")
        folder = copy_folder(self.temp)
        total_all = sum(c.feature_count for c in self.copies) or 1
        done, written_all = 0, 0
        for k, item in enumerate(self.copies):
            item.path = os.path.join(folder, f"layer{k + 1}.gpkg")
            t = time.monotonic()
            written = copy_layer(item, item.path, self.transform_context, feedback.isCanceled,
                                 lambda w, base=done: steps.setProgress(min(100.0, 100.0 * (base + w) / total_all)))
            if feedback.isCanceled():
                return False
            done += item.feature_count
            written_all += written
            log.line(f"   '{item.name}' ({item.provider}): "
                     + ("not drawn at the requested zooms, no feature copied" if item.empty else
                        f"{written} features" + ("" if item.rect is None else " in the area of the tiles"))
                     + f" ({fmt_duration(time.monotonic() - t)})")
        paths = {c.layer_id: c.path for c in self.copies}
        point_project_to_copies(self.project_copy, paths)
        self.layers = [(name, QgsVectorLayer(copy_source(paths[lid]), name, "ogr"), kind)
                       for lid, name, kind in self.vector_ids]
        self.feature_estimate = sum(max(0, lyr.featureCount()) for _, lyr, _ in self.layers)
        log.done(f"[2/{n}] Layer data copied: {written_all} features; the workers read only these copies")
        return True

    def _run(self, feedback, steps, log: RunLog, output: str) -> Dict[str, Any]:
        n = self.n_steps
        if self.local_copy:
            steps.setCurrentStep(1)
            if not self._copy_data(feedback, steps, log):
                return {}
        steps.setCurrentStep(n - 1)
        base = [qgis_process.find_qgis_process(self.prefix)] + qgis_process.profile_arguments(self.settings_dir)
        base += ["run", self.xyz.id(), f"--PROJECT_PATH={self.project_copy}"]
        if self.ellipsoid and self.ellipsoid.upper() != "NONE":
            base.append(f"--ELLIPSOID={self.ellipsoid}")
        fixed = [f"--{k}={as_argument(v)}" for k, v in self.defaults.items()]

        def make_args(rect: Rect, zmin: int, zmax: int, out: str) -> List[str]:
            ext = f"{rect.xmin!r},{rect.xmax!r},{rect.ymin!r},{rect.ymax!r} [{self.crs.authid()}]"
            return base + [f"--EXTENT={ext}", f"--ZOOM_MIN={zmin}", f"--ZOOM_MAX={zmax}", f"--OUTPUT_FILE={out}"] + fixed

        how = "one process" if self.method == 0 else "parallel workers"
        log.start(f"[{n}/{n}] Starting {self.xyz.displayName()}: zooms {self.zoom_min}-{self.zoom_max}, {how}...")
        env = {}
        if self.functions_code:
            env[FUNCTIONS_ENV] = write_code(self.functions_code, self.temp)
            log.line("   project functions passed to the rendering processes: "
                     + ", ".join(function_names(self.functions_code)))
        previous_env = qgis_process.set_environment(env)
        try:
            if self.method == 0:
                qgis_process.run(make_args(self.extent_rect, self.zoom_min, self.zoom_max, output),
                                 os.path.join(self.temp, "qgis_process.log"), steps, self.cpu_percent)
            else:
                run_parallel(xyz=self.xyz, defaults=self.defaults, crs_authid=self.crs.authid(),
                             extent=self.extent_rect, zmin=self.zoom_min, zmax=self.zoom_max, make_args=make_args,
                             layers=self.layers, dest_crs=self.crs, transform_context=self.transform_context,
                             feature_estimate=self.feature_estimate, has_non_vector=self.non_vector,
                             output=output, work=self.temp, cpu_percent=self.cpu_percent, feedback=steps,
                             info=log.line, scale_ranges=self.scale_ranges, scale_method=self.scale_method,
                             ellipsoid=self.ellipsoid if self.ellipsoid.upper() != "NONE" else "",
                             reach=self.reach)
        except (RuntimeError, JobsCanceled) as e:
            if feedback.isCanceled():
                return {}
            raise QgsProcessingException(str(e)) from e
        finally:
            qgis_process.set_environment(previous_env)
        if feedback.isCanceled():
            return {}
        try:
            check_output(output, self.zoom_min, self.zoom_max)
        except (RuntimeError, sqlite3.Error) as e:
            raise QgsProcessingException(str(e)) from e
        con = sqlite3.connect(output)
        tiles = con.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
        con.close()
        log.done(f"[{n}/{n}] Generated {tiles} tiles; checked: the GeoPackage opens in GDAL")
        if tiles == 0:  # keep the qgis_process logs: a layer may not have opened there
            log.line(f"WARNING: no tile was drawn. If the layers have features in this extent, they did not "
                     f"open in qgis_process (the separate process that renders the tiles); its log is kept in "
                     f"{self.temp}")
        else:
            shutil.rmtree(self.temp, ignore_errors=True)
        return {self.OUTPUT_FILE: output, self.TILE_COUNT: tiles}


def check_readable(layers, allow_memory: bool = False) -> None:
    """The separate qgis_process reads the saved project: what only lives in this QGIS
    session (temporary layers, unsaved edits) would be missing from its tiles. Temporary
    layers are fine when they are copied (``allow_memory``); unsaved edits are never copied."""
    for lyr in layers:
        if lyr.providerType() == "memory" and not allow_memory:
            raise QgsProcessingException(
                f"'{lyr.name()}' is a temporary layer: save it to a file first (the tiles are rendered in a "
                f"separate process, which cannot read it)")
        if isinstance(lyr, QgsVectorLayer) and lyr.isEditable() and lyr.isModified():
            raise QgsProcessingException(
                f"'{lyr.name()}' has unsaved edits: save them first (the tiles are rendered in a separate "
                f"process, which reads the saved data)")


def python_provider_package(layer) -> Optional[str]:
    """Top-level Python package of the layer's data provider when the provider is written in
    Python (a plugin, e.g. ``st_geometry_provider``); None for QGIS's own providers."""
    dp = layer.dataProvider()
    if dp is None:
        return None
    root = (type(dp).__module__ or "").split(".")[0]
    return None if root in ("", "qgis", "builtins") else root


def qgis_process_starts(package: str) -> Optional[str]:
    """None if qgis_process starts this plugin (and with it its data provider), else why not.

    qgis_process starts only plugins with hasProcessingProvider=yes in metadata.txt, and only
    through their initProcessing() (qgis.utils.startProcessingPlugin); initGui() never runs.
    """
    from qgis import utils
    if package not in utils.available_plugins:
        return "it is not a QGIS plugin, so qgis_process does not load it"
    if utils.pluginMetadata(package, "hasProcessingProvider").strip().lower() not in ("yes", "true"):
        return "its metadata.txt has no hasProcessingProvider=yes, so qgis_process does not start it"
    instance = utils.plugins.get(package)
    if instance is not None and not hasattr(instance, "initProcessing"):
        return "it has no initProcessing() method, so qgis_process does not start it"
    return None


def check_providers(layers, starts=qgis_process_starts) -> None:
    """Refuse layers whose data provider comes from a plugin that qgis_process does not start:
    the separate process could not open them and their tiles would be empty."""
    by_package: Dict[str, List[str]] = {}
    for lyr in layers:
        pkg = python_provider_package(lyr)
        if pkg is not None:
            by_package.setdefault(pkg, []).append(lyr.name())
    problems = []
    for pkg, names in by_package.items():
        why = starts(pkg)
        if why:
            problems.append(f"{', '.join(repr(n) for n in names)}: read by '{pkg}', but {why}")
    if problems:
        raise QgsProcessingException(
            "The tiles are rendered in a separate process (qgis_process), which could not open these layers "
            "and would draw nothing for them:\n  " + "\n  ".join(problems) + "\nThe plugin needs "
            "hasProcessingProvider=yes in its metadata.txt and an initProcessing() method that registers "
            "its data provider. Until then use the built-in 'Generate XYZ tiles (GeoPackage)'.")


def write_project_copy(project: QgsProject, path: str) -> None:
    """Save the open project to ``path`` (absolute paths) without changing the open project."""
    name, dirty, storage = project.fileName(), project.isDirty(), project.filePathStorage()
    try:
        project.setFilePathStorage(Qgis.FilePathType.Absolute)
        if not project.write(path):
            raise QgsProcessingException(f"Cannot copy the project: {project.error()}")
    finally:
        project.setFileName(name)
        project.setFilePathStorage(storage)
        project.setDirty(dirty)
