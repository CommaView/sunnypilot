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
from openpilot.sunnypilot.commaview.integration import commaview, PairingCode, PairingUnavailable
from openpilot.system.ui.lib.application import FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.sunnypilot.widgets.commaview_pairing_dialog import PAIRING_SCREEN_TIMEOUT_S, REFRESH_BEFORE_EXPIRY_S, \
  pairing_message
from openpilot.system.ui.widgets.label import UnifiedLabel
from openpilot.system.ui.widgets.nav_widget import NavWidget

WHITE_90 = rl.Color(255, 255, 255, int(255 * 0.9))
WHITE_60 = rl.Color(255, 255, 255, int(255 * 0.6))


class CommaViewPairingDialogMici(NavWidget):
  """comma four: the QR code on the left, the code and the comma's address beside it."""

  def __init__(self):
    super().__init__()
    self._code: PairingCode | None = None
    self._shown_code = ""
    self._error = ""
    self._fetching = False
    self._lock = threading.Lock()
    self._qr_texture: rl.Texture | None = None
    self._title = UnifiedLabel(tr("pair with commaview"), font_size=34, font_weight=FontWeight.BOLD, text_color=WHITE_90,
                               line_height=0.8)
    self._code_label = UnifiedLabel("", font_size=28, font_weight=FontWeight.BOLD, text_color=rl.WHITE)
    self._detail = UnifiedLabel("", font_size=26, font_weight=FontWeight.ROMAN, text_color=WHITE_60)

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
      self._code, self._error, self._fetching = code, error, False

  def _update_state(self):
    super()._update_state()
    with self._lock:
      due = self._code is None or time.monotonic() > self._code.expires_at - REFRESH_BEFORE_EXPIRY_S
      if due and not self._fetching and not self._error:
        self._fetching = True
        threading.Thread(target=self._fetch_code, daemon=True).start()
      code = self._code
    if code and code.code != self._shown_code:
      try:
        if self._qr_texture and self._qr_texture.id != 0:
          rl.unload_texture(self._qr_texture)
        # Dark on light, with its quiet zone: CommaView's scanner, like most apps', doesn't read an inverted code.
        self._qr_texture = make_texture(code.qr_payload())
      except Exception:
        cloudlog.exception("commaview: QR code failed")
        self._qr_texture = None
      self._shown_code = code.code
      self._code_label.set_text(code.code)

  def _render(self, rect: rl.Rectangle):
    qr_size = self._rect.height
    if self._qr_texture and not self._error:
      scale = qr_size / self._qr_texture.height
      rl.draw_texture_ex(self._qr_texture, rl.Vector2(round(self._rect.x + 8), round(self._rect.y)), 0.0, scale, rl.WHITE)

    x = self._rect.x + 8 + qr_size + 24
    width = int(self._rect.width - (x - self._rect.x) - 8)
    def draw(label: UnifiedLabel, y: float) -> float:
      # Each label sized for its text now: one made with no text has no height of its own.
      height = label.get_content_height(width)
      label.render(rl.Rectangle(x, y, width, height))
      return y + height

    y = draw(self._title, self._rect.y + 16) + 12
    if self._error:
      self._detail.set_text(pairing_message(self._error))
    elif self._code is None:
      self._detail.set_text(tr("making a code..."))
    else:
      left = max(0, int(self._code.expires_at - time.monotonic()))
      address = ", ".join(self._code.addresses) if self._code.addresses else tr("connect to wi-fi first")
      self._detail.set_text(f"{address}\n" + tr("new code in") + f" {left // 60}:{left % 60:02d}")
      y = draw(self._code_label, y) + 8
    draw(self._detail, y)

  # Open while someone fetches their phone: the settings would close after a few seconds with the car on.
  def show_event(self):
    super().show_event()
    device.set_override_interactive_timeout(PAIRING_SCREEN_TIMEOUT_S)

  def hide_event(self):
    super().hide_event()
    device.set_override_interactive_timeout(None)

  def __del__(self):
    if self._qr_texture and self._qr_texture.id != 0:
      rl.unload_texture(self._qr_texture)
