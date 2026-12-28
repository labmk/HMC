"""People, passphrases, the sign-in throttle and refresh tokens.

HMC holds the household's user list (hmkit governance.md): the `handle` is the
household user handle, the `sub` of every hm-access token, and what each app
maps to its own local account. HMC holds no app's grants.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time

from . import config, db, demo

HANDLE = re.compile(r"^[a-z][a-z0-9._-]{1,31}$")
# Every app's local backup admin, by one name (hmkit
# blocks/onboarding.md §1, contract 1.2). It is never keyed to a handle, so no
# HMC person may take it: a PUT for that handle would adopt the app's
# break-glass account and hand it to HMC.
BACKUP_ADMIN = "hmadmin"
MIN_PASSPHRASE = 12     # hmkit security.md: a 12-character floor, no composition rules
SCRYPT = dict(n=2 ** 14, r=8, p=1, dklen=32)

# One generator, here (hmkit onboarding.md §1: words, not characters, and the
# list lives in one place). Same list as hmtrip's, so a suggestion reads alike.
WORDS = sorted(set("""
acorn amber anchor apple arbor arch aspen atlas autumn badge bamboo banner
barley basin beacon beech berry birch bishop blossom bonnet border bramble
breeze brick bridge brook bucket buffalo cabin cactus camel candle canoe canyon
carbon cargo carpet castle cedar cellar chalk channel chapel cherry chestnut
cider circus citrus clover cobalt comet compass copper coral cotton cradle
crater cricket crystal cypress dahlia daisy delta desert dolphin dove dragon
drum dune eagle ember engine falcon feather fennel ferry fiddle fig finch fjord
flannel flint forest fossil fountain fox galaxy garden garnet ginger glacier
granite grape gravel harbor harvest hazel heron hickory honey horizon husky
igloo indigo island ivory jasmine jungle juniper kayak kettle kiwi lagoon lantern
larch lava lemon lilac linen lizard lobster locket lotus lynx magnet mango
maple marble market meadow melon mesa meteor mint mirror mitten monsoon mosaic
moss nectar nickel noodle nutmeg oasis ocean olive onyx orchard orchid otter
paddle palm panda paper parcel pebble pepper pigeon pillow pine planet plum
pocket poplar prairie prism pumpkin quail quartz quill rabbit radish rainbow
raven reef ribbon river robin rocket saddle saffron salmon sandal satchel
scarf season shell sierra silver sparrow spruce squirrel stable starling
summit sunset swallow tangerine teapot thistle thunder tiger timber toffee
topaz tortoise trellis tulip tundra turnip umbrella valley velvet violet
volcano wagon walnut walrus willow window winter wizard yarrow zebra zephyr
""".split()))


def suggest(n: int = 4) -> str:
    return " ".join(secrets.choice(WORDS) for _ in range(n))


def hash_passphrase(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, **SCRYPT)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_passphrase(pw: str, stored: str) -> bool:
    try:
        scheme, salt, dk = stored.split("$")
        if scheme != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), **SCRYPT)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


# A real hash of nothing anyone knows, so an unknown handle costs the same
# scrypt as a wrong passphrase (hmkit accounts.md: same timing for both).
_DUMMY = hash_passphrase(secrets.token_urlsafe(24))


def passphrase_problem(pw: str) -> str | None:
    if len(pw or "") < MIN_PASSPHRASE:
        return f"at least {MIN_PASSPHRASE} characters"
    return None


EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def email_problem(email: str) -> str | None:
    if email and (len(email) > 254 or not EMAIL.match(email)):
        return "that is not an email address"
    return None


def handle_problem(handle: str) -> str | None:
    if not HANDLE.match(handle or ""):
        return "2-32 characters: lowercase letters, digits, dot, dash, underscore; starts with a letter"
    if handle == BACKUP_ADMIN:
        return f"{BACKUP_ADMIN} is reserved: it is every app's local backup admin"
    if handle == "hmc":
        # contract §8: a token with sub "hmc" is HMC acting for itself (the
        # admin.backup before an update), so no person may ever hold it.
        return "hmc is reserved: it is HMC's own identity towards the apps"
    return None


def norm(handle: str) -> str:
    return (handle or "").strip().lower()


def get(con: sqlite3.Connection, handle: str):
    return con.execute("SELECT * FROM users WHERE handle=?", (norm(handle),)).fetchone()


def all_users(con: sqlite3.Connection):
    return con.execute("SELECT * FROM users ORDER BY handle").fetchall()


def active(con: sqlite3.Connection, handle: str):
    """A person who may act: enabled and one who signs in. Every session, token and login check
    goes through here, so a household person without sign-in can never be an actor."""
    return con.execute("SELECT * FROM users WHERE handle=? AND disabled=0 AND sign_in=1", (handle,)).fetchone()


def has_admin(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM users WHERE is_admin=1 AND disabled=0").fetchone() is not None


def create_first_admin(con: sqlite3.Connection, handle: str, display: str, pw: str) -> bool:
    """One statement: two setup requests arriving together cannot both read
    "no admin yet" (hmkit onboarding.md §1). False means somebody got there first."""
    cur = con.execute(
        "INSERT INTO users(handle, display, pw_hash, is_admin, created) "
        "SELECT ?,?,?,1,? WHERE NOT EXISTS (SELECT 1 FROM users WHERE is_admin=1 AND disabled=0)",
        (norm(handle), display.strip(), hash_passphrase(pw), int(time.time())))
    if cur.rowcount:
        db.audit(con, norm(handle), "setup", norm(handle))
    return cur.rowcount == 1


def setup_code_file():
    """Written by install/hmc-install (docs/architecture.md): the sha256 of the one-time
    setup code it printed. While it exists, /_hmc/setup asks for that code, which closes the
    trust-on-first-use race on a LAN (whoever reaches a fresh HMC first would become its admin).
    Without it (a host not set up by the installer, the tests) setup is as before."""
    return config.DATA / "setup-code"


def setup_code_required() -> bool:
    return setup_code_file().is_file()


def setup_code_ok(code: str) -> bool:
    try:
        want = setup_code_file().read_text().strip()
    except FileNotFoundError:
        return True
    # The hash is of the 16 hex digits alone: dashes, spaces and case are how it was printed
    # and typed, not part of the secret.
    got = hashlib.sha256(re.sub(r"[^0-9a-f]", "", code.lower()).encode()).hexdigest()
    return hmac.compare_digest(got, want)


def setup_code_used() -> None:
    """Gone with the first admin: a code that outlived setup would be a second way in."""
    setup_code_file().unlink(missing_ok=True)


def create(con: sqlite3.Connection, actor: str, handle: str, display: str, pw: str,
           is_admin: bool = False, sign_in: bool = True) -> str | None:
    """sign_in False: a household person who never signs in (a child, docs/architecture.md D1),
    there so an app can say whom a connection concerns. No passphrase is asked; the stored hash
    is of a random value nobody holds, and `active` refuses the row anyway."""
    if demo.on(con):
        return demo.FIXED
    handle = norm(handle)
    if not sign_in and is_admin:
        return "a person who does not sign in cannot be an administrator"
    problem = handle_problem(handle) or (passphrase_problem(pw) if sign_in else None)
    if problem:
        return problem
    try:
        con.execute("INSERT INTO users(handle, display, pw_hash, is_admin, created, sign_in) VALUES (?,?,?,?,?,?)",
                    (handle, display.strip() or handle, hash_passphrase(pw if sign_in else secrets.token_urlsafe(32)),
                     int(is_admin), int(time.time()), int(sign_in)))
    except sqlite3.IntegrityError:
        return "that handle exists"
    db.audit(con, actor, "create-user", handle, "admin" if is_admin else "" if sign_in else "no sign-in")
    return None


def allow_sign_in(con: sqlite3.Connection, actor: str, handle: str) -> str | None:
    """An admin lets a person who did not sign in (a child grown up) sign in from now on: a fresh
    suggested passphrase, returned once to show the admin as a reset is. None: no such person,
    or one who signs in already. The way back is Disable; nothing turns sign-in off again."""
    user = get(con, handle)
    if not user or user["sign_in"] or demo.on(con):
        return None
    pw = suggest()
    con.execute("UPDATE users SET sign_in=1, pw_hash=?, epoch=epoch+1 WHERE handle=?",
                (hash_passphrase(pw), user["handle"]))
    db.audit(con, actor, "allow-sign-in", user["handle"])
    return pw


def _would_strand(con, handle: str) -> bool:
    row = con.execute("SELECT COUNT(*) FROM users WHERE is_admin=1 AND disabled=0 AND handle<>?",
                      (handle,)).fetchone()
    return row[0] == 0


def update(con: sqlite3.Connection, actor: str, handle: str, *, is_admin: bool | None = None,
           disabled: bool | None = None, display: str | None = None,
           email: str | None = None) -> str | None:
    """Admin edits. The last enabled admin can be neither demoted nor disabled.
    Disabling or demoting bumps `epoch`, which kills every refresh token at once
    (docs/architecture.md: offboarding disables the identity, so no refresh)."""
    user = get(con, handle)
    if not user:
        return "no such person"
    if (is_admin is not None or disabled is not None) and demo.on(con):
        return demo.FIXED
    if is_admin and not user["sign_in"]:
        return "a person who does not sign in cannot be an administrator"
    losing_admin = user["is_admin"] and not user["disabled"] and (
        is_admin is False or disabled is True)
    if losing_admin and _would_strand(con, user["handle"]):
        return "the last enabled admin stays"
    sets, args = [], []
    if is_admin is not None:
        sets.append("is_admin=?"); args.append(int(is_admin))
    if disabled is not None:
        sets.append("disabled=?"); args.append(int(disabled))
    if display is not None:
        sets.append("display=?"); args.append(display.strip() or user["handle"])
    if email is not None:
        email = email.strip().lower()
        problem = email_problem(email)
        if problem:
            return problem
        clash = email and con.execute("SELECT 1 FROM users WHERE email=? AND handle<>?",
                                      (email, user["handle"])).fetchone()
        if clash:
            return "that email belongs to someone else"
        sets.append("email=?"); args.append(email or None)
    if disabled or is_admin is False:
        sets.append("epoch=epoch+1")
    if not sets:
        return None
    con.execute(f"UPDATE users SET {', '.join(sets)} WHERE handle=?", (*args, user["handle"]))
    db.audit(con, actor, "update-user", user["handle"],
             ",".join(s.split("=")[0] for s in sets))
    return None


def _store_passphrase(con, handle: str, pw: str) -> None:
    stored = hash_passphrase(pw)
    con.execute("UPDATE users SET pw_hash=?, epoch=epoch+1 WHERE handle=?", (stored, handle))
    demo.remember(con, handle, stored)


def reset_passphrase(con: sqlite3.Connection, actor: str, handle: str) -> str | None:
    """A fresh suggested passphrase, returned once to show the admin, and every
    existing refresh token of that person ended."""
    user = get(con, handle)
    if not user or demo.fixed(con, user["handle"]):
        return None
    pw = suggest()
    _store_passphrase(con, user["handle"], pw)
    db.audit(con, actor, "reset-passphrase", user["handle"])
    return pw


def set_passphrase(con: sqlite3.Connection, actor: str, handle: str, pw: str) -> str | None:
    """An admin types a passphrase for someone (docs/architecture.md §C). Same floor as
    everywhere; the person's sessions end. The value is audited never."""
    user = get(con, handle)
    if not user:
        return "no such person"
    problem = demo.FIXED if demo.fixed(con, user["handle"]) else passphrase_problem(pw)
    if problem:
        return problem
    _store_passphrase(con, user["handle"], pw)
    db.audit(con, actor, "passphrase-set", user["handle"])
    return None


