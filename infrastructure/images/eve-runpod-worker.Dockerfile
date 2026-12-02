FROM ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85 AS uv

FROM ghcr.io/kevon-dot/opentour-eve-trainer@sha256:26a17d2e452b033d9323559f26d1b243da51a1c7525068aec1f0d96f4a9c1fb7 AS trainer
FROM trainer AS sdk
USER root
COPY --from=uv /uv /usr/local/bin/uv
COPY infrastructure/images/eve-runpod-sdk-amd64.lock /tmp/eve-runpod-sdk-amd64.lock
RUN uv --no-config venv --python /opt/python/bin/python3.12 /opt/opentour-sdk \
 && UV_OFFLINE=0 uv --no-config pip sync --python /opt/opentour-sdk/bin/python --no-cache \
      --require-hashes --only-binary :all: --index-url https://pypi.org/simple \
      /tmp/eve-runpod-sdk-amd64.lock \
 && uv --no-config pip check --python /opt/opentour-sdk/bin/python

FROM trainer AS worker
USER root
# The queue supervisor owns network access. Only its child runs the trainer,
# using the original interpreter and a separately checked UID/device policy.
COPY --from=sdk /opt/opentour-sdk /opt/opentour-sdk
COPY infrastructure/__init__.py infrastructure/runpod_startup_worker.py infrastructure/runpod_startup_client.py \
     infrastructure/eve_runpod_launcher.py infrastructure/eve_cpu_launcher.py \
     /opt/opentour-sdk/lib/python3.12/site-packages/infrastructure/
WORKDIR /opt
ENTRYPOINT ["/opt/opentour-sdk/bin/python", "-I", "-B", "-u", "-m", "infrastructure.runpod_startup_worker"]
CMD []
