# HMC

A control panel for a small server at home. From one web page you install apps, sign in to all of
them, back them up, keep them up to date and see whether anything is wrong.

It is for a household that wants its own calendar, photos, documents or family tree on its own
machine, without learning to run a server. The person who sets it up types two commands once.
Everybody else opens one address in a browser or in the phone app.

![The home page of HMC: a grid of apps with a drawn icon each, and a tile to add another](docs/images/main.png)

## What you get

- **One sign-in** for every app, with a passphrase or a passkey. You decide who may open which app.
- **An App Store** with the HM apps and tested products such as Vaultwarden, Grafana and Ollama.
- **Automatic updates** at night, taken back when an update fails.
- **Backups** of every app, a second copy outside the house, and a restore on a new machine.
- **One light** that says whether something needs attention, and why.
- **Sending files**: drop a file in HMC and it goes to the app that wants that kind of file.
- **Search** in every app from one box.
- **Access from outside** through a Cloudflare tunnel, if you want it. No port opens on the router.
- **AI where you allow it**: on your own machine or with your own key, with a monthly limit.

## Install

You need a Linux machine that you can give to HMC, with 4 cores, 16 GB of memory and 250 GB of disk to
start. It runs openSUSE Leap 16, Fedora, Rocky Linux or RHEL 10, Debian 13 or Ubuntu 26.04.

Install Podman 5 with the system's package manager. Then, as root in an empty folder:

```sh
export HMC_IMAGE=ghcr.io/labmk/hmc:v$(curl -fsSL https://raw.githubusercontent.com/labmk/HMC/main/VERSION | tr -d .)
podman run --rm $HMC_IMAGE tar -C /app/install -c . | tar -x
python3 hmc-setup
```

`hmc-setup` asks its questions one page at a time and says at the end which address to open.
[Your first hour with HMC](docs/start.md) goes through each step.

## Limits

- One machine. HMC does not spread apps over several servers.
- It needs the whole ports 80 and 443 of that machine, and systemd. It is not made for Docker,
  Kubernetes, a NAS or Windows.
- HMC runs on Linux amd64 and arm64. The App Store checks ARM availability for HM apps.
- The pages are in English, German and Russian.
- Without Cloudflare, HMC makes its own certificate, and each browser warns until you trust it.

## Documentation

- [Your first hour](docs/start.md): install, sign in, first app, first backup
- [Using HMC](docs/user.md): for everybody in the household
- [Administration](docs/admin.md): people, apps, backups, access, AI, devices
- [When something does not work](docs/troubleshooting.md)
- [Settings and words](docs/reference.md)
- [Running the server](docs/operations.md), [how it is built](docs/architecture.md),
  [development](docs/development.md), [changes](CHANGELOG.md)
- [Report a security problem](SECURITY.md), [contribute](CONTRIBUTING.md)

MIT licence, see [LICENSE](LICENSE). Others' work: [third-party notices](THIRD-PARTY.md).

Made with AI, directed by a human: [AI declaration](AI-DECLARATION.md).
