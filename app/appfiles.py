"""App files (hm#325 step 3 Part A, docs/architecture.md): the configuration files a catalogue
app lists under `files`, held in place in its volumes and carried by the declarations.

A spec is `<volume>/<path>`; one ending in `/` is that folder's whole tree. A file is keyed by
`<volume>/<path>` and carried as its lines (the content split on newlines, so it round-trips
exactly and a git diff is line by line). Never a secret: a credential sits in a file of its own
that the entry does not list. Every read and write goes through the agent's Files verbs on its
`data` root (`<app>/<volume>/<path>`), which refuse links and HMC's own state.
"""
from __future__ import annotations

import io

from . import catalogue, files

ROOT = "data"
MAX = 1 << 20                  # one file; configuration, not data
TREE_MAX = 200                 # files under one folder spec


class Error(ValueError):
    """An app file that cannot be read or written, said for the plan or the page."""


def specs(app: str) -> list[str]:
    """The `files` of the app's catalogue entry; empty for any other app."""
    hit = catalogue.entry_of(app)
    return list(hit[1].get("files") or []) if hit else []


def declared(app: str, key: str) -> bool:
    """Whether `key` is one of the app's files: a spec itself, or under a folder spec."""
    if not key or key.endswith("/") or any(x in ("", ".", "..") for x in key.split("/")):
        return False
    return any(key == s or (s.endswith("/") and key.startswith(s)) for s in specs(app))


def _tree(who: str, app: str, folder: str) -> list[str]:
    out, todo = [], [folder.rstrip("/")]
    while todo:
        at = todo.pop()
        try:
            listing = files.listing(who, ROOT, f"{app}/{at}")
        except files.Refused as e:
            raise Error(f"{app}: {at}/: {e}") from None
        for e in listing["entries"]:
            if e["type"] == "dir":
                todo.append(f"{at}/{e['name']}")
            elif e["type"] == "file":
                out.append(f"{at}/{e['name']}")
        if len(out) > TREE_MAX:
            raise Error(f"{app}: {folder} holds more than {TREE_MAX} files")
    return sorted(out)


def _read(who: str, app: str, key: str) -> list[str]:
    try:
        size, chunks = files.download(who, ROOT, f"{app}/{key}")
    except files.Refused as e:
        raise Error(f"{app}: {key}: {e}") from None
    if size > MAX:
        raise Error(f"{app}: {key} is over {MAX >> 20} MiB")
    try:
        return b"".join(chunks).decode().split("\n")
    except UnicodeDecodeError:
        raise Error(f"{app}: {key} is not UTF-8 text") from None


def read(who: str, app: str) -> dict[str, list[str]]:
    """{key: lines} of every declared file there is; a missing single file is left out."""
    out = {}
    for s in specs(app):
        if s.endswith("/"):
            for key in _tree(who, app, s):
                out[key] = _read(who, app, key)
            continue
        try:
            out[s] = _read(who, app, s)
        except Error as e:
            if "No such file" not in str(e):
                raise
    return out


def lines_errors(at: str, v) -> list[str]:
    if not isinstance(v, list) or any(not isinstance(x, str) or "\n" in x for x in v):
        return [f"{at}: expected the file's lines, a list of strings without newlines"]
    if len("\n".join(v).encode()) > MAX:
        return [f"{at}: over {MAX >> 20} MiB"]
    return []


def write(who: str, app: str, key: str, lines: list[str]) -> None:
    """Writes one declared file, its folders made first; an existing file keeps owner and mode."""
    if not declared(app, key):
        raise Error(f"{app}: {key} is not one of its files")
    *parents, name = key.split("/")
    try:
        for i in range(1, len(parents)):    # the volume itself is the app's; folders under it
            parent = "/".join(parents[:i])
            if parents[i] not in {e["name"] for e in files.listing(who, ROOT, f"{app}/{parent}")["entries"]}:
                files.act(who, {"root": ROOT, "path": f"{app}/{parent}", "action": "mkdir", "name": parents[i]})
        files.upload(who, ROOT, f"{app}/{'/'.join(parents)}", name,
                     io.BytesIO("\n".join(lines).encode()), overwrite=True)
    except files.Refused as e:
        raise Error(f"{app}: {key}: {e}") from None


def write_new(who: str, app: str, key: str, lines: list[str]) -> bool:
    """A starter (catalogue.starters): written only where the file is missing. False when one is
    there already, which stays as it is."""
    *parents, name = key.split("/")
    try:
        if name in {e["name"] for e in files.listing(who, ROOT, f"{app}/{'/'.join(parents)}")["entries"]}:
            return False
    except files.Refused:
        pass                        # a folder under the volume not made yet: write makes it
    write(who, app, key, lines)
    return True


def size(lines: list[str] | None) -> str:
    """A plan's from and to: the file's line count, `absent` for none."""
    if lines is None:
        return "absent"
    n = len(lines) - (lines[-1:] == [""])
    return f"{n} line" + ("" if n == 1 else "s")
