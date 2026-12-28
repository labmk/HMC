"""The household's HMRadio: its alarm on a System page (hmradio#2).

The radio lives on the home network and a phone away from home cannot reach it; HMC can. HMC
keeps only the radio's address. The alarm stays on the radio: every view reads it there and every
save writes it there, so its own page, Telegram and this one never disagree. The radio leaves
playback and the alarm open on the LAN, so there is no key to keep.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from . import db, settings, webos

KEY = "radio.host"
TIMEOUT = 5.0
LIMIT = 1048576
FIELDS = ("enabled", "hour", "minute", "days", "station", "volume")
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class Error(Exception):
    """`status` 400: the radio refused the values, in its words; 502: it did not answer."""

    def __init__(self, text: str, status: int = 502):
        super().__init__(text)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None         # the address is a private one; an answer must not send HMC elsewhere


def _call(host: str, path: str, body: dict | None = None):
    """One request to the radio. Replaced in tests."""
    req = urllib.request.Request(f"http://{host}/api/{path}", method="GET" if body is None else "PUT",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=TIMEOUT) as r:
            return json.loads(r.read(LIMIT))
    except urllib.error.HTTPError as e:
        if e.code == 400:
            try:
                raise Error(str(json.loads(e.read(65536))["detail"])[:300], 400)
            except (ValueError, KeyError, TypeError):
                pass
        raise Error(f"the radio answered {e.code}")
    except (OSError, ValueError):
        raise Error("the radio does not answer")


def view(con) -> dict:
    """{host, alarm, stations, error}: alarm is None when there is no address or no answer."""
    host = settings.get(KEY, con)
    out = {"host": host, "alarm": None, "stations": [], "error": ""}
    if not host:
        return out
    try:
        alarm, stations = _call(host, "alarm"), _call(host, "stations")
        out["alarm"] = {**{k: alarm[k] for k in FIELDS}, "next": alarm.get("next")}
        out["stations"] = [{"id": s["id"], "name": s["name"]} for s in stations]
    except Error as e:
        out["error"] = str(e)
    except (KeyError, TypeError):
        out["alarm"], out["error"] = None, "this address does not answer as an HMRadio"
    return out


def set_host(con, actor: str, host) -> None:
    """The radio's private IPv4 address, or empty to forget it. Raises ValueError."""
    host = host.strip() if isinstance(host, str) else None
    if host is None or host and not webos.host_ok(host):
        raise ValueError("host is the radio's private IPv4 address")
    settings.put(con, actor, KEY, host)


def set_alarm(con, actor: str, changes) -> dict:
    """Write the given fields to the radio, which checks them; the others keep their value."""
    if not isinstance(changes, dict) or not changes or set(changes) - set(FIELDS):
        raise Error("JSON body with any of " + ", ".join(FIELDS), 400)
    host = settings.get(KEY, con)
    if not host:
        raise Error("enter the radio's address first", 400)
    out = _call(host, "alarm", changes)
    db.audit(con, actor, "radio.alarm", host, json.dumps(changes, sort_keys=True))
    return out if isinstance(out, dict) else {}


def from_form(f: dict) -> dict:
    """The page's form as the radio's fields: every one is sent, a cleared box is a no."""
    m = _TIME.match(f.get("time", ""))
    if not m:
        raise Error("time is HH:MM", 400)
    number = lambda v: int(v) if re.fullmatch(r"\d{1,9}", v) else None
    volume = number(f.get("volume", ""))
    if volume is None:
        raise Error("volume: 5 to 100", 400)
    return {"enabled": bool(f.get("enabled")), "hour": int(m[1]), "minute": int(m[2]),
            "days": [d for d in range(7) if f.get(f"day{d}")],
            "station": number(f.get("station", "")), "volume": volume}
