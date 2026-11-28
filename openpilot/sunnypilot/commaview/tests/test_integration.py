"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from openpilot.sunnypilot.commaview import integration
from openpilot.sunnypilot.commaview.integration import CommaViewIntegration, JobKind, JobState, PairingUnavailable, UpdateState


def write_script(path, body: str) -> None:
  with open(path, "w") as f:
    f.write("#!/usr/bin/env bash\n" + body)
  os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


def wait_for(predicate, timeout=5.0):
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    if predicate():
      return
    time.sleep(0.02)
  raise AssertionError("timed out")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
  runtime_dir = tmp_path / "commaview"
  runtime_dir.mkdir()
  monkeypatch.setattr(integration, "RUNTIME_DIR", str(runtime_dir))
  monkeypatch.setattr(integration, "LOG_DIR", str(tmp_path / "logs"))
  monkeypatch.setattr(integration, "CONTROL_URL", "http://127.0.0.1:9")  # nothing listens
  monkeypatch.setattr(integration, "CURRENT_RELEASE_URL", "http://127.0.0.1:9/api/current-release")
  monkeypatch.setattr(integration, "STATUS_TTL_S", 0.0)
  return runtime_dir


@pytest.fixture
def control_api(monkeypatch):
  answer = {"version": "v0.0.60-alpha.1", "rebootRequired": True, "roadPhase": "parked",
            "deferredMaintenance": {"state": "none"}, "capabilities": ["runtime-update", "phones"],
            "_current": "v0.0.60-alpha.1"}

  class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
      if self.path == "/api/current-release":
        answer["_agent"] = self.headers.get("User-Agent", "")
      body = json.dumps(answer if self.path == "/commaview/status" else {"runtimeTag": answer["_current"]}).encode()
      self.send_response(200 if self.path in ("/commaview/status", "/api/current-release") else 404)
      self.send_header("Content-Length", str(len(body)))
      self.end_headers()
      self.wfile.write(body)

    def log_message(self, *args):
      pass

  server = HTTPServer(("127.0.0.1", 0), Handler)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  monkeypatch.setattr(integration, "CONTROL_URL", f"http://127.0.0.1:{server.server_port}")
  monkeypatch.setattr(integration, "CURRENT_RELEASE_URL", f"http://127.0.0.1:{server.server_port}/api/current-release")
  yield answer
  server.shutdown()


def fresh_status(cv: CommaViewIntegration):
  first = cv.status()
  wait_for(lambda: cv.status() is not first)
  return cv.status()


def test_not_installed(runtime):
  status = fresh_status(CommaViewIntegration())
  assert not status.installed and not status.running and status.version == ""


def test_installed_but_not_running_reads_version_env(runtime):
  (runtime / "version.env").write_text('VERSION="0.0.59"\nRELEASE_TAG="v0.0.59-beta"\n')
  status = fresh_status(CommaViewIntegration())
  assert status.installed and not status.running and status.version == "v0.0.59-beta"


def test_running_reads_the_control_api(runtime, control_api):
  (runtime / "version.env").write_text('RELEASE_TAG="v0.0.59-beta"\n')
  status = fresh_status(CommaViewIntegration())
  assert status.running and status.version == "v0.0.60-alpha.1" and status.reboot_required
  assert status.road_phase == "parked" and status.deferred_maintenance == "" and "phones" in status.capabilities

  control_api["deferredMaintenance"] = {"state": "waiting", "action": "install"}
  assert fresh_status(CommaViewIntegration()).deferred_maintenance == "install"


@pytest.mark.parametrize(("exit_code", "state"), [
  (0, JobState.DONE),
  (75, JobState.QUEUED),
  (42, JobState.REFUSED_DRIVING),
  (1, JobState.FAILED),
])
def test_uninstall_job_outcomes(runtime, exit_code, state):
  write_script(runtime / "uninstall.sh", f'echo "args: $*"\necho "last words"\nexit {exit_code}\n')
  cv = CommaViewIntegration()
  assert cv.start(JobKind.UNINSTALL)
  wait_for(lambda: cv.job().state != JobState.RUNNING)
  job = cv.job()
  assert job.state == state and job.exit_code == exit_code and job.kind == JobKind.UNINSTALL
  assert job.last_line == "last words"
  log = (runtime.parent / "logs" / "uninstall.log").read_text()
  assert "args: --force-offroad" in log  # queued until parked, never refused, from the panel


def test_one_job_at_a_time(runtime):
  write_script(runtime / "uninstall.sh", "sleep 0.5\n")
  cv = CommaViewIntegration()
  assert cv.start(JobKind.UNINSTALL)
  assert not cv.start(JobKind.UPDATE)
  wait_for(lambda: cv.job().state == JobState.DONE)


def test_update_runs_the_installed_installer(runtime):
  write_script(runtime / "install.sh", 'echo "installed installer $*"\n')
  cv = CommaViewIntegration()
  cv.start(JobKind.UPDATE)
  wait_for(lambda: cv.job().state != JobState.RUNNING)
  assert cv.job().state == JobState.DONE and cv.job().last_line == "installed installer --force-offroad"


