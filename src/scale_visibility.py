"""Where can anything be drawn? Scale ranges of the layers vs the scale of each metatile.

The built-in tool renders every metatile with its own QgsMapSettings (extent,
output size, DPI, target CRS, ellipsoid, the project's scale method) and QGIS
skips a layer, a renderer rule, a label rule or a labeling setting whose scale
range excludes that map scale. Metatiles where nothing can be drawn produce no
tiles when empty tiles are skipped, so they need not be rendered.

* :func:`drawable_scale_ranges` reads a layer's style and returns the scale
  ranges in which it MAY draw something. Anything it does not understand counts
  as "may draw at every scale", so the result is never too small.
* :func:`metatile_row_scales` asks QGIS for the scale of each metatile row,
  with map settings built like the built-in tool's (``mapSettingsForTile``).
  In a geographic CRS the scale depends on the latitude, so it is computed per
  metatile row; the metatile width does not change it.
* :func:`drawable_rows` compares both with a safety margin.
"""

from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

#: (most zoomed in, most zoomed out) scale denominators in which something may be drawn.
Interval = Tuple[float, float]
ALL: Interval = (0.0, math.inf)
#: A layer counts as visible if its range comes within this factor of the metatile's scale.
SCALE_MARGIN = 1.05


def _interval(minimum_scale: float, maximum_scale: float) -> Interval:
    """QGIS convention: minimumScale = most zoomed OUT limit, maximumScale = most zoomed IN limit; 0 = none."""
    lo = maximum_scale if maximum_scale and maximum_scale > 0 else 0.0
    hi = minimum_scale if minimum_scale and minimum_scale > 0 else math.inf
    return lo, hi


def _intersect(a: Interval, b: Interval) -> Optional[Interval]:
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return (lo, hi) if lo <= hi else None


def may_draw(ranges: Iterable[Interval], scale: float, margin: float = SCALE_MARGIN) -> bool:
    """True if any range comes within ``margin`` of ``scale``."""
    lo, hi = scale / margin, scale * margin
    return any(r[0] <= hi and lo <= r[1] for r in ranges)


def drawable_rows(row_scales: Dict[int, float], ranges: Sequence[Interval], margin: float = SCALE_MARGIN) -> Set[int]:
    """Metatile rows (by index) where at least one range may draw."""
    return {j for j, s in row_scales.items() if may_draw(ranges, s, margin)}


# ---------------------------------------------------------------------------
# QGIS part
# ---------------------------------------------------------------------------
def drawable_scale_ranges(layer) -> List[Interval]:
    """Scale ranges in which ``layer`` may draw anything (symbols, labels, diagrams)."""
    from qgis.core import QgsVectorLayer

    base = _interval(layer.minimumScale(), layer.maximumScale()) if layer.hasScaleBasedVisibility() else ALL
    if not isinstance(layer, QgsVectorLayer):
        return [base]
    parts: List[Interval] = []
    renderer = layer.renderer()
    if renderer is not None:
        if renderer.type() == "RuleRenderer":
            _rule_ranges(renderer.rootRule(), ALL, parts, lambda r: r.symbol() is not None)
        else:
            parts.append(ALL)  # categorized, graduated, single symbol, ...: no own scale limits
    if layer.labelsEnabled() and layer.labeling() is not None:
        parts.extend(_labeling_ranges(layer.labeling()))
    if layer.diagramsEnabled():
        parts.append(ALL)
    out = []
    for p in parts:
        r = _intersect(p, base)
        if r is not None:
            out.append(r)
    return out


def _rule_ranges(rule, parent: Interval, out: List[Interval], draws) -> None:
    """Rule-based renderer / labeling: a rule is active within its own and all its parents' ranges."""
    if not rule.active():
        return
    own = _interval(rule.minimumScale(), rule.maximumScale()) if rule.dependsOnScale() else ALL
    r = _intersect(parent, own)
    if r is None:
        return
    if draws(rule):
        out.append(r)
    for child in rule.children():
        _rule_ranges(child, r, out, draws)


