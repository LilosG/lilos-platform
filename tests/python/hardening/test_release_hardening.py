from pathlib import Path

import pytest

from apps.api.app.observability.telemetry import MetricPoint, redact
from scripts.release_gate import (
    compose_violations,
    deploy_workflow_violations,
    has_fail_closed_release_identity,
    missing_release_documents,
    release_identity_violations,
)


def test_release_gate_reports_missing_documents(tmp_path: Path) -> None:
    assert "docs/PHASE-17-ACCEPTANCE.md" in missing_release_documents(tmp_path)


def test_release_identity_accepts_the_required_release_expansion() -> None:
    assert has_fail_closed_release_identity(': "${LILOS_RELEASE:?LILOS_RELEASE is required}"')


@pytest.mark.parametrize(
    "content",
    [
        'export LILOS_RELEASE="${LILOS_RELEASE:-unknown}"',
        ': "${LILOS_RELEASE:-unknown}"',
        ': "${LILOS_RELEASE:?required}"\nexport LILOS_RELEASE=unknown',
        '# : "${LILOS_RELEASE:?required}"',
        "exec python -m apps.worker",
    ],
)
def test_release_identity_rejects_missing_or_replaced_release_values(content: str) -> None:
    assert not has_fail_closed_release_identity(content)


def test_repository_meets_the_deployment_contract() -> None:
    assert release_identity_violations() == []
    assert compose_violations() == []
    assert deploy_workflow_violations() == []


def test_release_gate_rejects_a_stack_missing_a_service(tmp_path: Path) -> None:
    path = tmp_path / "infrastructure/vps/compose.yaml"
    path.parent.mkdir(parents=True)
    source = Path("infrastructure/vps/compose.yaml").read_text(encoding="utf-8")
    path.write_text(source.replace("  lilos-scheduler:\n", "  other:\n"), encoding="utf-8")

    assert compose_violations(tmp_path) == [
        "infrastructure/vps/compose.yaml: missing lilos-scheduler"
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("github.event.workflow_run.conclusion == 'success' &&", ""),
        ("github.event.workflow_run.event == 'push' &&", ""),
        (
            "github.event.workflow_run.head_repository.full_name == github.repository",
            "github.event.workflow_run.head_repository.full_name == github.repository || always()",
        ),
        ("    branches: [main]\n", ""),
        ("on:\n", "on:\n  workflow_dispatch:\n"),
    ],
)
def test_release_gate_rejects_a_weaker_deploy_trigger(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / ".github/workflows/deploy.yml"
    path.parent.mkdir(parents=True)
    source = Path(".github/workflows/deploy.yml").read_text(encoding="utf-8")
    assert old in source
    path.write_text(source.replace(old, new), encoding="utf-8")

    assert deploy_workflow_violations(tmp_path) != []


@pytest.mark.parametrize(
    "payload",
    [
        {"access_token": "forbidden"},
        {"nested": {"password": "forbidden"}},
        {"authorization": "Bearer forbidden"},
        {"lead_message": "private"},
    ],
)
def test_sensitive_failure_payloads_are_redacted(payload: dict[str, object]) -> None:
    assert "forbidden" not in str(redact(payload)) and "private" not in str(redact(payload))


def test_tenant_identifier_cannot_become_metric_cardinality() -> None:
    with pytest.raises(ValueError):
        MetricPoint.create("jobs.running", 1, {"organization_id": "tenant-a"})
