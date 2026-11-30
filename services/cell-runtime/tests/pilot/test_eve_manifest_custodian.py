"""Generated public-authoring inputs with the native signed watch, sealed intake and capture."""

import hashlib
import importlib
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_eve_scan as watches
from opentour_cell.pilot import eve_scan, source_intake
from test_eve_scan import public_freeze_scan  # noqa: F401
from test_signed_records import kit  # noqa: F401

ROOT = Path(__file__).resolve().parents[4]
with pytest.MonkeyPatch.context() as paths:
    paths.syspath_prepend(str(ROOT / "training" / "src"))
    entry = importlib.import_module("opentour_training.evaluation.eve_manifest_custodian")
    capture = importlib.import_module("opentour_training.evaluation.eve_capture_custodian")


def put(path, value):
    wire = json.dumps(value, sort_keys=True).encode()
    path.write_bytes(wire)
    path.chmod(0o600)
    return hashlib.sha256(wire).hexdigest()


@pytest.fixture
def setup(request, tmp_path, monkeypatch, capsys):
    # Adapt the existing signed-watch fixture's generated source before native admission.
    make_site, make_sample = watches.Site, watches.Sample
    fields = ["question", "evidence", "passage_id"]

    def site_for_questions(path, **kwargs):
        return make_site(path, **(kwargs | {"fields": fields, "model_fields": fields}))

    def question_sample(path):
        sample = make_sample(path)
        sample.g["permitted_features"] = fields
        for i, (trace, outcome) in enumerate(zip(sample.t, sample.o, strict=True)):
            trace["features"] = {
                "question": f"Generated question {i}?",
                "evidence": f"Generated passage {i}",
                "passage_id": f"p-{i}",
            }
            trace["incumbent"] = {"status": "missing"}
            outcome["reference"] = "abstain" if i in (1, 4) else "answer"
        return sample

    monkeypatch.setattr(watches, "Site", site_for_questions)
    monkeypatch.setattr(watches, "Sample", question_sample)
    site, sample, spec, click, command, _, _ = request.getfixturevalue("public_freeze_scan")
    capsys.readouterr()
    assert source_intake.main(command) == 0
    revision = json.loads(capsys.readouterr().out)["intake_revision"]
    service = eve_scan.EveScanService(
        site.directory, site.tenant, spec["workspace"], spec["channel"]
    )
    status = service.status(spec["reviewer"])
    location = tmp_path.resolve() / "owner-handoff"
    location.mkdir(mode=0o700)
    authored = {
        "schema_version": "opentour.public-eve-authored-draft.v1",
        "status": "operator-reviewed-authored-input",
        "cases": [],
    }
    for trace, outcome in zip(sample.t, sample.o, strict=True):
        split = "development" if trace["decision_at"] < sample.g["split"]["cutoff"] else "heldout"
        authored["cases"].append(
            {
                **trace["features"],
                "split": split,
                "case_id": trace["event_id"],
                "family_id": trace["group_id"],
                "reference_disposition": outcome["reference"],
                "reference_answer": None
                if outcome["reference"] == "abstain"
                else f"PRIVATE-{split}-{trace['event_id']}",
            }
        )
    review = {
        "reviewer": spec["reviewer"],
        "adjudicator": sample.g["adjudicators"][0],
        "connection_revision": spec["connection_revision"],
        "authored_sha256": put(location / "authored-cases.reviewed.json", authored),
        "rubric_version": "generated-r1",
        "rubric_text": "Use the supplied passage and cite it.",
        "retrieval_settings_id": "generated-single-passage",
        "max_new_tokens": 32,
        "alpha": 0.05,
        "materiality_min_errors": 2,
        "min_recurring_families": 2,
    }
    args = [
        "--directory",
        str(site.directory),
        "--handoff-dir",
        str(location),
        "--organization",
        site.tenant,
        "--workspace",
        spec["workspace"],
        "--channel",
        spec["channel"],
        "--actor",
        spec["reviewer"],
        "--intake-revision",
        revision,
        "--source-revision",
        status["source_revision"],
        "--scan-generation",
        str(status["generation"]),
        "--review-sha256",
        put(location / "benchmark-review.json", review),
    ]
    return SimpleNamespace(
        args=args,
        location=location,
        review=review,
        authored=authored,
        site=site,
        click=click,
        sample=sample,
        revision=revision,
    )


