"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import threading
import time

import pyray as rl
from openpilot.common.qrcode import make_texture
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.ui_state import device
from openpilot.selfdrive.ui.widgets.pairing_dialog import PairingDialog
from openpilot.sunnypilot.commaview.integration import commaview, PairingCode, PairingUnavailable
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.lib.wrap_text import wrap_text

# A new code a little before the comma stops taking the last one (ten minutes).
REFRESH_BEFORE_EXPIRY_S = 30
# How long the pairing screen stays open untouched: the settings close after a few seconds while the car is on,
# before anyone could fetch their phone. A code lasts ten minutes; the screen makes the next one itself.
PAIRING_SCREEN_TIMEOUT_S = 10 * 60

UNAVAILABLE_MESSAGES = {
  "not_installed": tr_noop("Install CommaView first."),
  "runtime_too_old": tr_noop("Update CommaView to pair from this screen."),
}


def pairing_message(reason: str) -> str:
  return tr(UNAVAILABLE_MESSAGES.get(reason, tr_noop("CommaView isn't answering. Reboot the comma and try again.")))


class CommaViewPairingDialog(PairingDialog):
  """A one-time code for CommaView's app, as a QR code and as text, with the comma's address."""

  def __init__(self):
    PairingDialog.__init__(self)
    self._code: PairingCode | None = None
    self._error = ""
    self._fetching = False
    self._lock = threading.Lock()

  # The base dialog asks for a URL on its own timer: the code has its own expiry instead.
  def _check_qr_refresh(self) -> None:
    with self._lock:
      due = self._code is None or time.monotonic() > self._code.expires_at - REFRESH_BEFORE_EXPIRY_S
      if due and not self._fetching and not self._error:
        self._fetching = True
        threading.Thread(target=self._fetch_code, daemon=True).start()

  def _fetch_code(self) -> None:
    code: PairingCode | None = None
    error = ""
    try:
      code = commaview.pairing_code()
    except PairingUnavailable as e:
      error = str(e)
    except Exception:
      cloudlog.exception("commaview: pairing code failed")
      error = "no_answer"
    with self._lock:
      self._code = code
      self._error = error
      self._fetching = False
      self.last_qr_generation = float("-inf")

  def _get_pairing_url(self) -> str:
    return self._code.qr_payload() if self._code else ""

  def _qr_up_to_date(self) -> None:
    # Make the texture on the UI thread (raylib), once for each new code.
    if self._code and self.last_qr_generation == float("-inf"):
      try:
        if self.qr_texture and self.qr_texture.id != 0:
          rl.unload_texture(self.qr_texture)
        self.qr_texture = make_texture(self._get_pairing_url())
      except Exception:
        cloudlog.exception("commaview: QR code failed")
        self.qr_texture = None
      self.last_qr_generation = time.monotonic()

  def _update_state(self):
    pass  # the base dialog closes itself once comma prime pairs: not this one's business

  def show_event(self):
    super().show_event()
    device.set_override_interactive_timeout(PAIRING_SCREEN_TIMEOUT_S)

  def hide_event(self):
    super().hide_event()
    device.set_override_interactive_timeout(None)

  def _render(self, rect: rl.Rectangle) -> int:
    rl.clear_background(rl.Color(224, 224, 224, 255))
    self._check_qr_refresh()
    self._qr_up_to_date()

    margin = 70
    content = rl.Rectangle(rect.x + margin, rect.y + margin, rect.width - 2 * margin, rect.height - 2 * margin)
    y = content.y

    close_size = 80
    pad = 20
    self._close_btn.render(rl.Rectangle(content.x - pad, y - pad, close_size + pad * 2, close_size + pad * 2))
    y += close_size + 40

    left_width = int(content.width * 0.5 - 15)
    right_width = content.width // 2 - 20
    title_font = gui_app.font(FontWeight.NORMAL)
    title = wrap_text(title_font, tr("Pair with CommaView"), 75, left_width)
    rl.draw_text_ex(title_font, "\n".join(title), rl.Vector2(content.x, y), 75, 0.0, rl.BLACK)
    y += len(title) * 75 + 50

    self._render_details(rl.Rectangle(content.x, y, left_width, content.height - (y - content.y)))

    qr_size = min(right_width, content.height) - 40
    qr_rect = rl.Rectangle(content.x + left_width + 40 + (right_width - qr_size) // 2, content.y, qr_size, qr_size)
    if self._error:
      self._render_text_block(qr_rect, pairing_message(self._error))
    elif self._code is None:
      self._render_text_block(qr_rect, tr("Making a code..."))
    else:
      self._render_qr_code(qr_rect)
    return -1

  def _render_details(self, rect: rl.Rectangle) -> None:
    font = gui_app.font(FontWeight.BOLD)
    body = gui_app.font(FontWeight.NORMAL)
    y = rect.y
    steps = [
      tr("Open CommaView on your phone or head unit, on the same Wi-Fi as this comma"),
      tr("Add a comma, then scan this code, or type the code and address below"),
    ]
    for text in steps:
      wrapped = wrap_text(body, text, 45, int(rect.width))
      rl.draw_text_ex(body, "\n".join(wrapped), rl.Vector2(rect.x, y), 45, 0.0, rl.Color(40, 40, 40, 255))
      y += len(wrapped) * 45 + 30

    if self._code is None:
      return
    rl.draw_text_ex(font, self._code.code, rl.Vector2(rect.x, y), 80, 4.0, rl.BLACK)
    y += 100
    address = ", ".join(self._code.addresses) if self._code.addresses else tr("Connect the comma to Wi-Fi first")
    rl.draw_text_ex(body, address, rl.Vector2(rect.x, y), 45, 0.0, rl.Color(40, 40, 40, 255))
    y += 70
    left = max(0, int(self._code.expires_at - time.monotonic()))
    rl.draw_text_ex(body, tr("New code in") + f" {left // 60}:{left % 60:02d}", rl.Vector2(rect.x, y), 40, 0.0,
                    rl.Color(90, 90, 90, 255))

  @staticmethod
  def _render_text_block(rect: rl.Rectangle, text: str) -> None:
    font = gui_app.font(FontWeight.BOLD)
    wrapped = wrap_text(font, text, 50, int(rect.width))
    y = rect.y + rect.height / 2 - len(wrapped) * 25
    for line in wrapped:
      size = measure_text_cached(font, line, 50)
      rl.draw_text_ex(font, line, rl.Vector2(rect.x + (rect.width - size.x) / 2, y), 50, 0.0, rl.Color(60, 60, 60, 255))
      y += 50
