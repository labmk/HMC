"""Extra host folders for a catalogue app that browses files (catalogue/files.yaml, `mounts`).

The person's list is one file in the app's data volume, one `<name> <host path>` per line, written
by the app's settings form. At the app's next update HMC reads it, checks it, adds each folder to
the manifest as a host path (the agent grants it by the entry's `roots`) and rewrites the app's
`sources` block to match, so what the form saved takes effect with an image update, never mid-run.

Nothing here is trusted because the form checked it: the app writes this file itself, so the file
is as untrusted as any request, and the agent judges every path again (hmc_agent._under_root).
"""
from __future__ import annotations

import posixpath
import re

from . import agent, appfiles, catalogue

NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
PATH = re.compile(r"^/[A-Za-z0-9._/-]{0,127}$")      # hmc_agent.MOUNT
# hmc_agent.HOST_DENY: no root a hand-edited entry names may reach these.
DENY = ("/", "/etc", "/root", "/cnfg", "/proc", "/sys", "/dev", "/run", "/boot", "/var", "/usr",
        "/bin", "/sbin", "/lib", "/lib64", "/opt", "/home")
MAX = 5                                              # the agent admits 6 host paths in all
BEGIN, END = "# hmc:sources begin", "# hmc:sources end"


class Error(ValueError):
    """What the update shows: why the folder list was not applied."""


def parse(lines: list[str]) -> list[tuple[str, str]]:
    """[(name, path)] from the file's lines; blank lines and `#` comments are skipped."""
    out = []
    for n, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split()
        if len(parts) != 2:
            raise Error(f"line {n}: one name and one folder, such as `Photos /data/pics`")
        out.append((parts[0], parts[1]))
    return out


def check(items: list[tuple[str, str]], roots: list[str], reserved: set[str]) -> None:
    """Refuses a name or folder the app may not have. `roots` are the folders an entry allows
    mounts strictly below. A person's list is never a way to a folder outside them."""
    if len(items) > MAX:
        raise Error(f"at most {MAX} extra folders")
    names = [n.lower() for n, _ in items]
    paths = [p for _, p in items]
    if len(set(names)) != len(names) or len(set(paths)) != len(paths):
        raise Error("each name and each folder once")
    for name, path in items:
        if not NAME.match(name):
            raise Error(f"{name!r}: a name is a letter, then letters, digits, - or _ (24 at most)")
        if name.lower() in reserved:
            raise Error(f"{name!r}: that name is taken")
        if not PATH.match(path) or posixpath.normpath(path) != path.rstrip("/") or path == "/":
            raise Error(f"{path!r}: an absolute folder, with no .. or double slash")
        norm = posixpath.normpath(path)
        if any(norm == d or (d != "/" and norm.startswith(d + "/")) for d in DENY):
            raise Error(f"{path}: system folders are never offered")
        if not any(norm.startswith(r.rstrip("/") + "/") for r in roots):
            raise Error(f"{path}: not below an allowed folder ({', '.join(roots)})")


def sources(entries: list[tuple[str, str]]) -> list[str]:
    """The `sources` list's lines for [(name, container path)], between the markers."""
    out = [f"    {BEGIN} (HMC rewrites these lines at an update from the folders setting)"]
    for name, path in entries:
        out += [f"    - path: {path}", f"      name: {name}", "      config:",
                "        defaultEnabled: true"]
    return out + [f"    {END}"]


def rewrite(lines: list[str], entries: list[tuple[str, str]]) -> list[str]:
    """`lines` with the block between the markers replaced; Error when it has none (a hand edit)."""
    try:
        a = next(i for i, x in enumerate(lines) if x.strip().startswith(BEGIN))
        b = next(i for i, x in enumerate(lines) if x.strip() == END and i > a)
    except StopIteration:
        raise Error(f"config.yaml has no `{BEGIN}` and `{END}` lines to keep the sources in") from None
    return lines[:a] + sources(entries) + lines[b + 1:]


def applied(who: str, app: str, manifest: dict) -> tuple[dict, list[str] | None]:
    """(the manifest with the person's folders, the config lines to write once the agent accepts
    it). An app whose entry has no `mounts` comes back unchanged, with None."""
    found = catalogue.entry_of(app)
    spec = found[1].get("mounts") if found else None
    if not spec:
        return manifest, None
    root = catalogue._services().HOST_ROOT
    roots = [r.replace("{root}", root) for r in spec["roots"]]
    base = catalogue.app_manifest(found[1], catalogue._tz())
    own = list(((base.get("host") or {}).get("paths")) or [])
    try:
        items = parse(appfiles._read(who, app, spec["file"]))
    except appfiles.Error:
        items = []                   # no file yet: the person saved no folders
    check(items, roots, {_last(p["mount"]) for p in own})
    cfg = appfiles._read(who, app, spec["config"])
    under = spec["under"].rstrip("/")
    extra = [{"path": p, "mount": f"{under}/{n.lower()}", "readonly": False} for n, p in items]
    # the entry's own folders keep the name their mount has, capitalised ("/srv/resilio": Resilio)
    shown = [(_last(p["mount"]).capitalize(), p["mount"]) for p in own] + [(n, x["mount"]) for (n, _), x in zip(items, extra)]
    host = {**(manifest.get("host") or {}), "paths": own + extra}
    return {**manifest, "host": host}, rewrite(cfg, shown)


def _last(mount: str) -> str:
    return mount.rstrip("/").rsplit("/", 1)[-1].lower()


def write(who: str, app: str, lines: list[str]) -> None:
    """Writes the sources the agent has accepted."""
    spec = catalogue.entry_of(app)[1]["mounts"]
    try:
        appfiles.write(who, app, spec["config"], lines)
    except appfiles.Error as e:
        raise Error(str(e)) from None


def plan(who: str, app: str, manifest: dict) -> None:
    """The agent's own verdict on the manifest, before anything is written."""
    try:
        agent.call(who, "plan", app, manifest=manifest)
    except agent.Error as e:
        raise Error(f"the agent refused the folders: {e}") from None