def _settings_range(settings) -> Optional[Interval]:
    if settings is None or not settings.drawLabels:
        return None
    return _interval(settings.minimumScale, settings.maximumScale) if settings.scaleVisibility else ALL


def _labeling_ranges(labeling) -> List[Interval]:
    kind = labeling.type()
    if kind == "simple":
        r = _settings_range(labeling.settings())
        return [r] if r is not None else []
    if kind == "rule-based":
        out: List[Interval] = []

        def walk(rule, parent: Interval) -> None:
            if not rule.active():
                return
            own = _interval(rule.minimumScale(), rule.maximumScale()) if rule.dependsOnScale() else ALL
            r = _intersect(parent, own)
            if r is None:
                return
            s = _settings_range(rule.settings())
            if s is not None:  # a rule labels within its rule range AND its settings' range
                rs = _intersect(r, s)
                if rs is not None:
                    out.append(rs)
            for child in rule.children():
                walk(child, r)

        walk(labeling.rootRule(), ALL)
        return out
    return [ALL]  # unknown labeling type: may draw anywhere


def symbol_reach(layer, dpi: float) -> Optional[Tuple[float, float]]:
    """How far beyond a metatile QGIS fetches this layer's features: (pixels, map units).

    QGIS renders, in each metatile, only the features intersecting the metatile
    extent grown by the largest symbol "extent buffer" of the renderer
    (QgsFeatureRenderer::modifyRequestExtent / maximumExtentBuffer); the map's own
    extent buffer is 0 in the built-in tool. Returns None when the reach cannot be
    known in advance (data-defined buffer, units that depend on the location).
    """
    from qgis.core import Qgis, QgsRenderContext, QgsSymbol, QgsVectorLayer
    if not isinstance(layer, QgsVectorLayer) or layer.renderer() is None:
        return 0.0, 0.0
    px = units = 0.0
    for sym in layer.renderer().symbols(QgsRenderContext()):
        if sym is None:
            continue
        if sym.dataDefinedProperties().property(QgsSymbol.Property.ExtentBuffer).isActive():
            return None
        v = sym.extentBuffer()
        if v <= 0:
            continue
        unit = sym.extentBufferSizeUnit()
        if unit == Qgis.RenderUnit.Pixels:
            px = max(px, v)
        elif unit == Qgis.RenderUnit.Millimeters:
            px = max(px, v * dpi / 25.4)
        elif unit == Qgis.RenderUnit.Points:
            px = max(px, v * dpi / 72.0)
        elif unit == Qgis.RenderUnit.Inches:
            px = max(px, v * dpi)
        elif unit == Qgis.RenderUnit.MapUnits:
            s = sym.mapUnitScale()
            if s.minSizeMMEnabled or s.maxSizeMMEnabled or s.minScale or s.maxScale:
                return None
            units = max(units, v)
        else:
            return None
    return px, units


def metatile_row_scales(grid, mgrid, crs, dpi: float, scale_method, ellipsoid: str,
                        transform_context=None) -> Dict[int, float]:
    """QGIS's own map scale of every metatile row of ``mgrid``, as the built-in tool sets it up."""
    from qgis.core import QgsMapSettings, QgsRectangle
    from qgis.PyQt.QtCore import QSize

    out: Dict[int, float] = {}
    for j in range(mgrid.meta_rows):
        span = mgrid.tile_span(0, 0, j, j)  # metatile (0, j): the real extent of row j's metatiles
        r = grid.range_bounds(span)
        n_cols, n_rows = span.max_col - span.min_col + 1, span.max_row - span.min_row + 1
        s = QgsMapSettings()
        s.setExtent(QgsRectangle(r.xmin, r.ymin, r.xmax, r.ymax))
        s.setDestinationCrs(crs)
        if transform_context is not None:
            s.setTransformContext(transform_context)
        if ellipsoid:
            s.setEllipsoid(ellipsoid)
        s.setOutputDpi(dpi)
        s.setScaleMethod(scale_method)
        s.setOutputSize(QSize(grid.tile_width_px * n_cols, grid.tile_height_px * n_rows))
        out[j] = s.scale()
    return out
