"""Generate XYZ tiles (GeoPackage) at full speed.

A plain Processing algorithm that chains built-in tools, like a Model Designer model:

1. Package Layers: the visible vector layers -> one GeoPackage, in the target CRS,
   layer filters applied, styles saved.
2. Copy the project into the temp folder (.qgz).
3. Point the copy's layers at the GeoPackage.
4. Remove the layer filters (the packaged data is already filtered).
5. Remove the fields the styles do not use.
6. Run the built-in "Generate XYZ tiles (GeoPackage)" on the copy with the fixed
   parameters from defaults.json, in its own qgis_process at normal priority
   (inside QGIS its threads may run at low priority and use only a few cores).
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
    QgsProcessingFeedback,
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
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QCoreApplication

from . import qgis_process
from .builtin_alg import ConfigError, as_argument, find_xyz_gpkg_algorithm, load_defaults
from .field_analysis import analyze_layer_fields
from .job_runner import JobsCanceled
from .parallel import check_output, run_parallel
from .scale_visibility import drawable_scale_ranges, symbol_reach
from .run_log import RunLog, fmt_duration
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
            "Runs the built-in 'Generate XYZ tiles (GeoPackage)' on a lean local copy of the project, "
            "at normal priority.\n\n"
            "Steps: Package Layers (visible vector layers, filtered, in the target CRS) - copy the project - "
            "point its layers to the package - remove filters and unused fields - generate the tiles.\n\n"
            "Tile generation method: 'Built-in tool' runs it once. 'Parallel workers' runs several copies "
            "at once, each on its own part of the map, and only where there are features; the parts are "
            "verified (no overlap, no gap) and merged into one GeoPackage.\n\n"
            "Metatile size: tiles rendered together as one image. Larger (e.g. 16) is faster where the whole "
            "map has features; 8 or smaller skips more where features are scattered. Tiles near metatile edges "
            "depend on it, so do not merge outputs made with different sizes.\n\n"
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
        self.visible_ids = [lyr.id() for lyr in root.layerOrder() if lyr.id() in visible]
        self.vector_ids = [i for i in self.visible_ids if isinstance(project.mapLayer(i), QgsVectorLayer)]
        if not self.visible_ids:
            raise QgsProcessingException(self.tr("The project has no visible layers"))
        for i in self.visible_ids:
            if i not in self.vector_ids:
                feedback.pushWarning(f"'{project.mapLayer(i).name()}' is not a vector layer: it is used as is "
                                     f"(from its original source)")

        rect = self.parameterAsExtent(parameters, self.EXTENT, context, self.crs)
        self.extent = f"{rect.xMinimum()!r},{rect.xMaximum()!r},{rect.yMinimum()!r},{rect.yMaximum()!r} " \
                      f"[{self.crs.authid()}]"
        self.zoom_min = self.parameterAsInt(parameters, self.ZOOM_MIN, context)
        self.zoom_max = self.parameterAsInt(parameters, self.ZOOM_MAX, context)
        self.cpu_percent = self.parameterAsInt(parameters, self.CPU_PERCENT, context)
        self.method = self.parameterAsEnum(parameters, self.METHOD, context)
        self.defaults["METATILESIZE"] = self.parameterAsInt(parameters, self.METATILESIZE, context)
        self.extent_rect = Rect(rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
        self.non_vector = len(self.visible_ids) != len(self.vector_ids)
        self.out_dir = self.parameterAsString(parameters, self.OUTPUT_DIR, context)
        self.ellipsoid = project.ellipsoid()
        self.scale_method = project.scaleMethod()
        self.prefix = QgsApplication.prefixPath()
        self.settings_dir = QgsApplication.qgisSettingsDirPath()

        self.temp = os.path.join(QgsProcessingUtils.tempFolder(context), f"qgis2rastertiles_{uuid.uuid4().hex[:8]}")
        os.makedirs(self.temp)
        self.project_copy = os.path.join(self.temp, "project.qgz")
        self.project_path = project.fileName()
        self.layer_names = [project.mapLayer(i).name() + ("" if i in self.vector_ids else " (not vector: original source)")
                            for i in self.visible_ids]
        t = time.monotonic()
        write_project_copy(project, self.project_copy)  # step 1 (needs the live project)
        self.copy_seconds = time.monotonic() - t
        return True

    # -- worker thread ----------------------------------------------------------------
    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        import processing

        steps = QgsProcessingMultiStepFeedback(4, feedback)
        run_dir = os.path.join(self.out_dir, "tiles_" + time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(run_dir, exist_ok=True)
        output = os.path.join(run_dir, OUTPUT_NAME)
        log = RunLog(feedback, os.path.join(run_dir, LOG_NAME))
        self._write_header(log, run_dir)
        try:
            result = self._run(processing, context, feedback, steps, log, output)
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
        log.line("[1/4] Copying the project...")
        log.line(f"[1/4] Project copied ({fmt_duration(self.copy_seconds)})")

    def _run(self, processing, context, feedback, steps, log: RunLog, output: str) -> Dict[str, Any]:
        # 2. Package Layers (its own messages, e.g. the list of packaged layers, are not shown)
        steps.setCurrentStep(1)
        package = os.path.join(self.temp, "data.gpkg")
        log.start(f"[2/4] Starting Package Layers: {len(self.vector_ids)} layer(s) -> {self.crs.authid()}...")
        quiet = QgsProcessingFeedback()
        steps.canceled.connect(quiet.cancel)
        quiet.progressChanged.connect(steps.setProgress)
        res = processing.run("native:package", {
            "LAYERS": self.vector_ids, "OUTPUT": package, "OVERWRITE": True, "SAVE_STYLES": True,
            "SAVE_METADATA": False, "SELECTED_FEATURES_ONLY": False, "EXPORT_RELATED_LAYERS": False,
            "CRS": self.crs}, context=context, feedback=quiet, is_child_algorithm=True)
        if steps.isCanceled():
            return {}
        uris = res["OUTPUT_LAYERS"]
        if len(uris) != len(self.vector_ids) or len(set(uris)) != len(uris):
            raise QgsProcessingException("Package Layers did not return one table per layer "
                                         "(do two layers have the same name?)")
        sources = dict(zip(self.vector_ids, uris))
        total, counts = check_feature_counts(context.project(), sources)
        log.done(f"[2/4] Packaged {len(uris)} layer(s), {total} features, none lost")

        # 3. Point the copy at the package, remove filters and unused fields
        steps.setCurrentStep(2)
        log.start("[3/4] Preparing the project copy...")
        dpi = float(self.defaults.get("DPI", self.xyz.parameterDefinition("DPI").defaultValue()))
        kept, dropped, renderers, scale_ranges, reach = prepare_project_copy(self.project_copy, sources,
                                                                             self.visible_ids, dpi)
        log.done(f"[3/4] Project copy uses the package; filters removed; {dropped} unused field(s) removed, "
                 f"{kept} kept")

        # 4. Generate XYZ tiles (GeoPackage): one process or parallel workers, normal priority
        steps.setCurrentStep(3)
        base = [qgis_process.find_qgis_process(self.prefix)] + qgis_process.profile_arguments(self.settings_dir)
        base += ["run", self.xyz.id(), f"--PROJECT_PATH={self.project_copy}"]
        if self.ellipsoid and self.ellipsoid.upper() != "NONE":
            base.append(f"--ELLIPSOID={self.ellipsoid}")
        fixed = [f"--{k}={as_argument(v)}" for k, v in self.defaults.items()]

        def make_args(rect: Rect, zmin: int, zmax: int, out: str) -> List[str]:
            ext = f"{rect.xmin!r},{rect.xmax!r},{rect.ymin!r},{rect.ymax!r} [{self.crs.authid()}]"
            return base + [f"--EXTENT={ext}", f"--ZOOM_MIN={zmin}", f"--ZOOM_MAX={zmax}", f"--OUTPUT_FILE={out}"] + fixed

        how = "one process" if self.method == 0 else "parallel workers"
        log.start(f"[4/4] Starting {self.xyz.displayName()}: zooms {self.zoom_min}-{self.zoom_max}, {how}...")
        try:
            if self.method == 0:
                qgis_process.run(make_args(self.extent_rect, self.zoom_min, self.zoom_max, output),
                                 os.path.join(self.temp, "qgis_process.log"), steps, self.cpu_percent)
            else:
                run_parallel(xyz=self.xyz, defaults=self.defaults, crs_authid=self.crs.authid(),
                             extent=self.extent_rect, zmin=self.zoom_min, zmax=self.zoom_max, make_args=make_args,
                             sources=sources, counts=counts, renderers=renderers, has_non_vector=self.non_vector,
                             output=output, work=self.temp, cpu_percent=self.cpu_percent, feedback=steps,
                             info=log.line, scale_ranges=scale_ranges, scale_method=self.scale_method,
                             ellipsoid=self.ellipsoid if self.ellipsoid.upper() != "NONE" else "",
                             reach=reach)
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
        log.done(f"[4/4] Generated {tiles} tiles; checked: the GeoPackage opens in GDAL")
        shutil.rmtree(self.temp, ignore_errors=True)
        return {self.OUTPUT_FILE: output, self.TILE_COUNT: tiles}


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


def check_feature_counts(project: QgsProject, sources: Dict[str, str]) -> tuple:
    """Packaged features per layer must equal the layer's features (its filter applied).

    Returns (total, {layer id: packaged count}).
    """
    total, counts = 0, {}
    for lid, uri in sources.items():
        src = project.mapLayer(lid)
        out = QgsVectorLayer(uri, "check", "ogr")
        try:
            n = out.featureCount()
        finally:
            sip.delete(out)
        expected = src.featureCount()
        if expected >= 0 and n != expected:
            raise QgsProcessingException(f"'{src.name()}': {expected} features in the project, {n} packaged")
        total += n
        counts[lid] = n
    return total, counts


def prepare_project_copy(path: str, sources: Dict[str, str], visible_ids: List[str], dpi: float = 96.0) -> tuple:
    """Steps 3-5 on the saved copy: GeoPackage sources, no filters, only used fields.

    The copy is read without resolving its original data sources, so the original
    data is not opened again. Returns (fields kept, fields removed, {layer id: renderer type},
    scale ranges in which any visible layer may draw, (pixels, map units) beyond a metatile from
    which QGIS still draws features or None if unknown; see scale_visibility).
    """
    p = QgsProject()
    kept = dropped = 0
    renderers: Dict[str, str] = {}
    try:
        if not p.read(path, Qgis.ProjectReadFlag.DontResolveLayers):
            raise QgsProcessingException(f"Cannot read the project copy: {p.error()}")
        for lid in [i for i in p.mapLayers() if i not in visible_ids]:
            p.removeMapLayer(lid)  # never rendered by the built-in tool
        for lid, uri in sources.items():
            lyr = p.mapLayer(lid)
            lyr.setDataSource(uri, lyr.name(), "ogr", False)  # False: keep the layer's own style
            if not lyr.isValid():
                raise QgsProcessingException(f"'{lyr.name()}' cannot use the packaged table {uri}")
            lyr.setSubsetString("")
            for join in list(lyr.vectorJoins()):  # joined values are packaged as real columns
                lyr.removeJoin(join.joinLayerId())
            provider_names = set(lyr.dataProvider().fields().names())
            for i in reversed(range(lyr.fields().count())):  # virtual fields are packaged as real columns
                if lyr.fields().fieldOrigin(i) == Qgis.FieldOrigin.Expression and \
                        lyr.fields().at(i).name() in provider_names:
                    lyr.removeExpressionField(i)
            needed = set(analyze_layer_fields(lyr).required)
            fields = lyr.dataProvider().fields()
            unused = [i for i in range(fields.count()) if fields.at(i).name() not in needed
                      and fields.at(i).name().lower() != "fid"]
            if unused:
                lyr.dataProvider().deleteAttributes(unused)
                lyr.updateFields()
            dropped += len(unused)
            kept += fields.count() - len(unused)
            renderers[lid] = lyr.renderer().type() if lyr.renderer() else ""
        scale_ranges = [r for lid in visible_ids if p.mapLayer(lid) is not None
                        for r in drawable_scale_ranges(p.mapLayer(lid))]
        reach = (0.0, 0.0)
        for lid in visible_ids:
            r = symbol_reach(p.mapLayer(lid), dpi) if p.mapLayer(lid) is not None else (0.0, 0.0)
            reach = None if r is None or reach is None else (max(reach[0], r[0]), max(reach[1], r[1]))
        p.setFilePathStorage(Qgis.FilePathType.Absolute)
        if not p.write(path):
            raise QgsProcessingException(f"Cannot save the project copy: {p.error()}")
    finally:
        p.clear()
    return kept, dropped, renderers, scale_ranges, reach
