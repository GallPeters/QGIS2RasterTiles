"""Local copy of the vector layers (the "Local copy" layer data).

Every vector layer the tiles need (the visible ones and the layers they join) is
read once in this QGIS session - through its own data provider, so whatever reads
it (Oracle, PostGIS, a plugin's provider such as ST Geometry) is used only here -
and written to a GeoPackage in the run's temp folder. The project copy is then
pointed at these files: the qgis_process workers never open the original data.

What is kept: the layer's filter (applied while reading), its CRS, every field and
the feature ids (written to the GeoPackage's fid column), so styles, labels, rules,
joins, virtual fields and auxiliary storage work as on the original layer.

Only the features that can be drawn are copied: those intersecting the area of the
tiles of the lowest requested zoom at which the layer is drawn (its scale ranges:
layer, renderer rules, labels), grown by its largest symbol extent buffer (QGIS
fetches nothing else for a metatile). A layer drawn at none of the requested zooms
gets an empty copy. Joined layers and layers whose reach is unknown are copied whole.

A copy has a new spatial index: where features overlap, QGIS may read them in
another order than from the original data, so such tiles can differ from the
built-in tool's on the original data (not between runs on the same copy).
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

COPY_TABLE = "data"


@dataclass
class LayerToCopy:
    layer_id: str
    name: str
    source: object       # QgsAbstractFeatureSource of the layer's data provider (made in the main thread)
    fields: object       # QgsFields of the data provider
    wkb_type: object
    crs: object          # the layer's CRS (the data is written as QGIS interprets it, not reprojected)
    provider: str
    feature_count: int
    rect: object = None  # copy only the features in this QgsRectangle (layer CRS); None = every feature
    empty: bool = False  # drawn at none of the requested zooms: the copy keeps the fields, no feature
    path: str = ""


def copy_layers_needed(visible_vectors) -> List:
    """The visible vector layers and, recursively, the layers they join (in that order, no repeats)."""
    out, seen = [], set()
    stack = list(visible_vectors)
    while stack:
        lyr = stack.pop(0)
        if lyr.id() in seen:
            continue
        seen.add(lyr.id())
        out.append(lyr)
        for j in lyr.vectorJoins():
            jl = j.joinLayer()
            if jl is not None and jl.id() not in seen:
                stack.append(jl)
    return out


def fid_field_name(fields, provider: str) -> Optional[str]:
    """Name of the fid column to write, or None when the source already has it.

    A GeoPackage (ogr) source shows its fid column as a field named 'fid' whose values are
    the feature ids: it is copied as is. Any other source gets a new column; when one of
    its fields is already called fid (any case), the new column gets another name.
    """
    names = {fields.at(i).name().lower() for i in range(fields.count())}
    if provider == "ogr" and "fid" in names:
        return None
    name, n = "fid", 1
    while name.lower() in names:
        name, n = f"fid_{n}", n + 1
    return name


def copy_layer(item: LayerToCopy, path: str, transform_context, is_canceled: Callable[[], bool],
               progress: Callable[[int], None]) -> int:
    """Write the features of ``item`` (only those in ``item.rect`` when it is set) to ``path``.

    Returns the number of features written. Raises RuntimeError on a write error.
    """
    from qgis.core import QgsFeature, QgsFeatureRequest, QgsField, QgsFields, QgsVectorFileWriter
    try:
        from qgis.PyQt.QtCore import QMetaType
        int64 = QMetaType.Type.LongLong
    except (ImportError, AttributeError):  # Qt5
        from qgis.PyQt.QtCore import QVariant
        int64 = QVariant.LongLong

    fid_name = fid_field_name(item.fields, item.provider)
    out_fields = QgsFields()
    if fid_name is not None:
        out_fields.append(QgsField(fid_name, int64))
    for i in range(item.fields.count()):
        out_fields.append(item.fields.at(i))
    fid_index = out_fields.lookupField(fid_name or "fid")

    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = "GPKG"
    opts.layerName = COPY_TABLE
    opts.fileEncoding = "UTF-8"
    if fid_name is not None:
        opts.layerOptions = [f"FID={fid_name}"]
    writer = QgsVectorFileWriter.create(path, out_fields, item.wkb_type, item.crs, transform_context, opts)
    if writer is None or writer.hasError():
        raise RuntimeError(f"cannot create the copy of '{item.name}' ({path}): "
                           f"{writer.errorMessage() if writer else 'no writer'}")
    req = QgsFeatureRequest()
    if item.rect is not None:
        req.setFilterRect(item.rect)
    written = 0
    shift = 1 if fid_name is not None else 0
    try:
        for f in ([] if item.empty else item.source.getFeatures(req)):
            out = QgsFeature(out_fields, f.id())
            attrs = list(f.attributes())
            out.setAttributes(([f.id()] if shift else []) + attrs)
            if not shift:
                out.setAttribute(fid_index, f.id())
            if f.hasGeometry():
                out.setGeometry(f.geometry())
            if not writer.addFeature(out):
                raise RuntimeError(f"cannot write feature {f.id()} of '{item.name}': {writer.errorMessage()}")
            written += 1
            if written % 2000 == 0:
                progress(written)
                if is_canceled():
                    break
        writer.flushBuffer()
    finally:
        del writer
    return written


def copy_source(path: str) -> str:
    """The ogr data source of a copy."""
    return f"{path}|layername={COPY_TABLE}"


def point_project_to_copies(project_path: str, copies: Dict[str, str]) -> int:
    """Point the layers ``copies`` (layer id -> GeoPackage path) of a .qgs file at their copies.

    Changes only each layer's data source and provider (and the same two values in the
    layer tree); style, labels, filters of other layers, joins and ids stay. Returns the
    number of layers changed.
    """
    with open(project_path, encoding="utf-8") as fh:
        text = fh.read()
    start = text.find("<qgis")
    if start < 0:
        raise RuntimeError(f"not a QGIS project file: {project_path}")
    prolog, root = text[:start], ET.fromstring(text[start:])
    changed = 0
    for ml in root.iter("maplayer"):
        lid = (ml.findtext("id") or "").strip()
        if lid not in copies:
            continue
        ds = ml.find("datasource")
        if ds is None:
            ds = ET.SubElement(ml, "datasource")
        ds.text = copy_source(copies[lid])
        prov = ml.find("provider")
        if prov is None:
            prov = ET.SubElement(ml, "provider")
        prov.text = "ogr"
        prov.set("encoding", "UTF-8")
        changed += 1
    for node in root.iter("layer-tree-layer"):
        lid = node.get("id")
        if lid in copies:
            node.set("source", copy_source(copies[lid]))
            node.set("providerKey", "ogr")
    if changed != len(copies):
        raise RuntimeError(f"{len(copies) - changed} copied layer(s) not found in {project_path}")
    with open(project_path, "w", encoding="utf-8") as fh:
        fh.write(prolog + ET.tostring(root, encoding="unicode"))
    return changed


def layer_rect(target_rect, target_crs, layer_crs, transform_context):
    """``target_rect`` (QgsRectangle in the target CRS) in the layer's CRS, or None (copy everything)
    when it covers the whole world or cannot be transformed."""
    from qgis.core import QgsCoordinateTransform, QgsCsException, QgsRectangle
    if target_rect is None:
        return None
    if target_crs == layer_crs:
        return QgsRectangle(target_rect)
    try:
        ct = QgsCoordinateTransform(target_crs, layer_crs, transform_context)
        r = ct.transformBoundingBox(target_rect)
    except QgsCsException:
        return None
    if r.isNull() or r.isEmpty() or not all(map(_finite, (r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum()))):
        return None
    return r


def _finite(v: float) -> bool:
    return v == v and v not in (float("inf"), float("-inf"))


def drawn_area(grid, extent, zmin: int, reach) -> Optional[object]:
    """Rect (target CRS) outside which no feature is drawn in any requested tile, or None (unknown).

    The built-in tool renders metatiles clipped to the tile range of each zoom; the range
    of the lowest zoom covers those of the higher zooms. QGIS fetches for a metatile only
    the features intersecting it grown by the symbols' extent buffer (``reach``: pixels,
    map units), widest at the lowest zoom; 2 pixels are added for rounding.
    """
    if reach is None:
        return None
    b = grid.range_bounds(grid.tile_range(extent, zmin))
    px, py = grid.pixel_size(zmin)
    return b.buffered((reach[0] + 2) * max(px, py) + reach[1] * 1.001)


def copy_folder(work: str) -> str:
    d = os.path.join(work, "data")
    os.makedirs(d, exist_ok=True)
    return d
