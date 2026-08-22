"""Shared test helper: load plugin submodules the way Python's own import
machinery resolves the plugin's internal relative imports (``platform.py``'s
``from .protocol import ...`` etc.), so tests exercise the real import
graph rather than a simplification of it.

Two entry points:

* ``load_submodule(name)`` -- a lightweight synthetic package shell (no
  ``__init__.py`` execution) with ``__path__`` pointed at the plugin
  directory, used by unit tests that want ONE module (e.g. ``protocol.py``)
  without requiring every sibling module to exist/import cleanly yet. This
  is what makes true TDD possible here: ``test_supervisor.py`` can exercise
  ``supervisor.py`` (which does ``from .protocol import ProtocolConnection``)
  before ``platform.py`` or ``__init__.py`` exist at all.
* ``load_real_package()`` -- the actual production path: mirrors
  ``hermes_cli/plugins.py``'s ``PluginManager._load_directory_module``
  exactly (same ``spec_from_file_location(..., submodule_search_locations=)``
  shape), executing the real ``__init__.py``. Used by the registration
  tests that must prove ``register(ctx)`` and the plugin.yaml manifest work
  end-to-end exactly as the real gateway would load them.
"""
import importlib
import importlib.util
import sys
import types
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
_SHELL_NAME = "minecraft_test_plugin"
_REAL_NAME = "minecraft_test_plugin_real"


def load_submodule(name: str):
    """Import one submodule (e.g. "protocol", "supervisor", "platform") by
    filename, with a synthetic parent package (not the real __init__.py) so
    its own internal relative imports still resolve against this directory."""
    if _SHELL_NAME not in sys.modules:
        shell = types.ModuleType(_SHELL_NAME)
        shell.__package__ = _SHELL_NAME
        shell.__path__ = [str(PLUGIN_DIR)]
        sys.modules[_SHELL_NAME] = shell
    # A previously-imported submodule under a stale definition (e.g. a
    # prior test run in the same process) must not shadow a fresh load.
    full_name = f"{_SHELL_NAME}.{name}"
    sys.modules.pop(full_name, None)
    return importlib.import_module(full_name)


def load_real_package():
    """Load __init__.py exactly as PluginManager._load_directory_module
    does in production. Cached in sys.modules across calls in one process."""
    if _REAL_NAME in sys.modules:
        return sys.modules[_REAL_NAME]
    init_file = PLUGIN_DIR / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        _REAL_NAME, init_file, submodule_search_locations=[str(PLUGIN_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = _REAL_NAME
    module.__path__ = [str(PLUGIN_DIR)]
    sys.modules[_REAL_NAME] = module
    spec.loader.exec_module(module)
    return module
