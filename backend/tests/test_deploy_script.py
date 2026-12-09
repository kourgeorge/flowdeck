"""Checks for scripts/deploy.sh and the systemd units it installs.

Prod used to be started by hand with start_flowdeck.sh, so a reboot left the
site down. These tests keep the units boot-enabled and self-restarting, and run
deploy.sh in --dry-run so it is exercised on machines without systemd.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
BACKEND_UNIT = SCRIPTS / "flowdeck-backend.service"
FRONTEND_UNIT = SCRIPTS / "flowdeck-frontend.service"
DEPLOY = SCRIPTS / "deploy.sh"


def _unit_lines(path):
    return [line.strip() for line in path.read_text().splitlines()]


def _directive_values(path, key):
    prefix = key + "="
    values = []
    for line in _unit_lines(path):
        if line.startswith(prefix):
            values.extend(line[len(prefix):].split())
    return values


@pytest.mark.parametrize("unit", [BACKEND_UNIT, FRONTEND_UNIT], ids=lambda p: p.name)
def test_unit_starts_on_boot_and_always_restarts(unit):
    lines = _unit_lines(unit)
    assert "WantedBy=multi-user.target" in lines
    assert "Restart=always" in lines
    assert not any(line.startswith("Restart=on-failure") for line in lines)
    assert any(line.startswith("ExecStart=") and len(line) > len("ExecStart=") for line in lines)


def test_frontend_unit_runs_preview_after_backend_without_requiring_it():
    assert "flowdeck-backend.service" in _directive_values(FRONTEND_UNIT, "After")
    assert "flowdeck-backend.service" in _directive_values(FRONTEND_UNIT, "Wants")
    # Requires= would stop the frontend whenever the backend crashes.
    assert "flowdeck-backend.service" not in _directive_values(FRONTEND_UNIT, "Requires")
    assert "network-online.target" in _directive_values(FRONTEND_UNIT, "After")
    exec_start = next(l for l in _unit_lines(FRONTEND_UNIT) if l.startswith("ExecStart="))
    assert exec_start.endswith("npm run preview -- --host")
    assert any(l.endswith("/frontend") for l in _unit_lines(FRONTEND_UNIT) if l.startswith("WorkingDirectory="))


def _git_status():
    git = shutil.which("git")
    if git is None:
        return None
    result = subprocess.run(
        [git, "-C", str(REPO_ROOT), "status", "--porcelain", "--ignored"],
        capture_output=True,
        text=True,
    )
    return result.stdout if result.returncode == 0 else None


def _run_dry(tmp_path, *extra):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")

    # Fake systemctl/sudo/curl that leave a mark if called: a dry run must not
    # touch systemd or switch users, and this also stands in for "no systemd".
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "called"
    for name in ("systemctl", "sudo", "curl"):
        fake = fake_bin / name
        fake.write_text(f'#!/bin/sh\necho "{name} $*" >> "{marker}"\nexit 1\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env.pop("SUDO_USER", None)

    before = _git_status()
    result = subprocess.run(
        [bash, str(DEPLOY), "--dry-run", "--user", "someuser", *extra],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    after = _git_status()

    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists(), marker.read_text()
    assert before == after, "dry run changed files in the repo"
    return result.stdout


def test_dry_run_prints_filled_units_and_steps_in_order(tmp_path):
    out = _run_dry(tmp_path)

    assert str(REPO_ROOT) in out
    assert "User=someuser" in out
    assert "User=george" not in out
    if not str(REPO_ROOT).startswith("/home/george"):
        assert "/home/george" not in out

    steps = ["git pull --ff-only", "uv sync", "npm run build", "systemctl enable", "systemctl restart"]
    positions = [out.find(step) for step in steps]
    assert all(p >= 0 for p in positions), dict(zip(steps, positions))
    assert positions == sorted(positions), dict(zip(steps, positions))
    assert "pull --ff-only" in out
    assert out.find("pull --ff-only") < out.find("uv sync")
    assert "npm ci" in out

    assert "flowdeck-backend flowdeck-frontend" in out
    assert f"WorkingDirectory={REPO_ROOT}/backend" in out
    assert f"WorkingDirectory={REPO_ROOT}/frontend" in out


def test_dry_run_no_pull_skips_git_pull(tmp_path):
    out = _run_dry(tmp_path, "--no-pull")

    assert "pull --ff-only" not in out
    assert "git pull" not in out
    assert "uv sync" in out
    assert "npm run build" in out
    assert "systemctl restart" in out


def test_deploy_script_refuses_without_root_when_not_dry_run():
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    if os.geteuid() == 0:
        pytest.skip("running as root")
    result = subprocess.run(
        [bash, str(DEPLOY), "--user", "someuser", "--no-pull"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "sudo" in result.stderr
