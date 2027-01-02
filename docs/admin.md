# Administration

Tasks for the person who looks after HMC. Everything here is behind the cog at the top right:
**People**, **Apps**, **Settings** and **System**. [First install](start.md) comes before this page.

The search in the cog's menu finds a setting by its name, on every page and in the apps' own
menus. What each word and level means is in [reference.md](reference.md).

## People

### Add a person

1. Open **People › Add a person**.
2. Enter a username and a display name.
3. Tick **Administrator** only for somebody who may change the server. Tick **Does not sign in**
   for a child.
4. Tap **Add**. Their passphrase is shown once. Give it to them.
5. Open the person's row and set the level for each app: off, user or admin.

HMChatOps and Files act on the server itself, so only administrators can be given them.

### Give a person a new passphrase

Open the person's row in **People** and tap **Generate passphrase**, or type one under
**Set passphrase**. **Disable** stops them signing in and keeps their data.

### Fill in a person's profile

**Manage profile** on the person's row sets birth date, full name and the rest, also for a child.
Apps that sort by age read the birth date from there.

## Apps

### Install an app

1. Open **Apps › App Store** and choose an app.
2. Read what the page asks for. A field without a value is needed unless it says optional.
3. Tap **Install** and wait for the end of the progress.
4. Open **People** and give the app to those who need it. HMC administrators have it already.

### Install a second copy of an app

A second copy has its own data, backup and people, for example one photo library per person.

1. Open the installed app's page in the App Store and tap **Install another**.
2. Enter an **Instance name**. It becomes part of the address.
3. Enter a **Display name**, or leave it empty for "HMTree · Anna".

An update of one copy can update the others too, one after another. The first that fails stops the
rest.

### Update, restart or stop an app

Open **Apps**, the app, then **Status and update**. The memory limit and the logs are on the same page.

### Update everything automatically

1. Open **System › Version and updates**.
2. Set the time window.
3. Switch off the apps you want to update yourself.

HMC installs minor and patch releases during the update window and rolls back failed updates.
Review major releases manually. Some third-party catalogue entries follow the latest release,
including major versions. See the [update policy](operations.md).

### Remove an app

Open the app's page, **Redeploy and uninstall**. HMC makes a last snapshot and keeps the data.
Installing the app again under the same name brings it back.

### Change an app's settings

Open the app's page under **Apps**, then **Settings**. Help appears beside the setting it describes.
Check or clear a box and choose **Save**. A saved checked box shows who checked it and when.

### Manage files on the server

The **Files** app in the App Store shows folders of the server to administrators. Its settings add
more folders, one per line as a name and a path, such as `Photos /data/pics`. A new folder appears
after the app's next update. System folders are never offered.

## Backup

### Back up an app

1. Install **Backups (zerobyte)** from the App Store once.
2. Open the app's page, **Backup**, and tap **Back up with zerobyte**.
3. Change the time under **Change schedule**, if you want.

On a fresh install, the first enrollment creates a local repository and adds a schedule for
HMC’s own snapshots and keys. **Last copy** and **Next copy** show whether backups work. **Back up now** makes one at once.

### Keep a second copy outside the house

1. Open **System › Backup**.
2. Connect a target: Google Drive, S3-compatible storage, an SFTP server or MEGA.
3. Tick the backups to copy.

For Google Drive you make a Google client first. **How to make a Google client** on the same page has
the steps.

### Keep what a restore needs

A backup alone is not enough. Keep these four outside the house, for example in a password manager:

- the secrets key, the file `/root/hmc-secrets-key.backup` from the installation;
- the recovery code, from **System › Passphrases and recovery › Make a new recovery code**;
- the access data of the second copy;
- the restic password. zerobyte offers it as a download at its first sign-in, and it opens every copy.

### Restore on a new machine

1. [Install HMC](start.md) up to the page that asks for the administrator, and leave the setup.
2. Open `<your address>/_hmc/setup/restore`.
3. Choose a snapshot, or upload one, and enter the secrets key.
4. Tap **Restore**. People, settings and the list of apps are back. Sign in and answer the pages about
   this host. The last one lists the apps that wait for their data.
5. Install **Backups (zerobyte)** from the App Store.
6. Open **System › Backup**, connect the second copy with its access data and the restic password.
7. Open each waiting app in the App Store and tap **Install**. Its data is put back before its first
   start, and its people, its display name and its deployment settings are the old ones. Home lists what
   is still missing; **Do not bring it back** takes an app off that list.
8. Turn on the backup of each app again. The new host has made no backup yet.

Check afterwards:

- **An address of the old host** in an app's **Deployment settings**, for example the one of the AI engine.
- **A public name**: retire it and publish it again, so the tunnel ends on this host.
- **A password an app keeps sealed itself**, for example of a mailbox: the app asks for it again.
- **Host folders, devices and shared model folders** are not taken over. Set them again where an app needs one.
- **UniFi**: restore the controller's own backup file in its setup page.

A copy on Google Drive is opened by zerobyte itself, not by HMC, so an app's data does not come back
from it on its own. Use one of the other three targets for a copy that has to rebuild the house.

## Access

### Open HMC to the internet

