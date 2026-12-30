#!/usr/bin/env bash
set -euo pipefail

arch=${1:?expected Debian architecture}
image=${2:?expected HMC image tag}
case "$arch" in
  amd64) machine_flags=(); qemu=qemu-system-x86_64 ;;
  arm64) machine_flags=(-machine virt -bios /usr/share/qemu-efi-aarch64/QEMU_EFI.fd); qemu=qemu-system-aarch64 ;;
  *) exit 2 ;;
esac
work=$(mktemp -d)
cleanup() {
  if [[ -f "$work/vm.pid" ]]; then sudo kill "$(sudo cat "$work/vm.pid")" 2>/dev/null || true; fi
}
trap cleanup EXIT
cd "$work"
image_url=https://cloud.debian.org/images/cloud/trixie/latest
image_name=debian-13-genericcloud-$arch.qcow2
curl -fsSL --retry 3 "$image_url/$image_name" -o "$image_name"
curl -fsSL --retry 3 "$image_url/SHA512SUMS" -o SHA512SUMS
sha512sum --check --ignore-missing SHA512SUMS | grep -Fx "$image_name: OK"

ssh-keygen -q -t ed25519 -N '' -f key
{
  cat <<'CLOUD'
#cloud-config
hostname: hmc-install-check
users:
  - name: hmtest
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    shell: /bin/bash
    ssh_authorized_keys:
CLOUD
  printf '      - %s\n' "$(cat key.pub)"
  printf 'ssh_pwauth: false\n'
} > user-data
printf 'instance-id: hmc-install-check\nlocal-hostname: hmc-install-check\n' > meta-data
cloud-localds seed.iso user-data meta-data
qemu-img create -q -f qcow2 -F qcow2 -b "$work/$image_name" disk.qcow2 40G
if sudo test -c /dev/kvm; then
  acceleration=(-accel kvm -cpu host)
else
  acceleration=(-accel tcg,thread=multi -cpu max)
fi
# The guest boots from its disk. The ARM runner has no optional iPXE ROM.
sudo "$qemu" "${machine_flags[@]}" "${acceleration[@]}" -smp 4 -m 12288 \
  -drive file=disk.qcow2,if=virtio -drive file=seed.iso,if=virtio,format=raw \
  -netdev user,id=network,hostfwd=tcp:127.0.0.1:2222-:22 -device virtio-net-pci,netdev=network,rombar=0,romfile= \
  -display none -serial file:console.log -daemonize -pidfile vm.pid
