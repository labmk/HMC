#!/bin/sh
# Build localhost/hmc-drill:{good,noboot,sick} for the S6 live drill
# (tests/test_ops_drill.py). Run as root. With a user name, the images are also
# copied into that user's rootless store, where a rootless deploy looks for them
# (the agent skips `pull` for localhost/, there is no registry to pull from).
#   tests/drill/build.sh [hmapps]
set -eu
here=$(dirname "$(readlink -f "$0")")
# One base, then a literal ENV layer per mode: a --build-arg used in ENV was
# served from the layer cache, giving all three tags one image (2026-10-03).
podman build -q -t localhost/hmc-drill:base -f "$here/Containerfile" "$here" >/dev/null
for m in good noboot sick; do
    printf 'FROM localhost/hmc-drill:base\nENV DRILL_MODE=%s\n' "$m" |
        podman build -q -t localhost/hmc-drill:$m -f - "$here" >/dev/null
done
if [ $# -ge 1 ]; then
    uid=$(id -u "$1")
    # --multi-image-archive: without it a docker-archive of several images
    # carries every tag on the FIRST image, so all three loaded as :good.
    podman save --multi-image-archive localhost/hmc-drill:good localhost/hmc-drill:noboot localhost/hmc-drill:sick |
        runuser -u "$1" -- env XDG_RUNTIME_DIR=/run/user/$uid podman load -q >/dev/null
fi
echo "hmc-drill: good noboot sick built${1:+, loaded for $1}"