def change_own(con: sqlite3.Connection, handle: str, current: str, new: str) -> str | None:
    user = active(con, handle)
    if not user or not check_passphrase(current, user["pw_hash"]):
        return "the current passphrase is wrong"
    problem = demo.FIXED if demo.fixed(con, user["handle"]) else passphrase_problem(new)
    if problem:
        return problem
    _store_passphrase(con, user["handle"], new)
    db.audit(con, handle, "change-passphrase", handle)
    return None


# --- the throttle: (handle, address), doubling, capped, persisted, never a lock

BASE_WAIT = 1.0
MAX_WAIT = 900.0
FREE_FAILURES = 3


def throttled(con: sqlite3.Connection, handle: str, address: str) -> float:
    """Seconds still to wait, 0 when a try is allowed."""
    row = con.execute("SELECT until FROM throttle WHERE handle=? AND address=?",
                      (norm(handle), address)).fetchone()
    return max(0.0, row["until"] - time.time()) if row else 0.0


def _fail(con, handle: str, address: str) -> None:
    row = con.execute("SELECT failures FROM throttle WHERE handle=? AND address=?",
                      (handle, address)).fetchone()
    n = (row["failures"] if row else 0) + 1
    wait = 0.0 if n <= FREE_FAILURES else min(MAX_WAIT, BASE_WAIT * 2 ** (n - FREE_FAILURES - 1))
    con.execute("INSERT INTO throttle(handle, address, failures, until) VALUES (?,?,?,?) "
                "ON CONFLICT(handle, address) DO UPDATE SET failures=excluded.failures, until=excluded.until",
                (handle, address, n, time.time() + wait))


