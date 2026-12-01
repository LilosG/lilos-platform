"""Fail-closed repository acceptance-package and production-release gate."""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = (
    "docs/PHASE-17-ACCEPTANCE.md",
    "docs/PHASE-18-ACCEPTANCE.md",
    "docs/PHASE-19-ACCEPTANCE.md",
    "docs/SECTION-27-ACCEPTANCE.md",
    "docs/PRODUCTION-DEPLOYMENT.md",
    "docs/BACKUP-RESTORE.md",
    "docs/DISASTER-RECOVERY.md",
)
RELEASE_IDENTITY_SCRIPTS = (
    "scripts/start_api.sh",
    "scripts/start_worker.sh",
    "scripts/start_scheduler.sh",
    "scripts/start_hermes.sh",
    "scripts/predeploy.sh",
)
RELEASE_IDENTITY_REQUIREMENT = re.compile(r'^:\s+"\$\{LILOS_RELEASE:\?[^}]*\}"\s*$', re.MULTILINE)
# Any assignment would let a script replace the release it was deployed with.
RELEASE_IDENTITY_ASSIGNMENT = re.compile(r"^[^#\n]*\bLILOS_RELEASE=", re.MULTILINE)
COMPOSE_PATH = "infrastructure/vps/compose.yaml"
DEPLOY_WORKFLOW_PATH = ".github/workflows/deploy.yml"
PRODUCTION_SERVICES = (
    "lilos-hermes",
    "lilos-api",
    "lilos-worker",
    "lilos-scheduler",
)
# Each condition must hold on its own: a CI run that failed, ran for a pull request,
# ran on another branch, or came from a fork must never reach production.
DEPLOY_CONDITIONS = (
    "github.event.workflow_run.conclusion == 'success'",
    "github.event.workflow_run.event == 'push'",
    "github.event.workflow_run.head_branch == 'main'",
    "github.event.workflow_run.head_repository.full_name == github.repository",
)


def missing_release_documents(root: Path = ROOT) -> list[str]:
    return [item for item in REQUIRED if not (root / item).is_file()]


def has_fail_closed_release_identity(content: str) -> bool:
    """Return true when a start script requires LILOS_RELEASE and never assigns it."""
    return (
        RELEASE_IDENTITY_REQUIREMENT.search(content) is not None
        and RELEASE_IDENTITY_ASSIGNMENT.search(content) is None
    )


def release_identity_violations(root: Path = ROOT) -> list[str]:
    violations: list[str] = []
    for relative_path in RELEASE_IDENTITY_SCRIPTS:
        path = root / relative_path
        if not path.is_file():
            violations.append(f"{relative_path}: missing")
            continue
        content = path.read_text(encoding="utf-8")
        if not has_fail_closed_release_identity(content):
            violations.append(f"{relative_path}: LILOS_RELEASE must be required and never assigned")
    return violations


def _load_yaml(path: Path) -> dict[Any, Any] | None:
    if not path.is_file():
        return None
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document if isinstance(document, dict) else None


def compose_violations(root: Path = ROOT) -> list[str]:
    document = _load_yaml(root / COMPOSE_PATH)
    if document is None:
        return [f"{COMPOSE_PATH}: missing or invalid"]
    services = document.get("services")
    if not isinstance(services, dict):
        return [f"{COMPOSE_PATH}: services missing"]
    return [
        f"{COMPOSE_PATH}: missing {name}" for name in PRODUCTION_SERVICES if name not in services
    ]


def deploy_workflow_violations(root: Path = ROOT) -> list[str]:
    document = _load_yaml(root / DEPLOY_WORKFLOW_PATH)
    if document is None:
        return [f"{DEPLOY_WORKFLOW_PATH}: missing or invalid"]
    violations: list[str] = []
    # YAML 1.1 reads the bare key ``on`` as the boolean true.
    triggers = document.get("on", document.get(True))
    expected = {"workflow_run": {"workflows": ["CI"], "types": ["completed"], "branches": ["main"]}}
    if triggers != expected:
        violations.append(
            f"{DEPLOY_WORKFLOW_PATH}: must be triggered only by completed CI runs on main"
        )
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return [*violations, f"{DEPLOY_WORKFLOW_PATH}: jobs missing"]
    required = " && ".join(DEPLOY_CONDITIONS)
    for name, job in jobs.items():
        condition = " ".join(str(job.get("if", "")).split())
        # Compared whole, so no added ``||`` branch can widen what reaches production.
        if condition != required:
            violations.append(
                f"{DEPLOY_WORKFLOW_PATH}: job {name} must run only after CI succeeds "
                "for a push to main"
            )
    return violations


def main() -> int:
    violations = [
        *missing_release_documents(),
        *release_identity_violations(),
        *compose_violations(),
        *deploy_workflow_violations(),
    ]
    if violations:
        print("release gate blocked: " + ", ".join(violations))
        return 1
    print(
        "release acceptance package is structurally complete; production services "
        "require the deployed release identity and deploy only after CI succeeds on main"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
