# Prepare the public EVE training reservation

Run this entry as the installed worker OS user on the private training-only rehearsal. The worker
kit pins the `public-eve-rehearsal-training-issuers` root. The selected owner must have the current
private Slack scope and enrolled `public-eve-training-once` standing mandate. A current watching
scan must match the admitted intake's native source receipt. An unsigned preview gives no compute
or training authority.

Use the pinned worker Python and the installed zipapp. Set the paths and scope to the values
already approved for the private site.

```sh
"$OPENTOUR_WORKER_PYTHON" -I -B "$OPENTOUR_WORKER_KIT/opentour-slack.pyz" \
  eve-reservation prepare --directory "$OPENTOUR_WORKER_DIRECTORY" \
  --organization "$OPENTOUR_ORGANIZATION" --workspace "$OPENTOUR_SLACK_WORKSPACE" \
  --channel "$OPENTOUR_SLACK_CHANNEL" --owner "$OPENTOUR_SLACK_OWNER" \
  --draft "$OPENTOUR_PRIVATE_REVIEW_DIRECTORY/eve-reservation-draft.json"
```

The input must be a regular owner-only JSON file under an owner-only directory. Set
`schema_version` to `opentour.pilot.eve-reservation-draft.v1`. The remaining fields are below.

| Fields | Source |
| --- | --- |
| `intake_revision` | Hash of the admitted, training-authorized intake for the current native watch snapshot. |
| `development_sha256`, `protected_sha256` | Exact development and membership files from the [host input handoff](pilot-eve-worker.md), staged in the worker's private `eve-host-inputs` directory, with each filename its SHA-256 plus `.json`. |
| `incumbent_ref`, `benchmark_ref`, `baseline_ref` | Current approved version identifiers for the frozen benchmark and its baseline. |
| `evaluation_id`, `evaluation_revision`, `recipe` | Trusted development residual receipt and its exact native fixed-step recipe. Use the dispatch recipe fields and integer zero for `min_improvement`. |
| `grant_revision`, `license_ref`, `capability_receipt_ref` | Current authorized connector grant, license and observed-capability references. |
| `host_ref`, `region`, `credential_ref`, `image_id` | Verified local EVE host, region, opaque runtime identity and sha256 image identity from the approved host preflight. The owner-private `eve-registry.json` registration binds the exact host and model route. |
| `issued_at`, `not_after`, `starts_at`, `deadline` | Exact signing window as UTC datetime strings and exact host window as whole epoch seconds. |
| `max_cents`, `hourly_cents`, `max_rows` | Approved all-in USD ceiling, hourly price in cents and row limit. The ceiling is at most 1,000 cents and the cumulative worker window is at most 14,400 seconds. |

The command reads the existing watcher without creating or repairing scan state. It rehashes the
private trainer files and checks that their case, family and prompt
references do not overlap the protected split. It derives the native plan, reservation and
dispatch intent identity. It writes one unsigned `eve-reservation-spend-request.json` beside the
draft. To review a changed intent, use a fresh owner-only review directory. An unchanged replay
returns the same plan reference. No fit is reserved by preparation.

The owner and custodian independently verify the current host price, source evidence, recipe and
request before issuing the exact native spend envelope `eve-spend-mandate.json`. The installed
`reserve` action uses the same inputs. It holds without an installed admission port.

## Install the current-run admission port

The installer must connect the current authorized OPE-417 evaluation and OPE-506 observed model
connector before enabling `reserve`. The worker-owned entry receives a trusted factory for the
prepared native request. The factory returns an `Admission` with a `ResidualBinding` derived
from the verified OPE-562 result. This binding pins the intake and authority revisions, source
and scan generation, residual evaluation revision, development and protected file hashes, host
and trainer image. A missing or mismatched binding holds the reservation.

The same factory provides an OPE-418 `FitDispatcher` with the same site's
`MandateFitLedger`, an `EligibilitySource` backed by the verified current EVE development
residual, a scoped `AdmittedSnapshot` projection of current source, evidence and documentation
revisions, and the qualified `Preflight` connector and grant lookup. The eligibility source must
expose the actual native `fit_eligible` receipt, including its exact model, recipe and capability
reference, and recheck eligibility against the current snapshot and mandate. Connector evidence
must identify the exact qualified EVE host, model and recipe and return a current enforceable
all-in estimate within the independently signed bound.

The existing EVE capture and assessment output is labelled generated. It establishes a
development handoff and a measured-output shape. An unsigned assessment, a self-digest or a
caller-supplied claim cannot supply the current production admission port. With that port
configured, reservation publishes a sealed plan through the native producer and reuses the
checked reserve-only path. Its plan install allows initial publication and an identical retry.
A different existing sealed plan stays intact and holds the new admission. A stable operation
key yields the same native reservation while its authority is current. The separate private
**Approve and train** action remains the only start path for this installed worker.
