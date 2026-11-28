import pytest

from openpilot.selfdrive.ui.sunnypilot import onroad_export


@pytest.fixture
def plugin_path(tmp_path, monkeypatch):
  path = tmp_path / "plugin.py"
  monkeypatch.setattr(onroad_export, "PLUGIN_PATH", str(path))
  monkeypatch.setattr(onroad_export, "_plugin", None)
  monkeypatch.setattr(onroad_export, "_loaded", False)
  return path


def test_no_plugin(plugin_path):
  onroad_export.publish(object())
  onroad_export.set_onroad_camera(active_camera="road", wide_camera_available=True)
  assert onroad_export._plugin is None


def test_plugin_gets_the_calls(plugin_path):
  plugin_path.write_text("""
calls = []
def publish(ui_state): calls.append(("publish", ui_state))
def set_onroad_camera(**kwargs): calls.append(("camera", kwargs))
""")
  onroad_export.publish("state")
  onroad_export.set_onroad_camera(active_camera="wideRoad", wide_camera_available=True)
  onroad_export.set_onroad_projection(model_transform=None)  # not defined by this plugin
  assert onroad_export._plugin.calls == [("publish", "state"), ("camera", {"active_camera": "wideRoad", "wide_camera_available": True})]


def test_plugin_that_fails_to_load_is_ignored(plugin_path):
  plugin_path.write_text("raise RuntimeError('broken')\n")
  onroad_export.publish(object())
  assert onroad_export._plugin is None


def test_plugin_that_raises_is_dropped(plugin_path):
  plugin_path.write_text("""
def publish(ui_state):
  raise ValueError("bad frame")
""")
  onroad_export.publish(object())
  assert onroad_export._plugin is None
  onroad_export.publish(object())  # not loaded again
  assert onroad_export._plugin is None
