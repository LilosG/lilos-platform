"""Behavior of the VPS deploy scripts against a real git repository and a fake Docker."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "scripts/vps/deploy.sh"
WRAPPER = ROOT / "scripts/vps/deploy-wrapper.sh"
SERVICES = ("lilos-api", "lilos-hermes", "lilos-worker", "lilos-scheduler")

# Records every call. FAKE_FAIL_BUILD / FAKE_FAIL_MIGRATE name a release whose step
# fails; FAKE_BAD_RELEASE never becomes healthy; FAKE_RESTARTING_RELEASE crash-loops.
FAKE_DOCKER = r"""#!/usr/bin/env bash
state=$FAKE_STATE
echo "${LILOS_RELEASE:-none} $*" >>"$state/calls"
pwd -P >>"$state/directories"
if [[ $1 == compose ]]; then
    shift
    [[ $1 == -f ]] && shift 2
    case "$*" in
        "config --quiet") ;;
        build)
            [[ ${FAKE_FAIL_BUILD:-} == "$LILOS_RELEASE" ]] && exit 1
            echo "$LILOS_RELEASE" >>"$state/images" ;;
        "--profile ops run --rm -T lilos-migrate")
            [[ ${FAKE_FAIL_MIGRATE:-} == "$LILOS_RELEASE" ]] && exit 1 ;;
        "up --detach --no-build --remove-orphans") echo "$LILOS_RELEASE" >"$state/running" ;;
        "ps --all --quiet "*) [[ -f $state/running ]] && echo "$(cat "$state/running")-${*: -1}" ;;
        stop) rm -f "$state/running" ;;
        *) ;;
    esac
    exit 0
fi
case "$1 $2" in
    "inspect --format")
        release=${*: -1}; release=${release%%-*}
        health=healthy; restarts=0
        [[ ${FAKE_BAD_RELEASE:-} == "$release" ]] && health=unhealthy
        if [[ ${FAKE_RESTARTING_RELEASE:-} == "$release" ]]; then restarts=1; fi
        echo "running $health $restarts started" ;;
    "image inspect") grep -qx "${3#*:}" "$state/images" ;;
    "image ls") cat "$state/images" 2>/dev/null ;;
    "image rm") echo "$3" >>"$state/removed" ;;
esac
"""

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Host:
    # Where deploy.sh is started from; None keeps the test runner's directory.
    start_directory: Path | None = None

    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch=main")
        script = self.origin / "scripts/vps/deploy.sh"
        script.parent.mkdir(parents=True)
        shutil.copy(DEPLOY, script)
        self.main = [self.commit(f"release {number}") for number in range(1, 6)]
        git(self.origin, "checkout", "--quiet", "-b", "feature")
        self.unmerged = self.commit("not merged")
        git(self.origin, "checkout", "--quiet", "main")

        self.root = tmp_path / "opt"
        for name in ("env", "state"):
            (self.root / name).mkdir(parents=True)
        for name in ("api", "worker", "scheduler", "hermes"):
            (self.root / "env" / f"{name}.env").write_text('A="b"\n')
        git(tmp_path, "clone", "--quiet", str(self.origin), str(self.root / "app"))

        self.fake = tmp_path / "fake"
        self.fake.mkdir()
        binaries = tmp_path / "bin"
        binaries.mkdir()
        (binaries / "docker").write_text(FAKE_DOCKER)
        # flock is Linux-only; locking itself is not what these tests exercise.
        if shutil.which("flock") is None:
            (binaries / "flock").write_text("#!/bin/sh\nexit 0\n")
        for path in binaries.iterdir():
            path.chmod(0o755)
        self.env = {
            "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "LILOS_ROOT": str(self.root),
            "FAKE_STATE": str(self.fake),
            "STABLE_SECONDS": "0",
            "POLL_SECONDS": "0",
            "HEALTH_TIMEOUT_SECONDS": "1",
        }

    def commit(self, message: str) -> str:
        (self.origin / "version").write_text(message)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", message)
        return git(self.origin, "rev-parse", "HEAD")

    def deploy(self, sha: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(DEPLOY), sha],
            cwd=self.start_directory,
            env=self.env | env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def ssh(self, command: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(WRAPPER)],
            env=self.env | {"SSH_ORIGINAL_COMMAND": command} | env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def read(self, path: Path) -> str:
        return path.read_text() if path.exists() else ""

    @property
    def running(self) -> str:
        return self.read(self.fake / "running").strip()

    @property
    def current(self) -> str:
        return self.read(self.root / "state/current").strip()

    @property
    def calls(self) -> str:
        return self.read(self.fake / "calls")


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


@pytest.mark.parametrize("value", ["main", "abc123", "A" * 40, "a" * 39, "a" * 40 + ";id"])
def test_anything_but_a_full_sha_is_refused(host: Host, value: str) -> None:
    assert host.deploy(value).returncode != 0
    assert host.calls == ""


def test_successful_deploy_builds_migrates_then_records_the_release(host: Host) -> None:
    result = host.deploy(host.main[0])

    assert result.returncode == 0, result.stdout
    assert host.running == host.current == host.main[0]
    calls = host.calls
    assert calls.index(" build") < calls.index("run --rm -T lilos-migrate") < calls.index(" up ")
    assert f"{host.main[0]} deployed" in host.read(host.root / "state/history")


def test_unmerged_commit_needs_the_manual_override(host: Host) -> None:
    refused = host.deploy(host.unmerged)
    assert refused.returncode != 0 and "not on origin/main" in refused.stdout
    assert host.running == ""

    assert host.deploy(host.unmerged, ALLOW_UNMERGED="1").returncode == 0
    assert host.running == host.unmerged


def test_docker_runs_from_the_app_directory_wherever_deploy_is_started(
    host: Host, tmp_path: Path
) -> None:
    """Compose stats its working directory, which the caller's may not allow."""
    elsewhere = tmp_path / "caller-home"
    elsewhere.mkdir()
    host.start_directory = elsewhere
    assert host.deploy(host.main[0]).returncode == 0
    # A rollback after an unstable release also runs Compose.
    unstable = host.deploy(host.main[1], FAKE_BAD_RELEASE=host.main[1])
    assert unstable.returncode != 0

    directories = set(host.read(host.fake / "directories").split())
    assert directories == {str((host.root / "app").resolve())}


