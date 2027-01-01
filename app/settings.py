"""HMC's own settings (docs/architecture.md, G14: no setting needs a shell).

Four plain settings live in the `settings` table; the alarm's Telegram bot token is the one secret
HMC keeps for itself, in a file beside the Cloudflare token (same reason: the alarm must fire with
no admin present, so the text has to be there). `get(key)` answers: what was saved on the page,
else the environment seed, else the default. The environment is a SEED only: it is read at every
call, so a save takes effect for the next reader with no restart, and a value saved on the page
always wins over whatever the pod manifest says. A seed that no longer validates is ignored with
one line in the journal, because the page could not have saved it and a bad one must not stop HMC.

Every reader calls this at USE, never at import (an import-time constant is what needed a restart).
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

# The module, not `fp` from it: central -> registry -> settings would otherwise stop on a
# half-initialised central when a test (or tool) imports models or registry first.
from . import central, config, db

TG_API = os.environ.get("HMC_TG_API", "https://api.telegram.org").rstrip("/")

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)*$")
_CHAT = re.compile(r"^(?:-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31})$")
_BOT = re.compile(r"^\d{4,}:[A-Za-z0-9_-]{8,}$")


def _host(value: str) -> str:
    """A hostname or an IP address; nothing else (no scheme, port, path or space)."""
    v = value.strip().lower()
    try:
        ipaddress.ip_address(v)
        return v
    except ValueError:
        pass
    if len(v) > 253 or not _HOST.match(v):
        raise ValueError(f"{value!r} is not a hostname or an IP address")
    return v


def _registry(value: str) -> str:
    """hostname[:port]: the host an image reference names, compared as text in ops.tags."""
    v = value.strip().lower()
    host, sep, port = v.partition(":")
    if "/" in v or "://" in v:
        raise ValueError("a registry is a host name, with an optional port, and no scheme or path")
    _host(host)
    if sep and not (port.isdigit() and 0 < int(port) < 65536):
        raise ValueError(f"{port!r} is not a port")
    return v


def _upstream(value: str) -> str:
    return _host(value)


def _local_hosts(value: str) -> str:
    items = [_host(h) for h in value.split(",") if h.strip()]
    if not items:
        raise ValueError("name at least one host")
    return ",".join(dict.fromkeys(items))


def _radio(value: str) -> str:
    from . import webos     # late: it needs devices, which import this module's readers
    value = value.strip()
    if value and not webos.host_ok(value):
        raise ValueError("a private IPv4 address")
    return value


def _chat(value: str) -> str:
    v = value.strip()
    if not _CHAT.match(v):
        raise ValueError("a chat id is a number (negative for a group) or @channelname")
    return v


def _onoff(value: str) -> str:
    v = value.strip().lower() or "off"      # a form that predates the key leaves it empty
    if v not in ("on", "off"):
        raise ValueError("on or off")
    return v


def _app_name(value: str) -> str:
    v = value.strip().lower()
    if v and not re.fullmatch(r"[a-z][a-z0-9]{1,23}", v):
        raise ValueError("an app name: lower-case letters and digits, starting with a letter")
    return v


def _modules(value: str) -> str:
    """A comma list of module names (modules.py), kept in the modules' own order."""
    from .modules import NAMES      # late: modules imports this module
    got = {n.strip().lower() for n in value.split(",") if n.strip()}
    bad = sorted(got - set(NAMES))
    if bad:
        raise ValueError(f"{', '.join(bad)}: not a module ({', '.join(NAMES)})")
    return ",".join(n for n in NAMES if n in got)


def _int(value: str, lo: int, hi: int) -> str:
    v = value.strip()
    if not v.isdigit() or not lo <= int(v) <= hi:
        raise ValueError(f"a whole number from {lo} to {hi}")
    return str(int(v))


def _money(value: str) -> str:
    """An amount in the household currency, 0 to 10 000, two decimals; a comma is a decimal comma."""
    v = value.strip().replace(",", ".")
    try:
        x = float(v)
    except ValueError:
        raise ValueError("an amount, like 5 or 2,50") from None
    if not 0 <= x <= 10_000:
        raise ValueError("an amount from 0 to 10000")
    return f"{x:g}" if x == int(x) else f"{x:.2f}"


def _range(lo: int, hi: int):
    """An _int validator that remembers its bounds, so the form draws a number field with them
    (RANGES below) instead of a free text box nobody can see the limits of."""
    check = lambda v: _int(v, lo, hi)
    check.bounds = (lo, hi)
    return check


_JOURNAL = re.compile(r"^([1-9]\d{0,5})([MG])$")


def _journal_max(value: str) -> str:
    v = value.strip().upper()
    if not _JOURNAL.match(v):
        raise ValueError("a size in megabytes or gigabytes: 500M or 1G")
    return v


