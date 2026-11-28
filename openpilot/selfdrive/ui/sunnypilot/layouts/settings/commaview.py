"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import pyray as rl
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.sunnypilot.commaview.integration import commaview, JobKind, JobState, UpdateState
from openpilot.system.ui.lib.application import gui_app, FontWeight, TextAlignment, TextAlignmentVertical
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.sunnypilot.widgets.commaview_pairing_dialog import CommaViewPairingDialog
from openpilot.system.ui.sunnypilot.widgets.list_view import button_item_sp
from openpilot.system.ui.widgets import Widget, DialogResult
from openpilot.system.ui.widgets.confirm_dialog import alert_dialog, ConfirmDialog
from openpilot.system.ui.widgets.label import UnifiedLabel
from openpilot.system.ui.widgets.scroller_tici import Scroller, LineSeparator

class CommaViewHeader(Widget):
  def __init__(self):
    super().__init__()
    self._description = UnifiedLabel(
      text=tr("CommaView shows this comma's cameras and driving view on your phone, tablet or car's head unit, " +
              "over your own Wi-Fi. Nothing is installed or running until you install it here."),
      font_size=40,
      font_weight=FontWeight.NORMAL,
      text_color=rl.Color(200, 200, 200, 255),
      alignment=TextAlignment.LEFT,
      alignment_vertical=TextAlignmentVertical.TOP,
      wrap_text=True,
      elide=False,
    )
    self._padding = 20

  def set_parent_rect(self, parent_rect: rl.Rectangle) -> None:
    super().set_parent_rect(parent_rect)
    width = int(parent_rect.width - self._padding * 2)
    self._rect.width = parent_rect.width
    self._rect.height = self._description.get_content_height(width) + self._padding * 2

  def _render(self, rect: rl.Rectangle):
    width = rect.width - self._padding * 2
    self._description.render(rl.Rectangle(rect.x + self._padding, rect.y + self._padding, width,
                                          self._description.get_content_height(int(width))))


def _status_text() -> str:
  job = commaview.job()
  if job.state == JobState.RUNNING:
    return {
      JobKind.INSTALL: tr("Installing..."),
      JobKind.UPDATE: tr("Updating..."),
      JobKind.UNINSTALL: tr("Removing..."),
    }[job.kind] if job.kind else tr("Working...")
  status = commaview.status()
  if not status.installed:
    return tr("Not installed")
  if status.deferred_maintenance:
    return tr("Waiting for the car to park")
  if not status.running:
    return tr("Installed, not running") + f" - {status.version}"
  if status.reboot_required:
    return tr("Reboot to finish") + f" - {status.version}"
  if status.update == UpdateState.AVAILABLE and status.current_release:
    return tr("Update to") + f" {status.current_release} - {status.version}"
  if commaview.just_checked() and status.update in (UpdateState.UP_TO_DATE, UpdateState.AHEAD):
    return tr("Up to date") + f" - {status.version}"
  return tr("Running") + f" - {status.version}"


