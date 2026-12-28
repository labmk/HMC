# When something does not work

Each heading is what you see. For a problem that is not here, open an issue as described in
[CONTRIBUTING.md](../CONTRIBUTING.md).

## During the installation

### "run as root"

Become root first with `sudo -i`, then run the command again.

### "podman >= 5 needed"

The system's own Podman is too old. Use one of the systems in
[the first hour](start.md#1-prepare-the-machine).

### "port 80 is in use" or "port 443 is in use"

Another web server runs on the machine. `ss -ltnp 'sport = :80'` names it. Stop and remove it, or
use another machine.

### The image cannot be pulled

Compare the image name with the one in the [README](../README.md#install). A tag is needed, and `latest`
does not exist. If the name is right, check the machine's internet connection with
`curl -I https://ghcr.io`.

### The setup's screen does not open on openSUSE

Python's screen module is missing: `zypper install python3-curses`.

### Cloudflare: the token or the name is refused

- The token needs all three permissions from [the first hour](start.md#2-decide-how-people-reach-it).
- The name must be in a domain that is in your Cloudflare account.
- A name that already has a DNS record is refused. Delete the record at Cloudflare or use another name.

### HMC did not become healthy

Run these two and read the last lines:

```sh
runuser -u hmc -- journalctl --user -u hmc -n 50
journalctl -u hmc-traefik -n 50
```

Then run `python3 hmc-setup` again. It repairs what is there and keeps your data.

## Opening HMC

### The browser warns about the certificate

This is normal with `local` access. HMC made the certificate itself. Continue once per browser, or
use `cloudflare` access, which needs no exception.

### The address does not open

1. Is the machine on? `systemctl status hmc-traefik` must say `active`.
2. With `local`: the name must lead to the machine. `ping hmc.example.org` shows which address it finds.
   Add the name in your router, and use the home network.
3. With `cloudflare`: `journalctl -u hmc-cloudflared -n 20` shows whether the tunnel is connected.
4. Another firewall than firewalld must let ports 80 and 443 in.

### No administrator can sign in

1. Open `<your address>/_hmc/recover`.
2. Enter the recovery code, a username and a new passphrase.
3. Store the new recovery code. The old one no longer works.

Without a recovery code there is no way in. Restore a backup on a fresh installation.

### A passkey no longer works

A passkey belongs to one address. After a change of address sign in with the passphrase and add the
passkey again under **Account**.

## Apps

### The light is yellow or red

Tap it. Each row says what is wrong, and its link opens the page where it is put right. The row goes away
by itself once the cause is gone.

### An app does not start or an update failed

1. Open the app's page, **Status and update**. The last operation shows its reason.
2. Read the logs on the same page.
3. Tap **Restart**.

A failed update puts the earlier version back, so the app usually still runs.

### An app is not on somebody's home page

Set the person's level for that app under **People**.

### An app is stopped again and again

It may need more memory than its limit. Raise the limit under **Status and update**, or choose a larger size
under **System › Space**.

### A file went to the wrong app

Open **Routing** in the account menu, find the file and tap **Undo**. Then send it again and choose
the app yourself.

### "Last copy" shows an error

Read the reason on the app's **Backup** page. The usual ones are a full disk (**System › Space**) and a
second copy whose access has ended (**System › Backup**, connect the target again).