def failed(con: sqlite3.Connection, handle: str, address: str) -> None:
    """Count a failed sign-in by another door (a passkey, HMC#337) on the same pair."""
    _fail(con, norm(handle), address)


def cleared(con: sqlite3.Connection, handle: str, address: str) -> None:
    con.execute("DELETE FROM throttle WHERE handle=? AND address=?", (norm(handle), address))


def authenticate(con: sqlite3.Connection, handle: str, pw: str, address: str):
    """The user row, or None. An unknown handle is counted and costs the same
    scrypt as a wrong passphrase, so neither the throttle nor the timing says
    whether a name exists (hmkit security.md)."""
    handle = norm(handle)
    user = active(con, handle)
    ok = check_passphrase(pw or "", user["pw_hash"] if user else _DUMMY)
    if user and ok:
        cleared(con, handle, address)
        return user
    _fail(con, handle, address)
    return None


# --- refresh tokens: hashed at rest, rotated on use, reuse revokes the family

def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_refresh(con: sqlite3.Connection, user, family: str | None = None) -> str:
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO refresh(hash, handle, family, epoch, expires) VALUES (?,?,?,?,?)",
                (_h(token), user["handle"], family or secrets.token_urlsafe(12), user["epoch"],
                 int(time.time()) + refresh_ttl(con)))
    return token


