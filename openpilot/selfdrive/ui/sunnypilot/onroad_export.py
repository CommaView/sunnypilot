"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

An optional plugin that gets what the onroad screen draws, for an app that shows it on another screen. It's loaded
from PLUGIN_PATH on the first UI update, if that file exists; without one every call returns at once. A plugin
defines any of publish(ui_state), set_onroad_camera(**kwargs) and set_onroad_projection(**kwargs). One that fails
to load or raises is logged and dropped until the UI restarts.
"""
import importlib.util
import os

from openpilot.common.swaglog import cloudlog

PLUGIN_PATH = "/data/onroad_export/plugin.py"

_plugin = None
_loaded = False


def _load():
  global _plugin, _loaded
  _loaded = True
  if not os.path.isfile(PLUGIN_PATH):
    return
  try:
    spec = importlib.util.spec_from_file_location("onroad_export_plugin", PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    _plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(_plugin)
  except Exception:
    cloudlog.exception("onroad_export: plugin failed to load")
    _plugin = None


def _call(name: str, *args, **kwargs) -> None:
  global _plugin
  if not _loaded:
    _load()
  fn = getattr(_plugin, name, None)
  if fn is None:
    return
  try:
    fn(*args, **kwargs)
  except Exception:
    cloudlog.exception(f"onroad_export: plugin {name} failed, dropping it")
    _plugin = None


def publish(ui_state) -> None:
  _call("publish", ui_state)


def set_onroad_camera(**kwargs) -> None:
  _call("set_onroad_camera", **kwargs)


def set_onroad_projection(**kwargs) -> None:
  _call("set_onroad_projection", **kwargs)
