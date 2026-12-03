"""Project functions (Python expression functions stored in the project) in qgis_process.

The QGIS window runs a project's function code (Project > Properties > ... the
function editor's "Project functions", stored as ExpressionFunctions/pythonCode)
when it opens a trusted project. qgis_process never does: a symbol, label or
geometry generator that calls such a function draws nothing in the tiles.

So the code is written to the run's temp folder and its path passed to every
rendering process in an environment variable; this plugin, which qgis_process
starts (hasProcessingProvider=yes, initProcessing), runs it there before the
project is read - only what the QGIS window has loaded, so an untrusted project
renders as with the built-in tool.
"""

from __future__ import annotations

import ast
import os
import sys
from typing import List, Optional

ENV = "QGIS2RASTERTILES_PROJECT_FUNCTIONS"
MODULE = "qgis2rastertiles_project_functions"


def function_names(code: str) -> List[str]:
    """Names of the functions decorated with @qgsfunction in ``code`` (empty if it does not parse)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    out = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for d in node.decorator_list:
            f = d.func if isinstance(d, ast.Call) else d
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if name == "qgsfunction":
                out.append(node.name)
    return out


def loaded_project_code(project) -> Optional[str]:
    """The project's function code when this QGIS has loaded it (its functions are registered),
    else None: no project functions, or the project is not trusted to run its Python code."""
    from qgis.core import QgsExpression
    code, ok = project.readEntry("ExpressionFunctions", "/pythonCode")
    if not ok or not code or not code.strip():
        return None
    names = function_names(code)
    if not names or not any(QgsExpression.isFunctionName(n) for n in names):
        return None
    return code


def write_code(code: str, folder: str) -> str:
    path = os.path.join(folder, "project_functions.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(code)
    return path


def load_from_environment() -> Optional[List[str]]:
    """In qgis_process: run the code named by the environment variable (as the QGIS window runs a
    project's function code). Returns the registered function names, None when there is nothing."""
    path = os.environ.get(ENV)
    if not path or not os.path.isfile(path):
        return None
    import importlib.machinery
    import importlib.util
    with open(path, encoding="utf-8") as fh:
        code = fh.read()
    try:
        mod = importlib.util.module_from_spec(importlib.machinery.ModuleSpec(MODULE, None))
        exec(compile(code, path, "exec"), mod.__dict__)  # noqa: S102 - the project's own code, trusted in QGIS
        sys.modules[MODULE] = mod
    except Exception as e:  # shown in the worker's log; the tiles then lack what these functions draw
        print(f"QGIS2RasterTiles: the project functions failed to load: {e!r}", file=sys.stderr, flush=True)
        return []
    names = function_names(code)
    print(f"QGIS2RasterTiles: project functions loaded: {', '.join(names)}", file=sys.stderr, flush=True)
    return names
