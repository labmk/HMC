"""What the images of HMC's apps say of themselves, kept so that no page asks a registry (HMC#735):
an image's `hm.deploy` and `hm.changes` labels in `image_labels`. An install and an update write what
they read, the attention tick reads what is missing, and a page that finds nothing starts the read
and shows the rest."""
from __future__ import annotations

import json
import threading
import time

from . import agent, db

RETRY = 900              # a label that could not be read is asked again after this
KEEP = 90 * 86400        # a label of an image nothing runs any more
_failed: dict = {}       # image -> when its read failed
_reading: set = set()
_guard = threading.Lock()


def read(who: str, image: str) -> dict:
    """The agent's answer {digest, label, changes}, from the registry now, and kept."""
    out = agent.call(who, "deploy_label", image=image)
    con = db.connect()
    try:
        con.execute("INSERT OR REPLACE INTO image_labels (image, digest, label, changes, at) VALUES (?,?,?,?,?)",
                    (image, out.get("digest"), out.get("label"), out.get("changes"), int(time.time())))
    finally:
        con.close()
    return out


def known(image: str):
    """The kept row, or None when the image's labels were never read."""
    con = db.connect()
    try:
        return con.execute("SELECT * FROM image_labels WHERE image=?", (image,)).fetchone()
    finally:
        con.close()


def _try(image: str):
    """`read` once for all who ask, and not again for RETRY seconds after it failed."""
    with _guard:
        if image in _reading or time.monotonic() - _failed.get(image, -RETRY) < RETRY:
            return None
        _reading.add(image)
    try:
        return read("hmc", image)
    except agent.Error:
        _failed[image] = time.monotonic()
        return None
    finally:
        with _guard:
            _reading.discard(image)


def soon(image: str) -> None:
    """Read it behind the page that missed it."""
    threading.Thread(target=_try, args=(image,), daemon=True, name="image-label").start()


def changes(image: str) -> str:
    """The changelog the image carries, for the background's update check: it may wait."""
    row = known(image) or _try(image)
    return (row["changes"] if row else None) or ""


def refresh(con, now: float) -> None:
    """The tick: the labels of every image HMC deploys that carries one and is not known yet."""
    from . import catalogue
    run = {r["app"]: json.loads(r["manifest"]).get("image") or ""
           for r in con.execute("SELECT app, manifest FROM app_ops WHERE manifest IS NOT NULL")}
    for app, image in run.items():
        if labelled(app, image) and not known(image):
            _try(image)
    marks = ",".join("?" * len(run))
    con.execute(f"DELETE FROM image_labels WHERE at < ? AND image NOT IN ({marks})", (int(now - KEEP), *run.values()))


def labelled(app: str, image: str) -> bool:
    """Whether an image can carry HMC's label: not a third-party product's, nor one built here."""
    from . import catalogue
    return bool(image) and not image.startswith("localhost/") and "@" not in image and not catalogue.entry_of(app)
