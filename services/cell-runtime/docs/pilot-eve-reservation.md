# Prepare the public EVE training reservation

Run this entry as the installed worker OS user on the private training-only rehearsal. The worker
kit pins the `public-eve-rehearsal-training-issuers` root. The selected owner must have the current
private Slack scope and enrolled `public-eve-training-once` standing mandate. A current watching
scan must match the admitted intake's native source receipt. The native grant must authorize
training through the proposed deadline. The verifier establishes recurrence from the observed
paired EVE residual before reservation. An unsigned preview gives no compute or training
authority.

Use the pinned worker Python and the installed zipapp. Set the paths and scope to the values
already approved for the private site.

## Stage the exact fit inputs

After the canonical capture and paired review, put `operator-review-draft.json` in the owner-only
proof directory beside `manifest.json`, `request.json`, `capture.json`, and
`development-judgments.json`. The draft contains the exact `request_sha256` and `capture_digest`
and a `reviews` array. Record each frozen development case once using `case_id`, `baseline`,
`simple_repair`, and `failure_family`. The outcome values are `correct_answer`,
`correct_abstention`, `serious_error`, `inappropriate_refusal`, and `unresolved`. Supply a
reviewed `failure_family` only where both arms produced a serious error. Leave it null otherwise.

```sh
"$OPENTOUR_WORKER_PYTHON" -I -B "$OPENTOUR_WORKER_KIT/opentour-slack.pyz" \
  eve-fit-inputs --directory "$OPENTOUR_WORKER_DIRECTORY" \
  --organization "$OPENTOUR_ORGANIZATION" --workspace "$OPENTOUR_SLACK_WORKSPACE" \
  --channel "$OPENTOUR_SLACK_CHANNEL" --owner "$OPENTOUR_SLACK_OWNER" \
  --handoff-dir "$OPENTOUR_PRIVATE_PROOF_DIRECTORY" \
  --intake-revision "$OPENTOUR_INTAKE_REVISION" --manifest-digest "$OPENTOUR_MANIFEST_DIGEST" \
  --max-new-tokens "$OPENTOUR_CAPTURE_MAX_NEW_TOKENS"
```

Use the same intake, manifest and token limit as the canonical capture request. The command
stages only the eligible recurring development rows and the frozen held-out fingerprints. It
returns the two file digests and development row count. The owner and custodian use the digests
to sign the operator review and protected membership separately. The unsigned draft and staged
files carry no approval or compute authority.

## Prepare the spend request

```sh
"$OPENTOUR_WORKER_PYTHON" -I -B "$OPENTOUR_WORKER_KIT/opentour-slack.pyz" \
  eve-reservation prepare --directory "$OPENTOUR_WORKER_DIRECTORY" \
  --organization "$OPENTOUR_ORGANIZATION" --workspace "$OPENTOUR_SLACK_WORKSPACE" \
  --channel "$OPENTOUR_SLACK_CHANNEL" --owner "$OPENTOUR_SLACK_OWNER" \
  --draft "$OPENTOUR_PRIVATE_REVIEW_DIRECTORY/eve-reservation-draft.json" \
  --proof-directory "$OPENTOUR_PRIVATE_PROOF_DIRECTORY"
```

The input must be a regular owner-only JSON file under an owner-only directory. Set
`schema_version` to `opentour.pilot.eve-reservation-draft.v1`. The remaining fields are below.

| Fields | Source |
| --- | --- |
| `intake_revision` | Hash of the admitted, training-authorized intake for the current native watch snapshot. |
| `development_sha256`, `protected_sha256` | Exact development and membership digests returned by `eve-fit-inputs`. Their private files in `eve-host-inputs` are named by SHA-256 plus `.json`. |
| `incumbent_ref`, `benchmark_ref`, `baseline_ref` | Current approved version identifiers for the frozen benchmark and its baseline. |
| `evaluation_id`, `evaluation_revision`, `recipe` | Trusted development residual receipt and its exact native fixed-step recipe. With `--proof-directory`, `evaluation_revision` may be omitted. A supplied value must match the verified revision. Use integer zero for `min_improvement`. |
| `grant_revision`, `license_ref`, `capability_receipt_ref` | Current authorized connector grant, license and observed-capability references. |
| `host_ref`, `region`, `credential_ref`, `image_id` | Verified local EVE host, region, opaque runtime identity and sha256 image identity from the approved host preflight. The owner-private `eve-registry.json` registration binds the exact host and model route. |
| `issued_at`, `not_after`, `starts_at`, `deadline` | Exact signing window as UTC datetime strings and exact host window as whole epoch seconds. |
| `max_cents`, `hourly_cents`, `max_rows` | Approved all-in USD ceiling, hourly price in cents and row limit. The ceiling is at most 1,000 cents and the cumulative worker window is at most 14,400 seconds. |

Prepare verifies the signed operator review, canonical capture request and exact current
intake lineage and returns their evaluation revision. It needs the manifest, request, capture,
development judgments and signed review listed below. The separately signed host price and
protected-membership attestation are required at reserve. Prepare reads the existing watcher
without creating or repairing scan state. It rehashes the
private trainer files and checks that their case, family and prompt
references do not overlap the protected split. It derives the native plan, reservation and
dispatch intent identity. It writes one unsigned `eve-reservation-spend-request.json` beside the
draft. To review a changed intent, use a fresh owner-only review directory. An unchanged replay
returns the same plan reference. No fit is reserved by preparation.

The owner and custodian independently verify the current host price, source evidence, recipe and
request before issuing the exact native spend envelope `eve-spend-mandate.json`. The installed
`reserve` action uses the same inputs. It holds without an installed admission port.

