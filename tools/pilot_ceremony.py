"""Prepare or assemble the initial public EVE trust handoff on an offline operator workstation."""

from __future__ import annotations

import argparse
import base64
import json
import os
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from opentour_cell.pilot import signed_records as sr
from opentour_journal.crypto import canonical, der_to_raw, sha256, transcript
from opentour_journal.models import Id, JournalError, Timestamp, strict_json
from pydantic import TypeAdapter

ISSUERS = {
    "root": sr.OPERATOR_ROOT,
    "custodian": sr.OPERATOR_CUSTODIAN,
    "evaluator": sr.INDEPENDENT_EVALUATOR,
    "auditor": sr.BENCHMARK_AUDITOR,
}
KEY_ROLES = {
    f"{label}-{member}": role for label, role in ISSUERS.items() for member in ("primary", "backup")
}
KEY_ROLES["owner"] = sr.CUSTOMER_OWNER
PUBLIC_PROFILE = "managed-public-eve-training"
PUBLIC_ENGAGEMENT = "public-eve-rehearsal"
PUBLIC_REGISTRY = "public-eve-rehearsal-training-issuers"
PUBLIC_KEY_ROLES = {
    name: KEY_ROLES[name] for name in ("root-primary", "custodian-primary", "owner")
}
PUBLIC_MAX_VALIDITY = timedelta(days=7)
EVE_CONSENT = {sr.GRANT_PURPOSE, sr.ROUTING_POLICY_PURPOSE, sr.SPEND_MANDATE_PURPOSE}
ROOT_FILE = "pilot-registry-root.json"
REGISTRY_TRANSCRIPT = "issuer-registry.transcript.json"
ENROLMENT_TRANSCRIPT = "customer-enrolment.transcript.json"
WITNESSES = {
    "evaluator": sr.VERDICT_PURPOSE,
    "auditor": sr.BENCHMARK_AUDIT_PURPOSE,
}


class CeremonyError(ValueError):
    """A fixed public diagnostic for the ceremony operator."""


def blank_manifest(*, managed_public: bool = False) -> bytes:
    manifest: dict[str, object] = {
        "registry_id": None,
        "engagement_id": None,
        "issued_at": None,
        "not_after": None,
        "consent_purposes": [],
        "fingerprints": dict.fromkeys(KEY_ROLES),
    }
    if managed_public:
        manifest.update(
            profile=PUBLIC_PROFILE,
            registry_id=PUBLIC_REGISTRY,
            engagement_id=PUBLIC_ENGAGEMENT,
            consent_purposes=sorted(EVE_CONSENT),
            fingerprints=dict.fromkeys(PUBLIC_KEY_ROLES),
        )
    return canonical(manifest)


def read_file(path: Path, limit: int) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        entry = os.fstat(handle.fileno())
        if not stat.S_ISREG(entry.st_mode) or not 0 < entry.st_size <= limit:
            raise CeremonyError("invalid_ceremony_file")
        data = handle.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise CeremonyError("invalid_ceremony_file")
    return data