def test_first_install_downloads_the_hosted_installer(runtime, tmp_path, monkeypatch):
  hosted = tmp_path / "hosted-install.sh"
  hosted.write_text('echo "hosted installer ran"\n')
  monkeypatch.setattr(integration, "INSTALLER_URL", hosted.as_uri())
  cv = CommaViewIntegration()
  cv.start(JobKind.INSTALL)
  wait_for(lambda: cv.job().state != JobState.RUNNING)
  assert cv.job().state == JobState.DONE and cv.job().last_line == "hosted installer ran"


def test_failed_download_is_a_failed_job(runtime, tmp_path, monkeypatch):
  monkeypatch.setattr(integration, "INSTALLER_URL", (tmp_path / "missing.sh").as_uri())
  cv = CommaViewIntegration()
  cv.start(JobKind.INSTALL)
  wait_for(lambda: cv.job().state != JobState.RUNNING)
  assert cv.job().state == JobState.FAILED and cv.job().exit_code is None and cv.job().last_line


def test_pairing_code(runtime):
  write_script(runtime / "commaviewd", '[ "$1 $2" = "phones screen-invite" ] || exit 2\n' +
                                       'echo \'{"v":1,"code":"AV5D-3G8P-KQGH","expiresInS":600,"addresses":["192.168.1.20","10.0.0.5"]}\'\n')
  code = CommaViewIntegration().pairing_code()
  assert code.code == "AV5D-3G8P-KQGH" and code.addresses == ["192.168.1.20", "10.0.0.5"]
  assert 590 < code.expires_at - time.monotonic() <= 600
  # What CommaView's app scans: the first address and the code.
  assert code.qr_payload() == "commaview://phone-invite?ip=192.168.1.20&code=AV5D-3G8P-KQGH"


def test_pairing_code_unavailable(runtime):
  with pytest.raises(PairingUnavailable, match="not_installed"):
    CommaViewIntegration().pairing_code()
  write_script(runtime / "commaviewd", 'echo "Usage: commaviewd phones <list | invite>" >&2\nexit 2\n')
  with pytest.raises(PairingUnavailable, match="runtime_too_old"):
    CommaViewIntegration().pairing_code()
  write_script(runtime / "commaviewd", 'echo "not json"\n')
  with pytest.raises(PairingUnavailable, match="bad_answer"):
    CommaViewIntegration().pairing_code()



@pytest.mark.parametrize(("installed", "current", "state"), [
  ("v0.0.62-beta", "v0.0.63-beta", UpdateState.AVAILABLE),
  ("v0.0.62-beta", "v0.0.62-beta", UpdateState.UP_TO_DATE),
  ("v0.0.63-alpha.2", "v0.0.62-beta", UpdateState.AHEAD),  # an alpha tester's comma, updated from the app
  ("v0.0.63-alpha.2", "v0.0.63-beta", UpdateState.AVAILABLE),  # the beta of the same version follows its alphas
  ("v0.0.63-alpha.2", "v0.0.63-alpha.10", UpdateState.AVAILABLE),
  ("v0.0.63-beta", "v0.0.63", UpdateState.AVAILABLE),
  ("v1.2.3-test.1", "v0.0.62-beta", UpdateState.UNKNOWN),  # a name it can't place: Update tries, the installer decides
  ("v0.0.62-beta", "", UpdateState.UNKNOWN),  # the lookup failed
  ("0.0.62-beta", "v0.0.62-beta", UpdateState.UP_TO_DATE),
])
def test_update_state(installed, current, state):
  assert integration.update_state(installed, current) == state


def test_status_says_whether_an_update_is_offered(runtime, control_api):
  (runtime / "version.env").write_text('RELEASE_TAG="v0.0.60-alpha.1"\n')
  status = fresh_status(CommaViewIntegration())
  assert status.current_release == "v0.0.60-alpha.1" and status.update == UpdateState.UP_TO_DATE

  control_api["_current"] = "v0.0.61-beta"
  status = fresh_status(CommaViewIntegration())
  assert status.current_release == "v0.0.61-beta" and status.update == UpdateState.AVAILABLE

  control_api["_current"] = "v0.0.59-beta"
  assert fresh_status(CommaViewIntegration()).update == UpdateState.AHEAD


def test_status_without_the_lookup(runtime):
  (runtime / "version.env").write_text('RELEASE_TAG="v0.0.60-alpha.1"\n')
  status = fresh_status(CommaViewIntegration())
  assert status.current_release == "" and status.update == UpdateState.UNKNOWN


def test_commaview_com_is_asked_with_the_integrations_user_agent(control_api):
  # commaview.com refuses Python's default User-Agent with 403.
  assert integration._fetch_current_release() == "v0.0.60-alpha.1"
  assert control_api["_agent"] == integration.USER_AGENT
  assert not control_api["_agent"].startswith("Python-urllib")


