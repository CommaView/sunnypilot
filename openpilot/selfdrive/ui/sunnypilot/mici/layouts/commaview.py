"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import pyray as rl
from openpilot.selfdrive.ui.mici.widgets.button import BigButton
from openpilot.selfdrive.ui.mici.widgets.dialog import BigDialog, BigConfirmationDialog
from openpilot.selfdrive.ui.sunnypilot.mici.widgets.commaview_pairing_dialog import CommaViewPairingDialogMici
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.sunnypilot.commaview.integration import commaview, Job, JobKind, JobState, UpdateState
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.label import UnifiedLabel
from openpilot.system.ui.widgets.scroller import NavScroller


def status_text() -> str:
  job = commaview.job()
  if job.state == JobState.RUNNING:
    return {JobKind.INSTALL: tr("installing"), JobKind.UPDATE: tr("updating"), JobKind.UNINSTALL: tr("removing")}.get(
      job.kind, tr("working")) if job.kind else tr("working")
  status = commaview.status()
  if not status.installed:
    return tr("not installed")
  if status.deferred_maintenance:
    return tr("waiting for park")
  if not status.running:
    return tr("not running")
  if status.reboot_required:
    return tr("reboot to finish")
  if status.update == UpdateState.AVAILABLE:
    return tr("update available")
  return tr("running")


class CommaViewInfo(Widget):
  def __init__(self):
    super().__init__()
    self.set_rect(rl.Rectangle(0, 0, 360, 180))
    header = rl.Color(255, 255, 255, int(255 * 0.9))
    sub = rl.Color(255, 255, 255, int(255 * 0.9 * 0.65))
    width = int(self._rect.width - 20)
    self._status_header = UnifiedLabel(tr("commaview"), 48, max_width=width, text_color=header, font_weight=FontWeight.DISPLAY)
    self._status = UnifiedLabel("", 32, max_width=width, text_color=sub, font_weight=FontWeight.ROMAN)
    self._version_header = UnifiedLabel(tr("runtime"), 48, max_width=width, text_color=header, font_weight=FontWeight.DISPLAY)
    self._version = UnifiedLabel("", 32, max_width=width, text_color=sub, font_weight=FontWeight.ROMAN)

  def _update_state(self):
    super()._update_state()
    self._status.set_text(status_text())
    # The release it would update to is on the update button.
    self._version.set_text(commaview.status().version or tr("none"))

  def _render(self, _):
    # Rectangles of their own: a label made with no text has no height of its own.
    x, width = self._rect.x + 20, self._rect.width - 20
    for label, y, height in ((self._status_header, -10, 56), (self._status, 43, 40), (self._version_header, 84, 56),
                             (self._version, 136, 40)):
      label.render(rl.Rectangle(x, self._rect.y + y, width, height))


