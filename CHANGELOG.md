# Changes

One section per release, newest first; majors 3 and earlier are in the `the archive` repo.

## App metrics over MCP (5.06.1)

- The MCP tool `app_metrics` answers. Its route refused every API token, so the tool always said "not found".

## Automatic models (5.06.0)

- **Automatic** is a new choice per purpose and per app: the cheapest tested model from the providers whose key is set.
- A tier puts its cloud purposes on Automatic, so a new installation starts with it. Models chosen before stay.
- The model test has a second kind for bank, card and depot statements, graded on balances and totals.
- An app that declares `ai.reads: finance` (contract 2.37) gets the model that passed on statements.

## Model tests shared through the feed (5.05.0)

- Test results of cloud models come with the model feed, tested once for every HMC. A review no longer spends money on tests.
- A recommendation follows the feed every day, without running a review.
- A newer version of a model replaces the older one in a recommendation only after it passed the test.
- The review's schedule is removed. The button stays, for changes to the catalogue and for local models.

## Tested model recommendations (5.04.0)

- The catalogue review tests the models for each function on invented jobs with known answers and recommends the cheapest that passes.
- Each function has its own heading, with the share of right answers, the cost per 1000 jobs and the time per job. All results are in a fold.
- A result is kept for 90 days, so a later review tests new models only. A review spends at most $2 on tests.
- Part headings on every page are larger than the text below them.
- A model that could not be tested is listed with the reason and never recommended.

## First backup (5.03.2)

- Create local backup storage and protect HMC’s own snapshots when enrolling the first app. Use a filesystem volume with current Zerobyte.

## Newer model versions in the review (5.03.1)

- A recommendation of the catalogue review moves to the newest version of the model's line, unless that one costs more.
- The review no longer proposes a version older than one the catalogue has.
- A new installation reads the model feed from the hmmodels repository; an empty address still turns it off.

## Install on Apple silicon (5.03.0)

- Add a Debian VM configuration and a runbook for LAN access, boot startup, recovery and Mac-hosted Ollama.

## Administration (5.02.6)

- Retire the native settings and catalogue menu feeds. Settings pages and settings search remain available.

## Documentation (5.02.5)

- Shorten the architecture overview and document settings, routing, models and push in their guides.

## Diagnose Debian install checks (5.02.4)

- Include the rootless HMC service and local health probes when setup fails in a clean Debian guest.
- Use a Cortex-A72 CPU model when the ARM guest runs without hardware acceleration.
- Allow more time for App Store deployments in the emulated ARM guest and log their progress.

## Documentation (5.02.3)

- Compare household apps and check backup destinations and update policies before installation.

## Boot clean ARM verification guests (5.02.2)

- The VM install check boots from disk without requiring a network option ROM.

## Public apps in the demo (5.02.1)

- Reproduce the README launcher in Chromium with the English demo data and public App Store apps.
- ARM demo setup skips apps whose current release lacks an ARM image.

## HMC on ARM hosts (5.02.0)

- HMC releases include native Linux images for amd64 and arm64 under the same tag.
- App Store checks the image for an ARM host before installing an HM app.

## New installs take newer versions (5.01.3)

- files: 2.1.0-stable to 2.1.1-stable.
- resilio: 3.1.2.1076-1-ls271 to 3.1.2.1076-1-ls272.

## Help and checkboxes in app settings (5.01.2)

- App settings show their help and link to HTTPS addresses in it.
- Checkboxes save both states and show who checked them and when.
- Dropdowns show the app's labels for choices when supplied.

## Zerobyte always takes the latest release (5.01.1)

- A new install of zerobyte starts with 0.47.1.
- A catalogue entry can say `latest: true`: no release of that product waits for a decision, majors included.

## HMC can move to another image repository (5.01.0)

- HMC's own entry has **Image repository**: the same version from another address, with the way back if it is not healthy.
- Updates of HMC and the App Store's HM apps then come from that address.

## HMCrunchy is not offered (5.00.6)

- The App Store no longer offers HMCrunchy, which is not ready for production.

## What others can do (5.00.5)

- `CONTRIBUTING.md` says what anyone can do with the project and how a change gets in.

## Neutral documentation (5.00.4)

- The documentation says in neutral words what the app is and does.

## The AI declaration (5.00.3)

- `AI-DECLARATION.md` says what a human does and what AI does: requirements, development, testing.

## The restore drill shows both counts (5.00.2)

- `tools/hmc-testvm --house` prints a differing table with its rows on homesrv and on the VM.

## Third-party notices (5.00.1)

- Restore takes the secrets key as the whole line of the kept file, `HMC_SECRETS_KEY=` included.
- A restored HMC forgets the old host's own addresses, so apps install on a machine with another address.
- `tools/hmc-testvm --house` brings a household back on a fresh VM from its off-host copy and compares it.
- `THIRD-PARTY.md` lists every package, program, font, model and data set of others, with its licence; the image carries it.

## A new machine gets every app back with its data (5.00.0)

- After HMC is restored, the App Store installs each app it knows again, data from the off-host copy first.
- An app comes back with its name, its people, its port and its deployment settings.
- Every secret HMC keeps sealed opens again with the old secrets key, not only the AI and bot keys.
- Home and the last setup page list the apps that still wait; an admin can take one off the list.
- docs/admin.md has the whole order for a new machine and what to check afterwards.

## A demo that resets itself (4.99.0)

- The setup asks production or demo first. A demo asks for the administrator's passphrase only.
- A demo has admin, demo1 and demo2, every HM app, and cannot become a production HMC.
- The host puts it back to its start state every night, or as often as every hour.
- System, Demo: the reset times, reset now, and keep the current state as the start state.
- The off-host restore drill says why it stopped instead of ending without a word.

## Plans say what is decided (4.98.2) (4.98.2)

- The finished unification plan is out; the GitHub move is described in one place, its issue.
- The cloud vision no longer promises apps that run without HMC.

## New installs take newer versions (4.98.1)

- alloy: v1.22.0 to v1.23.0.
- ai: 0.40.24 to 0.40.25.
- podmanexporter: v2.0.0 to v2.1.0.
- ward: 1.37.5 to 1.38.0.

## Guides for people who do not know HMC yet (4.98.0)

- The README shows HMC, says what it is for and gives the exact commands to install it.
- New guides: the first hour, administration, troubleshooting, and settings and words.
- `HMC_IMAGE` fills in the image page of `hmc-setup`, so the name is typed once.
- How to report a security problem and how to contribute are written down.

## The installer sets up Cloudflare access (4.97.0)

- `hmc-setup` asks who reaches HMC: this network, or only the internet through a Cloudflare tunnel.
- It checks the Cloudflare token and the name first, then makes the tunnel and its DNS record.
- A name or tunnel already in use is refused, never taken over. The API token is not kept.
- With Cloudflare access, firewalld's ports 80 and 443 are closed again.
- A second run with another origin gives the host a certificate for the new name.
- A second run no longer writes back a secrets key copy that was moved off the host.

## The installer works under a strict umask (4.96.2)

- On a host with umask 077 HMC did not start: its user could not read its own unit. A second run repairs it.

## A public image installs without a token (4.96.1)

- `hmc-install` pulls the image first and asks for a registry token only when that fails.

## The installer brings its own prerequisites (4.96.0)

- `hmc-install` installs Podman and the other commands it needs, with zypper, dnf or apt.
- `--dry-run` names the packages and stops there on a host without them.
- Where firewalld runs, the installer opens ports 80 and 443, so other devices reach HMC.
- The certificate page of `hmc-setup` no longer offers ACME, which does not exist.

