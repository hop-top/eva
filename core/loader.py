# core/loader.py
from collections.abc import Sequence
import hashlib
import importlib.metadata
import importlib.util
from pathlib import Path
import re
import sys

import pluggy

from core.plugins import EvaPlugin, make_manager


class PluginLoadError(Exception):
    pass


def _plugin_module_name(resolved_path: Path) -> str:
    safe_stem = re.sub(r"[^0-9a-zA-Z_]", "_", resolved_path.stem) or "plugin"
    digest = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:12]
    return f"_eva_user_plugin_{safe_stem}_{digest}"


def load_file_plugin(pm: pluggy.PluginManager, path: Path) -> None:
    resolved = Path(path).resolve()
    if not resolved.exists():
        raise PluginLoadError(f"Plugin file not found: {path}")
    if not resolved.is_file():
        raise PluginLoadError(f"Plugin path is not a file: {path}")

    parent = str(resolved.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)

    module_name = _plugin_module_name(resolved)
    spec = importlib.util.spec_from_file_location(module_name, resolved)
    if spec is None or spec.loader is None:
        raise PluginLoadError(f"Could not load plugin from {path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise PluginLoadError(f"Failed to load plugin {path}: {exc}") from exc

    # Register any EvaPlugin subclasses found in the module
    for name in dir(module):
        obj = getattr(module, name)
        if isinstance(obj, type) and issubclass(obj, EvaPlugin) and obj is not EvaPlugin:
            try:
                pm.register(obj())
            except Exception as exc:
                raise PluginLoadError(
                    f"Failed to register plugin {obj.__name__} from {path}: {exc}"
                ) from exc


def load_entry_point_plugins(pm: pluggy.PluginManager) -> None:
    try:
        eps = importlib.metadata.entry_points(group="eva.evaluators")
        for ep in eps:
            plugin_class = ep.load()
            pm.register(plugin_class())
    except Exception:
        pass  # no entry points installed — that's fine


def build_manager(
    plugin_file: Path | None = None,
    plugin_files: Sequence[Path] | None = None,
) -> pluggy.PluginManager:
    pm = make_manager()
    load_entry_point_plugins(pm)
    if plugin_file and plugin_file.exists():
        load_file_plugin(pm, plugin_file)
    if plugin_files:
        for path in plugin_files:
            load_file_plugin(pm, path)
    return pm
