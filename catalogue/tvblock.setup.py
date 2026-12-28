"""tvblock's settings, the form HMC shows on its app page (S7a D5a, docs/architecture.md).

Runs inside iSponsorBlockTV's own image (catalogue/tvblock.yaml `setup`), in a one-off
container on the app's data volume, so it works when the app is not running: a fresh
install has no config.json and does not start until a TV is paired. It changes the config
only through the product's code: `helpers.Config` loads it (defaults when there is none)
and saves it, and `ApiHelper.pair_with_code` pairs a TV, exactly as `setup-cli` does.

One request as JSON on stdin, one answer as JSON on stdout. The YouTube API key is never
answered, only whether it is set; an empty one on save keeps it.
"""
import asyncio
import contextlib
import json
import sys

sys.path.insert(0, "/app")
DATA = "/app/data"
CATEGORIES = [("sponsor", "Sponsor"), ("selfpromo", "Self promotion"), ("intro", "Intro"),
              ("outro", "Outro"), ("music_offtopic", "Music: off-topic"),
              ("interaction", "Interaction reminder"), ("exclusive_access", "Exclusive access"),
              ("preview", "Preview or recap"), ("filler", "Filler"), ("hook", "Hook or greetings"),
              ("poi_highlight", "Highlight")]
TOGGLES = [("skip_ads", "Skip ads when YouTube allows it"), ("mute_ads", "Mute ads"),
           ("auto_play", "Keep autoplay on"),
           ("skip_count_tracking", "Report skips to SponsorBlock (counts only)")]


def config():
    from iSponsorBlockTV import helpers
    return helpers.Config(DATA)


def options(cf):
    """The known categories, then any other the config already has (one a newer
    SponsorBlock added, or set by hand): offered under its own id, so a save keeps it."""
    known = {c for c, _ in CATEGORIES}
    return [list(c) for c in CATEGORIES] + [[c, c] for c in cf.skip_categories or []
                                             if isinstance(c, str) and c not in known]


def read(cf):
    devices = [{"id": d.get("screen_id", ""), "label": d.get("name") or "TV"}
               for d in cf.devices or []]
    return {"fields": [
        {"name": "devices", "kind": "list", "label": "Paired TVs", "items": devices,
         "remove": "remove", "empty": "No TV is paired; tvblock does not start until one is."},
        {"name": "pair", "kind": "action", "label": "Pair a TV",
         "hint": "On the TV: YouTube, Settings, Link with TV code. Type the code it shows.",
         "input": "TV code", "pattern": "[0-9 ]{12,15}", "button": "Pair"},
        {"name": "skip_categories", "kind": "choices", "label": "Skip",
         "options": options(cf), "value": list(cf.skip_categories or [])},
        *({"name": k, "kind": "toggle", "label": label, "value": bool(getattr(cf, k, False))}
          for k, label in TOGGLES),
        {"name": "channel_whitelist", "kind": "lines", "label": "Never skip on these channels",
         "hint": "One YouTube channel id per line (UC...).",
         "value": [c.get("id", "") for c in cf.channel_whitelist or []]},
        {"name": "apikey", "kind": "secret", "label": "YouTube API key",
         "hint": "Optional; only the channel whitelist needs it.", "set": bool(cf.apikey)},
    ]}


def save(cf, values):
    cats = values.get("skip_categories", [])
    known = {c for c, _ in options(cf)}
    if not isinstance(cats, list) or not set(cats) <= known:
        return {"error": "Unknown skip category."}
    cf.skip_categories = cats
    for k, _ in TOGGLES:
        setattr(cf, k, values.get(k) is True)
    ids = values.get("channel_whitelist", [])
    if not isinstance(ids, list) or any(not isinstance(i, str) or not i.startswith("UC")
                                        or len(i) != 24 for i in ids):
        return {"error": "A channel id is UC followed by 22 characters."}
    names = {c.get("id"): c.get("name") for c in cf.channel_whitelist or []}
    cf.channel_whitelist = [{"id": i, "name": names.get(i) or i} for i in ids]
    key = values.get("apikey")
    if isinstance(key, str) and key.strip():
        cf.apikey = key.strip()
    cf.save()
    return {"ok": True, "message": "Saved.", "restart": True}


async def _pair(cf, code):
    from iSponsorBlockTV import api_helpers, config_setup
    async with await config_setup.create_web_session(cf.use_proxy) as web:
        return await api_helpers.ApiHelper(cf, web).pair_with_code(code)


def pair(cf, value):
    code = "".join(str(value or "").split())
    if not code.isdigit() or not 12 <= len(code) <= 15:
        return {"error": "The TV code is 12 digits."}
    try:
        dev = asyncio.run(_pair(cf, code))
    except Exception as e:  # the product's own words: an expired code, no network
        return {"error": f"Pairing failed: {e}"[:200]}
    if not dev:
        return {"error": "Pairing failed. Restart the YouTube app on the TV and try a new code."}
    devices = [d for d in cf.devices or [] if d.get("screen_id") != dev["screen_id"]]
    cf.devices = devices + [{"screen_id": dev["screen_id"], "name": dev["name"], "offset": 0}]
    if not cf.skip_categories:      # a fresh config has none, and then nothing is skipped
        cf.skip_categories = ["sponsor"]
    cf.save()
    return {"ok": True, "message": f"Paired {dev['name']}.", "restart": True}


def remove(cf, ident):
    left = [d for d in cf.devices or [] if d.get("screen_id") != ident]
    if len(left) == len(cf.devices or []):
        return {"error": "No such TV."}
    cf.devices = left
    cf.save()
    return {"ok": True, "message": "TV removed.", "restart": True}


def main():
    req = json.loads(sys.stdin.read() or "{}")
    with contextlib.redirect_stdout(sys.stderr):      # the product prints; the answer is ours
        cf = config()
        op = req.get("op")
        out = (read(cf) if op == "read" else save(cf, req.get("values") or {}) if op == "save"
               else pair(cf, req.get("value")) if op == "pair"
               else remove(cf, req.get("id")) if op == "remove"
               else {"error": f"unknown op {op!r}"})
    json.dump(out, sys.stdout)


main()
