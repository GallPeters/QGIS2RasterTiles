"""Generate XYZ tiles (GeoPackage) at full speed.

1. Copy the project into the temp folder (.qgz, absolute paths). Nothing else is
   changed: the layers keep their own data, filters, joins and virtual fields.
2. Run the built-in "Generate XYZ tiles (GeoPackage)" on the copy with the fixed
   parameters from defaults.json, in qgis_process at normal priority: once, or as
   parallel workers, each on its own part of the map (see parallel.py).

The layers are not repackaged: rebuilding a layer's data changes the order in which
QGIS reads its features in an area (through the rebuilt spatial index), and with it
which overlapping symbol is on top and which label wins - the tiles would differ from
the built-in tool's.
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
    QgsVectorLayer,
    QgsVectorLayerFeatureSource,
)
from qgis.PyQt.QtCore import QCoreApplication

from . import qgis_process
from .builtin_alg import ConfigError, as_argument, find_xyz_gpkg_algorithm, load_defaults
from .job_runner import JobsCanceled
from .parallel import check_output, run_parallel
from .run_log import RunLog, fmt_duration
from .scale_visibility import drawable_scale_ranges, symbol_reach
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
            "Runs the built-in 'Generate XYZ tiles (GeoPackage)' on a copy of the project, at normal priority. "
            "The layers keep their own data, so the tiles are identical to the built-in tool's.\n\n"
            "Tile generation method: 'Built-in tool' runs it once. 'Parallel workers' runs several copies "
            "at once, each on its own part of the map, and only where something can be drawn; the parts are "
            "verified (no overlap, no gap) and merged into one GeoPackage. All workers read the layers' own "
            "data at the same time.\n\n"
            "Metatile size: tiles rendered together as one image. Larger (e.g. 16) is faster where the whole "
            "map has features; 8 or smaller skips more where features are scattered. Tiles near metatile edges "
            "depend on it, so do not merge outputs made with different sizes.\n\n"
            "Temporary (memory) layers and unsaved edits cannot be read by the separate process: save them "
            "first.\n\n"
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
        check_readable(visible_layers)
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

        # what the parallel plan needs from the styles, and the layers as the renderer reads them
        dpi = float(self.defaults.get("DPI", self.xyz.parameterDefinition("DPI").defaultValue()))
        self.scale_ranges = [r for lyr in visible_layers for r in drawable_scale_ranges(lyr)]
        self.reach: Optional[tuple] = (0.0, 0.0)
        for lyr in vectors:
            r = symbol_reach(lyr, dpi)
            self.reach = None if r is None or self.reach is None else \
                (max(self.reach[0], r[0]), max(self.reach[1], r[1]))
        self.layers = [(lyr.name(), QgsVectorLayerFeatureSource(lyr), lyr.renderer().type() if lyr.renderer() else "")
                       for lyr in vectors]
        self.feature_estimate = sum(max(0, lyr.featureCount()) for lyr in vectors)
        self.layer_names = [lyr.name() + ("" if isinstance(lyr, QgsVectorLayer) else " (not vector)")
                            for lyr in visible_layers]

        self.temp = os.path.join(QgsProcessingUtils.tempFolder(context), f"qgis2rastertiles_{uuid.uuid4().hex[:8]}")
        os.makedirs(self.temp)
        self.project_copy = os.path.join(self.temp, "project.qgz")
        self.project_path = project.fileName()
        t = time.monotonic()
        write_project_copy(project, self.project_copy)  # step 1 (needs the live project)
        self.copy_seconds = time.monotonic() - t
        return True

    # -- worker thread ----------------------------------------------------------------
    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        steps = QgsProcessingMultiStepFeedback(2, feedback)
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
        log.line("[1/2] Copying the project...")
        log.line(f"[1/2] Project copied, layers keep their own data ({fmt_duration(self.copy_seconds)})")

    def _run(self, feedback, steps, log: RunLog, output: str) -> Dict[str, Any]:
        steps.setCurrentStep(1)
        base = [qgis_process.find_qgis_process(self.prefix)] + qgis_process.profile_arguments(self.settings_dir)
        base += ["run", self.xyz.id(), f"--PROJECT_PATH={self.project_copy}"]
        if self.ellipsoid and self.ellipsoid.upper() != "NONE":
            base.append(f"--ELLIPSOID={self.ellipsoid}")
        fixed = [f"--{k}={as_argument(v)}" for k, v in self.defaults.items()]

        def make_args(rect: Rect, zmin: int, zmax: int, out: str) -> List[str]:
            ext = f"{rect.xmin!r},{rect.xmax!r},{rect.ymin!r},{rect.ymax!r} [{self.crs.authid()}]"
            return base + [f"--EXTENT={ext}", f"--ZOOM_MIN={zmin}", f"--ZOOM_MAX={zmax}", f"--OUTPUT_FILE={out}"] + fixed

        how = "one process" if self.method == 0 else "parallel workers"
        log.start(f"[2/2] Starting {self.xyz.displayName()}: zooms {self.zoom_min}-{self.zoom_max}, {how}...")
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
        if feedback.isCanceled():
            return {}
        try:
            check_output(output, self.zoom_min, self.zoom_max)
        except (RuntimeError, sqlite3.Error) as e:
            raise QgsProcessingException(str(e)) from e
        con = sqlite3.connect(output)
        tiles = con.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
        con.close()
        log.done(f"[2/2] Generated {tiles} tiles; checked: the GeoPackage opens in GDAL")
        shutil.rmtree(self.temp, ignore_errors=True)
        return {self.OUTPUT_FILE: output, self.TILE_COUNT: tiles}


def check_readable(layers) -> None:
    """The separate qgis_process reads the saved project: what only lives in this QGIS
    session (temporary layers, unsaved edits) would be missing from its tiles."""
    for lyr in layers:
        if lyr.providerType() == "memory":
            raise QgsProcessingException(
                f"'{lyr.name()}' is a temporary layer: save it to a file first (the tiles are rendered in a "
                f"separate process, which cannot read it)")
        if isinstance(lyr, QgsVectorLayer) and lyr.isEditable() and lyr.isModified():
            raise QgsProcessingException(
                f"'{lyr.name()}' has unsaved edits: save them first (the tiles are rendered in a separate "
                f"process, which reads the saved data)")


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