def _grade(value: str) -> str:
    v = value.strip().upper()
    if v not in ("S", "M", "L"):
        raise ValueError("S, M or L")
    return v


def _space_auto(value: str) -> str:
    v = value.strip().lower()
    if v not in ("off", "daily", "weekly"):
        raise ValueError("off, daily or weekly")
    return v


_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _quiet(value: str) -> str:
    v = value.strip().replace(" ", "")
    if not v:
        return ""
    a, sep, b = v.partition("-")
    ma, mb = _HHMM.match(a), _HHMM.match(b)
    if not (sep and ma and mb) or a == b:
        raise ValueError("HH:MM-HH:MM, two different times, e.g. 22:00-07:00, or empty")
    return f"{int(ma[1]):02d}:{ma[2]}-{int(mb[1]):02d}:{mb[2]}"


def _url(value: str) -> str:
    """http(s)://host[:port], no path: where HMC and the apps reach a model server."""
    v = value.strip().rstrip("/")
    if not v:
        return ""
    u = urllib.parse.urlsplit(v)
    if u.scheme not in ("http", "https") or not u.hostname or u.path or u.query or u.fragment:
        raise ValueError("an http(s) URL with a host and an optional port, no path")
    _host(u.hostname)
    try:
        u.port
    except ValueError:
        raise ValueError("the port is not a number from 1 to 65535") from None
    return v


def _tier(value: str) -> str:
    v = value.strip()
    if v not in ("", "full", "light", "external", "off"):   # models.TIER_NAMES
        raise ValueError("one of full, light, external, off")
    return v


# docs/architecture.md: the household's location. Each field alone is checked here; the
# top-down rule across them (no city without a country, ...) is location_check's.
def _country(value: str) -> str:
    from . import places
    v = value.strip().upper()
    if v and v not in dict(places.countries()):
        raise ValueError("choose a country from the list")
    return v


def _line(limit: int):
    def check(value: str) -> str:
        v = " ".join(value.split())
        if len(v) > limit:
            raise ValueError(f"at most {limit} characters")
        return v
    return check


def _coord(limit: int):
    """A pin's latitude (90) or longitude (180), kept to 6 places (about 10 cm)."""
    def check(value: str) -> str:
        v = value.strip()
        if not v:
            return ""
        try:
            f = float(v)
        except ValueError:
            raise ValueError("a number in degrees") from None
        if not -limit <= f <= limit:
            raise ValueError(f"between -{limit} and {limit}")
        return f"{f:.6f}"
    return check


_ZIP = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 -]{0,15}$")


def _zip(value: str) -> str:
    v = " ".join(value.split()).upper()
    if v and not _ZIP.match(v):
        raise ValueError("a postcode: letters, digits, spaces and hyphens, at most 16")
    return v


def _one_of(*allowed: str):
    def check(value: str) -> str:
        v = value.strip().lower()
        if v not in allowed:
            raise ValueError(", ".join(allowed[:-1]) + " or " + allowed[-1])
        return v
    return check


def _currency(value: str) -> str:
    v = value.strip().upper()
    if v not in ("EUR", "USD"):
        raise ValueError("EUR or USD")
    return v


def _kwh_price(value: str) -> str:
    """A price per kWh in the household currency, 0 < p <= 10, kept to four decimals. A comma
    is a decimal comma ("0,386") and a "ct" or "¢" suffix means cents ("38,60 ct"): the operator
    types prices the way the bill prints them, and answered 38,60 ct when asked."""
    v = value.strip().replace(",", ".")
    if not v:
        return ""
    cents = v.lower().rstrip(". ").endswith(("ct", "¢"))
    v = v.lower().rstrip(". ").removesuffix("ct").removesuffix("¢").strip()
    try:
        p = float(v) / (100 if cents else 1)
    except ValueError:
        raise ValueError("a price per kWh, like 0.386 or 38,6 ct") from None
    if not 0 < p <= 10:
        raise ValueError("a price per kWh above 0 and at most 10")
    return f"{p:.4f}"


_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _date(value: str) -> str:
    v = value.strip()
    if v and not _DATE.match(v):
        raise ValueError("a date, YYYY-MM-DD")
    return v


def _feed_url(value: str) -> str:
    """The model feed's address (HMC#512): an http(s) URL HMC fetches, with no credentials in it."""
    v = value.strip()
    if not v:
        return ""
    u = urllib.parse.urlsplit(v)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ValueError("an http(s) URL with a host and no user or password")
    return v


def _installation_url(value: str) -> str:
    """A browser destination, never a server fetch or an embedded credential."""
    v = value.strip()
    if not v:
        return ""
    u = urllib.parse.urlsplit(v)
    if (u.scheme not in ("https", "http") or not u.hostname or u.username or u.password
            or any(c.isspace() or ord(c) < 32 for c in v)):
        raise ValueError("an http(s) installation URL without credentials, or empty for the notice")
    try:
        u.port
    except ValueError:
        raise ValueError("the URL port is invalid") from None
    return v


