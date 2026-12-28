"""Deployment settings as a delta over what the image ships (docs/architecture.md, HMC#137).

The Harvester add-on model: the operator's changes are **stored as a delta, never merged into
the baseline**, so an update that changes the baseline keeps them without HMC knowing what
each key means.

- **baseline**: what HMC would deploy with no operator input, the image's `hm.deploy` label plus
  the house's half (catalogue.manifest). Null for an app that has no label, or was deployed
  before S6d: then the stored manifest is edited directly and there is no delta.
- **overrides**: an RFC 7386 JSON merge patch over the baseline. `None` removes a key; a list is
  replaced whole, as the RFC says.
- **effective**: `compose(baseline, overrides, house)`, which is what `app_ops.manifest` holds and
  every older path (rollback, move, restart) keeps reading.

**House keys are never in a delta.** `image` is set by Update, `rootful` by Move, `secrets` names
values HMC does not keep (an apply with other names needs the values), and the four trust
variables are HMC's to set (catalogue.manifest writes them last for the same reason);
`resources.tunnel` is the Public name fold's (edge.py), and dropping it here would remove a
connector whose tunnel and DNS record stay behind. They are carried from the source the caller
names, so a YAML edit cannot reach them.

**The delta is derived, not stored**: `delta(baseline, manifest)`. Older paths (edge publish, move,
rollback) write the manifest directly; a stored delta would drift from what they wrote.
"""
from __future__ import annotations

import copy

HOUSE = ("image", "rootful", "secrets")
TRUST = ("_HMC_JWKS", "_HMC_AUD", "_MANAGED_BY", "_BASE_PATH", "_HMC_URL", "_DISPLAY_NAME")
# Resources the house owns: the tunnel (HMC publishes it) and the app key slot (contract 1.65,
# appstate.with_key), added to every HM app's manifest at its next Update whatever its baseline
# says, so neither is ever the operator's delta.
HOUSE_RESOURCES = ("tunnel", "hmc_key")


def merge(base, patch):
    """RFC 7386 apply. Neither argument is changed."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = merge(out.get(k), v)
    return out


def diff(base, target) -> dict:
    """The smallest merge patch with merge(base, diff(base, target)) == target, both dicts."""
    out = {}
    for k in base:
        if k not in target:
            out[k] = None
    for k, v in target.items():
        if k not in base:
            out[k] = copy.deepcopy(v)
        elif isinstance(v, dict) and isinstance(base[k], dict):
            d = diff(base[k], v)
            if d:
                out[k] = d
        elif v != base[k]:
            out[k] = copy.deepcopy(v)
    return out


def is_trust(name: str) -> bool:
    return any(name.endswith(s) for s in TRUST)


def strip(m: dict | None) -> dict:
    """`m` without the house keys and trust variables: the part a delta may touch."""
    out = {k: copy.deepcopy(v) for k, v in (m or {}).items() if k not in HOUSE}
    if isinstance(out.get("env"), dict):
        out["env"] = {k: v for k, v in out["env"].items() if not is_trust(k)}
    if isinstance(out.get("resources"), dict) and set(HOUSE_RESOURCES) & set(out["resources"]):
        out["resources"] = {k: v for k, v in out["resources"].items() if k not in HOUSE_RESOURCES}
        if not out["resources"]:
            del out["resources"]
    return out


def house(m: dict | None) -> dict:
    """The house half of `m`: HOUSE keys, and the trust variables under `env`."""
    m = m or {}
    out = {k: copy.deepcopy(m[k]) for k in HOUSE if k in m}
    env = {k: v for k, v in (m.get("env") or {}).items() if is_trust(k)}
    if env:
        out["env"] = env
    res = {k: copy.deepcopy(v) for k, v in (m.get("resources") or {}).items()
           if k in HOUSE_RESOURCES and v is not None}
    if res:
        out["resources"] = res
    return out


def compose(baseline: dict, overrides: dict | None, house_of: dict) -> dict:
    """The effective manifest: the delta over the baseline, then the house half of `house_of`."""
    eff = merge(strip(baseline), strip(overrides or {}))
    h = house(house_of)
    for k in HOUSE:
        if k in h:
            eff[k] = h[k]
    if "env" in h:
        eff["env"] = {**(eff.get("env") or {}), **h["env"]}
    if "resources" in h:
        eff["resources"] = {**(eff.get("resources") or {}), **h["resources"]}
    return eff


def delta(baseline: dict, effective: dict) -> dict:
    """The overrides that turn `baseline` into `effective`, house keys left out."""
    return diff(strip(baseline), strip(effective))


def leaves(patch: dict, prefix: tuple = ()) -> list[tuple[tuple, object]]:
    """[(path, value)] of a patch: a dict is walked, anything else (a list, None) is a leaf."""
    out = []
    for k, v in patch.items():
        if isinstance(v, dict) and v:
            out += leaves(v, prefix + (k,))
        else:
            out.append((prefix + (k,), v))
    return out


MISSING = object()


def get(doc, path: tuple):
    for k in path:
        if not isinstance(doc, dict) or k not in doc:
            return MISSING
        doc = doc[k]
    return doc


def drop(patch: dict, path: tuple) -> dict:
    """`patch` without the leaf at `path` (and without dicts it leaves empty)."""
    out = copy.deepcopy(patch)
    stack, node = [], out
    for k in path[:-1]:
        if not isinstance(node.get(k), dict):
            return out
        stack.append((node, k))
        node = node[k]
    node.pop(path[-1], None)
    while stack and not node:
        parent, k = stack.pop()
        parent.pop(k)
        node = parent
    return out


def label(path: tuple) -> str:
    return ".".join(str(k) for k in path)


def conflicts(old_baseline: dict | None, new_baseline: dict, overrides: dict) -> list[dict]:
    """The 3-way rule, as kubectl apply: an overridden key whose baseline value changed between
    the two images is the operator's to decide. With no old baseline every overridden key is,
    because nothing says which side changed it.

    [{path, mine, was, shipped}], values as stored (MISSING shown as absent by the caller)."""
    old, new = strip(old_baseline) if old_baseline is not None else None, strip(new_baseline)
    out = []
    for path, mine in leaves(strip(overrides)):
        was = get(old, path) if old is not None else MISSING
        shipped = get(new, path)
        if old is not None and was == shipped:
            continue
        if mine is None and shipped is MISSING:
            continue            # removed here, and the new image does not have it either
        if mine is not None and mine == shipped:
            continue            # the image now ships what the operator had set
        out.append({"path": path, "mine": mine, "was": was, "shipped": shipped})
    return out