@pytest.mark.parametrize("failure", ["FAKE_FAIL_BUILD", "FAKE_FAIL_MIGRATE"])
def test_failed_build_or_migration_leaves_the_running_stack_untouched(
    host: Host, failure: str
) -> None:
    assert host.deploy(host.main[0]).returncode == 0
    (host.fake / "calls").write_text("")

    result = host.deploy(host.main[1], **{failure: host.main[1]})

    assert result.returncode != 0
    assert "running stack was not changed" in result.stdout
    assert " up " not in host.calls and " stop" not in host.calls
    assert host.running == host.current == host.main[0]
    assert git(host.root / "app", "rev-parse", "HEAD") == host.main[0]


@pytest.mark.parametrize("failure", ["FAKE_BAD_RELEASE", "FAKE_RESTARTING_RELEASE"])
def test_unstable_release_restores_the_previous_one_without_rebuilding(
    host: Host, failure: str
) -> None:
    assert host.deploy(host.main[0]).returncode == 0
    (host.fake / "calls").write_text("")

    result = host.deploy(host.main[1], **{failure: host.main[1]})

    assert result.returncode != 0
    assert "is running again" in result.stdout, result.stdout
    assert host.running == host.current == host.main[0]
    assert f"{host.main[0]} compose" in host.calls
    assert (
        f"{host.main[0]} compose -f {host.root}/app/infrastructure/vps/compose.yaml build"
        not in (host.calls)
    )
    assert git(host.root / "app", "rev-parse", "HEAD") == host.main[0]


def test_a_release_that_comes_up_late_still_gets_its_full_stability_watch(host: Host) -> None:
    result = host.deploy(host.main[0], HEALTH_TIMEOUT_SECONDS="0", STABLE_SECONDS="2")

    assert result.returncode == 0, result.stdout
    assert host.running == host.current == host.main[0]


def test_failed_first_deploy_stops_the_new_containers(host: Host) -> None:
    result = host.deploy(host.main[0], FAKE_BAD_RELEASE=host.main[0])

    assert result.returncode != 0 and "no previous release" in result.stdout
    assert host.running == "" and host.current == ""


def test_late_ci_run_for_an_older_commit_does_not_downgrade(host: Host) -> None:
    assert host.deploy(host.main[2]).returncode == 0

    result = host.deploy(host.main[1])

    assert result.returncode == 0 and "skipping" in result.stdout
    assert host.running == host.current == host.main[2]


def test_manual_rollback_uses_retained_images_without_build_or_migration(host: Host) -> None:
    assert host.deploy(host.main[0]).returncode == 0
    assert host.deploy(host.main[1]).returncode == 0
    (host.fake / "calls").write_text("")

    assert host.deploy(host.main[0], ROLLBACK="1").returncode == 0

    assert host.running == host.current == host.main[0]
    assert " build\n" not in host.calls and "lilos-migrate" not in host.calls


def test_only_the_last_three_releases_keep_their_images(host: Host) -> None:
    for sha in host.main:
        assert host.deploy(sha).returncode == 0

    removed = set(host.read(host.fake / "removed").split())
    for sha in host.main[:2]:
        assert {f"lilos-backend:{sha}", f"lilos-hermes:{sha}"} <= removed
    assert not any(sha in item for sha in host.main[2:] for item in removed)


@pytest.mark.parametrize("command", ["", "ls", "a" * 40 + " && id", "$(id)"])
def test_ssh_entry_point_accepts_only_a_sha(host: Host, command: str) -> None:
    result = host.ssh(command)
    assert result.returncode == 64 and "deploy refused" in result.stderr
    assert host.calls == ""


def test_ssh_entry_point_never_runs_unmerged_code(host: Host) -> None:
    result = host.ssh(host.unmerged, ALLOW_UNMERGED="1", ROLLBACK="1")

    assert result.returncode == 64 and "not on origin/main" in result.stderr
    assert host.calls == ""


def test_ssh_entry_point_runs_the_script_from_the_requested_commit(host: Host) -> None:
    result = host.ssh(host.main[-1])

    assert result.returncode == 0, result.stdout + result.stderr
    assert host.running == host.main[-1]