class CommaViewLayoutMici(NavScroller):
  def __init__(self):
    super().__init__()
    self._last_reported_job: Job | None = None
    self._info = CommaViewInfo()

    # comma's own icons, as on the Software and Device screens.
    self._update_icon = gui_app.texture("icons_mici/settings/device/update.png", 64, 75)
    self._up_to_date_icon = gui_app.texture("icons_mici/settings/device/up_to_date.png", 64, 64)
    self._main_btn = BigButton(tr("install"), "", self._update_icon)
    self._main_value = ""
    self._main_btn.set_click_callback(self._handle_main)
    self._pair_btn = BigButton(tr("pair"), "", gui_app.texture("icons_mici/settings/device/pair.png", 85, 64))
    self._pair_btn.set_click_callback(lambda: gui_app.push_widget(CommaViewPairingDialogMici()))
    self._reboot_btn = BigButton(tr("reboot"), "", gui_app.texture("icons_mici/settings/device/reboot.png", 64, 70))
    self._reboot_btn.set_click_callback(self._handle_reboot)
    self._remove_btn = BigButton(tr("remove"), "", gui_app.texture("icons_mici/settings/device/uninstall.png", 64, 64))
    self._remove_btn.set_click_callback(self._handle_remove)

    self._scroller.add_widgets([self._info, self._main_btn, self._pair_btn, self._reboot_btn, self._remove_btn])

  def _update_state(self):
    super()._update_state()
    status = commaview.status()
    busy = commaview.job().state == JobState.RUNNING
    offroad = not ui_state.is_onroad()

    checking = commaview.checking()
    # Install; update when there's one; otherwise check for update, as openpilot's software screen: "checking...",
    # then "up to date" for a moment.
    if not status.installed:
      text, value = tr("install"), ""
    elif status.update == UpdateState.AVAILABLE:
      text, value = tr("update"), status.current_release
    elif checking:
      text, value = "", tr("checking...")
    elif commaview.just_checked():
      text, value = "", tr("up to date") if status.update in (UpdateState.UP_TO_DATE, UpdateState.AHEAD) else \
        tr("couldn't check")
    else:
      text, value = tr("check for update"), ""
    if text != self._main_btn.get_text() or value != self._main_value:
      self._main_btn.set_text(text)
      self._main_btn.set_value(value)
      self._main_value = value
      self._main_btn.set_icon(self._up_to_date_icon if value == tr("up to date") else self._update_icon)
    # Turning while it checks or works, as openpilot's update button.
    self._main_btn.set_rotate_icon(checking or busy)
    installs = not status.installed or status.update == UpdateState.AVAILABLE
    self._main_btn.set_enabled(not busy and not checking and (offroad or not installs))
    self._pair_btn.set_visible(status.running)
    self._pair_btn.set_enabled(not busy)
    self._reboot_btn.set_visible(status.reboot_required and not busy)
    self._reboot_btn.set_enabled(not ui_state.engaged)
    self._remove_btn.set_visible(status.installed)
    self._remove_btn.set_enabled(offroad and not busy)
    # The settings close after a few seconds without a touch while the car is on: not while CommaView is working.
    if busy or checking:
      device._reset_interactive_timeout()
    commaview.note_frame(rl.get_frame_time())
    self._report_job()

  def show_event(self):
    super().show_event()
    # A release may have come out since the last look (every quarter of an hour).
    commaview.check_for_update(announce=False)
    # What's normal on this comma, to compare an install's log with (panel.log).
    commaview.watch_panel()

  def _handle_main(self):
    status = commaview.status()
    if status.installed and status.update != UpdateState.AVAILABLE:
      commaview.check_for_update()
      return
    installed = status.installed
    kind = JobKind.UPDATE if installed else JobKind.INSTALL
    icon = gui_app.texture("icons_mici/settings/device/update.png", 64, 64)
    gui_app.push_widget(BigConfirmationDialog(tr("slide to update") if installed else tr("slide to install"), icon,
                                              confirm_callback=lambda: commaview.start(kind)))

  def _handle_reboot(self):
    def reboot():
      if not ui_state.engaged:
        ui_state.params.put_bool("DoReboot", True)

    icon = gui_app.texture("icons_mici/settings/device/reboot.png", 64, 64)
    gui_app.push_widget(BigConfirmationDialog(tr("slide to reboot"), icon, confirm_callback=reboot))

  def _handle_remove(self):
    icon = gui_app.texture("icons_mici/settings/device/update.png", 64, 64)
    gui_app.push_widget(BigConfirmationDialog(tr("slide to remove"), icon, red=True,
                                              confirm_callback=lambda: commaview.start(JobKind.UNINSTALL)))

  def _report_job(self):
    job = commaview.job()
    if job.state in (JobState.IDLE, JobState.RUNNING) or job is self._last_reported_job:
      return
    self._last_reported_job = job
    if job.state == JobState.DONE:
      dialog = BigDialog(tr("commaview removed"), "") if job.kind == JobKind.UNINSTALL else \
        BigDialog(tr("commaview installed"), tr("reboot, then pair your phone"))
    elif job.state == JobState.QUEUED:
      dialog = BigDialog(tr("waiting for park"), tr("finishes when the car is parked"))
    elif job.state == JobState.REFUSED_DRIVING:
      dialog = BigDialog(tr("not while driving"), tr("try again when parked"))
    else:
      dialog = BigDialog(tr("that didn't work"), job.last_line or tr("log: /data/commaview-integration"))
    gui_app.push_widget(dialog)
