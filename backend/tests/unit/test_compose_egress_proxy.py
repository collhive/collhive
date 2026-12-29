"""The `egress-proxy` compose service's shape: hardened, on the `egress` network only,
no published port, and a bounded container log."""

from __future__ import annotations

from pathlib import Path

import yaml

_COMPOSE = Path(__file__).resolve().parents[3] / "docker-compose.prod.yml"


def _compose() -> dict:
    return yaml.safe_load(_COMPOSE.read_text())


def test_the_egress_proxy_service_is_hardened_and_isolated():
    service = _compose()["services"]["egress-proxy"]
    assert service["profiles"] == ["environments"]
    assert service["environment"]["PROCESS_ROLE"] == "egress-proxy"
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["networks"] == ["egress"]
    assert "ports" not in service
    assert service["labels"] == {"collhive.egress_proxy": "true"}
    assert service["container_name"] == "collhive-egress-proxy"
    assert not any("docker.sock" in volume for volume in service.get("volumes", []))


def test_the_egress_proxy_container_log_is_bounded():
    """A json-file log with a size cap and a file count."""
    logging = _compose()["services"]["egress-proxy"]["logging"]
    assert logging == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}


def test_the_egress_network_is_not_internal_and_no_other_service_joins_it():
    compose = _compose()
    assert compose["networks"]["egress"].get("internal") is not True
    members = [
        name
        for name, service in compose["services"].items()
        if "egress" in (service.get("networks") or [])
    ]
    assert members == ["egress-proxy"]


def test_the_egress_rules_volume_is_written_by_the_runner_and_read_only_on_the_proxy():
    """The shared rules file lives on a named volume at the
    fixed path (backend/constants.py EGRESS_RULES_FILE's directory)."""
    from pathlib import PurePosixPath

    from backend.constants import EGRESS_RULES_FILE

    compose = _compose()
    directory = str(PurePosixPath(EGRESS_RULES_FILE).parent)
    assert "egress_rules" in compose["volumes"]
    users = {
        name: [v for v in service.get("volumes", []) if v.startswith("egress_rules:")]
        for name, service in compose["services"].items()
    }
    assert {name: mounts for name, mounts in users.items() if mounts} == {
        "sandbox-runner": [f"egress_rules:{directory}"],
        "egress-proxy": [f"egress_rules:{directory}:ro"],
    }


def test_the_image_creates_the_rules_directory_owned_by_the_runner_user():
    """A fresh named volume is seeded with the image's directory AND owner."""
    from pathlib import PurePosixPath

    from backend.constants import EGRESS_RULES_FILE

    dockerfile = (_COMPOSE.parent / "backend" / "Dockerfile").read_text()
    directory = str(PurePosixPath(EGRESS_RULES_FILE).parent)
    assert f"mkdir -p {directory} && chown collhive:collhive {directory}" in dockerfile


def test_the_refusal_report_volume_is_written_by_the_proxy_and_read_only_on_the_runner():
    """The proxy's report of refused hosts lives on its own named volume at the fixed
    path (backend/constants.py EGRESS_REPORTS_FILE's directory): read-write on the proxy,
    read-only on the runner, on no other service."""
    from pathlib import PurePosixPath

    from backend.constants import EGRESS_REPORTS_FILE

    compose = _compose()
    directory = str(PurePosixPath(EGRESS_REPORTS_FILE).parent)
    assert "egress_reports" in compose["volumes"]
    users = {
        name: [v for v in service.get("volumes", []) if v.startswith("egress_reports:")]
        for name, service in compose["services"].items()
    }
    assert {name: mounts for name, mounts in users.items() if mounts} == {
        "sandbox-runner": [f"egress_reports:{directory}:ro"],
        "egress-proxy": [f"egress_reports:{directory}"],
    }


def test_the_image_creates_the_report_directory_owned_by_the_proxy_user():
    from pathlib import PurePosixPath

    from backend.constants import EGRESS_REPORTS_FILE

    dockerfile = (_COMPOSE.parent / "backend" / "Dockerfile").read_text()
    directory = str(PurePosixPath(EGRESS_REPORTS_FILE).parent)
    assert f"mkdir -p {directory} && chown collhive:collhive {directory}" in dockerfile
