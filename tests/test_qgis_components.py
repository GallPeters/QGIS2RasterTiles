"""QGIS tests: defaults.json, the project copy, the feature scan, scale visibility.

Run with the QGIS Python, e.g. on Windows/OSGeo4W:
    cd tests
    python-qgis-dev.bat -m unittest test_qgis_components -v
"""

import json
import os
import tempfile
import unittest

from qgis_fixtures import build_test_project, start_qgis  # noqa: E402

start_qgis()

from qgis.core import (  # noqa: E402
    Qgis,
    QgsProcessingException,
    QgsProject,
    QgsVectorLayer,
)

from src.algorithm import (  # noqa: E402
    check_providers,
    check_readable,
    python_provider_package,
    qgis_process_starts,
    write_project_copy,
)
from qgis.core import (  # noqa: E402
    QgsCoordinateReferenceSystem,
    QgsFields,
    QgsProviderMetadata,
    QgsProviderRegistry,
    QgsRectangle,
    QgsVectorDataProvider,
    QgsWkbTypes,
)

PY_PROVIDER = "q2rt_test_python_provider"


class _PythonProvider(QgsVectorDataProvider):
    """A data provider written in Python, as a plugin registers one (e.g. ST Geometry Provider)."""

    def __init__(self, uri="", options=QgsVectorDataProvider.ProviderOptions(),
                 flags=QgsVectorDataProvider.ReadFlags()):
        super().__init__(uri, options, flags)

    def name(self):
        return PY_PROVIDER

    def description(self):
        return PY_PROVIDER

    def isValid(self):  # noqa: N802
        return True

    def fields(self):
        return QgsFields()

    def wkbType(self):  # noqa: N802
        return QgsWkbTypes.Type.Point if hasattr(QgsWkbTypes, "Type") else QgsWkbTypes.Point

    def featureCount(self):  # noqa: N802
        return 0

    def crs(self):
        return QgsCoordinateReferenceSystem("EPSG:4326")

    def extent(self):
        return QgsRectangle()


_PY_METADATA = QgsProviderMetadata(PY_PROVIDER, PY_PROVIDER,
                                   lambda uri, options, flags=QgsVectorDataProvider.ReadFlags():
                                   _PythonProvider(uri, options, flags))
QgsProviderRegistry.instance().registerProvider(_PY_METADATA)

from src.builtin_alg import ConfigError, find_xyz_gpkg_algorithm, load_defaults  # noqa: E402
from src.qgis_process import last_percent, profile_arguments  # noqa: E402


class Defaults(unittest.TestCase):
    def setUp(self):
        self.alg = find_xyz_gpkg_algorithm()

    def write(self, data):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        self.addCleanup(os.remove, path)
        return path

    def test_shipped_defaults(self):
        d = load_defaults(self.alg)
        self.assertEqual(self.alg.id(), "native:tilesxyzgpkg")
        self.assertEqual(d["TILE_FORMAT"], 0)  # "PNG" -> enum index
        self.assertNotIn("METATILESIZE", d)  # set in the tool dialog
        self.assertEqual(d["TARGET_CRS"], "EPSG:4326")

    def test_errors(self):
        with self.assertRaisesRegex(ConfigError, "TYPO"):
            load_defaults(self.alg, self.write({"TYPO": 1}))
        with self.assertRaisesRegex(ConfigError, "ZOOM_MIN"):
            load_defaults(self.alg, self.write({"ZOOM_MIN": 3}))  # set by the plugin's own parameter
        with self.assertRaises(ConfigError):
            load_defaults(self.alg, self.write({"METATILESIZE": 16}))  # also a dialog parameter
        with self.assertRaisesRegex(ConfigError, "TILE_FORMAT"):
            load_defaults(self.alg, self.write({"TILE_FORMAT": "TIFF"}))


