# Security

## Report a problem

Use **Report a vulnerability** on the Security tab of the repository. Please do not open a public
issue. Say what you did, what happened and which version you use (**System › Version and updates**).
Only the newest version gets fixes.

## What HMC protects

- **Every route checks the sign-in itself.** Nothing relies on the proxy in front.
- **Apps trust a short-lived signed token** from HMC, issued for one app and one person.
- **HMC cannot change the machine directly.** A small service, `hmc-agent`, does it from a closed list of
  actions. The widest ones need a passphrase of their own (Host policy).
- **Apps run without root rights**, as a user that owns nothing else.
- **Stored passwords and keys are encrypted** with the secrets key and never shown again.
- **Every change is recorded** in the audit, with secrets as fingerprints only.

Reading or changing something without the right to it, getting in without a valid sign-in, reaching
the host from an app, and seeing a secret in a page, a log or the audit are all worth a report.

## What is accepted

- An administrator can do everything, including reading the data of every app.
- Whoever has root on the machine, or the secrets key and a backup, can read everything.
- A few products need root rights or the host's network. Their App Store page says so.
- Products by others have their own security policy.
- With `local` access, HMC makes its own certificate and browsers cannot check it for you.

More in [docs/architecture.md](docs/architecture.md).
