"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Installs, updates and removes the CommaView runtime (https://commaview.com) and makes its pairing codes. Nothing is
downloaded or run until asked from settings. Every call returns at once; the work runs in threads.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from enum import Enum

RUNTIME_DIR = "/data/commaview"
LOG_DIR = "/data/commaview-integration"
INSTALLER_URL = "https://commaview.com/commaviewd/install.sh"
CURRENT_RELEASE_URL = "https://commaview.com/api/current-release"
CONTROL_URL = "http://127.0.0.1:5002"
USER_AGENT = "sunnypilot-commaview/1"  # commaview.com refuses urllib's default

EXIT_DRIVING = 42  # the installer refused while driving
EXIT_QUEUED = 75  # the installer queued the job for when the car is parked

STATUS_TTL_S = 2.0
CURRENT_RELEASE_TTL_S = 15 * 60
CHECK_ANSWER_SHOWN_S = 4.0
JOB_TIMEOUT_S = 15 * 60
PAIR_TIMEOUT_S = 10
BACKGROUND_NICE = 10


class UpdateState(Enum):
  UNKNOWN = "unknown"
  AVAILABLE = "available"
  UP_TO_DATE = "up_to_date"
  AHEAD = "ahead"  # newer than the current release, e.g. an alpha installed from the app


class JobKind(Enum):
  INSTALL = "install"
  UPDATE = "update"
  UNINSTALL = "uninstall"


class JobState(Enum):
  IDLE = "idle"
  RUNNING = "running"
  DONE = "done"
  QUEUED = "queued"
  REFUSED_DRIVING = "refused_driving"
  FAILED = "failed"


@dataclass
class RuntimeStatus:
  installed: bool = False
  running: bool = False
  version: str = ""
  reboot_required: bool = False
  deferred_maintenance: str = ""
  current_release: str = ""
  update: UpdateState = UpdateState.UNKNOWN


@dataclass
class Job:
  kind: JobKind | None = None
  state: JobState = JobState.IDLE
  last_line: str = ""


@dataclass
class PairingCode:
  code: str
  addresses: list[str]
  expires_at: float  # time.monotonic()

  def qr_payload(self) -> str:
    address = self.addresses[0] if self.addresses else ""
    return f"commaview://phone-invite?ip={address}&code={self.code}"


class PairingUnavailable(Exception):
  pass


def release_order(tag: str) -> tuple[int, int, int, int, int] | None:
  """Sorts releases as the installer does: version, then dev < alpha < beta < release, then build number."""
  match = re.fullmatch(r"v?(\d{1,9})\.(\d{1,9})\.(\d{1,9})(?:-(dev|alpha|beta)(?:\.(\d{1,9}))?)?", tag.strip())
  if not match:
    return None
  major, minor, patch, stage, number = match.groups()
  return int(major), int(minor), int(patch), {"dev": 0, "alpha": 1, "beta": 2, None: 3}[stage], int(number or 0)


def update_state(installed: str, current: str) -> UpdateState:
  have, offered = release_order(installed), release_order(current)
  if have is None or offered is None:
    return UpdateState.UNKNOWN
  if offered > have:
    return UpdateState.AVAILABLE
  return UpdateState.UP_TO_DATE if offered == have else UpdateState.AHEAD


def _installed_version() -> str:
  try:
    with open(os.path.join(RUNTIME_DIR, "version.env")) as f:
      for line in f:
        key, _, value = line.strip().partition("=")
        if key == "RELEASE_TAG":
          return value.strip().strip('"')
  except OSError:
    pass
  return ""


def _get(url: str, timeout: float, limit: int):
  with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout) as resp:
    return json.loads(resp.read(limit))


def _fetch_current_release() -> str:
  tag = _get(CURRENT_RELEASE_URL, 5.0, 64 * 1024).get("runtimeTag")
  return tag if isinstance(tag, str) and release_order(tag) else ""


def _as_background() -> None:
  # The UI runs SCHED_FIFO pinned to one core, which children inherit: run them as ordinary processes instead.
  try:
    os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    os.sched_setaffinity(0, range(os.cpu_count() or 1))
  except (AttributeError, OSError):
    pass
  os.nice(BACKGROUND_NICE)