class ProjectCopy(unittest.TestCase):
    """Step 1 (the project copy), the readability check and the feature scan on the test project."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.project = QgsProject.instance()
        assert cls.project.read(build_test_project(os.path.join(cls.tmp.name, "src")))

    @classmethod
    def tearDownClass(cls):
        cls.project.clear()
        cls.tmp.cleanup()

    def test_copy_keeps_the_layers_own_data(self):
        poi = self.project.mapLayersByName("poi")[0]
        copy = os.path.join(self.tmp.name, "copy.qgz")
        name = self.project.fileName()
        write_project_copy(self.project, copy)
        self.assertEqual(self.project.fileName(), name)  # the open project is unchanged
        p = QgsProject()
        self.assertTrue(p.read(copy))
        c = p.mapLayersByName("poi")[0]
        self.assertEqual(c.source(), poi.source())  # the original data, not a package
        self.assertEqual(c.subsetString(), poi.subsetString())  # its filter
        self.assertEqual(c.featureCount(), 342)
        self.assertIn("label_txt", [f.name() for f in c.fields()])  # its virtual field
        self.assertEqual([lyr.name() for lyr in p.layerTreeRoot().layerOrder()],
                         [lyr.name() for lyr in self.project.layerTreeRoot().layerOrder()])
        self.assertEqual(p.scaleMethod(), Qgis.ScaleCalculationMethod.AtEquator)
        p.clear()

    def test_check_readable(self):
        check_readable(list(self.project.mapLayers().values()))  # files only: fine
        mem = QgsVectorLayer("Point?crs=EPSG:4326", "scratch", "memory")
        with self.assertRaisesRegex(QgsProcessingException, "temporary layer"):
            check_readable([mem])
        roads = self.project.mapLayersByName("roads")[0]
        roads.startEditing()
        try:
            roads.deleteFeature(next(roads.getFeatures()).id())
            with self.assertRaisesRegex(QgsProcessingException, "unsaved edits"):
                check_readable([roads])
        finally:
            roads.rollBack()

    def test_check_providers(self):
        layers = list(self.project.mapLayers().values())
        check_providers(layers, starts=lambda pkg: self.fail("QGIS's own providers need no plugin"))
        self.assertTrue(all(python_provider_package(lyr) is None for lyr in layers))
        lyr = QgsVectorLayer("x", "plugin layer", PY_PROVIDER)
        self.assertTrue(lyr.isValid())
        self.assertEqual(python_provider_package(lyr), __name__.split(".")[0])
        check_providers([lyr], starts=lambda pkg: None)  # the plugin is started by qgis_process
        with self.assertRaisesRegex(QgsProcessingException, "'plugin layer': read by .*hasProcessingProvider"):
            check_providers([lyr], starts=lambda pkg: "no hasProcessingProvider=yes")
        self.assertIn("not a QGIS plugin", qgis_process_starts("no_such_package_xyz"))

    def test_scan_reads_the_layer_as_the_renderer(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsVectorLayerFeatureSource
        from src.occupancy_scan import scan_source
        from src.partition import Occupancy
        from src.tile_grid import Rect, TileGrid
        poi = self.project.mapLayersByName("poi")[0]  # EPSG:3857, filter "id % 7 <> 0"
        g = TileGrid.for_target("EPSG:4326", (-180, 180, -90, 90), 2, 1, 256, 256)
        occ = Occupancy(g, Rect(34.70, 31.98, 34.90, 32.18), [16], 8, 1)
        total, with_geom, ok = scan_source(QgsVectorLayerFeatureSource(poi), QgsCoordinateReferenceSystem("EPSG:4326"),
                                           self.project.transformContext(), occ, lambda: False)
        self.assertEqual((total, with_geom, ok), (342, 342, True))  # filtered, all transformed
        self.assertGreater(occ.zooms[16].occupied_count, 0)


class ScaleVisibility(unittest.TestCase):
    """drawable_scale_ranges on real styles; metatile scales from QgsMapSettings."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # clones keep the files open
        cls.project = QgsProject()
        assert cls.project.read(build_test_project(os.path.join(cls.tmp.name, "src")))

    @classmethod
    def tearDownClass(cls):
        cls.project.clear()
        cls.tmp.cleanup()

    def layer(self, name):
        return self.project.mapLayersByName(name)[0]

    def test_unlimited_styles_draw_at_every_scale(self):
        from src.scale_visibility import ALL, drawable_scale_ranges
        for name in ("poi", "roads", "parks"):
            self.assertIn(ALL, drawable_scale_ranges(self.layer(name)), name)

    def test_layer_rule_and_label_ranges(self):
        from qgis.core import QgsRuleBasedRenderer
        from src.scale_visibility import drawable_scale_ranges
        lyr = self.layer("poi").clone()  # rule-based renderer + rule-based labels
        lyr.setScaleBasedVisibility(True)
        lyr.setMinimumScale(50000)  # layer visible from 1:50,000 inwards
        r = drawable_scale_ranges(lyr)
        self.assertTrue(r and all(lo == 0 and hi == 50000 for lo, hi in r))
        # every renderer rule limited to 1:10,000 - 1:1,000; labels disabled
        rules = lyr.renderer().rootRule().children()
        for rule in rules:
            rule.setMinimumScale(10000)
            rule.setMaximumScale(1000)
        lyr.setLabelsEnabled(False)
        self.assertEqual(drawable_scale_ranges(lyr), [(1000, 10000)] * len(rules))
        # a deactivated rule draws nothing; a rule without symbol only through its children
        for rule in rules:
            rule.setActive(False)
        self.assertEqual(drawable_scale_ranges(lyr), [])
        root = QgsRuleBasedRenderer.Rule(None)
        # Rule(symbol, maximumScale = zoomed-in limit, minimumScale = zoomed-out limit)
        parent = QgsRuleBasedRenderer.Rule(None, 0, 20000)
        parent.appendChild(QgsRuleBasedRenderer.Rule(rules[0].symbol().clone(), 5000, 0))
        root.appendChild(parent)
        lyr.setRenderer(QgsRuleBasedRenderer(root))
        lyr.setScaleBasedVisibility(False)
        self.assertEqual(drawable_scale_ranges(lyr), [(5000, 20000)])  # child within its parent

    def test_simple_label_range(self):
        from src.scale_visibility import drawable_scale_ranges
        lyr = self.layer("parks").clone()
        lab = lyr.labeling().clone()
        s = lab.settings()
        s.scaleVisibility = True
        s.minimumScale, s.maximumScale = 8000, 0
        lab.setSettings(s)
        lyr.setLabeling(lab)
        lyr.setRenderer(None)
        self.assertEqual(drawable_scale_ranges(lyr), [(0, 8000)])

    def test_symbol_reach(self):
        from qgis.core import Qgis, QgsProperty, QgsSymbol
        from src.scale_visibility import symbol_reach
        lyr = self.layer("roads").clone()  # categorized: several symbols
        self.assertEqual(symbol_reach(lyr, 96), (0.0, 0.0))
        r = lyr.renderer()
        self.assertGreater(len(r.categories()), 1)
        for i, cat in enumerate(r.categories()):
            sym = cat.symbol().clone()
            sym.setExtentBuffer(10 if i == 0 else 2)
            sym.setExtentBufferSizeUnit(Qgis.RenderUnit.Millimeters)
            r.updateCategorySymbol(i, sym)
        px, units = symbol_reach(lyr, 96)
        self.assertAlmostEqual(px, 10 * 96 / 25.4)
        self.assertEqual(units, 0.0)
        cats = r.categories()  # keep the list: a category's symbol lives in it
        sym = cats[0].symbol().clone()
        sym.setExtentBuffer(500)
        sym.setExtentBufferSizeUnit(Qgis.RenderUnit.MapUnits)
        r.updateCategorySymbol(0, sym)
        self.assertEqual(symbol_reach(lyr, 96)[1], 500)
        cats = r.categories()
        sym = cats[0].symbol().clone()
        sym.dataDefinedProperties().setProperty(QgsSymbol.Property.ExtentBuffer, QgsProperty.fromExpression("5"))
        r.updateCategorySymbol(0, sym)
        self.assertIsNone(symbol_reach(lyr, 96))  # data-defined: unknown

    def test_metatile_scales_equal_qgis_map_settings(self):
        from qgis.core import Qgis, QgsCoordinateReferenceSystem, QgsMapSettings, QgsRectangle
        from qgis.PyQt.QtCore import QSize
        from src.scale_visibility import metatile_row_scales
        from src.tile_grid import Rect, TileGrid
        g = TileGrid.for_target("EPSG:4326", (-180, 180, -90, 90), 2, 1, 256, 256)
        ext = Rect(34.2, 29.45, 35.95, 33.35)
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
        for method in (Qgis.ScaleCalculationMethod.AtEquator, Qgis.ScaleCalculationMethod.HorizontalMiddle):
            mg = g.metatile_grid(ext, 12, 8)
            scales = metatile_row_scales(g, mg, crs, 96, method, "EPSG:7030")
            self.assertEqual(sorted(scales), list(range(mg.meta_rows)))
            for j in (0, mg.meta_rows - 1):  # any metatile of the row, as the built-in tool sets it up
                span = mg.tile_span(mg.meta_cols - 1, mg.meta_cols - 1, j, j)
                b = g.range_bounds(span)
                s = QgsMapSettings()
                s.setExtent(QgsRectangle(b.xmin, b.ymin, b.xmax, b.ymax))
                s.setDestinationCrs(crs)
                s.setEllipsoid("EPSG:7030")
                s.setOutputDpi(96)
                s.setScaleMethod(method)
                s.setOutputSize(QSize(256 * span.cols, 256 * span.rows))
                self.assertAlmostEqual(scales[j] / s.scale(), 1.0, places=9)
            if method == Qgis.ScaleCalculationMethod.AtEquator:
                self.assertAlmostEqual(min(scales.values()) / max(scales.values()), 1.0, places=9)
            else:  # depends on the latitude: smaller towards the north
                self.assertLess(scales[0], scales[mg.meta_rows - 1])


