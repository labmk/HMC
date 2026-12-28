"""Routing per person (HMC#670 phase 3): a target names a product, the person gets their instance.

A kind rule, a scored rule, a workflow and the default target store an app name, which is also its
product's name for an app from before instances. At send time HMC resolves it to the instance of
that product the item's person reaches: the only one, else the one they chose on Account, else the
only one they administer (a requested instance makes its asker `admin`), else the named one, else
the first by name. One answer for any input, so a rule never copies one item twice. The phone's
photo library resolves the same way (syncboard.photo_app), so each person's board names their own.
"""
from __future__ import annotations

from . import access, db, registry


def product_of(con, name: str) -> str:
    """The product `name` is an instance of; a name that is no app is taken as a product."""
    row = registry.get(con, name)
    return (row["product"] or row["app"]) if row else name


def of_product(con, product: str) -> list:
    """The enrolled instances of a product, by name."""
    return [r for r in registry.enrolled(con) if (r["product"] or r["app"]) == product]


def reached(con, product: str, handle: str) -> list:
    """The instances of a product this person has a grant in."""
    return [r for r in of_product(con, product) if access.level(con, r["app"], handle) != "off"]


def chosen(con, handle: str, product: str) -> str | None:
    r = con.execute("SELECT app FROM instance_choice WHERE handle=? AND product=?", (handle, product)).fetchone()
    return r["app"] if r else None


def resolve(con, name: str, handle: str, rows: list | None = None):
    """The person's instance of `name`'s product, or None when they reach none. `rows` narrows the
    candidates (instances that take this type, say); each must be an instance of the product."""
    product = product_of(con, name)
    cand = reached(con, product, handle)
    if rows is not None:
        keep = {r["app"] for r in rows}
        cand = [r for r in cand if r["app"] in keep]
    if len(cand) <= 1:
        return cand[0] if cand else None
    by = {r["app"]: r for r in cand}
    pick = chosen(con, handle, product)
    if pick in by:
        return by[pick]
    own = [r for r in cand if access.level(con, r["app"], handle) == "admin"]
    if len(own) == 1:
        return own[0]
    return by.get(name) or cand[0]


def choices(con, handle: str) -> list[dict]:
    """[{product, apps: [(app, display)], app}] for each product this person reaches more than one
    instance of: what Account offers to choose, and the instance their items go to now."""
    out = []
    for product in sorted({r["product"] or r["app"] for r in registry.enrolled(con)}):
        cand = reached(con, product, handle)
        if len(cand) > 1:
            out.append({"product": product, "apps": [(r["app"], r["label"] or r["name"] or r["app"]) for r in cand],
                        "app": resolve(con, product, handle)["app"]})
    return out


def choose(con, handle: str, product: str, app: str) -> str | None:
    """Record the person's instance of a product; None, or why it was refused."""
    if app not in {r["app"] for r in reached(con, product, handle)}:
        return f"{app}: not an instance of {product} you can open"
    con.execute("INSERT INTO instance_choice(handle, product, app) VALUES (?,?,?) "
                "ON CONFLICT(handle, product) DO UPDATE SET app=excluded.app", (handle, product, app))
    db.audit(con, handle, "instance.choose", app, product)
    return None
