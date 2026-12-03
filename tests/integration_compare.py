"""Integration test: the plugin vs the built-in tool on the original project.

    python-qgis-dev.bat tests/integration_compare.py [--out DIR] [--zmin 12] [--zmax 17]

Runs "Generate XYZ tiles (GeoPackage)" once on the original test project and the
plugin once with the same settings (defaults.json), then compares tile keys and
bytes per zoom, the whole file structure (schema, GeoPackage tables, SQLite
settings, tile ids) and reports the timing and the priority of the rendering process.

--visible-from SCALE makes every layer visible only at scales more detailed than
1:SCALE, so the low zooms draw nothing (as with layers that only draw zoomed in).
--rules-visible-from SCALE does the same with the scale ranges of the renderer rules
and label rules (rule-based layers) and of the labels and the layer (the others).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qgis_fixtures import ROOT, build_test_project, start_qgis  # noqa: E402

start_qgis()

from qgis.core import QgsApplication, QgsProcessingContext, QgsProcessingFeedback, QgsProject  # noqa: E402

from src.builtin_alg import as_argument, find_xyz_gpkg_algorithm, load_defaults  # noqa: E402
from src.provider import QGIS2RasterTilesProvider  # noqa: E402
from src.qgis_process import find_qgis_process  # noqa: E402

sys.path.append(os.path.join(QgsApplication.prefixPath(), "python", "plugins"))
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()


class Fb(QgsProcessingFeedback):
    def pushInfo(self, info):  # noqa: N802
        print("   ", info, flush=True)

    def pushWarning(self, w):  # noqa: N802
        print("    WARNING:", w, flush=True)


def tiles(path):
    con = sqlite3.connect(path)
    rows = {(z, c, r): d for z, c, r, d in con.execute("SELECT zoom_level, tile_column, tile_row, tile_data FROM tiles")}
    con.close()
    return rows


def structure(path):
    """Everything in the file except the tile bytes and the last_change time."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    d = {}
    for pr in ("application_id", "user_version", "page_size", "journal_mode", "encoding", "auto_vacuum"):
        d["pragma " + pr] = con.execute(f"PRAGMA {pr}").fetchone()[0]
    d["schema"] = sorted(con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall(), key=str)
    for t in ("gpkg_spatial_ref_sys", "gpkg_tile_matrix_set", "gpkg_tile_matrix", "gpkg_extensions",
              "gpkg_metadata", "gpkg_metadata_reference", "sqlite_sequence"):
        try:
            d[t] = sorted(map(tuple, con.execute(f"SELECT * FROM {t}").fetchall()), key=str)
        except sqlite3.Error as e:
            d[t] = f"<{e}>"
    cols = [r[1] for r in con.execute("PRAGMA table_info(gpkg_contents)") if r[1] != "last_change"]
    d["gpkg_contents"] = con.execute(f"SELECT {', '.join(cols)} FROM gpkg_contents").fetchall()
    d["last_change format"] = [len(r[0]) for r in con.execute("SELECT last_change FROM gpkg_contents")]
    d["tile ids"] = con.execute("SELECT MIN(id), MAX(id), COUNT(*) FROM tiles").fetchone()
    con.close()
    return d