def _rp_id(value: str) -> str:
    """The WebAuthn relying-party ID: empty (the feature is absent) or a hostname that HMC's own
    origin host equals or sits under, WITH the dot. `endswith(rp)` alone accepts
    `evilexample.com` under `example.com`, and the browser would refuse the ID on HMC's real
    name anyway, so a value that cannot work is refused here, not found at the first enrolment."""
    v = value.strip().lower()
    if not v:
        return ""
    if len(v) > 253 or not _HOST.match(v):
        raise ValueError(f"{value!r} is not a domain name")
    try:
        ipaddress.ip_address(v)
    except ValueError:
        pass
    else:
        raise ValueError("a passkey ID is a domain name, not an IP address")
    host = (urllib.parse.urlsplit(config.ORIGIN).hostname or "").lower()
    if host != v and not host.endswith("." + v):
        raise ValueError(f"HMC's address ({host}) is not {v} or under it, so a passkey could not be used here")
    return v


_APPLE_ID = re.compile(r"^[A-Z0-9]{10}\.[A-Za-z0-9][A-Za-z0-9.-]*$")


def _apple_app_ids(value: str) -> str:
    """`TEAMID.bundle.id`, comma separated, or empty: the apps the association file lets use this
    domain's passkeys natively (docs/architecture.md C)."""
    ids = [p.strip() for p in value.split(",") if p.strip()]
    for i in ids:
        if not _APPLE_ID.match(i):
            raise ValueError(f"{i!r} is not TEAMID.bundle.id (a 10-character team ID, a dot, the bundle ID)")
    return ",".join(ids)


def _window(value: str) -> str:
    """A time window that must be set (the automatic updates' hours)."""
    if not value.strip():
        raise ValueError("HH:MM-HH:MM, two different times, e.g. 03:00-05:00")
    return _quiet(value)


def _apps(value: str) -> str:
    """App names, comma-separated (the apps that do not update on their own); `hmc` is HMC."""
    names = sorted({_app_name(v) for v in value.replace(" ", "").split(",") if v})
    return ",".join(names)


def quiet_now(now: float | None = None) -> bool:
    """True inside the quiet hours (local time). A window may cross midnight."""
    return inside(get("attention.quiet"), now)


def inside(spec: str, now: float | None = None) -> bool:
    """True inside an HH:MM-HH:MM window (local time); a window may cross midnight."""
    if not spec:
        return False
    a, b = spec.split("-")
    t = time.localtime(now)
    m = t.tm_hour * 60 + t.tm_min
    start = int(a[:2]) * 60 + int(a[3:])
    end = int(b[:2]) * 60 + int(b[3:])
    return start <= m < end if start < end else (m >= start or m < end)


# key -> (environment seed, default, validator, label, what it does, empty value allowed).
ANDROID_LATEST = "https://github.com/labmk/hmdroid/releases/latest/download/HMC.apk"
MODEL_FEED = "https://raw.githubusercontent.com/labmk/hmmodels/main/models.json"
# What HMC itself wrote into mobile.android_url while it published APKs (HMC <= 2.26).
_SELF_SERVED_APK = re.compile(r"/_hmc/mobile/HMC-[0-9]+\.[0-9]{2}\.[0-9]+\.apk$")