def refresh_ttl(con=None) -> int:
    """Seconds a refresh token lives unused (settings auth.idle_days, read at use)."""
    from . import settings   # late: settings imports db, which this module's callers open
    return int(settings.get("auth.idle_days", con)) * 86400


def reuse_grace(con=None) -> int:
    from . import settings
    return int(settings.get("auth.reuse_grace", con))


# Two requests of one page can present the same refresh cookie together: the
# HMC page rotating it server-side while <hm-bar> posts to refresh. Within the
# grace window (settings auth.reuse_grace) the second gets a sibling token
# instead of killing the family, or every page load with a stale access token
# would sign the person out.
#
# A lost response (docs/architecture.md): a laptop sleeps or drops the network
# after HMC rotated the token but before the new cookie arrived, so the old
# token comes back later. 13 family revocations in 14 days on the live host,
# each followed by a sign-in. When nothing in the family was used after this
# token, its replacement never reached anyone: the family lives on, the unused
# replacements are spent (a negative used time) and a sibling is issued. A thief who
# replayed the old token gets that sibling, but the person's replacement is now
# spent, so the person's next refresh is a reuse and revokes the family. A
# replacement that was already used means two holders, and revokes as before.


def rotate(con: sqlite3.Connection, token: str):
    """(user, new_token) or (None, None). A token presented again after the
    grace window, when its family moved on since, means two holders; the family
    dies, so the thief's copy and the person's both stop and the person signs
    in again."""
    if not token:
        return None, None
    con.execute("BEGIN IMMEDIATE")
    try:
        row = con.execute("SELECT rowid, * FROM refresh WHERE hash=?", (_h(token),)).fetchone()
        if not row:
            con.execute("COMMIT")
            return None, None
        now = int(time.time())
        if row["used"] and now - row["used"] > reuse_grace(con):
            # Issued after this one (rowid) and used by a request: a second holder. Spent
            # replacements carry a negative time, so a resumed family can lose a response again.
            later = con.execute("SELECT 1 FROM refresh WHERE family=? AND rowid>? AND used>0",
                                (row["family"], row["rowid"])).fetchone()
            if later:
                con.execute("DELETE FROM refresh WHERE family=?", (row["family"],))
                db.audit(con, row["handle"], "refresh-reuse", row["handle"], "family revoked")
                con.execute("COMMIT")
                return None, None
            con.execute("UPDATE refresh SET used=? WHERE family=? AND used=0", (-now, row["family"]))
            db.audit(con, row["handle"], "refresh-resume", row["handle"], "lost response, sibling issued")
        user = active(con, row["handle"])
        if not user or user["epoch"] != row["epoch"] or row["expires"] < now:
            con.execute("DELETE FROM refresh WHERE hash=?", (row["hash"],))
            con.execute("COMMIT")
            return None, None
        if not row["used"]:
            con.execute("UPDATE refresh SET used=? WHERE hash=?", (now, row["hash"]))
        new = new_refresh(con, user, row["family"])
        con.execute("COMMIT")
        return user, new
    except Exception:
        con.execute("ROLLBACK")
        raise


def revoke(con: sqlite3.Connection, token: str) -> None:
    if not token:
        return
    row = con.execute("SELECT family FROM refresh WHERE hash=?", (_h(token),)).fetchone()
    if row:
        con.execute("DELETE FROM refresh WHERE family=?", (row["family"],))


def prune(con: sqlite3.Connection) -> None:
    now = time.time()
    con.execute("DELETE FROM refresh WHERE expires<?", (int(now),))
    con.execute("DELETE FROM throttle WHERE until<? AND failures<=?", (now - 86400, FREE_FAILURES))