def watch_priority(stop, seen):
    """Record the Windows priority class of running qgis_process.exe (via PowerShell)."""
    while not stop.is_set():
        ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")
        cp = subprocess.run([ps, "-NoProfile", "-Command",
                             "(Get-Process qgis_process -ErrorAction SilentlyContinue).PriorityClass"],
                            capture_output=True, text=True)
        for line in cp.stdout.split():
            seen[line] = seen.get(line, 0) + 1
        time.sleep(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "tests", "_integration_out"))
    ap.add_argument("--zmin", type=int, default=12)
    ap.add_argument("--zmax", type=int, default=17)
    ap.add_argument("--extent", default="34.70,34.90,31.98,32.18", help="xmin,xmax,ymin,ymax in EPSG:4326")
    ap.add_argument("--method", type=int, default=0, help="0 = built-in tool, 1 = parallel workers")
    ap.add_argument("--visible-from", type=float, default=0, help="layers visible only below this scale")
    ap.add_argument("--metatile", type=int, default=8, help="METATILESIZE for both runs")
    ap.add_argument("--project", help="use this existing project (read only) instead of the test project")
    ap.add_argument("--same-names", action="store_true", help="give all test layers the name 'roads' (any case)")
    ap.add_argument("--layer-data", type=int, default=0, help="0 = local copy, 1 = original data")
    ap.add_argument("--rules-visible-from", type=float, default=0, help="rules/labels visible only below this scale")
    a = ap.parse_args()
    shutil.rmtree(a.out, ignore_errors=True)
    os.makedirs(a.out)
    if a.project and (a.visible_from or a.rules_visible_from or a.same_names):
        ap.error("--visible-from / --rules-visible-from would change the project: not with --project")
    project_path = a.project or build_test_project(os.path.join(a.out, "src"))
    extent = f"{a.extent} [EPSG:4326]"
    if a.same_names:
        p = QgsProject.instance()
        p.read(project_path)
        for lyr, name in zip(p.mapLayers().values(), ("roads", "ROADS", "Roads", "roads")):
            lyr.setName(name)
        p.write(project_path)
        p.clear()
    if a.visible_from or a.rules_visible_from:
        p = QgsProject.instance()
        p.read(project_path)
        for lyr in p.mapLayers().values():
            if a.visible_from:
                lyr.setScaleBasedVisibility(True)
                lyr.setMinimumScale(a.visible_from)
                continue
            r = lyr.renderer()
            if r is not None and r.type() == "RuleRenderer":
                for rule in r.rootRule().children():
                    rule.setMinimumScale(a.rules_visible_from)
            else:
                lyr.setScaleBasedVisibility(True)
                lyr.setMinimumScale(a.rules_visible_from)
            lab = lyr.labeling()
            if lab is not None and lab.type() == "rule-based":
                for rule in lab.rootRule().children():
                    rule.setMinimumScale(a.rules_visible_from)
            elif lab is not None and lab.type() == "simple":
                st = lab.settings()
                st.scaleVisibility = True
                st.minimumScale = a.rules_visible_from
                lab.setSettings(st)
        p.write(project_path)
        p.clear()

    xyz = find_xyz_gpkg_algorithm()
    defaults = load_defaults(xyz)
    defaults["METATILESIZE"] = a.metatile
    ref = os.path.join(a.out, "builtin.gpkg")
    args = [find_qgis_process(QgsApplication.prefixPath()), "run", xyz.id(), f"--PROJECT_PATH={project_path}",
            f"--EXTENT={extent}", f"--ZOOM_MIN={a.zmin}", f"--ZOOM_MAX={a.zmax}", f"--OUTPUT_FILE={ref}"]
    args += [f"--{k}={as_argument(v)}" for k, v in defaults.items()]
    print(f"[built-in] {xyz.id()} zooms {a.zmin}-{a.zmax} on the original project ...", flush=True)
    t0 = time.monotonic()
    cp = subprocess.run(args, capture_output=True, text=True)
    t_builtin = time.monotonic() - t0
    if cp.returncode != 0:
        print(cp.stdout[-2000:], cp.stderr[-2000:])
        return 2
    print(f"[built-in] {t_builtin:.1f}s")

    reg = QgsApplication.processingRegistry()
    if reg.providerById("qgis2rastertiles") is None:
        reg.addProvider(QGIS2RasterTilesProvider())
    project = QgsProject.instance()
    project.read(project_path)
    ctx = QgsProcessingContext()
    ctx.setProject(project)
    stop, seen = threading.Event(), {}
    watcher = threading.Thread(target=watch_priority, args=(stop, seen), daemon=True)
    watcher.start()
    print(f"[plugin] zooms {a.zmin}-{a.zmax} ...", flush=True)
    t0 = time.monotonic()
    res, ok = reg.algorithmById("qgis2rastertiles:xyztilesgpkg").run(
        {"EXTENT": extent, "ZOOM_MIN": a.zmin, "ZOOM_MAX": a.zmax, "CPU_PERCENT": 100, "METHOD": a.method, "METATILESIZE": a.metatile, "LAYER_DATA": a.layer_data,
         "OUTPUT_DIR": os.path.join(a.out, "plugin")}, ctx, Fb())
    t_plugin = time.monotonic() - t0
    stop.set()
    if not ok:
        print("[plugin] FAILED", res)
        return 3
    print(f"[plugin] {t_plugin:.1f}s")

    A, B = tiles(ref), tiles(res["OUTPUT_FILE"])
    keys_ok = True
    print("\nzoom | built-in | plugin | identical bytes")
    for z in range(a.zmin, a.zmax + 1):
        ka = {k for k in A if k[0] == z}
        kb = {k for k in B if k[0] == z}
        keys_ok &= ka == kb
        print(f"{z:4d} | {len(ka):8d} | {len(kb):6d} | {sum(1 for k in ka & kb if A[k] == B[k]):15d}")
    same = keys_ok and all(A[k] == B[k] for k in A)
    sa, sb = structure(ref), structure(res["OUTPUT_FILE"])
    struct_ok = sa == sb
    for k in sa:
        if sa[k] != sb[k]:
            print(f"STRUCTURE DIFFERS: {k}\n   built-in: {sa[k]}\n   plugin:   {sb[k]}")
    print(f"\npriority of qgis_process during the plugin run: {seen}")
    print(f"Timing: built-in {t_builtin:.1f}s, plugin {t_plugin:.1f}s (includes the project copy and planning)")
    for name, path in (("built-in", ref), ("plugin", res["OUTPUT_FILE"])):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        n, size = con.execute("SELECT COUNT(*), SUM(LENGTH(tile_data)) FROM tiles").fetchone()
        con.close()
        print(f"{name:8s} file: {os.path.getsize(path):,} bytes; {n:,} tiles; tile data {size or 0:,} bytes")
    print("RESULT:", "identical tiles" if same else ("same tile keys, some pixels differ" if keys_ok else "TILE KEYS DIFFER"),
          "and identical structure" if struct_ok else "but STRUCTURE DIFFERS")
    project.clear()
    return 0 if keys_ok and struct_ok else 1


if __name__ == "__main__":
    sys.exit(main())