# The environment names are the S6 ones, kept so a pod that sets them still seeds the page.
# A default never names one deployment (docs/architecture.md): they were
# homesrv's LAN address and registry, and a new host's first installs stayed "health unreachable"
# (HMC#37). The defaults are what a rootless HMC pod sees: the host is host.containers.internal,
# loopback is the pod's own. A deployment's own values go in its stack file's env or on the page.
KEYS = {
    "mobile.ios_url": ("HMC_IOS_URL", "", _installation_url, "iOS app URL",
                       "Installation or store URL. Empty: ask the administrator to install the app.", True),
    # HMC no longer publishes or serves the APK: the link is a setting that
    # names hmdroid's moving `latest` release, so a later move (GitHub, Play) edits only this value.
    "mobile.android_url": ("HMC_ANDROID_URL", ANDROID_LATEST, _installation_url, "Android app URL",
                           "APK download or store URL. Default: hmdroid's latest release. Empty: show the "
                           "availability notice.", True),
    "ops.registry": ("HMC_OPS_REGISTRY", "", _registry, "Image registry",
                     "Host (and port) whose image tags the Update list offers. Empty offers only local "
                     "and catalogue images.", True),
    "net.local_hosts": ("HMC_LOCAL_HOSTS", "host.containers.internal,127.0.0.1,localhost", _local_hosts,
                        "Plain-http hosts",
                        "Hosts an app upstream may be plain http on: this server's own addresses, so an "
                        "admin token never crosses the LAN in clear.", False),
    "ops.upstream": ("HMC_AGENT_UPSTREAM", "host.containers.internal", _upstream, "Health-check host",
                     "Host HMC asks for the health of an app it does not govern yet.", False),
    # hmradio#2: set on System > Radio, its own page (radio.py), which checks the address.
    "radio.host": ("HMC_RADIO_HOST", "", _radio, "Radio address",
                   "The HMRadio's IPv4 address in the house. Empty: no radio.", True),
    "alarm.tg_chat": ("HMC_ALERT_TG_CHAT", "", _chat, "Alarm chat",
                      "Telegram chat the alarm posts to.", False),
    # HMC#47 (docs/architecture.md): how often the attention light may post to the Alarm chat.
    "attention.key_hours": ("HMC_ATTENTION_KEY_HOURS", "6", _range(1, 168), "Per item, hours",
                            "At most one message per item in this many hours. A yellow item is sent "
                            "once and never repeats.", False),
    "attention.hour_max": ("HMC_ATTENTION_HOUR_MAX", "10", _range(1, 100), "Per hour, messages",
                           "At most this many item messages per hour; past it one digest says how "
                           "many more are open.", False),
    "attention.quiet": ("HMC_ATTENTION_QUIET", "", _quiet, "Quiet hours",
                        "HH:MM-HH:MM, local time: nothing is sent inside it, held items go out after. "
                        "Empty: no quiet hours.", True),
    # S8b (HMC#53, docs/architecture.md): the household's AI tier and its Ollama, set on the
    # Models fold or the sizing page, not in a fold of their own.
    "ai.tier": ("HMC_AI_TIER", "", _tier, "AI tier",
                "full, light, external or off: which models the household runs.", True),
    # S5 (HMC#10): routing. HMC's own upload limit (an app's max_bytes still applies) and how
    # long receipts are kept; 0 keeps them forever, the default (operator, §15). 2048 since
    # 1.81.0 (HMC#259): ingest streams to disk (1.80.2), so the limit costs disk, not memory,
    # and 200 refused ordinary phone videos. Over the Cloudflare edge 100 MB binds anyway.
    "routing.max_mb": ("HMC_ROUTING_MAX_MB", "2048", _range(1, 4096), "Upload limit, MB",
                       "The largest file HMC's upload accepts. Each app's own limit still applies.", False),
    # HMC#488 (contract 1.60): a file over this goes in parts on every path, and it is the part
    # size. 1.59 split only past the edge cap HMC detected from Cloudflare's headers, which a
    # phone at home resolving HMC to Cloudflare, or HMC on a VM behind another proxy, missed
    # (HMC#484). At most 95 MiB, so a part stays under Cloudflare's 100 MB body cap.
    "upload.part_mb": ("HMC_UPLOAD_PART_MB", "64", _range(5, 95), "Parts above, MB",
                       "A larger file, from the phone or this site, goes in parts of this size, at home and away.",
                       False),
    "routing.retention_days": ("HMC_ROUTING_RETENTION_DAYS", "0", _range(0, 36500),
                               "Receipts kept, days", "0 keeps every receipt forever.", False),
    # hmkit#196 (contract 1.9): where `targets: "auto"` sends a file no workflow picked. Empty, or
    # an app that cannot take the type, falls through to the first app that can, so `auto` never
    # answers "no target" while some reachable app accepts the file.
    "routing.default_app": ("HMC_ROUTING_DEFAULT_APP", "", _app_name, "Default target",
                            "The app a phone's silent upload goes to when no workflow matches the file. "
                            "Empty: the first app that accepts the type.", True),
    # HMC#72: break the glass inside HMC. Off by default per install: with it on, an admin who
    # re-enters their passphrase and gives a reason sees one app secret once, audited and
    # announced in the Alarm chat. HMC's own secrets are never revealed.
    "secrets.reveal": ("HMC_SECRETS_REVEAL", "off", _onoff, "Reveal app secrets",
                       "on or off. On: an admin may see one app secret once, after re-entering "
                       "their passphrase and giving a reason; each reveal is audited and sent to "
                       "the Alarm chat.", False),
    # HMC#76: how long the audit trail (table and monthly JSONL files) is kept.
    "audit.retain_months": ("HMC_AUDIT_RETAIN_MONTHS", "24", _range(1, 120), "Audit kept, months",
                            "Whole months of audit events kept, in the table and the monthly files. "
                            "Older ones are removed and the removal is itself recorded.", False),
    # HMC#337 (docs/architecture.md): empty means passkeys are ABSENT everywhere (no button, no
    # Account section, no People toggle), never greyed. PERMANENT once anyone enrols: a credential
    # is bound to this ID and cannot move; it can be widened to a parent domain only by enrolling
    # again. The live value is the apex, HMC being the household's one sign-in.
    "auth.passkey_rp_id": ("HMC_PASSKEY_RP_ID", "", _rp_id, "Passkey domain",
                           "The domain passkeys are bound to, HMC's address or a parent of it. Empty: no "
                           "passkeys. Changing it strands every passkey already enrolled.", True),
    # docs/architecture.md ("I have to login every few hours on laptop"). The
    # refresh token's lifetime restarts at every rotation, so this is an idle limit, not a cap on a
    # used session. The grace is how long a rotated token may still be presented by the same page.
    "auth.idle_days": ("HMC_AUTH_IDLE_DAYS", "30", _range(1, 365), "Sign out after unused, days",
                       "A device not used for this long signs in again.", True),
    "auth.reuse_grace": ("HMC_AUTH_REUSE_GRACE", "30", _range(5, 600), "Token reuse grace, s",
                         "Two requests of one page may refresh together within this time.", True),
    # docs/architecture.md C: needs the paid Apple account (Associated Domains); the apex must
    # route /.well-known/apple-app-site-association to HMC for it to count.
    "auth.apple_app_ids": ("HMC_APPLE_APP_IDS", "", _apple_app_ids, "iOS apps for passkeys",
                           "TEAMID.bundle.id of each iOS app allowed to use the passkey domain natively, "
                           "comma separated. Empty: no association file.", True),
    # HMC#338 (docs/architecture.md): weekly by default, safe enough out of the box, because the job
    # only runs the safe classes; the others are manual and never scheduled.
    "space.auto": ("HMC_SPACE_AUTO", "weekly", _space_auto, "Automatic cleanup",
                   "At night: untagged images, old unused images, journal.", False),
    "space.image_days": ("HMC_SPACE_IMAGE_DAYS", "14", _range(1, 365), "Unused images kept, days",
                         "Then an unused image is removed.", False),
    "space.keep_tags": ("HMC_SPACE_KEEP_TAGS", "2", _range(1, 20), "Tags kept per repository",
                        "Never removed by age; rollback keeps them.", False),
    "space.journal_max": ("HMC_SPACE_JOURNAL_MAX", "1G", _journal_max, "Journal limit",
                          "Journal trimmed to this size.", False),
    "space.warn_percent": ("HMC_SPACE_WARN_PERCENT", "90", _range(50, 99), "Warn at, % full",
                           "A filesystem this full shows as attention.", False),
    # HMC#258 (app/sizing-grades.txt): the grade picks each app's memory limit at its next install,
    # update or refresh; changing it restarts nothing by itself.
    "space.grade": ("HMC_SPACE_GRADE", "S", _grade, "Solution size",
                    "S, M or L household: each app's memory limit and storage size, applied at its next update.", False),
    "ai.ollama": ("HMC_OLLAMA", "", _url, "Ollama endpoint",
                  "http://host:11434. Empty: no local engine.", True),
    # docs/architecture.md: Location, picked top down, none mandatory.
    "location.country": ("HMC_LOCATION_COUNTRY", "", _country, "Country", "Where the household is.", True),
    "location.city": ("HMC_LOCATION_CITY", "", _line(100), "City",
                      "Picked from the country's places; sets the timezone.", True),
    "location.zip": ("HMC_LOCATION_ZIP", "", _zip, "Postcode", "Needs a city.", True),
    "location.address": ("HMC_LOCATION_ADDRESS", "", _line(200), "Full address",
                         "Needs a postcode. Kept in HMC only; never sent to an AI.", True),
    # docs/architecture.md: where the house is, tapped on the map. Apps get this point with
    # a radius, never the postcode or address text.
    "location.lat": ("HMC_LOCATION_LAT", "", _coord(90), "Pin latitude", "Tap the map to set it. Needs a city.", True),
    "location.lon": ("HMC_LOCATION_LON", "", _coord(180), "Pin longitude", "Tap the map to set it. Needs a city.", True),
    "ai.currency": ("HMC_AI_CURRENCY", "EUR", _currency, "Currency",
                    "Prices and the electricity cost are in this currency.", True),
    "ai.kwh_price": ("HMC_AI_KWH_PRICE", "", _kwh_price, "Electricity price per kWh",
                     "Household tariff, taxes included. Prices the local models' energy.", True),
    # docs/architecture.md: the host's draw while a local model runs, used when RAPL is not readable.
    # with HMFin, OCR and HMTrip busy, the model's default threads (every core)
    # fought them and answers fell to 0.17 tokens a second; 3 threads gave 3.41 on the same prompt.
    # Ollama reads no thread count from its environment, so HMC writes it into each model (models.threads).
    "ai.threads": ("HMC_AI_THREADS", "", lambda v: _int(v, 1, 256) if v.strip() else "", "Model threads",
                   "CPU threads a local model uses. Empty: half of this host's cores, so the apps keep the rest.",
                   True),
    "ai.host_watts": ("HMC_AI_HOST_WATTS", "", lambda v: _int(v, 1, 2000) if v.strip() else "",
                      "Host power while a model runs, W",
                      "Used only where the CPU's own power counters cannot be read. Empty: not measured.", True),
    # docs/architecture.md: written through modules.save, which installs what a module
    # turned on is missing. Empty by default: a fresh host picks on the setup's Modules page.
    "modules": ("HMC_MODULES", "", _modules, "Modules",
                "backup, monitoring: comma separated. On installs the module's products; off hides "
                "its folds and removes nothing.", True),
    "ai.kwh_price_as_of": ("HMC_AI_KWH_PRICE_AS_OF", "", _date, "Price as of",
                           "Set when the price changes.", True),
    # HMC#454 (docs/architecture.md): only a self-signed certificate is HMC's to renew.
    "origin.auto_renew": ("HMC_ORIGIN_AUTO_RENEW", "on", _one_of("off", "on"), "Renew on its own",
                          "A self-signed certificate, 30 days before it expires.", False),
    # docs/architecture.md: on and monthly by default.
    "ai.review_auto": ("HMC_AI_REVIEW_AUTO", "on", _one_of("off", "on"), "Review the catalogue on a schedule",
                       "The household's cloud model proposes; nothing changes until you apply.", False),
    "ai.review_every": ("HMC_AI_REVIEW_EVERY", "monthly", _one_of("weekly", "monthly", "quarterly"), "Review every",
                        "At 04:00: Monday, the 1st, or the 1st of a quarter.", False),
    # HMC#512: new models, prices and retirements from the hmmodels file, read daily. Empty: off.
    "ai.model_feed": ("HMC_AI_MODEL_FEED", MODEL_FEED, _feed_url, "Model feed",
                      "The URL of models.json (hm-models/1). Default: the hmmodels repository. Empty: no feed.", True),
    # Automatic updates (docs/architecture.md): on for every app HMC
    # deploys and for HMC, each one opted out by name; only inside the window.
    "updates.window": ("HMC_UPDATES_WINDOW", "03:00-05:00", _window, "Update window",
                       "Local time. An app takes a minor or patch release on its own only inside it.", False),
    "updates.off": ("HMC_UPDATES_OFF", "", _apps, "Not updated on their own",
                    "App names, comma-separated; hmc is HMC itself.", True),
    # Auto-troubleshooting (HMC#681, troubleshoot.py): off until chosen; the caps bound the spend.
    "troubleshoot.mode": ("HMC_TROUBLESHOOT_MODE", "off", _one_of("off", "report"), "Scheduled scan",
                          "Opt in: on, the logs are read for new exceptions on this schedule and each new one "
                          "is analysed into a report under the caps below.", False),
    "troubleshoot.every": ("HMC_TROUBLESHOOT_EVERY", "6", _range(1, 168), "Scan every (hours)",
                           "How often the logs are read for new exceptions.", False),
    "troubleshoot.month_cap": ("HMC_TROUBLESHOOT_MONTH_CAP", "5", _money, "Monthly spend cap",
                               "In the household currency. No analysis starts once this month's reach it; "
                               "the call that passes it is the last.", False),
    "troubleshoot.run_max": ("HMC_TROUBLESHOOT_RUN_MAX", "3", _range(1, 20), "Analyses per scan",
                             "New faults beyond this wait for the next scan.", False),
}
OPERATIONS = ("ops.registry", "net.local_hosts", "ops.upstream", "secrets.reveal",
              "mobile.ios_url", "mobile.android_url", "auth.passkey_rp_id",
              "auth.apple_app_ids", "auth.idle_days", "auth.reuse_grace")