class CommaViewIntegration:
  def __init__(self):
    self._lock = threading.Lock()
    self._status = RuntimeStatus()
    self._status_at = float("-inf")
    self._refreshing = False
    self._current_release = ""
    self._current_release_at = float("-inf")
    self._checking = False
    self._checked_at = float("-inf")
    self._job = Job()

  def status(self) -> RuntimeStatus:
    with self._lock:
      if time.monotonic() - self._status_at > STATUS_TTL_S and not self._refreshing:
        self._refreshing = True
        threading.Thread(target=self._refresh, daemon=True).start()
      return self._status

  def check_for_update(self, announce: bool = True) -> None:
    """Looks up the current release now. With announce, just_checked() is True for a moment after."""
    with self._lock:
      if self._checking:
        return
      self._checking = True
    threading.Thread(target=self._check, args=(announce,), daemon=True).start()

  def checking(self) -> bool:
    return self._checking

  def just_checked(self) -> bool:
    return time.monotonic() - self._checked_at < CHECK_ANSWER_SHOWN_S

  def job(self) -> Job:
    return self._job

  def start(self, kind: JobKind) -> bool:
    with self._lock:
      if self._job.state == JobState.RUNNING:
        return False
      self._job = Job(kind=kind, state=JobState.RUNNING)
    threading.Thread(target=self._run_job, args=(kind,), daemon=True).start()
    return True

  def pairing_code(self) -> PairingCode:
    """A one-time code for a phone to pair with. Blocks for a moment."""
    binary = os.path.join(RUNTIME_DIR, "commaviewd")
    if not os.path.isfile(binary):
      raise PairingUnavailable("not_installed")
    try:
      done = subprocess.run([binary, "phones", "screen-invite"], capture_output=True, text=True, timeout=PAIR_TIMEOUT_S,
                            preexec_fn=_as_background)
    except (OSError, subprocess.TimeoutExpired) as e:
      raise PairingUnavailable("no_answer") from e
    if done.returncode == 2:  # a runtime from before screen pairing prints its usage
      raise PairingUnavailable("runtime_too_old")
    try:
      answer = json.loads(done.stdout)
      return PairingCode(code=str(answer["code"]), addresses=[str(a) for a in answer.get("addresses", [])],
                         expires_at=time.monotonic() + float(answer.get("expiresInS", 600)))
    except (ValueError, KeyError, TypeError) as e:
      raise PairingUnavailable("bad_answer") from e

  def _refresh(self) -> None:
    status = RuntimeStatus(installed=os.path.isfile(os.path.join(RUNTIME_DIR, "version.env")), version=_installed_version())
    if status.installed:
      try:
        answer = _get(f"{CONTROL_URL}/commaview/status", 1.0, 256 * 1024)
        status.running = True
        status.version = str(answer.get("version") or status.version)
        status.reboot_required = bool(answer.get("rebootRequired"))
        deferred = answer.get("deferredMaintenance")
        if isinstance(deferred, dict) and deferred.get("state") in ("waiting", "running"):
          status.deferred_maintenance = str(deferred.get("action") or deferred.get("state"))
      except Exception:
        pass
      status.current_release = self._current_release_tag()
      status.update = update_state(_installed_version() or status.version, status.current_release)
    with self._lock:
      self._status = status
      self._status_at = time.monotonic()
      self._refreshing = False

  def _current_release_tag(self) -> str:
    if time.monotonic() - self._current_release_at > CURRENT_RELEASE_TTL_S:
      try:
        self._current_release = _fetch_current_release()
      except Exception:
        self._current_release = ""
      # retry a failed lookup after a minute
      self._current_release_at = time.monotonic() - (0 if self._current_release else CURRENT_RELEASE_TTL_S - 60)
    return self._current_release

  def _check(self, announce: bool) -> None:
    self._current_release_at = float("-inf")
    self._refresh()
    self._checking = False
    if announce:
      self._checked_at = time.monotonic()

  def _command(self, kind: JobKind, workdir: str) -> list[str]:
    if kind == JobKind.UNINSTALL:
      return ["bash", os.path.join(RUNTIME_DIR, "uninstall.sh"), "--force-offroad"]
    installed = os.path.join(RUNTIME_DIR, "install.sh")
    if kind == JobKind.UPDATE and os.path.isfile(installed):
      return ["bash", installed, "--force-offroad"]
    script = os.path.join(workdir, "install.sh")
    request = urllib.request.Request(INSTALLER_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as resp, open(script, "wb") as f:
      shutil.copyfileobj(resp, f)
    return ["bash", script, "--force-offroad"]

  def _run_job(self, kind: JobKind) -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    started = time.monotonic()
    exit_code, last_line = None, ""
    with open(os.path.join(LOG_DIR, f"{kind.value}.log"), "w", buffering=1) as log:
      def write(line: str) -> None:
        log.write(f"{time.monotonic() - started:7.1f}s  {line}\n")

      try:
        with tempfile.TemporaryDirectory(prefix="commaview-") as workdir:
          proc = subprocess.Popen(self._command(kind, workdir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  errors="replace", cwd=workdir, preexec_fn=_as_background)
          assert proc.stdout is not None
          watchdog = threading.Timer(JOB_TIMEOUT_S, proc.kill)
          watchdog.start()
          for line in proc.stdout:
            line = line.rstrip("\n")
            write(line)
            last_line = line.strip()[:200] or last_line
          exit_code = proc.wait()
          watchdog.cancel()
      except Exception as e:
        last_line = f"{type(e).__name__}: {e}"
        write(last_line)
      write(f"finished: exit {exit_code}")

    state = {0: JobState.DONE, EXIT_QUEUED: JobState.QUEUED, EXIT_DRIVING: JobState.REFUSED_DRIVING}.get(exit_code, JobState.FAILED)
    with self._lock:
      self._job = Job(kind=kind, state=state, last_line=last_line)
      self._status_at = float("-inf")
      self._current_release_at = float("-inf")


commaview = CommaViewIntegration()
