"""Read current native enrollment as the service identity before activating the controller."""

import io
import json
import os
import re
import sys
from contextlib import redirect_stdout
from datetime import datetime
from importlib import metadata
from pathlib import Path
from typing import Any

WORKER_DATA = Path("/var/lib/opentour-worker")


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


def prepare_public_eve(directory: Path, config: Any, policy: dict[str, Any]) -> Any:
    """Compose the signed public setup on the worker, before granting cycle activation."""
    from opentour_cell.pilot import eve_scan
    from opentour_cell.pilot import learning_mandate as lm
    from opentour_cell.pilot import learning_runs as lr
    from opentour_cell.pilot.live_authority import enroll_public_eve_source
    from opentour_cell.pilot.training import PUBLIC_EVE_ENGAGEMENT

    actor = config.reviewer
    grant = eve_scan.read_discovery_scope(
        directory, config.organization, config.team, config.channel
    )
    if (
        grant["engagement_id"] != PUBLIC_EVE_ENGAGEMENT
        or grant["mandate_id"] != lm.PUBLIC_EVE_MANDATE
        or grant["workflow"] != policy["workflow"]
        or grant["workflow"] != config.live_workflow_ref
        or grant["reviewer"] != actor
        or policy["owner_id"] != actor
        or policy["reviewer"] != actor
    ):
        raise ValueError("public_eve_setup_scope_changed")

    # These normal native entries authenticate the current signed mandate and local owner.
    tenant, workflow = grant["tenant"], grant["workflow"]
    selection = directory / lr.PUBLIC_EVE_SELECTION
    with redirect_stdout(io.StringIO()):
        if lm.main(
            [
                "enroll-public-eve",
                "--directory",
                str(directory),
                "--organization",
                tenant,
                "--engagement",
                PUBLIC_EVE_ENGAGEMENT,
                "--owner",
                actor,
            ]
        ):
            raise ValueError("public_eve_mandate_unavailable")
        if not os.path.lexists(selection):
            expiry = min(
                policy["expires_at"], int(datetime.fromisoformat(grant["not_after"]).timestamp())
            )
            if lr.main(
                [
                    "authorize",
                    "--selection",
                    str(selection),
                    "--tenant",
                    tenant,
                    "--owner",
                    actor,
                    "--actor",
                    actor,
                    "--role",
                    "owner",
                    "--channel",
                    "slack",
                    "--client",
                    config.app,
                    "--workflow",
                    workflow,
                    "--mandate",
                    lm.PUBLIC_EVE_MANDATE,
                    "--grant-ref",
                    "public-eve-slack-owner",
                    "--expires-at",
                    str(expiry),
                    "--permission",
                    "read",
                    "--permission",
                    "start",
                    "--permission",
                    "cancel",
                ]
            ):
                raise ValueError("public_eve_slack_selection_unavailable")

    if lr.LearningSelection.read(selection).client != config.app:
        raise ValueError("public_eve_slack_selection_unavailable")
    scan = eve_scan.EveScanService(directory, tenant, config.team, config.channel)
    # Release the existing reader guard before the independent source enrollment takes a writer.
    with scan.current(actor, write=False) as current:
        if current["workflow"] != workflow or not current["can_control"]:
            raise ValueError("public_eve_setup_scope_changed")
    enroll_public_eve_source(directory, tenant, workflow)
    return scan


def check() -> None:
    release = Path(__file__).resolve().parents[2]
    runtime(release)
    args = sys.argv[1:]
    if args == ["--runtime"]:
        return
    sys.path.insert(0, str(release / "opentour-slack.pyz"))
    directory = WORKER_DATA
    if args[:1] == ["--pin-customer"]:
        if len(sys.argv) != 4 or os.getuid() == 0:
            raise ValueError("worker_enrolment_required")
        print(json.dumps(pin_customer(directory, sys.argv[2], sys.argv[3]), sort_keys=True))
        return
    preparing = args == ["--prepare-public-eve"]
    if (args and not preparing) or (preparing and os.getuid() == 0):
        raise ValueError("worker_enrolment_required")

    from opentour_cell.pilot import autonomous_cycle, eve_scan, signed_records
    from opentour_cell.pilot import learning_mandate as lm
    from opentour_cell.pilot.intake_mcp import IntakePrincipal
    from opentour_cell.pilot.live_authority import PrivateLiveAuthority
    from opentour_cell.pilot.repair_workflow import _private_json
    from opentour_cell.pilot.slack_adapter import Settings
    from opentour_cell.pilot.training import PUBLIC_EVE_ENGAGEMENT
    from slack_sdk.version import __version__

    if __version__ != "3.47.0":
        raise ValueError("unsupported_slack_sdk")
    if signed_records.APPROVED_ROOT_PIN_SHA256 is None:
        raise ValueError("unapproved_root")
    pin, _ = signed_records._load_root_pin()
    public_site = pin.registry_id == lm.PUBLIC_EVE_REGISTRY
    if preparing and not public_site:
        return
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
    if not os.path.lexists(directory / eve_scan.DISCOVERY_FILE):
        raise ValueError("scan_enrollment_missing")
    if preparing:
        policy, _ = lm._public_eve_policy(directory, config.organization, PUBLIC_EVE_ENGAGEMENT)
        scan = prepare_public_eve(directory, config, policy)
    else:
        scan = eve_scan.EveScanService(
            directory, config.organization, config.team, config.channel, existing_only=public_site
        )
        if not public_site:
            scan.status(actor)
    principal = IntakePrincipal(config.organization, actor, "slack")
    with scan.current(actor, write=False) as grant:
        workflow = grant["workflow"]
        if not grant["can_control"] or grant["reviewer"] != actor:
            raise ValueError("scan_not_authorized")
        if public_site and not preparing:
            with scan.read_db() as db:
                scan.existing_row(db, grant["binding"])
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
    if preparing:
        scan.status(actor)  # Create the EVE route fence only during checked startup.


if __name__ == "__main__":
    try:
        check()
    except Exception:
        sys.exit(1)