ATTENTION = ("attention.key_hours", "attention.hour_max", "attention.quiet")
ROUTING = ("routing.retention_days", "routing.default_app")
# Settings > Upload (HMC#488): the upload limit and the part size in one fold,
# read by manual and automatic uploads alike. routing.max_mb keeps its key, so stored values stand.
UPLOAD = ("routing.max_mb", "upload.part_mb")
AUDIT = ("audit.retain_months",)
LOCATION = ("location.country", "location.city", "location.zip", "location.address",
            "location.lat", "location.lon", "ai.currency", "ai.kwh_price", "ai.kwh_price_as_of")
# Postcode and address are audited with their text like every other setting (operator,
# 2026-11-05: "show it"), reversing Part 0's "changed": the audit export stays in the household.
ORIGIN = ("origin.auto_renew",)
TROUBLESHOOT = ("troubleshoot.mode", "troubleshoot.every", "troubleshoot.month_cap", "troubleshoot.run_max")
SPACE = ("space.auto", "space.image_days", "space.keep_tags", "space.journal_max", "space.warn_percent",
         "space.grade")

# How each key is drawn: a value from a known set is a dropdown, a number a
# number field with its bounds; a text box is left only for open values (an address, a host, a
# list) and for typed confirmations, which are text on purpose. "Automatic cleanup" shipped as a
# text box taking "off, daily or weekly", which a person had to read the hint to fill in.
# The native schema (web._settings_schema) reads the same tables, so web and phone agree.
RANGES = {k: v[2].bounds for k, v in KEYS.items() if hasattr(v[2], "bounds")}
CHOICES = {
    "secrets.reveal": [("off", "Off"), ("on", "On")],
    "ai.tier": [("", "Not set"), ("full", "Full"), ("light", "Light"), ("external", "External"), ("off", "Off")],
    "space.auto": [("off", "Off"), ("daily", "Daily"), ("weekly", "Weekly")],
    "space.grade": [("S", "S: up to 4 people, 10 000 photos"), ("M", "M: up to 8 people, 50 000 photos"),
                    ("L", "L: up to 12 people, 200 000 photos")],
    "ai.currency": [("EUR", "€ EUR"), ("USD", "$ USD")],
    "ai.review_auto": [("off", "Off"), ("on", "On")],
    "troubleshoot.mode": [("off", "Off"), ("report", "On")],
    "origin.auto_renew": [("off", "Off"), ("on", "On")],
    "ai.review_every": [("weekly", "Weekly"), ("monthly", "Monthly"), ("quarterly", "Quarterly")],
    # Presets, not a limit: the validator still takes any size, and a value set some other way
    # is added to the list where it is shown (choices()).
    "space.journal_max": [("256M", "256 MB"), ("500M", "500 MB"), ("1G", "1 GB"), ("2G", "2 GB"), ("4G", "4 GB")],
}
URLS = {"ai.ollama", "mobile.ios_url", "mobile.android_url"}


