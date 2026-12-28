# Contributing

In a bug report say what you did, what you expected and what happened, and add the version from
**System › Version and updates**.

## What you can do

- **Use it**: run, change, share and sell it under the [MIT licence](LICENSE). Keep the licence text with it.
- **Report a problem or ask for a feature**: open an issue. Remove names, addresses and keys from logs first.
- **Send a change**: fork the repository and open a pull request. For a larger change open an issue first.
- **Report a security problem**: privately, as [SECURITY.md](SECURITY.md) describes, never in an issue.

Only the maintainers merge. The checks of a first pull request start after a maintainer allows them; a pull
request is merged when they are green and the change fits the project, or closed with the reason. What you
send is published under the same licence.

## A change

1. Run HMC from source and run the tests: [docs/development.md](docs/development.md).
2. Add a test for behaviour that could break again.
3. Use invented names, addresses and documents only, also in pictures.
4. A new text on a page goes into every file in `app/i18n/`.
5. Update the page in `docs/` that describes what you changed.
6. Move `VERSION` by one step and add a section to `CHANGELOG.md`. `x.yy.z`: z for a fix, yy for a new
   function.
7. Open a pull request. It is merged when all checks are green.

A new product for the App Store is one file in `catalogue/`:
[the catalogue](docs/development.md#the-catalogue).