def test_owner_command_freezes_exact_manifest_and_native_prepare_replays(setup, capsys):
    s = setup
    assert entry.main(s.args) == 0
    result = json.loads(capsys.readouterr().out)
    path = s.location / "manifest.json"
    raw = path.read_bytes()
    manifest = entry.eb.manifest_from_json(json.loads(raw))
    assert result == {
        "state": "frozen",
        "evidence_tier": "generated",
        "manifest_digest": manifest.manifest_digest,
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert manifest.body["heldout"]["adjudicator_kind"] == "public_rehearsal_operator"
    assert manifest.body["ground_truth_audit_receipt_ref"] is None
    assert manifest.body["rubric"] == {
        "version": s.review["rubric_version"],
        "digest": entry.eb.digest(s.review["rubric_text"]),
    }
    for side in ("development", "heldout"):
        assert manifest.body[side]["case_ids"] == sorted(
            row["case_id"] for row in s.authored["cases"] if row["split"] == side
        )
    assert b"PRIVATE-" not in raw
    assert entry.main(s.args) == 0 and path.read_bytes() == raw
    capsys.readouterr()
    native_args = [
        "prepare",
        *s.args[: s.args.index("--source-revision")],
        "--manifest-digest",
        manifest.manifest_digest,
        "--max-new-tokens",
        "32",
    ]
    assert capture.main(native_args) == 0
    wire = (s.location / "request.json").read_bytes()
    req = json.loads(wire)
    assert req["version"] == entry.capture.VERSION
    assert req["scan"]["intake_revision"] == s.revision
    assert [row["case_id"] for row in req["cases"]] == manifest.body["development"]["case_ids"]
    assert b"PRIVATE-" not in wire
    assert all(
        row["case_id"].encode() not in wire
        for row in s.authored["cases"]
        if row["split"] == "heldout"
    )
    assert s.site.ledger.reserve_calls == 0 and s.site.trainer.submissions == 0


def test_replay_keeps_legacy_freeze_in_place_and_fresh_freeze_has_new_identity(
    setup, monkeypatch, capsys
):
    s = setup
    path = s.location / "manifest.json"
    with monkeypatch.context() as prior:
        prior.setattr(entry, "_freeze_version", lambda *_: entry.capture.LEGACY_VERSION)
        assert entry.main(s.args) == 0
    legacy = path.read_bytes()
    old_manifest = entry.eb.manifest_from_json(json.loads(legacy))
    capsys.readouterr()
    assert entry.main(s.args) == 0 and path.read_bytes() == legacy
    capsys.readouterr()
    prepare = [
        "prepare",
        *s.args[: s.args.index("--source-revision")],
        "--manifest-digest",
        old_manifest.manifest_digest,
        "--max-new-tokens",
        "32",
    ]
    assert capture.main(prepare) == 0
    request = s.location / "request.json"
    assert json.loads(request.read_bytes())["version"] == entry.capture.LEGACY_VERSION
    capsys.readouterr()
    fresh = s.location.with_name("fresh-handoff")
    fresh.mkdir(mode=0o700)
    for name in ("authored-cases.reviewed.json", "benchmark-review.json"):
        dest = fresh / name
        dest.write_bytes((s.location / name).read_bytes())
        dest.chmod(0o600)
    s.args[s.args.index("--handoff-dir") + 1] = str(fresh)
    assert entry.main(s.args) == 0
    new_manifest = entry.eb.manifest_from_json(json.loads((fresh / "manifest.json").read_bytes()))
    assert new_manifest.manifest_digest != old_manifest.manifest_digest
    assert new_manifest.body["benchmark_id"] != old_manifest.body["benchmark_id"]
    assert new_manifest.body["development"] == old_manifest.body["development"]
    assert new_manifest.body["heldout"] == old_manifest.body["heldout"]
    assert path.read_bytes() == legacy


def test_frozen_reference_and_rubric_cannot_be_replaced(setup, capsys):
    s = setup
    assert entry.main(s.args) == 0
    original = (s.location / "manifest.json").read_bytes()
    held = next(
        row
        for row in s.authored["cases"]
        if row["split"] == "heldout" and row["reference_answer"] is not None
    )
    held["reference_answer"] = "Different generated key"
    s.review["authored_sha256"] = put(s.location / "authored-cases.reviewed.json", s.authored)
    s.review["rubric_text"] = "Different generated rubric"
    s.args[-1] = put(s.location / "benchmark-review.json", s.review)
    capsys.readouterr()
    assert entry.main(s.args) == 2
    assert json.loads(capsys.readouterr().out) == {"state": "held"}
    assert (s.location / "manifest.json").read_bytes() == original


@pytest.mark.parametrize(
    "change",
    [
        "wrong_actor",
        "generation",
        "source",
        "intake",
        "reviewer",
        "adjudicator",
        "connection",
        "review_pin",
        "authored_pin",
        "draft",
        "wrong_split",
        "family",
        "question",
        "passage",
        "disposition",
        "duplicate",
        "missing",
        "extra",
        "rubric",
        "token_limit",
        "threshold",
        "parked",
        "withdrawn",
        "symlink",
        "existing_manifest",
        "stale_before_publication",
    ],
)
def test_owner_command_holds_without_new_manifest(setup, change, monkeypatch, capsys):
    s = setup
    row = s.authored["cases"][0]
    if change in {"wrong_actor", "generation", "source", "intake"}:
        flag, value = {
            "wrong_actor": ("--actor", "outsider"),
            "generation": ("--scan-generation", "99"),
            "source": ("--source-revision", "0" * 64),
            "intake": ("--intake-revision", "0" * 64),
        }[change]
        s.args[s.args.index(flag) + 1] = value
    elif change in {"reviewer", "adjudicator", "connection", "rubric", "token_limit", "threshold"}:
        key, value = {
            "reviewer": ("reviewer", "foreign"),
            "adjudicator": ("adjudicator", "unapproved"),
            "connection": ("connection_revision", "9" * 64),
            "rubric": ("rubric_text", ""),
            "token_limit": ("max_new_tokens", True),
            "threshold": ("min_recurring_families", 1),
        }[change]
        s.review[key] = value
    elif change == "draft":
        s.authored["status"] = "draft"
    elif change in {"wrong_split", "family", "question", "passage", "disposition"}:
        key, value = {
            "wrong_split": ("split", "heldout"),
            "family": ("family_id", "foreign"),
            "question": ("question", "changed"),
            "passage": ("evidence", "changed"),
            "disposition": ("reference_disposition", "abstain"),
        }[change]
        row[key] = value
        if change == "disposition":
            row["reference_answer"] = None
    elif change == "duplicate":
        s.authored["cases"].append(row)
    elif change == "missing":
        s.authored["cases"].pop()
    elif change == "extra":
        s.authored["cases"].append(row | {"case_id": "foreign"})
    elif change == "parked":
        s.click("done_for_now")
    elif change == "withdrawn":
        source_intake.withdraw_intake(s.site.store, s.sample.g["training_attestation"])
    elif change == "existing_manifest":
        (s.location / "manifest.json").write_bytes(b"previous")
    elif change == "stale_before_publication":
        original = entry.scan.prepare_current_scan

        def park_after_capture_validation(*args):
            value = original(*args)
            s.click("done_for_now")
            return value

        monkeypatch.setattr(entry.scan, "prepare_current_scan", park_after_capture_validation)

    authored_path = s.location / "authored-cases.reviewed.json"
    s.review["authored_sha256"] = put(authored_path, s.authored)
    if change == "authored_pin":
        s.review["authored_sha256"] = "0" * 64
    s.args[-1] = put(s.location / "benchmark-review.json", s.review)
    if change == "review_pin":
        s.args[-1] = "0" * 64
    if change == "symlink":
        replacement = s.location / "moved"
        authored_path.rename(replacement)
        authored_path.symlink_to(replacement)
    assert entry.main(s.args) == 2
    assert json.loads(capsys.readouterr().out) == {"state": "held"}
    output = s.location / "manifest.json"
    if change == "existing_manifest":
        assert output.read_bytes() == b"previous"
    else:
        assert not output.exists()
    assert s.site.ledger.reserve_calls == 0 and s.site.trainer.submissions == 0
