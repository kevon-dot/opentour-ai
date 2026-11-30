"""First-start anchor binding through the existing verifier, using generated keys only."""

import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest
from opentour_cell.pilot import signed_records as sr
from opentour_journal.crypto import canonical
from test_host_launcher import launcher, load
from test_signed_records import ANCHOR_KEY, ENGAGEMENT, Signer, consent, record_path, sign
from test_signed_records import kit as kit

check = load("controller_check")


@pytest.fixture
def staged(kit):
    for filename, data in (
        ("pilot-issuer-registry.json", kit.registry()),
        ("pilot-customer-enrolment.json", kit.enrolment()),
    ):
        path = kit.worker / filename
        path.write_bytes(data)
        path.chmod(0o600)
    return kit.worker.resolve(), kit.customer.public()["public_key_sha256"]


def test_pin_accepts_the_confirmed_owner_and_retries_the_same_record(kit, staged):
    directory, fingerprint = staged
    expected = {"anchor_revision": 1, "public_key_sha256": fingerprint}
    assert check.pin_customer(directory, ENGAGEMENT, fingerprint) == expected
    before = record_path(kit, ANCHOR_KEY).read_bytes()
    assert check.pin_customer(directory, ENGAGEMENT, fingerprint) == expected
    assert record_path(kit, ANCHOR_KEY).read_bytes() == before
    verifier = sr.PilotVerifier((directory / "pilot-issuer-registry.json").read_bytes())
    payload = consent()
    assert (
        verifier.verify(
            sign(payload, sr.GRANT_PURPOSE, kit.customer, kit.operator), sr.GRANT_PURPOSE
        )
        == payload
    )
    successor = Signer(sr.CUSTOMER_OWNER, registry_revision="2")
    verifier.rotate_customer_key(kit.rotation(kit.customer, successor))
    with pytest.raises(sr.PilotRecordRefused, match="customer_anchor_already_pinned"):
        check.pin_customer(directory, ENGAGEMENT, fingerprint)


@pytest.mark.parametrize(
    "failure", ["engagement", "fingerprint", "role", "signature", "claimed_key"]
)
def test_bad_identity_or_signers_never_pin_an_engagement(kit, staged, failure):
    directory, fingerprint = staged
    engagement = ENGAGEMENT
    enrolment = directory / "pilot-customer-enrolment.json"
    if failure == "engagement":
        engagement = "different-generated-engagement"
    elif failure == "fingerprint":
        fingerprint = "f" * 64
    elif failure == "role":
        enrolment.write_bytes(
            sign(kit.enrolment_payload(), sr.ENROLMENT_PURPOSE, kit.customer, kit.auditor)
        )
    elif failure == "signature":
        envelope = json.loads(enrolment.read_bytes())
        envelope["payload"]["customer_key"]["key_id"] += "-changed"
        enrolment.write_bytes(canonical(envelope))
    else:
        fingerprint = "a" * 64
        payload = kit.enrolment_payload()
        payload["customer_key"]["public_key_sha256"] = fingerprint
        enrolment.write_bytes(sign(payload, sr.ENROLMENT_PURPOSE, kit.customer, kit.operator))
    with pytest.raises((ValueError, sr.PilotRecordRefused)):
        check.pin_customer(directory, engagement, fingerprint)
    assert not record_path(kit, ANCHOR_KEY).exists()
    assert not record_path(kit, "customer_anchor:" + engagement).exists()


@pytest.mark.parametrize(
    "filename", ["pilot-customer-enrolment.json", "pilot-issuer-registry.json"]
)
@pytest.mark.parametrize("change", ["symlink", "hardlink", "mode", "directory_mode", "wrong_owner"])
def test_unsafe_private_inputs_refuse_before_pinning(kit, staged, filename, change, monkeypatch):
    directory, fingerprint = staged
    path = directory / filename
    alternative = directory / "other"
    if change == "symlink":
        path.rename(alternative)
        path.symlink_to(alternative)
    elif change == "hardlink":
        os.link(path, alternative)
    elif change == "mode":
        path.chmod(0o644)
    elif change == "directory_mode":
        directory.chmod(0o755)
    else:
        other_uid = path.stat().st_uid + 1
        monkeypatch.setattr(os, "getuid", lambda: other_uid)
    with pytest.raises((OSError, ValueError)):
        check.pin_customer(directory, ENGAGEMENT, fingerprint)
    assert not record_path(kit, ANCHOR_KEY).exists()


