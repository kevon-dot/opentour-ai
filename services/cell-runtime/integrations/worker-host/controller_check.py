"""Read current native enrollment as the service identity before activating the controller."""

from __future__ import annotations

import json
import os
import re
import sys
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from opentour_cell.pilot.slack_adapter import Settings

WORKER_DATA = Path("/var/lib/opentour-worker")
PUBLIC_TRAINING_REGISTRY = "public-eve-rehearsal-training-issuers"


def runtime(release: Path) -> None:
    """Check the service's actual virtual environment against the verified release lock."""
    host = release.parent.parent
    env = (host / "pilot-venv").resolve()
    if (
        sys.version_info[:3] != (3, 12, 16)
        or Path(sys.prefix).resolve() != env
        or Path(sys.base_prefix).resolve() != (host / "python").resolve()
    ):
        raise ValueError("foreign_controller_interpreter")
    lock = (release / "integrations/slack/requirements.txt").read_text()
    for name, version in re.findall(r"^([a-zA-Z0-9-]+)==([.a-zA-Z0-9]+)", lock, re.MULTILINE):
        dist = metadata.distribution(name)
        if dist.version != version or not Path(str(dist.locate_file(""))).resolve().is_relative_to(
            env
        ):
            raise ValueError("controller_dependency_mismatch")
    # These native imports also reject broken extensions with otherwise correct version metadata.
    from cryptography.hazmat.primitives.asymmetric import ec
    from pydantic_core import SchemaValidator
    from slack_sdk import WebClient

    SchemaValidator({"type": "none"}).validate_python(None)
    if ec.SECP256R1().key_size != 256 or not callable(WebClient):
        raise ValueError("controller_dependencies_unavailable")


def pin_customer(directory: Path, engagement: str, fingerprint: str) -> dict[str, object]:
    """Match the owner's out-of-band confirmation before the verifier can write an anchor."""
    from opentour_cell.pilot import signed_records
    from opentour_cell.pilot.repair_bundle import _read
    from opentour_journal.models import strict_json

    if (
        not engagement.strip()
        or len(engagement) > 256
        or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    ):
        raise ValueError("invalid_customer_confirmation")
    enrolment = _read(directory / "pilot-customer-enrolment.json", signed_records.MAX_CONFIG_BYTES)
    envelope = strict_json(enrolment)
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    key = payload.get("customer_key") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("engagement_id") != engagement
        or not isinstance(key, dict)
        or key.get("public_key_sha256") != fingerprint
    ):
        raise ValueError("customer_confirmation_mismatch")
    registry = _read(directory / "pilot-issuer-registry.json", signed_records.MAX_CONFIG_BYTES)
    # Pin the same immutable bytes that passed the confirmation check. The verifier authenticates
    # both signatures, the declared public-key digest, consent scope and current registry.
    anchor = signed_records.PilotVerifier(registry).pin_customer_anchor(enrolment)
    return {
        "anchor_revision": anchor.anchor_revision,
        "public_key_sha256": anchor.public_key_sha256,
    }


def check_delivery(registry_id: str, config: Settings) -> None:
    if registry_id == PUBLIC_TRAINING_REGISTRY and (
        config.explicit_recipient
        or config.approval_requests
        or config.zapier
        or config.zapier_destination_sha256
        or os.getenv("OPENTOUR_ZAPIER_HOOK_URL")
    ):
        raise ValueError("training_only_delivery_configured")


def check() -> None:
    release = Path(__file__).resolve().parents[2]
    runtime(release)
    if sys.argv[1:] == ["--runtime"]:
        return
    sys.path.insert(0, str(release / "opentour-slack.pyz"))
    directory = WORKER_DATA
    if sys.argv[1:2] == ["--pin-customer"]:
        if len(sys.argv) != 4 or os.getuid() == 0:
            raise ValueError("worker_enrolment_required")
        print(json.dumps(pin_customer(directory, sys.argv[2], sys.argv[3]), sort_keys=True))
        return
    from opentour_cell.pilot import autonomous_cycle, eve_scan, signed_records
    from opentour_cell.pilot.intake_mcp import IntakePrincipal
    from opentour_cell.pilot.live_authority import PrivateLiveAuthority
    from opentour_cell.pilot.repair_workflow import _private_json
    from opentour_cell.pilot.slack_adapter import Settings
    from slack_sdk.version import __version__

    if __version__ != "3.47.0":
        raise ValueError("unsupported_slack_sdk")
    config = Settings.load(directory / "slack.json")
    if (
        config.directory != directory
        or os.getenv("ORGANIZATION", config.organization) != config.organization
    ):
        raise ValueError("foreign_directory")
    actor = config.reviewer
    role = config.permission(actor, "review")
    if "inspect" not in role["roles"] or role["aggregate"] is not True:
        raise ValueError("reviewer_unavailable")
    if signed_records.APPROVED_ROOT_PIN_SHA256 is None:
        raise ValueError("unapproved_root")
    root_pin, _ = signed_records._load_root_pin()
    check_delivery(root_pin.registry_id, config)
    scan = eve_scan.open_eve_scan_service(
        directory, config.organization, config.team, config.channel
    )
    if scan is None:
        raise ValueError("scan_enrollment_missing")
    principal = IntakePrincipal(config.organization, actor, "slack")
    scan.status(actor)  # Persist the EVE route fence before the installed cycle can run.
    with scan.current(actor, write=False) as grant:
        workflow = grant["workflow"]
        if not grant["can_control"] or grant["reviewer"] != actor:
            raise ValueError("scan_not_authorized")
        with PrivateLiveAuthority(directory, config.organization, workflow).guard(
            principal, workflow
        ) as scope:
            config.permission(actor, "inspect", scope.dataset_ref)
            if not scope.can_inspect or scope.engagement_epoch != grant["engagement_id"]:
                raise ValueError("source_not_authorized")
    cycle = _private_json(directory / "cycle.json")
    _store, _ledger, cycle_scope, agreement, _connection = autonomous_cycle._context(
        directory, config.organization, cycle
    )
    if (
        cycle_scope["workflow"] != workflow
        or cycle["engagement"] != grant["engagement_id"]
        or cycle["mandate_id"] != grant["mandate_id"]
        or agreement["connection_revision"] != grant["connection_revision"]
    ):
        raise ValueError("cycle_not_bound")


if __name__ == "__main__":
    try:
        check()
    except Exception:
        sys.exit(1)