def materials(directory: Path) -> tuple[dict[str, bytes], dict[str, dict[str, Any]]]:
    request = strict_json(read_file(directory / "ceremony.json", sr.MAX_CONFIG_BYTES))
    required = {
        "engagement_id",
        "registry_id",
        "issued_at",
        "not_after",
        "consent_purposes",
        "fingerprints",
    }
    if not isinstance(request, dict):
        raise CeremonyError("invalid_ceremony_request")
    managed_public = "profile" in request
    if managed_public:
        required.add("profile")
        if request["profile"] != PUBLIC_PROFILE:
            raise CeremonyError("unknown_ceremony_profile")
    if set(request) != required:
        raise CeremonyError("invalid_ceremony_request")
    scope = request["engagement_id"], request["registry_id"]
    if managed_public and scope != (PUBLIC_ENGAGEMENT, PUBLIC_REGISTRY):
        raise CeremonyError("managed_public_scope_mismatch")
    if not managed_public and (scope[0] == PUBLIC_ENGAGEMENT or scope[1] == PUBLIC_REGISTRY):
        raise CeremonyError("managed_public_profile_required")
    key_roles = PUBLIC_KEY_ROLES if managed_public else KEY_ROLES
    max_validity = PUBLIC_MAX_VALIDITY if managed_public else sr.MAX_VALIDITY
    for field in ("engagement_id", "registry_id"):
        identifier = TypeAdapter(Id).validate_python(request[field])
        if (
            not identifier.strip()
            or identifier != identifier.strip()
            or not identifier.isprintable()
        ):
            raise CeremonyError("invalid_ceremony_identifier")
    since, until = (
        datetime.fromisoformat(TypeAdapter(Timestamp).validate_python(request[k]))
        for k in ("issued_at", "not_after")
    )
    now = datetime.now(UTC)
    if (
        not since < until
        or until - since > max_validity
        or not since - sr.ISSUED_AT_SKEW <= now < until
    ):
        raise CeremonyError("invalid_ceremony_window")
    consent = request["consent_purposes"]
    if (
        not isinstance(consent, list)
        or not consent
        or any(type(p) is not str or p not in EVE_CONSENT for p in consent)
        or len(set(consent)) != len(consent)
    ):
        raise CeremonyError("invalid_eve_consent_purposes")
    expected = request["fingerprints"]
    if not isinstance(expected, dict) or set(expected) != set(key_roles):
        raise CeremonyError(
            "all_three_confirmed_fingerprints_required"
            if managed_public
            else "all_nine_confirmed_fingerprints_required"
        )
    purposes = {
        sr.OPERATOR_ROOT: [sr.REGISTRY_PURPOSE],
        sr.OPERATOR_CUSTODIAN: sorted([sr.ENROLMENT_PURPOSE, *consent]),
        sr.INDEPENDENT_EVALUATOR: [sr.VERDICT_PURPOSE],
        sr.BENCHMARK_AUDITOR: [sr.BENCHMARK_AUDIT_PURPOSE],
    }
    keys: dict[str, dict[str, Any]] = {}
    seen = set()
    for name, role in key_roles.items():
        der = read_file(directory / f"{name}.der", 512)
        digest = sha256(der)
        if digest != expected[name] or digest in seen:
            raise CeremonyError("unconfirmed_or_reused_public_key")
        key = serialization.load_der_public_key(der)
        if (
            not isinstance(key, ec.EllipticCurvePublicKey)
            or not isinstance(key.curve, ec.SECP256R1)
            or key.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            != der
        ):
            raise CeremonyError("p256_public_spki_der_required")
        seen.add(digest)
        entry: dict[str, Any] = {
            "key_id": f"{name}-{digest}",
            "public_key_der": base64.b64encode(der).decode("ascii"),
            "public_key_sha256": digest,
        }
        if role != sr.CUSTOMER_OWNER:
            entry.update(role=role, registry_revision="1", purposes=purposes[role])
        keys[name] = entry
    common = {"profile_version": "1.0", "registry_id": request["registry_id"]}
    timing = {field: request[field] for field in ("issued_at", "not_after")}
    pin = {
        **common,
        "kind": "opentour.pilot.registry-root.v1",
        "minimum_registry_revision": "1",
        "root_keys": [keys[name] for name, role in key_roles.items() if role == sr.OPERATOR_ROOT],
    }
    registry = {
        **common,
        **timing,
        "revision": "1",
        "keys": [
            keys[name]
            for name, role in key_roles.items()
            if role not in {sr.OPERATOR_ROOT, sr.CUSTOMER_OWNER}
        ],
    }
    enrolment = {
        "profile_version": "1.0",
        **timing,
        "engagement_id": request["engagement_id"],
        "anchor_revision": "1",
        "customer_key": keys["owner"],
        "consent_purposes": sorted(consent),
    }
    files = {
        ROOT_FILE: canonical(pin),
        REGISTRY_TRANSCRIPT: transcript(sr.REGISTRY_PURPOSE, registry),
        ENROLMENT_TRANSCRIPT: transcript(sr.ENROLMENT_PURPOSE, enrolment),
    }
    # The two key-possession probes have no candidate, result, artifact, score or release.
    # Bind them to this ceremony's exact public registry and enrolment.
    if not managed_public:
        for label, purpose in WITNESSES.items():
            files[f"{label}-sentinel.transcript.json"] = transcript(
                purpose,
                {
                    **timing,
                    "engagement_id": request["engagement_id"],
                    "kind": "opentour.pilot.key-ceremony-sentinel.v1",
                    "registry_transcript_sha256": sha256(files[REGISTRY_TRANSCRIPT]),
                    "enrolment_transcript_sha256": sha256(files[ENROLMENT_TRANSCRIPT]),
                },
            )
    return files, keys


