"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from openpilot.sunnypilot.commaview import integration
from openpilot.sunnypilot.commaview.integration import CommaViewIntegration, JobKind, JobState, PairingUnavailable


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
  monkeypatch.setattr(integration, "STATUS_TTL_S", 0.0)
  return runtime_dir


@pytest.fixture
def control_api(monkeypatch):
  answer = {"version": "v0.0.60-alpha.1", "rebootRequired": True, "roadPhase": "parked",
            "deferredMaintenance": {"state": "none"}, "capabilities": ["runtime-update", "phones"]}

  class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
      body = json.dumps(answer).encode()
      self.send_response(200 if self.path == "/commaview/status" else 404)
      self.send_header("Content-Length", str(len(body)))
      self.end_headers()
      self.wfile.write(body)

    def log_message(self, *args):
      pass

  server = HTTPServer(("127.0.0.1", 0), Handler)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  monkeypatch.setattr(integration, "CONTROL_URL", f"http://127.0.0.1:{server.server_port}")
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

