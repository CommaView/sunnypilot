"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

CommaView (https://commaview.com) on the comma itself: whether its runtime (commaviewd) is installed and what it
says about itself, installing, updating and removing it, and the code that pairs a phone, tablet or head unit with
it from this screen. Nothing here runs until someone asks for it in settings: no download, no service and no
network listener comes with sunnypilot itself.

The runtime does the work. Its installer downloads a release from commaview.com, checks its checksum, keeps the
previous runtime to fall back to, and refuses while driving (it queues the job for the next time the car is parked
or offroad, when asked to). This module only starts those scripts and reads what they report, so a panel can draw
it without blocking the UI thread.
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
from dataclasses import dataclass, field
from enum import Enum

RUNTIME_DIR = os.environ.get("COMMAVIEW_RUNTIME_DIR", "/data/commaview")
INSTALLER_URL = os.environ.get("COMMAVIEW_INSTALLER_URL", "https://commaview.com/commaviewd/install.sh")
CONTROL_URL = os.environ.get("COMMAVIEW_CONTROL_URL", "http://127.0.0.1:5002")
# The release CommaView offers everyone, as the installer looks it up.
CURRENT_RELEASE_URL = os.environ.get("COMMAVIEW_CURRENT_RELEASE_URL", "https://commaview.com/api/current-release")
LOG_DIR = os.environ.get("COMMAVIEW_INTEGRATION_LOG_DIR", "/data/commaview-integration")
# commaview.com refuses Python's default User-Agent, so requests there name this integration.
USER_AGENT = "sunnypilot-commaview/1"

# The installer's own exit codes (CommaView's install guide).
EXIT_DRIVING = 42  # refused while driving: nothing changed
EXIT_QUEUED = 75  # queued until the car is parked or offroad (--force-offroad)

STATUS_TTL_S = 2.0
CURRENT_RELEASE_TTL_S = 15 * 60
JOB_TIMEOUT_S = 15 * 60
PAIR_TIMEOUT_S = 10
# After a check someone asked for, how long "up to date" stays on the button.
CHECK_ANSWER_SHOWN_S = 4.0


class UpdateState(Enum):
  UNKNOWN = "unknown"  # nothing installed, or the current release couldn't be looked up: Update tries anyway
  AVAILABLE = "available"  # the current release is newer than this comma's
  UP_TO_DATE = "up_to_date"  # this comma has the current release
  AHEAD = "ahead"  # this comma has a newer runtime than the current release (an alpha tester's, from the app)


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
  version: str = ""
  # The control API answered (the runtime is running).
  running: bool = False
  reboot_required: bool = False
  road_phase: str = ""
  deferred_maintenance: str = ""
  capabilities: list[str] = field(default_factory=list)
  current_release: str = ""
  update: UpdateState = UpdateState.UNKNOWN


@dataclass
class Job:
  kind: JobKind | None = None
  state: JobState = JobState.IDLE
  started_at: float = 0.0
  exit_code: int | None = None
  # The installer's last line, for the panel to show when it fails.
  last_line: str = ""


@dataclass
class PairingCode:
  code: str
  addresses: list[str]
  expires_at: float  # time.monotonic()

  def qr_payload(self) -> str:
    # What CommaView's app reads from an invitation's QR code. The app joins the
    # comma at that address with the code as an invitation; the comma counts the phone as one added on the comma.
    address = self.addresses[0] if self.addresses else ""
    return f"commaview://phone-invite?ip={address}&code={self.code}"


class PairingUnavailable(Exception):
  """The runtime can't make a pairing code: not installed, not running, or too old to make one for this screen."""


def _read_version_env(path: str) -> str:
  try:
    with open(path) as f:
      for line in f:
        key, _, value = line.strip().partition("=")
        if key == "RELEASE_TAG":
          return value.strip().strip('"')
  except OSError:
    pass
  return ""


def release_order(tag: str) -> tuple[int, int, int, int, int] | None:
  """How releases sort, as the installer sorts them: a version, then dev < alpha < beta < the release itself, then
  the build's number. None for a name it can't place."""
  match = re.fullmatch(r"v?(\d{1,9})\.(\d{1,9})\.(\d{1,9})(?:-(dev|alpha|beta)(?:\.(\d{1,9}))?)?", tag.strip())
  if not match:
    return None
  major, minor, patch, stage, number = match.groups()
  rank = {"dev": 0, "alpha": 1, "beta": 2, None: 3}[stage]
  return int(major), int(minor), int(patch), rank, int(number or 0)


def update_state(installed: str, current: str) -> UpdateState:
  have, offered = release_order(installed), release_order(current)
  if have is None or offered is None:
    return UpdateState.UNKNOWN
  if offered > have:
    return UpdateState.AVAILABLE
  return UpdateState.UP_TO_DATE if offered == have else UpdateState.AHEAD


def _request(url: str) -> urllib.request.Request:
  return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})


def _fetch_current_release() -> str:
  with urllib.request.urlopen(_request(CURRENT_RELEASE_URL), timeout=5.0) as answer:
    tag = json.loads(answer.read(64 * 1024)).get("runtimeTag")
  return tag if isinstance(tag, str) and release_order(tag) else ""