def envelope(wire: bytes, signers: list[tuple[str, dict[str, Any], bytes]]) -> bytes:
    message = strict_json(wire)
    if not isinstance(message, dict):
        raise CeremonyError("invalid_prepared_transcript")
    payload, purpose = message["payload"], message["purpose"]
    signatures = []
    for role, entry, der_signature in signers:
        public = serialization.load_der_public_key(
            base64.b64decode(entry["public_key_der"], validate=True)
        )
        if not isinstance(public, ec.EllipticCurvePublicKey):
            raise CeremonyError("p256_public_spki_der_required")
        public.verify(der_signature, wire, ec.ECDSA(hashes.SHA256()))
        signatures.append(
            {
                "profile_version": "1.0",
                "algorithm": "ES256",
                "encoding": "base64url_unpadded_r_s_64",
                "purpose": purpose,
                "signer_role": role,
                "key_id": entry["key_id"],
                "key_registry_revision": "1",
                "payload_sha256": sha256(canonical(payload)),
                "transcript_sha256": sha256(wire),
                "signature": der_to_raw(der_signature),
            }
        )
    return canonical({"payload": payload, "signatures": signatures})


def write_bundle(destination: Path, files: dict[str, bytes]) -> None:
    if os.path.lexists(destination):
        raise CeremonyError("output_directory_already_exists")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / "bundle"
        staged.mkdir(mode=0o700)
        for name, data in files.items():
            with os.fdopen(
                os.open(staged / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
            ) as handle:
                handle.write(data)
        staged.rename(destination)


def assembly(action: str, inputs: Path, prepared: Path, signatures: Path) -> dict[str, bytes]:
    files, keys = materials(inputs)
    for name, data in files.items():
        if data != read_file(prepared / name, sr.MAX_CONFIG_BYTES):
            raise CeremonyError("prepared_ceremony_changed")

    def signer(key: str, signature_file: str) -> tuple[str, dict[str, Any], bytes]:
        return KEY_ROLES[key], keys[key], read_file(signatures / f"{signature_file}.sig", 80)

    if action == "assemble-witness":
        if "evaluator-primary" not in keys:
            raise CeremonyError("training_rehearsal_has_no_assessor_enrolment")
        return {
            f"{label}-sentinel.json": envelope(
                files[f"{label}-sentinel.transcript.json"],
                [signer(f"{label}-primary", f"{label}-sentinel")],
            )
            for label in WITNESSES
        }
    return {
        ROOT_FILE: files[ROOT_FILE],
        "pilot-issuer-registry.json": envelope(
            files[REGISTRY_TRANSCRIPT], [signer("root-primary", "registry-root")]
        ),
        "pilot-customer-enrolment.json": envelope(
            files[ENROLMENT_TRANSCRIPT],
            [
                signer("owner", "enrolment-owner"),
                signer("custodian-primary", "enrolment-custodian"),
            ],
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    template = commands.add_parser("template")
    template.add_argument("output", type=Path)
    template.add_argument(
        "--managed-public",
        action="store_true",
        help="create the training-only public EVE manifest with managed root and custodian keys",
    )
    for action in ("prepare", "assemble", "assemble-witness"):
        sub = commands.add_parser(action)
        sub.add_argument("inputs", type=Path)
        if action != "prepare":
            sub.add_argument("prepared", type=Path)
            sub.add_argument("signatures", type=Path)
        sub.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "template":
            files = {"ceremony.json": blank_manifest(managed_public=args.managed_public)}
        elif args.command == "prepare":
            files, _ = materials(args.inputs)
        else:
            files = assembly(args.command, args.inputs, args.prepared, args.signatures)
        write_bundle(args.output, files)
    except (
        OSError,
        ValueError,
        JournalError,
        InvalidSignature,
        UnsupportedAlgorithm,
        TypeError,
    ) as error:
        reason = "invalid_public_key_or_ceremony_document"
        if isinstance(error, CeremonyError):
            reason = str(error)
        elif isinstance(error, OSError):
            reason = "check_input_files_and_new_output_directory"
        elif isinstance(error, InvalidSignature):
            reason = "detached_signature_does_not_match"
        print(json.dumps({"status": "held", "reason": reason}))
        return 2
    print(
        json.dumps(
            {
                "status": {
                    "template": "blank_manifest_created",
                    "prepare": "transcripts_prepared",
                    "assemble": "public_handoff_assembled",
                    "assemble-witness": "qualification_sentinels_assembled",
                }[args.command],
                "sha256": {name: sha256(data) for name, data in files.items()},
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
