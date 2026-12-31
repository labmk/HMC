# HMC

**A self-hosted platform for your family’s apps and data.**

Run a shared calendar, organise photos and documents, or plan a trip on your own Linux server.
Each person signs in through a browser or the [iOS](https://github.com/labmk/hmobile)
or [Android](https://github.com/labmk/hmdroid) client and sees the apps you’ve shared with them.

![HMC dashboard with installed apps and the option to add another](docs/images/main.png)

## Choose your apps

Open the **App Store** to install household apps or third-party services such as Vaultwarden,
Grafana and Ollama. You can grant access to each app separately.

| Application | What you can do |
|---|---|
| [HMArchive](https://github.com/labmk/hmarchivist) | File letters and search the text of scanned documents. |
| [HMFin](https://github.com/labmk/hmfin) | Forecast spending and prepare German tax figures. |
| [HMbi](https://github.com/labmk/hmbi) | Turn school letters into family calendar events. |
| [HMTrip](https://github.com/labmk/hmtrip) | Keep bookings and boarding passes with your itinerary. |
| [HMedia](https://github.com/labmk/hmedia) | Browse family photos in HMFoto or collect memes in HMeme. |
| [HMTree](https://github.com/labmk/hmtree) | Trace relationships across generations. |
| [HMNews](https://github.com/labmk/hmnews) | Compare coverage of a story across publications. |
| [HMCards](https://github.com/labmk/hmcards) | Identify trading cards and track collections. |
| [HMGames](https://github.com/labmk/hmgames) | Play puzzles and arcade games in the browser. |
| [HMChatOps](https://github.com/labmk/HMChatOps) | Check server health and manage apps from Telegram. |

## Manage your server

- Sign in with a passphrase or passkey. Search across apps and route uploaded files by type.
- Check **Attention** for problems and follow the links to the affected services.
- Schedule local backups. For an [off-site copy](docs/admin.md#keep-a-second-copy-outside-the-house),
  connect an external destination and select the backups to copy.
- Schedule minor and patch updates for HMC and participating apps. See the
  [update and rollback policies](docs/operations.md#updates) for recovery and third-party exceptions.
- Enable remote access through a Cloudflare Tunnel without opening router ports.
- Choose local or hosted AI models for specific tasks and set monthly spending limits.

## Install

On an Apple silicon Mac, [run HMC in a Debian virtual machine](docs/apple-silicon.md).
On a dedicated x86-64 or ARM64 Linux machine, start with four cores, 16 GB of memory and
250 GB of storage. Supported distributions include openSUSE Leap 16, Fedora, Rocky Linux or RHEL 10, Debian 13 or Ubuntu 26.04.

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
- HMC requires systemd and exclusive use of ports 80 and 443. It is not made for Docker,
  Kubernetes, a NAS or Windows.
- HMC runs on Linux amd64 and arm64. The App Store checks ARM availability for HM apps.
- The pages are in English, German and Russian.
- Without Cloudflare, HMC makes its own certificate, and each browser warns until you trust it.

## Documentation

- [Your first hour](docs/start.md): install, sign in, first app, first backup
- [Using HMC](docs/user.md): for everybody in the household
- [Administration](docs/admin.md): people, apps, backups, access, AI, devices
- [When something does not work](docs/troubleshooting.md)
- [Settings and terminology](docs/reference.md)
- [Running the server](docs/operations.md), [how it is built](docs/architecture.md),
  [development](docs/development.md), [changes](CHANGELOG.md)
- [Report a security problem](SECURITY.md), [contribute](CONTRIBUTING.md)

MIT licence, see [LICENSE](LICENSE). Others' work: [third-party notices](THIRD-PARTY.md).

Made with AI, directed by a human: [AI declaration](AI-DECLARATION.md).