Run the setup again and choose `cloudflare`, as in [the first hour](start.md#2-decide-how-people-reach-it).
Everybody signs in again after that, and passkeys are made again.

### Give one app its own address

**System › Web access** shows every app with its name at home, its public name and the networks that may
reach it. The map at the top draws the way from the internet to each app: a solid green line is open
to every address, a dashed amber one only to the ranges below the app. Tap an app's name to change it.

### Let a program use HMC

1. Open **System › API tokens** and make a token.
2. Tick only the scopes the program needs.
3. Copy the token. It is shown once.

[Agents and the ops API](operations.md#agents-and-the-ops-api) describes the address and the tools.

## Files and rules

### Send a kind of file to an app

An app that sorts its items into kinds, such as statement or invoice, lets you link a kind to
another app.

1. Make the link in the app that holds the items.
2. Open **Routing**. The link is listed as "Set in" and the app's name, and it is **Trying**: it shows
   what it would copy and copies nothing.
3. When the list looks right, tap **Start copying**. The rule is now **Live**.
4. Tap **Copy existing** to send what was there before.

**Stop** pauses a rule. Removing the link in the app removes the rule and keeps the copies.

### Take copies back or send them again

**Copies now** under a rule counts what it copied. Tap a number to see those copies in **Activity**.
There **Undo** takes one back, **↻ Copy to** and the app's name sends one more time, and **Undo all** and
**↻ Copy all again** do so for everything the filters match. Copying again needs a Live rule.

### Let HMC recognise files by itself

**Advanced: scored rules** on the Routing page adds a rule that judges each file. **Measure** sets how
sure it must be, **Start copying** makes it Live. Mark a mistake as **Wrong**: the copy is undone, and
too many of them pause the rule. A file its app has not read yet is checked again for a day.

### Match names in documents to people

An app that finds names in its items lists them under the app's name, **Persons**. For each new name choose:

- **Add to household (no sign-in)**: a new person who cannot sign in until you allow it;
- **Same as**: the name belongs to somebody already there;
- **Not a person**: the name is dropped and stays dropped. **Undo** brings it back.

## Artificial intelligence

### Choose which model does what

1. For a provider's models, enter its key under **Settings › AI tokens**. OpenAI, Anthropic and Google work.
   For models on your own machine, install **Ollama** from the App Store.
2. Open **Settings › Models** and choose **Automatic** or a model for each purpose, or choose a tier for all.

**Automatic** keeps a purpose on the cheapest model that passed the test, from the providers whose key is
set. It changes the model by itself when a test result, a price or a key changes, and leaves a model before
its provider ends it. With **Local only** it takes only models on this server. The name under the choice is
the model in use.

- The test has two kinds. An app that reads bank, card and depot statements gets the model that passed on
  those; every other app the one that passed on letters, invoices and the like.
- A tier puts the purposes it gives to a provider on Automatic. A model picked by hand stays until
  Automatic is chosen. One app can have its own choice, Automatic included.

Under **Ladder**, a document is read on Basic first and read again on Advanced and Best only when the
answer is not usable. Off ends the ladder there.

**Review the catalogue** in the same place recommends a model per function: the cheapest with at least 95%
right on invented jobs with known answers and no unusable answer. **Stronger** appears when a tested model
did better. OpenAI and Anthropic models are tested once for every HMC, and the results arrive with the
**Model feed**, at no cost to the household. Only providers whose key is set are recommended. With the feed
off, no cloud model gets a new result.

The button asks the household's cloud model for changes to the catalogue and tests local models on this
server, once a function uses them or is local only. A local result is kept for 90 days. Nothing changes
until **Apply**. A purpose on Automatic follows the results; any other choice stays with the administrator.

### Limit what it costs

Each provider's card in **Settings › AI tokens** has a monthly limit. HMC stops using the provider
when the limit is reached and tells you before, when this week's pace will pass it.
**Spend per month** shows the last months and this month per app. An app that calls its provider
itself is not counted.

## Messages and errors

### Get a message when something breaks

1. Open **Settings › Notifications**.
2. Enter a Telegram bot token and chat, and set the quiet hours.
3. Tap **Send test**.

**Phones** on the same page sends the same to administrators' iPhones. It needs an Apple push key.

### Read logs and new errors

**Logs (Loki)** in the App Store keeps every app's log for 30 days, readable in Grafana.
With it, **System › Observability** can explain new errors: what broke, the likely cause and a fix.
**Scan schedule** switches this on and sets a monthly limit. **Dismiss** a report that is noise.

## Devices

### Install HMTv on an LG TV

1. On the TV, install LG's Developer Mode app, sign in and switch on **Key Server**.
2. In HMC open **System › TVs and radio** and add the TV: address, the passphrase the TV shows, and whose
   screen it is.
3. Upload the HMTv package once and tap **Install HMTv**. It starts already paired.

Developer mode ends after some time unless you extend it on the TV. Then install again.

### Set the alarm of an HMRadio

Enter the radio's address once under **System › TVs and radio**. **Alarm** then sets time, days, station and
volume. With no day ticked it rings once.

## Run a demo

A demo is an HMC that anyone may try. Choose **demo** on the first page of the setup; only the
administrator's passphrase is asked, every app is installed for you.

- Three people exist and nobody can be added: `admin`, `demo1` and `demo2`.
- `demo1` and `demo2` sign in with `demo@hmc`. The sign-in page says so.
- Every night at 03:00 the apps, data and settings go back to the start state.

Do not put real data into a demo, and give it a machine of its own.

### Change when it is reset

1. Open **System › Demo**.
2. Choose how often, from every hour to every day, and the time.
3. Tap **Save**.

### Change what a reset brings back

1. Set the demo up as visitors should find it.
2. Open **System › Demo** and tap **Keep the current state as the start state**.

HMC is down for some minutes while it keeps or resets. Your passphrase and the reset times stay.
**Reset now** starts over at once.

## Test the speed

**System › Load tests** has two tests. **Load run** opens your apps as a test person and says whether they
answer fast enough; make that person first, not as an administrator. **Inflow run** loads throwaway
copies of the apps for up to three hours and names what gave way first. Neither changes your data.