class QgisProcessHelpers(unittest.TestCase):
    def test_progress_parsing(self):
        self.assertEqual(last_percent("0...10...20...30"), 20)
        self.assertEqual(last_percent("0...10...20...30..."), 30)
        self.assertIsNone(last_percent("starting"))

    def test_profile_arguments(self):
        a = profile_arguments("C:/x/QGIS/QGIS4/profiles/work/")
        self.assertEqual(a[:2], ["--profile", "work"])
        self.assertEqual(profile_arguments("/tmp/elsewhere/"), [])


if __name__ == "__main__":
    unittest.main()


class CheckDrawn(unittest.TestCase):
    """Parallel workers: empty parts where the scan found features are an error, not an empty result."""

    def part(self, d, name, rows):
        import sqlite3
        path = os.path.join(d, name + ".gpkg")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE tiles (zoom_level INT, tile_column INT, tile_row INT, tile_data BLOB)")
        con.executemany("INSERT INTO tiles VALUES (?, ?, ?, x'00')", rows)
        con.commit()
        con.close()
        return path

    def test_check_drawn(self):
        from src.parallel import check_drawn
        from src.partition import Job, PlanError
        from src.tile_grid import Rect
        r = Rect(0, 0, 1, 1)
        with tempfile.TemporaryDirectory() as d:
            out = {"a": self.part(d, "a", []), "b": self.part(d, "b", [])}
            with_features = [Job("a", 16, 16, r, 1, 500, 1.0), Job("b", 16, 16, r, 1, 0, 1.0)]
            with self.assertRaisesRegex(PlanError, "the workers drew nothing.*500 features"):
                check_drawn(with_features, out, d)
            check_drawn([Job("a", 16, 16, r, 1, 0, 1.0), Job("b", 16, 16, r, 1, 0, 1.0)], out, d)  # nothing to draw
            out["b"] = self.part(d, "b2", [(16, 1, 1)])
            check_drawn(with_features, out, d)  # one tile is enough


