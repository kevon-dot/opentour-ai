"""Read one completed candidate on a GPU runner without admitting or changing a job.

The custodian installs this script and all arguments as the account's fixed OpenSSH
ForceCommand. Mount the trainer's private work directory read-only at its original
absolute path and run as its owner, with the pinned EVE trainer packages installed.
The peer requests only `candidate-receipt`. It cannot select a path or a reservation.
Stdout carries the existing candidate_manifest_sha256 field for controller reconciliation.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

from opentour_training.training.eve_host import candidate_receipt
from opentour_training.training.eve_run import ADAPTER_FILES
from opentour_training.training.eve_sft import BASE_REVISION, digest


def existing_file(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    stream = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or not os.fstatvfs(fd).f_flag & os.ST_RDONLY
    ):
        stream.close()
        raise ValueError("invalid private trainer file")
    return stream


def prepare(
    work: Path, reservation_ref: str, spec_digest: str, trainer_id: str, steps: int, deadline: int
) -> str:
    if (
        not re.fullmatch(r"fitexec-[a-f0-9]{40}", reservation_ref)
        or not re.fullmatch(r"[a-f0-9]{64}", spec_digest)
        or not re.fullmatch(r"[a-f0-9]{32}", trainer_id)
        or not 8 <= steps <= 16
        or deadline <= 0
    ):
        raise ValueError("invalid fixed reservation")
    run_ref = "eve-" + digest([reservation_ref, spec_digest])[:32]
    root = work / run_ref
    run = root / "trainer"
    candidate = root / "candidate"
    for directory in (work, root, run, candidate):
        info = directory.stat()
        if (
            directory != directory.resolve(strict=True)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or not os.statvfs(directory).f_flag & os.ST_RDONLY
        ):
            raise ValueError("unsafe runner directory")
    with ExitStack() as opened:
        # The native optimizer holds worker.lock exclusively for its lifetime.
        # A concurrent native control writes state under state.lock. Never create
        # either lock or use Run.control(), which may reconcile and write state.
        for name in ("worker.lock", "state.lock"):
            handle = opened.enter_context(existing_file(run / name))
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with existing_file(run / "state.json") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError("invalid trainer journal")
        state = json.loads(raw)
        settings = state["settings"]
        permit = settings["worker_permit"]
        if (
            state["status"] != "completed"
            or state["run_id"] != trainer_id
            or type(state["completed_steps"]) is not int
            or state["completed_steps"] != steps
            or type(settings["steps"]) is not int
            or settings["steps"] != steps
            or type(settings["deadline"]) is not int
            or settings["deadline"] != deadline
            or settings["output"] != str(candidate)
            or permit["reservation_ref"] != reservation_ref
            or permit["spec_digest"] != spec_digest
        ):
            raise ValueError("trainer terms do not match")
        for name in ("manifest.json", *ADAPTER_FILES):
            with existing_file(candidate / name) as handle:
                if name == "manifest.json" and os.fstat(handle.fileno()).st_size > 8 * 1024 * 1024:
                    raise ValueError("invalid candidate manifest")
        # Reuse the selected trainer's verifier for actual manifest and adapter bytes.
        job = {
            "reservation_ref": reservation_ref,
            "spec_digest": spec_digest,
            "spec": {"model_revision": BASE_REVISION},
            "total_steps": steps,
        }
        return candidate_receipt(candidate, job, state)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--reservation-ref", required=True)
    parser.add_argument("--spec-digest", required=True)
    parser.add_argument("--trainer-id", required=True)
    parser.add_argument("--steps", type=int, choices=range(8, 17), required=True)
    parser.add_argument("--deadline", type=int, required=True)
    args = parser.parse_args()
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "candidate-receipt":
        return 1
    try:
        checksum = prepare(**vars(args))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return 1
    print(json.dumps({"candidate_manifest_sha256": checksum}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
