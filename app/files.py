"""HMC#33 Files (docs/architecture.md): the HMC half. Nothing here decides what may be touched:
the agent holds the roots, refuses a path outside them, a link, and HMC's own state. This module
only turns a page's form into agent calls, an upload into chunks and a download back into a
stream. Every call goes through agent.call, so each is in the audit."""
from __future__ import annotations

import base64

from . import agent

CHUNK = 4 << 20               # hmc_agent.FILES_CHUNK
UPLOAD_MAX = 1 << 30          # one request's files together; the agent has no limit of its own


class Refused(ValueError):
    """What the page shows: the agent's refusal or a form error."""


def _call(who: str, verb: str, **args):
    try:
        return agent.call(who, verb, **args)
    except agent.Error as e:
        raise Refused(str(e)) from None


def roots(who: str) -> list[dict]:
    return _call(who, "files.list")["roots"]


def listing(who: str, root: str, path: str) -> dict:
    return _call(who, "files.list", root=root, path=path)


def join(path: str, name: str) -> str:
    return "/".join(x for x in (path.strip("/"), name.strip("/")) if x)


def upload(who: str, root: str, path: str, name: str, fh, overwrite: bool = False) -> dict:
    """One file from a spooled upload, CHUNK by CHUNK; the last one renames it into place."""
    if not name or "/" in name:
        raise Refused(f"{name or 'the file'}: not a name")
    off, out = 0, None
    chunk = fh.read(CHUNK)
    while True:
        nxt = fh.read(CHUNK) if len(chunk) == CHUNK else b""
        out = _call(who, "files.write", root=root, path=join(path, name), offset=off,
                    data=base64.b64encode(chunk).decode(), final=not nxt, overwrite=overwrite)
        off += len(chunk)
        if not nxt:
            return out
        chunk = nxt


def download(who: str, root: str, path: str):
    """(size, generator of bytes). The first chunk is read before the response starts, so a
    refusal is a page, not a broken download."""
    first = _call(who, "files.read", root=root, path=path, offset=0)

    def chunks():
        r = first
        while True:
            data = base64.b64decode(r["data"])
            yield data
            if r["eof"] or not data:
                return
            r = _call(who, "files.read", root=root, path=path, offset=r["offset"] + len(data))
    return first["size"], chunks()


def act(who: str, f: dict) -> str:
    """A page action other than upload; returns the MESSAGES code."""
    root, path, action = f.get("root", ""), f.get("path", ""), f.get("action", "")
    target = join(path, f.get("target", ""))
    if action == "mkdir":
        _call(who, "files.mkdir", root=root, path=join(path, f.get("name", "").strip()))
        return "files-made"
    if action == "rename":
        _call(who, "files.rename", root=root, path=target, to=f.get("to", "").strip())
        return "files-moved"
    if action == "delete":
        _call(who, "files.delete", root=root, path=target)
        return "files-deleted"
    if action == "chmod":
        _call(who, "files.chmod", root=root, path=target, mode=f.get("mode", "").strip())
        return "files-mode"
    if action == "chown":
        try:
            uid, gid = int(f.get("uid", "")), int(f.get("gid", ""))
        except ValueError:
            raise Refused("owner: a numeric uid and gid") from None
        _call(who, "files.chown", root=root, path=target, uid=uid, gid=gid)
        return "files-owner"
    raise Refused("unknown action")