class LocalCopy(unittest.TestCase):
    """Layer data "Local copy": features, filter, ids, fields; the project copy points at the copies."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.project = QgsProject()
        assert cls.project.read(build_test_project(os.path.join(cls.tmp.name, "src")))

    @classmethod
    def tearDownClass(cls):
        cls.project.clear()
        cls.tmp.cleanup()

    def item(self, lyr, rect=None):
        from src.local_copy import LayerToCopy
        dp = lyr.dataProvider()
        return LayerToCopy(lyr.id(), lyr.name(), dp.featureSource(), dp.fields(), dp.wkbType(), lyr.crs(),
                           dp.name(), dp.featureCount(), rect=rect)

    def copy(self, lyr, name, rect=None):
        from qgis.core import QgsCoordinateTransformContext
        from src.local_copy import copy_layer, copy_source
        path = os.path.join(self.tmp.name, name + ".gpkg")
        n = copy_layer(self.item(lyr, rect), path, QgsCoordinateTransformContext(), lambda: False, lambda w: None)
        return n, QgsVectorLayer(copy_source(path), name, "ogr")

    def test_filtered_gpkg_layer(self):
        poi = self.project.mapLayersByName("poi")[0]  # GeoPackage, filter "id % 7 <> 0"
        n, c = self.copy(poi, "poi")
        self.assertEqual(n, 342)
        self.assertEqual(c.featureCount(), 342)
        self.assertEqual(c.crs(), poi.crs())
        self.assertEqual({f.id() for f in c.getFeatures()}, {f.id() for f in poi.getFeatures()})
        self.assertEqual([f.name() for f in c.fields()], [f.name() for f in poi.dataProvider().fields()])
        a = {f.id(): (f.attributes(), f.geometry().asWkb()) for f in poi.dataProvider().getFeatures()}
        for f in c.getFeatures():
            self.assertEqual((f.attributes(), f.geometry().asWkb()), a[f.id()])

    def test_ids_kept_without_fid_field(self):
        from qgis.core import QgsFeature, QgsGeometry, QgsPointXY
        m = QgsVectorLayer("Point?crs=EPSG:2039&field=FID:integer&field=name:string", "m", "memory")
        fs = []
        for i in range(1, 7):
            f = QgsFeature(m.fields())
            f.setAttributes([100 + i, f"n{i}"])
            f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(i, i)))
            fs.append(f)
        m.dataProvider().addFeatures(fs)
        m.dataProvider().deleteFeatures([2, 5])
        n, c = self.copy(m, "mem")
        self.assertEqual(n, 4)
        self.assertEqual(sorted(f.id() for f in c.getFeatures()), [1, 3, 4, 6])  # the ids, not 1..4
        self.assertEqual([f.name() for f in c.fields()], ["fid_1", "FID", "name"])  # FID is a field of its own
        self.assertEqual(sorted(f["FID"] for f in c.getFeatures()), [101, 103, 104, 106])

    def test_empty_copy_keeps_the_fields(self):
        from qgis.core import QgsCoordinateTransformContext
        from src.local_copy import copy_layer, copy_source
        poi = self.project.mapLayersByName("poi")[0]
        item = self.item(poi)
        item.empty = True
        path = os.path.join(self.tmp.name, "poi_empty.gpkg")
        self.assertEqual(copy_layer(item, path, QgsCoordinateTransformContext(), lambda: False, lambda w: None), 0)
        c = QgsVectorLayer(copy_source(path), "e", "ogr")
        self.assertTrue(c.isValid())
        self.assertEqual(c.featureCount(), 0)
        self.assertEqual([f.name() for f in c.fields()], [f.name() for f in poi.dataProvider().fields()])

    def test_rect(self):
        from qgis.core import QgsRectangle
        poi = self.project.mapLayersByName("poi")[0]
        e = poi.extent()
        half = QgsRectangle(e.xMinimum(), e.yMinimum(), e.center().x(), e.yMaximum())
        n, c = self.copy(poi, "poi_half", half)
        self.assertTrue(0 < n < 342)
        self.assertTrue(all(half.intersects(f.geometry().boundingBox()) for f in c.getFeatures()))

    def test_project_points_at_copies(self):
        from src.local_copy import copy_layers_needed, point_project_to_copies
        qgs = os.path.join(self.tmp.name, "copy.qgs")
        write_project_copy(self.project, qgs)
        visible = [lyr for lyr in self.project.layerTreeRoot().layerOrder()
                   if self.project.layerTreeRoot().findLayer(lyr.id()).isVisible()]
        layers = copy_layers_needed(visible)
        paths = {}
        for lyr in layers:
            n, c = self.copy(lyr, "p_" + lyr.name())
            paths[lyr.id()] = c.source().split("|")[0]
        self.assertEqual(point_project_to_copies(qgs, paths), len(layers))
        p = QgsProject()
        self.assertTrue(p.read(qgs))
        for lyr in layers:
            c = p.mapLayer(lyr.id())
            self.assertTrue(c.isValid(), lyr.name())
            self.assertEqual(c.providerType(), "ogr")
            self.assertTrue(c.source().startswith(paths[lyr.id()]))
            self.assertEqual(c.subsetString(), "")  # applied while copying
            self.assertEqual(c.renderer().type(), lyr.renderer().type())
            self.assertEqual(c.labelsEnabled(), lyr.labelsEnabled())
            self.assertEqual(c.featureCount(), lyr.featureCount())
            self.assertEqual([f.name() for f in c.fields()], [f.name() for f in lyr.fields()])  # virtual fields too
        hidden = self.project.mapLayersByName("hidden")[0]
        self.assertNotIn(hidden.id(), paths)  # not drawn: not copied
        self.assertEqual(p.mapLayer(hidden.id()).source(), hidden.source())
        p.clear()


class ProjectFunctions(unittest.TestCase):
    """Project functions reach qgis_process: code read only when loaded here, run in the worker."""

    CODE = ("from qgis.core import *\n\n"
            "@qgsfunction(group='Custom', referenced_columns=[])\n"
            "def q2rt_test_twice(x, feature, parent):\n"
            "    return 2 * x\n")

    def test_function_names(self):
        from src.project_functions import function_names
        self.assertEqual(function_names(self.CODE), ["q2rt_test_twice"])
        self.assertEqual(function_names("def plain(): pass\n"), [])
        self.assertEqual(function_names("this is not python ("), [])

    def test_code_passed_only_when_loaded_here(self):
        from qgis.core import QgsExpression
        from src.project_functions import loaded_project_code
        p = QgsProject()
        self.assertIsNone(loaded_project_code(p))  # no project functions
        p.writeEntry("ExpressionFunctions", "/pythonCode", self.CODE.replace("twice", "never"))
        self.assertFalse(QgsExpression.isFunctionName("q2rt_test_never"))
        self.assertIsNone(loaded_project_code(p))  # not loaded here (untrusted): the built-in draws without them

    def test_worker_loads_the_code(self):
        from qgis.core import QgsExpression, QgsExpressionContext
        from src import project_functions as pf
        with tempfile.TemporaryDirectory() as d:
            path = pf.write_code(self.CODE, d)
            os.environ[pf.ENV] = path
            try:
                self.assertEqual(pf.load_from_environment(), ["q2rt_test_twice"])
            finally:
                del os.environ[pf.ENV]
        self.assertEqual(QgsExpression("q2rt_test_twice(21)").evaluate(QgsExpressionContext()), 42)
        p = QgsProject()
        p.writeEntry("ExpressionFunctions", "/pythonCode", self.CODE)
        self.assertEqual(pf.loaded_project_code(p), self.CODE)  # now loaded: passed on to the workers
        self.assertIsNone(pf.load_from_environment())  # no variable: nothing to do (the QGIS window)
