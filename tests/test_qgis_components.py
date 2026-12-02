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

from src.algorithm import check_readable, write_project_copy  # noqa: E402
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