def choices(key: str, current: str = "", extra: list | None = None) -> list | None:
    """The (value, label) list a key's dropdown offers, the current value kept even when it is
    not a preset; None for a key that is not a choice. `extra` adds choices known only at
    request time (routing.default_app: the apps that take uploads)."""
    base = CHOICES.get(key)
    if base is None and extra is None:
        return None
    out = list(base or []) + list(extra or [])
    if current not in [v for v, _ in out]:
        out.append((current, current))
    return out


def check(key: str, value: str) -> str:
    """The normalised value, or ValueError naming what is wrong."""
    return KEYS[key][2](value)


def _stored(key: str, con=None) -> str | None:
    """The saved value, None when none. No database yet (first start, a unit test with no data
    directory) reads as none: never creates the file, which sqlite would do on connect."""
    own = con is None
    try:
        if own:
            if not db.path().exists():
                return None
            con = db.connect()
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None
    except sqlite3.Error:
        return None
    finally:
        if own and con is not None:
            con.close()


_warned: set[str] = set()


def _seed(key: str) -> str | None:
    env, _, validate, _, _, empty_ok = KEYS[key]
    raw = os.environ.get(env)
    if raw is None or (raw == "" and not empty_ok):
        return None
    try:
        return validate(raw.rstrip("/") if key == "ops.registry" else raw)
    except ValueError as e:
        if key not in _warned:
            _warned.add(key)
            print(f"hmc: {env} ignored ({e})", flush=True)
        return None


