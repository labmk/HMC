# Run HMC on an Apple silicon Mac

HMC runs in a Debian ARM64 virtual machine managed by [Lima](https://lima-vm.io/). The
VM runs the same installer and images as a Linux server. Use a Mac that can give the
VM the [resources for your household](operations.md#sizing) and still run macOS.
Keep it on power and on a trusted network.

## Set up the Mac and the virtual machine

1. Reserve the Mac's LAN address in your router. Add a local DNS record such as
   `hmc.home.arpa` that points to that address. Use `lsof -nP -iTCP:443 -sTCP:LISTEN`
   on the Mac to check that HTTPS is available.
2. Install Lima with `brew install lima`. Download the
   [Debian VM configuration](../install/macos/lima.yaml) as `lima.yaml`.
3. Run this from the directory with `lima.yaml`:

   ```sh
   limactl start --name=hmc lima.yaml
   limactl shell hmc
   ```

   The VM uses Apple Virtualization and never mounts the Mac's home directory.
   The configuration forwards HTTPS only. Lima listens on all Mac interfaces because
   macOS restricts unprivileged HTTPS forwarding to a wildcard address. Use this
   profile on a trusted network, with inbound HTTPS limited to the household and no
   HTTPS forwarding on the router. App, database and management ports stay inside
   the guest.
4. [Install HMC](start.md#3-run-the-setup) inside the VM. First run `sudo -i` and
   `apt update && apt install podman python3 curl`. Choose **production**, **local**,
   the default data root, and the HTTPS address from step 1. Keep the secrets key
   and recovery code as described in [Administration](admin.md#keep-what-a-restore-needs).
5. From a second device on the network, open the HTTPS address and sign in. The
   local installer makes a self-signed certificate. Verify it before trusting it.
   To see the public certificate's fingerprint on the Mac, run:

   ```sh
   limactl shell hmc sudo openssl x509 -in /srv/hm/cnfg/pods/traefik/certs/origin.crt \
     -noout -fingerprint -sha256
   ```

   In the App Store install **HMTree** and **HMTrip**, then open both tiles. Use the same
   HTTPS address on every device. For remote access, use the
   [Cloudflare setup](start.md#2-decide-how-people-reach-it) inside the VM and omit the
   HTTPS forwarding rule from the Lima configuration.

## Keep it running

- In the Mac's Energy settings, prevent automatic sleep when on power. A sleeping
  Mac cannot serve requests. A Mac laptop needs to stay open unless set up to run
  with the lid closed. Enable restart after power failure where the Mac offers it.
- To start the VM at system boot, stop it and register Lima's boot service as the
  account that owns the VM. macOS asks for administrator authorization.

  ```sh
  limactl stop hmc
  limactl autostart enable --condition=boot hmc
  launchctl print system/io.lima-vm.daemon.hmc
  ```

  [Lima's boot service](https://lima-vm.io/docs/usage/autostart/) runs the VM under
  its owner without a desktop session. With FileVault, someone may need to unlock
  the disk after a cold boot before macOS can start services. Keep FileVault enabled.
  Restart the Mac and check that another device can sign in and open both apps
  again, before relying on the Mac as the household server.
- When the service is enabled, use `limactl autostart disable hmc`
  before a planned stop. Check `limactl list` and `limactl shell hmc sudo systemctl status hmc-traefik` if the server
  does not come back. If the LAN address changes, update the local DNS record.
- Check free space on the Mac as well as inside the VM. Lima grows the guest disk
  as it is used. HMC's space warnings report the filesystem inside the guest.

## Back up and rebuild

The guest disk holds `/srv/hm` and survives stopping or restarting the VM. Deleting
or replacing the VM removes that copy.

1. Install **Backups (zerobyte)** from the HMC App Store and wait for it to start.
2. In the Debian guest, run `sudo bash macos/hmc-backup-bridge` from the directory
   where you extracted the HMC installer. The bridge gives the backup service
   access to HMC's authenticated snapshot hooks. Its socket binds to the guest's
   Podman interface and starts with the backup service.
3. Set up [app backups](admin.md#back-up-an-app) and an
   [off-site copy](admin.md#keep-a-second-copy-outside-the-house) with a target outside the Mac.
   Keep the restore credentials separately. Check that the off-site copy includes HMC,
   HMTree and HMTrip, then try a restore before relying on it.

For a rebuild, make a final backup, stop the old VM and keep its disk until the restored
copy passes its checks. Create a new VM from the configuration, keeping the household's
HTTPS address. Follow [Restore on a new machine](admin.md#restore-on-a-new-machine)
for HMC and the apps. For a rehearsal use another address and keep the restored instance
off the household network. A local install makes a new certificate after a fresh install.

## Run models on the Mac

For optional local AI, run [Ollama on macOS](https://docs.ollama.com/macos) so it can
use the Mac's GPU. Leave Ollama on its default loopback address. Enable guest access to Mac loopback services only for a trusted VM. Leave port `11434`
out of the Mac's forwarding rules. With the VM stopped, open `limactl edit hmc` and set
`networkOpts.hostLoopback: true`, then start it again.

1. In macOS, start Ollama and download the models you want. If Ollama starts at login,
   model requests are unavailable until that account signs in after a restart.
2. Verify the guest can see the model list:

   ```sh
   limactl shell hmc curl --fail http://host.lima.internal:11434/api/tags
   ```

3. Under **Settings › AI tokens**, set **Ollama endpoint** to `http://host.lima.internal:11434`, then select the
   models in **Settings › Models**. Run a model check in HMC to verify that its container
   can reach Ollama as well as the guest.
