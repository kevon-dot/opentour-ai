# Infrastructure boundary

Versioned CloudFormation and policy/installation tests are implemented by their assigned platform issues. Local dependency setup does not provision cloud resources. Both customer-controlled and OpenTour-managed modes remain in scope; neither is qualified by this bootstrap.

## Independent rental cutoff

The Runpod cutoff lives on a persistent Linux controller outside the GPU Pod. Before
using it, qualify that controller's boot, time synchronization, network access, and
provider credential for listing, reading and terminating the rental. Arrange host
monitoring for an unhealthy service or failed deletion. Provider outages can delay
termination. Verify the final bill separately.

Install `runpod_cutoff.py` under `/opt/opentour/` and the supplied
`systemd/opentour-runpod-cutoff.service` under `/etc/systemd/system/`. Create the
system user and group `opentour-cutoff`. Mount the scoped key from the controller's secret
store at `/etc/opentour/runpod-cutoff.key` with root-only access. Enable and start the
unit with systemd. The unit creates its private state directory.

Run the following subcommands as the service user with
`python3 /opt/opentour/runpod_cutoff.py --state /var/lib/opentour-runpod-cutoff`.

1. Use `arm --cap-cents N --all-in-cents-per-hour R --max-seconds T` with the
   authorized limit and a rounded-up price covering GPU, disk and any applicable taxes.
   Use an immediate-admission Pod with Pod-local storage. Queued creates and separately
   billed persistent resources require different lifecycle controls.
2. Once the independent service has successfully read the account inventory, `binding`
   emits a one-use Pod name, environment marker and absolute Unix cutoff. Pass the
   name and marker in exactly one create request. A lost reply must be reconciled by
   the watcher. The deadline reserves three minutes for deletion and confirmation.
3. Monitor the service journal for binding, termination and verified disappearance.
   Preserve required artifacts off the Pod in advance. The service retains the bound
   ID and verifies absence in both the individual lookup and inventory. Keep its
   credential and state available through final confirmation and usage reconciliation.

This service cannot provision a Pod, train a model or issue a release.