def migrate(con) -> None:
    """At startup: a saved Android link that points at HMC's own retired APK route becomes the
    default again, so it is not a dead link. A value the operator set elsewhere is left alone.
    Once rewritten it no longer matches, so this is a one-time change. Audited as actor `hmc`."""
    saved = _stored("mobile.android_url", con)
    if saved is not None and _SELF_SERVED_APK.search(saved):
        put(con, "hmc", "mobile.android_url", ANDROID_LATEST)


def source(key: str, con=None) -> tuple[str, str]:
    """(value, 'saved' | 'environment' | 'default'): what a reader gets and where it came from."""
    saved = _stored(key, con)
    if saved is not None:
        return saved, "saved"
    seed = _seed(key)
    if seed is not None:
        return seed, "environment"
    return KEYS[key][1], "default"


def get(key: str, con=None) -> str:
    return source(key, con)[0]


def put(con, actor: str, key: str, value: str) -> str:
    """Validate, store and audit `setting-set <key> old->new`. Raises ValueError, storing nothing."""
    value = check(key, value)
    if key == "routing.default_app" and value:
        from . import registry, routing   # late: both import this module
        row = registry.get(con, value)
        if row and routing.into_only(row):
            # contract 1.31: it takes a file only into one of its items, and `auto` names none
            raise ValueError(f"{value} takes uploads only into one of its items, so it cannot be the default")
    old = get(key, con)
    con.execute("INSERT INTO settings(key, value, at, by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by",
                (key, value, int(time.time()), actor))
    db.audit(con, actor, "setting-set", key, f"{old}->{value}")
    return value