def _fetch_status() -> dict:
  with urllib.request.urlopen(f"{CONTROL_URL}/commaview/status", timeout=1.0) as answer:
    return json.loads(answer.read(256 * 1024))


def _last_line(text: str) -> str:
  lines = [line.strip() for line in text.splitlines() if line.strip()]
  return lines[-1][:200] if lines else ""


class _JobLog:
  """A job's log, written as it goes: each line with the seconds since the job started, so a stall can be placed."""

  def __init__(self, path: str, started: float):
    self._started = started
    self._lock = threading.Lock()
    try:
      self._file = open(path, "w", buffering=1)
    except OSError:
      self._file = None

  def write(self, line: str) -> None:
    with self._lock:
      if self._file:
        self._file.write(f"{time.monotonic() - self._started:7.1f}s  {line}\n")

  def close(self) -> None:
    with self._lock:
      if self._file:
        self._file.close()
        self._file = None


# How far below normal the installer and the pairing helper run.
BACKGROUND_NICE = 10


def _as_background() -> None:
  """In a child of the UI, before it runs: an ordinary background process. openpilot's UI runs realtime (SCHED_FIFO)
  pinned to its own core, and a child inherits both: the installer (and the runtime it starts) would share the UI's
  core at the UI's priority, which nice and ionice don't lower, and the UI stuttered for the whole install."""
  try:
    os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
  except (AttributeError, OSError):
    pass
  try:
    os.sched_setaffinity(0, range(os.cpu_count() or 1))
  except (AttributeError, OSError):
    pass
  try:
    os.nice(BACKGROUND_NICE)
  except OSError:
    pass


