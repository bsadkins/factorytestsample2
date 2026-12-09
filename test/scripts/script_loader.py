"""Import helpers for the operator script tests.

Kept out of ``conftest.py`` because several test directories have a ``conftest`` module, and
importing from it by name would pick up whichever was loaded last.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def load_script(filename: str) -> ModuleType:
    """Import a script by file name, including hyphenated ones such as ``reprocess-cases.py``."""
    name = "script_" + filename.removesuffix(".py").replace("-", "_")
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before execution so dataclasses can resolve the module.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