class CommaViewLayout(Widget):
  def __init__(self):
    super().__init__()
    self._last_reported_job = None

    self._status_item = button_item_sp(
      title=tr("CommaView"),
      button_text=self._main_button_text,
      description=tr("Downloads the CommaView runtime from commaview.com. It installs and updates only while the car " +
                     "is parked or offroad, and waits for that when asked while driving."),
      callback=self._handle_main_button,
      enabled=self._main_button_enabled,
    )
    self._status_item.action_item.set_value(_status_text)

    self._pair_item = button_item_sp(
      title=tr("Pair a phone or head unit"),
      button_text=tr("PAIR"),
      description=tr("Shows a code to scan or type in the CommaView app. It works once, for ten minutes, on this Wi-Fi."),
      callback=self._handle_pair,
      enabled=lambda: commaview.status().running and commaview.job().state != JobState.RUNNING,
    )

    self._reboot_item = button_item_sp(
      title=tr("Reboot to start streaming"),
      button_text=tr("REBOOT"),
      description=tr("Every CommaView install or update needs a reboot before live view works."),
      callback=self._handle_reboot,
      enabled=lambda: not ui_state.engaged,
    )
    self._reboot_item.set_visible(lambda: commaview.status().reboot_required and commaview.job().state != JobState.RUNNING)

    self._uninstall_item = button_item_sp(
      title=tr("Remove CommaView"),
      button_text=tr("REMOVE"),
      description=tr("Removes the runtime and puts sunnypilot's files back as they were."),
      callback=self._handle_uninstall,
      enabled=lambda: commaview.job().state != JobState.RUNNING and not ui_state.is_onroad(),
    )
    self._uninstall_item.set_visible(lambda: commaview.status().installed)

    self._scroller = Scroller([
      CommaViewHeader(),
      LineSeparator(),
      self._status_item,
      LineSeparator(),
      self._pair_item,
      self._reboot_item,
      LineSeparator(),
      self._uninstall_item,
    ], line_separator=False, spacing=0)

  # --- the main button: install or update -------------------------------------------------------------------------

  @staticmethod
  def _main_button_text() -> str:
    if commaview.job().state == JobState.RUNNING:
      return tr("WAIT")
    status = commaview.status()
    if not status.installed:
      return tr("INSTALL")
    if status.update == UpdateState.AVAILABLE:
      return tr("UPDATE")
    # The current release, or a newer one from the app (an alpha tester's): a tap asks commaview.com again.
    return tr("CHECKING...") if commaview.checking() else tr("CHECK")

  @staticmethod
  def _main_button_enabled() -> bool:
    status = commaview.status()
    installs = not status.installed or status.update == UpdateState.AVAILABLE
    return commaview.job().state != JobState.RUNNING and not commaview.checking() and \
      (not installs or not ui_state.is_onroad())

  def _handle_main_button(self):
    status = commaview.status()
    if status.installed and status.update != UpdateState.AVAILABLE:
      commaview.check_for_update()
      return
    installed = status.installed
    kind = JobKind.UPDATE if installed else JobKind.INSTALL
    text = (tr("Update CommaView to the current release?") if installed else
            tr("Install CommaView? It downloads the runtime from commaview.com and changes sunnypilot's onroad screen " +
               "files so it can share the driving view. Remove it here at any time."))

    def confirmed(result: DialogResult):
      if result == DialogResult.CONFIRM:
        commaview.start(kind)

    gui_app.push_widget(ConfirmDialog(text, tr("Update") if installed else tr("Install"), callback=confirmed))

  # --- pairing, reboot, removal -----------------------------------------------------------------------------------

  def _handle_pair(self):
    gui_app.push_widget(CommaViewPairingDialog())

  def _handle_reboot(self):
    if ui_state.engaged:
      gui_app.push_widget(alert_dialog(tr("Disengage to Reboot")))
      return

    def perform_reboot(result: DialogResult):
      if not ui_state.engaged and result == DialogResult.CONFIRM:
        ui_state.params.put_bool("DoReboot", True)

    gui_app.push_widget(ConfirmDialog(tr("Reboot now to start CommaView?"), tr("Reboot"), callback=perform_reboot))

  def _handle_uninstall(self):
    def confirmed(result: DialogResult):
      if result == DialogResult.CONFIRM:
        commaview.start(JobKind.UNINSTALL)

    gui_app.push_widget(ConfirmDialog(tr("Remove CommaView from this comma? Paired phones will need to pair again " +
                                         "after a new install."), tr("Remove"), callback=confirmed))

  # --- results ----------------------------------------------------------------------------------------------------

  def _report_job(self):
    job = commaview.job()
    if job.state in (JobState.IDLE, JobState.RUNNING) or job is self._last_reported_job:
      return
    self._last_reported_job = job
    if job.state == JobState.DONE:
      message = tr("CommaView was removed.") if job.kind == JobKind.UNINSTALL else \
        tr("CommaView is installed. Reboot the comma, then pair your phone or head unit.")
    elif job.state == JobState.QUEUED:
      message = tr("The car isn't parked. CommaView will finish the next time it is parked or offroad.")
    elif job.state == JobState.REFUSED_DRIVING:
      message = tr("CommaView can't be changed while driving. Try again when the car is parked.")
    else:
      message = tr("That didn't work") + (f": {job.last_line}" if job.last_line else ".") + " " + \
        tr("The log is in /data/commaview-integration.")
    gui_app.push_widget(alert_dialog(message))

  def _update_state(self):
    super()._update_state()
    # The settings close after a few seconds without a touch while the car is on: not while CommaView is working.
    if commaview.job().state == JobState.RUNNING or commaview.checking():
      device._reset_interactive_timeout()
    commaview.note_frame(rl.get_frame_time())
    self._report_job()

  def _render(self, rect: rl.Rectangle):
    self._scroller.render(rect)

  def show_event(self):
    super().show_event()
    self._scroller.show_event()
    # A release may have come out since the last look (every quarter of an hour).
    commaview.check_for_update(announce=False)
    # What's normal on this comma, to compare an install's log with (panel.log).
    commaview.watch_panel()
