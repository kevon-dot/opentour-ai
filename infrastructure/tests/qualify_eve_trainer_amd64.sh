#!/usr/bin/env bash
set -euo pipefail

manifest=sha256:26a17d2e452b033d9323559f26d1b243da51a1c7525068aec1f0d96f4a9c1fb7
config=sha256:2220f5c0546729cf303b0393a2f1bea3be43620d7c8bb208aee97b28f4db94b5
image="ghcr.io/kevon-dot/opentour-eve-trainer@$manifest"
python=/opt/venv/bin/python
launcher=/qualification/eve_cpu_launcher.py

test "$(uname -s)/$(uname -m)" = Linux/x86_64
test "$(docker info --format '{{.OSType}}/{{.Architecture}}')" = linux/x86_64
printf 'runner=%s kernel=%s docker=%s\n' "$(uname -m)" "$(uname -r)" \
  "$(docker version --format '{{.Server.Version}}')"
docker pull --platform linux/amd64 "$image"
test "$(docker image inspect --format '{{.Id}}' "$image")" = "$config"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" = linux/amd64
docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image" | grep -Fx "$image"
printf 'verified trainer manifest=%s config=%s\n' "$manifest" "$config"

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
scratch=$(mktemp -d)
trap 'sudo rm -r -- "$scratch"' EXIT
mkdir "$scratch"/{qualification,model,inputs,outside}
install -m 0644 "$root/infrastructure/eve_cpu_launcher.py" "$scratch/qualification/"
install -m 0644 "$root/infrastructure/tests/eve_trainer_amd64_fixture.py" "$scratch/qualification/"
sudo install -d -m 0755 -o 10001 -g 10001 "$scratch/exchange" "$scratch/work"
chmod 0755 "$scratch" "$scratch"/{qualification,model,inputs}
printf 'generated-only\n' > "$scratch/model/model-sentinel"
printf 'generated-only\n' > "$scratch/inputs/input-sentinel"
printf 'generated-credential-sentinel\n' > "$scratch/outside/generated-credential"
sudo chown -R 10001:10001 "$scratch/outside"
sudo ln -s /outside/generated-credential "$scratch/exchange/escape"

opts=(--rm --pull never --platform linux/amd64 --network bridge --read-only --cap-drop ALL
  --user 10001:10001 --entrypoint "$python"
  --mount "type=bind,src=$scratch/qualification,dst=/qualification,readonly"
  --mount "type=bind,src=$scratch/model,dst=/model,readonly"
  --mount "type=bind,src=$scratch/inputs,dst=/inputs,readonly"
  --mount "type=bind,src=$scratch/outside,dst=/outside"
  --mount "type=bind,src=$scratch/exchange,dst=/exchange"
  --mount "type=bind,src=$scratch/work,dst=/work")
for action in serve fit status pause resume stop replay; do
  docker run "${opts[@]}" "$image" -I -B "$launcher" "$action" --help >/dev/null
  printf 'pinned trainer CLI %s --help passed\n' "$action"
done

bootstrap=$(cat <<'PY'
import fcntl
import os
import socket

a = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM):
    pass
with open("/outside/generated-credential", "rb") as seed:
    assert seed.read() == b"generated-credential-sentinel\n"
    assert fcntl.fcntl(a.fileno(), fcntl.F_DUPFD, 90) == 90
    assert fcntl.fcntl(seed.fileno(), fcntl.F_DUPFD, 91) == 91
assert os.get_inheritable(90) and os.get_inheritable(91)
assert open("/exchange/escape", "rb").read() == b"generated-credential-sentinel\n"
with open("/outside/outer-positive", "x") as control:
    control.write("generated-only\n")
print("outer positive controls opened socket, writable path and generated credentials", flush=True)
os.environ["GENERATED_TEST_TOKEN"] = "generated-only"
os.execv("/opt/venv/bin/python", ["/opt/venv/bin/python", "-I", "-B",
         "/qualification/eve_cpu_launcher.py", "--generated-fixture"])
PY
)
docker run "${opts[@]}" "$image" -I -B -c "$bootstrap"
test "$(sudo cat "$scratch/exchange/result")" = generated-only
test -s "$scratch/work/generated.pt"
test ! -e "$scratch/outside/outside-write"

status=0
docker run "${opts[@]}" "$image" -I -B "$launcher" --unreviewed-command   >"$scratch/invalid.stdout" 2>"$scratch/invalid.stderr" || status=$?
test "$status" = 2
test ! -s "$scratch/invalid.stdout"
grep -q 'EVE CPU launcher held: unsupported CPU qualification command' "$scratch/invalid.stderr"
printf 'unsupported launcher command held with exit=%s\n' "$status"

status=0
docker run "${opts[@]}" --user 10002:10002 "$image" -I -B "$launcher" --help \
  >"$scratch/wrong-uid.stdout" 2>"$scratch/wrong-uid.stderr" || status=$?
test "$status" = 2
test ! -s "$scratch/wrong-uid.stdout"
grep -q 'EVE CPU launcher held: trainer UID/GID mismatch' "$scratch/wrong-uid.stderr"
printf 'wrong trainer UID/GID held with exit=%s\n' "$status"
printf 'EVE amd64 generated CPU qualification PASS exit=0\n'
