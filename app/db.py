"""SQLite, WAL. One file, `HMC_DATA/hmc.sqlite`.

HMC holds identities, the registry, the throttle, the audit trail and each
person's LEVEL in each governed app (off, user, admin: docs/architecture.md §A). It never
holds an app's data or its content permissions (which trips, projects, trees):
those stay in the app (hmkit governance.md, "What HMC must never do").
"""
from __future__ import annotations

import sqlite3
import time

from . import config

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        handle   TEXT PRIMARY KEY,
        display  TEXT NOT NULL DEFAULT '',
        pw_hash  TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0,
        epoch    INTEGER NOT NULL DEFAULT 0,
        created  INTEGER NOT NULL)""",
    # Stored hashed: a copy of the database must not be a set of live sessions.
    # `family` groups every token descended from one sign-in, so reuse of a
    # rotated token can revoke all of them (the theft signal, docs/architecture.md §D).
    """CREATE TABLE IF NOT EXISTS refresh (
        hash     TEXT PRIMARY KEY,
        handle   TEXT NOT NULL,
        family   TEXT NOT NULL,
        epoch    INTEGER NOT NULL,
        expires  INTEGER NOT NULL,
        used     INTEGER NOT NULL DEFAULT 0)   -- unix time of first use, 0 unused, -time spent unused""",
    "CREATE INDEX IF NOT EXISTS refresh_family ON refresh(family)",
    # hmkit security.md: throttle the (handle, address) pair, persisted.
    """CREATE TABLE IF NOT EXISTS throttle (
        handle   TEXT NOT NULL,
        address  TEXT NOT NULL,
        failures INTEGER NOT NULL,
        until    REAL NOT NULL,
        PRIMARY KEY (handle, address))""",
    # HMC#337 (passkeys.py): one row per enrolled device. `id` is the credential id, base64url.
    # The rows outlive a switch-off (users.passkeys_off) so switching back on restores the devices.
    """CREATE TABLE IF NOT EXISTS passkeys (
        id         TEXT PRIMARY KEY,
        handle     TEXT NOT NULL REFERENCES users(handle) ON DELETE CASCADE,
        public_key BLOB NOT NULL,
        sign_count INTEGER NOT NULL DEFAULT 0,
        nickname   TEXT NOT NULL DEFAULT '',
        created    INTEGER NOT NULL,
        last_used  INTEGER NOT NULL DEFAULT 0,   -- unix time, 0 never
        transports TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS passkeys_handle ON passkeys(handle)",
    """CREATE TABLE IF NOT EXISTS apps (
        app         TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        upstream    TEXT NOT NULL,
        base_path   TEXT NOT NULL,
        contract    TEXT NOT NULL,
        state       TEXT NOT NULL,
        gate        TEXT NOT NULL,
        enrolled_at INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS audit (
        id     INTEGER PRIMARY KEY,
        ts     INTEGER NOT NULL,
        actor  TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '')""",
    # S3 central admin (docs/architecture.md §C/§C2). A secret's value is never in
    # `fields_json`; `secret_fp` is its fingerprint. `secret_enc` (HMC#60) holds
    # the value sealed by vault.py (AES-256-GCM, key outside the data dir) and is
    # NULL when no HMC_SECRETS_KEY is configured or the admin chose to forget it.
    """CREATE TABLE IF NOT EXISTS refs (
        id            TEXT PRIMARY KEY,
        kind          TEXT NOT NULL,
        fields_json   TEXT NOT NULL DEFAULT '{}',
        secret_fp     TEXT,
        secret_set_at INTEGER,
        updated_at    INTEGER NOT NULL)""",
    # One row per app setting pointing at a ref. `fp` is the app's own
    # reported fingerprint after a push, not HMC's copy of anything.
    # HMC#339 Part B (docs/architecture.md): one app's own row for an `ai/<purpose>` ref, in place of
    # the household's. `local_only` is the override's own and wins for that app.
    """CREATE TABLE IF NOT EXISTS ai_overrides (
        app        TEXT NOT NULL,
        purpose    TEXT NOT NULL,
        value_json TEXT NOT NULL,
        local_only INTEGER NOT NULL DEFAULT 0,
        set_by     TEXT NOT NULL,
        set_at     INTEGER NOT NULL,
        PRIMARY KEY (app, purpose))""",
    # What Automatic gives an app that follows the household and reads another kind of paper than
    # documents (contract 2.37): HMC's own result, rewritten by models.settle, never a person's choice.
    """CREATE TABLE IF NOT EXISTS ai_auto (
        app        TEXT NOT NULL,
        purpose    TEXT NOT NULL,
        value_json TEXT NOT NULL,
        PRIMARY KEY (app, purpose))""",
    # HMC#658 (contract 2.19): one row per AI call through the gateway, never the prompt or the
    # output; rows older than aigate.KEEP_DAYS are summed into ai_month.
    """CREATE TABLE IF NOT EXISTS ai_call (
        run        TEXT PRIMARY KEY,
        at         INTEGER NOT NULL,
        app        TEXT NOT NULL,
        purpose    TEXT NOT NULL,
        job        TEXT NOT NULL,
        rung       TEXT NOT NULL,
        backend    TEXT NOT NULL,
        model      TEXT NOT NULL,
        tokens_in  INTEGER NOT NULL DEFAULT 0,
        tokens_out INTEGER NOT NULL DEFAULT 0,
        cost       REAL,
        currency   TEXT,
        outcome    TEXT NOT NULL CHECK (outcome IN ('ok', 'unusable', 'error')),
        ms         INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS ai_call_at ON ai_call(at)",
    # HMC#733: aiprofile asks per call for the rest of its job; by `at` alone that read the month again
    "CREATE INDEX IF NOT EXISTS ai_call_job ON ai_call(app, job, at)",
    """CREATE TABLE IF NOT EXISTS ai_month (
        month      TEXT NOT NULL,
        app        TEXT NOT NULL,
        backend    TEXT NOT NULL,
        model      TEXT NOT NULL,
        calls      INTEGER NOT NULL,
        tokens_in  INTEGER NOT NULL,
        tokens_out INTEGER NOT NULL,
        cost       REAL,
        currency   TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (month, app, backend, model, currency))""",
    # HMC#658 (contract 2.20): the ladder's upper rungs (scope '' is the household, else an app's
    # own), each job's highest rung and the models it used, and the monthly limit per provider.
    """CREATE TABLE IF NOT EXISTS ai_rung (
        scope      TEXT NOT NULL,
        purpose    TEXT NOT NULL,
        rung       TEXT NOT NULL CHECK (rung IN ('advanced', 'best')),
        value_json TEXT NOT NULL,
        set_by     TEXT NOT NULL,
        set_at     INTEGER NOT NULL,
        PRIMARY KEY (scope, purpose, rung))""",
    """CREATE TABLE IF NOT EXISTS ai_job (
        app         TEXT NOT NULL,
        purpose     TEXT NOT NULL,
        job         TEXT NOT NULL,
        rung        TEXT NOT NULL,
        models_json TEXT NOT NULL,
        at          INTEGER NOT NULL,
        PRIMARY KEY (app, purpose, job))""",
    "CREATE INDEX IF NOT EXISTS ai_job_at ON ai_job(at)",
    """CREATE TABLE IF NOT EXISTS ai_limit (
        backend TEXT PRIMARY KEY,
        amount  REAL NOT NULL,
        set_by  TEXT NOT NULL,
        set_at  INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS holdings (
        app       TEXT NOT NULL,
        key       TEXT NOT NULL,
        ref       TEXT NOT NULL,
        fp        TEXT,
        status    TEXT NOT NULL,
        detail    TEXT NOT NULL DEFAULT '',
        pushed_at INTEGER,
        PRIMARY KEY (app, key))""",
    # S3b (docs/architecture.md §A): HMC is the one editor of app access and the app
    # enforces its pushed copy. `applied` = the app accepted the last push;
    # the tile is shown only then, so a failed push never shows an app that
    # would refuse the person.
    """CREATE TABLE IF NOT EXISTS access (
        app     TEXT NOT NULL,
        handle  TEXT NOT NULL,
        level   TEXT NOT NULL,
        applied INTEGER NOT NULL DEFAULT 0,
        error   TEXT NOT NULL DEFAULT '',
        at      INTEGER NOT NULL,
        PRIMARY KEY (app, handle))""",
    # A link (HMC#25, "minimal" enrollment): a tile that opens an app HMC does
    # not govern. No contract, no gate, no push; who sees it is still HMC's
    # call, per person, so "no grant, no app" holds for links too.
    """CREATE TABLE IF NOT EXISTS links (
        id         TEXT PRIMARY KEY,
        name       TEXT NOT NULL,
        url        TEXT NOT NULL,
        created_at INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS link_access (
        link   TEXT NOT NULL REFERENCES links(id) ON DELETE CASCADE,
        handle TEXT NOT NULL,
        PRIMARY KEY (link, handle))""",
    # S6 Part B (docs/architecture.md B2). One row per update, rollback, deploy or take
    # over; `state` is running|ok|rolled_back|unhealthy|failed. `snapshot` is
    # the admin.backup id taken first, offered as a restore, never applied.
    """CREATE TABLE IF NOT EXISTS ops (
        id         INTEGER PRIMARY KEY,
        app        TEXT NOT NULL,
        kind       TEXT NOT NULL,
        who        TEXT NOT NULL,
        from_image TEXT,
        to_image   TEXT,
        state      TEXT NOT NULL,
        detail     TEXT NOT NULL DEFAULT '',
        snapshot   TEXT,
        started    INTEGER NOT NULL,
        finished   INTEGER)""",
    "CREATE INDEX IF NOT EXISTS ops_app ON ops(app, id)",
    # Per app: where its health answers and how long a start may take. The
    # manifest is HMC's own declaration (secret NAMES only, never a value): the
    # agent holds the running copy, HMC needs one to swap an image into.
    # S6 Part E (docs/architecture.md steps 1-2): an app's own public name, published
    # through its own tunnel. The ids are what retire deletes.
    """CREATE TABLE IF NOT EXISTS app_edge (
        app        TEXT PRIMARY KEY,
        host       TEXT NOT NULL UNIQUE,
        tunnel_id  TEXT NOT NULL,
        dns_id     TEXT NOT NULL,
        at         INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS app_ops (
        app         TEXT PRIMARY KEY,
        health_path TEXT NOT NULL DEFAULT '/healthz',
        deadline_s  INTEGER NOT NULL DEFAULT 120,
        manifest    TEXT)""",
    # S6 Part C (docs/architecture.md C1). A machine caller's key (hmctl now, S9's MCP
    # later). Only sha256 of the token is kept, like `refresh`: a copy of the
    # database must not be a set of live keys. `scopes` is space separated.
    """CREATE TABLE IF NOT EXISTS api_tokens (
        id           INTEGER PRIMARY KEY,
        name         TEXT NOT NULL UNIQUE,
        hash         TEXT NOT NULL UNIQUE,
        scopes       TEXT NOT NULL,
        created_by   TEXT NOT NULL,
        created_at   INTEGER NOT NULL,
        last_used_at INTEGER,
        revoked_at   INTEGER)""",
    # S6c Part A (docs/architecture.md): HMC's own operator settings, so none needs an environment edit
    # (G14). A row exists only for a value saved on the page; the env seed and the default are
    # answered by settings.get. `by` is the admin handle. The Telegram bot token is NOT here: it
    # is a secret and lives in a 0600 file under keys/ (settings.py).
    """CREATE TABLE IF NOT EXISTS settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        at    INTEGER,
        by    TEXT)""",
    # HMC#47 (docs/architecture.md). Items are derived on read; only what a person or a message
    # did is stored. An ack is deleted when its item clears or rises in severity, which is
    # what brings the item back. `attention_notify.sent_for` is the `opened_at` of the
    # occurrence last notified, so a yellow item notifies once per occurrence.
    """CREATE TABLE IF NOT EXISTS attention_ack (
        key      TEXT PRIMARY KEY,
        severity TEXT NOT NULL,
        by       TEXT NOT NULL,
        at       INTEGER NOT NULL,
        reason   TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS attention_notify (
        key       TEXT PRIMARY KEY,
        severity  TEXT NOT NULL,
        opened_at INTEGER,
        sent_at   INTEGER,
        sent_for  INTEGER)""",
    """CREATE TABLE IF NOT EXISTS attention_sent (
        ts  INTEGER NOT NULL,
        key TEXT NOT NULL)""",
    # docs/architecture.md: the hmadmin passphrase of an app HMC governed as it deployed it, sealed
    # (vault.py), until the person who chose the app is shown it once on their Apps page. The
    # install runs in a thread after the setup page has answered, so there is no page to show it on.
    """CREATE TABLE IF NOT EXISTS reveal (
        app    TEXT NOT NULL,
        handle TEXT NOT NULL,
        blob   TEXT NOT NULL,
        at     INTEGER NOT NULL,
        PRIMARY KEY (app, handle))""",
    # S7a Part B, oidc.py: HMC as the OIDC provider of adapter apps. Secrets, codes and
    # tokens are stored hashed, as refresh tokens are: a copy of the database is not a login.
    """CREATE TABLE IF NOT EXISTS oidc_clients (
        client_id    TEXT PRIMARY KEY,
        app          TEXT NOT NULL UNIQUE,
        secret_hash  TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        created      INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS oidc_codes (
        code_hash    TEXT PRIMARY KEY,
        client_id    TEXT NOT NULL REFERENCES oidc_clients(client_id) ON DELETE CASCADE,
        handle       TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        challenge    TEXT NOT NULL,
        nonce        TEXT,
        scope        TEXT NOT NULL,
        auth_time    INTEGER NOT NULL,
        exp          INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS oidc_tokens (
        token_hash TEXT PRIMARY KEY,
        client_id  TEXT NOT NULL REFERENCES oidc_clients(client_id) ON DELETE CASCADE,
        handle     TEXT NOT NULL,
        scope      TEXT NOT NULL,
        exp        INTEGER NOT NULL)""",
    # S7a Part D2, keys.py: a catalogue app's break-glass admin secret ("admin") and the key HMC
    # created through its API ("key"), sealed (vault.py). `blob` NULL: not held, `detail` says why.
    """CREATE TABLE IF NOT EXISTS app_keys (
        app    TEXT NOT NULL,
        what   TEXT NOT NULL,
        blob   TEXT,
        detail TEXT NOT NULL DEFAULT '',
        at     INTEGER NOT NULL,
        PRIMARY KEY (app, what))""",
    # HMC#62, services.py: an app enrolled in a service HMC runs. `ref` is the service's own id
    # (the zerobyte schedule); `hook_hash` the sha256 of the pre-backup webhook's bearer secret,
    # which only zerobyte holds in clear. For monitoring, `hook_hash` is the fingerprint of the
    # targets and dashboard last written, so the tick re-syncs only on change (part 5).
    """CREATE TABLE IF NOT EXISTS service_enroll (
        app       TEXT NOT NULL,
        fold      TEXT NOT NULL,
        ref       TEXT NOT NULL DEFAULT '',
        hook_hash TEXT NOT NULL DEFAULT '',
        hook_at   INTEGER,
        hook_note TEXT NOT NULL DEFAULT '',
        detail    TEXT NOT NULL DEFAULT '',
        at        INTEGER NOT NULL,
        by        TEXT NOT NULL,
        PRIMARY KEY (app, fold))""",
    # HMC#62 part 6, services.py: a zerobyte schedule that is not one app's, owned by HMC.
    # `spec` is its values when it was owned (JSON), what "Put back" restores.
    """CREATE TABLE IF NOT EXISTS system_backup (
        name TEXT PRIMARY KEY,
        ref  TEXT NOT NULL,
        spec TEXT NOT NULL,
        at   INTEGER NOT NULL,
        by   TEXT NOT NULL)""",
    # HMC#232, house.py: a panel (and an optional alert, JSON) the text model proposed for the
    # house's own hardware. `state` proposed, accepted (drawn on the site board) or rejected (kept,
    # so a later run does not propose it again). `series`/`fires` are what the check saw.
    """CREATE TABLE IF NOT EXISTS house_checks (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        job    TEXT NOT NULL,
        title  TEXT NOT NULL,
        expr   TEXT NOT NULL,
        legend TEXT NOT NULL DEFAULT '',
        unit   TEXT NOT NULL DEFAULT 'short',
        kind   TEXT NOT NULL DEFAULT 'timeseries',
        alert  TEXT,
        reason TEXT NOT NULL DEFAULT '',
        series INTEGER,
        fires  INTEGER,
        state  TEXT NOT NULL DEFAULT 'proposed',
        model  TEXT NOT NULL DEFAULT '',
        at     INTEGER NOT NULL,
        by     TEXT NOT NULL,
        pick   INTEGER NOT NULL DEFAULT 0)""",
    # services.py: a check the operator unticked in an app's Monitoring table ("metrics" or a
    # series name). Health is never here: it is on while the app is monitored.
    # The operator's memory limit for one app (sizing.set_memory), winning over app/sizing-grades.txt's
    # grade; kept out of the manifest so a refresh from the label never drops it.
    """CREATE TABLE IF NOT EXISTS memory_override (
        app    TEXT PRIMARY KEY,
        memory TEXT NOT NULL,
        by     TEXT,
        at     INTEGER)""",
    """CREATE TABLE IF NOT EXISTS monitor_off (
        app   TEXT NOT NULL,
        check_ TEXT NOT NULL,
        PRIMARY KEY (app, check_))""",
    # Contract 1.37 (hmkit spec.md §4 Task tokens and the relay): an app runs a task the person
    # confirmed, as them, until `expires`. Only sha256 of the token is kept, like api_tokens.
    # `sources` is a JSON list of app names.
    """CREATE TABLE IF NOT EXISTS task_tokens (
        id         TEXT PRIMARY KEY,
        hash       TEXT NOT NULL UNIQUE,
        handle     TEXT NOT NULL,
        app        TEXT NOT NULL,
        sources    TEXT NOT NULL,
        label      TEXT NOT NULL,
        created    INTEGER NOT NULL,
        expires    INTEGER NOT NULL,
        revoked_at INTEGER)""",
    # HMC#681, troubleshoot.py: one row per fault (service and normalised final line), counted at
    # every meeting; `report` is the model's answer as troubleshoot.shape keeps it, `excerpt` the
    # scrubbed lines it was given. The forge token is sealed (vault.py), never stored in clear.
    """CREATE TABLE IF NOT EXISTS troubleshoot_issues (
        fp        TEXT PRIMARY KEY,
        service   TEXT NOT NULL,
        kind      TEXT NOT NULL,
        line      TEXT NOT NULL,
        first_at  INTEGER NOT NULL,
        last_at   INTEGER NOT NULL,
        count     INTEGER NOT NULL,
        state     TEXT NOT NULL,
        report    TEXT,
        excerpt   TEXT,
        model     TEXT NOT NULL DEFAULT '',
        cost      REAL,
        currency  TEXT,
        filed_url TEXT,
        at        INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS troubleshoot_runs (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        at       INTEGER NOT NULL,
        until    INTEGER NOT NULL,
        by       TEXT NOT NULL,
        found    INTEGER NOT NULL,
        new      INTEGER NOT NULL,
        analysed INTEGER NOT NULL,
        filed    INTEGER NOT NULL,
        line     TEXT NOT NULL,
        errors   TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE IF NOT EXISTS troubleshoot_forge (
        id        INTEGER PRIMARY KEY CHECK (id = 1),
        url       TEXT NOT NULL,
        hmc_repo  TEXT NOT NULL DEFAULT '',
        token_enc TEXT,
        token_fp  TEXT,
        at        INTEGER NOT NULL,
        by        TEXT NOT NULL)""",
    # Apps of a restored HMC that this host does not run yet (away.py)
    """CREATE TABLE IF NOT EXISTS away_apps (
        app       TEXT PRIMARY KEY,
        product   TEXT NOT NULL,
        name      TEXT NOT NULL,
        label     TEXT,
        overrides TEXT NOT NULL,
        port      INTEGER,
        at        INTEGER NOT NULL)""",
    # HMC#670: a person asks for an instance of an installed HM app; an admin installs it from
    # the request (instreq.py). `state`: open, approved (installing), done, refused.
    """CREATE TABLE IF NOT EXISTS instance_requests (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        handle  TEXT NOT NULL,
        product TEXT NOT NULL,
        name    TEXT NOT NULL,
        display TEXT NOT NULL DEFAULT '',
        note    TEXT NOT NULL DEFAULT '',
        state   TEXT NOT NULL DEFAULT 'open',
        at      INTEGER NOT NULL,
        by      TEXT,
        decided INTEGER)""",
    # HMC#670 phase 4: Send to. Items of one instance offered to another instance of the product;
    # uris and labels only, the bytes are fetched when a recipient accepts (app/sendto.py).
    """CREATE TABLE IF NOT EXISTS sends (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        at      INTEGER NOT NULL,
        sender  TEXT NOT NULL,
        source  TEXT NOT NULL,
        target  TEXT NOT NULL,
        items   TEXT NOT NULL,
        note    TEXT NOT NULL DEFAULT '',
        state   TEXT NOT NULL,
        by      TEXT,
        decided INTEGER,
        result  TEXT)""",
    # HMC#670 phase 3: which of a product's instances a person's routed items go to, where they
    # reach more than one (instances.resolve). Chosen on Account among the person's own grants.
    """CREATE TABLE IF NOT EXISTS instance_choice (
        handle  TEXT NOT NULL,
        product TEXT NOT NULL,
        app     TEXT NOT NULL,
        PRIMARY KEY (handle, product))""",
    # HMC#735: what an image's labels say (app/images.py), and the releases each app's registry
    # listed last, so an app's page asks no registry and survives a restart of HMC.
    """CREATE TABLE IF NOT EXISTS image_labels (
        image   TEXT PRIMARY KEY,
        digest  TEXT,
        label   TEXT,
        changes TEXT,
        at      INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS app_tags (
        app     TEXT PRIMARY KEY,
        repo    TEXT NOT NULL,
        tags    TEXT NOT NULL,
        at      INTEGER NOT NULL)""",
]

# Additive columns on tables that predate them, guarded by a column check.
COLUMNS = [
    # Dismiss: an acknowledged item stayed listed until its cause cleared,
    # and some never clear (a release skipped on purpose, a day of OOM kills). Dismissed, it
    # leaves the list and the counts; it comes back like an ack, worse or cleared and returned.
    ("attention_ack", "dismissed", "INTEGER NOT NULL DEFAULT 0"),
    ("ai_overrides", "auto", "INTEGER NOT NULL DEFAULT 0"),   # the app's own row on Automatic (models.settle)
    ("house_checks", "pick", "INTEGER NOT NULL DEFAULT 0"),   # HMC#232: in the optimal set
    ("users", "email", "TEXT"),
    # contract 2.1 `household` (docs/architecture.md D1): 0 for a person who never signs in, a
    # child a parent's connection concerns. Every person before it signs in.
    ("users", "sign_in", "INTEGER NOT NULL DEFAULT 1"),
    # HMC#337: an admin turned passkeys off for this account (rows kept). webauthn_id is the
    # random 16-byte WebAuthn user handle, made at the first enrolment; never the handle text,
    # because a passkey must not carry a household member's name.
    # oidc.py: 0 for a client whose product cannot send PKCE (catalogue `signin.pkce: false`).
    ("oidc_clients", "pkce", "INTEGER NOT NULL DEFAULT 1"),
    ("users", "passkeys_off", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "webauthn_id", "BLOB"),
    # HMC#353: the walkers switch. Walkers were removed (2.51.0); the column stays unread so a
    # fresh install and an upgraded one keep the same schema.
    ("users", "walkers", "INTEGER NOT NULL DEFAULT 1"),
    # HMC#446, HMC#448 (contract 1.52 Home): the person's launcher order, a JSON list of tile
    # keys (app.home), and the app HMC opens instead of the launcher. NULL: by name, none.
    ("users", "home_order", "TEXT"),
    ("users", "home_default", "TEXT"),
    # contract 2.3 (app/profile.py): the person's profile, a JSON object of the fields set. NULL: none.
    ("users", "profile", "TEXT"),
    # contract 2.34 (app/iconset.py): how app icons are drawn for this person. NULL: the default.
    ("users", "style", "TEXT"),
    ("apps", "backup_admin", "TEXT"),
    ("apps", "label", "TEXT"),        # HMC's own name for the app; NULL = the contract's
    ("apps", "product", "TEXT"),      # HMC#670: the product this app is an instance of; NULL = its own name
    ("reveal", "account", "TEXT"),    # S7a D2: the sign-in name shown; NULL = hmadmin
    ("reveal", "note", "TEXT"),       # S7a D2: where it signs in, from the catalogue entry
    ("links", "icon", "BLOB"),        # HMC#32: the tile's image, sniffed, 256 KB at most
    ("links", "icon_type", "TEXT"),
    ("refs", "secret_enc", "TEXT"),   # HMC#60: v1:base64(nonce+ciphertext), see vault.py
    # docs/architecture.md: what the image's label would deploy (JSON), the image it was read from,
    # and a "image and latest manifest" stopped on a conflict, waiting for the operator's choice.
    # The operator's delta is not a column: it is derived from `manifest` (overrides.py).
    ("app_ops", "baseline", "TEXT"),
    ("app_ops", "baseline_from", "TEXT"),
    ("app_ops", "pending", "TEXT"),
    # S7a Part C: the trusted header an adapter app reads its user from (catalogue signin
    # `header`). Set, the app's router chains HMC's forwardAuth; NULL, it never does.
    ("apps", "auth_header", "TEXT"),
    # HMC#713: why a call failed (truncated; never the prompt or the output), and the part of
    # tokens_in a provider read from or wrote to its prompt cache, priced apart.
    ("ai_call", "why", "TEXT"),
    ("ai_call", "tokens_cache_read", "INTEGER NOT NULL DEFAULT 0"),
    ("ai_call", "tokens_cache_write", "INTEGER NOT NULL DEFAULT 0"),
    # HMC#507: the local engine's own times, answer and load, so an inflow run reads tokens a
    # second and loads without the time a call waited in the engine's queue.
    ("ai_call", "eval_ms", "INTEGER"),
    ("ai_call", "load_ms", "INTEGER"),
    ("ai_call", "wait_ms", "INTEGER"),       # the time it stood in the local engine's line, no part of `ms`
    ("ai_month", "tokens_cache_read", "INTEGER NOT NULL DEFAULT 0"),
    ("ai_month", "tokens_cache_write", "INTEGER NOT NULL DEFAULT 0"),
]


def path():
    return config.DATA / "hmc.sqlite"


def connect(create: bool = True) -> sqlite3.Connection:
    """`create=False` opens an existing file only (raises sqlite3.OperationalError otherwise):
    a background job must never be the one that brings an empty database into being."""
    target = path() if create else f"file:{path()}?mode=rw"
    con = sqlite3.connect(target, timeout=10, isolation_level=None, uri=not create)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=10000")
    return con


def init() -> None:
    config.DATA.mkdir(parents=True, exist_ok=True)
    con = connect()
    try:
        con.execute("PRAGMA journal_mode=WAL")
        for stmt in SCHEMA:
            con.execute(stmt)
        from . import auditlog
        for table, col, typ in COLUMNS + [("audit", c, t) for c, t in auditlog.COLUMNS]:
            if col not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        auditlog.backfill(con)            # HMC#76: rows from before the schema get it
        # A household light or dark from before 2.92.0, or tron from before 4.01.0, becomes Auto: the device
        # decides (pages.THEMES).
        con.execute("UPDATE refs SET fields_json = '{\"value\": \"auto\"}' WHERE id = 'hm/theme' "
                    "AND json_extract(fields_json, '$.value') IN ('light', 'dark', 'tron')")
        # The catalogue's title before 4.82.0, kept as the installed app's name: too long for a tile.
        con.execute("UPDATE apps SET name = 'Files' WHERE name = 'Files (FileBrowser Quantum)'")
        con.execute("CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts)")
        con.execute("CREATE INDEX IF NOT EXISTS audit_action ON audit(action, ts)")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email) "
                    "WHERE email IS NOT NULL")
        from . import appstate, devices, inflow, jobs, modelcat, push, routing, syncboard, wallpaper, webos    # domain tables live beside their code
        appstate.init(con)
        syncboard.init(con)
        routing.init(con)
        jobs.init(con)
        inflow.init(con)
        modelcat.init(con)
        devices.init(con)
        push.init(con)
        wallpaper.init(con)
        webos.init(con)
    finally:
        con.close()


def audit(con: sqlite3.Connection, actor: str, action: str, target: str, detail: str = "", **kw) -> int:
    """One audit event (HMC#76): the table row and its JSONL line. `kw` is auditlog.write's
    result, op, args_hash, fields and kind; the rest is inferred (docs/architecture.md)."""
    from . import auditlog
    return auditlog.write(con, actor, action, target, detail, **kw)
