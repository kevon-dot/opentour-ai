# Public EVE signing ceremony

The operator prepares the public files. Each key holder takes part when their device or signature is needed. The public EVE rehearsal uses its own engagement ID and owner.

## Managed signing for the public rehearsal

The owner approved one isolated training rehearsal `public-eve-rehearsal`
with registry `public-eve-rehearsal-training-issuers`. The sole operator
controls two Google Cloud HSM `EC_SIGN_P256_SHA256` versions for the root
and custodian plus a separate owner key on their device. Give the worker a
runtime identity with zero Cloud KMS signing or impersonation permissions.
Independently confirm the three public fingerprints against the exact key
versions and device. The current public signing window can last at most seven
days. The standard template uses separate offline devices including backups.

```sh
.venv/bin/python tools/pilot_ceremony.py template --managed-public public-inputs
```

The public template pre-fills the profile, scope and permitted consent
purposes. Enter the ceremony timestamps and three confirmed fingerprints. The
remaining commands use the same signature and first-start verification
procedure, with one root public key and one custodian key in the
registry. Obtain canonical DER SubjectPublicKeyInfo from each exact enabled HSM
version and verify the independently confirmed fingerprint. On the operator
workstation, sign each reviewed transcript using SHA-256 on the original
bytes. Supply the resulting DER ECDSA signatures to the existing assembly
command. The assembly checks each signature against its confirmed public key
and the original transcript before emitting the unchanged ES256 envelopes.
Build and verify a dedicated worker release with this root pin. Both the owner
and custodian keys sign the engagement authority. Use the real approval in
private Slack for one fit. The scope excludes assessor enrollment and sentinel
signatures. Configure the site without a release recipient, approval requests,
Zapier or a release hook. Record the benchmark as operator-scored. Independent
assessor custody and release belong to the later independent phase. The
approved GPU window is capped at $10 all-in and four hours. Verify custody,
retirement and the GPU quote before provisioning.