LEVELS = ("location.country", "location.city", "location.zip", "location.address")


def location_check(values: dict) -> dict:
    """values: {key: raw} for any of LOCATION; the rest is read as saved. Returns every LOCATION
    key normalised, or raises ValueError naming the field. Top down: a
    level needs the one above it, so a postcode with no city is refused, not kept half-set."""
    from . import places
    out = {}
    for key in LOCATION:
        raw = values[key] if key in values else get(key)
        try:
            out[key] = check(key, raw)
        except ValueError as e:
            raise ValueError(f"{KEYS[key][3]}: {e}") from None
    for upper, lower in zip(LEVELS, LEVELS[1:]):
        if out[lower] and not out[upper]:
            raise ValueError(f"{KEYS[lower][3]} needs {KEYS[upper][3].lower()} first")
    if out["location.city"] and out["location.city"] not in places.cities(out["location.country"]):
        raise ValueError(f"City: choose one of {places.country_name(out['location.country'])}'s places")
    if bool(out["location.lat"]) != bool(out["location.lon"]):
        raise ValueError("Pin: a latitude needs its longitude")
    if out["location.lat"] and not out["location.city"]:
        raise ValueError("Pin needs city first")
    return out


# --- the readers (typed, at use) ---------------------------------------------

def local_hosts() -> frozenset[str]:
    return frozenset(h for h in get("net.local_hosts").split(",") if h)


# --- the alarm's Telegram bot token (write-only, like cloudflare.py) -----------

def _keys():
    return config.DATA / "keys"


def _token_path():
    return _keys() / "alarm-telegram.token"


def _state_path():
    return _keys() / "alarm-telegram.json"


def tg_call(token: str, method: str, params: dict | None = None) -> tuple[int, dict]:
    """One Bot API request; (status, JSON body). Status 0 = no answer. The token is in the URL,
    so nothing here puts the URL in an exception or a return value."""
    data = urllib.parse.urlencode(params).encode() if params is not None else None
    req = urllib.request.Request(f"{TG_API}/bot{token}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, OSError, ValueError):
        return 0, {}


def tg_why(status: int, body: dict) -> str:
    desc = body.get("description") if isinstance(body, dict) else None
    return f"{status or 'no answer'}" + (f": {desc}" if isinstance(desc, str) and desc else "")


def check_bot(token: str, call=None) -> dict:
    """Prove the token: `getMe` must answer ok. {ok, bot, detail}."""
    if not _BOT.match(token):
        return {"ok": False, "bot": None, "detail": "that is not a bot token (123456:ABC...)"}
    status, body = (call or tg_call)(token, "getMe")
    ok = status == 200 and isinstance(body, dict) and body.get("ok") is True
    bot = ((body.get("result") or {}).get("username") if ok else None) or None
    return {"ok": ok, "bot": bot, "detail": f"getMe answered {tg_why(status, body)}"}


def alarm_save(token: str, result: dict) -> None:
    """Keep a verified token: token and state both written whole and renamed in, token first, so
    a crash leaves the old pair or a token whose state still names the old fingerprint."""
    keys = _keys()
    keys.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = {"fp": central.fp(token), "bot": result.get("bot"), "verified_at": int(time.time())}
    for path, text in ((_token_path(), token), (_state_path(), json.dumps(state, indent=1))):
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)


def alarm_state() -> dict | None:
    """What the page shows: fingerprint, bot, when. None until a token is kept."""
    try:
        s = json.loads(_state_path().read_text())
    except (FileNotFoundError, ValueError):
        return None
    return s if _token_path().exists() else None


def alarm_token() -> tuple[str | None, str]:
    """(token, 'saved' | 'environment' | 'none'). The kept token wins; the environment pair is the
    seed from before this page existed. A kept file that no longer matches its fingerprint is not
    used, so a tampered file reads as 'not saved' (the page then shows the seed or none)."""
    s = alarm_state()
    if s:
        try:
            t = _token_path().read_text().strip()
        except OSError:
            t = ""
        if central.fp(t) == s["fp"]:
            return t, "saved"
    env = os.environ.get("HMC_ALERT_TG_TOKEN")
    return (env, "environment") if env else (None, "none")


def alarm_chat() -> tuple[str | None, str]:
    value, src = source("alarm.tg_chat")
    return (value or None), (src if value else "none")


def tg_send(token: str, chat: str, text: str, call=None) -> tuple[int, str]:
    """(status, why) of one sendMessage."""
    status, body = (call or tg_call)(token, "sendMessage", {"chat_id": chat, "text": text})
    return status, tg_why(status, body)
