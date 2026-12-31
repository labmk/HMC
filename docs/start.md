# Your first hour with HMC

At the end of this page HMC runs, you are signed in, one app is installed and it has a backup.

## 1. Prepare the machine

On an Apple silicon Mac, [prepare a Debian VM](apple-silicon.md) and run the Linux steps inside it.

1. Install one of these on it, a server version without a desktop is enough: openSUSE Leap 16,
   Fedora, Rocky Linux 10, Debian 13 or Ubuntu 26.04.
2. Give it a fixed address in your router.
3. Check that no web server runs on it. HMC needs ports 80 and 443.
4. Open a terminal on it and become root, for example with `sudo -i`.
5. Install Podman, the program that runs the apps:

| System | Command |
|---|---|
| openSUSE | `zypper install podman python3-curses curl` |
| Fedora, Rocky Linux, RHEL | `dnf install podman python3 curl` |
| Debian, Ubuntu | `apt update && apt install podman python3 curl` |

`podman --version` must say 5 or newer.

## 2. Decide how people reach it

| Choice | Who can open HMC | What you need |
|---|---|---|
| `local` | Devices in your home network | A name that leads to this machine at home, for example a DNS entry in your router |
| `cloudflare` | Anyone on the internet who can sign in | A domain at Cloudflare and an API token |

With `local`, browsers warn about the certificate until you trust it. With `cloudflare` they do not,
and nothing is opened on your router. You can change the choice later by running the setup again.

For `cloudflare`, make the token first: in the Cloudflare dashboard open **My Profile › API Tokens**
and create a custom token with *Account, Cloudflare Tunnel, Edit*, *Zone, DNS, Edit* and
*Zone, Zone, Read*. HMC uses it once and does not keep it.

## 3. Run the setup

In an empty folder, as root:

```sh
export HMC_IMAGE=ghcr.io/labmk/hmc:v$(curl -fsSL https://raw.githubusercontent.com/labmk/HMC/main/VERSION | tr -d .)
podman run --rm $HMC_IMAGE tar -C /app/install -c . | tar -x
python3 hmc-setup
```

The setup shows one page per question. Enter goes on, Esc goes back. These need an answer:

1. **Production or demo**: leave **production** for a home. **demo** is for showing HMC to others, see
   [Run a demo](admin.md#run-a-demo); it cannot be turned into a production HMC later.
2. **Data root**: where HMC keeps everything. Leave `/srv/hm` unless your data disk is elsewhere.
3. **Registry and image**: already filled in. Leave the token empty.
4. **Origin**: the choice from step 2, and the full address, for example `https://hmc.example.org`.
5. **Preflight**: what the setup is about to do. Nothing has changed until you press Enter here.
   The next step takes some minutes.
6. **Secrets key**: copy the file it names into your password manager. Without it, stored passwords
   cannot be opened after a restore on another machine.
7. **Administrator**: your name for signing in, and a passphrase of 12 characters or more.
8. **Recovery code**: shown once. Write it down. It lets you in when the passphrase is lost.

All other pages can stay empty. Each one is also in HMC, under **Settings** or **System**.

The last page is a summary with the address to open.

## 4. Sign in

1. Open the address from the summary in a browser.
2. If the browser warns about the certificate, continue. This happens with `local` only.
3. Enter your name and passphrase.

On the home page, check the status indicator at the top right. If it shows a number,
tap it to see which problems need your attention.

## 5. Install the first app

1. On the home page tap **Add an app**.
2. Choose an app, for example **hmgames**, which needs no settings.
3. Tap **Install**. The page shows the progress.
4. Go back to the home page. The app has a tile. Tap it: you are signed in already.

If an app needs something from you first, its page says what.

## 6. Make the first backup

1. On the home page tap **Add an app**, choose **Backups (zerobyte)** and tap **Install**.
2. Tap the cog, then **Apps**, then your app, then **Backup**.
3. Tap **Back up with zerobyte**. The app now has a daily schedule.
4. Tap **Back up now**. After a moment, **Last copy** shows the time and the result.

This copy is on the same machine. Add
[a second copy outside the house](admin.md#keep-a-second-copy-outside-the-house) soon.

## What next

- [Add the other people of your household](admin.md#add-a-person)
- [What everybody can do with HMC](user.md)
- [Something did not work](troubleshooting.md)
