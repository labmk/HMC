# HMC runtime. Slim Debian with python: the same base hmtrip ships, so one
# runtime is patched, not two. No curl: the kube probe is an exec of python.
FROM docker.io/library/python:3.13-slim-trixie

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# Take the distribution's security fixes at build time: the slim base lags,
# and trivy on :v040 found 84 HIGH + 3 CRITICAL OS findings, all with fixes
# already published (docs/architecture.md).
# openssh-client: HMC installs HMTv on a TV over its developer mode (app/webos.py).
RUN apt-get update && apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends openssh-client && \
    rm -rf /var/lib/apt/lists/*

# cryptography: Ed25519 signing of hm-access/1 (app/tokens.py). Never the
# kit's pure-Python reference, which is not constant-time.
# pyyaml: the catalogue and the backup tool read YAML (app/catalogue.py, app/services.py; safe_load only).
# webauthn: passkeys at sign-in (app/passkeys.py), pinned to the version hmedia runs; pure Python
# over the cryptography already here.
# Installed from the lock, exact versions with hashes: names resolved at build time gave two
# different images from one commit on two days (requirements.lock says how to update it).
COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock && \
    pip uninstall -y -q pip && rm -rf /usr/local/lib/python3.13/ensurepip
# pip is gone after this line on purpose: the runtime never installs anything,
# and pip's own vendored msgpack/setuptools were the image's only HIGH python
# findings (docs/architecture.md).

# The version travels with the code (hmkit guardrails §8b): 0.4.0 -> :v040.
COPY VERSION LICENSE THIRD-PARTY.md /app/
COPY app/ ./app/
COPY docs/architecture.md ./docs/architecture.md
# HMC#258: the sizing table is read at every apply.
# Failed-job recovery wrappers use the installed services, never a host checkout.
COPY tests/load/loadrun.py ./tests/load/loadrun.py
COPY catalogue/ ./catalogue/
# The gate tools and the contract, pinned (vendor/hmkit/PIN). HMC runs them at
# enroll and at every recheck; they are stdlib-only python.
COPY vendor/ ./vendor/
# The host agent ships in the same image (docs/architecture.md): one image, one
# version, so the agent and HMC can never come from different releases. Nothing in
# the container runs it; the host copies it out and runs it with its own python3,
# because it must reach root's podman (hm tools/hmc-agent-install).
COPY agent/ ./agent/
# The installer for a new host (docs/architecture.md): taken out with
# `podman run --rm <image> cat /app/install/hmc-install`, run there as root.
COPY install/ ./install/

RUN mkdir -p /data && chown 10144:10144 /data
USER 10144:10144
EXPOSE 8000
# Trusted proxies are the peers that really arrive (hmkit accounts.md): Traefik as
# the podman bridge gateway, the tunnel sidecar on localhost. An ENV default, not a
# CLI flag, so a deployment adds its own peer: with Traefik and HMC on host network
# (homesrv, 2026-10-06) Traefik arrives as the host's LAN address, and a flag would
# have made every WAN user one address to the sign-in throttle.
ENV FORWARDED_ALLOW_IPS="10.89.0.1,127.0.0.1"
CMD ["uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