def test_job_log_places_each_line_and_samples_the_system(runtime, monkeypatch):
  monkeypatch.setattr(integration, "SAMPLE_EVERY_S", 0.1)
  write_script(runtime / "install.sh", 'echo "unpacking"\nsleep 0.4\necho "done"\n')
  cv = CommaViewIntegration()
  cv.start(JobKind.UPDATE)
  cv.note_frame(0.25)
  wait_for(lambda: cv.job().state != JobState.RUNNING)
  log = (runtime.parent / "logs" / "update.log").read_text().splitlines()
  # Each line starts with the seconds since the job started.
  assert all(line.split("s  ", 1)[0].strip().replace(".", "").isdigit() for line in log)
  assert any(line.endswith("s  unpacking") for line in log) and log[-1].endswith("finished: exit 0")
  samples = [line for line in log if "  -- cpu " in line]
  assert samples and "ui slowest frame 250 ms" in samples[0]
  assert cv.job().state == JobState.DONE and cv.job().last_line == "done"


def test_a_check_asks_for_the_current_release_at_once(runtime, control_api):
  (runtime / "version.env").write_text('RELEASE_TAG="v0.0.60-alpha.1"\n')
  cv = CommaViewIntegration()
  wait_for(lambda: cv.status().update == UpdateState.UP_TO_DATE)
  # A release comes out: the 15-minute lookup hasn't seen it, a check does.
  control_api["_current"] = "v0.0.61-beta"
  assert cv.status().update == UpdateState.UP_TO_DATE
  cv.check_for_update(announce=False)
  assert cv.checking()
  wait_for(lambda: not cv.checking())
  assert cv.status().update == UpdateState.AVAILABLE and not cv.just_checked()


def test_a_tapped_check_shows_its_answer_for_a_moment(runtime, control_api, monkeypatch):
  monkeypatch.setattr(integration, "CHECK_ANSWER_SHOWN_S", 0.3)
  (runtime / "version.env").write_text('RELEASE_TAG="v0.0.60-alpha.1"\n')
  cv = CommaViewIntegration()
  cv.check_for_update()
  wait_for(lambda: not cv.checking())
  assert cv.just_checked() and cv.status().update == UpdateState.UP_TO_DATE
  wait_for(lambda: not cv.just_checked())


def test_samples_tell_the_uis_drawing_from_this_modules_threads(runtime, monkeypatch):
  monkeypatch.setattr(integration, "SAMPLE_EVERY_S", 0.1)
  monkeypatch.setattr(integration, "PANEL_WATCH_S", 0.35)
  cv = CommaViewIntegration()
  cv.watch_panel()
  cv.watch_panel()  # once a minute at most
  log_path = runtime.parent / "logs" / "panel.log"
  wait_for(lambda: log_path.exists() and "ui process" in log_path.read_text())
  time.sleep(0.5)
  log = log_path.read_text().splitlines()
  assert log[0].endswith("the panel opened, nothing running")
  samples = [line for line in log if "  -- cpu " in line]
  assert 2 <= len(samples) <= 4
  assert all("ui process ui " in line and "cv-sampler" in line for line in samples)


def test_samples_say_where_the_drawing_thread_is(runtime, monkeypatch):
  monkeypatch.setattr(integration, "SAMPLE_EVERY_S", 0.1)
  monkeypatch.setattr(integration, "PANEL_WATCH_S", 0.35)
  cv = CommaViewIntegration()
  cv.watch_panel()
  log_path = runtime.parent / "logs" / "panel.log"


  def drawing():
    time.sleep(0.6)

  drawing()  # the main thread here, as the UI's drawing
  wait_for(lambda: log_path.exists() and "ui at " in log_path.read_text())
  log = log_path.read_text()
  assert " drawing < test_integration.py:" in log and "ui waits S:" in log


PROBE = "import os; print(os.sched_getscheduler(0) == os.SCHED_OTHER, len(os.sched_getaffinity(0)) == os.cpu_count(), os.nice(0))"


def test_the_installer_runs_as_an_ordinary_background_process(runtime):
  # The UI runs pinned to one core; its children must not inherit that (they starved the UI).
  write_script(runtime / "install.sh", f'python3 -c "{PROBE}"\n')
  parent_nice = os.nice(0)
  original = os.sched_getaffinity(0)
  os.sched_setaffinity(0, {sorted(original)[0]})
  try:
    cv = CommaViewIntegration()
    cv.start(JobKind.UPDATE)
    wait_for(lambda: cv.job().state != JobState.RUNNING)
  finally:
    os.sched_setaffinity(0, original)
  assert cv.job().last_line == f"True True {min(19, parent_nice + integration.BACKGROUND_NICE)}"


REALTIME_PARENT = """
import os, subprocess, sys
os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(1))
from openpilot.sunnypilot.commaview.integration import _as_background
probe = "import os; print(os.sched_getscheduler(0) == os.SCHED_OTHER)"
print(subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, preexec_fn=_as_background).stdout)
"""


def test_a_realtime_ui_starts_the_installer_as_an_ordinary_process():
  # Where this machine allows it, as on a comma: a parent at SCHED_FIFO, as openpilot's UI.
  env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
  done = subprocess.run([sys.executable, "-c", REALTIME_PARENT], capture_output=True, text=True, env=env)
  if "PermissionError" in done.stderr:
    pytest.skip("this machine doesn't allow realtime scheduling")
  assert done.stdout.strip() == "True", done.stderr