class CommaViewIntegration:
  """What a settings panel asks for, from the UI thread: every call returns at once; the work runs in a thread."""

  def __init__(self):
    self._lock = threading.Lock()
    self._status = RuntimeStatus()
    self._status_at = float("-inf")
    self._status_refreshing = False
    self._current_release = ""
    self._current_release_at = float("-inf")
    self._job = Job()
    # An update check someone asked for (the panel's button, or opening the panel).
    self._check_generation = 0
    self._checking = False
    self._announce_check = False
    self._check_answered_at = float("-inf")

  # --- status -----------------------------------------------------------------------------------------------------

  def status(self) -> RuntimeStatus:
    """The latest status (a few seconds old at most); asks the runtime again in the background when it's stale."""
    with self._lock:
      stale = time.monotonic() - self._status_at > STATUS_TTL_S
      if stale and not self._status_refreshing:
        self._status_refreshing = True
        threading.Thread(target=self._refresh_status, daemon=True).start()
      return self._status

  # --- checking for an update -------------------------------------------------------------------------------------

  def check_for_update(self, announce: bool = True) -> None:
    """Asks commaview.com for the current release now, in the background. [announce]: someone tapped the button,
    so the answer is shown (just_checked); opening the panel checks quietly."""
    with self._lock:
      self._check_generation += 1
      self._checking = True
      self._announce_check = announce
      self._current_release_at = float("-inf")
      self._status_at = float("-inf")
    self.status()

  def checking(self) -> bool:
    with self._lock:
      return self._checking

  def just_checked(self) -> bool:
    """A check someone tapped for ended a moment ago: the panel shows its answer ("up to date") for a while."""
    with self._lock:
      return time.monotonic() - self._check_answered_at < CHECK_ANSWER_SHOWN_S

  def _refresh_status(self) -> None:
    with self._lock:
      generation = self._check_generation
    status = RuntimeStatus()
    status.installed = os.path.isfile(os.path.join(RUNTIME_DIR, "version.env"))
    status.version = _read_version_env(os.path.join(RUNTIME_DIR, "version.env")) if status.installed else ""
    if status.installed:
      try:
        answer = _fetch_status()
        status.running = True
        status.version = str(answer.get("version") or status.version)
        status.reboot_required = bool(answer.get("rebootRequired"))
        status.road_phase = str(answer.get("roadPhase") or "")
        # A job queued until the car is parked or offroad ("waiting"; "none" or a finished job's state otherwise).
        deferred = answer.get("deferredMaintenance")
        if isinstance(deferred, dict) and deferred.get("state") in ("waiting", "running"):
          status.deferred_maintenance = str(deferred.get("action") or deferred.get("state"))
        capabilities = answer.get("capabilities")
        status.capabilities = [str(c) for c in capabilities] if isinstance(capabilities, list) else []
      except Exception:
        status.running = False
      status.current_release = self._current_release_tag()
      installed = _read_version_env(os.path.join(RUNTIME_DIR, "version.env")) or status.version
      status.update = update_state(installed, status.current_release)
    with self._lock:
      self._status = status
      self._status_at = time.monotonic()
      self._status_refreshing = False
      if self._checking:
        if generation == self._check_generation:
          self._checking = False
          if self._announce_check:
            self._check_answered_at = time.monotonic()
        else:
          # A check was asked for while this refresh ran: ask again at once, with the release looked up afresh.
          self._status_at = float("-inf")

  def _current_release_tag(self) -> str:
    """The current release, looked up again every quarter of an hour (and after every job); "" when unknown."""
    if time.monotonic() - self._current_release_at > CURRENT_RELEASE_TTL_S:
      try:
        self._current_release = _fetch_current_release()
      except Exception:
        self._current_release = ""
      # A failed lookup is tried again sooner.
      self._current_release_at = time.monotonic() - (0 if self._current_release else CURRENT_RELEASE_TTL_S - 60)
    return self._current_release

  # --- install, update, uninstall ---------------------------------------------------------------------------------

  def job(self) -> Job:
    with self._lock:
      return self._job

  def start(self, kind: JobKind, queue_if_driving: bool = True) -> bool:
    """Starts installing, updating or removing the runtime. False when a job is already running."""
    with self._lock:
      if self._job.state == JobState.RUNNING:
        return False
      self._job = Job(kind=kind, state=JobState.RUNNING, started_at=time.monotonic())
    threading.Thread(target=self._run_job, args=(kind, queue_if_driving), daemon=True).start()
    return True

  def _command(self, kind: JobKind, queue_if_driving: bool, workdir: str) -> list[str]:
    queue = ["--force-offroad"] if queue_if_driving else []
    if kind == JobKind.UNINSTALL:
      return ["bash", os.path.join(RUNTIME_DIR, "uninstall.sh"), *queue]
    installed = os.path.join(RUNTIME_DIR, "install.sh")
    if kind == JobKind.UPDATE and os.path.isfile(installed):
      # The installed installer asks commaview.com for the runtime paired with the current app release.
      return ["bash", installed, *queue]
    # First install: the hosted installer, downloaded over HTTPS to a file this process owns, then run.
    script = os.path.join(workdir, "install.sh")
    with urllib.request.urlopen(_request(INSTALLER_URL), timeout=30) as answer, open(script, "wb") as f:
      shutil.copyfileobj(answer, f)
    return ["bash", script, *queue]

  def _run_job(self, kind: JobKind, queue_if_driving: bool) -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"{kind.value}.log")
    exit_code: int | None = None
    lines: list[str] = []
    started = time.monotonic()
    log = _JobLog(log_path, started)
    try:
      with tempfile.TemporaryDirectory(prefix="commaview-") as workdir:
        log.write("downloading the installer" if kind == JobKind.INSTALL else f"starting {kind.value}")
        command = self._command(kind, queue_if_driving, workdir)
        log.write("running: " + " ".join(os.path.basename(c) if i == 1 else c for i, c in enumerate(command)))
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=workdir,
                                   preexec_fn=_as_background,
                                   errors="replace")
        watchdog = threading.Timer(JOB_TIMEOUT_S, process.kill)
        watchdog.start()
        try:
          assert process.stdout is not None
          for line in process.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            log.write(line)
          exit_code = process.wait()
        finally:
          watchdog.cancel()
    except Exception as e:
      lines.append(f"{type(e).__name__}: {e}")
      log.write(lines[-1])
    log.write(f"finished: exit {exit_code}")
    log.close()
    output = "\n".join(lines)

    if exit_code == 0:
      state = JobState.DONE
    elif exit_code == EXIT_QUEUED:
      state = JobState.QUEUED
    elif exit_code == EXIT_DRIVING:
      state = JobState.REFUSED_DRIVING
    else:
      state = JobState.FAILED
    with self._lock:
      self._job = Job(kind=kind, state=state, started_at=self._job.started_at, exit_code=exit_code, last_line=_last_line(output))
      self._status_at = float("-inf")  # read the status again now
      self._current_release_at = float("-inf")

  # --- pairing ----------------------------------------------------------------------------------------------------

  def pairing_code(self) -> PairingCode:
    """A one-time code (ten minutes, once) for a phone to join this comma with. Blocks for a moment: call it from a
    thread, or where a short wait is fine (opening the pairing dialog)."""
    binary = os.path.join(RUNTIME_DIR, "commaviewd")
    if not os.path.isfile(binary):
      raise PairingUnavailable("not_installed")
    try:
      done = subprocess.run([binary, "phones", "screen-invite"], capture_output=True, text=True, timeout=PAIR_TIMEOUT_S,
                            preexec_fn=_as_background)
    except (OSError, subprocess.TimeoutExpired) as e:
      raise PairingUnavailable("no_answer") from e
    if done.returncode == 2:
      # A runtime from before screen pairing answers with its usage.
      raise PairingUnavailable("runtime_too_old")
    try:
      answer = json.loads(done.stdout)
      code = str(answer["code"])
      addresses = [str(a) for a in answer.get("addresses", [])]
      expires_in = float(answer.get("expiresInS", 600))
    except (ValueError, KeyError, TypeError) as e:
      raise PairingUnavailable("bad_answer") from e
    return PairingCode(code=code, addresses=addresses, expires_at=time.monotonic() + expires_in)


commaview = CommaViewIntegration()