## HMChatOps is for administrators only (4.95.1)

- People shows "Administrators only" for HMChatOps on everyone who is not an HMC administrator.
- A level given to such a person before counts for nothing: no tile, no sign-in, no entry in the app.
- An administrator who loses that role loses HMChatOps at the same time.

## Push to an administrator's phone (4.95.0)

- Contract 2.35: a signed-in phone registers its push token; signing out or a new passphrase removes it.
- A new Attention item reaches administrators' phones within 30 seconds of HMC finding it, once.
- Quiet hours and the hourly limit apply. Telegram is separate: one failing does not stop the other.
- Settings, Notifications, Phones takes the Apple push key, kept only after Apple accepts it.
- Without a key nothing is sent and no phone can register.

## HMArchivist is called HMArchive (4.94.4)

- Docs, comments and test data use the app's new name. Its id stays `hmarchivist`.

## A cat on HMCards' icon (4.94.3)

- HMCards' icon shows a long-eared black cat on the card in place of the star, in both styles.

## A long address wraps in every sentence (4.94.2)

- Deployment settings: the long image address after "Changed from" ran past the right edge (HMC#768).
- The menu check opens an app with changed settings and a backup, and would have caught it.

## New installs take newer versions (4.94.1)

- mktxp: 2.1.1 to 2.2.0.
- ai: 0.40.22 to 0.40.24.

## Menus: one heading scale, no page for one thing (4.94.0)

- Every page has one heading scale, 28, 20 and 16 px, with the same room around it.
- Apps is a row per app that opens the app's page; an empty Links list shows its form.
- System has five captions; Declarations is part of Defaults, File manager is under Devices and files.
- Every page below a menu has Back to it: Audit, Web access, Routing and the App Store included.
- People: an administrators-only app is no choice for anybody else (HMC#764).
- A refused save says why through the tunnel, where Cloudflare put its own page over it (HMC#764).
- Labels and fields are 16 px on a phone, diagram lines follow their boxes, long paths wrap (HMC#768).
- `tests/browser/look_acceptance.py` checks all of this on every menu page.

## Icon style: Sketchy or Brushy (4.93.0)

- The account menu has Style: every app icon is drawn two ways, and each account picks one.
- New drawings for all HM apps, Grafana, Vaultwarden and Files, on Home, in the App Store and settings.
- The phone apps show the chosen icons too. Contract 2.34.

## Git forge 17 and its CI runner 13 (4.92.1)

- The App Store installs Git forge (Forgejo) 17.0.5 and CI runner 13.3.0, the versions this house now runs.

## HMGames in the App Store (4.92.0)

- HMGames joins the HM apps: a home screen of tiny games, ten to start with.

## Memory kills: the cause and the false alarm (4.91.1)

- Local AI keeps at most 2 GB of old prompts in memory; it kept 7 GB and was killed for it.
- A container somebody started by hand is no longer reported as broken when it meets its memory limit.
- Two sends at the same moment no longer fail with an error when both read the same event.

## HMCards in the App Store (4.91.0)

- HMCards joins the HM apps: scan a trading card, see its value, keep one collection per child.

## An automatic update never goes back (4.90.3)

- After an update by hand, the automatic one could put an older version back from a list read earlier.

## New installs take newer versions (4.90.2)

- blackbox: v0.28.0 to v0.30.0.
- podmanexporter: v1.21.2 to v2.0.0.
- bckp: v0.43.0 to v0.46.0.

## The list of held versions is one issue (4.90.1)

- Two runs close together opened the same issue twice.

## New installs follow the versions this house runs (4.90.0)

- A weekly job raises the App Store's tested versions to what runs here, once kept for a week.
- Minor and patch versions go by themselves once the checks are green.
- Major steps, 0.x minors and versions never run here are listed in one issue for a decision.
- First catch-up: prometheus v3.17.0, grafana 13.4.0, mktxp 2.1.1, nodeexporter v1.13.1, ai 0.40.22, resilio 3.1.2.1076-1-ls271, wifi 10.6.109-ls159, unpoller v5.12.0, ward 1.37.5.
- Git forge (Forgejo) names a full version, 11.0.16, so a newer one can be told from it.

## An agent can hand in the files it was given (4.89.0)

- Give the files to an agent: the new MCP tool files each one in the app and has it for reading at once.
- The app's own AI models never read such a file, and no setting has to be changed first.
- The tool answers an upload address for one file, valid ten minutes, so the bytes never pass through the model.
- The audit log names each document handed in and for whom. Contract 2.33; HMFin is the first app with it.

## The Wi-Fi controller installs with MongoDB 8.0 (4.88.1)

- A new install takes MongoDB 8.0, the newest line UniFi supports; it shipped 6.0.
- Automatic updates stay in that line. 8.2 and 8.3 are not offered as an update.
- Every listed version can still be chosen on the install page.
- An install already on a newer MongoDB keeps getting that version's updates.

## An agent can read an app's documents (4.88.0)

- The MCP server hands an agent the documents waiting in an app, so a large import needs no metered AI calls.
- Five tools: what waits, the instructions, take, submit, release. HMFin is the first app to offer them.
- An API token needs the new scope `readings` for it. No existing token has it, and it opens nothing else.
- The audit log names each document taken and submitted, never its content. Contract 2.32.

## A sentence around an AI answer costs no second call (4.87.2)

- Words before or after the JSON a model answered are dropped, instead of a stronger model being asked again.
- Settings › AI tokens says where broken JSON breaks, never what it holds.

## Status and update looks the same throughout (4.87.1)

- An app's own facts continue HMC's table with the same columns.
- Stop and Restart sit side by side, each with its word and button on one line.
- Contract is a fold like the others; its line says pass or FAIL and counts the warnings.
- It opens by itself only when the check failed.

## Settings search answers at once (4.87.0)

- The search behind the cog answers from the first letter, with one request.
- It finds every setting by its name or hint, also in the app's own menus.
- A result opens the page and marks the field, unfolding what hides it.
- It lists names only, never a stored value.

## An app's page is one list (4.86.0)

- "Status and deployment" is gone: every part of an app is one tap from the app's page.
- HM apps and catalogue apps have the same list, and an entry that does not apply is left out.
- Redeploy and uninstall stand together on their own page.
- Backup and Reset data share a page; so do monitoring and the app's own checks.
- The app's name in HMC is set in its Settings, and the Advanced fold is gone.
- After Save, or after a refused form, the page with that form stays open.
- Old links and the iPhone app's links open the page that holds the part now.

## Settings without extra taps (4.85.0)

- Settings is five rows: Household, AI tokens, Models, Notifications and Routing.
- Notifications holds the Telegram bot, how often to notify and the quiet hours, with one Save.
- AI tokens has a card per provider with its key and monthly limit, and one Save for all.
- Household is one form: the language stands above the place, nothing to unfold.
- The upload limits are on Routing, beside the other limits.
- An empty list in an app's menu shows its Add form open.
- The old addresses of Attention notifications and Upload open the page that holds them now.

## System is one list (4.84.0)

- System lists every page under six captions; the Operations page in between is gone.
- Version and updates share a page, and so do the recovery code and the host policy passphrase.
- TVs, the HMTv package and the radio's address share a page; the radio's alarm keeps its own.
- Load run and Inflow run stand on one page, Load tests.
- Every old address opens the page that holds its content now.

## Observability on one page (4.83.1)

- Monitoring, the exceptions and the scan schedule stand open on System, Observability; no further tap.
- Monitoring HMC is a switch.
- A scan that never ran says "Last scan: never" instead of "Last cleanup: never".

## App forms look like HMC's own (4.83.0)

- A yes or no in an app's form is a switch.
- A button that repeated its page's name says Save, or Upload when the form takes a file.
- "Choose File" stands in the middle of its field.

## Buttons keep their distance (4.82.9)

- Every button stands 16 px from the field, table or text above it and 8 px from the next button.
- Reboot and Shut down are drawn as destructive buttons.
- A secret says when it was last written above its field.

## Widgets answer sooner (4.82.8)

- The widgets feed asks all apps, the badges and Grafana's alerts at once, and counts Attention once.
- An app that takes over 0.8 seconds sends its last cards, marked as older; its answer comes with the next refresh.
- HMC's log names the app that was late.

## An app's page opens without a download (4.82.7)

- Opening an app's settings never downloads its image; HMC reads the few lines it needs from the registry.
- The list of releases is the last one HMC read; "Check again" asks the registry.
- An app that is slow to say how it is no longer holds its page: that part fills in.
- A product's Settings form is read when it is opened.

## Settings and System open at once (4.82.6)

- A page of Settings or System reads only what it shows; before, each one read all of them.
- The rows for Backup and Version say what HMC last found out, and since when if that is old.
- Backup opens at once and fills in when the backup service has answered.

## Pages no longer wait for the Attention count (4.82.5)

- The bar's Attention count takes a few hundredths of a second, however many AI calls a month holds.
- What it says about AI spending is at most a minute old; everything else is read live.

## HMbi's new icon in the App Store (4.82.4)

- The App Store shows HMbi's sketched calendar before it is installed.

## HMFin's new icon in the App Store (4.82.3)

- The App Store shows HMFin's sketched piggy bank before it is installed.

## A planned job says when it runs (4.82.2)

- A job planned for later reads "Planned at" with its time; one behind others says it waits for its turn.
- The progress bar appears only once a job runs.
- Space cleanup, model review and exception scan each show when they come next.
- Times on System pages follow the household's timezone, no longer UTC.

## HMC records how its own update went (4.82.1)

- The new HMC waits for the agent's verdict; before, most updates left no record and a failed one no alarm.

## Home: what waits in each app, and names that fit (4.82.0)

- An app's tile carries the number of things waiting in it, as on the phone.
- A tile's name takes two lines at most and never breaks inside a word.
- The Files app is called Files; the bar has the page's own background.

## Apps take turns at the local model (4.81.0)

- Local AI requests wait in one line, so two apps no longer reload each other's model on every call.
- A request that cannot start soon is told to come back and keeps its place; no stronger model is tried for it.
- Time in line is counted apart from the model's time and cost.
- Inflow run names why model calls failed, how long they waited and which model did the work.

## A widget card says what it is for (4.80.0)

- Contract 2.29: the widget feed passes a card's role, start time and places.
- A card hidden on the lock screen keeps its title and role, never the start or the places.

## Load run at night, as the account you name (4.79.0)

- System › Load run asks for the test account's username and passphrase and refuses a pair that does not match.
- It starts now or at a time, 00:00 by default, and holds up no other job while it waits.
- Forms on a menu page start at the left edge and keep a gap to the rows below them.

## Inflow run: every app busy at once, the bottleneck named (4.78.0)

- System › Inflow run loads throwaway copies of your apps with made-up files and names what gave way first.
- It starts now or at night, 01:00 by default, and takes in nothing new after 05:00.
- Local models only: an instance gets no cloud model, so a run costs nothing.
- The copies and their data are removed at the end, also after a failure or Cancel.
- AI calls keep the local model's answering and loading time.

## The inflow run's plan: local models, at night (4.77.1)

- The planned inflow run uses local models only and can be set for the night; nothing changes in HMC yet.

## AI spend in Needs attention (4.77.0)

- Needs attention names a purpose whose first model rarely suffices, and money spent on unused answers.
- It names a job that asks AI again and again, with the last error, until it is quiet for an hour.
- It warns when this week's pace will pass a provider's monthly limit; AI tokens shows the forecast.
- Claude models are asked at medium effort; a long bank statement no longer runs out of output while thinking.
- A failed call keeps its reason; cached tokens are counted and priced apart.

## The radio's alarm in System (4.76.0)

- System › Radio sets the alarm on the household's HMRadio: on or off, time, days, station, volume.
- It works away from home and in the phone app, which opens the page from its System menu.
- HMC keeps only the radio's address; the alarm stays on the radio.

## Both cross-app checks pass on the test HMC (4.75.2)

- `hmc-testvm --instances` and `--widgets` pass; a stopped app is started again even while its stop still runs.
- The photo fixture may take longer than two minutes on a busy host.

## Uninstall takes a last snapshot (4.75.1)

- Uninstall asks the app for a last snapshot; installing it again under the same name has the data.
- An app that cannot take one is removed all the same, and the operation says so.
- An install skips a port that something on the host already answers on; it failed to start before.
- `hmc-testvm --widgets` and `--instances` check the widget feed and several installs of one app.

## The home names its region (4.75.0)

- Contract 2.28 (hmkit 7.42.0): an app learns the state or canton of the household's city.
- Known for Germany, Austria, Switzerland and the United States; an older app is not sent it.
- An app's settings no longer appear among its plugins; only a secret does.

## Uploads meet kind rules (4.74.3)

- A file sent through HMC to an app that sorts by kind is now copied on by its kind rules.
- HMC skipped it, because the kind is only known after the app has read the file.

## The test HMC runs on request (4.74.2)

- testbox and its nightly are switched off; `docs/development.md` says how to start it for a destructive test.

## One version in Status and update (4.74.1)

- An app's own version is left out of its status facts: HMC shows it above them.
- Contract 2.27 (hmkit 7.40.0): an app's text and picture purposes may list no providers.

## Models on one page, any provider for every app, flatter app pages (4.74.0)

- By purpose wraps to the window instead of scrolling sideways, with one Save at the bottom.
- Check for new models, on Catalogue and daily: adds what a held key newly reaches.
- A tier's preset takes the newest model of its line.
- An app that reads through HMC accepts any provider HMC offers; "backend is not one of" is gone.
- An app's status facts are drawn inside Status and update; its Status page is gone.
- Secrets opens on its keys and Create secret; Web access has headers instead of folds.

## A second instance installs, offline fixtures on testbox (4.73.1)

- Installing another instance of an app was refused for want of a memory limit; it takes its product's.
- `hmc-testvm --seed` writes photos to HMedia and HMTrip, and a calendar, task and document to HMBI.
- It seeds every install of a product, so a second HMBI gets its own marker.

## App page: buttons instead of empty forms (4.73.0)

- An app's Start, Stop, Restart and Roll back are buttons on its Status facts.
- Back up now sits on a new Last backup: the schedule, the last copy, the next run.
- HMC's own Restart, and why it has no Stop or Roll back, are on its Status facts.
- `GET registry/<app>/backup/state` answers the Last backup facts.
- Contract 2.26 (hmkit 7.39.0): apps may declare a list by date range.

## Contract 2.24: Send to, App state siblings (4.72.0)

- HMC speaks contract 2.24 and vendors hmkit 7.36.0.
- App state of an app declaring `file` carries `siblings`, its Send to targets.
- An instance added or removed changes the state's version and wakes the poll.

## testbox fixtures for HMFin and HMNews (4.71.0)

- `hmc-testvm --seed` writes invented HMFin bookings and HMNews topics on testbox.
- Each app's fixture prints the values a client should find.
- The nightly and a rebuild seed again; HMNews moves its topics to now.
- The installer copies the seed scripts beside the tool.

## Plan: widgets, what comes next (4.70.1)

- Widgets plan: progress, and the order of app cards, the test run and clients.

## Send to another instance (4.70.0)

- Send picked items to another instance of the same app.
- The recipient accepts or refuses on Attention; accept copies the items in.
- Each item is checked as the sender, and copied in as the recipient.
- `/_hmc/send/new?uri=` for apps to link to; `/_hmc/api/sends` for clients.

## Routing per person (4.69.0)

- Rules, Copy existing and the default target send to the person's own instance.
- The phone's photo board names each person's photo instance.
- Account › Where your items go: pick an instance where several are open.
- Each photo instance's app state carries only its own people's boards.

## Contract 2.23: an install's display name reaches the app (4.68.0)

- HMC speaks contract 2.23 and vendors hmkit 7.35.0.
- Each install gets `<PREFIX>_DISPLAY_NAME`; an update keeps it, a rename changes it.

## Ask for an app of your own (4.67.0)

- Account: ask for an instance of an installed HM app, with a note.
- Admins get an Attention item; its link fills the install form, or refuse it.
- The person who asked becomes the new instance's admin.
- Native menu: Account › Ask for an app of your own.

## Update every instance (4.66.0)

- An instance's update can update the product's other instances, one after another.
- The first instance that fails stops the rest; automatic updates hold the product too.
- Instance names follow the app-name rule: no "-", which an instance's own pages refused.

## The mark has no grey pill (4.65.1)

- HMC's icon in the header no longer stays grey after tapping it on a phone.

## HM app instances (4.65.0)

- An installed HM app's App Store page installs another instance under its own name.
- A display name per instance; empty gives the app's name plus the instance's.
- Each instance is its own app: data, uid, port, route, backup and access.
- `GET apps` returns `product`; the monitoring package's scrape adds a `product` label.

## HMArt's triangle is HMC's icon (4.64.2)

- Home screen, tab and header show the green triangle from HMArt, on white.

## Menu actions on their pages (4.64.1)

- No menu page holds only a button: actions with no input are commands on their page.
- Host actions, Measure now, Pull, Measure local models, Accept the chosen checks move.
- Google Drive actions are commands on Targets; rule actions are commands on Readiness.

## Exceptions in Observability, menu text at body size (4.64.0)

- System › Observability › Exceptions: the exceptions caught, each with Approve and Dismiss.
- A Scheduler fold on top: opt in, off by default, interval and spend caps.
- A scan never files; mode `file` is gone, an approved report is filed by API.
- Scan now is a command on the Exceptions page.
- Kit primitives 7.34.0: field labels, fold titles and menu rows at body size.

## Logs plan finished (4.63.3)

- The Logs plan is done and leaves the repository; history keeps it.

## Logs data source (4.63.2)

- HMC's Loki data source is named Logs (HMC), beside a Loki the house provisioned before.
- A refused data source no longer stops HMC's dashboards and rules being written.

## Logs collector installs (4.63.1)

- The collector mounts only the journal directory; the agent grants host directories, not files.

## Auto-troubleshooting (4.63.0)

- System › Auto-troubleshooting: new exceptions in Loki become reports from the household model.
- One report per fault; a fault met again is counted, not analysed again.
- Spend capped per month and per scan; calls are metered under AI tokens.
- Log lines are scrubbed of credentials before they reach a model.
- A report files as an issue on the repository that builds the image, by hand or automatically.

## Logs install (4.62.1)

- Logs (Loki) installs: Loki and its collector have sizing rows; so has the CI runner.
- A catalogue product whose apps have no sizing row fails a test, not an install.

## Logs in Grafana (4.62.0)

- App Store product Logs (Loki): every container's log lines, 30 days, searchable in Grafana.
- Its collector reads the host journal and sends it to Loki over OTLP.
- Apps may post their own OTLP logs to the collector on port 4318.
- HMC adds the Loki data source to Grafana while both are installed.

## testbox: a synthetic admin and text extraction (4.61.1)

- testbox gains hmobile-admin, HMC's admin and `user` on every app, for the iOS settings audit.
- `--complete` adds a synthetic person named in the tool but missing on the VM.
- testbox's `text.extract` runs on homesrv's Ollama, local only, so HMBI proposes from a schedule.

## Widgets, wallpapers, screens and TVs (4.61.0)

- Contract 2.22: `GET widgets` merges every app's cards per surface, private ones masked on lock.
- HMC's own cards: what waits for you, Attention, and the house with Grafana's firing alerts.
- `GET wallpaper` streams an image at the screen's size from the chosen source, no repeat a day.
- Screens pair by a code under Account; their token reads room cards and wallpaper only.
- System › TVs installs HMTv over the TV's developer mode SSH and starts it already paired.
- The image carries `openssh-client` for that.

## Plan: widgets and wallpapers (4.60.2)

- Plan for app widgets on iPhone, Mac, Android and TV, and a wallpaper feed.

## Plans: app instances and site federation (4.60.1)

- Plan for installing one HM app several times, each its own deployment.
- Plan for independent HMCs that peer and trade through versioned carriers.

## testbox runs every HM app and a test person (4.60.0)

- testbox follows the newest tag again; the stale pin is gone.
- Every HM app of the catalogue is installed, and a new one joins on the next nightly.
- Synthetic people zed, yan and hmobile-test get `user` on every app.
- Their passphrases survive a rebuild.
- The VM has 8 GiB, 4 vCPU and a 60G disk; the 20G disk had filled.
- HMedia installs from the catalogue: its sizing row was missing, so the install was refused.

## An update waits for the app after a new secret (4.59.2)

- After creating a new generated secret the update waits for the app to answer, then snapshots.

## An update creates its new generated secret (4.59.1)

- A new tag's `generate: true` secret is created before its image starts; the audit names it.
- A lacking typed secret still refuses the update, pointing at the Secrets page.
- A link to a spot inside a fold opens that fold in Safari too (the Catalogue filter).
- The Models browser checks follow the menu pages; the menu fixture starts again.

## Every menu is a page (4.59.0)

- Settings, System, an app's menu and a Routing rule: a row opens a page at its own path; nothing slides.
- An app's group is `/_hmc/apps/<app>/menu/<id>`, a plugin group's page shows all its parts at once.
- A Routing rule is `/_hmc/routing/rule/<id>` or `/upload/<n>`; the board keeps its picture, no sheet.
- A refused save shows the same page with the error; a saved one redirects to it.
- An Attention item for a waiting app node links to the node's page.
- Search finds a node by its path; hmkit 7.31.0, board.js and board.css from 7.32.0.

## The AI gateway plan is archived (4.58.1)

- The finished gateway plan moved to the archive; code points at docs/architecture.md.

## Embeddings through the gateway, no keys in apps (4.58.0)

- `POST /_hmc/ai/embed`: unit vectors on the embed.text model, metered (contract 2.21).
- No app holds a provider key; old holdings are released at start.
- An app's settings page no longer draws a provider key it declares.

## The model ladder (4.57.0)

- Basic, advanced and best per purpose; Settings › Models › Ladder (contract 2.20).
- An unusable answer climbs one rung in the same request, no person asked.
- `rung: next` lets an app climb when its own check rejects an answer.
- Monthly limit per provider skips its models and raises an attention item.
- AI tokens: this month by app and rung; a tier fills the ladder.

## AI gateway: every call metered (4.56.0)

- `POST /_hmc/ai/run`: an app's AI call through HMC with its app key (contract 2.19).
- HMC holds the provider key, retries once, refuses an empty, cut or non-JSON answer.
- One `ai_call` row per call: tokens, cost, outcome; never the prompt.
- Settings › AI tokens › Spend per month: a bar per provider and month.

## AI gateway and model ladder planned (4.55.2)

- Plan for metering every AI call through HMC and a basic/advanced/best ladder.

## Kind rules named by their kind on the map (4.55.1)

- Rules map: a kind rule's row says its kind, not "to <app>".

## Routing map orders and filters; Activity counts (4.55.0)

- Rules map: no Uploads row in From, it read as a source.
- Rules map: rows order for the fewest crossings, Filter at the top right (hmkit 7.27.0).
- Activity: "n items found" beside the time range, every page counted.

## Activity: words, file content, Copy all (4.54.0)

- File name takes words, each matching anywhere (contract 2.18, hmkit 7.26.0).
- File content filter: asks each app's search, keeps those items' receipts and copies.
- Admin's ↻ Copy all again at the right of the filters, every rule's matches.
- A rule's Copy all again and Undo all honour File content too.

## Routing holds Receipts as its Activity view (4.53.0)

- Routing has two views, Rules and Activity, switched by icons beside the title.
- Account menu's Receipts became Routing; members land on Activity alone.
- Admin Activity shows everyone's receipts with who on each row; Person filter gone.
- `/_hmc/receipts` redirects to `/_hmc/routing/activity`, keeping its filters.
- Vendors hmkit `ui/views.css`.

## Receipts: a time range, one list (4.52.0)

- A time range picker: last hour to last year, all time, or From/To days.
- Filters apply as they change; Show only without JavaScript.
- Person sits beside Status; one list with the day on each row.
- Next 200 replaces the day folds and Older receipts.
- Copy all again and Undo all keep to the time range.
- hm-bar from hmkit 7.24.0: a work bar can link.

## Buttons beside an open form (4.51.1)

- A page's plain buttons sit in one row with its open form's button.
- A tree of thousands of choices draws without comparing each with each.

## Copy again from a rule's copies (4.51.0)

- A rule's card counts its copies now; each count opens just those receipts.
- ↻ Copy again sends an undone or refused copy once more from its source item.
- Copy all again and Undo all act on every copy the filters match.
- Receipt actions return to the filtered list they were pressed on.

## HMC's own model, and Plugins behind one row (4.50.0)

- Models, By purpose: an HMC row picks the model for house checks, prices and the review.
- The review and HMC's requests run on Claude or Gemini when that row says so.
- An app's plugins sit behind one Plugins row, its page as the card was.
- A tree's tick is its folder alone; sub folders stay editable (contract 2.17).
- The tree's open arrows are darker. HMArchivist's icon has a red holder line.

## Plugins card: only the state sits open (4.49.1)

- A plugin drawn as facts (mail server, SMB share) is a row, like Telegram.

## A tree of folders to tick (4.49.0)

- Contract 2.16: a form's several-of choice may be a tree that unfolds.
- Ticking a folder covers everything under it.
- Vendored hmkit 7.22.0.

## Plugins: state on the card, one page per plugin (4.48.0)

- The plugins' state shows on the app's Plugins card without opening anything.
- Each plugin is one row; its page shows state, settings and lists together.
- A link to a plugin's part opens that plugin's page.

## The catalogue review proposes Claude models (4.47.0)

- With an Anthropic key held, the review proposes Claude models the key lists.
- A proposed Claude model carries the reviewer's price estimate, like OpenAI ones.
- The review still runs on OpenAI.

## Claude and Google keys and models (4.46.0)

- Settings, AI tokens: an Anthropic key and a Google key beside the OpenAI one.
- Contract 2.15: an app declaring `llm/anthropic` or `llm/gemini` holds that key.
- Models: add a Claude or Gemini model by hand, checked against its key's list.
- The model feed brings Claude and Gemini models with their prices.
- Settings API: `anthropic_key` and `gemini_key` household values.

## An app's approvals show in Attention (4.45.0)

- Contract 2.14: an app's `attention` entries become yellow Attention items.
- Each links to the app's menu node where it is done.
- A Telegram chat waiting in HMArchivist shows until approved or revoked.
- Vendored hmkit 7.20.0; HMC speaks contract 2.14.

## Menu pages keep themselves current and survive F5 (4.44.0)

- Settings, System, an app's page and Attention read themselves again every 30 s.
- Nothing is replaced while a field is being typed in.
- F5 reopens the open page, an app's own entries included (kit drill.js v4).
- Web access: a key above the map says what each line means.

## A monitoring package is the same bytes each time (4.43.3)

- Package zip entries carry one fixed time, not the second they were built.

## The network map reads left to right (4.43.2)

- Web access map columns: LAN, Traefik, Apps, Tunnels, Internet.
- Apps column is wide, the others compact, rows centred vertically.
- An app's long poll no longer counts as a slow request.

## Attention says why, Web access is in System (4.43.1)

- System lists Web access under Reach again.
- A failed operation's item: the kind once, then the operation's own reason.
- A restart that fails waits for systemd's own retry before the operation fails.
- A restart failure names podman's reason, not a pointer to journalctl.
- A failed off-host copy gives its error instead of "has why".
- HMC's own failed snapshot gives its error instead of "the journal has why".
- Every response carries Server-Timing; a request over 2 s is logged with its path.

## A network map on Web access (4.43.0)

- Web access opens with a board: Internet or Home network, the tunnel or Traefik it passes, the app it reaches.
- An app's name opens its page; a name with no app opens its subnet policy.
- Saving an app's Network exposure returns to that app's page, as for hmbckp.

## zerobyte opens on its own name (4.42.1)

- The zerobyte admin link opens hmbckp in the zone, where its sign-in keeps a session.
- Catalogue `admin_page` takes `{own}`: the app's own hostname, hm<app> in the zone.
- zerobyte's Network exposure fold shows its hmbckp subnet policy.
- System, Off-site copies links to the zerobyte app page.

## A plugin's settings form on its page (4.42.0)

- Contract 2.13; vendored hmkit 7.19.0.
- A facts command with `open` draws its form under the values.
- Show password and other once answers open HMC's page, no longer breaking the fold.
- An app form's secret input has the hold-to-show eye.

## An app's plugins are its own card (4.41.0)

- Contract 2.12; vendored hmkit 7.18.0.
- An app's `place: plugins` nodes draw in a Plugins card before its own nodes.
- Legacy Plugin settings move into that card until the app drops them.
- HMC's section is Secrets: deploy secrets and keys only.

## A reload keeps the open page; one swipe goes back one level (4.40.2)

- Settings, System and app pages write the open page into the URL; a reload reopens it.
- A Routing rule's open sheet stays open across a reload.
- An edge swipe that the browser also took as Back goes back one level, not two.

## Copy existing skips a file the target does not take (4.40.1)

- A 413 or 415 from the target (a zip, a tax-program file) counts as not copied, not failed.
- Five such refusals in a row no longer stop the run as "not taking the copies".

## Settings and System drawn from the menu tree (4.40.0)

- Settings and System pages follow the same menu tree the phones read.
- Their groups are the tree's section captions; every fold names its menu node.
- AI tokens, Alarms, Attention, Upload, Version, Operations, Certificate and API tokens are menu links.
- A phone opens those links on the web page, at that fold.

## App menu actions in place (4.39.1)

- Accept, Skip and every other row action no longer reload the page.
- Filter links swap the list in place, in a fold and on the node's page.
- The list stays where it was on screen after an action.

## Manage profile on People, household birth dates (4.39.0)

- People: each person has Manage profile under Manage, all five profile fields.
- An admin sets a child's profile; children have no Account page.
- Contract 2.11: `household` carries `birth_date` for apps declaring it in `profile`.
- Vendored hmkit 7.16.0.

## App menu rows at phone width (4.38.1)

- At phone width a row is two lines: title and facts, then field and buttons.
- A row's title reads as text, not as a grey label.
- Filter links get their own class; Audit and Receipts filters unchanged.

## App menu lists as rows, deep links (4.38.0)

- A resource list is a table: one row per item, buttons at its right end.
- A one-field action is the field itself, prefilled; its button saves it.
- Item note as a second line; an item offers only the actions it names.
- List filters drawn as links above the list.
- An app's menu may link to the app's own page.
- An app node's fold is addressable: `/_hmc/registry/<app>#menu-<id>`.
- A group node's own page lists its children.
- A facts node draws its lists in its card under a rule.
- hmkit 7.15.0 vendored (contract 2.10).

## App page: the app's own entries one level up (4.37.0)

- An app's page: "Run by HMC" card, then a card under the app's name.
- The "App specifics" row is gone; Settings, Persons and the app's nodes sit one tap shallower.
- Menu tree carries the same as contract 2.9 `section` captions; ids unchanged.
- hmkit 7.13.0 vendored (contract 2.9).

## Files under HMC's bar; menus fixed (4.36.0)

- Catalogue `frame: true` opens a product's tile at `/_hmc/open/<app>`, under HMC's bar.
- Files is framed, so the bar leads back to HMC.
- An app's menu page opens right under the bar after scrolling Apps (hmkit 7.12.1 primitives).
- A second button in a row of commands no longer sits lower than the first.
- A slow page shows the offline page only when HMC's health route does not answer.

## Persons test independent of test order (4.35.2)

- The Persons attention test finds its Telegram message among those sent, not only first.

## Files sign-in without PKCE (4.35.1)

- Files signs in: its catalogue entry registers an OIDC client that may leave PKCE out, as FileBrowser cannot send it.
- Every other OIDC client still needs PKCE S256; a challenge the exempt client sends is still checked.

## Files app: FileBrowser Quantum in the App Store (4.35.0)

- The App Store lists Files (FileBrowser Quantum), served at `/files/`, signed in through HMC and open to administrators only.
- The Resilio folder tree is its main source; what it writes stays Resilio's own.
- Its settings add further host folders (a name and a folder under an allowed root), applied and added to the sources at the next update.
- A rootful app may run as a host uid above 65535, and a catalogue entry may grant a root of folders instead of one path each, never a system folder.

## Persons: the people an app found (4.34.0)

- Contract 2.8: HMC reads an app's `people` on the events poll and keeps the last answer.
- A Persons page per app: add a name to the household without sign-in, link it to a household person, drop it, or rename it.
- A yellow Attention item and a Telegram notice while an app proposes a person; the Persons row shows the count.
- hmkit 7.12.0 vendored.

## Menu: node commands and link nodes (4.33.0)

- Contract 2.7: a facts or resource node of an app's menu may carry commands, drawn as buttons under its values or above its list.
- System lists File manager, Audit and Diagnostic reports as link nodes for native clients.
- hmkit 7.11.0 vendored.

## Plan: one menu tree (4.32.3)

- Plan for drawing web Settings and System from the hm-menu/1 tree.

## Settings search finds Routing (4.32.2)

- The cog's search finds the sections that open their own page: Routing, Audit, Diagnostic reports, File manager.

## Measure: a stress app on another model is left out (4.32.1)

- A rule's measurement skips a stress app whose embedding model differs, instead of failing.
- A refused classify names the app that refused it.

## Routing: the source app shows each kind rule's state; board on a phone (4.32.0)

- Contract 2.5: HMC posts each kind rule's state to its source after every read and on Start or Stop.
- The Routing board keeps its columns and wires on a phone; a long press on a wire opens its menu.
- Refresh of a catalogue app on a newer tag takes the catalogue entry, not a refusal.
- hmkit 7.09.0 vendored, its board.js and board.css included.

## Routing: kind rules from the source app (4.31.0)

- Contract 2.4: an app that declares `kinds` links each kind to an app; HMC makes a kind rule of each link.
- A kind rule starts Trying, lists what it would copy, and goes Live with Start copying, no measurement.
- Copy existing pages the source's items of the kind; Routing lists kind rules first and folds scored rules.
- hmkit 7.08.0 vendored.

## Routing: an unread upload is scored again, and Copy existing (4.30.0)

- An upload the source has not read yet waits and is scored again; Copy existing copies what a Live rule's source already holds.

## Citations of moved docs (4.29.4)

- Comments and docs cite the new architecture and operations files.

## Documentation in the shared structure (4.29.3)

- README, user, architecture, operations, development and agent files written from the code.
- Solution design, decision log, requirements, security, audit and feature notes moved to `the archive`.
- The sizing table is `app/sizing-grades.txt`, read at every install and update as before.
- Load run, cloud and GitHub move keep their plans in `docs/plans/`.

## Finished plans retired (4.29.2)

- Finished plans moved to the `the archive` repo; routing lines no longer cite them.

## Languages: drill-in Back and passkey errors in German and Russian (4.29.1)

- drill.js from hmkit 7.05.9: "Back from" reads `js.drill_back_from`.
- Passkey refusals carry a `code`; the API keeps its English `error`.
- passkey.js shows `js.passkey_<code>`, the server's English as fallback.
- A test ties every refusal code and script word to the catalogue.

## Languages: an app's own settings page and the last pages in German and Russian (4.29.0)

- An app's own settings page: its chooser, secret, purpose, location and costs rows translated.
- Not found, Sign-in stopped, Offline and a revealed secret's page translated.
- The offline page reloads by a data-offline marker, not its English title.
- Open its admin page translated.
- An app's own setting labels stay as the app wrote them.

## Languages: the scripts' words in German and Russian (4.28.0)

- hmc.js: Copy, lazy loading, the map caption, the upload rows and Home's menu translated.
- The settings search names its trail's first step in the reader's language.
- The map caption under Location is translated on the server too.
- English pages carry no extra words; each script keeps its English as the fallback.
- drill.js's "Back from" stays English: it is hmkit's vendored copy.

## Languages: Home, an app's menu pages and Reset in German and Russian (4.27.0)

- Home: Add an app, tile notes, Done, admin pages, shown-once secrets, mobile apps translated.
- An app's menu folds: the words HMC adds around the app's own nodes translated.
- An app's label written per language (§13) shows in the reader's language on the web.
- Reset an app's data and a household value's page translated.
- An app's own node titles, labels and answers stay as the app wrote them.

## Languages: Upload, Search and Routing in German and Russian (4.26.0)

- Upload and its send table translated, with the size and nothing-chosen refusals.
- Search page and each app's streamed answer translated.
- Routing board: columns, rules, panels, forms, Undo and the fallback import translated.
- A rule's state, readiness and its labelling or copying words translated.
- Upload's script-built rows and an app's search results stay as they are for now.

## Languages: sign-in, recovery and the first setup in German and Russian (4.25.0)

- Sign in, its refusals and the passkey button translated; the browser's language decides.
- Set up HMC, Restore HMC and Restored translated.
- The recovery code page and Recover an administrator translated.
- Every first-setup page, its title, counter and Skip translated.
- Restore refusals, catalogue errors and the agent's answer stay English.

## Languages: Attention and the task pages in German and Russian (4.24.0)

- Attention page, its buttons, the light's summary and an item's Details translated.
- Acknowledged, Dismissed and model given flashes translated.
- Run check, Load run, Measure local models and Review the catalogue pages translated.
- A job's finished state, Cancel and Refresh translated; its running phase stays the job's.
- Item subjects, reasons and facts, and task refusals stay English.

## Languages: Audit, Diagnostic reports, Web access and Files in German and Russian (4.23.0)

- Audit page: filters, results, table, Download JSONL, Older and Retention translated.
- Diagnostic reports page translated.
- Web access and Adopt existing rules translated, with the adoption refusal.
- File manager: folders, its forms, notes and the done flashes translated.
- Event details, agent refusals and file names stay as they are.

## Languages: System's Web Tunnels and Access in German and Russian (4.22.0)

- Cloudflare: the token form, its checks and the permissions to create translated.
- Certificate: state, trust bundle, Renew now and its settings translated.
- Host policy, its fields, host grants and passphrase change translated.
- Recovery code, API tokens and the Audit and Diagnostic reports rows translated.
- Cloudflare's permission names, agent errors and check details stay English.

## Languages: System's Backup and Observability in German and Russian (4.21.0)

- Backup: System backups, their states, buttons and tables translated.
- Off-host copy: targets, the schedule table and every connect form translated.
- The Google client steps translated; the console's own words stay English.
- Monitoring and House checks translated, with their buttons and counts.
- Results from services, gdrive and offsite and the model's proposals stay English.

## Languages: System's frame, Version and Space in German and Russian (4.20.0)

- System's title, its three groups, Web Tunnels and the File manager row translated.
- Version, HMC's update form and its Limits translated, with their flashes.
- Space: disks, stores, volumes, cleanup classes, last cleanup and settings translated.
- The word typed to clean stays English; its prompt is translated.
- Agent errors, the update's own detail and store errors stay English.

## Languages: Settings' Models in German and Russian (4.19.0)

- Tier, By purpose and Catalogue read from the catalogue, with filters and sort.
- A model's page, price form, Add a model and Measure translated.
- Model shutdowns, the model feed and Review the catalogue translated.
- AI sizing page translated, on Settings and in the first setup.
- Function names, tier needs and modelcat's fixed words shown in the language.
- Sizing reasons, review page, model names and feed errors stay English.

## Languages: Settings in German and Russian, Models aside (4.18.0)

- Settings page, its groups, Location, Language, AI tokens and Local translated.
- Alarms, Attention notifications, Upload and the Routing row translated.
- Location's form is translated on the setup page too.
- Alarm kept, test sent or refused, and Saved flashes translated.
- Receipts kept says Zustellungen and доставки, as the bar does.
- Location checks, AI price answers and Telegram's answer stay English.

## Languages: System's Operations in German and Russian (4.17.0)

- Defaults, Host, Modules, Updates, Load run and Declarations read from the catalogue.
- Every setting's label, hint and preset choices translated, for Settings too.
- Host facts, scheduled action and its flashes translated; the typed word stays English.
- Modules saved, Operations saved and Declarations refused flashes translated.
- Setup's Modules page translated with the same rows.
- Release watch reasons, declaration whys and settings errors stay English.

## Languages: an app's remaining folds in German and Russian (4.16.0)

- Deployment settings, Public name, Network exposure and Settings read from the catalogue.
- Backup, Metrics, Keys and Secrets translated, with their buttons and sub-labels.
- Saved for the next Redeploy and Backup started flashes translated.
- Metrics and Back up this app are the folds' own titles, no English summary match.
- Release watch reason, catalogue setup labels and errors stay English.

## Languages: an app's Status and update and Redeploy folds in German and Russian (4.15.0)

- Status table, Update, Roll back, Check again and Last operations read from the catalogue.
- Start, Stop, Restart and their prompts translated; the typed word stays English.
- Last 2 hours: HMC's series names, values in words and the time line translated.
- Logs, Limits, Redeploy, Fresh and Uninstall translated; Started and Saved flashes too.
- Adapter app page frame (Web access, Observability) translated.
- Error texts from ops and the agent stay English.

## Languages: the App Store in German and Russian (4.14.0)

- Catalogue tiers, tile notes and a product's page read from the catalogue.
- Version pickers, restore offer, install state and Install button translated.
- Flash installing translated.
- Product summaries, "cannot" lists and a blocked reason stay English (catalogue data).

## Languages: the Apps list and an app's page frame in German and Russian (4.13.0)

- Apps list, its states, links and Add a link read from the catalogue.
- An app's six section titles, Advanced and the gate report headings are translated.
- Link and icon flashes, Name saved and Rechecked translated.
- The Operations folds inside an app's page are the next part.

## Languages: the People section in German and Russian (4.12.0)

- People's cards, levels, actions, Manage and Add a person read from the catalogue.
- The passphrase shown once and the passkeys switch are translated.
- Flashes added, pwset, saved and unchanged translated; saved and unchanged are shared.
- Account errors and app refusals stay English, as the API sends them.

## Automatic updates: HM apps first, other makers' apps after a line (4.11.1)

- The switches list HMC and the HM apps, then a line, then catalogue products.
- The phone form keeps one list; the first other app's switch says where they start.

## Languages: the Receipts section in German and Russian (4.11.0)

- Receipts list, one receipt and Upload's Sent page read from the catalogue.
- Status words, how a file came and fact labels are translated.
- The app's reason, undo refusals and Wrong errors stay English, as the API sends them.
- Flash `msg.undone` translated.
- More than ten day folds with a next page no longer fails with a TypeError.

## Automatic updates, opt-out per app, with rollback (4.10.0)

- Inside the update window, every app and HMC take a minor or patch release.
- A major, or a 0.x minor, still waits for a person.
- System › Operations › Updates: window field and one switch per app, HMC first.
- Native menu: System › Automatic updates, the same form on `system/updates/auto`.
- A failed update is rolled back, also when running but unhealthy.
- Every outcome, green or not, goes to the alarm chat.
- A failed release is not tried again; a newer one is.
- HMC goes last, only with no other operation running.

## Languages: the Account section in German and Russian (4.09.0)

- Account, Passkeys, Profile, Info and Photo sync page bodies read from the catalogue.
- Their flashes come from `msg.<code>`; other pages keep MESSAGES's English.
- `layout(top=True)` marks a translated top-level title, so it gets no Back.
- `pages.th`: a translated sentence with escaped markup filled in.
- Errors from accounts, profile and passkeys stay English; the phone's API shares them.

## Languages: the layer, and the bar in German and Russian (4.08.0)

- app/i18n.py and app/i18n/{en,de,ru}.json, HMCrunchy's loader and file shape.
- Language per request: Accept-Language, else household language, else English.
- HTML responses send Vary: Accept-Language; `<html lang>` follows the language.
- Bar, Back, update banner and attention light read from the catalogue.
- Settings search status words come from data attributes, not the script.
- tests/test_i18n.py: key parity, placeholders, keys exist, no local `t` beside `t()`.

## Languages plan status (4.07.3)

- docs/languages-plan.md: app steps done, HMC's layer is next.

## Languages plan (4.07.2)

- docs/languages-plan.md: en, de, ru in HMC and every app, order per repo.

## Passkeys offer P-256 last (4.07.1)

- Registration lists EdDSA, ES512, PS256, RS256, then ES256; py_webauthn put ES256 first (HMC#564).
- ES256 stays accepted: iCloud Keychain passkeys are ES256 only.

## HMNews in the catalogue (4.07.0)

- HMNews joins the HM apps tier and first setup: feeds read in full, topics, digests.
- Sizing row from its manifest's limits, not yet measured.

## An app declaring `profile` enrols (4.06.1)

- `vendor/hmkit` at 7.05.1: the schema's `profile` no longer uses `uniqueItems`.
- With 4.06.0's copy, every document declaring `profile` failed validation.

## The person's profile, contract 2.3 (4.06.0)

- Account gains Profile: full name, birth date, retirement age, net pension, tax class.
- All optional; an empty box clears; stored as `users.profile`.
- `GET|PATCH account` carry `profile`; never on an admin's People list.
- `GET|PATCH task/profile`: task token only, the app's declared fields only.
- Audit names the changed fields, never their values.
- `vendor/hmkit` re-pinned to 7.05.0, contract 2.3.

## App settings can be typed again, app icons, full-screen pages (4.05.0)

- An app's Settings and Plugin settings draw every input; "managed by HMC" is gone.
- Since contract 2.0 every value was HMC-owned, so every input was hidden.
- An icon square before each app name: Apps list, app page heading.
- App Store shows each HM app's icon, copied into `app/static/app-<name>.*`.
- Drill pages full screen at every width (hmkit 7.04.0 primitives.css).
- Models loses its `drill-full` mark; the default does the same.
- An app menu fact holding a path or http(s) URL is a link (hmbi Exposures).

## API coverage of the web UI (4.04.0)

- Every web route now has a JSON twin or a stated exemption.
- `tests/test_api_coverage.py` fails CI on a web route without either.
- 18 gaps filled: jobs, receipts, model shutdowns, alarm test, refs.
- Also people passkeys, diagnostics, app reset, monitoring package, tasks.
- Also rule labelling and undo, edge publish and retire, manifest deploy.

## App menu plan: hmarchivist rendered live too (4.03.4)

- Trial person granted hmarchivist by the operator; all eight renders pass.

## App menu plan: rendered live as the Trial person (4.03.3)

- Every app's account menu has the four items, Chromium and WebKit.
- hmarchivist not rendered: the Trial person cannot open it.
- Phone check handed to the Mac session (hmobile#327).

## App menu plan: deployed and checked live (4.03.2)

- `docs/app-menu-plan.md`: all eight apps live on contract 2.2.
- Live section tree: Status and Diagnostics land in sections 1 and 5.
- Left: phone check of the native menu, hmtree's WebKit render.

## App menu plan: step 7 recorded (4.03.1)

- `docs/app-menu-plan.md`: every app's menu and places done, one PR each.
- Deploy order: HMC 4.03.0 before apps declaring status or observability.

## An app's Status and Diagnostics in their sections (4.03.0)

- Contract 2.2: `place: status` draws in Status and deployment, after HMC's facts.
- `place: observability` draws in Observability, after Monitoring and Logs.
- hmkit 7.03.0 vendored (contract/ and tools/); `GET apps` says contract 2.2.

## App menu plan: the app's own menu (4.02.3)

- `docs/app-menu-plan.md`: every app menu is Account, About, Reload, Sign out.
- Content tools move behind a wrench right of search; settings to App specifics.
- Order from here: hmkit rule and places, HMC places, then one PR per app.

## App menu plan: step 4 recorded (4.02.2)

- `docs/app-menu-plan.md`: step 4 done (hmbi 3.02.0, PR 127).
- Three findings: Settings name kept, no help on resource nodes, tags keep updated_at.

## App menu plan: step 3 recorded (4.02.1)

- `docs/app-menu-plan.md`: step 3 done (hmarchivist 2.01.0, PR 50).
- An app's Status node cannot reach section 1 yet; left for step 5.

## App pages in six sections, people without sign-in (4.02.0)

`docs/app-menu-plan.md` step 2 (hmkit 7.02.0, contract 2.1).

- Every app page, web and phone, has the same six sections: Status and deployment, Secrets
  and plugins, Web access, Backup, Observability, App specifics. One list (`menu.sections`)
  builds both. Reset data is under Backup (D2). Metrics moved to Observability.
- Configuration is split by contract 2.1 `place`: a secret or a `place: plugins` item under
  Secrets and plugins, the rest under App specifics. An app's own menu nodes follow `place` too.
- An item with a central ref (OpenAI key, model choices, timezone, language, theme, home) is no
  longer drawn on an app's page or accepted by its settings API: HMC Settings is the one place.
  HMC holds those refs for every app itself, at install, update and start (`central.HELD`).
- People can hold a person who never signs in (a child, D1): no passphrase, no passkey, no
  app access, never an administrator. Apps read every person in `household` with `sign_in`.
- An admin can later switch such a person to sign-in: People › Manage › Allow sign-in gives a
  passphrase, shown once (API: `allow_sign_in` on the person's passphrase route). The way back
  is Disable.
- App-menu folds carry `data-node`; drill.js (hmkit 7.02.0) finds a replaced page by id, so Back
  works after a form renames a node.

## App menu plan: decisions (4.01.3)

D1 agreed (per-person connections stay in Account) with one addition,
every connection names the household people it concerns, as the base for a per-child view
later. D2 agreed: Reset data goes under Backup. `docs/app-menu-plan.md` records both and puts
`concerns` and people without sign-in into the build order.

## App menu plan: six sections (4.01.2)

app pages did not follow one model; hmbi plugins were hard to find.
`docs/app-menu-plan.md` places every app item in six sections, drops duplicates of HMC
settings, moves hmarchivist's Settings page, and fixes Back after a node changes. Nothing is
built yet; decisions D1 and D2 are the operator's.

## API coverage plan (4.01.1)

HMC#554: every web UI action needs a JSON route the phone can use.
`docs/api-coverage-plan.md` holds the outcome, the coverage test's design and the inventory of
web routes without a name-matched JSON route, grouped by area. Nothing is built yet.

## Light and dark only (4.01.0)

Operator, 2026-12-06 (hmkit 7.01.0): Tron is dropped to concentrate on a proper light and dark.

- `tron.css` is no longer served or precached; no page writes `data-theme`.
- The household Theme form and the setup TUI's theme field are gone: Auto is the one value.
- A stored or posted `tron` becomes `auto` (start-up migration and `RETIRED`).
- `hm/theme` stays a ref, so an app that declares it still resolves.
- `primitives.css` and `board.css` re-vendored: labels, table headers and legends lose small caps.

## Contract 2.0 (4.00.0)

HMC#527, hmkit plan step 3: HMC speaks 2.0 only and sends nothing to an app.

- Enrol and recheck refuse any contract major but 2; hmkit 7.00.0 is vendored.
- The configuration node reads and saves HMC's own rows at `settings/schema` and `settings/config`.
- Gone: `POST app/import`, `hmc-local:`, govern, `first_admin`, `access.put`, `_push`, rechecks.
- A holding is a binding row; a People level is HMC's row, applied at once.
- `govern:` Attention items and the `pushed` answers are gone.
- A household model an app does not list is not served; Attention shows it.
