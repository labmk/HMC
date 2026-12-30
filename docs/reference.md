# Settings and terminology

## Where things are

| Place | What is there |
|---|---|
| Initial, top right | Routing, Photo sync, Account, Info |
| Cog › People | Add people, levels per app, passphrases, profiles |
| Cog › Apps | Installed apps, App Store, links to other pages |
| Cog › Settings | Household, AI tokens, Models, Notifications, Routing |
| Cog › System | The machine, backup, access, records, load tests |

## The pages under System

| Page | What it does |
|---|---|
| Version and updates | HMC's version, automatic updates and their time window |
| Host | The machine: load, memory, restart |
| Backup | Backups of the system and the copy outside the house |
| Space | Disk use and the solution size |
| Observability | Metrics, dashboards, new errors |
| Web Tunnels | Cloudflare tunnels of the apps |
| Web access | Names and allowed networks per app |
| Host policy | What HMC may change on the machine, behind a passphrase of its own |
| Passphrases and recovery | The recovery code |
| API tokens | Access for programs |
| TVs and radio | HMTv on LG TVs, the alarm of an HMRadio |
| File manager | Folders of the server |
| Audit | Who changed what and when |
| Diagnostic reports | Reports the phone apps sent |
| Defaults and declarations | The setup as a document, for a rebuild |
| Modules | Which optional parts of HMC are on |
| Load tests | Load run and inflow run |

## Levels

| Level | Meaning |
|---|---|
| off | The app is not on the person's home page and does not open |
| user | The person uses the app |
| admin | The person also changes the app's own settings |
| Administrator of HMC | Everything on this server |

## The light

| Colour | Meaning |
|---|---|
| Green | Nothing to do |
| Yellow | Something waits for a person |
| Red | Something is broken |

## States of a rule

| State | Meaning |
|---|---|
| Trying | Shows what it would copy, copies nothing |
| Live | Copies |

## Sizes

The solution size in **System › Space** sets each app's memory limit. The table with people, photos
and hardware per size is in [operations.md](operations.md#sizing).

## Command line

| Command | What it does |
|---|---|
| `python3 hmc-setup` | The installer, page by page. A second run repairs or changes the access |
| `python3 hmc-setup --answers answers.json` | The same from a file |
| `hmc-install --image <image> --origin <address> --dry-run` | Prints what an installation would do |

| Variable | What it does |
|---|---|
| `HMC_IMAGE` | Fills in the image page of `hmc-setup` |
| `HMC_REGISTRY_TOKEN` | Read token for a private registry |
| `HMC_CF_TOKEN` | Cloudflare token |

## Addresses

| Address | What it is |
|---|---|
| `/_hmc/` | Home |
| `/_hmc/login` | Sign in |
| `/_hmc/setup` | First administrator, only until there is one |
| `/_hmc/setup/restore` | Restore, only until there is an administrator |
| `/_hmc/recover` | Recovery code |
| `/_hmc/mcp` | For AI agents, with an API token |

## Words

| Word | Meaning |
|---|---|
| Instance | One copy of an app, with its own data and people |
| Receipt | The record of one file you sent |
| Rule | Sends one kind of item from an app to another |
| Snapshot | A consistent copy an app makes of its data before a backup |
| Secrets key | Opens the passwords and keys HMC stores |
| Recovery code | Brings back an administrator when nobody can sign in |
| Host agent | The small service that alone changes the machine, from a fixed list of actions |
