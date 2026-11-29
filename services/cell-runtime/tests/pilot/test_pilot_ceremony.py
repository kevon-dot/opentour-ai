"""Exercise the offline public handoff with generated keys and the actual pilot verifier."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from opentour_cell.pilot import signed_records as sr
from opentour_journal.crypto import canonical, sha256
from test_signed_records import Signer, sign, stamp

ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "tools/pilot_ceremony.py"
ceremony = runpy.run_path(str(SCRIPT))


@pytest.fixture
def site(tmp_path, request):
    managed_public = getattr(request, "param", False)
    pub = tmp_path / "public"
    pub.mkdir()
    signers = {}
    roles = ceremony["PUBLIC_KEY_ROLES" if managed_public else "KEY_ROLES"]
    for label, role in roles.items():
        signers[label] = Signer(role, registry_revision="1")
    fingerprints = {}
    for label, signer in signers.items():
        (pub / f"{label}.der").write_bytes(signer.der)
        fingerprints[label] = sha256(signer.der)
        signer.key_id = f"{label}-{fingerprints[label]}"
    manifest = json.loads(ceremony["blank_manifest"](managed_public=managed_public))
    if not managed_public:
        manifest.update(
            engagement_id="generated-public-rehearsal",
            registry_id="generated-operator-registry",
        )
    manifest.update(
        {
            "issued_at": stamp(-60),
            "not_after": stamp(3600),
            "consent_purposes": [
                sr.SPEND_MANDATE_PURPOSE,
                sr.GRANT_PURPOSE,
                sr.ROUTING_POLICY_PURPOSE,
            ],
            "fingerprints": fingerprints,
        }
    )
    (pub / "ceremony.json").write_bytes(canonical(manifest))
    return pub, signers, manifest


def invoke(*args):
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        str(ROOT / subdir)
        for subdir in ("services/cell-runtime/src", "packages/authority-journal/src")
    )
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *map(str, args)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        check=False,
    )
    assert not result.stderr
    return result.returncode, json.loads(result.stdout)


def token_outputs(prepared, directory, signers):
    directory.mkdir()
    for who, source, sig in [
        ("root-primary", "issuer-registry", "registry-root"),
        ("owner", "customer-enrolment", "enrolment-owner"),
        ("custodian-primary", "customer-enrolment", "enrolment-custodian"),
        ("evaluator-primary", "evaluator-sentinel", "evaluator-sentinel"),
        ("auditor-primary", "auditor-sentinel", "auditor-sentinel"),
    ]:
        if who not in signers:
            continue
        transcript = (prepared / f"{source}.transcript.json").read_bytes()
        (directory / f"{sig}.sig").write_bytes(
            signers[who].private.sign(transcript, ec.ECDSA(hashes.SHA256()))
        )


def test_template_contains_only_blank_role_labels_and_grants_no_authority(tmp_path):
    inputs, output = tmp_path / "inputs", tmp_path / "output"
    code, receipt = invoke("template", inputs)
    assert code == 0 and receipt["status"] == "blank_manifest_created"
    raw = (inputs / "ceremony.json").read_bytes()
    assert receipt["sha256"] == {"ceremony.json": sha256(raw)}
    assert json.loads(raw) == {
        "engagement_id": None,
        "registry_id": None,
        "issued_at": None,
        "not_after": None,
        "consent_purposes": [],
        "fingerprints": dict.fromkeys(ceremony["KEY_ROLES"]),
    }
    assert len(json.loads(raw)["fingerprints"]) == 9
    assert invoke("template", inputs)[0] == invoke("prepare", inputs, output)[0] == 2
    assert not output.exists()


def test_public_template_pins_the_scope_and_contains_only_blank_fingerprints(tmp_path):
    inputs = tmp_path / "inputs"
    assert invoke("template", "--managed-public", inputs)[0] == 0
    manifest = json.loads((inputs / "ceremony.json").read_bytes())
    assert manifest["profile"] == "managed-public-eve-training"
    assert manifest["engagement_id"] == "public-eve-rehearsal"
    assert manifest["registry_id"] == "public-eve-rehearsal-training-issuers"
    assert manifest["issued_at"] is manifest["not_after"] is None
    assert manifest["fingerprints"] == dict.fromkeys(["root-primary", "custodian-primary", "owner"])
    assert invoke("prepare", inputs, tmp_path / "output")[0] == 2


@pytest.mark.parametrize(
    "site", [False, True], ids=["with-backups", "public-managed-signing"], indirect=True
)
def test_complete_cli_handoff_is_accepted_by_the_native_verifier(site, tmp_path, monkeypatch):
    public, signers, request = site
    member = "primary" if "profile" in request else "backup"
    drafts, signatures, final = [tmp_path / n for n in ("drafts", "detached", "handoff")]
    code, receipt = invoke("prepare", public, drafts)
    assert code == 0 and receipt["status"] == "transcripts_prepared"
    assert invoke("prepare", public, tmp_path / "repeat") == (code, receipt)
    token_outputs(drafts, signatures, signers)
    code, published = invoke("assemble", public, drafts, signatures, final)
    assert code == 0 and published["status"] == "public_handoff_assembled"
    assert {p.name: sha256(p.read_bytes()) for p in final.iterdir()} == published["sha256"]
    pin = final / "pilot-registry-root.json"
    assert len(json.loads(pin.read_bytes())["root_keys"]) == (1 if member == "primary" else 2)
    reg = (final / "pilot-issuer-registry.json").read_bytes()
    assert len(json.loads(reg)["payload"]["keys"]) == (1 if member == "primary" else 6)
    state = tmp_path / "private-state"
    state.mkdir(mode=0o700)
    # This is an isolated generated verifier, with the public root for this test alone.
    monkeypatch.setattr(sr, "ROOT_PIN_PATH", pin)
    monkeypatch.setattr(sr, "APPROVED_ROOT_PIN_SHA256", sha256(pin.read_bytes()))
    monkeypatch.setattr(sr, "ANTI_ROLLBACK_DIRECTORY", state)
    verifier = sr.PilotVerifier(reg)
    anchor = verifier.pin_customer_anchor((final / "pilot-customer-enrolment.json").read_bytes())
    assert anchor.engagement_id == request["engagement_id"]
    assert anchor.public_key_sha256 == request["fingerprints"]["owner"]
    assert anchor.consent_purposes == set(request["consent_purposes"])
    payload = {field: request[field] for field in ("engagement_id", "issued_at", "not_after")}
    payload["evidence_type"] = "generated-ceremony-sentinel"
    custodian = signers[f"custodian-{member}"]
    for purpose in (sr.GRANT_PURPOSE, sr.SPEND_MANDATE_PURPOSE):
        correct = sign(payload, purpose, signers["owner"], custodian)
        assert verifier.verify(correct, purpose) == payload
        with pytest.raises(sr.PilotRecordRefused):
            verifier.verify(correct, sr.ROUTING_POLICY_PURPOSE)
    assert (
        invoke("assemble", public, drafts, signatures, final)[1]["reason"]
        == "output_directory_already_exists"
    )
    witness = tmp_path / "witness"
    result, receipt = invoke("assemble-witness", public, drafts, signatures, witness)
    if member == "primary":
        assert not list(drafts.glob("*sentinel*")) and not witness.exists()
        assert json.loads(reg)["payload"]["keys"][0]["role"] == sr.OPERATOR_CUSTODIAN
        assert (result, receipt) == (
            2,
            {"status": "held", "reason": "training_rehearsal_has_no_assessor_enrolment"},
        )
        for role, purpose in [
            (sr.INDEPENDENT_EVALUATOR, sr.VERDICT_PURPOSE),
            (sr.BENCHMARK_AUDITOR, sr.BENCHMARK_AUDIT_PURPOSE),
        ]:
            outsider = Signer(role, registry_revision="1")
            with pytest.raises(sr.PilotRecordRefused):
                verifier.verify(sign(payload, purpose, outsider), purpose)
        return
    assert result == 0 and receipt["status"] == "qualification_sentinels_assembled"
    assert {p.name for p in witness.iterdir()} == {
        "evaluator-sentinel.json",
        "auditor-sentinel.json",
    }
    wrong_checks = [
        (reg, sr.VERDICT_PURPOSE),
        ((final / "pilot-customer-enrolment.json").read_bytes(), sr.VERDICT_PURPOSE),
    ]
    for label, allowed, wrong in [
        ("evaluator", sr.VERDICT_PURPOSE, sr.BENCHMARK_AUDIT_PURPOSE),
        ("auditor", sr.BENCHMARK_AUDIT_PURPOSE, sr.VERDICT_PURPOSE),
    ]:
        record = (witness / f"{label}-sentinel.json").read_bytes()
        payload = verifier.verify(record, allowed)
        assert payload == {
            "kind": "opentour.pilot.key-ceremony-sentinel.v1",
            **{k: request[k] for k in ("engagement_id", "issued_at", "not_after")},
            "registry_transcript_sha256": sha256(
                (drafts / "issuer-registry.transcript.json").read_bytes()
            ),
            "enrolment_transcript_sha256": sha256(
                (drafts / "customer-enrolment.transcript.json").read_bytes()
            ),
        }
        wrong_checks.append((record, wrong))
    for record, purpose in wrong_checks:
        with pytest.raises(sr.PilotRecordRefused, match="purpose_mismatch"):
            verifier.verify(record, purpose)
    for name, purpose, wrong in [
        ("evaluator-primary", sr.VERDICT_PURPOSE, sr.BENCHMARK_AUDIT_PURPOSE),
        (f"auditor-{member}", sr.BENCHMARK_AUDIT_PURPOSE, sr.VERDICT_PURPOSE),
    ]:
        record = sign(payload, purpose, signers[name])
        assert verifier.verify(record, purpose) == payload
        with pytest.raises(sr.PilotRecordRefused):
            verifier.verify(record, wrong)


@pytest.mark.parametrize("site", [True], indirect=True)
@pytest.mark.parametrize(
    "problem,reason",
    [
        ("engagement", "managed_public_scope_mismatch"),
        ("registry", "managed_public_scope_mismatch"),
        ("implicit", "managed_public_profile_required"),
        ("superseded_piv", "unknown_ceremony_profile"),
        ("missing", "all_three_confirmed_fingerprints_required"),
        ("extra_assessor", "all_three_confirmed_fingerprints_required"),
        ("duplicate", "unconfirmed_or_reused_public_key"),
        ("long", "invalid_ceremony_window"),
        ("expired", "invalid_ceremony_window"),
    ],
)
def test_public_exception_refuses_wrong_scope_keys_or_window(site, tmp_path, problem, reason):
    public, signers, manifest = site
    if problem == "engagement":
        manifest["engagement_id"] = "generated-other-site"
    elif problem == "registry":
        manifest["registry_id"] = "generated-other-registry"
    elif problem == "implicit":
        del manifest["profile"]
    elif problem == "superseded_piv":
        manifest["profile"] = "four-key-public-eve"
    elif problem == "missing":
        del manifest["fingerprints"]["owner"]
    elif problem == "extra_assessor":
        manifest["fingerprints"]["evaluator-primary"] = "a" * 64
    elif problem == "duplicate":
        (public / "owner.der").write_bytes(signers["custodian-primary"].der)
        manifest["fingerprints"]["owner"] = manifest["fingerprints"]["custodian-primary"]
    elif problem == "long":
        manifest["not_after"] = stamp(7 * 86400)
    else:
        manifest.update(issued_at=stamp(-7200), not_after=stamp(-60))
    (public / "ceremony.json").write_bytes(canonical(manifest))
    destination = tmp_path / "output"
    assert invoke("prepare", public, destination) == (2, {"status": "held", "reason": reason})
    assert not destination.exists()


@pytest.mark.parametrize("site", [True], indirect=True)
def test_public_exception_refuses_substituted_owner_signature(site, tmp_path):
    public, signers, _ = site
    drafts, signatures, destination = [
        tmp_path / name for name in ("drafts", "signatures", "final")
    ]
    assert invoke("prepare", public, drafts)[0] == 0
    token_outputs(drafts, signatures, signers)
    (signatures / "enrolment-owner.sig").write_bytes(
        (signatures / "enrolment-custodian.sig").read_bytes()
    )
    assert invoke("assemble", public, drafts, signatures, destination) == (
        2,
        {"status": "held", "reason": "detached_signature_does_not_match"},
    )
    assert not destination.exists()


@pytest.mark.parametrize(
    "problem,reason",
    [
        ("fingerprint", "unconfirmed_or_reused_public_key"),
        ("duplicate_role", "unconfirmed_or_reused_public_key"),
        ("missing_backup", "all_nine_confirmed_fingerprints_required"),
        ("scope", "invalid_eve_consent_purposes"),
        ("expiry", "invalid_ceremony_window"),
        ("other_curve", "p256_public_spki_der_required"),
        ("linked_input", "check_input_files_and_new_output_directory"),
        ("blank_registry", "invalid_ceremony_identifier"),
        ("padded_engagement", "invalid_ceremony_identifier"),
    ],
)
def test_prepare_refuses_an_incomplete_or_foreign_ceremony(site, tmp_path, problem, reason):
    public, signers, request = site
    if problem == "fingerprint":
        request["fingerprints"]["owner"] = "a" * 64
    elif problem == "duplicate_role":
        der = signers["custodian-primary"].der
        (public / "auditor-backup.der").write_bytes(der)
        request["fingerprints"]["auditor-backup"] = sha256(der)
    elif problem == "missing_backup":
        del request["fingerprints"]["root-backup"]
    elif problem == "scope":
        request["consent_purposes"] = [sr.VERDICT_PURPOSE]
    elif problem == "expiry":
        request.update(issued_at=stamp(-7200), not_after=stamp(-60))
    elif problem == "other_curve":
        der = (
            ec.generate_private_key(ec.SECP384R1())
            .public_key()
            .public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        (public / "owner.der").write_bytes(der)
        request["fingerprints"]["owner"] = sha256(der)
    elif problem == "blank_registry":
        request["registry_id"] = "   "
    elif problem == "padded_engagement":
        request["engagement_id"] = "generated-engagement\n"
    else:
        path = public / "owner.der"
        path.rename(public / "linked")
        path.symlink_to(public / "linked")
    (public / "ceremony.json").write_bytes(canonical(request))
    dest = tmp_path / "output"
    assert invoke("prepare", public, dest) == (2, {"status": "held", "reason": reason})
    assert not dest.exists()


@pytest.mark.parametrize(
    "problem",
    ["wrong_role", "missing_owner", "double_hash", "edited_draft", "scope_changed", "other_root"],
)
def test_assemble_rejects_changed_inputs_or_wrong_token_signatures(site, tmp_path, problem):
    public, signers, request = site
    drafts, signatures, final = [tmp_path / n for n in ("drafts", "signatures", "final")]
    assert invoke("prepare", public, drafts)[0] == 0
    token_outputs(drafts, signatures, signers)
    enrolment = (drafts / "customer-enrolment.transcript.json").read_bytes()
    target = signatures / "enrolment-owner.sig"
    if problem == "wrong_role":
        target.write_bytes((signatures / "enrolment-custodian.sig").read_bytes())
    elif problem == "missing_owner":
        target.unlink()
    elif problem == "double_hash":
        target.write_bytes(
            signers["owner"].private.sign(
                bytes.fromhex(sha256(enrolment)), ec.ECDSA(hashes.SHA256())
            )
        )
    elif problem == "edited_draft":
        (drafts / "customer-enrolment.transcript.json").write_bytes(enrolment + b"\n")
    elif problem == "scope_changed":
        request["consent_purposes"] = [sr.GRANT_PURPOSE]
        (public / "ceremony.json").write_bytes(canonical(request))
    else:
        payload = (drafts / "issuer-registry.transcript.json").read_bytes()
        (signatures / "registry-root.sig").write_bytes(
            signers["root-backup"].private.sign(payload, ec.ECDSA(hashes.SHA256()))
        )
    assert invoke("assemble", public, drafts, signatures, final)[0] == 2
    assert not final.exists()


def test_witness_assembly_refuses_swapped_physically_distinct_role_signatures(site, tmp_path):
    public, signers, _ = site
    drafts, sigs, final = [tmp_path / n for n in ("drafts", "detached", "witness")]
    assert invoke("prepare", public, drafts)[0] == 0
    token_outputs(drafts, sigs, signers)
    (sigs / "auditor-sentinel.sig").write_bytes((sigs / "evaluator-sentinel.sig").read_bytes())
    assert invoke("assemble-witness", public, drafts, sigs, final) == (
        2,
        {"status": "held", "reason": "detached_signature_does_not_match"},
    )
    assert not final.exists()
