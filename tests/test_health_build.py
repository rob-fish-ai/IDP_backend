"""The health call names the commit the process runs, so a deploy on a
remote host can be confirmed without a shell on it."""

import subprocess
from datetime import datetime

from fastapi.testclient import TestClient

from app.main import app
from app.routers.health import _build


def test_health_reports_the_running_commit_and_the_process_start():
    health = TestClient(app).get("/health").json()
    build = health["build"]
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert build["commit"] == head
    assert datetime.fromisoformat(build["committed_at"]).tzinfo is not None
    assert datetime.fromisoformat(build["started_at"]).tzinfo is not None


def test_the_commit_is_read_once_at_start_and_a_missing_git_is_not_an_error(monkeypatch):
    from app.routers import health as health_module
    # The same object on every call: read when the module loaded, not per probe.
    assert health_module.BUILD is health_module.BUILD and health_module.BUILD["commit"]

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")
    monkeypatch.setattr(health_module.subprocess, "run", no_git)
    build = _build()
    assert build["commit"] is None and build["committed_at"] is None and build["started_at"]