## Reserve the verified proposal

Use the same installed worker kit and its pinned Python environment. The kit bundles the
prefit verifier and its wire contracts. Keep the evidence files in an owner-only handoff
directory. Prepare can run before the signed live proofs are available.

```sh
"$OPENTOUR_WORKER_PYTHON" -I -B "$OPENTOUR_WORKER_KIT/opentour-slack.pyz" \
  eve-reservation reserve --directory "$OPENTOUR_WORKER_DIRECTORY" \
  --organization "$OPENTOUR_ORGANIZATION" --workspace "$OPENTOUR_SLACK_WORKSPACE" \
  --channel "$OPENTOUR_SLACK_CHANNEL" --owner "$OPENTOUR_SLACK_OWNER" \
  --draft "$OPENTOUR_PRIVATE_REVIEW_DIRECTORY/eve-reservation-draft.json" \
  --proof-directory "$OPENTOUR_PRIVATE_PROOF_DIRECTORY"
```

| Proof | Source |
| --- | --- |
| `manifest.json`, `request.json`, `capture.json`, `development-judgments.json` | Current frozen public benchmark, canonical native capture request, exact real pinned-model output, and independently reviewed development judgments. |
| `eve-public-operator-review.json` | Owner and custodian native grant with subtype `eve_public_prefit_residual`. It signs the current watching intake, capture, reviews and exact trainer file hashes. |
| `eve-public-protected-membership.json` | Owner and custodian native grant with subtype `eve_public_protected_membership`. It attests that the protected fingerprints came from the frozen held-out prompts. Include exactly `profile_version`, `kind`, `tenant`, `engagement_id`, `workspace`, `channel`, `reviewer`, `workflow`, `mandate_id`, `issued_at`, `not_after`, `intake_revision`, `authority_revision`, `source_snapshot`, `scan_generation`, `manifest_digest`, `heldout_content_digest`, and `protected_sha256`. |
| `eve-public-training-host.json` | Owner and custodian native grant with subtype `eve_public_training_host`. It signs the exact fit intent, current scope, and precharge observation detailed below. |

The host grant uses the same scope and timestamps as the membership grant. Its remaining
fields are `fit_intent_digest` and an `observation` object:

- Provider identity and expiry include `project`, `zone`, `instance_id` (provider's decimal ID
  string), `host_ref` (`gce-` plus that ID), `status`, `provisioning_model`, `machine_type`,
  `service_accounts`, `ssh_host_sha256`, `termination_action`, `provider_created_at`,
  `provider_deadline`, and `observed_at`. The VM must be running with a single A100 80 GB,
  an independently verified SSH host key, a provider DELETE deadline, and no attached service
  account. The three provider times are whole epoch seconds.
- Use `SPOT` for the existing Spot proof. Use `FLEX_START` only for the approved standalone
  `us-central1-a` fallback. Only that observation also carries a `flex` object. Include exactly
  `request_id` (the original lowercase canonical UUID v4), `request_sha256` (the exact insert
  body hash, 64 lowercase hexadecimal characters), `operation_name` (the original provider
  `operation-…` name), and `target_instance_id` (the same decimal string as `instance_id`).
  Include integer `submitted_at`, `first_started_at`, `last_started_at`, `queue_seconds`,
  `max_run_seconds`, and `cleanup_deadline`. The timestamps use epoch seconds. The queue is
  600 seconds and the runtime is 7,800 seconds. The instance must first start at or after
  provider creation and by 720 seconds after submission. Creation must be at or after
  submission. The latest start must equal the first start, and observation must follow that
  start. Use the observed provider DELETE deadline. It may fall as early as submission plus
  7,800 seconds and must fall no later than the actual first start plus 7,800 seconds.
  Confirm the original operation and runtime readback before signing. A queued VM supplies no
  fit authority. [Flex-start VM request](https://docs.cloud.google.com/compute/docs/instances/create-flex-start-vm)
- Host readback includes `gpu_model`, `gpu_memory_mib`, `driver`, `cuda`, `free_disk_bytes`,
  `model_revision`, `model_sha256`, `tokenizer_sha256`, `template_sha256`,
  `image_manifest_sha256`, `image_id` (image config digest), `network_isolated`,
  `model_readonly`, and `trainer_ready`.
- The exact proposal and current capture bind `starts_at`, `deadline`, `max_cents`,
  `hourly_cents`, `max_rows`, `steps`, `estimated_all_in_cents`,
  `capability_receipt_ref`, `capture_witness_sha256`, `capture_digest`,
  `benchmark_manifest_digest`, and `request_sha256`. The estimate includes the entire
  provider-billed interval and storage inside the approved ceiling. For Flex-start the cleanup
  deadline is submission plus 8,820 seconds. Price the entire interval from submission through
  that deadline, including the existing teardown margin. Stop runtime authority at the earlier
  provider or fit deadline. The signed host, protected-membership, and operator-review windows
  cover the proposed reservation deadline. The controller owns cleanup and final provider
  readback. [OPE-565 host contract](https://linear.app/opentourai/issue/OPE-565)

The verifier resolves a current eligible residual, its exact fixed-step recipe, and the
observed model route. It checks the proof commitments and current source under the native
reservation transaction. A missing, stale, changed or unverified proof holds the action. A
successful reservation can only seal the first plan or replay an identical plan and reservation.
The command returns a reservation reference. Slack checks the same committed intake's current
training authority before it offers or claims the pending reservation. The existing
**Approve and train** action starts the separately approved run. Actual optimizer progress, checkpoint recovery,
independent scoring, and provider billing are evidenced by the real pilot.