[Cloud HSM algorithms](https://docs.cloud.google.com/kms/docs/algorithms) · [Signature retrieval](https://docs.cloud.google.com/kms/docs/create-validate-signatures) · [Cloud KMS IAM](https://docs.cloud.google.com/kms/docs/iam)

On a Mac with Secure Enclave, the owner can use a locally operated P-256
signer with user presence. Keep its device-bound handle outside the shared
kit. Confirm the enrollment transcript and its SHA-256 before signing. Only
the public key and detached signature go back to the ceremony operator.

## Roles and files

| Role | Devices or key | Public-key filenames |
| --- | --- | --- |
| Operator root | Primary PIV token and sealed backup | `root-primary.der`, `root-backup.der` |
| Operator custodian | Primary PIV token and sealed backup | `custodian-primary.der`, `custodian-backup.der` |
| Independent evaluator | Primary PIV token and sealed backup in the evaluator's custody | `evaluator-primary.der`, `evaluator-backup.der` |
| Benchmark auditor | Primary PIV token and sealed backup | `auditor-primary.der`, `auditor-backup.der` |
| Engagement owner | An owner-controlled P-256 key on a separate token or in their device keystore | `owner.der` |

The standard template uses eight PIV-capable devices. Each backup generates its own key. The owner can use their existing supported device. Name the custodians, the evaluator, the auditor and the owner in the dated private ceremony record. The evaluator controls their own devices independently of the worker operator.

## Standard offline ceremony

Use an offline workstation with the vendor tools. For a new, dedicated YubiKey PIV device, the holder checks its serial and confirms slot `9c` is unused before generating anything. A populated slot must be preserved. On a new device, use the interactive `ykman piv access change-pin`, `change-puk` and `change-management-key --generate --protect` operations to establish private custody. The holder enters those values at their own terminal. [YubiKey Manager PIV commands](https://docs.yubico.com/software/yubikey/tools/ykman/PIV_Commands.html)

Run these commands with only the intended device connected. Set `PUBLIC_KEY_FILE` to its table filename. The generated file contains the public key in DER SubjectPublicKeyInfo format.

```sh
ykman list --serials
ykman piv keys info 9c
```

Confirm that the device is the expected serial and that it reports an empty slot. An unknown response or an occupied slot stops generation on that device.

```sh
ykman piv keys generate --algorithm ECCP256 --pin-policy ALWAYS --touch-policy ALWAYS --format DER 9c "$PUBLIC_KEY_FILE"
ykman piv keys info 9c
openssl dgst -sha256 "$PUBLIC_KEY_FILE"
```

Record each role, primary or backup designation, token serial, public-key SHA-256, custodian and date privately. Confirm the key originated on the token. For the standard profile, seal backups separately. Send the public DER files for the chosen template to the operator. Each holder confirms the displayed fingerprint independently. For the engagement owner, use an independently established channel such as a known phone number. The owner retains a copy of every record they sign. [Operator ceremony](https://linear.app/opentourai/issue/OPE-582) · [Customer-owner confirmation](https://linear.app/opentourai/issue/OPE-583)

## The operator prepares the files to sign

On a checkout of the reviewed release, stage the project's frozen `opentour-cell` Python environment before the offline ceremony. The following standard command creates a private directory and a blank manifest with all nine role labels. For the four-key public rehearsal, use the scoped template above. Fill the remaining fields and place the corresponding DER files in that directory.

```sh
.venv/bin/python tools/pilot_ceremony.py template public-inputs
```

| Field | Value |
| --- | --- |
| `registry_id` | The agreed operator registry identifier |
| `engagement_id` | The agreed public EVE rehearsal engagement ID |
| `issued_at`, `not_after` | The approved current validity window, both UTC timestamps in `YYYY-MM-DDTHH:MM:SS.mmmZ` format |
| `consent_purposes` | The owner-approved subset of `opentour.pilot.engagement-grant.v1`, `opentour.pilot.routing-policy.v1` and `opentour.pilot.spend-mandate.v1` |
| `fingerprints` | A JSON object with the template's filename stems as keys and their independently confirmed, lowercase SHA-256 values |

For example, the `root-primary` entry holds the fingerprint for `root-primary.der`. The owner can see the exact consent purposes before signing. A consent scope describes the records the owner may later co-sign. The engagement grant, routing policy and paid mandate have their own separate approval and signing steps.

```sh
.venv/bin/python tools/pilot_ceremony.py prepare public-inputs prepared
```

Review `prepared/pilot-registry-root.json` for the root keys in the chosen profile. Review `prepared/issuer-registry.transcript.json` for the other issuer keys and their permitted purposes. Review `prepared/customer-enrolment.transcript.json` with the customer owner, including the engagement, owner public key, consent purposes and expiry. Record the root-pin file's SHA-256 in the private ceremony record for independent release review.

## Signatures for enrollment and role qualification

Create a private directory named `detached`. Give each holder the exact transcript bytes and corresponding output filename from the table. The holder checks the reviewed file hash and signs on their own device.

| Holder | `TRANSCRIPT` | `SIGNATURE` |
| --- | --- | --- |
| Operator root primary | `prepared/issuer-registry.transcript.json` | `detached/registry-root.sig` |
| Engagement owner | `prepared/customer-enrolment.transcript.json` | `detached/enrolment-owner.sig` |
| Operator custodian primary | `prepared/customer-enrolment.transcript.json` | `detached/enrolment-custodian.sig` |
| Independent evaluator primary | `prepared/evaluator-sentinel.transcript.json` | `detached/evaluator-sentinel.sig` |
| Benchmark auditor primary | `prepared/auditor-sentinel.transcript.json` | `detached/auditor-sentinel.sig` |

For a PIV token, use the following command with only that holder's token connected. It prompts for the PIN and hashes the original transcript once. A device keystore must produce a DER-encoded ECDSA signature over the same transcript with SHA-256. [Yubico PIV signing](https://developers.yubico.com/yubico-piv-tool/Actions/signing.html)

```sh
yubico-piv-tool -a verify-pin --sign -s 9c -A ECCP256 -H SHA256 -i "$TRANSCRIPT" -o "$SIGNATURE"
```

The operator uses the first three detached signatures to assemble the two setup envelopes. The last two signatures go in separate qualification envelopes. Those transcripts bind the ceremony and the engagement and contain no model, result, candidate or release decision. Choose an unused output directory for each invocation.

```sh
.venv/bin/python tools/pilot_ceremony.py assemble public-inputs prepared detached public-handoff
.venv/bin/python tools/pilot_ceremony.py assemble-witness public-inputs prepared detached witness
```

Hand back `public-handoff/pilot-registry-root.json` and its independently confirmed SHA-256, `pilot-issuer-registry.json`, `pilot-customer-enrolment.json` and the dated private ceremony record. Give the engagement owner their signed copy. Keep custody details in the private installation record. Private keys and PINs remain with their holders.

The platform custodian independently reviews the public root pin, compiles its SHA-256 into the verified worker and delivers that release. The installer stages the two signed files and passes the independently confirmed SHA-256 of `owner.der` on first start. The fingerprint of `owner.der` and the digest of `pilot-registry-root.json` identify different inputs. Training and release then require their own Slack decisions inside the signed scope. [First-start procedure](../integrations/worker-host/README.md) · [Signing contract](https://linear.app/opentourai/issue/OPE-566)

## Witness the four hardware roles

Use a separate qualification installation of that approved, root-pinned worker. Run the existing first-start procedure there using the assembled registry, enrollment and independently confirmed owner fingerprint. Preserve its successful enrollment receipt and kit identity. This establishes the positive custodian and owner check for `opentour.pilot.customer-enrolment.v1`. When `PilotVerifier` below opens the signed registry, it establishes the root check for `opentour.pilot.issuer-registry.v1`. The evaluator signs `opentour.pilot.independent-verdict.v1`. The auditor signs `opentour.pilot.benchmark-audit.v1`.

From a private qualification directory that contains the two assembled directories, run the following as the qualification worker's service user. Set `QUALIFIED_KIT` to its verified release directory and `QUALIFIED_PYTHON` to its pinned worker environment's Python. The installed verifier uses its own root and anti-rollback store. It checks the two same-purpose assessor signatures and requires all four cross-purpose checks to return exactly `purpose_mismatch`.

```sh
"$QUALIFIED_PYTHON" -I -B - "$QUALIFIED_KIT/opentour-slack.pyz" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from opentour_cell.pilot import signed_records as s
from opentour_journal.crypto import sha256, transcript
from opentour_journal.models import strict_json

registry = Path("public-handoff/pilot-issuer-registry.json").read_bytes()
enrolment = Path("public-handoff/pilot-customer-enrolment.json").read_bytes()
evaluator = Path("witness/evaluator-sentinel.json").read_bytes()
auditor = Path("witness/auditor-sentinel.json").read_bytes()
verifier = s.PilotVerifier(registry)
registration = strict_json(registry)["payload"]
enrol = strict_json(enrolment)["payload"]
expected = {
    "kind": "opentour.pilot.key-ceremony-sentinel.v1",
    "registry_transcript_sha256": sha256(transcript(s.REGISTRY_PURPOSE, registration)),
    "enrolment_transcript_sha256": sha256(transcript(s.ENROLMENT_PURPOSE, enrol)),
    **{field: enrol[field] for field in ("engagement_id", "issued_at", "not_after")},
}
for record, purpose in [(evaluator, s.VERDICT_PURPOSE), (auditor, s.BENCHMARK_AUDIT_PURPOSE)]:
    if verifier.verify(record, purpose) != expected:
        raise SystemExit("qualification payload mismatch")
for record, wrong in [(registry, s.VERDICT_PURPOSE), (enrolment, s.VERDICT_PURPOSE),
                      (evaluator, s.BENCHMARK_AUDIT_PURPOSE), (auditor, s.VERDICT_PURPOSE)]:
    try:
        verifier.verify(record, wrong)
    except s.PilotRecordRefused as error:
        if error.code != "purpose_mismatch":
            raise
    else:
        raise SystemExit("wrong purpose accepted")
print("registry and assessor signatures verified, four wrong purposes refused")
PY
```

Match the assembled enrollment and registry hashes to the exact inputs used at first start. Keep the command result, first-start receipt, hashes of the four signed envelopes and the dated device/custody record together. These are hardware-ceremony evidence only after the named holders have signed on their devices and the witness has observed the qualified run.