ssh_vm=(ssh -p 2222 -i "$work/key" -o BatchMode=yes -o ConnectTimeout=3
  -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$work/known_hosts" hmtest@127.0.0.1)
for attempt in $(seq 1 80); do
  if "${ssh_vm[@]}" true 2>/dev/null; then break; fi
  if [[ $attempt == 80 ]]; then tail -n 20 console.log; exit 1; fi
  sleep 3
done
"${ssh_vm[@]}" 'cloud-init status --wait >/dev/null; . /etc/os-release; printf "%s\n" "$PRETTY_NAME"'
"${ssh_vm[@]}" bash -se -- "$arch" "$image" <<'GUEST'
set -eu
arch=$1
image=$2
test "$(dpkg --print-architecture)" = "$arch"
printf 'Debian package architecture: %s (%s)\n' "$arch" "$(uname -m)"
sudo apt-get -qq update
sudo DEBIAN_FRONTEND=noninteractive apt-get -qq install -y podman passt uidmap dbus-user-session python3 curl openssl iproute2 >packages.log 2>&1 || { tail -n 12 packages.log; exit 1; }
podman --version
sudo ip route add prohibit 10.0.0.0/8
sudo ip route add prohibit 172.16.0.0/12
sudo ip route add prohibit 192.168.0.0/16
for attempt in $(seq 1 36); do
  if sudo podman pull "$image" >hmc-pull.log 2>&1; then break; fi
  if [[ "$attempt" == 36 ]]; then tail -n 10 hmc-pull.log; exit 1; fi
  sleep 10
done
test "$(sudo podman image inspect --format '{{.Architecture}}' "$image")" = "$arch"
mkdir install
sudo podman run --rm "$image" tar -C /app/install -c . | tar -x -C install
umask 077
openssl rand -hex 20 > passphrase
python3 - "$image" <<'PY'
import json
from pathlib import Path
import sys
doc = {"image": sys.argv[1], "access": "local", "origin": "https://hmc.install-check.test",
       "root": "/srv/hm", "admin": {"handle": "admin", "display": "Test Admin",
       "passphrase": Path("passphrase").read_text().strip()}, "modules": [],
       "household": {"language": "en", "timezone": "UTC", "theme": "auto"}}
Path("answers.json").write_text(json.dumps(doc))
PY
if ! sudo python3 install/hmc-setup --answers answers.json >setup.log 2>setup.err; then
  grep -Ei 'refused|failed|does not answer|answered|error|must|need' setup.err | tail -n 12 || true
  exit 1
fi
printf 'Installed HMC from %s without registry credentials\n' "$image"
url=https://hmc.install-check.test
http=(curl -ksS --connect-timeout 5 --max-time 25 --resolve hmc.install-check.test:443:127.0.0.1)
"${http[@]}" --fail "$url/_hmc/healthz" >/dev/null
login_code=$(tr -d '\n' <passphrase | "${http[@]}" -c cookies -d user=admin --data-urlencode passphrase@- \
    -H "Origin: $url" -o /dev/null -w '%{http_code}' "$url/_hmc/login")
test "$login_code" = 303
app_uid=$(id -u hmapps)
app_podman() {
  (cd /; sudo -H -u hmapps env "XDG_RUNTIME_DIR=/run/user/$app_uid" podman "$@")
}
for app in hmtree hmtrip; do
  "${http[@]}" --fail -b cookies "$url/_hmc/registry/catalogue/$app" >app-store.html
  grep -q "/_hmc/registry/catalogue/$app/install" app-store.html
  install_code=$("${http[@]}" -b cookies -H "Origin: $url" -d "name=$app"       -o /dev/null -w '%{http_code}' "$url/_hmc/registry/catalogue/$app/install")
  test "$install_code" = 303
  for attempt in $(seq 1 90); do
    audit=$(sudo python3 -c 'import sqlite3,sys; c=sqlite3.connect("file:/srv/hm/data/hmc/hmc.sqlite?mode=ro", uri=True); row=c.execute("SELECT detail FROM audit WHERE action=? AND target=? ORDER BY id DESC LIMIT 1", ("setup-app", sys.argv[1])).fetchone(); print(row[0] if row else "")' "$app")
    if [[ -n "$audit" ]]; then
      printf '%s App Store result: %s\n' "$app" "$audit"
      [[ "$audit" == *"deployed and enrolled"* && "$audit" != *"router failed"* && "$audit" != *"; access: "* ]] || exit 1
      break
    fi
    if [[ "$attempt" == 90 ]]; then printf 'No App Store result for %s\n' "$app"; exit 1; fi
    sleep 5
  done

  # The App Store assigned the app's initial role after the first login.
  login_code=$(tr -d '\n' <passphrase | "${http[@]}" -c cookies -d user=admin --data-urlencode passphrase@-     -H "Origin: $url" -o /dev/null -w '%{http_code}' "$url/_hmc/login")
  test "$login_code" = 303
  app_image=$(app_podman ps --format '{{.Image}}' | grep -m 1 -E "^ghcr\.io/labmk/$app:v")
  test "$(app_podman image inspect --format '{{.Architecture}}' "$app_image")" = "$arch"
  printf '%s runs from %s on %s\n' "$app" "$app_image" "$arch"
  # Enrolment writes the route. Give Traefik's file watcher time to load it.
  for attempt in $(seq 1 24); do
    status=$("${http[@]}" -L -b cookies -o app.html -w '%{http_code}' "$url/$app/" || true)
    if [[ "$status" == 200 ]] && grep -iq "$app" app.html; then
      printf 'Mounted %s page returned HTTP %s\n' "$app" "$status"
      break
    fi
    if [[ "$attempt" == 24 ]]; then
      printf 'Mounted %s page never became ready (last HTTP %s)\n' "$app" "$status"
      exit 1
    fi
    sleep 3
  done
done
GUEST