def test_first_start_pins_as_worker_and_reports_any_remaining_holds(
    kit, staged, monkeypatch, capsys
):
    directory, fingerprint = staged
    monkeypatch.setattr(launcher.platform, "system", lambda: "Linux")
    monkeypatch.setattr(launcher, "os", SimpleNamespace(geteuid=lambda: 0))
    monkeypatch.setattr(launcher, "PREFIX", kit.tmp)
    monkeypatch.setattr(launcher, "RELEASES", kit.tmp)
    monkeypatch.setattr(launcher, "DATA", directory)
    monkeypatch.setattr(type(directory), "is_mount", lambda path: path == directory)
    monkeypatch.setattr(launcher, "trusted", lambda *a, **kw: None)
    monkeypatch.setattr(launcher, "root_directory", lambda *a: None)
    monkeypatch.setattr(launcher, "stage", lambda *a: None)
    monkeypatch.setattr(launcher, "runtime_ready", lambda _: True)
    monkeypatch.setattr(launcher, "venv_ready", lambda _: True)

    def doctor(release, metadata, digests, *, starting):
        assert starting is True
        assert release == kit.tmp / "generated-release" and metadata is meta and digests == {}
        return ["generated remaining site hold"]

    monkeypatch.setattr(launcher, "doctor", doctor)
    meta = {"source_commit": "d" * 40, "platform_root_pin_bundled": True}
    files = {(launcher.HOST / "runtime-sha256.json").as_posix(): b"{}"}
    monkeypatch.setattr(launcher, "package", lambda _: ("generated-release", meta, files))
    calls = []

    def worker_process(argv):
        assert argv[:4] == ["/usr/sbin/runuser", "-u", "opentour-worker", "--"]
        assert argv[-3:] == ["--pin-customer", ENGAGEMENT, fingerprint]
        calls.append(argv)
        with monkeypatch.context() as child, redirect_stdout(io.StringIO()) as output:
            child.setattr(sys, "argv", argv[-4:])
            child.setattr(sys, "path", sys.path.copy())
            child.setattr(check, "runtime", lambda _: None)
            child.setattr(check, "WORKER_DATA", directory)
            child.setattr(check, "os", SimpleNamespace(getuid=lambda: 10001))
            check.check()
        return subprocess.CompletedProcess(argv, 0, stdout=output.getvalue().encode())

    monkeypatch.setattr(launcher, "run", worker_process)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "opentour-pilot",
            "start",
            "--engagement",
            ENGAGEMENT,
            "--confirmed-owner-key-sha256",
            fingerprint,
        ],
    )
    assert launcher.main() == 2
    first = json.loads(capsys.readouterr().out)
    assert first["customer_anchor"] == {"anchor_revision": 1, "public_key_sha256": fingerprint}
    assert first["holds"] == ["generated remaining site hold"]
    assert ENGAGEMENT not in json.dumps(first)
    monkeypatch.setattr(sys, "argv", ["opentour-pilot", "start"])
    assert launcher.main() == 2
    assert "customer_anchor" not in json.loads(capsys.readouterr().out)
    assert len(calls) == 1


@pytest.mark.parametrize("response", [(1, b""), (0, b"{}")])
def test_unconfirmed_worker_acknowledgement_stays_held(staged, monkeypatch, response):
    directory, fingerprint = staged
    monkeypatch.setattr(launcher, "DATA", directory)
    monkeypatch.setattr(type(directory), "is_mount", lambda path: path == directory)
    monkeypatch.setattr(launcher, "runtime_ready", lambda _: True)
    monkeypatch.setattr(launcher, "venv_ready", lambda _: True)
    calls = []

    def probe(*args):
        calls.append(args)
        return subprocess.CompletedProcess([], response[0], stdout=response[1])

    monkeypatch.setattr(launcher, "controller_probe", probe)
    with pytest.raises(launcher.Hold, match="approved_registry_root_required"):
        launcher.enrol_customer(directory, {}, {}, ENGAGEMENT, fingerprint)
    assert not calls
    with pytest.raises(launcher.Hold, match="customer_anchor_unconfirmed"):
        launcher.enrol_customer(
            directory, {"platform_root_pin_bundled": True}, {}, ENGAGEMENT, fingerprint
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "args",
    [
        ["start", "--engagement", "example"],
        ["doctor", "--engagement", "example", "--confirmed-owner-key-sha256", "a" * 64],
        ["start", "--engagement", "example", "--confirmed-owner-key-sha256", "not-a-sha256"],
    ],
)
def test_confirmation_requires_explicit_first_start_and_both_values(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["opentour-pilot", *args])
    with pytest.raises(SystemExit) as result:
        launcher.main()
    assert result.value.code == 2
