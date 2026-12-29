"""The updates module (hm#325 step 3, docs/architecture.md): hmrelwatch moved into HMC.

For each app HMC deploys, the newest release its registry lists and one decision (update, hold,
current, floating) with its reason. The tick (attention.refresh_updates) keeps the rows; an
`update` or `hold` is an attention item, so the Alarm chat gets each release once. Nothing
updates itself.

From tags alone: a registry lists tags, not release notes, so hmrelwatch's breaking-marker scan
has nothing to read here and the reason says only what the tags show. The agent's `like` listing
already drops rc, beta and variant tags of a third-party repository.
"""
from __future__ import annotations

import re

DECISIONS = ("update", "hold", "current", "floating")
PROVEN_DAYS = 7         # how long ago an app took a version for the catalogue to follow it
PUT_IN = ("update", "refresh", "deploy", "reinstall", "takeover", "move")   # operations that start an image


def numbers(tag: str) -> tuple[int, ...]:
    """Our own `vNNNN` is VERSION x.yy.z without dots (`v2321` = 2.32.1); any other tag is its
    digit runs (`v0.43.0`, `3.1.2.1076-1-ls262`, `11`). () when the tag names no number."""
    m = re.fullmatch(r"v(\d{4})", tag or "")
    if m:
        n = int(m.group(1))
        return (n // 1000, n // 10 % 100, n % 10)
    return tuple(int(x) for x in re.findall(r"\d+", tag or ""))


def shape(tag: str) -> str:
    """The agent's tag_shape: `v3.15.0` and `v3.16.1` share one, `v3.16.1-rc.0` does not."""
    return re.sub(r"\d+", "#", tag or "")


def newer(running: str, tags) -> list[str]:
    """The tags shaped as `running` and above it, newest first. A tag of another shape is
    another line (a variant, a prerelease), not a newer release of this one."""
    cur = numbers(running)
    if not cur:
        return []
    up = [t for t in tags if shape(t) == shape(running) and numbers(t) > cur]
    return sorted(dict.fromkeys(up), key=numbers, reverse=True)


def in_line(tag: str, line: str | None) -> bool:
    """Is the tag a release of `line` (`8.0.40` of `8.0`)? Every tag is when there is no line."""
    want = numbers(line or "")
    return numbers(tag)[:len(want)] == want


def supported(running: str | None, tags, line: str | None) -> list[str]:
    """The tags without those above the catalogue entry's `line`, so that no automatic update
    leaves it (mongo 8.0 to 8.3 reads as a minor). An app the operator already took above the
    line follows its own releases."""
    want = numbers(line or "")
    if not want or numbers(running or "")[:len(want)] > want:
        return list(tags)
    return [t for t in tags if numbers(t)[:len(want)] <= want]


def proven(history, now: float, days: int = PROVEN_DAYS) -> list[dict]:
    """The images an app ran and kept, newest number first: [{image, tag, since}]. `history` is its
    `ops` rows, oldest first.

    Kept = an operation put the image in and ended ok at least `days` ago, and the app was not
    removed inside those days. A later release in its place does not count against it: a product
    released twice a week would otherwise never prove one. Going back to an older version does,
    and so does an operation with that image that did not end ok, unless a later one held."""
    rows = [r for r in history if r["state"] != "running" and r["finished"]]
    out: dict[str, int] = {}
    for i, r in enumerate(rows):
        image, was = r["to_image"], r["from_image"]
        tag = _tag(image)
        if r["kind"] == "rollback" or (r["state"] == "ok" and image and was
                                       and _tag(was) in newer(tag, [_tag(was)])):
            out.pop(was, None)
        if not image or r["kind"] not in PUT_IN:
            continue
        if r["state"] != "ok":
            out.pop(image, None)
            continue
        soon = r["finished"] + days * 86400
        if soon > now or any(n["kind"] == "uninstall" and n["state"] == "ok" and n["finished"] < soon
                             for n in rows[i + 1:]):
            continue
        out.setdefault(image, r["finished"])
    found = [{"image": k, "tag": _tag(k), "since": v} for k, v in out.items()]
    return sorted(found, key=lambda f: numbers(f["tag"]), reverse=True)


def _tag(image: str | None) -> str:
    return (image or "").rpartition(":")[2]


def decide(running: str | None, tags, error: str | None = None, latest: bool = False) -> dict:
    """{decision, newest, reason}. `error` is a failed listing: a numbered tag is then held
    (nothing says the newest is safe) and an unnumbered one floats; never `current` on no
    evidence. `latest` is the catalogue entry's standing approval: no step is held."""
    running = running or ""
    cur = numbers(running)
    if error:
        return {"decision": "hold" if len(cur) >= 3 else "floating", "newest": None,
                "reason": f"newest unknown: {error}"}
    if not cur:
        return {"decision": "floating", "newest": None,
                "reason": f"{running or 'no tag'} names no version, so nothing compares with it"}
    up = newer(running, tags)
    if len(cur) < 3:
        # A bare major or minor (forgejo `11`) moves inside its own line with each pull and
        # never reaches the next one: say so when the newest is outside it.
        if not up:
            return {"decision": "floating", "newest": None,
                    "reason": f"{running} follows its own line; nothing newer listed"}
        return {"decision": "floating", "newest": up[0],
                "reason": f"{running} follows its own line and never reaches {up[0]}: the pin has to move"}
    if not up:
        return {"decision": "current", "newest": None, "reason": "nothing newer listed"}
    new = numbers(up[0])
    if latest and (new[0] != cur[0] or cur[0] == 0 and new[1] != cur[1]):
        return {"decision": "update", "newest": up[0], "reason": "its entry always takes the latest release"}
    if new[0] != cur[0]:
        return {"decision": "hold", "newest": up[0], "reason": f"major {cur[0]} to {new[0]}: read its release notes"}
    if cur[0] == 0 and new[1] != cur[1]:
        return {"decision": "hold", "newest": up[0],
                "reason": f"0.x minor {cur[1]} to {new[1]}: a 0.x release may break, read its notes"}
    kind = "minor" if new[1] != cur[1] else "patch"
    return {"decision": "update", "newest": up[0], "reason": f"{kind} within major {cur[0]}"}
