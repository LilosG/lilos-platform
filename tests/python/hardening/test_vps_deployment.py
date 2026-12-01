"""The VPS runtime contract: Compose stack, nginx site, images and Hermes bootstrap."""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
VPS = ROOT / "infrastructure" / "vps"
BACKGROUND_AND_API = ("lilos-api", "lilos-worker", "lilos-scheduler")
RUNTIME_SERVICES = (*BACKGROUND_AND_API, "lilos-hermes")


def compose() -> dict[str, Any]:
    document = yaml.safe_load((VPS / "compose.yaml").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_stack_is_exactly_the_four_services_plus_the_migration_job() -> None:
    document = compose()
    assert document["name"] == "lilos"
    services = document["services"]
    assert set(services) == {*RUNTIME_SERVICES, "lilos-migrate"}
    assert services["lilos-migrate"]["profiles"] == ["ops"]
    assert services["lilos-migrate"]["command"] == ["sh", "/app/scripts/predeploy.sh"]
    assert services["lilos-migrate"]["env_file"] == "/opt/lilos/env/api.env"
    assert all("profiles" not in services[name] for name in RUNTIME_SERVICES)
    assert all(services[name]["networks"] == ["internal"] for name in services)


def test_only_the_api_publishes_a_port_and_only_on_loopback() -> None:
    services = compose()["services"]
    assert services["lilos-api"]["ports"] == ["127.0.0.1:10000:10000"]
    for name, service in services.items():
        assert "network_mode" not in service, name
        if name != "lilos-api":
            assert "ports" not in service, name


def test_uvicorn_trusts_forwarded_headers_from_the_network_gateway_only() -> None:
    document = compose()
    gateway = document["networks"]["internal"]["ipam"]["config"][0]["gateway"]
    assert document["services"]["lilos-api"]["environment"]["FORWARDED_ALLOW_IPS"] == gateway


def test_services_share_images_commands_and_release_identity() -> None:
    services = compose()["services"]
    backend = "lilos-backend:${LILOS_RELEASE:?LILOS_RELEASE is required}"
    for name, script in zip(
        BACKGROUND_AND_API, ("start_api", "start_worker", "start_scheduler"), strict=True
    ):
        assert services[name]["image"] == backend
        assert services[name]["command"] == ["sh", f"/app/scripts/{script}.sh"]
    assert services["lilos-migrate"]["image"] == backend
    assert services["lilos-hermes"]["image"].startswith("lilos-hermes:${LILOS_RELEASE")
    for name in RUNTIME_SERVICES:
        service = services[name]
        assert service["env_file"] == f"/opt/lilos/env/{name.removeprefix('lilos-')}.env"
        assert service["environment"]["LILOS_RELEASE"].startswith("${LILOS_RELEASE")
        assert service["environment"]["LILOS_INSTANCE_ID"] == f"{name}-vps"
    assert services["lilos-hermes"]["environment"]["HERMES_HOME"] == "/opt/data"
    assert services["lilos-hermes"]["volumes"] == ["hermes-data:/opt/data"]


def test_services_are_bounded_and_restart() -> None:
    services = compose()["services"]
    expected = {
        "lilos-api": ("30s", "768m"),
        "lilos-worker": ("300s", "1g"),
        "lilos-scheduler": ("60s", "384m"),
        "lilos-hermes": ("30s", "1g"),
    }
    for name, (grace, memory) in expected.items():
        service = services[name]
        assert service["stop_grace_period"] == grace
        assert service["mem_limit"] == memory
        assert service["restart"] == "unless-stopped"
        assert service["logging"] == {
            "driver": "json-file",
            "options": {"max-size": "20m", "max-file": "5"},
        }
    assert "/health/ready" in " ".join(services["lilos-api"]["healthcheck"]["test"])
    assert "http://127.0.0.1:8642/health" in services["lilos-hermes"]["healthcheck"]["test"]


def test_nginx_site_redirects_to_https_and_proxies_to_loopback() -> None:
    site = (VPS / "nginx" / "api.trylilosgrowth.com.conf").read_text(encoding="utf-8")
    for directive in (
        "return 301 https://$host$request_uri;",
        'add_header Strict-Transport-Security "max-age=31536000" always;',
        "proxy_pass http://127.0.0.1:10000;",
        "proxy_set_header Host $host;",
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
        "proxy_read_timeout 300s;",
        "client_max_body_size 25m;",
    ):
        assert directive in site
    assert "default_server" not in site


def test_backend_image_is_portable_nonroot_and_signal_aware() -> None:
    dockerfile = (ROOT / "infrastructure/docker/backend.Dockerfile").read_text(encoding="utf-8")
    assert "USER lilos" in dockerfile
    assert 'ENTRYPOINT ["/usr/bin/tini", "--"]' in dockerfile


def test_hermes_image_is_pinned_and_runs_the_governed_bootstrap() -> None:
    dockerfile = (ROOT / "infrastructure/docker/hermes.Dockerfile").read_text(encoding="utf-8")
    for fragment in (
        "nousresearch/hermes-agent:v2026.8.19@sha256:"
        "3811ed13da874fba2ac99b6d492db9a203d34cb6dccf90d886948c00d0ccec09",
        "infrastructure/hermes/plugins/lilos",
        "COPY --chmod=0755 scripts/start_hermes.sh /usr/local/bin/lilos-start-hermes",
        'ENTRYPOINT ["/usr/local/bin/lilos-start-hermes"]',
        "--no-supervise",
        "--external-supervisor",
    ):
        assert fragment in dockerfile


def test_hermes_bootstrap_repairs_config_before_stage2_and_pins_api_tools() -> None:
    source = (ROOT / "scripts/start_hermes.sh").read_text(encoding="utf-8")

    assert source.index('HERMES_CONFIG_FILE="${HERMES_HOME}/config.yaml"') < source.index(
        "/opt/hermes/docker/stage2-hook.sh"
    )
    assert "config set platform_toolsets.api_server" not in source
    assert 'platform_toolsets["api_server"] = ["lilos", "no_mcp"]' in source


def test_hermes_bootstrap_keeps_spend_and_toolset_guards() -> None:
    source = (ROOT / "scripts/start_hermes.sh").read_text(encoding="utf-8")
    for fragment in (
        "/opt/hermes/docker/main-wrapper.sh",
        "refusing a paid auxiliary route",
        "agent.disabled_toolsets",
        "sessions.auto_prune",
        "sessions.retention_days 30",
        "below the v12 support floor",
        "auxiliary.free_only true",
        'auxiliary.openrouter_model "$HERMES_AUXILIARY_MODEL"',
        "auxiliary.vision.provider openrouter",
        'auxiliary.vision.model "$HERMES_AUXILIARY_VISION_MODEL"',
        "auxiliary.compression.provider openrouter",
        'auxiliary.compression.model "$HERMES_AUXILIARY_MODEL"',
        "LILOS_TOOL_API_KEY",
        "Bootstrap complete; starting foreground gateway",
    ):
        assert fragment in source
