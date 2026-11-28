"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import tempfile
from pathlib import Path
from unittest import mock

from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.ui.sunnypilot import onroad_export


class TestOnroadExport(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.plugin_path = Path(tmp.name) / "plugin.py"
    for patch in (mock.patch.object(onroad_export, "PLUGIN_PATH", str(self.plugin_path)),
                  mock.patch.object(onroad_export, "_plugin", None),
                  mock.patch.object(onroad_export, "_loaded", False)):
      patch.start()
      self.addCleanup(patch.stop)

  def test_no_plugin(self):
    onroad_export.publish(object())
    onroad_export.set_onroad_camera(active_camera="road", wide_camera_available=True)
    assert onroad_export._plugin is None

  def test_plugin_gets_the_calls(self):
    self.plugin_path.write_text("""
calls = []
def publish(ui_state): calls.append(("publish", ui_state))
def set_onroad_camera(**kwargs): calls.append(("camera", kwargs))
""")
    onroad_export.publish("state")
    onroad_export.set_onroad_camera(active_camera="wideRoad", wide_camera_available=True)
    onroad_export.set_onroad_projection(model_transform=None)  # not defined by this plugin
    assert onroad_export._plugin.calls == [("publish", "state"), ("camera", {"active_camera": "wideRoad", "wide_camera_available": True})]

  def test_plugin_that_fails_to_load_is_ignored(self):
    self.plugin_path.write_text("raise RuntimeError('broken')\n")
    onroad_export.publish(object())
    assert onroad_export._plugin is None

  def test_plugin_that_raises_is_dropped(self):
    self.plugin_path.write_text("""
def publish(ui_state):
  raise ValueError("bad frame")
""")
    onroad_export.publish(object())
    assert onroad_export._plugin is None
    onroad_export.publish(object())  # not loaded again
    assert onroad_export._plugin is None
