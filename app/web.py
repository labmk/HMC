"""HMC core (S2): sign-in, tokens, the registry and the People page.

HMC owns `/` and `/_hmc/` on its origin; every app is routed by Traefik
straight to the app at `/<app>/`, so HMC is never on an app's request path
(docs/architecture.md, T4). The client API is hmkit contract/spec.md §4, and the
kit's `mock-hmc` is the reference behaviour it must match.
"""
from __future__ import annotations

import asyncio
import calendar
import concurrent.futures
import datetime
import functools
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from urllib.parse import quote, urlencode, urlsplit

import yaml
from fastapi import FastAPI, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
                               Response, StreamingResponse)
from starlette.concurrency import run_in_threadpool

from contextvars import ContextVar, copy_context

from . import backfill, jobs, measure, overrides, webaccess, tasks, s5verify
from . import aigate, aiprofile, inflow, appcontrol, apppage, ladder, autoupdate, appmenu, appstate, mcp, origin, searchindex, sizing, syncboard, troubleshoot
from . import i18n, iconset, instances, instreq, sendto, updates
from . import appfiles, declare, devices, homemap, host, radio, wallpaper, webos, widgets, modelcat, modelfeed, modelnew, modelreview, modules, persons, retire, places, profile, tasktokens
from . import files as filesmod
from . import home as homemod     # `home` is the launcher route below
from . import (access, accounts, agent, apitokens, appsignin, attention, auditlog, away, backup, badges, catalogue, central, cloudflare, config, db, demo, edge, gdrive, hostaudit, house, keys, links, menu, menuweb, metrics, models, offsite, oidc, onboard, ops, pages, passkeys, push, registry, reset, routing, services, setup, space,
               restore, selfupdate, settings, static, tokens)

SIGNER: tokens.Signer | None = None
ALLOW_ANON = {"/_hmc/healthz", "/_hmc/version", "/_hmc/api/keys", "/_hmc/api/login",
              # contract 2.22 Devices: a screen asks for a code and polls for its token; both are
              # bounded (devices.WAITING_MAX, a random pair id) and hand out nothing until a
              # signed-in person approves the code.
              "/_hmc/api/devices/pair", "/_hmc/api/devices/pair/{pair}",
              "/_hmc/api/refresh", "/_hmc/api/logout", "/_hmc/login", "/_hmc/setup",
              # HMC#337: a passkey sign-in starts from a stranger; both steps check the challenge,
              # the origin and the signature themselves, and 404 where no RP ID is set.
              "/_hmc/passkeys/login/begin", "/_hmc/passkeys/login/finish",
              # docs/architecture.md: the native apps' sign-in. The hand-off page sends a
              # stranger to /_hmc/login and ends a bad request on a page; the code exchange and
              # the native ceremony check the code, the verifier or the signature themselves.
              "/_hmc/app/signin", "/_hmc/api/login/code",
              "/_hmc/api/passkeys/login/begin", "/_hmc/api/passkeys/login/finish",
              "/.well-known/apple-app-site-association",
              "/_hmc/setup/api", "/_hmc/setup/restore", "/_hmc/setup/restore/api", "/_hmc/recover",
              "/_hmc/manifest.webmanifest", "/_hmc/sw.js", "/_hmc/offline", "/", "/_hmc",
              "/_hmc/",
              # S7a Part B: public by the OIDC spec (discovery, keys); authorize sends a
              # stranger to /_hmc/login and ends a bad request on a page, never a redirect.
              # token and userinfo authenticate the client or the bearer, so they stay off.
              "/_hmc/oidc/.well-known/openid-configuration", "/_hmc/oidc/jwks",
              "/_hmc/oidc/authorize",
              # S7a Part C: Traefik's forwardAuth asks with the visitor's cookie; the route
              # answers 200, a sign-in redirect or 403 itself (auth_verify).
              "/_hmc/auth/verify/{app_name}"}
MESSAGES = {"started": "Started. Reload to follow it; the row below says how it ended.",
            "files-uploaded": "Uploaded.", "files-made": "Folder made.", "files-moved": "Moved.",
            "files-mode": "Mode changed.", "files-owner": "Owner changed.", "files-deleted": "Deleted.",
            "opsaved": "Saved.", "rb-linked": "Linked.", "rb-unlinked": "Link removed.",
            "depsaved": "Saved. It applies on the next Redeploy.",
            "acked": "Acknowledged. It stays listed, and comes back if it gets worse.",
            "dismissed": "Dismissed. It comes back if it gets worse, or clears and returns.",
            "enrolled": "Enrolled.", "pending": "Gate passed. The app is pending until it announces managed_by: hmc.",
            "rechecked": "Rechecked.", "check-started": "Check started: running, health, contract and image. Reload to see the result.", "installing": "Install started. Its apps appear in Operations as they deploy; the audit log has the result.", "renamed": "Name saved.", "saved": "Saved.", "backup-started": "Backup started. Last copy shows how it ended.", "unchanged": "Nothing changed.",
            "update-started": "Update started; the item closes once the new version runs.",
            "model-given": "Model given; the app has it now.", "model-not-given": "The app did not take the model; its Models row says why.", "refused": "The app refused the change; nothing was written.", "added": "Person added.",
            "changed": "Passphrase changed.", "sync": "Saved. Every device follows it on its next run.", "pwset": "Passphrase set. Their sessions ended.",
            "email": "Email saved.", "profile": "Profile saved.", "pk-added": "Passkey added.", "pk-renamed": "Passkey renamed.",
            "pk-removed": "Passkey removed. Your sessions on other devices ended.", "setup": "Administrator created. Sign in with it now.",
            "linked": "Link added. Choose who sees it on People.", "unlinked": "Link removed.",
            "linked-noicon": "Link added. The site offered no usable icon; upload one below.",
            "icon": "Icon saved.", "icon-none": "The site offered no usable icon; the tile keeps its letter.",
            "icon-removed": "Icon removed.", "link-saved": "Link saved.",
            "undone": "Undone: the app removed it.", "imported": "Measurement imported."}


@asynccontextmanager
async def lifespan(_app):
    global SIGNER
    db.init()
    routing.use_disk_for_temp()  # uploads spool to disk, not the memory-backed /tmp (HMC#259)
    ops.sweep_interrupted()      # a row left `running` by a killed process (HMC#259)
    SIGNER = tokens.load_signer()
    con = db.connect()
    try:
        jobs.sweep_interrupted(con)
        settings.migrate(con)    # the retired self-served APK link (settings.py)
        measure.cleanup_interrupted()
        onboard.cutover(con)     # before anything can create an admin (onboard.py)
        modules.migrate(con)     # after cutover: a host set up before modules gets them all
        accounts.prune(con)
        demo.restore_admin(con)  # a demo's reset brings the kept state's passphrase back
        if central.get_ref(con, "hm/location"):
            _hold_home(con, "hmc")    # 4.75.0: a home saved before the region (contract 2.28) gains it
        central.hold_all(con)    # 4.02.0: refs no longer chosen per app are held for every app
        ladder.seed(con)         # 4.57.0: a household with a tier gets its ladder once (HMC#658)
    finally:
        con.close()
    selfupdate.start_check()     # an update that restarted HMC reports here (selfupdate.py)
    if config.ADMIN_ENV_SET:
        print("hmc: HMC_ADMIN_USER/HMC_ADMIN_HASH are ignored since 1.22.0; "
              "a lost last admin comes back with the recovery code at /_hmc/recover", flush=True)
    task = asyncio.create_task(backup.loop(also=(attention.tick, _routing_tick, auditlog.tick,
                                                         hostaudit.tick, services.monitor_tick, metrics.loop_done,
                                                         space.tick, modelreview.tick, origin.tick, modelfeed.tick, modelnew.tick,
                                                         _retire_tick, _autoupdate_tick, troubleshoot.tick, searchindex.tick,
                                                         demo.tick)))
    worker = asyncio.create_task(jobs.loop(_issue))
    pushes = asyncio.create_task(push.loop())
    night = asyncio.create_task(jobs.loop(_issue, jobs.OWN_LANE, first=inflow.sweep))
    try:
        yield
    finally:
        task.cancel()
        worker.cancel()
        night.cancel()
        pushes.cancel()
        await asyncio.gather(task, worker, night, pushes, return_exceptions=True)


def _retire_tick() -> None:
    """On a model's shutdown day its users move to its replacement (HMC#491)."""
    retire.tick()


def _autoupdate_tick() -> None:
    """Automatic updates inside their window (autoupdate.py), after attention's look."""
    autoupdate.tick(_issue, lambda: signer().jwks())


def _routing_tick() -> None:
    """Retries, the events poll and receipt retention ride on the five-minute loop (S5)."""
    routing.tick(_issue)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def signer() -> tokens.Signer:
    global SIGNER
    if SIGNER is None:
        SIGNER = tokens.load_signer()
    return SIGNER


# --- plumbing -------------------------------------------------------------

def _same_origin(request: Request) -> bool:
    """CSRF guard for every unsafe method (docs/architecture.md §D). A browser always sends
    Origin on a cross-site POST; a native client sends none and authenticates
    with a body or header token, which a cross-site page cannot forge. A
    cookie-carrying form post with neither Origin nor Referer is refused."""
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if origin:
        return origin != "null" and urlsplit(origin).netloc == host
    referer = request.headers.get("referer")
    if referer:
        return urlsplit(referer).netloc == host
    return not request.cookies


SLOW_REQUEST = 2.0      # seconds: a request this slow is logged by guard


@app.middleware("http")
async def guard(request: Request, call_next):
    # /_hmc/share is the PWA share target (S5 Part D): an OS share sheet posts with no Origin.
    # A cross-site page's POST carries neither cookie (hm_access Lax, hm_refresh Strict), so it
    # arrives signed out, and the route only spools: sending is a same-origin POST.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path != "/_hmc/share" \
            and not _same_origin(request):
        return JSONResponse({"error": "cross-origin request refused"}, status_code=403)
    request.state.issue = None
    request.state.held = 0.0    # seconds a long poll waited on purpose, not counted as slow
    pages.METHOD.set(request.method)
    pages.PATH.set(request.url.path)
    pages.NATIVE.set("HMobile/" in request.headers.get("user-agent", ""))
    i18n.LANG.set(i18n.choose(request.headers.get("accept-language"), _household_language))
    rid = secrets.token_hex(8)
    auditlog.CTX.set({"src": _address(request), "request_id": rid})
    began = time.monotonic()
    response = await call_next(request)
    metrics.count_request(response.status_code)
    if response.status_code in (502, 504) and "cf-ray" in request.headers:
        # Cloudflare puts its own page over an origin's 502 and 504, so HMC's reason never reaches
        # the person (HMC#764); a 503 it hands through as it is.
        response.status_code = 503
    took = time.monotonic() - began
    if took - request.state.held >= SLOW_REQUEST:
        # a page that opens slowly on a phone is measured here, not guessed at: method, path
        # (never the query, which can carry a token) and seconds, in the container's log
        print(f"hmc: slow request {request.method} {request.url.path} {took:.1f} s {rid}", flush=True)
    response.headers.setdefault("Server-Timing", f"app;dur={took * 1000:.0f}")
    response.headers.setdefault("X-Request-Id", rid)
    if request.state.issue:
        _set_cookies(response, *request.state.issue)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        response.headers["Content-Security-Policy"] = pages.CSP
        response.headers.setdefault("Cache-Control", "no-store")
        vary = response.headers.get("vary")
        response.headers["Vary"] = f"{vary}, Accept-Language" if vary else "Accept-Language"
    if request.url.path.startswith("/_hmc/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def _con():
    return db.connect()


def _household_language() -> str:
    """hm/language, for a request whose Accept-Language names nothing HMC ships (i18n.choose)."""
    con = db.connect(create=False)
    try:
        return central.ref_fields(central.get_ref(con, "hm/language")).get("value", "")
    finally:
        con.close()


def _address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _set_cookies(resp: Response, access: str, refresh: str) -> None:
    secure = not config.INSECURE_COOKIE
    resp.set_cookie("hm_access", access, max_age=config.ACCESS_TTL, path="/",
                    httponly=True, secure=secure, samesite="lax")
    resp.set_cookie("hm_refresh", refresh, max_age=accounts.refresh_ttl(), path="/_hmc/",
                    httponly=True, secure=secure, samesite="strict")


def _clear_cookies(resp: Response) -> None:
    secure = not config.INSECURE_COOKIE
    resp.delete_cookie("hm_access", path="/", secure=secure, httponly=True, samesite="lax")
    resp.delete_cookie("hm_refresh", path="/_hmc/", secure=secure, httponly=True, samesite="strict")


def _issue_for(con, handle: str) -> str:
    """A person's access token, with the apps they may open (contract 1.65 §3 `apps`)."""
    return signer().issue(handle, apps=access.claim(con, handle))


def _grant(con, user) -> dict:
    access = _issue_for(con, user["handle"])
    refresh = accounts.new_refresh(con, user)
    return {"access_token": access, "token_type": "Bearer", "expires_in": config.ACCESS_TTL,
            "refresh_token": refresh, "user": user["handle"]}


def _token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:] if header.startswith("Bearer ") else request.cookies.get("hm_access")


def _claims(request: Request) -> dict | None:
    tok = _token(request)
    if not tok:
        return None
    verdict, claims = tokens.verify(tok, signer().jwks(), config.ORIGIN, int(time.time()))
    return claims if verdict == "valid" else None


def _user(request: Request, con):
    """The signed-in person for an HMC page. A valid access token must still
    name an enabled person: disabling someone takes effect on HMC's own pages
    at once, not in 15 minutes. With no valid access token, a valid refresh
    cookie (which reaches /_hmc/ only) is rotated here and new cookies ride
    out on the response."""
    claims = _claims(request)
    if claims:
        user = accounts.active(con, claims["sub"])
        iconset.use(user)
        return user
    ref = request.cookies.get("hm_refresh")
    if not ref:
        return None
    user, new = accounts.rotate(con, ref)
    if not user:
        return None
    request.state.issue = (_issue_for(con, user["handle"]), new)
    iconset.use(user)
    return user


def _html(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status)


def _to_login(request: Request) -> RedirectResponse:
    nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse("/_hmc/login?next=" + quote(nxt, safe=""), status_code=303)


def _safe_next(nxt: str | None) -> str:
    """Only a path on this origin: a login that redirects anywhere it is told
    is an open redirect with HMC's name on it."""
    if not nxt or not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        return "/_hmc/"
    return nxt


def _not_found() -> JSONResponse:
    return JSONResponse({"error": "not found"}, status_code=404)


def _page_user(request: Request, con, admin: bool = False):
    """(user, early_response). Signed out: to the login. Signed in but not an
    admin on an admin page: 404, never 403 (hmkit accounts.md)."""
    user = _user(request, con)
    if not user:
        return None, _to_login(request)
    if admin and not user["is_admin"]:
        return None, _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
    return user, None


async def _form(request: Request) -> dict:
    form = await request.form()
    return {k: (v if isinstance(v, str) else "") for k, v in form.items()}


def _msg(request: Request) -> str:
    """The flash a redirect named; `msg.<code>` in the catalogue once its page is translated,
    MESSAGES's English until then (docs/architecture.md, one menu section per PR). `f` is a
    one-time token for a text a code cannot name (`_flash_url`)."""
    token = request.query_params.get("f", "")
    if token:
        return FLASH.pop(token, ("", 0))[0]
    code = request.query_params.get("m", "")
    return i18n.t(f"msg.{code}") if f"msg.{code}" in i18n.tables()[i18n.FALLBACK] else MESSAGES.get(code, "")


FLASH: dict = {}          # token -> (text, expires): a saved POST's answer, read once by the page it redirects to
FLASH_SECONDS = 120


def _flash_url(url: str, text: str) -> str:
    """`url` with the flash it carries: `?m=saved` for the common one, else a one-time token. The
    text is kept here, not in the address, so a link cannot put words on a page."""
    if not text:
        return url
    join = "&" if "?" in url else "?"
    if text in (MESSAGES["saved"], i18n.t("msg.saved")):
        return f"{url}{join}m=saved"
    now = time.time()
    for k in [k for k, (_, until) in FLASH.items() if until < now]:
        del FLASH[k]
    token = secrets.token_urlsafe(9)
    FLASH[token] = (text, now + FLASH_SECONDS)
    return f"{url}{join}f={token}"


@app.exception_handler(menuweb.Redirect)
async def _menu_redirect(request: Request, exc: menuweb.Redirect):
    """A saved POST on a menu node answers with its page (menuweb.target), so a reload is a GET."""
    return RedirectResponse(_flash_url(exc.url, exc.flash), status_code=303)


# --- unauthenticated ------------------------------------------------------

@app.get("/")
def root():
    # The bare address opens HMC itself: the default app if the person chose one (HMC#448).
    return RedirectResponse("/_hmc/?start", status_code=302)


@app.get("/_hmc")
def hmc_noslash():
    return RedirectResponse("/_hmc/", status_code=308)


@app.get("/_hmc/healthz")
def healthz():
    return PlainTextResponse("ok")


@app.get("/_hmc/version")
def version():
    # docs/architecture.md C: what a native app needs before anyone signs in
    return {"app": "hmc", "version": config.VERSION, "passkey_rp_id": passkeys.rp_id(), "app_signin": True}


@app.get("/_hmc/manifest.webmanifest")
def manifest():
    body = {"name": "HMC", "short_name": "HMC", "id": "/_hmc/", "start_url": "/_hmc/?start",
            "scope": "/", "display": "standalone", "background_color": "#1f2937",
            "theme_color": "#1f2937",
            "icons": [{"src": static.url("icon-192.png"), "sizes": "192x192", "type": "image/png"},
                      {"src": static.url("icon-512.png"), "sizes": "512x512", "type": "image/png"},
                      {"src": static.url("icon.svg"), "sizes": "any", "type": "image/svg+xml"}],
            # S5 Part D: the installed PWA appears in the share sheet; a shared file lands on the
            # upload page's confirm step, nothing is sent before the person presses Send.
            "share_target": {"action": "/_hmc/share", "method": "POST", "enctype": "multipart/form-data",
                             "params": {"title": "title", "text": "text", "url": "url",
                                        "files": [{"name": "file", "accept": ["*/*"]}]}}}
    return Response(json.dumps(body), media_type="application/manifest+json",
                    headers={"Cache-Control": "no-cache"})


SW = """// HMC's service worker. Scope /_hmc/ only: HMC shares its origin with every
// mounted app, and a root-scoped worker would intercept all of them (hmkit
// contract/spec.md §2 rule 5 applies to HMC too). Caches the shell and the
// offline page, never an /api/ response (hmkit webapp.md §4).
const CACHE = 'hmc:shell-__VERSION__';
const SHELL = __SHELL__;
const DEADLINE = 4000;
self.addEventListener('install', e => e.waitUntil((async () => {
  const c = await caches.open(CACHE);
  for (const u of SHELL) { try { await c.add(u); } catch (_) {} }
  self.skipWaiting();
})()));
self.addEventListener('activate', e => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k.startsWith('hmc:') && k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));
self.addEventListener('message', e => {
  if (e.data === 'signout') e.waitUntil(caches.keys().then(ks =>
    Promise.all(ks.filter(k => k.startsWith('hmc:')).map(k => caches.delete(k)))));
});
async function answers() {
  try {
    const r = await Promise.race([fetch('/_hmc/healthz', {cache: 'no-store'}),
      new Promise((_, no) => setTimeout(() => no(new Error('deadline')), DEADLINE))]);
    return r.ok;
  } catch (_) { return false; }
}
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin || u.pathname.startsWith('/_hmc/api/')) return;
  if (u.pathname.startsWith('/_hmc/static/')) {
    e.respondWith(caches.match(e.request).then(r => r || fetch(e.request)));
    return;
  }
  if (e.request.mode === 'navigate') {
    e.respondWith((async () => {
      const page = fetch(e.request);
      const LATE = {}, late = new Promise(ok => setTimeout(() => ok(LATE), DEADLINE));
      try {
        const first = await Promise.race([page, late]);
        if (first !== LATE) return first;
        // Slow is not offline: a page waiting on an app (its menu, its counts) still comes
        // when HMC answers its health route; only no answer there shows the offline page.
        if (await answers()) return await page;
      } catch (_) {}
      return (await caches.match('/_hmc/offline')) ||
        new Response('HMC is offline.', {status: 503, headers: {'Content-Type': 'text/plain'}});
    })());
  }
});
"""


@app.get("/_hmc/sw.js")
def service_worker():
    body = SW.replace("__VERSION__", config.VERSION).replace(
        "__SHELL__", json.dumps(static.shell() + ["/_hmc/offline"]))
    return Response(body, media_type="text/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/_hmc/"})


@app.get("/_hmc/offline")
def offline():
    return _html(pages.offline())


@app.get("/_hmc/static/{name}")
def static_file(name: str):
    found = static.resolve(name)
    if not found:
        return _not_found()
    body, ctype = found
    return Response(body, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


# --- the client API (hmkit contract/spec.md §4) ---------------------------

def _throttle_reply(wait: float) -> JSONResponse:
    secs = max(1, int(wait + 0.999))
    return JSONResponse({"error": f"too many failed sign-ins; try again in {secs} s"},
                        status_code=429, headers={"Retry-After": str(secs)})


@app.post("/_hmc/api/login")
async def api_login(request: Request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON body {user, passphrase} required"}, status_code=400)
    handle, pw = str(body.get("user") or ""), str(body.get("passphrase") or "")
    con = _con()
    try:
        wait = accounts.throttled(con, handle, _address(request))
        if wait:
            return _throttle_reply(wait)
        user = accounts.authenticate(con, handle, pw, _address(request))
        if not user:
            return JSONResponse({"error": "invalid credentials"}, status_code=401)
        db.audit(con, user["handle"], "login", "api")
        out = _grant(con, user)
    finally:
        con.close()
    resp = JSONResponse(out)
    _set_cookies(resp, out["access_token"], out["refresh_token"])
    return resp


async def _refresh_token_from(request: Request) -> str | None:
    tok = request.cookies.get("hm_refresh")
    if tok:
        return tok
    try:
        body = await request.json()
    except ValueError:
        return None
    return body.get("refresh_token") if isinstance(body, dict) else None


@app.post("/_hmc/api/refresh")
async def api_refresh(request: Request):
    tok = await _refresh_token_from(request)
    con = _con()
    try:
        user, new = accounts.rotate(con, tok or "")
        access = _issue_for(con, user["handle"]) if user else None
    finally:
        con.close()
    if not user:
        resp = JSONResponse({"error": "invalid refresh token"}, status_code=401)
        _clear_cookies(resp)
        return resp
    resp = JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": config.ACCESS_TTL,
                         "refresh_token": new, "user": user["handle"]})
    _set_cookies(resp, access, new)
    return resp


@app.post("/_hmc/api/logout")
async def api_logout(request: Request):
    tok = await _refresh_token_from(request)
    con = _con()
    try:
        accounts.revoke(con, tok or "")
    finally:
        con.close()
    resp = Response(status_code=204)
    _clear_cookies(resp)
    return resp


@app.get("/_hmc/api/me")
def api_me(request: Request):
    claims = _claims(request)
    if not claims:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return {"sub": claims["sub"], "exp": claims["exp"]}


# Cloudflare's request body cap on the Free and Pro plans. A request through the tunnel that is
# bigger dies at the edge with a 413 that carries nothing of HMC's (HMC#259).
EDGE_MAX_BYTES = 100 * 1000 * 1000


def _upload_limit(request: Request) -> dict:
    """The largest file `POST /_hmc/api/ingest` takes FROM THIS CLIENT, AS IT IS CONNECTED NOW:
    HMC's own limit, and the edge's when the request came through Cloudflare. The target app's
    own ceiling is per target (`max_bytes` on each ingest target). For a phone that wants to
    skip, or hold for Wi-Fi at home, a file it would otherwise send to a certain 413."""
    own = routing.max_bytes()
    edge = bool(request.headers.get("cf-ray") or request.headers.get("cf-connecting-ip"))
    limit = min(own, EDGE_MAX_BYTES - 65536) if edge else own
    # 1.60 (HMC#488): the size above which a file goes in parts on every path, Settings > Upload's.
    return {"max_bytes": limit, "hmc_max_bytes": own, "via_edge": edge, "parts": True,
            "parts_above": min(routing.part_bytes(), own)}


@app.get("/_hmc/api/apps")
def api_apps(request: Request):
    """The enrolled apps that granted this person something (docs/architecture.md §A,
    "no grant, no app"). The app still refuses a token it never mapped; this
    hides the tile too, so the list does not show everyone which apps exist.
    The identity must still be enabled here."""
    claims = _claims(request)
    con = _con()
    try:
        user = accounts.active(con, claims["sub"]) if claims else None
        if not user:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        # HMC#61: <hm-bar>'s drawer shows who is signed in and, for an admin, the household
        # Settings and the current app's settings page (HMC#44's one menu, not a copy).
        apps = _visible_apps(con, claims["sub"])
        # 1.58 (HMC#483): a catalogue app declares no icon; HMC serves the picture its entry
        # names, so the path is absolute on HMC's origin, hashed and cookie-free. Here only:
        # Home's tile joins `icon` to base_path and draws catalogue_icon itself.
        # 2.34: the same for every app HMC has a drawing of, in this person's style.
        iconset.use(user)
        icons = catalogue.icons()
        for a in apps:
            drawn = icons.get(a["app"]) or iconset.file(a["app"], a["product"])
            if drawn:
                a["icon"] = static.url(drawn)
        if user["is_admin"]:
            rows = {r["app"]: r for r in registry.enrolled(con)}
            for a in apps:
                r = rows.get(a["app"])
                if r and appstate.declared(json.loads(r["contract"])) is not None:
                    a["settings"] = f"/_hmc/admin/apps/{a['app']}"
        # 1.64 (hmkit#504): the phone's Scan quick action lists the apps that declare a scan
        scans = routing.scans(con, claims["sub"])
        for a in apps:
            if a["app"] in scans:
                a["scan"] = scans[a["app"]]
        me = {"handle": user["handle"], "display": user["display"] or user["handle"], "is_admin": bool(user["is_admin"])}
        apps, shown, arranged = homemod.arrange(con, claims["sub"], apps, links.visible(con, claims["sub"]))
        return {"apps": apps, "links": shown, "me": me, "home": arranged,
                "upload": _upload_limit(request), "contract": routing.CONTRACT, "hmc": config.VERSION}
    finally:
        con.close()


@app.put("/_hmc/api/home")
async def api_home(request: Request):
    """The person's Home (contract 1.52, HMC#446, HMC#448): launcher order and default app. As the
    person, a token or the page's cookie (the guard refuses a cross-site write)."""
    claims = _claims(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    con = _con()
    try:
        if not claims or not accounts.active(con, claims["sub"]):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        apps, shown = _visible_apps(con, claims["sub"]), links.visible(con, claims["sub"])
        names = {a["app"] for a in apps}
        err = homemod.put(con, claims["sub"], body, names, names | {homemod.link_key(l["id"]) for l in shown})
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return homemod.arrange(con, claims["sub"], apps, shown)[2]
    finally:
        con.close()


@app.get("/_hmc/api/keys")
def api_keys():
    return JSONResponse(signer().jwks(), headers={"Cache-Control": "public, max-age=300"})


# --- the ops API: scoped tokens, or an admin's Bearer (docs/architecture.md; 1.12) ----
# Authorization: Bearer hmc_... on /_hmc/api/ops/* only; a token is accepted nowhere else:
# `_token` hands a non-JWT to tokens.verify, which refuses it. Since contract 1.12 (HMC#269) an
# admin person's access token is accepted too, as the Bearer HEADER only. Cookies are never read
# here: every mounted app's script runs on this origin and its fetches carry hm_access, so a
# cookie accepted here would let any app's page update or uninstall every app; the cookie is
# HttpOnly, so no script can turn it into a header.

def _ops_api(request: Request, con, scope: str):
    """({name, actor}, None) or (None, the refusal). `actor` is what the audit names."""
    header = request.headers.get("authorization", "")
    tok = header[7:].strip() if header.startswith("Bearer ") else None
    if tok and not tok.startswith(apitokens.PREFIX):
        verdict, claims = tokens.verify(tok, signer().jwks(), config.ORIGIN, int(time.time()))
        person = accounts.active(con, claims["sub"]) if verdict == "valid" else None
        if not person:
            return None, JSONResponse({"error": "invalid token"}, status_code=401)
        if not person["is_admin"]:
            # 404 as every admin route of the person API (hmkit 5.34.3): a 401 makes a client
            # renew and then sign a valid person out of every screen (spec §5).
            return None, JSONResponse({"error": "not found"}, status_code=404)
        return {"name": person["handle"], "actor": person["handle"]}, None
    row, status, error = apitokens.check(con, tok, scope, _address(request))
    if status:
        reply = JSONResponse({"error": error}, status_code=status)
        if status == 429:
            secs = max(1, int(accounts.throttled(con, apitokens.throttle_key(tok), _address(request)) + 0.999))
            reply.headers["Retry-After"] = str(secs)
        return None, reply
    return {"name": row["name"], "actor": f"token:{row['name']}"}, None


def _api_target(con, who: str, app_: str):
    """None when `app_` is an app HMC owns and can act on, else the reply."""
    if not registry.APP_NAME.match(app_):
        return _not_found()
    try:
        owner = agent.call(who, "status", app_).get("owner")
    except agent.Unreachable as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except agent.Error:
        return _not_found()
    if owner != "hmc":
        return _not_found()       # hand or absent: HMC does not act on it
    return None


@app.get("/_hmc/api/ops/catalogue")
def api_ops_catalogue(request: Request):
    """S7a Part D1: every entry, `why` null when it can be installed."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        return early or {"catalogue": catalogue.entry_rows(con)}
    finally:
        con.close()


@app.get("/_hmc/api/ops/catalogue/{product}")
def api_ops_catalogue_product(product: str, request: Request):
    """One product (1.23): `values` its facts as text, `versions` per app from its registry."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        hm = product in catalogue.NAMES     # an HM app (HMC#311): no versions, its newest tag
        found = {c["product"]: c for c in (catalogue.hm_rows(con, row["actor"], product) if hm else catalogue.entry_rows(con))
                 if c["deploy"] or hm}.get(product)
        if not found:
            return _not_found()
        values = {"state": "installed" if found["installed"] else found["why"] or "available",
                  "summary": found["summary"], "apps": ", ".join(found["apps"]),
                  "cannot": "; ".join(found["cannot"])}
    finally:
        con.close()
    return {"values": values, "installed": found["installed"], "why": found["why"], "tier": found["tier"],
            "versions": [] if hm else catalogue.versions(product, row["actor"])}


@app.post("/_hmc/api/ops/catalogue/{product}/refuse")
async def api_ops_catalogue_refuse(product: str, request: Request):
    """Refuse a person's instance request (HMC#670). Body {"request": "<id>"}."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    rid = body.get("request") if isinstance(body, dict) else None
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.install")
        if early:
            return early
        r = instreq.get(con, rid)
        if not r or r["product"] != product or not instreq.decide(con, r["id"], row["actor"], "refused"):
            return JSONResponse({"error": "no open request of that id for this app"}, status_code=409)
        return {"request": str(r["id"]), "state": "refused"}
    finally:
        con.close()


@app.post("/_hmc/api/ops/catalogue/{product}/forget")
async def api_ops_catalogue_forget(product: str, request: Request):
    """An app the restored HMC knows is not wanted here (away.drop). Body {"name": "<app>"}."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    name = body.get("name") if isinstance(body, dict) else None
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.install")
        if early:
            return early
        if name not in {r["app"] for r in away.rows(con, product)}:
            return JSONResponse({"error": "no app of that name waits for this product"}, status_code=409)
        away.drop(con, row["actor"], name)
        return {"app": name, "state": "forgotten"}
    finally:
        con.close()


@app.post("/_hmc/api/ops/catalogue/{product}/install")
async def api_ops_catalogue_install(product: str, request: Request):
    """202 when the install thread started; its result is the `catalogue-install` audit row
    and each app's deploy operation. Refused up front when the page would show no button.
    Part E (redeploy onto the data of a hand pod): an optional body `{"carry": {SECRET: value},
    "keys": {app: key}}` brings the instance's own secrets and an existing key along. API only:
    the values are the operator's, read from the hand pod, and never typed into a page.
    1.23: `"<app>": "<tag>"` per app chooses its version; an app not named runs the entry's pin."""
    try:
        body = await request.json() if (await request.body()).strip() else {}
    except ValueError:
        body = None
    names = {a["name"] for a in (catalogue.entries().get(product) or {"apps": []})["apps"]}
    if product in catalogue.NAMES and isinstance(body, dict) and not set(body) - {"name", "display", "request", "restore"} \
            and isinstance(body.get("restore", False), bool):
        return await asyncio.to_thread(_catalogue_install, product, request, {}, {}, body.get("restore", False), {},
                                       body.get("name"), body.get("display"), body.get("request"))
    if (not isinstance(body, dict) or set(body) - {"carry", "keys", "restore"} - names
            or not isinstance(body.get("restore", False), bool)):
        return JSONResponse({"error": "body: {\"carry\": {...}, \"keys\": {...}, \"restore\": true, "
                                      "\"<app>\": \"<tag>\"}, all optional"}, status_code=400)
    carry, given_keys = body.get("carry") or {}, body.get("keys") or {}
    tags = {k: v for k, v in body.items() if k in names}
    return await asyncio.to_thread(_catalogue_install, product, request, carry, given_keys,
                                   body.get("restore", False), tags)


def _hm_install(con, who: str, product: str, name, display, asked=None,
                restore: bool = False) -> tuple[str, str | None]:
    """An HM app's install (HMC#311), the product itself or a further instance of it (HMC#670):
    (the instance's name, None) when its thread started, else (name, why). `asked`: the id of
    the person's request it fulfils (instreq), approved here and given back when the start fails.
    `restore`: its data back from an opened copy first (offsite.restorable)."""
    if not (isinstance(name, (str, type(None))) and isinstance(display, (str, type(None)))):
        return "", "name and display are text"
    name = (name or "").strip().lower() or (product if product not in catalogue.taken(con) else "")
    if not name:
        return "", f"already in HMC: {product}; name the new instance"
    display = " ".join((display or "").split())[:40] or None
    bad = catalogue.instance_errors(con, product, name)
    if bad:
        return name, "; ".join(bad)
    if asked:
        r = instreq.get(con, asked)
        if not r or r["product"] != product or not instreq.decide(con, asked, who, "approved", name, display or ""):
            return name, "that request is no longer open"
    error = _apply_apps(who, [(product, {}, name, display, *([True] if restore else []))])
    if error and asked:
        instreq.reopen(con, asked)
    return name, error


def _catalogue_install(product: str, request: Request, carry: dict, given_keys: dict, restore: bool = False,
                       tags: dict | None = None, name=None, display=None, asked=None):
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.install")
        if early:
            return early
        if product in catalogue.NAMES:      # an HM app (HMC#311): the first setup's install
            if carry or given_keys or tags:
                return JSONResponse({"error": "an HM app takes only name, display and restore"}, status_code=400)
            app_, error = _hm_install(con, row["actor"], product, name, display, asked, restore)
            if error:
                return JSONResponse({"error": error}, status_code=409)
            return JSONResponse({"product": product, "apps": [app_]}, status_code=202)
        found = {c["product"]: c for c in catalogue.entry_rows(con) if c["deploy"]}.get(product)
    finally:
        con.close()
    if not found:
        return _not_found()
    if found["why"]:
        return JSONResponse({"error": found["why"]}, status_code=409)
    doc = catalogue.entries()[product]
    bad = catalogue.carry_errors(doc, carry, given_keys) + catalogue.tag_errors(doc, tags or {})
    if bad:
        return JSONResponse({"error": "; ".join(bad)}, status_code=400)
    if not catalogue.install_product(product, row["actor"], carry, given_keys, restore, tags):
        return JSONResponse({"error": "an install is already running"}, status_code=409)
    return JSONResponse({"product": product, "apps": found["apps"]}, status_code=202)


@app.get("/_hmc/api/ops/edge/hosts")
def api_ops_edge_hosts(request: Request):
    """HMC#63: every name HMC serves with dns_ok, ingress_ok and router_ok, read live from
    Cloudflare and Traefik. A token's route like the rest of ops: hostnames and tunnel ids are
    the household's topology, so not even the LAN reads it without one."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        try:
            return edge.hosts(con)
        except edge.Step as e:
            return JSONResponse({"error": str(e)}, status_code=503)
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps/{app_}/services")
def api_ops_app_services(app_: str, request: Request):
    """HMC#62: the Backup and Monitoring folds as data, each with its mode."""
    con = _con()
    try:
        _, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        row = registry.get(con, app_) if registry.APP_NAME.match(app_) else None
        if not row or row["state"] == "adapter":
            return _not_found()
        return services.report(con, row)
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps")
def api_ops_apps(request: Request):
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        try:
            return {"apps": ops.overview(con, row["actor"])}
        except agent.Unreachable as e:
            return JSONResponse({"error": str(e)}, status_code=502)
    finally:
        con.close()


@app.get("/_hmc/api/ops/host")
def api_ops_host(request: Request):
    """The host's uptime, load, memory, root disk and scheduled action (step 3 Part A)."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "host.read")
        if early:
            return early
        try:
            return host.shown(agent.call(row["actor"], "host.state"))
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=502)
    finally:
        con.close()


@app.get("/_hmc/api/ops/host/updates")
def api_ops_host_updates(request: Request):
    """Pending OS package updates through the agent: ChatOps' /updates (step 3 Part C)."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "host.read")
        if early:
            return early
        try:
            return agent.call(row["actor"], "host.updates")
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=502)
    finally:
        con.close()


@app.get("/_hmc/api/ops/space")
def api_ops_space(request: Request):
    """The last measured space report, never a new measurement: ChatOps' /disk (step 3 Part C)."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "host.read")
        return early or _space_values(con)
    finally:
        con.close()


@app.post("/_hmc/api/ops/host/{action}")
def api_ops_host_action(request: Request, action: str):
    """reboot, shutdown, restart_hmc, or cancel. The tier-2 confirm stays with the caller
    (docs/architecture.md): the agent's delay is what lets the answer arrive first."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "host.power")
        if early:
            return early
        if action not in (*host.ACTIONS, "cancel"):
            return JSONResponse({"error": f"action must be one of {', '.join(host.ACTIONS)}, cancel"},
                                status_code=404)
        try:
            out = (agent.call(row["actor"], "host.cancel") if action == "cancel"
                   else agent.call(row["actor"], "host.schedule", action=action))
        except agent.Unreachable as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        return out
    finally:
        con.close()


@app.get("/_hmc/api/ops/agents")
def api_ops_agents(request: Request):
    """Agent sessions on the host (docs/operations.md): {available, providers, sessions,
    errors}. available false is a host with no backend, not an error."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "agents")
        if early:
            return early
        try:
            return agent.call(row["actor"], "agents.list")
        except agent.Unreachable as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=502)
    finally:
        con.close()


@app.post("/_hmc/api/ops/agents/{provider}/{op}")
async def api_ops_agents_act(request: Request, provider: str, op: str):
    """start (body `{"name"}`, optional) or stop (body `{"name"}`, a name or `all`) one
    provider's session. {text, sessions}. The chat's own gates stay with the caller; this is
    the token scope and the audit line. In a thread: a Codex start takes up to 90 s."""
    if op not in ("start", "stop"):
        return _not_found()
    try:
        body = await request.json() if await request.body() else {}
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    name = body.get("name") if isinstance(body, dict) else None
    return await asyncio.to_thread(_agents_act, request, provider, op, name)


def _agents_act(request: Request, provider: str, op: str, name):
    con = _con()
    try:
        row, early = _ops_api(request, con, "agents")
        if early:
            return early
        try:
            return agent.call(row["actor"], "agents.act", op=op, provider=provider, name=name)
        except agent.Unreachable as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=409)
    finally:
        con.close()


@app.get("/_hmc/api/ops/updates")
def api_ops_updates(request: Request):
    """The updates module's decisions for `hmctl /updates` (docs/architecture.md): what
    hmrelwatch's plan.json held, from HMC's last look. 409 with the module off."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        if "updates" not in modules.on(con):
            return JSONResponse({"error": "the updates module is off"}, status_code=409)
        return {"looked": int(attention.UPDATES["at"]) or None, "apps": _updates_rows(con)}
    finally:
        con.close()


@app.get("/_hmc/api/ops/proven")
def api_ops_proven(request: Request):
    """What `tools/catalogue-bump` raises the catalogue's pins to: per installed catalogue app, the
    versions this host took long enough ago and kept (updates.proven), and whether it is up now."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        out, now = {}, time.time()
        for doc in catalogue.entries().values():
            for a in doc["apps"]:
                m = ops.settings(con, a["name"])["manifest"]
                if not m:
                    continue
                try:
                    up = ops.is_running(agent.read(row["actor"], "status", a["name"]))
                except agent.Unreachable as e:
                    return JSONResponse({"error": str(e)}, status_code=502)
                except agent.Error:
                    up = False
                url = ops.health_url(con, a["name"], m) if up else None
                history = con.execute("SELECT * FROM ops WHERE app=? ORDER BY id", (a["name"],)).fetchall()
                out[a["name"]] = {"image": m.get("image"), "healthy": up and (url is None or ops._status(url) == 200),
                                  "proven": updates.proven(history, now)}
        return {"days": updates.PROVEN_DAYS, "apps": out}
    finally:
        con.close()


def _unsaved(fn, on: bool):
    """ops.update or ops.refresh with the operator's "update without a snapshot" (ops.snapshot),
    keeping the function's name, which the op runner and its tests read."""
    return functools.update_wrapper(functools.partial(fn, unsaved=True), fn) if on else fn


async def _api_act(request: Request, app_: str, scope: str, kind: str):
    """update, rollback, restart and the move trio share this: auth, validate, claim + row, thread, 202."""
    tag, choices, body, unsaved = None, {}, None, False
    if kind in ("update", "refresh", "stop", "restart", "start"):
        try:
            body = await request.json() if await request.body() else None
        except ValueError:
            body = None
    if kind in ("update", "refresh"):
        tag = body.get("tag") if isinstance(body, dict) else None
        if not isinstance(tag, str) or not ops.TAG.match(tag):
            tag = None
        c = body.get("choices") if isinstance(body, dict) else None
        if isinstance(c, dict):
            choices = {k: v for k, v in c.items() if isinstance(k, str) and v in ("mine", "shipped")}
        unsaved = isinstance(body, dict) and body.get("unsaved") is True
    con = _con()
    try:
        row, early = _ops_api(request, con, scope)
        if early:
            return early
        who = row["actor"]
        if kind in ("update", "refresh") and tag is None:
            return JSONResponse({"error": "body must be {\"tag\": \"<image tag>\"}"}, status_code=400)
        # HMC#391: the menu's Stop and Restart carry `confirm` (hm-menu: HMC refuses a body
        # without it). A person's Bearer is the menu's; a scoped token (HMChatOps) confirms in
        # its own chat, and its /stop and /restart stay as they were.
        if kind in ("stop", "restart") and not who.startswith("token:") \
                and (not isinstance(body, dict) or body.get("confirm") != kind):
            return JSONResponse({"error": f"confirm: type {kind}"}, status_code=400)
        if kind in ("start", "stop", "restart") and app_ == "hmc":
            return _not_found()
        early = _api_target(con, who, app_)
        if early:
            return early
        if kind == "start":
            try:
                unit = agent.call(who, "status", app_).get("unit")
            except agent.Error as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            if unit in ("active", "activating", "reloading"):
                return JSONResponse({"error": f"{app_} is already running; Restart restarts it"},
                                    status_code=400)
        if kind in ("update", "refresh", "move") and not ops.settings(con, app_)["manifest"]:
            return _not_found()
        fn, args = {"update": (_unsaved(ops.update, unsaved), (app_, tag, who, _issue)),
                    "refresh": (_unsaved(ops.refresh, unsaved), (app_, tag, who, _issue, signer().jwks(), choices)),
                    "rollback": (ops.rollback, (app_, who)),
                    "restart": (ops.restart, (app_, who)),
                    "start": (ops.restart, (app_, who)),
                    "stop": (ops.stop, (app_, who)),
                    "check": (ops.check, (app_, who)),
                    "move": (ops.move, (app_, who, _issue)),
                    "unmove": (ops.unmove, (app_, who)),
                    "finalize": (ops.finalize, (app_, who))}[kind]
        try:
            op = ops.begin(app_, kind, who)
        except ops.Busy as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        ops.run_in_thread(app_, fn, *args, op=op)
        return JSONResponse({"op": op}, status_code=202)
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/update")
async def api_ops_update(app_: str, request: Request):
    return await _api_act(request, app_, "apps.update", "update")


@app.post("/_hmc/api/ops/apps/{app_}/refresh")
async def api_ops_refresh(app_: str, request: Request):
    """Image and latest manifest. Body {"tag", "choices"?: {key: "mine"|"shipped"}}; a stopped
    one lists its keys in GET .../manifest under `pending`."""
    return await _api_act(request, app_, "apps.update", "refresh")


@app.post("/_hmc/api/ops/apps/{app_}/reinstall")
async def api_ops_reinstall(app_: str, request: Request):
    """Fresh with the data back (docs/architecture.md). Body {"tag", "confirm": "<app>", "keep_data":
    true}. Only with the data back: an emptying Fresh stays on the page behind the typed name, so a
    token (ChatOps holds one) cannot start an app on an empty database."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    tag = body.get("tag")
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.update")
        if early:
            return early
        who = row["actor"]
        if not isinstance(tag, str) or not ops.TAG.match(tag):
            return JSONResponse({"error": "body must be {\"tag\", \"confirm\", \"keep_data\": true}"},
                                status_code=400)
        if body.get("keep_data") is not True:
            return JSONResponse({"error": "keep_data must be true: a Fresh that empties the data is "
                                          "the page's, not a token's"}, status_code=400)
        if body.get("confirm") != app_:
            return JSONResponse({"error": "confirm must repeat the app's name"}, status_code=400)
        early = _api_target(con, who, app_)
        # gone from the host but still held here (an uninstall whose wait ran out): the retry
        # finishes HMC's half, see ops.uninstall
        if early and not (early.status_code == 404
                          and con.execute("SELECT 1 FROM app_ops WHERE app=?", (app_,)).fetchone()):
            return early
        if not ops.settings(con, app_)["manifest"]:
            return _not_found()
        try:
            op = ops.begin(app_, "reinstall", who)
        except ops.Busy as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        db.audit(con, who, "ops.reinstall", app_, f"tag={tag} keep_data=1", op=str(op))
        ops.run_in_thread(app_, functools.partial(ops.reinstall, keep_data=True), app_, tag, who,
                          _issue, signer().jwks(), op=op)
        return JSONResponse({"op": op}, status_code=202)
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/uninstall")
async def api_ops_uninstall(app_: str, request: Request):
    """Uninstall (S7a Part F). Body {"confirm": "<app>", "data": "keep"|"aside"}; scope
    apps.remove. The data is never deleted: kept in place or moved aside."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    data = body.get("data", "keep")
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.remove")
        if early:
            return early
        who = row["actor"]
        if data not in ops.DATA_CHOICES:
            return JSONResponse({"error": "data must be keep or aside"}, status_code=400)
        if body.get("confirm") != app_:
            return JSONResponse({"error": "confirm must repeat the app's name"}, status_code=400)
        early = _api_target(con, who, app_)
        # gone from the host but still held here (an uninstall whose wait ran out): the retry
        # finishes HMC's half, see ops.uninstall
        if early and not (early.status_code == 404
                          and con.execute("SELECT 1 FROM app_ops WHERE app=?", (app_,)).fetchone()):
            return early
        try:
            op = ops.begin(app_, "uninstall", who)
        except ops.Busy as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        db.audit(con, who, "ops.uninstall.start", app_, f"data={data}", op=str(op))
        ops.run_in_thread(app_, functools.partial(ops.uninstall, data=data, issue=_issue), app_, who, op=op)
        return JSONResponse({"op": op}, status_code=202)
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps/{app_}/manifest")
def api_ops_manifest(app_: str, request: Request):
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        if not registry.APP_NAME.match(app_):
            return _not_found()
        s = ops.settings(con, app_)
        if not s["manifest"]:
            return _not_found()
        return {"effective": s["manifest"], "baseline": s["baseline"], "baseline_from": s["baseline_from"],
                "overrides": s["overrides"], "pending": s["pending"]}
    finally:
        con.close()


@app.put("/_hmc/api/ops/apps/{app_}/manifest")
async def api_ops_manifest_put(app_: str, request: Request):
    """{"overrides": <merge patch over the baseline>} or {"yaml": "<the YAML view>"}, and/or
    {"repository": "host/path"}: the Deployment fold's repository field, the tag kept (operator,
    2026-10-09: moving hmtrip to its the forge image needed the UI). Saved, not redeployed; the reply
    is what GET answers."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.update")
        if early:
            return early
        who = row["actor"]
        if not registry.APP_NAME.match(app_):
            return _not_found()
        s = ops.settings(con, app_)
        if not s["manifest"]:
            return _not_found()
        image = None
        if isinstance(body, dict) and "repository" in body:
            repo = body["repository"]
            if not isinstance(repo, str) or not REPO.match(repo.strip()):
                return JSONResponse({"error": "repository is host/path, no tag"}, status_code=400)
            m = s["manifest"]
            cur_repo = ops.repo_of(m["image"])
            tag = m["image"][len(cur_repo) + 1:]
            if repo.strip() != cur_repo and tag:
                image = f"{repo.strip()}:{tag}"
        if isinstance(body, dict) and isinstance(body.get("overrides"), dict):
            if s["baseline"] is None:
                return JSONResponse({"error": "no shipped baseline: send {\"yaml\"}"}, status_code=409)
            wanted = overrides.compose(s["baseline"], body["overrides"], s["manifest"])
        elif isinstance(body, dict) and isinstance(body.get("yaml"), str):
            try:
                wanted = yaml.safe_load(body["yaml"])
            except yaml.YAMLError as e:
                return JSONResponse({"error": f"not YAML: {str(e).splitlines()[0][:200]}"}, status_code=400)
        elif isinstance(body, dict) and "repository" in body:
            wanted = overrides.strip(s["manifest"])
        else:
            return JSONResponse({"error": "body must be {\"overrides\": {...}}, {\"yaml\": \"...\"} "
                                          "or {\"repository\": \"host/path\"}"}, status_code=400)
        try:
            ops.save_manifest(con, app_, wanted, who, image=image)
        except ops.SettingsError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        db.audit(con, who, "ops.deployment", app_, "api")
        s = ops.settings(con, app_)
        return {"effective": s["manifest"], "baseline": s["baseline"], "baseline_from": s["baseline_from"],
                "overrides": s["overrides"], "pending": s["pending"]}
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/rollback")
async def api_ops_rollback(app_: str, request: Request):
    return await _api_act(request, app_, "apps.update", "rollback")


@app.post("/_hmc/api/ops/apps/{app_}/move")
async def api_ops_move(app_: str, request: Request):
    return await _api_act(request, app_, "apps.update", "move")


@app.post("/_hmc/api/ops/apps/{app_}/unmove")
async def api_ops_unmove(app_: str, request: Request):
    return await _api_act(request, app_, "apps.update", "unmove")


@app.post("/_hmc/api/ops/apps/{app_}/finalize")
async def api_ops_finalize(app_: str, request: Request):
    return await _api_act(request, app_, "apps.update", "finalize")


@app.post("/_hmc/api/ops/apps/{app_}/restart")
async def api_ops_restart(app_: str, request: Request):
    return await _api_act(request, app_, "apps.restart", "restart")


@app.post("/_hmc/api/ops/apps/{app_}/start")
async def api_ops_start(app_: str, request: Request):
    """HMC#391: start a stopped app (the agent's restart starts a stopped unit); 400 while it
    runs. Its own op row, kind start. The scope is restart's, as for stop."""
    return await _api_act(request, app_, "apps.restart", "start")


@app.post("/_hmc/api/ops/apps/{app_}/stop")
async def api_ops_stop(app_: str, request: Request):
    """ChatOps' /stop (docs/architecture.md). The scope is restart's: a restart starts
    the app again, so whoever may restart it may also take it down for now."""
    return await _api_act(request, app_, "apps.restart", "stop")


@app.post("/_hmc/api/ops/apps/{app_}/check")
async def api_ops_check(app_: str, request: Request):
    return await _api_act(request, app_, "apps.restart", "check")


# --- readings by an agent (contract 2.32 §11 `readings`) ------------------------------------------
# An agent reads an app's waiting documents in place of a metered model call. Its own scope: the
# content is the household's, which no operations token may see. HMC passes the calls to the app as
# the governor and keeps nothing; the audit names the document, never what was read.
READING_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
READING_MAX = 2 * 1024 * 1024
HAND_S = 600   # s an upload address lives; it takes one file
_hands: dict[str, dict] = {}   # address -> the file it takes; memory only, a restart voids them
_hands_lock = threading.Lock()


def _reading(request: Request, app_: str, method: str, path: str, body: bytes | None = None, note: str = ""):
    con = _con()
    try:
        who, early = _ops_api(request, con, "readings")
        if early:
            return early
        row, rel = _readings_of(con, app_)
        if not row:
            return JSONResponse({"error": "this app offers no documents to read"}, status_code=404)
        st, ans = appmenu.call(method, row, rel + path, _issue(registry.GOVERNOR), who["actor"], body,
                               "application/json" if body is not None else None, timeout=50)
        if note:
            db.audit(con, who["actor"], "app.reading", app_, f"{note} -> {st or 502}")
        if not st:
            return JSONResponse({"error": f"{app_} did not answer"}, status_code=502)
        return Response(status_code=204) if st == 204 else JSONResponse(ans, status_code=st)
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps/{app_}/readings")
def api_ops_readings(app_: str, request: Request):
    return _reading(request, app_, "GET", "")


@app.get("/_hmc/api/ops/apps/{app_}/readings/instructions")
def api_ops_readings_how(app_: str, request: Request):
    return _reading(request, app_, "GET", "/instructions")


def _readings_of(con, app_: str):
    """(the app's row, its `readings` path), or (None, None)."""
    row = registry.get(con, app_) if registry.APP_NAME.match(app_) else None
    rel = routing.contract(row).get("readings") if row and row["state"] == "enrolled" else None
    return (row, rel.rstrip("/")) if isinstance(rel, str) and rel else (None, None)


# An MCP client cannot send a file: a tool's arguments pass through the model. So the tool answers an
# address for one file, and the agent's shell sends the bytes there without holding a token.
@app.post("/_hmc/api/ops/apps/{app_}/readings/hand")
async def api_ops_hand(app_: str, request: Request):
    raw = await request.body()
    if len(raw) > READING_MAX:
        return JSONResponse({"error": f"over {READING_MAX} bytes"}, status_code=413)
    return await run_in_threadpool(_hand_address, app_, request, raw)


def _hand_address(app_: str, request: Request, raw: bytes):
    con = _con()
    try:
        who, early = _ops_api(request, con, "readings")
        if early:
            return early
        row, _rel = _readings_of(con, app_)
        if not row:
            return JSONResponse({"error": "this app offers no documents to read"}, status_code=404)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not name.strip():
            return JSONResponse({"error": "name is the file's name"}, status_code=400)
        maker = con.execute("SELECT created_by FROM api_tokens WHERE name=?", (who["name"],)).fetchone()
        handle = body.get("person") or (maker["created_by"] if maker and who["actor"] != who["name"] else who["name"])
        person = accounts.active(con, handle) if isinstance(handle, str) else None
        if not person or not routing.reachable(con, row, person["handle"]):
            return JSONResponse({"error": "person is the handle of somebody who uses this app"}, status_code=400)
        now, ticket = time.time(), secrets.token_urlsafe(32)
        with _hands_lock:
            for k in [k for k, v in _hands.items() if v["until"] <= now]:
                del _hands[k]
            _hands[ticket] = {"app": app_, "name": name.strip()[:200], "person": person["handle"],
                              "actor": who["actor"], "until": now + HAND_S}
        url = f"{config.ORIGIN}/_hmc/api/ops/readings/hand/{ticket}"
        return {"url": url, "until": int(now + HAND_S), "how": f"curl -sS -T <file> {url}"}
    finally:
        con.close()


@app.put("/_hmc/api/ops/readings/hand/{ticket}")
async def api_ops_hand_file(ticket: str, request: Request):
    with _hands_lock:
        hand = _hands.pop(ticket, None)
    if not hand or hand["until"] <= time.time():
        return JSONResponse({"error": "this address is used or too old: ask for a new one"}, status_code=404)
    limit, parts, size = routing.max_bytes(), [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return JSONResponse({"error": f"over {limit} bytes"}, status_code=413)
        parts.append(chunk)
    if not size:
        return JSONResponse({"error": "no file: send its bytes as the body"}, status_code=400)
    return await run_in_threadpool(_hand_over, hand, b"".join(parts), request.headers.get("content-type"))


def _hand_over(hand: dict, data: bytes, mime: str | None):
    con = _con()
    try:
        row, rel = _readings_of(con, hand["app"])
        if not row:
            return JSONResponse({"error": "this app offers no documents to read"}, status_code=404)
        st, ans = appmenu.call("POST", row, rel + "/hand", _issue(registry.GOVERNOR), hand["actor"], data,
                               mime or "application/octet-stream", timeout=50,
                               query=urlencode({"name": hand["name"], "person": hand["person"]}))
        did = ans.get("id") if isinstance(ans, dict) else None
        db.audit(con, hand["actor"], "app.reading", hand["app"],
                 f"hand in {did or '-'} for {hand['person']} -> {st or 502}")
        if not st:
            return JSONResponse({"error": f"{hand['app']} did not answer"}, status_code=502)
        return JSONResponse(ans, status_code=st)
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/readings/{item}/{what}")
async def api_ops_reading(app_: str, item: str, what: str, request: Request):
    if what not in ("take", "submit", "release") or not READING_ID.match(item):
        return _not_found()
    body = await request.body()
    if len(body) > READING_MAX:
        return JSONResponse({"error": f"over {READING_MAX} bytes"}, status_code=413)
    return await run_in_threadpool(_reading, request, app_, "POST", f"/{item}/{what}", body or b"{}", f"{what} {item}")


@app.get("/_hmc/api/ops/apps/{app_}/operations")
def api_ops_history(app_: str, request: Request):
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        if not registry.APP_NAME.match(app_):
            return _not_found()
        return {"operations": [ops.summary(r) for r in ops.history(con, app_, 10)]}
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps/{app_}/operations/{op}")
def api_ops_one(app_: str, op: str, request: Request):
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        r = con.execute("SELECT * FROM ops WHERE id=? AND app=?", (int(op), app_)).fetchone() \
            if op.isdigit() else None
        return ops.summary(r) if r else _not_found()
    finally:
        con.close()


# --- One app's operations routes the menu names (contract 1.21 §4 Menu, HMC#301) ----------
# Secrets, deployment settings and logs take an admin's own Bearer, never an API token: they
# change how an app runs or show what it logs, and a token (ChatOps holds one) is for updates.

def _ops_person(request: Request, con, app_: str):
    """(handle, None) for an admin person and an app HMC deployed, else (None, the reply).
    No agent call: the manifest in app_ops is what says HMC runs it."""
    row, early = _ops_api(request, con, "apps.read")
    if early:
        return None, early
    if row["actor"].startswith("token:") or not registry.APP_NAME.match(app_) or app_ == "hmc" \
            or not ops.settings(con, app_)["manifest"]:
        return None, _not_found()
    return row["actor"], None


def _hmc_person(request: Request, con):
    """(handle, None) for an admin person, the caller of HMC's own entry (HMC#472)."""
    row, early = _ops_api(request, con, "apps.read")
    if early:
        return None, early
    if row["actor"].startswith("token:"):
        return None, _not_found()
    return row["actor"], None


def hmc_limits_apply(con, who: str, memory: str, cpu: str):
    """(agent state, None), or (None | "agent", the refusal). HMC's own limits (HMC#472), the
    rule limits_apply has for every app: memory is the solution size's (app/sizing-grades.txt), the
    same value or none is taken, the CPU is typed. The agent writes hmc.yaml and restarts HMC
    in the self-update unit; this request ends with HMC's restart, so nothing waits here."""
    why = appcontrol.limits_error(memory, cpu)
    if why:
        return None, why
    if ops.running():
        return None, f"HMC's limits not changed: {_running_ops()}"
    before = sizing.override("hmc", con)
    if memory != sizing.shown("hmc", None, con).get("memory", ""):
        _memory_saved(con, who, "hmc", memory)
    try:
        mem = sizing.memory("hmc", con)
    except sizing.Unsized as e:
        return None, str(e)
    try:
        st = agent.call(who, "hmc_limits", limits={"memory": mem, "cpu": cpu}, by=who)
    except agent.Unreachable as e:
        sizing.set_memory(con, "hmc", before or "", who)   # nothing applied: the override as it was
        return "agent", str(e)
    except agent.Error as e:
        sizing.set_memory(con, "hmc", before or "", who)
        return None, str(e)
    db.audit(con, who, "ops.limits", "hmc", f"{st.get('from')} -> {st.get('to')}"[:300])
    return st, None


def _hmc_facts(who: str) -> dict:
    """GET system/hmc: HMC's own entry as facts (HMC#472), one read for its Status and
    Deployment settings and the why of each leaf that cannot apply to HMC."""
    try:
        hs = agent.call(who, "hmc_status")
    except agent.Error as e:
        hs = {"error": str(e)}
    lim = hs.get("limits")
    last = hs.get("update") or {}
    kind = "limits" if last.get("kind") == "limits" else "update"
    v = {"version": config.VERSION, "image": hs.get("image") or hs.get("error") or "",
         "repository": hs.get("repo") or "",
         "limits": ", ".join(f"{k} {lim[k]}" for k in ("memory", "cpu") if lim.get(k)) if lim
                   else hs.get("limits_error") or hs.get("error") or "",
         "agent": hs.get("agent_version") or "unknown",
         "last_op": (f"{kind} {last.get('state', '').replace('_', ' ')}: {last.get('from')} -> {last.get('to')}"
                     if last.get("state") else "none"),
         "health": "/_hmc/version and /_hmc/healthz within 90 s, else the previous hmc.yaml comes back",
         "why_deployment": "Limits are under Status. The version follows Update; the environment holds HMC's "
                           "secrets key and is hmc-install's, never shown here."}
    v.update({f"why_{k}": t for k, t in menu.HMC_WHY.items()})
    return {"values": v}


@app.get("/_hmc/api/system/hmc")
def api_system_hmc(request: Request):
    con = _con()
    try:
        who, early = _hmc_person(request, con)
        return early or _hmc_facts(who)
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps/{app_}")
def api_ops_app(app_: str, request: Request):
    """OpsApp for this app only, from the cached read; `values` is the same as text, the
    Status node's facts."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        if not registry.APP_NAME.match(app_):
            return _not_found()
        try:
            one = ops.app_row(con, row["actor"], app_, cached=True)
        except agent.Unreachable as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        if not one:
            return _not_found()
        last = one["last_op"]
        reg = registry.get(con, app_)
        try:
            version = str(json.loads(reg["contract"] or "{}").get("version") or "") if reg else ""
        except (ValueError, AttributeError):
            version = ""
        lim = sizing.shown(app_, (ops.settings(con, app_)["manifest"] or {}).get("limits"), con)
        return {**one, "values": {"tag": one["tag"] or "", "state": one["state"], "image": one["image"] or "",
                                  "last_op": f"{last['kind']} {last['state']}" if last else "",
                                  "version": version,
                                  "limits": ", ".join(f"{k} {lim[k]}" for k in ("memory", "cpu") if lim.get(k))
                                  or "none"}}
    finally:
        con.close()


def _secret_op(app_: str, who: str, name: str, value: str, action: str):
    try:
        op = ops.begin(app_, "secret", who)
    except ops.Busy as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    ops.run_in_thread(app_, functools.partial(ops.secret_set, action=action), app_, name, value, who, op=op)
    return JSONResponse({"op": op}, status_code=202)


def _secret_value(v) -> str | None:
    return v if isinstance(v, str) and v and len(v) <= 65536 and "\x00" not in v else None


@app.get("/_hmc/api/ops/apps/{app_}/secrets")
def api_ops_secrets(app_: str, request: Request):
    """Names and when podman last wrote them, never a value (HMC#72)."""
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        try:
            st = agent.read(who, "secret.status", app_)
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        when = (st.get("secret_at") or "")[:19].replace("T", " ") or "never"
        return {"items": [{"id": n, "title": n, "facts": {"updated": when}} for n in st.get("names", [])],
                "reveal": settings.get("secrets.reveal", con) == "on"}
    finally:
        con.close()


def _keys_entry(app_: str):
    found = catalogue.entry_of(app_)
    return found[1] if found and (found[1].get("admin") or found[1].get("key")) else None


@app.get("/_hmc/api/ops/apps/{app_}/keys")
def api_ops_keys(app_: str, request: Request):
    """A catalogue app's admin secret and key (contract 1.24): held or not, never a value."""
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        a = _keys_entry(app_)
        if not a:
            return _not_found()
        st = keys.state(con, app_)

        def said(what):
            r = st.get(what)
            if not r:
                return "none yet"
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"]))
            return f'{"held" if r["held"] else "not held"}, {when}' + (f': {r["detail"]}' if r["detail"] else "")
        return {"values": {"admin": said("admin") if a.get("admin") else "none declared",
                           "key": said("key") if a.get("key") else "none declared"}}
    finally:
        con.close()


def _key_op(app_: str, spec: dict, admin_user, who: str, op: int) -> None:
    line = keys.run_step(app_, spec, admin_user, who)
    ops._set(op, "ok" if line.startswith("key created") else "failed", line)


@app.post("/_hmc/api/ops/apps/{app_}/key")
def api_ops_key(app_: str, request: Request):
    """The entry's key step again, with the admin secret HMC holds (contract 1.24, the web's
    Create key): 202 {op}."""
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        a = _keys_entry(app_)
        if not a:
            return _not_found()
        if not a.get("key"):
            return JSONResponse({"error": "This app has no key step."}, status_code=400)
        try:
            op = ops.begin(app_, "key", who)
        except ops.Busy as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        ops.run_in_thread(app_, _key_op, app_, a["key"], (a.get("admin") or {}).get("user"), who, op=op)
        return JSONResponse({"op": op}, status_code=202)
    finally:
        con.close()


# A catalogue app's Settings, the setup script's form (HMC#301, contract 1.36): the same asks the
# web Settings fold posts (ops_setup), as JSON. `name` is a field the script declared; a request
# that names another is 404, so the route never passes an op the script did not offer.

def _setup_person(request: Request, con, app_: str):
    who, early = _ops_person(request, con, app_)
    if early:
        return None, early
    return (who, None) if setup.entry(app_) else (None, _not_found())


def _setup_field(who: str, app_: str, name: str, *kinds: str):
    """(fields, the field, None) or (None, None, the reply): 502 when the script cannot be
    asked, 404 for a name that is not one of `kinds`."""
    try:
        fields = setup.read(who, app_)
    except setup.Failed as e:
        return None, None, JSONResponse({"error": str(e)}, status_code=502)
    field = next((f for f in fields if f["name"] == name and f["kind"] in kinds), None)
    return fields, field, None if field else _not_found()


def _setup_change(con, who: str, app_: str, op: str, req: dict):
    try:
        msg = setup.change(who, app_, req)
    except setup.Failed as e:
        return _bad(str(e))
    db.audit(con, who, "app.setup", app_, op)
    return {"ok": True, "message": msg}


@app.get("/_hmc/api/ops/apps/{app_}/setup/{name}")
def api_ops_setup_list(app_: str, name: str, request: Request):
    """A `list` field's items, the resource node's rows."""
    con = _con()
    try:
        who, early = _setup_person(request, con, app_)
        if early:
            return early
        _, field, early = _setup_field(who, app_, name, "list")
        if early:
            return early
        return {"items": [{"id": i["id"], "title": i["label"], "facts": {}} for i in field["items"]]}
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/setup")
async def api_ops_setup_save(app_: str, request: Request):
    """Save: every field the script declares, checked against what it offers before anything is
    sent (400 and nothing written otherwise), then the script's own save, which may restart."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _setup_person(request, con, app_)
        if early:
            return early
        if not body:
            return _bad("expected {\"<field>\": value}")
        try:
            fields = setup.read(who, app_)
        except setup.Failed as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        try:
            values = setup.checked(fields, body)
        except ValueError as e:
            return _bad(str(e))
        return _setup_change(con, who, app_, "save", {"op": "save", "values": values})
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/setup/{name}")
async def api_ops_setup_action(app_: str, name: str, request: Request):
    """An `action` field: its op with the one value typed (pair a TV)."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _setup_person(request, con, app_)
        if early:
            return early
        _, field, early = _setup_field(who, app_, name, "action")
        if early:
            return early
        value = body.get("value")
        if not isinstance(value, str) or not value.strip():
            return _bad(f"value: {field['input']}")
        return _setup_change(con, who, app_, name, {"op": name, "value": value})
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/setup/{name}/{item}")
async def api_ops_setup_remove(app_: str, name: str, item: str, request: Request):
    """A `list` field's remove op on one of its items (the web's Remove button)."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _setup_person(request, con, app_)
        if early:
            return early
        _, field, early = _setup_field(who, app_, name, "list")
        if early:
            return early
        if not any(i["id"] == item for i in field["items"]):
            return _not_found()
        return _setup_change(con, who, app_, field["remove"], {"op": field["remove"], "id": item})
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/secrets")
async def api_ops_secret_create(app_: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        name, raw = body.get("name"), body.get("value")
        # Empty creates a generated value: a key is never invented by hand;
        # Reveal shows it. A typed but invalid value is still refused, and a replacement (PUT) must be typed.
        value = secrets.token_urlsafe(32) if raw is None or raw == "" else _secret_value(raw)
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", name) \
                or name in _secret_names(con, app_):
            return JSONResponse({"error": "name: a new uppercase environment variable"}, status_code=400)
        if value is None:
            return JSONResponse({"error": "value: at most 65536 characters, no NUL"}, status_code=400)
        return _secret_op(app_, who, name, value, "create")
    finally:
        con.close()


@app.put("/_hmc/api/ops/apps/{app_}/secrets/{name}")
async def api_ops_secret_put(app_: str, name: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        if name not in _secret_names(con, app_):
            return _not_found()
        value = _secret_value(body.get("value"))
        if value is None:
            return JSONResponse({"error": "value: type it"}, status_code=400)
        return _secret_op(app_, who, name, value, "set")
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/secrets/{name}/delete")
async def api_ops_secret_delete(app_: str, name: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        if name not in _secret_names(con, app_):
            return _not_found()
        if body.get("confirm") != "delete":
            return JSONResponse({"error": "confirm: type delete"}, status_code=400)
        return _secret_op(app_, who, name, "", "delete")
    finally:
        con.close()


@app.post("/_hmc/api/ops/apps/{app_}/secrets/{name}/reveal")
async def api_ops_secret_reveal(app_: str, name: str, request: Request):
    """Break the glass as the web form (ops_secret_reveal): off unless the install turned it
    on, the admin's passphrase and a reason, audited and sent to the Alarm chat. `value` is
    the menu's `once`: no-store, never in the audit."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        if settings.get("secrets.reveal", con) != "on" or name not in _secret_names(con, app_):
            return _not_found()
        reason = " ".join(str(body.get("reason") or "").split())
        if not 8 <= len(reason) <= 200:
            return JSONResponse({"error": "Give a reason (8 to 200 characters)."}, status_code=400)
        addr, phrase = _address(request), body.get("passphrase")
        if accounts.throttled(con, who, addr) or not isinstance(phrase, str) \
                or not accounts.authenticate(con, who, phrase, addr):
            db.audit(con, who, "secret.reveal", app_, f"{name}: passphrase refused",
                     result="denied", fields={"name": name, "reason": reason})
            return JSONResponse({"error": "Passphrase not accepted."}, status_code=400)
        try:
            out = agent.call(who, "secret.reveal", app_, name=name)
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        db.audit(con, who, "secret.reveal", app_, f"{name}: {reason}", fields={"name": name, "reason": reason})
        ops.alarm(f"HMC: {who} revealed {app_} {name}. Reason: {reason}. Rotate it afterwards.")
        return JSONResponse({"value": out["value"]}, headers={"Cache-Control": "no-store"})
    finally:
        con.close()


DEPLOYMENT_SCHEMA = {"schema": "hm-settings/1", "settings": [
    {"key": "repository", "type": "string", "layer": "instance", "label": "Image repository",
     "help": "host/path, no tag; the tag is chosen by Update or Redeploy"},
    {"key": "memory", "type": "string", "layer": "instance", "label": "Memory limit",
     "help": "The solution size's (System, Space; app/sizing-grades.txt); another value is refused."},
    {"key": "cpu", "type": "string", "layer": "instance", "label": "CPU limit",
     "help": "Like 1000m for one CPU. Empty: no limit."},
    {"key": "env", "type": "string", "layer": "instance", "label": "Environment",
     "help": "One NAME=value per line; HMC's sign-in settings are its own"},
    {"key": "health_path", "type": "string", "layer": "instance", "label": "Health path",
     "help": "Empty, or a path starting with /"},
    {"key": "deadline_s", "type": "int", "layer": "instance", "label": "Health deadline (s)",
     "help": "10 to 1800", "default": 120}]}


def _deployment_values(cfg: dict, app_: str, con) -> dict:
    """The deployment form's fields as the web fold shows them (pages.deployment_fold). Memory is
    the solution size's (HMC#258), not the stored manifest's, which keeps the shipped value."""
    m = cfg["manifest"] or {}
    limits = sizing.shown(app_, m.get("limits"), con)
    return {"repository": ops.repo_of(m.get("image") or ""), "memory": limits.get("memory", ""),
            "cpu": limits.get("cpu", ""),
            "env": "\n".join(f"{k}={v}" for k, v in sorted((m.get("env") or {}).items()) if not overrides.is_trust(k)),
            "health_path": cfg["health_path"], "deadline_s": cfg["deadline_s"]}


def _deployment_wanted(app_: str, con, m: dict, repo: str, memory: str, cpu: str,
                       env_text: str) -> tuple[dict, str | None]:
    """(the manifest to save, a new image or None) from the deployment form's fields, or
    ValueError naming what is wrong. One check for the web form and the menu's PUT. Memory is
    not in the manifest (HMC#258): the caller saves it with sizing.set_memory, the operator's
    winning over the solution size's, and the stored manifest keeps the shipped value."""
    why = appcontrol.limits_error(memory.strip(), "")
    if why:
        raise ValueError(why)
    wanted = overrides.strip(m)
    repo = repo.strip()
    if not REPO.match(repo):
        raise ValueError("The image repository is host/path, no tag.")
    cur_repo = ops.repo_of(m["image"])
    tag = m["image"][len(cur_repo) + 1:]
    image = f"{repo}:{tag}" if repo != cur_repo and tag else None
    limits = dict(wanted.get("limits") or {})
    for k, v in (("memory", (m.get("limits") or {}).get("memory", "")), ("cpu", cpu.strip())):
        if v and not QUANTITY.match(v):
            raise ValueError(f"The {k} limit is a number with an optional unit (m, Mi, Gi).")
        if v:
            limits[k] = v
        else:
            limits.pop(k, None)
    if limits:
        wanted["limits"] = limits
    else:
        wanted.pop("limits", None)
    env = {}
    for line in env_text.splitlines():
        if not line.strip():
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not ENV_NAME.match(name):
            raise ValueError("Environment is NAME=value lines.")
        if overrides.is_trust(name):
            raise ValueError(f"{name} is HMC's sign-in setting and cannot be set here.")
        env[name] = value
    wanted["env"] = env
    return wanted, image


def _health_ok(hp: str, dl) -> bool:
    return (hp == "" or hp.startswith("/") and len(hp) <= 200 and hp.isprintable() and " " not in hp) \
        and isinstance(dl, int) and not isinstance(dl, bool) and 10 <= dl <= 1800


@app.get("/_hmc/api/ops/apps/{app_}/deployment/schema")
def api_ops_deployment_schema(app_: str, request: Request):
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        return early or DEPLOYMENT_SCHEMA
    finally:
        con.close()


def _deployment_config(con, app_: str) -> dict:
    return {"values": {k: {"value": v, "owner": "hmc", "ref": None}
                       for k, v in _deployment_values(ops.settings(con, app_), app_, con).items()}}


@app.get("/_hmc/api/ops/apps/{app_}/deployment/config")
def api_ops_deployment_config(app_: str, request: Request):
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        return early or _deployment_config(con, app_)
    finally:
        con.close()


@app.put("/_hmc/api/ops/apps/{app_}/deployment/config")
async def api_ops_deployment_put(app_: str, request: Request):
    """§6 all or nothing: every key is checked before anything is written. Saving never
    redeploys; the next update with the same tag applies it, as on the web."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        cfg = ops.settings(con, app_)
        cur = _deployment_values(cfg, app_, con)
        if not body:
            return JSONResponse({"error": "expected {\"<key>\": {\"value\": v}}"}, status_code=400)
        new = dict(cur)
        for k, entry in body.items():
            if k not in cur or not isinstance(entry, dict) or "value" not in entry:
                return JSONResponse({"error": f"{k}: not a setting"}, status_code=400)
            if k != "deadline_s" and not isinstance(entry["value"], str):
                return JSONResponse({"error": f"{k}: a string"}, status_code=400)
            new[k] = entry["value"]
        if not _health_ok(new["health_path"], new["deadline_s"]):
            return JSONResponse({"error": "health_path is empty or starts with /; deadline_s is 10 to 1800"},
                                status_code=400)
        try:
            wanted, image = _deployment_wanted(app_, con, cfg["manifest"], new["repository"], new["memory"], new["cpu"], new["env"])
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if any(new[k] != cur[k] for k in ("repository", "memory", "cpu", "env")):
            try:
                after = ops.save_manifest(con, app_, wanted, who, image=image)
            except ops.SettingsError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            if new["memory"] != cur["memory"]:
                _memory_saved(con, who, app_, new["memory"])
            changed = [overrides.label(p) for p, _ in overrides.leaves(overrides.diff(cfg["manifest"] or {}, after))]
            db.audit(con, who, "ops.deployment", app_, ("changed " + ", ".join(changed))[:300] if changed else "no change")
        if (new["health_path"], new["deadline_s"]) != (cur["health_path"], cur["deadline_s"]):
            ops.save_settings(con, app_, health_path=new["health_path"], deadline_s=new["deadline_s"])
            db.audit(con, who, "ops.settings", app_, f"health_path={new['health_path']} deadline_s={new['deadline_s']}")
        return _deployment_config(con, app_)
    finally:
        con.close()


SERIES_STATE = {"ok": "current", "stale": "stale", "none": "no data"}   # appcontrol's word -> the contract's


def _metric_item(s: dict, data: dict) -> dict:
    """One series as a resource item (hm-menu `resource`, facts as text): the newest value and
    its time, low and high, the window and its ends, and the state in words."""
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t)) if t else ""
    return {"id": s["key"], "title": s["title"], "facts": {
        "value": appcontrol.state_text(s), "state": SERIES_STATE[s["state"]],
        "unit": s["unit"], "latest_at": stamp(s["at"]), "low": appcontrol.show(s["min"], s["unit"]) if s["points"] else "",
        "high": appcontrol.show(s["max"], s["unit"]) if s["points"] else "", "window": "2 hours",
        "from": stamp(data["start"]), "to": stamp(data["end"]), "samples": str(len(s["points"]))}}


@app.get("/_hmc/api/ops/apps/{app_}/metrics")
async def api_ops_metrics(app_: str, request: Request):
    """HMC#391: the last two hours as the Status group's `metrics` node, a `series` read
    (contract 1.45): `series` the points as numbers [[t, v]] at most one a minute, each with its
    title and state in the contract's words; `state`/`detail` when Prometheus cannot be read.
    `items` the same series as facts, for a client from before 1.45. Bounded as the web fold
    (appcontrol.DEADLINE), in a thread."""
    con = _con()
    try:
        who, early = _hmc_person(request, con) if app_ == "hmc" else _ops_person(request, con, app_)
        if early:
            return early
    finally:
        con.close()

    def read():
        c = _con()
        try:
            return appcontrol.series(c, app_)
        finally:
            c.close()
    data = await asyncio.to_thread(read)
    return {"items": [_metric_item(s, data) for s in data["series"]],
            "state": data["state"], "detail": data["detail"], "start": data["start"], "end": data["end"],
            "step": data["step"], "window": data["window"],
            "series": [{"id": s["key"], "title": {"en": s["title"]}, "unit": s["unit"],
                        "state": SERIES_STATE[s["state"]],
                        "points": [[t, v] for t, v in s["points"]]} for s in data["series"]]}


@app.get("/_hmc/api/ops/apps/{app_}/limits")
def api_ops_limits(app_: str, request: Request):
    con = _con()
    try:
        if app_ == "hmc":
            who, early = _hmc_person(request, con)
            if early:
                return early
            try:
                lim = agent.call(who, "hmc_status").get("limits") or {}
            except agent.Error as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            return {"values": {"memory": sizing.shown("hmc", lim, con).get("memory", ""), "cpu": lim.get("cpu", "")}}
        who, early = _ops_person(request, con, app_)
        if early:
            return early
        lim = sizing.shown(app_, (ops.settings(con, app_)["manifest"] or {}).get("limits"), con)
        return {"values": {k: lim.get(k, "") for k in ("memory", "cpu")}}
    finally:
        con.close()


@app.put("/_hmc/api/ops/apps/{app_}/limits")
async def api_ops_limits_put(app_: str, request: Request):
    """HMC#391: save and apply, as the web's Limits Apply (limits_apply): 202 {op} of kind
    limits, or 400 {error} with nothing written."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        who, early = _hmc_person(request, con) if app_ == "hmc" else _ops_person(request, con, app_)
        if early:
            return early
        vals = {k: body.get(k, "") for k in ("memory", "cpu")}
        if "memory" not in body:   # a client that sends only the CPU keeps the memory in force
            vals["memory"] = sizing.shown(app_, None, con).get("memory", "")
        if not all(isinstance(v, str) for v in vals.values()) or set(body) - {"memory", "cpu"}:
            return JSONResponse({"error": "body is {memory, cpu}, each a string, empty for no limit"},
                                status_code=400)
        if app_ == "hmc":
            st, why = hmc_limits_apply(con, who, vals["memory"].strip(), vals["cpu"].strip())
            if why is not None:
                return JSONResponse({"error": why}, status_code=502 if st == "agent" else 400)
            return JSONResponse({"from": st["from"], "to": st["to"]}, status_code=202)
        op, why = limits_apply(con, app_, who, vals["memory"].strip(), vals["cpu"].strip())
        if why is not None:
            return JSONResponse({"error": why}, status_code=409 if "another operation" in why else 400)
        return JSONResponse({"op": op}, status_code=202)
    finally:
        con.close()


@app.get("/_hmc/api/ops/apps/{app_}/logs")
def api_ops_logs(app_: str, request: Request):
    """A person or an `apps.read` token (HMChatOps' /logs): the agent blanks the app's own
    secret values, so a token reads what the Logs fold shows. It was person-only, and /logs
    answered 404 from the pod (2026-11-08)."""
    con = _con()
    try:
        row, early = _ops_api(request, con, "apps.read")
        if early:
            return early
        if not registry.APP_NAME.match(app_) or app_ != "hmc" and not ops.settings(con, app_)["manifest"]:
            return _not_found()
        if app_ == "hmc" and row["actor"].startswith("token:"):
            return _not_found()       # HMC's own log is a person's read (HMC#472), as before for a token
        who = row["actor"]
        raw = request.query_params.get("lines", "")
        n = min(int(raw), menu.LOG_MAX) if raw.isdigit() and int(raw) > 0 else menu.LOG_LINES
        try:
            got = agent.call(who, "hmc_logs", lines=n) if app_ == "hmc" else agent.read(who, "logs", app_, lines=n)
            return {"lines": appcontrol.masked(got["lines"][-n:])}
        except agent.Error as e:
            return JSONResponse({"error": str(e)}, status_code=502)
    finally:
        con.close()


# --- pages ----------------------------------------------------------------

@app.get("/_hmc/")
def home(request: Request):
    con = _con()
    try:
        if not accounts.has_admin(con):
            return RedirectResponse("/_hmc/setup", status_code=303)
        user, early = _page_user(request, con)
        if early:
            return early
        nxt = onboard.step(con)
        if user["is_admin"] and nxt in onboard.STEPS:
            # Back to the page the flow stopped at, until it is answered or skipped (onboard.py).
            return RedirectResponse(f"/_hmc/setup/{nxt}", status_code=303)
        apps, shown, arranged = homemod.arrange(con, user["handle"], _visible_apps(con, user["handle"]),
                                             links.visible(con, user["handle"]))
        # HMC#448: opening HMC itself lands on the default app. "Itself" is an entry URL, `?start`:
        # the bare address (`/`) and the installed app's start_url carry it, and every route back
        # (Home, <hm-bar>, a reload) is plain /_hmc/, so nothing can trap a person in the app.
        # Not Sec-Fetch-Site: once the service worker controls /_hmc/ its fetch of a typed
        # address arrives `same-origin`, and Referer is no tell either, since hmtree sends
        # `no-referrer` and its Home link would then bounce back to the default (measured
        # 2026-11-15, Chromium and WebKit).
        if arranged["default"] and "start" in request.query_params:
            to = next(a for a in apps if a["default"])
            return RedirectResponse(to["base_path"].rstrip("/") + "/", status_code=303)
        # Home only: the picture is a page matter, not part of <hm-bar>'s apps list (contract)
        icons, framed = catalogue.icons(), catalogue.framed()
        apps = [{**a, "catalogue_icon": icons.get(a["app"]), "framed": a["app"] in framed} for a in apps]
        return _html(pages.launcher(user, apps, shown,
                                    access.take_reveals(con, user["handle"]), arranged["order"],
                                    catalogue.admin_pages(con) if user["is_admin"] else ()))
    finally:
        con.close()


@app.get("/_hmc/open/{app_}")
def open_framed(app_: str, request: Request):
    """A catalogue app whose product draws no way back (`frame: true`), framed under HMC's bar.
    Any other app, or one the person cannot see, goes to its own address or Home."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        row = next((a for a in _visible_apps(con, user["handle"]) if a["app"] == app_), None)
        if not row:
            return RedirectResponse("/_hmc/", status_code=303)
        src = row["base_path"].rstrip("/") + "/"
        if app_ not in catalogue.framed():
            return RedirectResponse(src, status_code=303)
        return _html(pages.framed(user, row["name"], src))
    finally:
        con.close()


@app.get("/_hmc/setup")
def setup_form():
    con = _con()
    try:
        if accounts.has_admin(con):
            return RedirectResponse("/_hmc/login", status_code=303)
        is_demo = demo.on(con)
    finally:
        con.close()
    return _html(pages.setup(accounts.suggest(), code=accounts.setup_code_required(), demo=is_demo))


@app.post("/_hmc/setup")
async def setup_submit(request: Request):
    f = await _form(request)
    handle, display, pw = accounts.norm(f.get("handle", "")), f.get("display", ""), f.get("passphrase", "")
    con = _con()
    try:
        is_demo = demo.on(con)
    finally:
        con.close()
    if is_demo:                     # only the passphrase is asked (demo.py)
        handle, display = demo.ADMIN, "Administrator"
    need = accounts.setup_code_required()
    problem = accounts.handle_problem(handle) or accounts.passphrase_problem(pw)
    # 403, not 400: the code is the authority to set up, not a field to correct. The form
    # keeps the other answers so a mistyped code costs one field.
    if need and not accounts.setup_code_ok(f.get("code", "")):
        return _html(pages.setup(pw, i18n.t("setup.code_wrong"),
                                 handle, display, code=True, demo=is_demo), 403)
    if problem:
        return _html(pages.setup(pw, problem, handle, display, code=need, demo=is_demo), 400)
    con = _con()
    try:
        code = _first_admin(con, handle, display, pw)
        if code and is_demo:
            _demo_household(con)
    finally:
        con.close()
    if not code:
        # Out of date, not unauthorised (hmkit onboarding.md §1): go and sign in.
        return _html(pages.layout(i18n.t("setup.already"), "<p>" + pages.th("setup.already_lead", link='<a href="/_hmc/login">', end="</a>")
                                  + "</p>", back=False), 409)
    # No session: the chosen passphrase is used once, right after this page, on the login.
    return _html(pages.recovery_shown(code, "/_hmc/login?m=setup", i18n.t("rec.stored_signin"),
                                      lead=f"<p>{pages.e(i18n.t('setup.created'))}</p>"))


def _first_admin(con, handle: str, display: str, pw: str) -> str | None:
    """Create the first admin, spend the setup code, start the flow; the recovery code, or
    None when somebody got there first."""
    with restore.SETUP_LOCK:   # a restore copying over the database at this moment would erase it
        if demo.on(con):
            demo.begin(con)
        if not accounts.create_first_admin(con, handle, display or handle, pw):
            return None
    accounts.setup_code_used()
    code = onboard.new_recovery(con, accounts.norm(handle))
    onboard.advance(con, accounts.norm(handle), "admin")
    return code


def _demo_household(con) -> dict:
    """The answers of a demo's setup, all predefined: English, the host's timezone, every app of
    ours, no AI engine (anyone may sign in and would keep it busy) and no module."""
    who = demo.ADMIN
    unavailable = catalogue.arm_unavailable(who, list(catalogue.NAMES))
    chosen = [(name, {}) for name in catalogue.NAMES if unavailable.get(name) != "no Linux arm64 image"]
    out = {"household": _apply_household(con, who, {"language": "en", "timezone": demo.timezone()}),
           "sizing": _apply_sizing(con, who, "off", "", start=False)[0],
           "apps": _apply_apps(who, chosen),
           "modules": _apply_modules(con, who, [])}
    onboard.finish(con, who)
    return {k: f"failed: {v}" if v else "set" for k, v in out.items()}


# --- restore before the first admin (HMC#34, docs/architecture.md, restore.py) ------------------

def _restore_closed(con) -> bool:
    return accounts.has_admin(con) or demo.on(con)


@app.get("/_hmc/setup/restore")
def restore_form():
    con = _con()
    try:
        if _restore_closed(con):
            return RedirectResponse("/_hmc/login", status_code=303)
    finally:
        con.close()
    return _html(pages.restore_form(restore.offered(), code=accounts.setup_code_required(),
                                    key_here=bool(config.SECRETS_KEY)))


@app.post("/_hmc/setup/restore")
async def restore_submit(request: Request):
    form = await request.form()
    need = accounts.setup_code_required()
    snaps = restore.offered()
    redo = lambda msg, status: _html(pages.restore_form(snaps, msg, code=need,   # noqa: E731
                                                        key_here=bool(config.SECRETS_KEY)), status)
    if need and not accounts.setup_code_ok(str(form.get("code", ""))):
        return redo(i18n.t("setup.code_wrong"), 403)
    upload, tmp = form.get("file"), None
    try:
        old = restore.key_from(str(form.get("secrets_key", "")))
        if upload is not None and not isinstance(upload, str) and upload.filename:
            tmp = config.DATA / f".restore-{os.urandom(8).hex()}.sqlite"
            size = 0
            with open(tmp, "wb") as out:
                while chunk := await upload.read(1 << 20):
                    size += len(chunk)
                    if size > restore.MAX_BYTES:
                        raise restore.Refused("The file is larger than any HMC snapshot should be.")
                    out.write(chunk)
            source, note = tmp, f"upload {upload.filename}"
        elif form.get("snapshot"):
            source = restore.named(str(form.get("snapshot")))
            note = "from backups/"
        else:
            raise restore.Refused("Choose a snapshot from the list or upload one.")
        result = await asyncio.to_thread(restore.restore, source, old, note)
    except restore.Refused as e:
        con = _con()
        try:
            if _restore_closed(con):
                return _html(pages.layout(i18n.t("setup.already"), "<p>" + pages.th("setup.already_lead", link='<a href="/_hmc/login">', end="</a>")
                                          + "</p>", back=False), 409)
        finally:
            con.close()
        return redo(str(e), 400)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)
    return _html(pages.restore_done(result))


@app.post("/_hmc/setup/restore/api")
async def restore_api(request: Request):
    """Headless restore for cloud-init and the test VM: `{code, snapshot, secrets_key?}`, the
    snapshot by name from `<data>/backups` (no upload: the drill copies the file there first)."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "a JSON object is expected"}, status_code=400)
    if accounts.setup_code_required() and not accounts.setup_code_ok(str(body.get("code", ""))):
        return JSONResponse({"error": "setup code does not match"}, status_code=403)
    con = _con()
    try:
        if _restore_closed(con):
            return JSONResponse({"error": "already set up"}, status_code=409)
    finally:
        con.close()
    try:
        old = restore.key_from(str(body.get("secrets_key", "") or ""))
        result = await asyncio.to_thread(restore.restore, restore.named(str(body.get("snapshot", ""))),
                                         old, "headless")
    except restore.Refused as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({**result, "next": "policy"}, status_code=201)


# --- the first-setup flow, signed in (S8 Part C, onboard.py) ---------------------------------
# Each page applies through the same helper Settings uses, so a value set here and one
# set there are the same write. A helper returns an error to show on its page, or None.

def _setup_href(step: str) -> str:
    return f"/_hmc/setup/{step}" if step in onboard.STEPS else "/_hmc/"


def _apply_policy_passphrase(handle: str, passphrase: str) -> str | None:
    """The first policy_set carrying a passphrase sets it (s6c Part B); the policy itself is
    sent back unchanged."""
    try:
        pol = agent.call(handle, "policy")
        if pol["passphrase_set"]:
            return None
        agent.call(handle, "policy_set", policy=pol["policy"], passphrase=passphrase)
    except agent.Error as e:
        return f"The host agent refused: {e}"
    return None


def _apply_household(con, handle: str, values: dict) -> str | None:
    """values: {"language"|"timezone"|"theme": value}; an empty value is left unset."""
    chosen = {f"hm/{k}": (v or "").strip() for k, v in values.items() if f"hm/{k}" in pages.CATALOG_META}
    for rid, v in chosen.items():
        if v and not pages.choice_ok(rid, v):
            return f"{pages.CATALOG_META[rid]['label']}: choose one of the listed values."
    for rid, v in chosen.items():
        if v:
            central.upsert_ref(con, handle, rid, {"value": v}, None)
    if chosen.get("hm/timezone"):
        _hold_home(con, handle)            # the home carries the timezone (contract 1.35)
    return None


async def _apply_alarm(con, handle: str, token: str, chat: str) -> str | None:
    """The Alarms fold's save: the chat id checked, the token kept only after getMe says ok."""
    try:
        chat = settings.check("alarm.tg_chat", chat)
    except ValueError as e:
        return f"Chat id: {e}"
    if token:
        result = await asyncio.to_thread(settings.check_bot, token)   # the network only; con stays here
        if not result["ok"]:
            db.audit(con, handle, "alarm-token-refused", "telegram", f"fp={central.fp(token)}")
            return ("Telegram token refused: " + result["detail"] + ". "
                    + ("The previous token stays." if settings.alarm_state() else ""))
        settings.alarm_save(token, result)
        db.audit(con, handle, "alarm-token-set", "telegram", f"fp={central.fp(token)} bot={result['bot'] or ''}")
    if chat != settings.get("alarm.tg_chat", con):   # an untouched form must not pin the env value
        settings.put(con, handle, "alarm.tg_chat", chat)
    return None


async def _apply_push(con, handle: str, f: dict) -> str:
    """Check the four fields, ask Apple, keep. "" when kept, else why not."""
    c, why = push.check(*(f.get(k, "") for k in push.CREDENTIAL))
    if c:
        why = await asyncio.to_thread(push.verify, c)
    if why:
        db.audit(con, handle, "push-key-refused", "apns")
        return why
    push.save(c)
    db.audit(con, handle, "push-key-set", "apns", f"fp={central.fp(c['key'])} key_id={c['key_id']} topic={c['topic']}")
    return ""


def _apply_ai(con, handle: str, key: str) -> str | None:
    if not key.strip():
        return "Enter the key, or Skip."
    central.upsert_ref(con, handle, "llm/openai", {}, key.strip())
    return None


def _apply_apps(handle: str, chosen: list[tuple[str, dict]]) -> str | None:
    """Start the background install (catalogue.py). Only names of the catalogue."""
    bad = [c[0] for c in chosen if c[0] not in catalogue.NAMES]
    if bad:
        return f"Not in the catalogue: {', '.join(bad)}."
    unavailable = catalogue.arm_unavailable(handle, list(dict.fromkeys(c[0] for c in chosen)))
    if unavailable:
        return "; ".join(f"{app}: {why}" for app, why in unavailable.items())
    if chosen and not catalogue.install(chosen, handle, signer().jwks(), _issue):
        return "An install of apps is already running; see Operations."
    return None


def _apply_modules(con, handle: str, names) -> str | None:
    """The setup page, the setup API and System: modules.save, which installs what is missing."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return "modules: a list of names"
    try:
        modules.save(con, handle, ",".join(names))
    except ValueError as e:
        return str(e)
    return None


def _setup_page(con, user, step: str, error: str = "", typed: dict | None = None) -> str:
    typed = typed or {}
    if step == "policy":
        try:
            pol = agent.call(user["handle"], "policy")
            body = pages.setup_policy_body(pol["passphrase_set"], "", accounts.suggest())
        except agent.Error as e:
            body = pages.setup_policy_body(None, str(e), "")
    elif step == "household":
        body = pages.setup_household_body(
            {rid: central.ref_fields(central.get_ref(con, rid)).get("value", "")
             for rid in ("hm/language", "hm/timezone", "hm/theme")})
    elif step == "location":
        vals = {k: settings.get(k, con) for k in settings.LOCATION}
        tz = central.ref_fields(central.get_ref(con, "hm/timezone")).get("value", "")
        if typed.get("location.country") is not None:      # refused: show what was typed
            vals |= {k: v for k, v in typed.items() if k in vals}
            tz = typed.get("timezone", tz)
        body = pages.setup_location_body(vals, tz, error)
        error = ""                                         # shown inside the form, by the field
    elif step == "alarm":
        body = pages.setup_alarm_body(typed.get("chat", settings.alarm_chat()[0] or ""))
    elif step == "apps":
        # After a restore the data comes first: a deploy from this page would start each app empty
        waiting = away.rows(con)
        body = (pages.setup_away_body([r["app"] for r in waiting]) if waiting
                else pages.setup_apps_body(*catalogue.offer(con, user["handle"])))
    elif step == "modules":
        body = pages.setup_modules_body(modules.on(con), modules.MODULES)
    elif step == "sizing":
        body = _sizing_body(con, user, "/_hmc/setup/sizing", warn=typed.get("_warn", ""),
                            ollama=typed.get("ollama"))
    elif step == "declarations":
        body = pages.setup_declarations_body(typed.get("document", ""), typed.get("_changes"), error)
        error = ""                                         # shown inside the form, above the plan
    else:
        body = pages.setup_ai_body(bool((central.get_ref(con, "llm/openai") or {"secret_fp": None})["secret_fp"]))
    return pages.setup_step(user, step, body, error, onboard.STEPS.index(step) + 2, len(onboard.STEPS) + 1)


@app.post("/_hmc/setup/api")
async def setup_api(request: Request):
    """The same flow headless, for cloud-init and the test VM (docs/architecture.md): one JSON body,
    the setup code as its authority. A missing section is a skipped page. Everything that can
    be checked without writing is checked first, so a refused request creates nothing. A page
    that fails after the admin exists (agent down, Telegram refuses) is reported and left as
    the flow's next page, for the admin to see on first sign-in."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "a JSON object is expected"}, status_code=400)
    s = {k: v for k, v in body.items()}
    if accounts.setup_code_required() and not accounts.setup_code_ok(str(s.get("code", ""))):
        return JSONResponse({"error": "setup code does not match"}, status_code=403)
    con = _con()
    try:
        is_demo = demo.on(con)
    finally:
        con.close()
    if is_demo:                     # everything but the passphrase is predefined (demo.py)
        if set(s) - {"code", "passphrase"}:
            return JSONResponse({"error": "a demo takes code and passphrase only"}, status_code=400)
        s |= {"handle": demo.ADMIN, "display": "Administrator"}
    handle, pw = accounts.norm(str(s.get("handle", ""))), str(s.get("passphrase", ""))
    display = str(s.get("display", "") or handle)
    problem = accounts.handle_problem(handle) or accounts.passphrase_problem(pw)
    pp = s.get("policy_passphrase")
    if not problem and pp is not None and (not isinstance(pp, str) or len(pp) < 12):
        problem = "policy_passphrase: at least 12 characters"
    hh = s.get("household") or {}
    if not problem and not isinstance(hh, dict):
        problem = "household: an object of language, timezone, theme"
    for k, v in (hh.items() if not problem else ()):
        rid = f"hm/{k}"
        if rid not in pages.CATALOG_META or not pages.choice_ok(rid, str(v)):
            problem = f"household.{k}: not one of the listed values"
            break
    al = s.get("alarm")
    if not problem and al is not None:
        if not isinstance(al, dict) or not al.get("token"):
            problem = "alarm: an object with token and chat"
        else:
            try:
                settings.check("alarm.tg_chat", str(al.get("chat", "")))
            except ValueError as e:
                problem = f"alarm.chat: {e}"
    ai = s.get("openai_key")
    if not problem and ai is not None and not (isinstance(ai, str) and ai.strip()):
        problem = "openai_key: a non-empty string"
    sz = s.get("sizing")
    if not problem and sz is not None:
        if not isinstance(sz, dict) or sz.get("tier") not in models.TIER_NAMES + ("auto",):
            problem = f"sizing: an object with tier (auto, {', '.join(models.TIER_NAMES)}) and ollama?"
        else:
            try:
                settings.check("ai.ollama", str(sz.get("ollama") or ""))
            except ValueError as e:
                problem = f"sizing.ollama: {e}"
    apps = s.get("apps")
    if not problem and apps is not None:
        if (not isinstance(apps, list) or not all(
                isinstance(a, dict) and a.get("name") in catalogue.NAMES and set(a) <= {"name", "secrets"}
                and isinstance(a.get("secrets", {}), dict)
                and all(isinstance(v, str) for v in a.get("secrets", {}).values()) for a in apps)
                or len({a["name"] for a in apps}) != len(apps)):
            problem = f"apps: a list of {{name, secrets?}}, names from {', '.join(catalogue.NAMES)}, each once"
    mods = s.get("modules")
    if not problem and mods is not None and (not isinstance(mods, list) or not set(mods) <= set(modules.NAMES)
                                             or not all(isinstance(m, str) for m in mods)):
        problem = f"modules: a list of names from {', '.join(modules.NAMES)}"
    decl = s.get("declarations")
    if not problem and decl is not None and declare.errors(decl):
        problem = "declarations: " + "; ".join(declare.errors(decl))
    if problem:
        return JSONResponse({"error": problem}, status_code=400)
    con = _con()
    try:
        code = _first_admin(con, handle, display, pw)
        if not code:
            return JSONResponse({"error": "already set up"}, status_code=409)
        if is_demo:
            return JSONResponse({"recovery_code": code, "steps": _demo_household(con), "next": onboard.step(con)},
                                status_code=201)
        out: dict[str, str] = {}
        if pp is None:
            out["policy"] = "skipped"
        else:
            err = await asyncio.to_thread(_apply_policy_passphrase, handle, pp)
            out["policy"] = f"failed: {err}" if err else "set"
        out["household"] = (_apply_household(con, handle, hh) or "set") if hh else "skipped"
        # docs/architecture.md: {country, city, zip, address, lat, lon}, the page's fields.
        loc = s.get("location") or {}
        if not isinstance(loc, dict):
            out["location"] = "failed: an object of country, city, zip, address, lat, lon"
        elif loc:
            err, _ = _apply_location(con, handle, {k: str(v) for k, v in loc.items()})
            out["location"] = f"failed: {err}" if err else "set"
        else:
            out["location"] = "skipped"
        if al is None:
            out["alarm"] = "skipped"
        else:
            err = await _apply_alarm(con, handle, str(al["token"]), str(al.get("chat", "")))
            out["alarm"] = f"failed: {err}" if err else "set"
        err = None if ai is None else _apply_ai(con, handle, ai)
        out["ai"] = "skipped" if ai is None else f"failed: {err}" if err else "set"
        if sz is None:
            out["sizing"] = "skipped"
        else:
            facts = await asyncio.to_thread(_host_facts, handle)
            tier = (sz["tier"] if sz["tier"] != "auto" else
                    models.propose(facts, _has_ai_key(con), str(sz.get("ollama") or "") or models.engine_endpoint(con))[0])
            err, warn = _apply_sizing(con, handle, tier, str(sz.get("ollama") or ""), facts, start=False)
            out["sizing"] = f"failed: {err}" if err else f"set: {tier}" + (f" ({warn})" if warn else "")
        err = None if not apps else _apply_apps(handle, [(a["name"], a.get("secrets", {})) for a in apps])
        out["apps"] = "skipped" if not apps else f"failed: {err}" if err else "started"
        # docs/architecture.md: after the apps, so its installs queue behind theirs
        err = None if mods is None else _apply_modules(con, handle, mods)
        out["modules"] = "skipped" if mods is None else f"failed: {err}" if err else "set: " + (",".join(
            n for n in modules.NAMES if n in mods) or "none")
        # docs/architecture.md: the import page's document, after the apps page
        res = None if decl is None else await _apply_declarations(con, accounts.active(con, handle), decl)
        if res is None:
            out["declarations"] = "skipped"
        elif isinstance(res, JSONResponse):
            out["declarations"] = "failed: " + json.loads(res.body)["error"]
        else:
            out["declarations"] = f"applied: {len(res['applied'])}" + "".join(
                f"; not started: {a} ({w})" for a, w in sorted(res["failed"].items()))
        failed = [st for st in onboard.STEPS if out[st].startswith("failed")]
        if failed:
            onboard._put(con, handle, onboard.FLOW, failed[0])
        else:
            onboard.finish(con, handle)
            _start_engine(con, handle)
        return JSONResponse({"recovery_code": code, "steps": out, "next": onboard.step(con)}, status_code=201)
    finally:
        con.close()


@app.get("/_hmc/setup/{step}")
def setup_step_form(step: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if step not in onboard.STEPS:
            return _not_found()
        if step == "policy":
            # Nothing to ask where the agent already has a passphrase (set under System, Host policy).
            try:
                if agent.call(user["handle"], "policy")["passphrase_set"]:
                    return RedirectResponse(_setup_href(onboard.advance(con, user["handle"], step)), status_code=303)
            except agent.Error:
                pass
        return _html(_setup_page(con, user, step))
    finally:
        con.close()


@app.post("/_hmc/setup/{step}/skip")
def setup_step_skip(step: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if step not in onboard.STEPS:
            return _not_found()
        return RedirectResponse(_setup_href(_advance(con, user["handle"], step)), status_code=303)
    finally:
        con.close()


@app.post("/_hmc/setup/{step}")
async def setup_step_submit(step: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if step not in onboard.STEPS:
            return _not_found()
        h = user["handle"]
        if step == "declarations":
            return await _setup_declarations(con, user, f)
        if step == "policy":
            error = await asyncio.to_thread(_apply_policy_passphrase, h, f.get("passphrase", ""))
        elif step == "household":
            error = _apply_household(con, h, {k: f.get(k, "") for k in ("language", "timezone", "theme")})
        elif step == "location":
            error, typed = _apply_location(con, h, f)
            if error:
                return _html(_setup_page(con, user, step, error, typed=typed), 400)
        elif step == "alarm":
            error = await _apply_alarm(con, h, f.get("token", "").strip(), f.get("chat", "").strip())
        elif step == "sizing":
            error, _ = _apply_sizing(con, h, f.get("tier", ""), f.get("ollama", ""), _host_facts(h), start=False)
        elif step == "apps":
            names = [n for n in (await request.form()).getlist("app") if isinstance(n, str)]  # cached by starlette
            error = (_apply_apps(h, [(n, {}) for n in dict.fromkeys(names) if n])
                     if any(names) else i18n.t("setup.choose_app"))
        elif step == "modules":
            error = _apply_modules(con, h, (await request.form()).getlist("module"))
        else:
            error = _apply_ai(con, h, f.get("secret", ""))
        if error:
            return _html(_setup_page(con, user, step, error, typed=f), 400)
        return RedirectResponse(_setup_href(_advance(con, h, step)), status_code=303)
    finally:
        con.close()


async def _setup_declarations(con, user, f: dict):
    """The setup flow's declarations page: Plan shows the changes and stays on the page, Apply
    applies them (_apply_declarations, as System and the API) and moves on."""
    text = f.get("document", "")
    doc, error = _declarations_text(text)
    if error:
        return _html(_setup_page(con, user, "declarations", error, typed=f), 400)
    if f.get("action") != "apply":
        return _html(_setup_page(con, user, "declarations", typed={**f, "_changes": _plan(con, doc)}))
    out = await _apply_declarations(con, user, doc)
    if isinstance(out, JSONResponse):
        return _html(_setup_page(con, user, "declarations", i18n.t("decl.refused", why=json.loads(out.body)["error"]),
                                 typed={**f, "_changes": _plan(con, doc)}), 400)
    return RedirectResponse(_setup_href(_advance(con, user["handle"], "declarations")), status_code=303)


# --- Location, timezone and electricity price (docs/architecture.md) --------------------------

_LOC_FORM = {"country": "location.country", "city": "location.city", "zip": "location.zip",
             "address": "location.address", "lat": "location.lat", "lon": "location.lon",
             "currency": "ai.currency", "kwh_price": "ai.kwh_price"}


def _location_typed(con, f: dict) -> dict:
    """The form as settings keys, top down: a disabled field is not posted, so a level whose
    parent is empty is empty, and a city left over from another country (JavaScript off, the
    country changed) goes with everything below it."""
    v = {key: f.get(name, "") for name, key in _LOC_FORM.items()}
    v["ai.kwh_price_as_of"] = settings.get("ai.kwh_price_as_of", con)
    cc = v["location.country"].strip().upper()
    if v["location.city"] and cc != settings.get("location.country", con) and v["location.city"] not in places.cities(cc):
        v["location.city"] = ""
    for upper, lower in zip(settings.LEVELS, settings.LEVELS[1:]):
        if not v[upper].strip():
            v[lower] = ""
    if not v["location.city"]:              # the pin belongs to a city (docs/architecture.md)
        v["location.lat"] = v["location.lon"] = ""
    v["timezone"] = f.get("timezone", "").strip()
    return v


def _home(con) -> dict:
    """The household's Location (contract 1.35 §6) from what is saved now."""
    return places.home({k: settings.get(k, con) for k in settings.LOCATION}
                       | {"timezone": central.ref_fields(central.get_ref(con, "hm/timezone")).get("value", "")})


def _hold_home(con, actor: str) -> None:
    """hm/location follows Location and the timezone: upserted, so every app that holds it reads
    the change from `app/state`, only when the point, the radius or the words changed."""
    home = _home(con)
    if central.ref_fields(central.get_ref(con, "hm/location")).get("value") != home:
        central.upsert_ref(con, actor, "hm/location", {"value": home}, None)


def _location_values(con, values: dict, refs: dict) -> dict:
    """values: settings keys (any of LOCATION). Checked top down, the price dated when it
    changes; refs (rid -> value) gains hm/timezone from the city when none is set and none is
    sent. Raises ValueError."""
    out = settings.location_check(values)
    if out["ai.kwh_price"] != settings.get("ai.kwh_price", con):
        out["ai.kwh_price_as_of"] = time.strftime("%Y-%m-%d") if out["ai.kwh_price"] else ""
    tz_now = central.ref_fields(central.get_ref(con, "hm/timezone")).get("value", "")
    if out["location.city"] and "hm/timezone" not in refs and not tz_now:
        refs["hm/timezone"] = places.timezone(out["location.country"], out["location.city"])
    return out


def _apply_location(con, handle: str, f: dict) -> tuple[str | None, dict]:
    """The Location form saved, from Settings or the setup flow: (problem, typed). A
    form without the price fields (setup) keeps the saved price."""
    if "kwh_price" not in f:
        f = {**f, "kwh_price": settings.get("ai.kwh_price", con), "currency": settings.get("ai.currency", con)}
    typed = _location_typed(con, f)
    tz = typed.pop("timezone")
    typed["timezone"] = tz
    refs = {}
    try:
        if tz and not pages.choice_ok("hm/timezone", tz):
            raise ValueError("Timezone: choose one of the listed values")
        if tz:
            refs["hm/timezone"] = tz
        vals = _location_values(con, {k: v for k, v in typed.items() if k != "timezone"}, refs)
    except ValueError as exc:
        return str(exc), typed
    for key, v in vals.items():
        if v != settings.get(key, con):    # an unchanged value must not pin the env seed
            settings.put(con, handle, key, v)
    tz = refs.get("hm/timezone")
    if tz and tz != central.ref_fields(central.get_ref(con, "hm/timezone")).get("value", ""):
        central.upsert_ref(con, handle, "hm/timezone", {"value": tz}, None)
    modelcat.push_costs(con, handle)   # the kWh price is in this form
    _hold_home(con, handle)
    return None, typed


@app.post("/_hmc/admin/location")
async def location_save(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        lang = f.get("language", "").strip()
        if lang and not pages.choice_ok("hm/language", lang):
            return _html(_settings_page(con, user, loc_typed=_location_typed(con, f),
                                        loc_error=i18n.t("ref.choose_listed", label=i18n.t("ref.language"))), 400)
        problem, typed = _apply_location(con, user["handle"], f)
        if problem:
            return _html(_settings_page(con, user, loc_typed=typed, loc_error=problem, lang_typed=lang), 400)
        if lang and lang != central.ref_fields(central.get_ref(con, "hm/language")).get("value", ""):
            central.upsert_ref(con, user["handle"], "hm/language", {"value": lang}, None)
        return _html(_settings_page(con, user, flash=i18n.t("msg.saved")))
    finally:
        con.close()


async def _ask_price(con, handle: str, country: str, city: str, zip_: str, currency: str):
    """(price text, basis, model) or raises house.Unavailable. The address is not a parameter."""
    provs = house.providers(con, timeout=PRICE_TIMEOUT)
    price, basis, label = await asyncio.to_thread(places.ask_price, provs, country, city, zip_, currency)
    db.audit(con, handle, "kwh-price-asked", "ai", f"model={label} country={country or '-'}")
    return f"{price:.4f}", basis, label


PRICE_TIMEOUT = 60    # seconds a person waits on the Ask AI button


@app.post("/_hmc/admin/location/ask-price")
async def location_ask_price(request: Request):
    """Ask AI beside the price: the estimate replaces the field's text, nothing is saved, and
    everything else typed stays as typed (operator: "The field can be changed before and
    afterwards")."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = _location_typed(con, f)
        try:
            norm = settings.location_check({k: v for k, v in typed.items() if k in settings.LEVELS
                                            or k == "ai.currency"} | {"ai.kwh_price": ""})
            price, basis, label = await _ask_price(con, user["handle"], norm["location.country"],
                                                   norm["location.city"], norm["location.zip"], norm["ai.currency"])
        except (ValueError, house.Unavailable) as exc:
            return _html(_settings_page(con, user, loc_typed=typed, loc_error=i18n.t("loc.ask_error", why=exc),
                                        lang_typed=f.get("language")), 400)
        typed["ai.kwh_price"] = price
        note = f"{label}: {price} {norm['ai.currency']}/kWh. {basis} Not saved: check it, then Save."
        return _html(_settings_page(con, user, loc_typed=typed, loc_note=note, lang_typed=f.get("language")))
    finally:
        con.close()


@app.get("/_hmc/api/geo/cities")
def api_geo_cities(request: Request, country: str = ""):
    """The city picker's choices_url (contract 1.34 §6): each city fills the timezone."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        # `at` (lat, lon) puts the map on the city before Save (docs/architecture.md);
        # a client that does not draw the map ignores it.
        cc = country.upper()
        return {"choices": [{"value": n, "fills": {"timezone": z}, "at": list(places.point(cc, n) or ())}
                            for n, z in places.cities(cc).items()]}
    finally:
        con.close()


@app.get("/_hmc/api/location")
def api_location(request: Request):
    """The household's home (contract 1.35 §4): a point, a radius and the precision, for any
    signed-in person. Never the postcode or address text (docs/architecture.md)."""
    claims = _claims(request)
    con = _con()
    try:
        if not (claims and accounts.active(con, claims["sub"])):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        return _home(con)
    finally:
        con.close()


_PNG_CACHE = "private, max-age=2592000"


@app.get("/_hmc/tiles/{z}/{x}/{y}.png")
async def home_tile(z: str, x: str, y: str, request: Request):
    """One OpenStreetMap tile for the home map, fetched once and cached (homemap.py). Admins
    only: the map is on Settings and the setup flow, and an open proxy would be anyone's."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
    finally:
        con.close()
    # Text, not int, in the signature: a stranger gets the sign-in answer, never a 422 that
    # tells them the route exists (tests/test_routes.py).
    if not (z.isdigit() and x.isdigit() and y.isdigit()) or not homemap.tile_ok(int(z), int(x), int(y)):
        return _not_found()
    z, x, y = int(z), int(x), int(y)
    try:
        body = await asyncio.to_thread(homemap.tile, z, x, y)
    except OSError:
        return Response(status_code=502)
    return Response(body, media_type="image/png", headers={"Cache-Control": _PNG_CACHE})


@app.post("/_hmc/api/settings/kwh-price/ask")
async def api_kwh_price_ask(request: Request):
    """Native Ask AI, the price's action (contract 1.34 §6): the `sends` keys (saved values when
    absent) -> {value, note}. Nothing is saved; the client puts the value in its field."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        raw = {k: str(body.get(_word(k), settings.get(k, con)) or "")
               for k in (*settings.LEVELS[:3], "ai.currency")}
        try:
            norm = settings.location_check(raw | {"location.address": "", "ai.kwh_price": ""})
            price, basis, label = await _ask_price(con, user["handle"], norm["location.country"],
                                                   norm["location.city"], norm["location.zip"], norm["ai.currency"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except house.Unavailable as exc:
            return JSONResponse({"error": f"no answer: {exc}"}, status_code=503)
        return {"value": price, "note": f"{label}: {price} {norm['ai.currency']}/kWh. {basis}".strip()}
    finally:
        con.close()


# --- S8b: Models and sizing (models.py, docs/architecture.md) --------------------------------------

@app.post("/_hmc/admin/models")
async def models_save(request: Request):
    """By purpose, one form with one Save (docs/architecture.md): `<purpose>:choice|local_only` is
    the household's cell, `<app>:<purpose>:choice|local_only` an app's. Only the cells the form
    carries change, and every cell is checked before any is stored."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        h = user["handle"]
        try:
            ollama = settings.check("ai.ollama", f.get("ollama", settings.get("ai.ollama", con)))
        except ValueError as e:
            return _html(_settings_page(con, user, models_typed=f, models_error=f"Ollama endpoint: {e}"), 400)
        # The endpoint first: a row with an empty endpoint takes the household one.
        if ollama != settings.get("ai.ollama", con):
            settings.put(con, h, "ai.ollama", ollama)
        apps: dict = {}
        for name, choice in f.items():
            app_, _, rest = name.partition(":")
            p, _, field = rest.rpartition(":")
            if field == "choice" and p in models.PURPOSES:
                apps.setdefault(app_, []).append((p, choice, f.get(f"{app_}:{p}:local_only") == "1"))
        try:
            values, local_only, posted = _household_cells(con, f)
            todo = {a: _app_cells(con, a, cells) for a, cells in apps.items()}
        except ValueError as e:
            return _html(_settings_page(con, user, models_typed=f, models_error=str(e)), 400)
        models.save(con, h, values, local_only)
        for a, cells in todo.items():
            _store_cells(con, h, a, cells)
        if f.get("link") == "1":
            models.link(con, h, posted)
        return _html(_settings_page(con, user, flash=i18n.t("msg.saved")))
    finally:
        con.close()


def _household_cells(con, f: dict) -> tuple[dict, dict, list]:
    """({purpose: value}, {purpose: local_only}, the purposes the form carries) of the household's
    cells, checked, or ValueError. A cell sent as it stands is not checked again: the form posts
    the whole table, and a choice made before its key went must not refuse the others."""
    values, local_only, posted = {}, {}, []
    now = models.current(con)
    for p in models.PURPOSES:
        if not any(f"{p}:{k}" in f for k in ("choice", "backend", "model")):
            continue
        posted.append(p)
        # The page sends one `choice` ("backend|model", picked from the catalogue); the API
        # and older pages send backend and model apart
        backend, _, model = f.get(f"{p}:choice", "").partition("|")
        if f"{p}:choice" not in f:
            backend, model = f.get(f"{p}:backend", ""), f.get(f"{p}:model", "")
        lo, v = f.get(f"{p}:local_only") == "1", now[p]["value"]
        if not backend:          # never set and left "not set": nothing to store
            if v is None:
                continue
            backend = v["backend"]
        if v and f"{p}:endpoint" not in f and (backend, model, lo) == (v["backend"], v.get("model") or "", now[p]["local_only"]):
            continue
        # The by-purpose table sends no endpoint: a row's own endpoint stays (the API sets it).
        ep = f[f"{p}:endpoint"] if f"{p}:endpoint" in f else ((v or {}).get("endpoint") or "")
        values[p] = models.check(p, backend, model, ep, lo, con)
        local_only[p] = lo
    return values, local_only, posted


@app.post("/_hmc/admin/models/tier")
async def models_tier(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        h = user["handle"]
        tier = f.get("tier", "")
        error, _ = _apply_sizing(con, h, tier, settings.get("ai.ollama", con)) if tier in models.TIER_NAMES \
            else (i18n.t("mdl.choose_tier"), "")
        if error:
            return _html(_settings_page(con, user, models_error=error), 400)
        return _html(_settings_page(con, user, flash=i18n.t("mdl.tier_set", tier=tier)))
    finally:
        con.close()


@app.post("/_hmc/admin/models/give")
async def models_give(request: Request):
    """HMC#511: an Attention row's button. The household's model for one purpose, held for the one
    app that declares it and was never given it; the row clears with the holding."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        h = user["handle"]
        st = models.give(con, h, f.get("app", ""), f.get("purpose", ""))
        db.audit(con, h, "model-give", f.get("app", ""), f"{f.get('purpose', '')}: {st.split(':', 1)[0]}")
        return RedirectResponse(f"/_hmc/attention?m={'model-given' if st.startswith('ok') else 'model-not-given'}",
                                status_code=303)
    finally:
        con.close()


def _ladder_cells(con, cells: list) -> list:
    """[(scope, purpose, rung, choice)] checked as the ladder fold's form and its JSON twin check
    them: `choice` is `<backend>|<model>` from the catalogue, `none|` for an empty rung, or empty
    (an app: follow the household's; the household: leave it). Scope "" is the household.
    [(scope, purpose, rung, value | None)] to store, or ValueError before anything is stored."""
    decl, cat, gw, todo = models.declared(con), modelcat.view(con)["rows"], _gateway_apps(con), []
    for scope, p, rung, choice in cells:
        if p not in ladder.LADDERED or rung not in ladder.UPPER:
            raise ValueError(f"{p} has no rung {rung}")
        if scope and (scope not in gw or scope not in decl.get(p, [])):
            raise ValueError(f"{scope} does not read {_model_title(p)} through HMC")
        if not choice:
            if scope:
                todo.append((scope, p, rung, None))
            continue
        backend, _, model = choice.partition("|")
        row = next((r for r in cat if r["backend"] == backend and r["model"] == model), None)
        if backend != "none" and (not row or p not in row["purposes"]):
            raise ValueError(f"{_model_title(p)}, {rung}: choose one of the listed models")
        lo = ladder.local_only(con, scope, p) if scope else models.current(con)[p]["local_only"]
        value = models.check(p, backend, model, "", lo, con)
        if row and row["key"]:
            raise ValueError(f"{model}: no {backend} key is held (Settings, AI tokens)")
        todo.append((scope, p, rung, value))
    return todo


@app.post("/_hmc/admin/models/ladder")
async def models_ladder(request: Request):
    """The ladder fold's form (HMC#658): `<scope>:<purpose>:<rung>` = a choice (`_ladder_cells`);
    scope `-` is the household. Every cell is checked before any is stored."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        cells = []
        for name, choice in f.items():
            scope, _, rest = name.partition(":")
            p, _, rung = rest.rpartition(":")
            if p in ladder.LADDERED:
                cells.append(("" if scope == "-" else scope, p, rung, choice))
        try:
            todo = _ladder_cells(con, cells)
        except ValueError as exc:
            return _html(_settings_page(con, user, ladder_typed=dict(f), ladder_error=str(exc)), 400)
        for scope, p, rung, value in todo:
            ladder.set_rung(con, user["handle"], scope, p, rung, value)
        return _html(_settings_page(con, user, flash=i18n.t("mdl.ladder_saved")))
    finally:
        con.close()


def _limit_cells(raw: dict) -> list:
    """{provider: text or number or None} → [(provider, amount | None)], or ValueError."""
    out = []
    for b in sorted(models.CLOUD):
        if b not in raw:
            continue
        v = raw[b]
        if isinstance(v, str):
            v = v.strip().replace(",", ".")
            try:
                v = float(v) if v else None
            except ValueError:
                raise ValueError(f"{pages.SPEND_NAMES.get(b, b)}: a number, or empty for no limit") from None
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
            raise ValueError(f"{pages.SPEND_NAMES.get(b, b)}: zero or more")
        out.append((b, None if v is None else float(v)))
    return out


@app.post("/_hmc/admin/ai-tokens")
async def ai_tokens_save(request: Request):
    """Settings › AI tokens, one Save: `key:<provider>` (empty keeps the stored one), `limit:<provider>`
    (empty for none), the local endpoint and its threads. Nothing is saved while one value is refused."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            limits = _limit_cells({k.partition(":")[2]: v for k, v in f.items() if k.startswith("limit:")})
            local = {key: settings.check(key, f[name]) for name, key in (("ollama", "ai.ollama"), ("threads", "ai.threads"))
                     if name in f}
        except ValueError as exc:
            typed = {k: v for k, v in f.items() if not k.startswith("key:")}
            return _html(_settings_page(con, user, ai_typed=typed, ai_error=str(exc)), 400)
        for b, rid, _ in pages.AI_KEYS:
            if key := f.get(f"key:{b}", "").strip():
                central.upsert_ref(con, user["handle"], rid, {}, key)
        for b, amount in limits:
            if amount != ladder.limits(con).get(b):
                ladder.set_limit(con, user["handle"], b, amount)
        changed = [k for k, v in local.items() if v != settings.get(k, con)]
        for key in changed:
            settings.put(con, user["handle"], key, local[key])
        if changed:
            # Every model the engine holds takes the count; off the request, Ollama may be slow to answer.
            threading.Thread(target=models.apply_threads, args=(settings.get("ai.ollama", con), user["handle"]),
                             daemon=True).start()
        return _html(_settings_page(con, user, flash=i18n.t("msg.saved")))
    finally:
        con.close()


def _app_choices(con, actor: str, app_: str, cells: list) -> bool:
    """One app's own models, [(purpose, choice, local_only)], checked and then stored (the menu's
    `set` action): whether anything changed."""
    if not cells:
        raise ValueError("choose a model")
    todo = _app_cells(con, app_, cells)
    _store_cells(con, actor, app_, todo)
    return bool(todo)


def _app_cells(con, app_: str, cells: list) -> list:
    """The cells that change, [(purpose, value | None, local_only)]. `choice` is
    `<backend>|<model>` from the catalogue, `none|` for off, or empty for the household default
    (None). ValueError before anything is stored; By purpose and the menu share it. A cell sent as
    it stands is not checked again, as in `_household_cells`."""
    decl = models.declared(con)
    own = models.overrides(con)
    todo = []
    cat = modelcat.view(con)["rows"]
    for p, choice, lo in cells:
        if p not in models.PURPOSES or app_ not in decl[p]:
            raise ValueError("that app does not declare that function")
        o = own.get((app_, p))
        if not choice:
            if o:
                todo.append((p, None, lo))
            continue
        if o and lo == o["local_only"] and choice == f'{o["value"]["backend"]}|{o["value"]["model"] or ""}':
            continue
        backend, _, model = choice.partition("|")
        row = next((r for r in cat if r["backend"] == backend and r["model"] == model), None)
        if backend != "none" and (not row or p not in row["purposes"]):
            raise ValueError(f"{app_}, {_model_title(p)}: choose one of the listed models")
        try:
            value = models.check(p, backend, model, "", lo, con)    # local only first: it is the row's rule
        except ValueError as exc:
            raise ValueError(f"{app_}: {exc}") from None
        if row and row["key"]:
            raise ValueError(f"{model}: no {backend} key is held (Settings, AI tokens)")
        todo.append((p, value, lo))
    return todo


def _store_cells(con, actor: str, app_: str, todo: list) -> None:
    for p, value, lo in todo:
        if value is None:
            models.clear_override(con, actor, app_, p)
        else:
            models.set_override(con, actor, app_, p, value, lo)


def _model_title(p: str) -> str:
    return pages.MODEL_TITLES.get(p, p)


@app.post("/_hmc/admin/models/prices")
async def models_prices(request: Request):
    """The catalogue's cloud prices (docs/architecture.md). Nothing a purpose uses changes;
    the costs an app holds (`ai/costs`, contract 1.42) are pushed again."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            changed = modelcat.save_prices(con, user["handle"], f)
        except ValueError as exc:
            return _html(_settings_page(con, user, price_typed=f, price_error=str(exc)), 400)
        if changed:
            modelcat.push_costs(con, user["handle"])   # contract 1.42
        return _html(_settings_page(con, user, flash=i18n.t("mdl.prices_saved") if changed else i18n.t("mdl.prices_unchanged")))
    finally:
        con.close()


@app.post("/_hmc/admin/models/remove")
async def models_remove(request: Request):
    """Remove a model from the catalogue (docs/architecture.md 3); refused while in use."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        backend, model = f.get("backend", ""), f.get("model", "")
        try:
            modelcat.remove(con, user["handle"], backend, model)
        except (LookupError, ValueError) as exc:
            return _html(_settings_page(con, user, remove_error=str(exc)), 400)
        modelcat.push_costs(con, user["handle"])   # contract 1.42
        return _html(_settings_page(con, user, flash=i18n.t("mdl.removed", model=model), remove_error=""))
    finally:
        con.close()


@app.post("/_hmc/admin/models/shutdowns/notice")
async def models_shutdown_notice(request: Request):
    """Paste a provider's shutdown notice (HMC#491): the catalogue models it names get its date."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        text = f.get("notice", "")[:20000]
        try:
            got = retire.note_notice(con, user["handle"], text)
        except ValueError as exc:
            return _html(_settings_page(con, user, shutdown_error=str(exc), shutdown_typed=text), 400)
        names = ", ".join(m for m, _ in got["models"])
        return _html(_settings_page(con, user, flash=i18n.t("mdl.sd.noted", date=got["date"], names=names)))
    finally:
        con.close()


@app.post("/_hmc/admin/models/feed")
async def models_feed(request: Request):
    """The model feed's URL (HMC#512): saved, then fetched at once so the page shows the result."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            settings.put(con, user["handle"], modelfeed.KEY, f.get("url", ""))
        except ValueError as exc:
            return _html(_settings_page(con, user, shutdown_error=i18n.t("mdl.feed.error", why=exc)), 400)
        if not settings.get(modelfeed.KEY, con):
            return _html(_settings_page(con, user, flash=i18n.t("mdl.feed.off_flash")))
        await asyncio.to_thread(modelfeed.tick, True)
        s = modelfeed.state(con)
        if s.get("error"):
            return _html(_settings_page(con, user, shutdown_error=i18n.t("mdl.feed.error", why=s["error"])), 400)
        return _html(_settings_page(con, user, flash=i18n.t("mdl.feed.read", version=s.get("version") or "")))
    finally:
        con.close()


@app.post("/_hmc/admin/models/new")
async def models_new(request: Request):
    """Check for new models: the feed, then each held key's own list (modelnew.py)."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        await asyncio.to_thread(modelnew.tick, True, user["handle"])
        s = modelnew.state(con)
        if s.get("failed"):
            return _html(_settings_page(con, user, remove_error=i18n.t("mdl.new.failed", who=", ".join(s["failed"]))), 400)
        if not s.get("asked"):
            return _html(_settings_page(con, user, remove_error=i18n.t("mdl.new.no_key")), 400)
        return _html(_settings_page(con, user, flash=i18n.t("mdl.new.added", what=", ".join(s["added"]))
                                    if s["added"] else i18n.t("mdl.new.none")))
    finally:
        con.close()


@app.post("/_hmc/admin/models/shutdowns")
async def models_shutdown(request: Request):
    """One model's end date and replacement (HMC#491); an empty date clears it."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        model = f.get("model", "")
        try:
            retire.note(con, user["handle"], f.get("backend", ""), model, f.get("retires_on", "").strip(),
                        f.get("replacement", ""))
        except (LookupError, ValueError) as exc:
            return _html(_settings_page(con, user, shutdown_error=str(exc)), 400)
        return _html(_settings_page(con, user, flash=i18n.t("mdl.sd.saved", model=model) if f.get("retires_on", "").strip()
                                    else i18n.t("mdl.sd.cleared", model=model)))
    finally:
        con.close()


@app.post("/_hmc/admin/models/add")
async def models_add(request: Request):
    """Add a model to the catalogue by hand (docs/architecture.md 4)."""
    form = await request.form()
    typed = {k: form.get(k, "") for k in ("backend", "model", "price_in", "price_out")}
    typed["purpose"] = form.getlist("purpose")
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            line = await asyncio.to_thread(_catalogue_add, user["handle"], typed)
        except ValueError as exc:
            return _html(_settings_page(con, user, add_typed=typed, add_error=str(exc)), 400)
        return _html(_settings_page(con, user, flash=line))
    finally:
        con.close()


def _catalogue_add(who: str, typed: dict) -> str:
    """modelcat.add on its own connection (it may wait on OpenAI or the Ollama library), then the
    costs pushed again, as a price change does."""
    con = _con()
    try:
        line = modelcat.add(con, who, typed.get("backend", ""), typed.get("model", ""), typed.get("purpose") or [],
                            typed.get("price_in", ""), typed.get("price_out", ""))
        modelcat.push_costs(con, who)   # contract 1.42
        return line
    finally:
        con.close()


@app.post("/_hmc/admin/models/review-schedule")
async def models_review_schedule(request: Request):
    """The catalogue review's schedule: a checkbox and how often (docs/architecture.md)."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            settings.put(con, user["handle"], "ai.review_auto", "on" if f.get("auto") == "on" else "off")
            settings.put(con, user["handle"], "ai.review_every", f.get("every", ""))
        except ValueError as exc:
            return _html(_settings_page(con, user, price_error=str(exc)), 400)
        return _html(_settings_page(con, user, flash=i18n.t("mdl.rv.saved")))
    finally:
        con.close()


@app.post("/_hmc/admin/models/pull")
async def models_pull(request: Request):
    await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if _start_engine(con, user["handle"]):
            return _html(_settings_page(con, user, flash=i18n.t("mdl.pull_started")))
        return _html(_settings_page(con, user, models_error=i18n.t("mdl.pull_nothing")), 409)
    finally:
        con.close()


@app.get("/_hmc/admin/sizing")
def sizing_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        return _html(pages.layout(i18n.t("mdl.sizing"), _sizing_body(con, user, "/_hmc/admin/sizing"), user,
                                  here="settings", back="/_hmc/settings/models", narrow=True))
    finally:
        con.close()


@app.post("/_hmc/admin/sizing")
async def sizing_save(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        facts = _host_facts(user["handle"])
        error, warn = _apply_sizing(con, user["handle"], f.get("tier", ""), f.get("ollama", ""), facts)
        if error:
            body = _sizing_body(con, user, "/_hmc/admin/sizing", ollama=f.get("ollama", ""))
            return _html(pages.layout(i18n.t("mdl.sizing"), f'<p class="hmc-error" role="alert">{pages.e(error)}</p>' + body,
                                      user, here="settings", back="/_hmc/settings/models", narrow=True), 400)
        return _html(_settings_page(con, user, flash=f"{i18n.t('mdl.tier_set', tier=f.get('tier'))} {warn}".strip()))
    finally:
        con.close()


def _host_facts(handle: str):
    try:
        return agent.read(handle, "host_facts")
    except agent.Error:
        return None


# --- recovery (G15): the code from the offline kit, no session --------------------------------

@app.get("/_hmc/recover")
def recover_form():
    return _html(pages.recover_page(accounts.suggest()))


@app.post("/_hmc/recover")
async def recover_submit(request: Request):
    f = await _form(request)
    handle, display, pw = f.get("handle", ""), f.get("display", ""), f.get("passphrase", "")
    con = _con()
    try:
        code, problem = onboard.recover(con, f.get("code", ""), handle, display, pw, _address(request))
    finally:
        con.close()
    if problem:
        status = 429 if problem.startswith("Too many") else 403 if problem == onboard.WRONG_CODE else 400
        return _html(pages.recover_page(pw, problem, handle, display), status)
    await asyncio.to_thread(ops.alarm, f"HMC: the recovery code was used to restore administrator "
                            f"{accounts.norm(handle)} from {_address(request)}.")
    return _html(pages.recovery_shown(code, "/_hmc/login", i18n.t("rec.stored_signin"),
                                      title=i18n.t("rec.new_title"),
                                      lead=f"<p>{pages.e(i18n.t('recover.done', name=accounts.norm(handle)))}</p>"))


# ------------------------------------------------------------ OIDC provider (S7a Part B)
@app.get("/_hmc/oidc/.well-known/openid-configuration")
def oidc_discovery():
    return JSONResponse(oidc.discovery())


@app.get("/_hmc/oidc/jwks")
def oidc_jwks():
    return JSONResponse(oidc.key().jwks(), headers={"Cache-Control": "max-age=300"})


@app.get("/_hmc/oidc/authorize")
def oidc_authorize(request: Request):
    q = dict(request.query_params)
    con = _con()
    try:
        try:
            row = oidc.check_request(con, q)
        except oidc.Refused as err:
            # never redirected: the address is not one HMC registered (open redirect)
            return _html(pages.oidc_stop(None, f"This sign-in request is not valid: {err}."), 400)
        bad = oidc.request_errors(q, row)
        if bad:
            return RedirectResponse(oidc.back(row["redirect_uri"], error=bad.error,
                                              error_description=str(bad), state=q.get("state")),
                                    status_code=302)
        user = _user(request, con)
        if not user:
            nxt = request.url.path + "?" + request.url.query
            return RedirectResponse("/_hmc/login?" + urlencode({"next": nxt}), status_code=303)
        if not oidc.granted(con, row["app"], user["handle"]):
            db.audit(con, user["handle"], "oidc-refused", row["app"], "no grant")
            return _html(pages.oidc_stop(user, "You have no access to this app."), 403)
        code = oidc.issue_code(con, row, user["handle"], q)
    finally:
        con.close()
    return RedirectResponse(oidc.back(row["redirect_uri"], code=code, state=q.get("state")),
                            status_code=302)


@app.get("/_hmc/auth/verify/{app_name}")
def auth_verify(app_name: str, request: Request):
    """S7a Part C, scoped forwardAuth. Traefik sends the visitor's Cookie and X-Forwarded-*;
    the answer is 200 with the person in the app's header, a sign-in redirect, or 403.
    Only the hm_access cookie counts: hm_refresh never reaches /<app>/ (its path is /_hmc/),
    and rotating it here would set cookies on a response Traefik does not pass on. An
    expired session goes to /_hmc/login, which rotates it and comes straight back."""
    con = _con()
    try:
        row = registry.get(con, app_name)
        if not row or not row["auth_header"]:
            return PlainTextResponse("not a forwardAuth app", status_code=403)
        tok = request.cookies.get("hm_access")
        verdict, claims = (tokens.verify(tok, signer().jwks(), config.ORIGIN, int(time.time()))
                           if tok else ("none", None))
        user = accounts.active(con, claims["sub"]) if verdict == "valid" else None
        if not user:
            method = request.headers.get("x-forwarded-method", "GET")
            if method not in ("GET", "HEAD"):
                # a form post or a fetch cannot follow a sign-in page and come back intact
                return PlainTextResponse("sign in to HMC first", status_code=401)
            base = row["base_path"].rstrip("/")
            uri = request.headers.get("x-forwarded-uri", "")
            nxt = uri if (uri == base or uri.startswith(base + "/")) and _safe_next(uri) == uri \
                else base + "/"
            return RedirectResponse("/_hmc/login?" + urlencode({"next": nxt}), status_code=302)
        lvl = oidc.granted(con, app_name, user["handle"])
    finally:
        con.close()
    if not lvl:
        return _html(pages.oidc_stop(user, "You have no access to this app."), 403)
    return PlainTextResponse("", headers={row["auth_header"]: user["handle"],
                                          "X-Remote-Groups": lvl, "Cache-Control": "no-store"})


def _oidc_error(err, status: int = 400) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if err.error == "invalid_client":
        status, headers["WWW-Authenticate"] = 401, 'Basic realm="hmc"'
    if err.error == "invalid_token":
        status, headers["WWW-Authenticate"] = 401, 'Bearer error="invalid_token"'
    return JSONResponse({"error": err.error, "error_description": str(err)}, status_code=status,
                        headers=headers)


@app.post("/_hmc/oidc/token")
async def oidc_token(request: Request):
    form = dict(await request.form())
    con = _con()
    try:
        row = oidc.authenticate_client(con, request.headers.get("authorization"), form)
        out = oidc.redeem(con, row, form)
    except oidc.Refused as err:
        return _oidc_error(err)
    finally:
        con.close()
    return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@app.api_route("/_hmc/oidc/userinfo", methods=["GET", "POST"])
def oidc_userinfo(request: Request):
    con = _con()
    try:
        out = oidc.userinfo(con, request.headers.get("authorization"))
    except oidc.Refused as err:
        return _oidc_error(err)
    finally:
        con.close()
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/_hmc/login")
def login_form(request: Request):
    con = _con()
    try:
        if not accounts.has_admin(con):
            return RedirectResponse("/_hmc/setup", status_code=303)
        if _user(request, con):
            return RedirectResponse(_safe_next(request.query_params.get("next")), status_code=303)
        note = _demo_note(con)
    finally:
        con.close()
    body = pages.login(next_=_safe_next(request.query_params.get("next")),
                       passkey_rp=passkeys.offered(request.headers.get("host", "")), note=note)
    msg = _msg(request)
    if msg:
        h1 = f"<h1>{pages.e(i18n.t('login.title'))}</h1>"
        body = body.replace(h1, f'{h1}\n<p class="hmc-flash">{pages.e(msg)}</p>')
    return _html(body)


def _demo_note(con) -> str:
    """The sign-in page of a demo says whose accounts are open and when it is reset."""
    return pages.demo_login(demo.PEOPLE, demo.PASSWORD, demo.state()["next_reset"]) if demo.on(con) else ""


@app.post("/_hmc/login")
async def login_submit(request: Request):
    f = await _form(request)
    handle, pw, nxt = f.get("user", ""), f.get("passphrase", ""), _safe_next(f.get("next"))
    con = _con()
    try:
        wait = accounts.throttled(con, handle, _address(request))
        if wait:
            secs = max(1, int(wait + 0.999))
            return HTMLResponse(pages.login(i18n.t("login.throttled", s=secs), nxt, handle,
                                       passkeys.offered(request.headers.get("host", "")), _demo_note(con)),
                                status_code=429, headers={"Retry-After": str(secs)})
        user = accounts.authenticate(con, handle, pw, _address(request))
        if not user:
            metrics.signin_failed()
            return _html(pages.login(i18n.t("login.wrong"), nxt, handle,
                                       passkeys.offered(request.headers.get("host", "")), _demo_note(con)), 401)
        db.audit(con, user["handle"], "login", "web")
        out = _grant(con, user)
    finally:
        con.close()
    resp = RedirectResponse(nxt, status_code=303)
    _set_cookies(resp, out["access_token"], out["refresh_token"])
    return resp


@app.post("/_hmc/logout")
async def logout(request: Request):
    con = _con()
    try:
        accounts.revoke(con, request.cookies.get("hm_refresh", ""))
    finally:
        con.close()
    resp = RedirectResponse("/_hmc/login", status_code=303)
    _clear_cookies(resp)
    return resp


def _account_page(request: Request, con, user, flash: str = "", error: str = "", status: int = 200):
    """Account, with the Passkeys fold only where passkeys can work here (HMC#337)."""
    rp = passkeys.offered(request.headers.get("host", ""))
    fold = pages.passkeys_fold(rp, passkeys.rows(con, user["handle"]), bool(user["passkeys_off"])) if rp else ""
    return _html(pages.account(user, flash, error, fold, profile.read(con, user["handle"]),
                               pages.routing_card(instances.choices(con, user["handle"]))
                               + _asks_card(con, user["handle"])), status)


def _asks_card(con, handle: str) -> str:
    names = {r["app"]: r["label"] or r["name"] or r["app"] for r in registry.all_apps(con)}
    return pages.instance_requests_card([(p, names.get(p, p)) for p in instreq.products(con)],
                                        instreq.mine(con, handle))


@app.post("/_hmc/account/instances")
async def account_instances(request: Request):
    """Account's Ask for an app (HMC#670): a request an admin installs or refuses."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        _, problem = instreq.create(con, user["handle"], f.get("product", ""), f.get("name", ""),
                                    f.get("display", ""), f.get("note", ""))
        if problem:
            return _account_page(request, con, user, error=problem, status=400)
        return RedirectResponse("/_hmc/account?m=asked", status_code=303)
    finally:
        con.close()


def _choose_instances(con, handle: str, body: dict) -> str | None:
    """{product: app} from Account's "Where your items go"; the first refusal, else None."""
    for product, app_ in body.items():
        problem = instances.choose(con, handle, product, app_ if isinstance(app_, str) else "")
        if problem:
            return problem
    return None


@app.post("/_hmc/account/routing")
async def account_routing(request: Request):
    """Account's "Where your items go" (HMC#670 phase 3): a product's instance, per person."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        offered = {c["product"] for c in instances.choices(con, user["handle"])}
        problem = _choose_instances(con, user["handle"], {k: v for k, v in f.items() if k in offered})
        if problem:
            return _account_page(request, con, user, error=problem, status=400)
        return RedirectResponse("/_hmc/account?m=routed", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/api/account/routing")
def api_account_routing(request: Request):
    """{product: app}: the instance each product's routed items go to, where the person opens several."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        return early or {c["product"]: c["app"] for c in instances.choices(con, user["handle"])}
    finally:
        con.close()


@app.put("/_hmc/api/account/routing")
async def api_account_routing_put(request: Request):
    """{product: app}: 200 with the choices now, or 400 {error} with nothing past the refusal saved."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        problem = _choose_instances(con, user["handle"], body)
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        return {c["product"]: c["app"] for c in instances.choices(con, user["handle"])}
    finally:
        con.close()


@app.get("/_hmc/api/account/instances")
def api_account_instances(request: Request):
    """Account › Ask for an app as a menu resource: the person's requests and their state."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return {"items": [{"id": str(r["id"]), "title": r["name"],
                           "facts": {"app": r["product"], "display name": r["display"], "state": r["state"]}}
                          for r in instreq.mine(con, user["handle"])]}
    finally:
        con.close()


@app.post("/_hmc/api/account/instances")
async def api_account_instances_create(request: Request):
    """{product, name, display?, note?}: 201 {id}, or 400 {error}."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        text = {k: body.get(k) if isinstance(body.get(k), str) else "" for k in ("product", "name", "display", "note")}
        rid, problem = instreq.create(con, user["handle"], text["product"], text["name"], text["display"], text["note"])
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        return JSONResponse({"id": str(rid)}, status_code=201)
    finally:
        con.close()


# --- Send to (HMC#670 phase 4): items of one instance copied into another on the recipient's accept.

def _send_items(con, handle: str, uris: list[str]) -> list[dict]:
    """The uris the person can see, with their labels; an unseen one is left out."""
    out = []
    for u in list(dict.fromkeys(uris))[:sendto.MAX]:
        st, b = routing.resolve(con, _issue, handle, u)
        if st == 200:
            out.append({"uri": u, "label": b["label"]})
    return out


@app.get("/_hmc/send/new")
def send_new(request: Request):
    """The Send to form for `?uri=` items of one instance; an app links here with the picked items."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        uris = request.query_params.getlist("uri")
        m = routing.URI.match(uris[0]) if uris else None
        items = _send_items(con, user["handle"], uris) if m else []
        return _html(pages.send_new(user, items, sendto.targets(con, m.group(1)) if m else []))
    finally:
        con.close()


@app.post("/_hmc/send")
async def send_create(request: Request):
    form = await request.form()
    uris = [v for v in form.getlist("uri") if isinstance(v, str)]
    to, note = (v if isinstance(v, str) else "" for v in (form.get("to") or "", form.get("note") or ""))

    def work():                     # the apps are called, so off the loop and on one connection
        con = _con()
        try:
            user, early = _page_user(request, con)
            if early:
                return early
            s, problem = sendto.create(con, _issue, user["handle"], uris, to, note)
            if problem:
                m = routing.URI.match(uris[0]) if uris else None
                items = _send_items(con, user["handle"], uris) if m else []
                return _html(pages.send_new(user, items, sendto.targets(con, m.group(1)) if m else [], problem), 400)
            return RedirectResponse(f"/_hmc/send/{s['id']}" + ("?m=sent" if s["state"] == "open" else ""),
                                    status_code=303)
        finally:
            con.close()
    return await asyncio.to_thread(work)


@app.get("/_hmc/send/{sid}")
def send_page(request: Request, sid: str):
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        s = sendto.get(con, sid)
        if not s or not sendto.visible(con, s, user["handle"]):
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
        return _html(pages.send_view(user, sendto.view(con, s, user["handle"]), _msg(request)))
    finally:
        con.close()


def _send_act(con, handle: str, sid: str, action: str):
    """accept, refuse or cancel: the send, or None when this person cannot do that to it now."""
    if action == "accept":
        return sendto.accept(con, _issue, sid, handle)
    if action == "refuse":
        return sendto.refuse(con, sid, handle)
    if action == "cancel":
        return sendto.cancel(con, sid, handle)
    return None


@app.post("/_hmc/send/{sid}")
async def send_decide(request: Request, sid: str):
    f = await _form(request)

    def work():
        con = _con()
        try:
            user, early = _page_user(request, con)
            if early:
                return early
            _send_act(con, user["handle"], sid, f.get("action", ""))
            return RedirectResponse(f"/_hmc/send/{sid}", status_code=303)
        finally:
            con.close()
    return await asyncio.to_thread(work)


@app.get("/_hmc/api/sends")
def api_sends(request: Request):
    """{items: [send]}: the person's sends, both ways, newest first."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        return early or {"items": [sendto.view(con, s, user["handle"]) for s in sendto.mine(con, user["handle"])]}
    finally:
        con.close()


@app.get("/_hmc/api/sends/targets")
def api_send_targets(request: Request):
    """[{app, label}]: where items of `?uri=`'s instance can be sent; [] for an app the person cannot open."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        m = routing.URI.match(request.query_params.get("uri") or "")
        row = registry.get(con, m.group(1)) if m else None
        if not row or not routing.reachable(con, row, user["handle"]) or not routing.route(row, "file"):
            return []
        return sendto.targets(con, row["app"])
    finally:
        con.close()


@app.post("/_hmc/api/sends")
async def api_sends_create(request: Request):
    """{uris, to, note?}: 201 the send (accepted at once when the sender takes it in), or 400 {error}."""
    body, early = await _json_body(request)
    if early:
        return early

    def work():
        con = _con()
        try:
            user, early = _routing_user(request, con)
            if early:
                return early
            note = body.get("note") if isinstance(body.get("note"), str) else ""
            to = body.get("to") if isinstance(body.get("to"), str) else ""
            s, problem = sendto.create(con, _issue, user["handle"], body.get("uris"), to, note)
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
            return JSONResponse(sendto.view(con, s, user["handle"]), status_code=201)
        finally:
            con.close()
    return await asyncio.to_thread(work)


@app.get("/_hmc/api/sends/{sid}")
def api_send(request: Request, sid: str):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        s = sendto.get(con, sid)
        if not s or not sendto.visible(con, s, user["handle"]):
            return _not_found()
        return sendto.view(con, s, user["handle"])
    finally:
        con.close()


@app.post("/_hmc/api/sends/{sid}")
async def api_send_decide(request: Request, sid: str):
    """{action: accept|refuse|cancel}: 200 the send, 404 unseen, 409 not this person's to do now."""
    body, early = await _json_body(request)
    if early:
        return early

    def work():
        con = _con()
        try:
            user, early = _routing_user(request, con)
            if early:
                return early
            s = sendto.get(con, sid)
            if not s or not sendto.visible(con, s, user["handle"]):
                return _not_found()
            done = _send_act(con, user["handle"], sid, body.get("action") or "")
            if not done:
                return JSONResponse({"error": f"cannot {body.get('action')} a send that is {s['state']}"}, status_code=409)
            return sendto.view(con, done, user["handle"])
        finally:
            con.close()
    return await asyncio.to_thread(work)


@app.get("/_hmc/account")
def account(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con)
        return early or _account_page(request, con, user, _msg(request))
    finally:
        con.close()


@app.get("/_hmc/info")
def info(request: Request):
    """Info in the account menu (contract 1.57): HMC's version and each of the person's apps'."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        return early or _html(pages.info(user, config.VERSION, _visible_apps(con, user["handle"])))
    finally:
        con.close()


@app.post("/_hmc/account")
async def account_submit(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if f.get("action") == "email":
            problem = accounts.update(con, user["handle"], user["handle"], email=f.get("email", ""))
            if problem:
                return _account_page(request, con, user, error=problem, status=400)
            return RedirectResponse("/_hmc/account?m=email", status_code=303)
        if f.get("action") == "style":
            problem = iconset.put(con, user["handle"], f.get("style"))
            if problem:
                return _account_page(request, con, user, error=problem, status=400)
            # Back to the page the menu was opened on: HMC's own pages only, never another address.
            back = f.get("back", "")
            here = re.fullmatch(r"/_hmc/[A-Za-z0-9/_.~-]*", back) and ".." not in back
            return RedirectResponse(back if here else "/_hmc/account?m=style", status_code=303)
        if f.get("action") == "profile":
            changes, problem = profile.form_changes(f)
            problem = problem or profile.write(con, user["handle"], user["handle"], changes)
            if problem:
                return _account_page(request, con, user, error=problem, status=400)
            return RedirectResponse("/_hmc/account?m=profile", status_code=303)
        problem = accounts.change_own(con, user["handle"], f.get("current", ""), f.get("new", ""))
        if problem:
            return _account_page(request, con, user, error=problem, status=400)
        # The epoch moved, so this device's refresh token died with the rest;
        # hand it a fresh pair so changing a passphrase does not sign you out.
        out = _grant(con, accounts.active(con, user["handle"]))
    finally:
        con.close()
    resp = RedirectResponse("/_hmc/account?m=changed", status_code=303)
    _set_cookies(resp, out["access_token"], out["refresh_token"])
    return resp


# --- Passkeys (HMC#337, passkeys.py, docs/architecture.md) ------------------------

def _pk_set_challenge(resp: Response, cid: str) -> None:
    resp.set_cookie(passkeys.COOKIE, cid, max_age=int(passkeys.CHALLENGE_TTL), path="/_hmc/passkeys/",
                    httponly=True, secure=not config.INSECURE_COOKIE, samesite="strict")


def _pk_ceremony(request: Request, con) -> tuple[str, str] | None:
    """(RP ID, origin) when this request may run a ceremony: an RP ID is set and the request's
    own Origin is this host, https (or localhost) and under the RP ID. Anything else is not
    offered, so the routes answer 404 as if they did not exist."""
    rp = passkeys.rp_id()
    origin = request.headers.get("origin")
    if not passkeys.origin_ok(origin, request.headers.get("host", ""), rp):
        return None
    return rp, origin


async def _pk_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@app.post("/_hmc/passkeys/register/begin")
async def passkey_register_begin(request: Request):
    con = _con()
    try:
        user = _user(request, con)
        if not user:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        gate = _pk_ceremony(request, con)
        if not gate:
            return _not_found()
        try:
            cid, opts = passkeys.register_begin(con, user, gate[0])
        except passkeys.Refused as err:
            return JSONResponse(err.body(), status_code=err.status)
    finally:
        con.close()
    resp = JSONResponse(opts)
    _pk_set_challenge(resp, cid)
    return resp


@app.post("/_hmc/passkeys/register/finish")
async def passkey_register_finish(request: Request):
    body = await _pk_body(request)
    con = _con()
    try:
        user = _user(request, con)
        if not user:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        gate = _pk_ceremony(request, con)
        if not gate:
            return _not_found()
        try:
            passkeys.register_finish(con, user, gate[0], gate[1], request.cookies.get(passkeys.COOKIE),
                                     body.get("credential") if isinstance(body.get("credential"), dict) else {},
                                     body.get("nickname"))
        except passkeys.Refused as err:
            return JSONResponse(err.body(), status_code=err.status)
    finally:
        con.close()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(passkeys.COOKIE, path="/_hmc/passkeys/")
    return resp


@app.post("/_hmc/passkeys/login/begin")
async def passkey_login_begin(request: Request):
    con = _con()
    try:
        gate = _pk_ceremony(request, con)
    finally:
        con.close()
    if not gate:
        return _not_found()
    cid, opts = passkeys.login_begin(gate[0])
    resp = JSONResponse(opts)
    _pk_set_challenge(resp, cid)
    return resp


@app.post("/_hmc/passkeys/login/finish")
async def passkey_login_finish(request: Request):
    body = await _pk_body(request)
    con = _con()
    try:
        gate = _pk_ceremony(request, con)
        if not gate:
            return _not_found()
        try:
            user = passkeys.login_finish(con, gate[0], gate[1], request.cookies.get(passkeys.COOKIE),
                                         body.get("credential") if isinstance(body.get("credential"), dict) else {},
                                         _address(request))
        except passkeys.Refused as err:
            metrics.signin_failed()
            headers = {"Retry-After": "1"} if err.status == 429 else {}
            return JSONResponse(err.body(), status_code=err.status, headers=headers)
        out = _grant(con, user)
    finally:
        con.close()
    resp = JSONResponse({"next": _safe_next(body.get("next") if isinstance(body.get("next"), str) else None)})
    _set_cookies(resp, out["access_token"], out["refresh_token"])
    resp.delete_cookie(passkeys.COOKIE, path="/_hmc/passkeys/")
    return resp


@app.post("/_hmc/passkeys/{pid}/rename")
async def passkey_rename(pid: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not passkeys.offered(request.headers.get("host", "")):
            return _not_found()
        if not passkeys.rename(con, user["handle"], pid, f.get("nickname", "")):
            return _account_page(request, con, user, error="Give the passkey a name.", status=400)
        return RedirectResponse("/_hmc/account?m=pk-renamed", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/passkeys/{pid}/delete")
async def passkey_delete(pid: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not passkeys.offered(request.headers.get("host", "")):
            return _not_found()
        if not passkeys.remove(con, user["handle"], user["handle"], pid):
            return _not_found()
        # The epoch moved, so this device's refresh token died with the rest; hand it a
        # fresh pair so removing a passkey does not sign you out here (as changing a passphrase).
        out = _grant(con, accounts.active(con, user["handle"]))
    finally:
        con.close()
    resp = RedirectResponse("/_hmc/account?m=pk-removed", status_code=303)
    _set_cookies(resp, out["access_token"], out["refresh_token"])
    return resp


# --- The native apps' sign-in (docs/architecture.md, hmobile#182) ------------

@app.get("/_hmc/app/signin")
def app_signin(request: Request):
    """A. The web sign-in hand-off: HMC's own sign-in page (passkey or passphrase), then a
    one-time code to the app's URL scheme. A bad request never redirects."""
    q = dict(request.query_params)
    try:
        uri = appsignin.check(q)
    except appsignin.Refused as err:
        return _html(pages.oidc_stop(None, f"This sign-in request is not valid: {err}."), 400)
    con = _con()
    try:
        user = _user(request, con)
        if not user:
            nxt = request.url.path + "?" + request.url.query
            return RedirectResponse("/_hmc/login?" + urlencode({"next": nxt}), status_code=303)
        code = appsignin.issue(user["handle"], q)
        db.audit(con, user["handle"], "app-signin", uri)
    finally:
        con.close()
    return RedirectResponse(oidc.back(uri, code=code, state=q.get("state") or ""), status_code=302)


@app.post("/_hmc/api/login/code")
async def api_login_code(request: Request):
    body = await _pk_body(request)
    try:
        handle = appsignin.redeem(str(body.get("code") or ""), str(body.get("code_verifier") or ""),
                                  str(body.get("redirect_uri") or ""))
    except appsignin.Refused as err:
        return JSONResponse({"error": str(err)}, status_code=400)
    con = _con()
    try:
        user = accounts.active(con, handle)
        if not user:
            return JSONResponse({"error": "invalid credentials"}, status_code=401)
        db.audit(con, user["handle"], "login", "app")
        out = _grant(con, user)
    finally:
        con.close()
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _native_rp() -> tuple[str, str] | None:
    """B. (RP ID, expected origin) for a native ceremony: iOS writes `https://<rp id>` into
    clientDataJSON. None when passkeys are off, and the routes answer 404."""
    rp = passkeys.rp_id()
    return (rp, f"https://{rp}") if rp else None


def _bearer_user(request: Request, con):
    """The person named by the Authorization header only. A cookie does not count, so no page
    can drive the native passkey routes for someone (they carry no CSRF token)."""
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return None
    verdict, claims = tokens.verify(header[7:], signer().jwks(), config.ORIGIN, int(time.time()))
    return accounts.active(con, claims["sub"]) if verdict == "valid" else None


def _native_gate(request: Request, con):
    """(user, (rp, origin), None) or (None, None, the early answer)."""
    user = _bearer_user(request, con)
    if not user:
        return None, None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    gate = _native_rp()
    if not gate:
        return None, None, _not_found()
    return user, gate, None


@app.post("/_hmc/api/passkeys/login/begin")
async def api_passkey_login_begin(request: Request):
    gate = _native_rp()
    if not gate:
        return _not_found()
    cid, opts = passkeys.login_begin(gate[0])
    return JSONResponse({"challenge_id": cid, "options": opts}, headers={"Cache-Control": "no-store"})


@app.post("/_hmc/api/passkeys/login/finish")
async def api_passkey_login_finish(request: Request):
    body = await _pk_body(request)
    gate = _native_rp()
    if not gate:
        return _not_found()
    con = _con()
    try:
        try:
            user = passkeys.login_finish(con, gate[0], gate[1], str(body.get("challenge_id") or ""),
                                         body.get("credential") if isinstance(body.get("credential"), dict) else {},
                                         _address(request))
        except passkeys.Refused as err:
            metrics.signin_failed()
            headers = {"Retry-After": "1"} if err.status == 429 else {}
            return JSONResponse(err.body(), status_code=err.status, headers=headers)
        out = _grant(con, user)
    finally:
        con.close()
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/_hmc/api/passkeys")
def api_passkeys(request: Request):
    con = _con()
    try:
        user, gate, early = _native_gate(request, con)
        if early:
            return early
        rows = [{"id": r["id"], "nickname": r["nickname"], "created": r["created"], "last_used": r["last_used"]}
                for r in passkeys.rows(con, user["handle"])]
    finally:
        con.close()
    return {"rp_id": gate[0], "allowed": not user["passkeys_off"], "passkeys": rows}


@app.post("/_hmc/api/passkeys/register/begin")
async def api_passkey_register_begin(request: Request):
    con = _con()
    try:
        user, gate, early = _native_gate(request, con)
        if early:
            return early
        try:
            cid, opts = passkeys.register_begin(con, user, gate[0])
        except passkeys.Refused as err:
            return JSONResponse(err.body(), status_code=err.status)
    finally:
        con.close()
    return JSONResponse({"challenge_id": cid, "options": opts}, headers={"Cache-Control": "no-store"})


@app.post("/_hmc/api/passkeys/register/finish")
async def api_passkey_register_finish(request: Request):
    body = await _pk_body(request)
    con = _con()
    try:
        user, gate, early = _native_gate(request, con)
        if early:
            return early
        try:
            pid = passkeys.register_finish(con, user, gate[0], gate[1], str(body.get("challenge_id") or ""),
                                           body.get("credential") if isinstance(body.get("credential"), dict) else {},
                                           body.get("nickname"))
        except passkeys.Refused as err:
            return JSONResponse(err.body(), status_code=err.status)
    finally:
        con.close()
    return {"id": pid}


@app.post("/_hmc/api/passkeys/{pid}/rename")
async def api_passkey_rename(pid: str, request: Request):
    body = await _pk_body(request)
    con = _con()
    try:
        user, _, early = _native_gate(request, con)
        if early:
            return early
        if not passkeys.rename(con, user["handle"], pid, str(body.get("nickname") or "")):
            return _not_found()
    finally:
        con.close()
    return Response(status_code=204)


@app.post("/_hmc/api/passkeys/{pid}/delete")
async def api_passkey_delete(pid: str, request: Request):
    """The epoch moves, so this device's refresh token dies with the rest: the answer carries a
    fresh pair, as the web route does, so removing a passkey does not sign this device out."""
    con = _con()
    try:
        user, _, early = _native_gate(request, con)
        if early:
            return early
        if not passkeys.remove(con, user["handle"], user["handle"], pid):
            return _not_found()
        out = _grant(con, accounts.active(con, user["handle"]))
    finally:
        con.close()
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/.well-known/apple-app-site-association")
def apple_app_site_association():
    """C. Lets the listed iOS apps use the passkey domain natively. Counts only where the RP ID's
    own host serves it, so the apex must route this path to HMC (an ops step)."""
    ids = [i for i in settings.get("auth.apple_app_ids").split(",") if i]
    if not ids or not passkeys.rp_id():
        return PlainTextResponse("not found", status_code=404)
    return JSONResponse({"webcredentials": {"apps": ids}})


# --- Routing (S5, HMC#10, routing.py; contract 1.8) ------------------------------

def _routing_user(request: Request, con, admin: bool = False):
    user = _user(request, con)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    if admin and not user["is_admin"]:
        return None, _not_found()
    return user, None


def _picks(raw) -> list[dict]:
    """`targets`: a JSON list of {app, hint?, into?}, or "app[:hint],..." from a plain form."""
    if isinstance(raw, list):
        items = raw
    else:
        text = (raw or "").strip()
        try:
            items = json.loads(text) if text.startswith("[") else [
                dict(zip(("app", "hint"), t.strip().split(":", 1))) for t in text.split(",") if t.strip()]
        except ValueError:
            return []
    return [{"app": str(t.get("app")), "hint": t.get("hint") or None,
             **({"into": t["into"]} if "into" in t else {})} for t in items if isinstance(t, dict) and t.get("app")]


def _targets_arg(raw) -> list[dict] | str:
    """`targets` as sent: the string "auto" lets HMC choose (contract 1.9), anything else is picks."""
    return "auto" if isinstance(raw, str) and raw.strip() == "auto" else _picks(raw)


# HMC#506 (operator go, 2026-11-28): a scan to HMFin waited 40-73 s behind the phone's photo backup.
# Every delivery ran on the loop's one default executor (10 threads on homesrv); HMFoto's ingest held
# each photo's thread for seconds, and ten photos at once left the scan queued FIFO behind them. Now
# each destination has its own few threads: a slow app queues only its own files.
LANE_WORKERS = 4
_lanes: dict[str, concurrent.futures.ThreadPoolExecutor] = {}
_lanes_lock = threading.Lock()


def _lane(picks: list[dict] | str) -> concurrent.futures.ThreadPoolExecutor:
    """The delivery threads of the destination: one lane per app (per set of apps for a copy to
    several, one for auto-routing, which picks its apps inside)."""
    key = "auto" if picks == "auto" else ",".join(sorted({p["app"] for p in picks}))
    with _lanes_lock:
        if key not in _lanes:
            _lanes[key] = concurrent.futures.ThreadPoolExecutor(LANE_WORKERS, thread_name_prefix=f"deliver-{key}"[:40])
        return _lanes[key]


async def _deliver(handle: str, sid: str, picks: list[dict] | str,
                   stamps: dict | None = None) -> tuple[list[int] | None, str]:
    return await asyncio.get_running_loop().run_in_executor(_lane(picks), _send_checked, handle, sid, picks, stamps)


def _stamp(stamps: dict | None, stage: str) -> None:
    """One stage of an ingest, in ms since the request reached HMC (HMC#506)."""
    if stamps is not None:
        stamps[stage] = round((time.monotonic() - stamps["t0"]) * 1000)


def _spool_in_thread(handle: str, filename: str, mime: str, fileobj, limit: int):
    con = _con()
    try:
        return routing.spool_file(con, handle, filename, mime, fileobj, limit=limit)
    finally:
        con.close()


async def _spool(handle: str, filename: str, mime: str, fileobj, limit: int):
    """`routing.spool_file` off the event loop (HMC#506): copying and hashing a 2.4 MB photo held
    every other request of HMC while it ran. Its own connection: sqlite3 objects stay in their thread."""
    return await asyncio.to_thread(_spool_in_thread, handle, filename, mime, fileobj, limit)


def _send_checked(handle: str, sid: str, picks: list[dict] | str,
                  stamps: dict | None = None) -> tuple[list[int] | None, str]:
    """Only apps this person may send this type to; anything else is refused whole. Runs in a
    worker thread, so it opens its own connection (sqlite3 objects stay in their thread).
    stamps: the ingest's stage times (HMC#506); the delivery's are added and stored on its receipts."""
    _stamp(stamps, "start")
    con = _con()
    try:
        ids, err = _send_checked_on(con, handle, sid, picks)
        _stamp(stamps, "end")
        if ids and stamps is not None:
            timing = json.dumps({k: v for k, v in stamps.items() if k != "t0"})
            con.execute(f"UPDATE receipts SET timing=? WHERE id IN ({','.join('?' * len(ids))})", (timing, *ids))
        return ids, err
    finally:
        con.close()


def _send_checked_on(con, handle: str, sid: str, picks: list[dict] | str) -> tuple[list[int] | None, str]:
    sp = con.execute("SELECT * FROM ingest_spool WHERE id=? AND handle=?", (sid, handle)).fetchone()
    if not sp:
        return None, "no such upload"
    if picks != "auto" and any(p["app"] == routing.DIAG for p in picks):
        # HMC#265: built in, no app behind it; named alone so a report never rides with a photo.
        if len(picks) > 1:
            return None, f"{routing.DIAG} is sent on its own"
        return routing.send_diag(con, handle, sid), ""
    if picks == "auto":
        picks = routing.auto_picks(con, handle, sp["filename"], sp["mime"], routing.head_of(routing.spool_dir() / sid))
        if not picks:
            return None, f"no app takes {sp['mime']}"
    allowed = {t["app"]: t for t in routing.targets(con, handle, sp["mime"])}
    bad = [p["app"] for p in picks if p["app"] not in allowed or (p["hint"] and p["hint"] not in allowed[p["app"]]["hints"])
           or not routing.into_ok(p["app"], p.get("into"), allowed[p["app"]].get("into", []))
           or (allowed[p["app"]].get("into_only") and not p.get("into"))]
    if not picks or bad:
        return None, f"cannot send to {', '.join(bad)}" if bad else "no targets"
    ids = routing.send(con, _issue, handle, sid, picks)
    routing.poll_events(con, _issue, [registry.get(con, p["app"]) for p in picks])
    return ids, ""


def _receipt_rows(con, ids: list[int]) -> list[dict]:
    return [routing.receipt_view(r) for r in con.execute(
        f"SELECT * FROM receipts WHERE id IN ({','.join('?' * len(ids))}) OR parent IN ({','.join('?' * len(ids))}) "
        "ORDER BY id", (*ids, *ids))] if ids else []


@app.post("/_hmc/api/ingest")
async def api_ingest(request: Request):
    """One file, multipart. With `targets` it is sent at once; without, it is spooled and the
    preselected targets come back for the person to confirm (`.../ingest/<spool>/send`)."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return await _ingest_as(request, con, user["handle"])
    finally:
        con.close()


async def _ingest_as(request: Request, con, handle: str, sources: list[str] | None = None):
    """`ingest` for a person, or for a task (contract 1.37): then `targets` is required, explicit,
    and names only the task's sources, checked before anything is spooled."""
    stamps = {"t0": time.monotonic()}
    limit = routing.max_bytes()
    if int(request.headers.get("content-length") or 0) > limit + 65536:
        return JSONResponse({"error": f"over HMC's upload limit of {limit // 1048576} MB"}, status_code=413)
    form = await request.form()
    _stamp(stamps, "body")
    f = form.get("file")
    if f is None or isinstance(f, str):
        return JSONResponse({"error": "no file"}, status_code=400)
    if sources is not None:
        picks = _targets_arg(form.get("targets")) if form.get("targets") is not None else None
        if not picks or picks == "auto" or any(p["app"] not in sources for p in picks):
            return JSONResponse({"error": "targets: an explicit list, each a source of the task"}, status_code=400)
    mime = (f.content_type or "application/octet-stream").split(";")[0].strip().lower()
    source = form.get("source")
    if routing.source_error(source):
        return JSONResponse({"error": routing.source_error(source)}, status_code=400)
    taken = form.get("taken")
    if routing.taken_error(taken):
        return JSONResponse({"error": routing.taken_error(taken)}, status_code=400)
    meta = {k: form.get(k) for k in ("place", "overwrite", "overwrite_manual")}
    bad = routing.place_error(meta["place"]) or routing.overwrite_error(meta["overwrite"], meta["overwrite_manual"])
    if bad:
        return JSONResponse({"error": bad}, status_code=400)
    # to disk in 1 MB steps, never whole in memory (routing.multipart_file says why)
    sp = await _spool(handle, f.filename or "upload", mime, f.file, limit)
    if sp is None:
        return JSONResponse({"error": f"over HMC's upload limit of {limit // 1048576} MB"}, status_code=413)
    _stamp(stamps, "spooled")
    _spool_fields(con, sp["id"], source, taken, meta)
    raw = form.get("targets")
    if raw is None:
        return _spooled_answer(con, handle, sp)
    ids, err = await _deliver(handle, sp["id"], _targets_arg(raw), stamps)
    if ids is None:
        return JSONResponse({"error": err, "spool": sp["id"]}, status_code=400)
    return {"receipts": _receipt_rows(con, ids)}


def _spool_fields(con, sid: str, source, taken, meta: dict) -> None:
    """The sender's own fields of an ingest (1.11 source, 1.55 taken, 1.56 place/overwrite)."""
    if source is not None:
        con.execute("UPDATE ingest_spool SET source=? WHERE id=?", (source, sid))
    if taken is not None:
        con.execute("UPDATE ingest_spool SET taken=? WHERE id=?", (taken, sid))
    if any(v is not None for v in meta.values()):
        con.execute("UPDATE ingest_spool SET place=?, overwrite=?, overwrite_manual=? WHERE id=?",
                    (meta["place"], meta["overwrite"], meta["overwrite_manual"], sid))


def _spooled_answer(con, handle: str, sp) -> JSONResponse:
    """POST ingest's 201 without `targets`: the spool and what HMC would preselect."""
    head = routing.head_of(routing.spool_dir() / sp["id"])
    return JSONResponse({"spool": sp["id"], "sha256": sp["sha256"],
                         "preselected": routing.preselect(con, handle, sp["filename"], sp["mime"], head),
                         "targets": routing.targets(con, handle, sp["mime"]),
                         "automatic": routing.auto_picks(con, handle, sp["filename"], sp["mime"], head)},
                        status_code=201)


# --- uploads in parts (contract 1.59, hmkit#493; routing.part_bytes says why) ---------------
@app.post("/_hmc/api/ingest/uploads")
async def api_upload_start(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        b, early = await _json_body(request)
        if early:
            return early
        bad = routing.upload_start_error(b)
        if bad:
            return JSONResponse({"error": bad}, status_code=400)
        limit = routing.max_bytes()
        if b["bytes"] > limit:
            return JSONResponse({"error": f"over HMC's upload limit of {limit // 1048576} MB"}, status_code=413)
        u = routing.upload_start(con, user["handle"], b)
        v = routing.upload_view(u)
        return JSONResponse({"upload": u["id"], "part_bytes": u["part_bytes"], "expires": v["expires"]}, status_code=201)
    finally:
        con.close()


@app.put("/_hmc/api/ingest/uploads/{uid}/parts/{n}")
async def api_upload_part(request: Request, uid: str, n: str):
    """One part, streamed to disk 1 MB at a time (the pod's memory is no place for 64 MiB), then
    renamed over any earlier copy, so a part sent again replaces it whole or not at all."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        u = routing.upload_get(con, user["handle"], uid)
        if not u:
            return JSONResponse({"error": "no such upload"}, status_code=404)
    finally:
        con.close()
    count = routing.part_count(u)
    if not n.isdigit() or int(n) >= count or (len(n) > 1 and n[0] == "0"):
        return JSONResponse({"error": f"part: 0..{count - 1}"}, status_code=400)
    i, want = int(n), routing.part_len(u, int(n))
    if int(request.headers.get("content-length") or want) != want:
        return JSONResponse({"error": f"part {i} is {want} bytes"}, status_code=400)
    d = routing.parts_dir(uid)
    tmp, size = d / f".{i}.{secrets.token_hex(4)}", 0
    try:
        with open(tmp, "wb") as out:
            async for block in request.stream():
                size += len(block)
                if size > want:
                    break
                out.write(block)
        if size != want:
            tmp.unlink(missing_ok=True)
            return JSONResponse({"error": f"part {i} is {want} bytes"}, status_code=400)
        os.replace(tmp, d / str(i))
    except FileNotFoundError:           # dropped (expired, deleted, completed) while it came in
        tmp.unlink(missing_ok=True)
        return JSONResponse({"error": "no such upload"}, status_code=404)
    return Response(status_code=204)


@app.get("/_hmc/api/ingest/uploads/{uid}")
def api_upload_status(request: Request, uid: str):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        u = routing.upload_get(con, user["handle"], uid)
        if not u:
            return JSONResponse({"error": "no such upload"}, status_code=404)
        return routing.upload_view(u)
    finally:
        con.close()


@app.post("/_hmc/api/ingest/uploads/{uid}/complete")
async def api_upload_complete(request: Request, uid: str):
    """The parts joined into a spool file, then the same ingest as one POST ingest. A sha256 that
    differs consumes the upload (some part is wrong, the client cannot tell which); a refusal of
    ingest's own fields keeps it, so the client corrects them without sending it all again."""
    stamps = {"t0": time.monotonic()}
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        handle = user["handle"]
        u = routing.upload_get(con, handle, uid)
        if not u:
            return JSONResponse({"error": "no such upload"}, status_code=404)
        b, early = await _json_body(request)
        if early:
            return early
        have = set(routing.received(u))
        missing = [i for i in range(routing.part_count(u)) if i not in have]
        if missing:
            return JSONResponse({"error": "parts missing", "missing": missing}, status_code=409)
        source, taken = b.get("source"), b.get("taken")
        meta = {k: b.get(k) for k in ("place", "overwrite", "overwrite_manual")}
        bad = (routing.source_error(source) or routing.taken_error(taken) or routing.place_error(meta["place"])
               or routing.overwrite_error(meta["overwrite"], meta["overwrite_manual"]))
        if bad:
            return JSONResponse({"error": bad}, status_code=400)
        sp = await _spool(handle, u["filename"], u["mime"], routing.upload_join(u), u["bytes"])
        _stamp(stamps, "spooled")
        if sp is None or sp["size"] != u["bytes"] or sp["sha256"] != u["sha256"]:
            if sp is not None:
                routing.discard(con, handle, sp["id"])
            routing.upload_drop(con, uid)
            return JSONResponse({"error": "sha256 differs"}, status_code=400)
        _spool_fields(con, sp["id"], source, taken, meta)
        if "targets" not in b:
            routing.upload_drop(con, uid)
            return _spooled_answer(con, handle, sp)
        ids, err = await _deliver(handle, sp["id"], _targets_arg(b["targets"]), stamps)
        if ids is None:
            routing.discard(con, handle, sp["id"])
            return JSONResponse({"error": err}, status_code=400)
        routing.upload_drop(con, uid)
        return {"receipts": _receipt_rows(con, ids)}
    finally:
        con.close()


@app.delete("/_hmc/api/ingest/uploads/{uid}")
def api_upload_cancel(request: Request, uid: str):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not routing.upload_get(con, user["handle"], uid):
            return JSONResponse({"error": "no such upload"}, status_code=404)
        routing.upload_drop(con, uid)
        return Response(status_code=204)
    finally:
        con.close()


@app.post("/_hmc/api/ingest/{sid}/send")
async def api_ingest_send(request: Request, sid: str):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        try:
            body = await request.json()
        except ValueError:
            body = {}
        ids, err = await _deliver(user["handle"], sid,
                                           _targets_arg((body or {}).get("targets") if isinstance(body, dict) else None))
        if ids is None:
            return JSONResponse({"error": err}, status_code=404 if err == "no such upload" else 400)
        return {"receipts": _receipt_rows(con, ids)}
    finally:
        con.close()


@app.delete("/_hmc/api/ingest/{sid}")
def api_ingest_discard(request: Request, sid: str):
    """The send table's file left unticked: deleted now, as the plain form does on Send."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not routing.discard(con, user["handle"], sid):
            return JSONResponse({"error": "no such upload"}, status_code=404)
        return Response(status_code=204)
    finally:
        con.close()


@app.get("/_hmc/upload/{sid}/thumb")
def upload_thumb(request: Request, sid: str):
    """A spooled picture for its own person's send table, only as a type a browser draws as an
    image (pages.THUMB_MIME, never SVG); anyone else's, or anything else, is not found."""
    con = _con()
    try:
        user = _user(request, con)
        sp = con.execute("SELECT * FROM ingest_spool WHERE id=? AND handle=?",
                         (sid, user["handle"])).fetchone() if user else None
        path = routing.spool_dir() / sid if sp else None
        if not sp or sp["mime"] not in pages.THUMB_MIME or not path.is_file():
            return _not_found()
        return FileResponse(path, media_type=sp["mime"], headers={
            "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox"})
    finally:
        con.close()


@app.get("/_hmc/api/receipts")
def api_receipts(request: Request):
    """Own receipts; an admin may pass `all=1` for everyone's."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        q = request.query_params
        handle = None if (q.get("all") == "1" and user["is_admin"]) else user["handle"]
        if handle is None and q.get("person"):
            handle = q.get("person")
        try:
            limit = int(q.get("limit") or 200)
            before = int(q["before"]) if q.get("before") else None
            if not 1 <= limit <= 1000:
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "bad before or limit"}, status_code=400)
        results, pattern, err = _receipt_filters(q)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        rows = routing.receipts(con, handle, q.get("app") or None, q.get("via") or None, limit + 1, before,
                                results, pattern)
        page = rows[:limit]
        # The contract's fields only (1.9); an admin's listing of others also says whose.
        return {"receipts": [{**routing.receipt_view(r), **({"handle": r["handle"]} if handle != user["handle"] else {})}
                             for r in page],
                "next": page[-1]["id"] if len(rows) > limit else None}
    finally:
        con.close()


def _receipt_window(q, now: float | None = None) -> tuple[tuple, str]:
    """((since, until), error) from the time range picker: `range` a preset back from now
    (pages.RECEIPT_RANGES), or `from`/`to` days (YYYY-MM-DD, local, both inclusive). Open is None."""
    now = time.time() if now is None else now
    preset = q.get("range") or ""
    if preset:
        span = dict(pages.RECEIPT_RANGES).get(preset)
        return ((int(now) - span, None), "") if span else ((None, None), "unknown range")
    out = []
    for k, extra in (("from", 0), ("to", 1)):
        v = (q.get(k) or "").strip()
        if not v:
            out.append(None)
            continue
        try:
            d = datetime.date.fromisoformat(v) + datetime.timedelta(days=extra)
        except ValueError:
            return (None, None), f"{k} is not a day (YYYY-MM-DD)"
        out.append(int(time.mktime(d.timetuple())))
    if out[0] is not None and out[1] is not None and out[0] >= out[1]:
        return (None, None), "from is after to"
    return tuple(out), ""


def _receipt_filters(q) -> tuple[list[str], str, str]:
    """(results, pattern, error) from contract 1.69's `result` and `q`."""
    results = [r for r in (q.get("result") or "").split(",") if r]
    if set(results) - set(routing.RESULTS):
        return [], "", "unknown result"
    pattern = (q.get("q") or "").strip()
    if len(pattern) > 200:
        return [], "", "q is over 200 characters"
    return results, pattern, ""


@app.get("/_hmc/api/ingest/sources")
def api_ingest_sources(request: Request):
    """Contract 1.11: the caller's upload index, so a reinstall or a new phone sends nothing HMC holds."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        q = request.query_params
        try:
            limit = int(q.get("limit") or 1000)
            if not 1 <= limit <= 5000:
                raise ValueError
            since = calendar.timegm(time.strptime(q["since"], "%Y-%m-%dT%H:%M:%SZ")) if q.get("since") else None
        except ValueError:
            return JSONResponse({"error": "bad limit or since"}, status_code=400)
        after = q.get("after") or ""
        if after and not routing.HEX64.match(after):
            return JSONResponse({"error": "bad after"}, status_code=400)
        rows, nxt = routing.sources(con, user["handle"], q.get("prefix") or "", since, after, limit)
        return {"sources": rows, "next": nxt}
    finally:
        con.close()


@app.post("/_hmc/api/ingest/claim")
async def api_ingest_claim(request: Request):
    """Contract 1.11: attach a client's `source` to an upload made without one, matched by content."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        try:
            body = await request.json()
        except ValueError:
            body = None
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list) or len(items) > 500:
            return JSONResponse({"error": "items: a list of at most 500"}, status_code=400)
        for it in items:
            if not (isinstance(it, dict) and isinstance(it.get("sha256"), str) and routing.HEX64.match(it["sha256"])):
                return JSONResponse({"error": "sha256 must be 64 lowercase hex"}, status_code=400)
            err = routing.source_error(it.get("source")) or (None if it.get("source") is not None else "source is required")
            if err:
                return JSONResponse({"error": err}, status_code=400)
        claimed, unknown = routing.claim(con, user["handle"], items)
        return {"claimed": claimed, "unknown": unknown}
    finally:
        con.close()


@app.post("/_hmc/api/receipts/{rid}/undo")
def api_receipt_undo(request: Request, rid: str):
    """`rid` is parsed here, not by the path type: a stranger gets 401, never a 422 that
    validated their input first (tests/test_routes.py)."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _not_found()
        st, msg = routing.undo(con, _issue, user["handle"], int(rid), admin=bool(user["is_admin"]))
        return JSONResponse({"result": msg} if st == 200 else {"error": msg}, status_code=st)
    finally:
        con.close()


@app.post("/_hmc/api/receipts/{rid}/wrong")
def api_receipt_wrong(request: Request, rid: str):
    """HMC#554: the receipt's Wrong. Records the correction against the rule that made the copy,
    then undoes the copy; repeated Wrongs pause a live rule (routing.wrong_copy)."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _not_found()
        st, msg = routing.wrong_copy(con, _issue, user["handle"], int(rid), admin=bool(user["is_admin"]))
        return JSONResponse({"result": msg} if st == 200 else {"error": msg}, status_code=st)
    finally:
        con.close()


@app.post("/_hmc/api/receipts/{rid}/again")
def api_receipt_again(request: Request, rid: str):
    """The receipt's ↻: a rule's copy that is not in its target, sent again from its source item."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _not_found()
        st, msg = backfill.copy_again(con, _issue, user["handle"], int(rid), admin=bool(user["is_admin"]))
        return JSONResponse({"result": msg} if st == 200 else {"error": msg}, status_code=st)
    finally:
        con.close()


@app.post("/_hmc/api/receipts/again")
def api_receipts_again(request: Request):
    """Activity's Copy all as JSON: the query takes Activity's filters (`app`, `via`, `result`, `q`,
    `text`, `range`/`from`/`to`); every rule copy they match that can be sent again, by its rule.
    An administrator's; 404 for anyone else."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not user["is_admin"]:
            return _not_found()
        q = request.query_params
        results, pattern, bad = _receipt_filters(q)
        window, bad_window = _receipt_window(q)
        if bad or bad_window:
            return JSONResponse({"error": bad or bad_window}, status_code=400)
        keep = {k: q.get(k, "") for k in ("app", "via", "text")}
        sources, partial = _content_filter(con, user, keep["text"])
        copies, rules, why = routing.request_again_shown(con, user["handle"], keep, results, pattern, window, sources)
        body = {"copies": copies, "rules": rules, "skipped": why, "partial": partial}
        return JSONResponse(body, status_code=200 if rules else 409)
    finally:
        con.close()


@app.post("/_hmc/api/receipts/{rid}/recovery")
async def api_receipt_recovery(request: Request, rid: str):
    """Contract 1.68 (#544): `{"by": <copy>}` links a failed receipt to its compatible copy."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _not_found()
        try:
            body = await request.json()
        except ValueError:
            body = None
        st, out = routing.recover(con, user["handle"], int(rid), body.get("by") if isinstance(body, dict) else None)
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.get("/_hmc/api/search")
def api_search(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        q = (request.query_params.get("q") or "").strip()
        if not q:
            return JSONResponse({"error": "empty q"}, status_code=400)
        return {"q": q, "apps": list(routing.search(con, _issue, user["handle"], q))}
    finally:
        con.close()


@app.get("/_hmc/api/badges")
def api_badges(request: Request):
    """spec.md §4 Badges (1.51): what waits for this person, per tile and in all, counted once."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return badges.snapshot(con, _issue, user["handle"], bool(user["is_admin"]))
    finally:
        con.close()


def _screen(request: Request, con):
    """(person, device or None, early reply) for the widget and wallpaper calls (2.22): a device
    token reads as its person on the room surface; anyone else is the signed-in person."""
    found = devices.authenticate(con, request.headers.get("authorization"))
    if found:
        return found[1], found[0], None
    user, early = _routing_user(request, con)
    return user, None, early


@app.get("/_hmc/api/widgets")
def api_widgets(request: Request):
    """spec.md §4 Widgets (2.22): the person's cards for one surface; a device reads room."""
    con = _con()
    try:
        user, dev, early = _screen(request, con)
        if early:
            return early
        surface = "room" if dev else (request.query_params.get("surface") or "home")
        if surface not in widgets.SURFACES:
            return JSONResponse({"error": "surface is home, lock or room"}, status_code=400)
        return widgets.snapshot(con, _issue, user["handle"], bool(user["is_admin"]) and not dev, surface,
                                request.headers.get("accept-language"))
    finally:
        con.close()


@app.get("/_hmc/api/wallpaper/sources")
def api_wallpaper_sources(request: Request):
    """spec.md §4 Wallpaper (2.22): every source of the person's apps, and the chosen one."""
    con = _con()
    try:
        user, dev, early = _screen(request, con)
        if early:
            return early
        pick = dev["source"] if dev else wallpaper.chosen(con, user["handle"])
        return wallpaper.describe(wallpaper.sources(con, _issue, user["handle"]), pick)
    finally:
        con.close()


@app.put("/_hmc/api/wallpaper/source")
async def api_wallpaper_choose(request: Request):
    """spec.md §4 Wallpaper (2.22): the person's source; `{}` clears it."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    return await run_in_threadpool(_wallpaper_choose, request, body)


def _wallpaper_choose(request: Request, body):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body {app, id} or {} required"}, status_code=400)
        srcs = wallpaper.sources(con, _issue, user["handle"])
        name = f"{body.get('app')}/{body.get('id')}" if body else None
        if name and name not in {f"{s['app']}/{s['id']}" for s in srcs}:
            return JSONResponse({"error": "no such source"}, status_code=404)
        wallpaper.choose(con, user["handle"], name)
        return wallpaper.describe(srcs, name)
    finally:
        con.close()


@app.get("/_hmc/api/wallpaper")
def api_wallpaper(request: Request):
    """spec.md §4 Wallpaper (2.22): one image at the screen's size, streamed from its app."""
    con = _con()
    try:
        user, dev, early = _screen(request, con)
        if early:
            return early
        q = request.query_params
        owner = f"device:{dev['id']}" if dev else user["handle"]
        source = q.get("source") or (dev["source"] if dev else None)
        st, body, head = wallpaper.pick(con, _issue, user["handle"], owner, source, q.get("w"), q.get("h"))
        if st != 200:
            return JSONResponse(body, status_code=st)
        return Response(body, media_type=head.pop("Content-Type"), headers=head)
    finally:
        con.close()


@app.post("/_hmc/api/devices/pair")
async def api_device_pair(request: Request):
    """spec.md §4 Devices (2.22): no token; the screen asks for a code to show."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON body {name, kind} required"}, status_code=400)
    con = _con()
    try:
        st, out = devices.start(con, body.get("name"), body.get("kind"))
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.get("/_hmc/api/devices/pair/{pair}")
def api_device_poll(pair: str):
    con = _con()
    try:
        st, out = devices.poll(con, pair, config.ORIGIN)
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.post("/_hmc/api/devices/approve")
async def api_device_approve(request: Request):
    """spec.md §4 Devices (2.22): the person makes the screen showing `code` their device."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    return await run_in_threadpool(_device_approve, request, body)


def _device_approve(request: Request, body):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body {code, source?} required"}, status_code=400)
        st, out = devices.approve(con, user["handle"], body.get("code"), body.get("source"))
        if st == 200:
            db.audit(con, user["handle"], "device.pair", out["id"], f"{out['kind']} {out['name']}")
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.get("/_hmc/api/push")
def api_push(request: Request):
    """spec.md §4 Push (2.35): what HMC can send to, and this person's own phones."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        return early or push.listed(con, user["handle"])
    finally:
        con.close()


@app.put("/_hmc/api/push/{iid}")
async def api_push_put(iid: str, request: Request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    return await run_in_threadpool(_push_put, iid, request, body)


def _push_put(iid: str, request: Request, body):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        st, out = push.register(con, user, iid, body)
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.delete("/_hmc/api/push/{iid}")
def api_push_delete(iid: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        push.remove(con, user["handle"], iid)
        return Response(status_code=204)
    finally:
        con.close()


@app.get("/_hmc/api/settings/push")
def api_push_key(request: Request):
    """The Apple key's state: ids and a fingerprint, never the key."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or push.shown()
    finally:
        con.close()


@app.put("/_hmc/api/settings/push")
async def api_push_key_put(request: Request):
    """{key, key_id, team_id, topic}; kept only after Apple takes it. An empty key keeps the stored one."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            b = await request.json()
        except ValueError:
            b = None
        if not isinstance(b, dict) or not all(isinstance(b.get(k, ""), str) for k in push.CREDENTIAL):
            return JSONResponse({"error": "key, key_id, team_id and topic, each a string"}, status_code=400)
        why = await _apply_push(con, user["handle"], b)
        return JSONResponse({"error": why}, status_code=400) if why else push.shown()
    finally:
        con.close()


@app.delete("/_hmc/api/settings/push")
def api_push_key_delete(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        push.forget()
        db.audit(con, user["handle"], "push-key-remove", "apns")
        return Response(status_code=204)
    finally:
        con.close()


@app.post("/_hmc/api/settings/push/test")
def api_push_test(request: Request):
    """One message to the caller's own phones; 409 when none is registered or no key is set."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        n, why = push.test(con, user)
        db.audit(con, user["handle"], "push-test", "apns", f"sent={n}")
        if n:
            return {"result": f"sent to {n}"}
        return JSONResponse({"error": why}, status_code=502 if why.startswith("Apple") else 409)
    finally:
        con.close()


@app.get("/_hmc/api/devices")
def api_devices(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return {"devices": devices.listed(con, user["handle"], bool(user["is_admin"]))}
    finally:
        con.close()


@app.delete("/_hmc/api/devices/{did}")
def api_device_revoke(did: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        if not devices.revoke(con, did, user["handle"], bool(user["is_admin"])):
            return JSONResponse({"error": "no such device"}, status_code=404)
        db.audit(con, user["handle"], "device.revoke", did)
        return Response(status_code=204)
    finally:
        con.close()


@app.get("/_hmc/api/tvs")
def api_tvs(request: Request):
    """TVs in developer mode (HMC#673): admins only, with the package HMC holds for them."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return {"tvs": webos.listed(con), "package": webos.package()}
    finally:
        con.close()


@app.post("/_hmc/api/tvs")
async def api_tv_add(request: Request):
    """{name, host, passphrase, person?}: HMC reads the TV's key with the passphrase and keeps it."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    return await run_in_threadpool(_tv_add, request, body)


def _tv_add(request: Request, body):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body {name, host, passphrase, person?} required"}, status_code=400)
        person = body.get("person") or user["handle"]
        if not accounts.active(con, person):
            return JSONResponse({"error": "no such person"}, status_code=404)
        st, out = webos.add(con, body.get("name"), body.get("host"), body.get("passphrase"), person)
        if st == 201:
            db.audit(con, user["handle"], "tv.add", out["id"], f"{out['name']} {out['host']} for {person}")
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.get("/_hmc/api/system/tvs")
def api_system_tvs(request: Request):
    """System › TVs as a menu resource (hm-menu/1): one item per TV, its last install."""
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        return {"items": [{"id": t["id"], "title": t["name"],
                           "facts": {"address": t["host"], "screen of": t["handle"],
                                     "last install": t["result"] or "never"}} for t in webos.listed(con)]}
    finally:
        con.close()


@app.get("/_hmc/api/tvs/package")
def api_tv_package_read(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = webos.package()
        return {"file": None, "held": f"{p['size']} bytes, sha256 {p['sha256'][:12]}" if p else "none"}
    finally:
        con.close()


@app.get("/_hmc/api/account/devices")
def api_account_devices(request: Request):
    """Account › Screens as a menu resource: the person's devices (an admin's: all)."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return {"items": [{"id": d["id"], "title": d["name"],
                           "facts": {"kind": d["kind"], "person": d["handle"], "last seen": d["last_seen"] or "never"}}
                          for d in devices.listed(con, user["handle"], bool(user["is_admin"]))]}
    finally:
        con.close()


@app.put("/_hmc/api/tvs/package")
async def api_tv_package(request: Request):
    """The HMTv package (.ipk) HMC installs on every TV: the menu form's `file`, or the raw body."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if (request.headers.get("content-type") or "").startswith("multipart/"):
            f = (await request.form()).get("file")
            data = await f.read() if hasattr(f, "read") else b""
        else:
            data = await request.body()
        st, out = webos.store(data)
        if st == 200:
            db.audit(con, user["handle"], "tv.package", "hmtv", f"{out['size']} bytes {out['sha256'][:12]}")
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.post("/_hmc/api/tvs/{tid}/install")
def api_tv_install(tid: str, request: Request):
    """Copy, install, pair and launch HMTv on one TV over its developer mode."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        st, out = webos.install(con, tid, user["handle"], config.ORIGIN)
        db.audit(con, user["handle"], "tv.install", tid, out.get("step") or out.get("error", ""))
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.delete("/_hmc/api/tvs/{tid}")
def api_tv_remove(tid: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not webos.remove(con, tid):
            return JSONResponse({"error": "no such TV"}, status_code=404)
        db.audit(con, user["handle"], "tv.remove", tid)
        return Response(status_code=204)
    finally:
        con.close()


@app.get("/_hmc/api/resolve")
def api_resolve(request: Request):
    """spec.md §4 (1.8): the owning app's resolve, as the caller, with an absolute url."""
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        st, body = routing.resolve(con, _issue, user["handle"], request.query_params.get("uri") or "")
        return JSONResponse(body, status_code=st)
    finally:
        con.close()


# --- Task tokens and the relay (contract 1.37, hmkit spec.md §4) -----------------------------

RELAY_BODY_MAX = 16 * 1048576     # an action's body; a file goes through relay/ingest
RELAY_FORWARD = ("content-type", "idempotency-key", "if-match", "accept")
RELAY_BACK = ("content-type", "etag", "location", "content-disposition")


@app.post("/_hmc/api/task-tokens")
async def api_task_tokens_new(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        try:
            body = await request.json()
        except ValueError:
            body = None
        task, err = tasktokens.create(con, user["handle"], body)
        return JSONResponse(task, status_code=201) if task else JSONResponse({"error": err}, status_code=400)
    finally:
        con.close()


@app.get("/_hmc/api/task-tokens")
def api_task_tokens(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return {"tasks": tasktokens.listing(con, user["handle"])}
    finally:
        con.close()


@app.delete("/_hmc/api/task-tokens/{tid}")
def api_task_token_end(request: Request, tid: str):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        return Response(status_code=204) if tasktokens.revoke(con, user["handle"], tid) else _not_found()
    finally:
        con.close()


def _task(request: Request, con):
    """The live task of a Bearer task token, never a cookie; (None, 401) otherwise."""
    header = request.headers.get("authorization", "")
    task = tasktokens.live(con, header[7:]) if header.startswith("Bearer ") else None
    return (task, None) if task else (None, JSONResponse({"error": "no live task token"}, status_code=401))


# --- Task profile (contract 2.3, profile.py): the task's person, the fields the app declares ----

@app.api_route("/_hmc/api/task/profile", methods=["GET", "PATCH"])
async def api_task_profile(request: Request):
    body = None
    if request.method == "PATCH":
        body, early = await _json_body(request)
        if early:
            return early
    con = _con()
    try:
        task, early = _task(request, con)
        if early:
            return early
        fields = tasktokens.declared_profile(con, task["app"])
        if fields is None:
            return JSONResponse({"error": "the app declares no profile"}, status_code=403)
        if body is not None:
            problem = profile.write(con, task["handle"], task["handle"], body, allowed=fields)
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
        return JSONResponse(profile.read(con, task["handle"], fields), headers={"Cache-Control": "no-store"})
    finally:
        con.close()


# --- App state (contract 2.0 §4, appstate.py) ------------------------------------------------
# The app's own key, never a person's token: it names the app, so there is no <app> in the path.

def _app_state_now(header: str):
    """(state, None) for the app the key names, or (None, 401)."""
    con = _con()
    try:
        name = appstate.app_of(con, header)
        row = registry.get(con, name) if name else None
        if not row and name and (run := inflow.row(con, name)):
            return inflow.app_state(con, run)
        if not row or row["state"] != "enrolled":
            return None
        return appstate.state(con, row)
    finally:
        con.close()


@app.get("/_hmc/api/app/state")
async def api_app_state(request: Request):
    """Long poll: with If-None-Match and `wait`, held while the version is
    current and answered the moment it changes. HMC is not in the app's request path, so this
    is how a change reaches it at once without a push."""
    try:
        wait = min(max(float(request.query_params.get("wait", "0")), 0.0), appstate.WAIT_MAX)
    except ValueError:
        return JSONResponse({"error": "wait: seconds"}, status_code=400)
    header, tag = request.headers.get("authorization", ""), request.headers.get("if-none-match")
    end = time.monotonic() + wait
    while True:
        st = await run_in_threadpool(_app_state_now, header)
        if st is None:
            return JSONResponse({"error": "no app key"}, status_code=401)
        etag = f'"{st["version"]}"'
        if tag != etag:
            return JSONResponse(st, headers={"ETag": etag, "Cache-Control": "no-store"})
        if time.monotonic() >= end or await request.is_disconnected():
            return Response(status_code=304, headers={"ETag": etag})
        await asyncio.sleep(1)
        request.state.held += 1


# A call holds its thread while it stands in the local engine's line, then for the answer's minutes:
# the pages must not run out of threads for it.
_AI_THREADS = concurrent.futures.ThreadPoolExecutor(64, thread_name_prefix="ai")


@app.post("/_hmc/ai/run")
async def ai_run(request: Request):
    """The AI gateway (contract 2.19, `aigate`): the app names a purpose and a job, HMC calls the
    model with the key it holds, meters the call and answers. Waits up to ailane.WAIT for the local
    engine's turn, then up to aigate.TIMEOUT for the answer."""
    return await _ai_call(request, aigate.run)


async def _ai_call(request: Request, handler):
    """One gateway request with the app's key: the body checks shared by `run` and `embed`."""
    if int(request.headers.get("content-length") or 0) > aigate.BODY_MAX:
        return JSONResponse({"error": "body over 32 MiB"}, status_code=413)
    json_body = request.headers.get("content-type", "").startswith("application/json")
    body = await request.body()
    if len(body) > aigate.BODY_MAX:
        return JSONResponse({"error": "body over 32 MiB"}, status_code=413)
    header = request.headers.get("authorization", "")

    def call():
        con = _con()
        try:
            name = appstate.app_of(con, header)
            row = registry.get(con, name) if name else None
            run = inflow.row(con, name) if name and not row else None
            if not run and (not row or row["state"] != "enrolled"):
                return JSONResponse({"error": "no app key"}, status_code=401)
            row = row or run
            if not json_body:
                return JSONResponse({"error": "Content-Type: application/json"}, status_code=415)
            try:
                req = json.loads(body)
            except ValueError:
                return JSONResponse({"error": "body is one JSON object"}, status_code=400)
            try:
                return JSONResponse(handler(con, name, json.loads(row["contract"] or "{}"), req))
            except aigate.Refused as r:
                return JSONResponse(r.body, status_code=r.status, headers=r.headers)
        finally:
            con.close()
    return await asyncio.get_running_loop().run_in_executor(_AI_THREADS, call)


@app.post("/_hmc/ai/embed")
async def ai_embed(request: Request):
    """Embeddings through the gateway (contract 2.21, `aigate.embed`): unit vectors on the purpose's
    model, with the key HMC holds, one metered row."""
    return await _ai_call(request, aigate.embed)


@app.post("/_hmc/api/relay/ingest")
async def api_relay_ingest(request: Request):
    con = _con()
    try:
        task, early = _task(request, con)
        if early:
            return early
        return await _ingest_as(request, con, task["handle"], json.loads(task["sources"]))
    finally:
        con.close()


@app.api_route("/_hmc/api/relay/{name}/{rel:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def api_relay(request: Request, name: str, rel: str):
    """A source app's answer, as the task's person (contract 1.37). The person's token is minted
    here for this one call and never leaves HMC; the source applies its own rules to it."""
    con = _con()
    try:
        task, early = _task(request, con)
        if early:
            return early
        row = registry.get(con, name)
        if not row or row["state"] != "enrolled":
            return JSONResponse({"error": "no such app"}, status_code=404)
        if name not in json.loads(task["sources"]) or access.level(con, name, task["handle"]) == "off":
            return JSONResponse({"error": "not a source of this task"}, status_code=403)
        if tasktokens.bad_path(rel):
            return JSONResponse({"error": "bad path"}, status_code=400)
        if tasktokens.governed(routing.contract(row), rel):
            return JSONResponse({"error": "not a task's route"}, status_code=403)
        token, method = _issue(task["handle"]), request.method
        if method != "GET":
            views = await asyncio.to_thread(tasktokens.views_of, row, token)
            if not tasktokens.declared(views, method, rel):
                return JSONResponse({"error": "no declared action has this method and path"}, status_code=403)
        body = None
        if method in ("POST", "PUT", "PATCH"):
            if int(request.headers.get("content-length") or 0) > RELAY_BODY_MAX:
                return JSONResponse({"error": "body over the relay's limit; a file goes through relay/ingest"},
                                    status_code=413)
            body = await request.body()
            if len(body) > RELAY_BODY_MAX:
                return JSONResponse({"error": "body over the relay's limit"}, status_code=413)
        url = row["upstream"] + quote(rel, safe="/-._~!$&'()*+,;=:@") + (f"?{request.url.query}" if request.url.query else "")
        headers = {k: v for k, v in request.headers.items() if k in RELAY_FORWARD}
        return await asyncio.to_thread(_relay_call, method, url, token, body, headers)
    finally:
        con.close()


def _relay_call(method: str, url: str, token: str, body, headers: dict):
    """Streams the source's answer back unchanged; a photo original never sits whole in memory."""
    req = urllib.request.Request(url, data=body, method=method, headers={**headers, "Authorization": f"Bearer {token}"})
    try:
        r = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        r = e
    except (urllib.error.URLError, OSError, ValueError) as e:
        return JSONResponse({"error": f"the app did not answer: {e}"}, status_code=502)
    back = {k: v for k, v in r.headers.items() if k.lower() in RELAY_BACK}

    def chunks():
        with r:
            while block := r.read(65536):
                yield block
    return StreamingResponse(chunks(), status_code=r.status if hasattr(r, "status") else r.code, headers=back)


@app.get("/_hmc/api/routing")
def api_routing(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return {"workflows": routing.workflows(con), "rulesets": routing.rulesets(con),
                "cursors": [dict(r) for r in con.execute("SELECT * FROM event_cursors ORDER BY app")]}
    finally:
        con.close()


@app.put("/_hmc/api/routing/rulesets/{rs_id}")
async def api_ruleset_put(request: Request, rs_id: str):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"error": "expected an object"}, status_code=400)
        err = routing.save_ruleset(con, user["handle"], {**body, "id": rs_id})
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return next(r for r in routing.rulesets(con) if r["id"] == rs_id)
    finally:
        con.close()


@app.post("/_hmc/api/routing/readiness")
async def api_readiness(request: Request):
    """The Part A script's measurement, imported by an admin; HMC never infers readiness."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            body = await request.json()
        except ValueError:
            body = None
        err = routing.import_readiness(con, user["handle"], body)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return next(r for r in routing.rulesets(con) if r["id"] == body["ruleset"])
    finally:
        con.close()


@app.put("/_hmc/api/routing/workflows")
async def api_workflows_put(request: Request):
    """The whole ordered list at once, all-or-nothing, like a settings config PUT."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            body = await request.json()
        except ValueError:
            body = None
        err = routing.save_workflows(con, user["handle"], body.get("workflows") if isinstance(body, dict) else None)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return {"workflows": routing.workflows(con)}
    finally:
        con.close()


# --- Routing for a native client (HMC#336; app/menu.py routing_nodes, rule_nodes) ----------------
# The menu's reads in its shapes, and a JSON twin of each web form the journey uses: the same
# admin check (_routing_user, 404 for a member) and the same domain calls (routing.save_ruleset,
# routing.transition with the revision), so the two cannot drift. A refusal is 400 {error} with
# nothing written, as every menu submit (contract §4 Menu).

@app.get("/_hmc/api/menu/routing")
def api_menu_routing(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or {"children": menu.routing_nodes(con)}
    finally:
        con.close()


@app.get("/_hmc/api/menu/routing/rules/{rs_id}")
def api_menu_rule(request: Request, rs_id: str):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        nodes = menu.rule_nodes(con, rs_id)
        return _not_found() if nodes is None else {"children": nodes}
    finally:
        con.close()


@app.get("/_hmc/api/routing/rulesets")
def api_rulesets_list(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return {"items": [{"id": r["id"], "title": r["label"] or r["id"],
                           "facts": {"state": r["state"], "readiness": routing.readiness_progress(r),
                                     "route": routing.route_text(r)}} for r in sorted(routing.rulesets(con), key=lambda r: not routing.is_kind_rule(r))]}
    finally:
        con.close()


@app.get("/_hmc/api/routing/rulesets/{rs_id}")
def api_ruleset_get(request: Request, rs_id: str):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        rs = routing.get_ruleset(con, rs_id)
        return {"values": menu.rule_facts(con, rs)} if rs else _not_found()
    finally:
        con.close()


@app.get("/_hmc/api/routing/rulesets/{rs_id}/preview")
def api_ruleset_preview(request: Request, rs_id: str):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        rs = routing.get_ruleset(con, rs_id)
        return {"items": menu.rule_preview(con, rs)} if rs else _not_found()
    finally:
        con.close()


def _lines(v) -> list[str] | None:
    """A menu `lines` value (contract 1.36): a list of texts without a line break, or None."""
    if not isinstance(v, list) or any(not isinstance(x, str) or "\n" in x or "\r" in x for x in v):
        return None
    return [x.strip() for x in v if x.strip()]


@app.post("/_hmc/api/routing/rulesets")
async def api_ruleset_create(request: Request):
    """The JSON twin of the web's Add rule (POST /_hmc/routing/rulesets): a new rule starts
    Trying. An id already in use is refused rather than overwritten; editing stays PUT."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        body, early = await _json_body(request)
        if early:
            return early
        prompts, examples = _lines(body.get("prompts", [])), _lines(body.get("examples", []))
        if prompts is None or examples is None:
            return JSONResponse({"error": "prompts and examples: a list of lines"}, status_code=400)
        if not all(isinstance(body.get(k, ""), str) for k in ("id", "label", "source", "target", "hint")):
            return JSONResponse({"error": "id, label, source, target and hint: text"}, status_code=400)
        rid = body.get("id", "").strip()
        if routing.get_ruleset(con, rid):
            return JSONResponse({"error": f"id: a rule {rid!r} exists"}, status_code=400)
        bad = [u for u in examples if not routing.URI.match(u)]
        rs = {"id": rid, "label": body.get("label", "").strip(), "source": body.get("source", ""),
              "target": body.get("target", ""), "hint": body.get("hint", ""), "prompts": prompts,
              "examples": examples, "enabled": True}
        err = f"examples: not an hm:// address: {bad[0]}" if bad else routing.save_ruleset(con, user["handle"], rs)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return {"done": True, "values": menu.rule_facts(con, routing.get_ruleset(con, rid))}
    finally:
        con.close()


@app.post("/_hmc/api/routing/rulesets/{rs_id}/{action}/{revision}")
@app.post("/_hmc/api/routing/rulesets/{rs_id}/{action}/{revision}/{measurement}")
async def api_ruleset_action(request: Request, rs_id: str, action: str, revision: str, measurement: str = ""):
    """The JSON twin of the web card's Measure, Stop, Start copying and Copy existing
    (POST /_hmc/routing/rulesets/<id>/<action>, hidden revision and measurement): the rule
    page's nodes name both in the path. Start copying needs the measurement; the others none."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if action not in ("measure", "stop", "start", "backfill", "resume") or bool(measurement) != (action == "start" and not routing.is_kind_rule(routing.get_ruleset(con, rs_id) or {})):
            return _not_found()
        if not routing.get_ruleset(con, rs_id):
            return _not_found()
        body, early = await _json_body(request)
        if early:
            return early
        err = routing.transition(con, user["handle"], rs_id, action,
                                 int(revision) if revision.isdigit() else None, measurement)
        _kind_states_after(con, rs_id)
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return {"done": True, "values": menu.rule_facts(con, routing.get_ruleset(con, rs_id))}
    finally:
        con.close()


# --- Routing pages (S5 Part D, HMC#10): upload, receipts, open, search, routing ---------------

def _takes(con, handle: str) -> list[dict]:
    return [{"app": r["app"], "label": r["label"] or r["name"],
             "accepts": list((routing.contract(r).get("ingest") or {}).get("accepts", []))}
            for r in routing.reachable_with(con, "ingest", handle)]


async def _spool_form(request: Request, con, user) -> tuple[list[dict], list[str]]:
    """Every file of a multipart form spooled, with its preselection and possible targets."""
    limit = routing.max_bytes()
    form = await request.form()
    files, refused = [], []
    for f in form.getlist("file"):
        if isinstance(f, str) or not (f.filename or f.size):
            continue
        mime = (f.content_type or "application/octet-stream").split(";")[0].strip().lower()
        sp = await _spool(user["handle"], f.filename or "upload", mime, f.file, limit)
        if sp is None:
            refused.append(i18n.t("rt.over_limit", name=f.filename, mb=limit // 1048576))
            continue
        head = routing.head_of(routing.spool_dir() / sp["id"])
        files.append({"spool": sp, "targets": routing.targets(con, user["handle"], mime),
                      "preselected": routing.preselect(con, user["handle"], sp["filename"], mime, head)})
    return files, refused


def _too_big(request: Request, files: int = 20) -> bool:
    return int(request.headers.get("content-length") or 0) > routing.max_bytes() * files + 65536


@app.get("/_hmc/upload")
def upload_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        return _html(pages.upload_page(user, _takes(con, user["handle"]), routing.max_bytes() // 1048576,
                                       parts_above=routing.part_bytes()))
    finally:
        con.close()


@app.post("/_hmc/upload")
@app.post("/_hmc/share")
async def upload_spool(request: Request):
    """Spool, then the confirm form: nothing is sent from here (docs/architecture.md, every flow explicit)."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        takes = _takes(con, user["handle"])
        if _too_big(request):
            return _html(pages.upload_page(user, takes, routing.max_bytes() // 1048576, parts_above=routing.part_bytes(),
                                           error=i18n.t("rt.too_much")), 413)
        files, refused = await _spool_form(request, con, user)
        if not files:
            why = " ".join(refused) or (i18n.t("rt.only_files") if request.url.path == "/_hmc/share"
                                        else i18n.t("rt.choose_file"))
            return _html(pages.upload_page(user, takes, routing.max_bytes() // 1048576, parts_above=routing.part_bytes(), error=why), 400)
        return _html(pages.upload_confirm(user, files, refused))
    finally:
        con.close()


@app.get("/_hmc/share")
def share_get(request: Request):
    """A share target reached by GET (a sign-in in between dropped the post)."""
    con = _con()
    try:
        _, early = _page_user(request, con)
        return early or RedirectResponse("/_hmc/upload", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/upload/send")
async def upload_send(request: Request):
    form = await request.form()
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        sids = [s for s in form.getlist("spool") if isinstance(s, str)]
        picks: dict[str, list[dict]] = {sid: [] for sid in sids}
        for v in form.getlist("to"):
            sid, _, app_ = str(v).partition("|")
            if sid in picks and app_:
                picks[sid].append({"app": app_, "hint": str(form.get(f"hint|{sid}|{app_}") or "") or None})
        rows, errors, gone = [], [], 0
        for sid, ps in picks.items():
            if not ps:
                gone += routing.discard(con, user["handle"], sid)
                continue
            ids, err = await _deliver(user["handle"], sid, ps)
            if ids is None:
                errors.append(err)
            else:
                rows += _receipt_rows(con, ids)
        if errors and not rows:
            return _html(pages.layout(i18n.t("bar.upload"), "".join(f'<p class="hmc-error" role="alert">{pages.e(x)}</p>' for x in errors)
                                      + f'<p><a href="/_hmc/upload">{pages.e(i18n.t("rt.again"))}</a></p>', user, top=True), 400)
        return _html(pages.upload_done(user, rows, gone))
    finally:
        con.close()


def _receipts_view(con, request: Request, user, flash: str = "", error: str = "", status: int = 200):
    q = request.query_params
    f = {k: q.get(k, "") for k in ("app", "via", "result", "q", "text", "rule", "range", "from", "to")}
    # Routing's Activity view: an admin sees everyone's receipts with who on each row, a member their own.
    handle = None if user["is_admin"] else user["handle"]
    results, pattern, bad = _receipt_filters(q)
    sources, partial = _content_filter(con, user, f["text"])
    window, bad_window = _receipt_window(q)
    if bad_window:
        f.update({"range": "", "from": "", "to": ""})
    bad = bad or bad_window
    if bad:
        error, status, results, pattern = error or bad, 400 if status == 200 else status, [], ""
    before = int(q["before"]) if (q.get("before") or "").isdigit() else None
    page = 200
    # Filters apply before the page cut (#543): Older walks only the matches, none skipped.
    rows = routing.receipts(con, handle, f["app"] or None, f["via"] or None, page + 1, before, results, pattern,
                            rule=f["rule"] or None, window=window, sources=sources)
    more = ""
    if len(rows) > page:
        rows = rows[:page]
        more = pages.ACTIVITY + "?" + urlencode({**{k: v for k, v in f.items() if v}, "before": rows[-1]["id"]})
    found = routing.receipts_count(con, handle, f["app"] or None, f["via"] or None, results, pattern,
                                   rule=f["rule"] or None, window=window, sources=sources)
    if handle is None:
        rows = [{**r, "_show_who": True} for r in rows]
    apps = [r["app"] for r in con.execute("SELECT DISTINCT app FROM receipts ORDER BY app")]
    return _html(pages.receipts_page(user, rows, apps, f, flash=flash, error=error, more=more, partial=partial,
                                     found=found), status)


def _content_filter(con, user, text: str) -> tuple[list[str] | None, bool]:
    """Activity's File content: (source uris, partial) by the apps' own search, (None, False) when empty."""
    text = text.strip()[:200]
    if not text:
        return None, False
    return routing.content_sources(con, _issue, user["handle"], text)


def _content_filter_own(user, text: str):
    """_content_filter on a connection of its own, for a worker thread."""
    con = db.connect(create=False)
    try:
        return _content_filter(con, user, text)
    finally:
        con.close()


@app.post("/_hmc/routing/activity/again")
async def activity_again(request: Request):
    """Activity's Copy all: every rule copy the filters match that can be sent again, by the rule
    that made it (routing.request_again_shown). Admin only, as a rule's own Copy all again."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not user["is_admin"]:
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
        results, pattern, bad = _receipt_filters(f)
        window, bad_window = _receipt_window(f)
        if bad or bad_window:
            return _receipts_view(con, request, user, error=bad or bad_window, status=400)
        keep = {k: str(f.get(k) or "") for k in ("app", "via", "text")}
        sources, _partial = await asyncio.to_thread(_content_filter_own, user, keep["text"])
        copies, rules, why = routing.request_again_shown(con, user["handle"], keep, results, pattern, window, sources)
        if rules and not why:
            return RedirectResponse(_back(f, "again_all"), status_code=303)
        msg = i18n.t("receipts.again_queued", n=copies) if rules else ""
        return _receipts_view(con, request, user, flash=msg, error=why, status=200 if rules else 409)
    finally:
        con.close()


@app.get("/_hmc/receipts")
def receipts_moved(request: Request):
    """Receipts became Routing's Activity view: an old link or bookmark keeps its filters."""
    con = _con()
    try:
        _user, early = _page_user(request, con)
        if early:
            return early
    finally:
        con.close()
    q = request.url.query
    return RedirectResponse(pages.ACTIVITY + ("?" + q if q else ""), status_code=301)


@app.get("/_hmc/routing/activity")
def receipts_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        return _receipts_view(con, request, user, flash=_msg(request))
    finally:
        con.close()


@app.get("/_hmc/receipts/{rid}")
def receipt_detail_page(request: Request, rid: str):
    """One receipt (#543): the row's title opens it when there is no item to open."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        row = con.execute("SELECT *, (SELECT original FROM receipt_recoveries k WHERE k.copy=receipts.id) "
                          "AS recovers FROM receipts WHERE id=?", (int(rid),)).fetchone() if rid.isdigit() else None
        # Another person's receipt is the same 404 as none, for everyone but an admin.
        if not row or (row["handle"] != user["handle"] and not user["is_admin"]):
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
        r = dict(row)
        r["recovered_by"] = [x[0] for x in con.execute(
            "SELECT copy FROM receipt_recoveries WHERE original=? ORDER BY copy", (r["id"],))]
        r["_show_who"] = r["handle"] != user["handle"]
        return _html(pages.receipt_page(user, r))
    finally:
        con.close()


def _back(f, m: str) -> str:
    """Where a receipt action returns: the filtered list it was pressed on, else all receipts."""
    back = str(f.get("back") or "")
    base = back if back.startswith(pages.ACTIVITY + "?") and "//" not in back else pages.ACTIVITY + "?"
    return base + ("&" if not base.endswith("?") else "") + "m=" + m


@app.post("/_hmc/receipts/{rid}/undo")
async def receipt_undo_page(request: Request, rid: str):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
        st, msg = await asyncio.to_thread(_receipt_call, routing.undo, user, int(rid))
        if st == 200:
            return RedirectResponse(_back(f, "undone"), status_code=303)
        return _receipts_view(con, request, user, error=msg, status=st)
    finally:
        con.close()


def _receipt_call(fn, user, rid):
    con = db.connect(create=False)
    try:
        return fn(con, _issue, user["handle"], rid, admin=bool(user["is_admin"]))
    finally:
        con.close()


@app.post("/_hmc/receipts/{rid}/again")
async def receipt_again_page(request: Request, rid: str):
    """The receipt's ↻: a rule's copy that is not in its target is sent again from its source item."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _not_found()
        st, msg = await asyncio.to_thread(_receipt_call, backfill.copy_again, user, int(rid))
        if st == 200:
            return RedirectResponse(_back(f, "again"), status_code=303)
        return _receipts_view(con, request, user, error=msg, status=st)
    finally:
        con.close()


@app.get("/_hmc/api/diag")
def api_diag(request: Request):
    """HMC#554: the client diagnostic reports, newest first, and how many hours they are kept."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return {"files": routing.diag_files(), "keep_hours": routing.DIAG_KEEP // 3600}
    finally:
        con.close()


@app.get("/_hmc/api/diag/{name}")
def api_diag_download(request: Request, name: str):
    """One report, as the page's download: an attachment that is never rendered in HMC's origin."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        path = routing.diag_path(name)
        if not path:
            return _not_found()
        return FileResponse(path, media_type="application/octet-stream", filename=name, headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox"})
    finally:
        con.close()


@app.get("/_hmc/diag")
def diag_page(request: Request):
    """HMC#265: client diagnostic reports, admins only, kept a day."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        return _html(pages.diag_page(user, routing.diag_files(), routing.DIAG_KEEP // 3600))
    finally:
        con.close()


@app.get("/_hmc/diag/{name}")
def diag_download(request: Request, name: str):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        path = routing.diag_path(name)
        if not path:
            return _not_found()
        return FileResponse(path, media_type="application/octet-stream", filename=name, headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox"})
    finally:
        con.close()


@app.get("/_hmc/open")
def open_uri(request: Request):
    """A cross-app reference, opened as the person: the owning app's resolve, then its page."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        st, body = routing.resolve(con, _issue, user["handle"], request.query_params.get("uri") or "")
        if st == 200:
            return RedirectResponse(body["url"], status_code=303)
        say = i18n.t("rt.gone") if st == 404 else i18n.t("rt.cannot_open", why=body.get("error"))
        return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(say)}</p>", user), st if st in (400, 404) else 502)
    finally:
        con.close()


@app.get("/_hmc/search/index")
def search_index(request: Request):
    """The cog's settings search: every admin page and field by name, never a value."""
    con = _con()
    try:
        _user_row, early = _routing_user(request, con, admin=True)
        return early or JSONResponse({"entries": searchindex.entries(con)}, headers={"Cache-Control": "no-store"})
    finally:
        con.close()


@app.get("/_hmc/search")
def search_page(request: Request):
    """Streams: the page head first, then one section per app as it answers (routing.search
    yields fastest first, a late app flagged, never waited past its deadline)."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        user = dict(user)
        q = (request.query_params.get("q") or "").strip()
        asked = len(routing.reachable_with(con, "search", user["handle"]))
    finally:
        con.close()
    head, tail = pages.search_shell(user, q, asked)

    def body():
        yield head
        if q and asked:
            found = apps = 0
            c = _con()      # its own connection: the generator runs in a worker thread
            try:
                for res in routing.search(c, _issue, user["handle"], q):
                    found += len(res["rows"])
                    apps += 1
                    yield pages.search_section(res)
            finally:
                c.close()
            yield pages.search_done(found, apps)
        yield tail
    return StreamingResponse(body(), media_type="text/html; charset=utf-8")


def _routing_view(con, user, status: int = 200, **kw):
    ingest = [{"app": r["app"], "accepts": (routing.contract(r).get("ingest") or {}).get("accepts", []),
               "hints": (routing.contract(r).get("ingest") or {}).get("hints", [])}
              for r in routing.apps_with(con, "ingest")]
    limits_error = kw.pop("lim_error", "")
    limits = pages.operations_fold(_setting_rows(con, settings.ROUTING + settings.UPLOAD), kw.pop("lim_typed", None),
                                   limits_error, action="/_hmc/routing/settings", folded=False,
                                   title=i18n.t("rt.limits"), extra={"routing.default_app": _default_apps(con)})
    html = pages.routing_page(
        user, routing.workflows(con), routing.rule_views(con),
        [r["app"] for r in routing.apps_with(con, "classify")], [i["app"] for i in ingest], ingest,
        limits, limits_error=bool(limits_error), **kw)
    return _html(html, status) if html is not None else _not_found()


@app.get("/_hmc/routing")
def routing_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not user["is_admin"]:   # a member's Routing is its Activity view alone
            return RedirectResponse(pages.ACTIVITY, status_code=303)
        return _routing_view(con, user, flash=_msg(request))
    finally:
        con.close()


def _routing_panel(request: Request, pid: str):
    """One rule's page (pages.panel_path); a refused POST answers on the same page."""
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not user["is_admin"]:
            return RedirectResponse(pages.ACTIVITY, status_code=303)
        return _routing_view(con, user, flash=_msg(request), panel=pid)
    finally:
        con.close()


@app.get("/_hmc/routing/upload/{key}")
def routing_upload_page(key: str, request: Request):
    return _routing_panel(request, "routing-upload-" + key)


@app.get("/_hmc/routing/rule/{key}")
def routing_rule_page(key: str, request: Request):
    return _routing_panel(request, "routing-rule-" + key)


def _workflow_rows(f) -> tuple[list[dict], list[dict]]:
    """(typed rows to show back, rows to save). A row with no name and no targets is the
    empty "Add a rule" row, skipped; a ticked Remove drops its row."""
    try:
        n = min(int(f.get("n") or 0), 200)
    except ValueError:
        n = 0
    typed, save = [], []
    for i in range(n):
        w = {k: str(f.get(f"w{i}_{k}") or "").strip() for k in ("label", "mime", "filename", "camera", "sender", "targets")}
        w["enabled"] = 1 if f.get(f"w{i}_enabled") else 0
        if f.get(f"w{i}_drop") or (not w["label"] and not w["targets"] and not w["mime"] and not w["filename"]):
            continue
        typed.append(w)
        save.append({**w, "targets": _picks(w["targets"])})
    return typed, save


@app.post("/_hmc/routing/workflows")
async def routing_workflows(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed, save = _workflow_rows(f)
        # the page the form was on: its row (`show`), or the empty one that adds a rule
        show = str(f.get("show") or "")
        at = min(int(show) if show.isdigit() else len(typed) - 1, len(typed) - 1)
        row = at if at >= 0 else "new"
        err = routing.save_workflows(con, user["handle"], save)
        if err:
            return _routing_view(con, user, 400, wf_typed=typed, wf_error=err, panel=f"routing-upload-{row}")
        # a saved rule stays on its page; a new or removed one has none yet, so the board answers
        kept = show.isdigit() and int(show) < len(typed) and not f.get(f"w{show}_drop")
        return RedirectResponse(pages.panel_path(f"routing-upload-{show}") + "?m=saved" if kept
                                else "/_hmc/routing?m=saved", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/api/jobs/{jid}")
def job_status(request: Request, jid: str):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        job = jobs.get(con, jid)
        if job:
            job["label"] = pages.job_label(job)
        return JSONResponse(job, headers={"Cache-Control": "no-store"}) if job else _not_found()
    finally:
        con.close()


@app.post("/_hmc/api/jobs/{jid}/cancel")
def api_job_cancel(request: Request, jid: str):
    """HMC#554: the job page's Cancel. A queued job ends at once, a running one stops at its next
    check; the reply is the job as GET answers it."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not jobs.cancel(con, user["handle"], jid):
            return _not_found()
        return JSONResponse(jobs.get(con, jid), headers={"Cache-Control": "no-store"})
    finally:
        con.close()


@app.post("/_hmc/jobs/{jid}/cancel")
def job_cancel(request: Request, jid: str):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not jobs.cancel(con, user["handle"], jid):
            return _not_found()
        job = jobs.get(con, jid)
        return RedirectResponse(tasks.page(job['kind']), status_code=303)
    finally:
        con.close()


@app.get('/_hmc/admin/tasks/{kind}')
def operation_page(kind: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if kind not in tasks.KINDS:
            return _not_found()
        if kind in tasks.LOADTESTS:            # both on one page of System
            return RedirectResponse(tasks.page(kind), status_code=303)
        return _html(tasks.render(con, user, kind))
    finally:
        con.close()


def _task_action(con, actor, kind, action, form) -> bool:
    """A task page's buttons after Start, for the page and api/tasks/{kind}/{action} alike (HMC#554):
    False for an action this kind does not have, ValueError or jobs.Failure for a refused one."""
    if action in ('retry', 'cleanup'):
        job = jobs.get(con, form.get('job',''))
        if not job or job['kind'] != kind:
            raise ValueError('No matching job.')
        if action == 'retry':
            tasks.retry(con, actor, job['id'])
        else:
            if kind != 'check' or job['state'] in jobs.ACTIVE:
                raise ValueError('Cleanup is only available after a check stops.')
            result = s5verify.cleanup_job(con, _issue, job['id'], recover=True)
            previous = job.get('result') or {}
            previous['cleanup'] = result
            con.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(previous), job['id']))
            db.audit(con, actor, 'job.cleanup', job['id'])
    elif action in ('apply', 'discard') and kind == 'modelreview':
        if action == 'apply':
            modelreview.apply(con, actor, form.get('job', ''))
            try:     # the pickers' functions moved; so did the costs apps hold
                modelcat.push_costs(con, actor)
            except Exception:
                pass
        else:
            modelreview.discard(con, actor, form.get('job', ''))
    elif action == 'watts' and kind == 'benchmark':
        settings.put(con, actor, 'ai.host_watts', form.get('ai.host_watts', '').strip())
    else:
        return False
    return True


@app.post('/_hmc/admin/tasks/{kind}/{action}')
async def operation_submit(kind: str, action: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if kind not in tasks.KINDS:
            return _not_found()
        form = await _form(request)
        try:
            if action == 'start':
                at = form.get('at', '') if form.get('when') == 'at' else 'now'
                if kind == 'loadrun':
                    payload = {'when': at, 'person': form.get('person',''), 'passphrase': form.get('passphrase',''),
                               'minutes': int(form.get('minutes','')), 'clients': int(form.get('clients',''))}
                elif kind == 'inflow':
                    payload = {'when': at, 'scale': form.get('scale', '')}
                else:
                    payload = {k: form.get(k,'') for k in ('person','photos','art','docs')}
                tasks.start(con, user['handle'], kind, payload)
            elif not _task_action(con, user['handle'], kind, action, form):
                return _not_found()
        except (ValueError, jobs.Failure) as exc:
            if kind in tasks.LOADTESTS:
                return _html(_system_page(con, user, node='system/loadtests', task_errors={kind: str(exc)}), 400)
            return _html(tasks.render(con, user, kind, error=str(exc)), 400)
        return RedirectResponse(tasks.page(kind), status_code=303)
    finally:
        con.close()


@app.post('/_hmc/api/tasks/{kind}')
async def api_operation_start(kind: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        body, early = await _json_body(request)
        if early:
            return early
        try:
            return JSONResponse({'job': tasks.start(con, user['handle'], kind, body)}, status_code=202)
        except (ValueError, jobs.Failure) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
    finally:
        con.close()


@app.get('/_hmc/api/tasks/{kind}')
def api_operation(kind: str, request: Request):
    """HMC#554: the task page as JSON, its last jobs and its Start form's choices."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if kind not in tasks.KINDS:
            return _not_found()
        return JSONResponse(tasks.state(con, kind), headers={"Cache-Control": "no-store"})
    finally:
        con.close()


@app.post('/_hmc/api/tasks/{kind}/{action}')
async def api_operation_action(kind: str, action: str, request: Request):
    """The page's buttons after Start: retry and cleanup take {job}, modelreview's apply and
    discard {job}, benchmark's watts {"ai.host_watts"}. The reply
    is the task as GET answers it; 400 with the reason when refused."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if kind not in tasks.KINDS or action == 'start':
            return _not_found()
        try:
            if not _task_action(con, user['handle'], kind, action, {k: str(v) for k, v in body.items()}):
                return _not_found()
        except (ValueError, jobs.Failure) as exc:
            return _bad(str(exc))
        return JSONResponse(tasks.state(con, kind), headers={"Cache-Control": "no-store"})
    finally:
        con.close()


@app.get('/_hmc/system/web-access/adoption')
def adoption_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            preview = webaccess.adopt(con, user['handle'])
            return _html(pages.adoption_page(user, preview))
        except agent.Error:
            return _html(pages.adoption_page(user, None, 'Integrated adoption failed. Previous policy retained; recovery fallback is available.'), 503)
    finally:
        con.close()


@app.post('/_hmc/system/web-access/adoption')
async def adoption_apply(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        form = await _form(request)
        try:
            result = webaccess.adopt(con, user['handle'], form.get('revision',''))
            return _html(pages.adoption_page(user, result))
        except (ValueError, agent.Error):
            return _html(pages.adoption_page(user, None, i18n.t('wa.failed')), 409)
    finally:
        con.close()


@app.post('/_hmc/api/system/web-access/adopt')
async def api_adoption(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        body, early = await _json_body(request)
        if early:
            return early
        if not isinstance(body, dict) or set(body) - {'revision'}:
            return JSONResponse({'error':'Expected preview or a revision.'}, status_code=400)
        try:
            return webaccess.adopt(con, user['handle'], body.get('revision'))
        except (ValueError, agent.Error):
            return JSONResponse({'error':'Adoption failed or rules changed; preview and retry.'}, status_code=409)
    finally:
        con.close()


@app.post("/_hmc/routing/link")
async def routing_link(request: Request):
    """The board's wires (HMC#516, docs/architecture.md). from/to are board nodes:
    w:<pos> → a:<app> adds (on=1) or removes an upload rule's target; r:<id> → a:<app> sets a copy
    rule's target; s:<app> → r:<id> sets its source. Each goes through the same save as the form."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        src, dst, on = f.get("from", ""), f.get("to", ""), f.get("on", "1") == "1"
        err = None
        if src.startswith("w:") and dst.startswith("a:") and src[2:].isdigit():
            wf, pos, app_ = routing.workflows(con), int(src[2:]), dst[2:]
            if pos >= len(wf):
                err = "no such rule"
            else:
                ts = [t for t in wf[pos]["targets"] if t["app"] != app_]
                if on:
                    ts.append({"app": app_})
                wf[pos]["targets"] = ts
                err = routing.save_workflows(con, user["handle"], wf)
                err = err and ("a rule sends to at least one app" if "needs targets" in err else err)
        elif (src.startswith("r:") and dst.startswith("a:")) or (src.startswith("s:") and dst.startswith("r:")):
            rid = src[2:] if src.startswith("r:") else dst[2:]
            rs = routing.get_ruleset(con, rid)
            if not rs:
                err = "no such rule"
            elif not on:
                err = "a copy rule always has a source and a target; link another to change it"
            else:
                rs = {**rs, ("target" if src.startswith("r:") else "source"): (dst if src.startswith("r:") else src)[2:]}
                err = routing.save_ruleset(con, user["handle"], rs)
        else:
            err = "these two do not link"
        if err:
            return _routing_view(con, user, 400, rs_error=err)
        return RedirectResponse("/_hmc/routing?m=rb-linked" if on else "/_hmc/routing?m=rb-unlinked", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/routing/rulesets/{rs_id}/label")
def routing_rule_label(request: Request, rs_id: str):
    """The rule's hand-labelled sample (docs/architecture.md, "Labelling a sample")."""
    from . import measure
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        rs = routing.get_ruleset(con, rs_id)
        if not rs:
            return _not_found()
        sample = routing.label_sample(con, rs_id)
        item = next((s for s in sample if s["belongs"] is None), None)
        seen = None
        if item:
            st, body = routing.resolve(con, _issue, user["handle"], item["uri"])
            seen = body if st == 200 else None
        return _html(pages.label_page(user, rs, sample, item, seen, measure.LABEL_MIN))
    finally:
        con.close()


def _label_json(con, handle: str, rs_id: str) -> dict:
    from . import measure
    sample = routing.label_sample(con, rs_id)
    item = next((s for s in sample if s["belongs"] is None), None)
    if item:
        st, body = routing.resolve(con, _issue, handle, item["uri"])
        item = {**item, "seen": body if st == 200 else None}
    return {"sample": sample, "next": item, "label_min": measure.LABEL_MIN}


@app.get("/_hmc/api/routing/rulesets/{rs_id}/label")
def api_routing_label(request: Request, rs_id: str):
    """HMC#554: the rule's hand-labelled sample: every drawn item with its answer (null while
    open), the next open item resolved as the person sees it, and how many answers count."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not routing.get_ruleset(con, rs_id):
            return _not_found()
        return _label_json(con, user["handle"], rs_id)
    finally:
        con.close()


@app.put("/_hmc/api/routing/rulesets/{rs_id}/label")
async def api_routing_label_put(request: Request, rs_id: str):
    """{uri, belongs}: answer one item of the current draw; 404 for anything else."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not isinstance(body.get("belongs"), bool):
            return _bad("expected {\"uri\": ..., \"belongs\": true|false}")
        if not routing.set_label(con, user["handle"], rs_id, str(body.get("uri", "")), body["belongs"]):
            return _not_found()
        return _label_json(con, user["handle"], rs_id)
    finally:
        con.close()


@app.post("/_hmc/api/routing/rulesets/{rs_id}/undo")
async def api_routing_undo(request: Request, rs_id: str):
    """{confirm: "UNDO"}: remove every copy this rule made and stop it. The reply lists each
    receipt's result; a refused app deletion stays retryable. 409 without the word."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
    finally:
        con.close()
    results, err = await asyncio.to_thread(_undo_rule, user["handle"], rs_id, str(body.get("confirm", "")))
    if err:
        return JSONResponse({"error": err}, status_code=404 if err == "No such rule." else 409)
    return {"results": results}


def _kind_states_after(con, rs_id: str) -> None:
    """A person started or stopped a kind rule: its source shows the state on its link now, not at
    the next five-minute read (contract 2.5)."""
    rs = routing.get_ruleset(con, rs_id)
    if not rs or not routing.is_kind_rule(rs):
        return
    try:
        routing.send_kind_states(con, _issue, registry.get(con, rs["source"]))
    except Exception as ex:
        db.audit(con, routing.GOVERNOR, "route.kinds", rs["source"], type(ex).__name__)


@app.post("/_hmc/routing/rulesets/{rs_id}/{action}")
async def routing_rule_action(request: Request, rs_id: str, action: str):
    # Literal /enabled keeps its compatibility handler below. Unknown verbs are
    # refused here instead of interpreting arbitrary form fields as actions.
    if action == "enabled":
        return await routing_rule_enabled(request, rs_id)
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        rs = routing.get_ruleset(con, rs_id)
        if not rs:
            return _not_found()
        try:
            revision = int(f.get("revision", ""))
        except (ValueError, TypeError):
            revision = None
        err = None
        if action == "label":
            if not routing.set_label(con, user["handle"], rs_id, str(f.get("uri", "")), f.get("belongs") == "1"):
                return _not_found()
            return RedirectResponse(f"/_hmc/routing/rulesets/{quote(rs_id, safe='')}/label", status_code=303)
        if action in ('measure', 'start', 'stop', 'backfill', 'resume'):
            err = routing.transition(con, user['handle'], rs_id, action, revision, str(f.get('measurement', '')))
            _kind_states_after(con, rs_id)
        elif action == "again":
            results, pattern, bad = _receipt_filters(f)
            window, bad_window = _receipt_window(f)
            sources, _partial = await asyncio.to_thread(_content_filter_own, user, str(f.get("text") or ""))
            err = bad or bad_window or routing.request_again(con, user["handle"], rs_id, results, pattern, window, sources)
            if not err:
                return RedirectResponse(pages.panel_path("routing-rule-" + rs_id), status_code=303)
            return _receipts_view(con, request, user, error=err, status=409)
        elif action == "undo_shown":
            if f.get("confirm") != "1":
                return _receipts_view(con, request, user, error=i18n.t("receipts.undo_sure"), status=400)
            window, bad_window = _receipt_window(f)
            if bad_window:
                return _receipts_view(con, request, user, error=bad_window, status=400)
            undone, asked = await asyncio.to_thread(_undo_shown, user, rs_id, str(f.get("q") or ""), window,
                                                    str(f.get("text") or ""))
            return RedirectResponse(_back(f, "undone_all" if undone == asked else "undone_some"), status_code=303)
        elif action == "undo":
            results, err = await asyncio.to_thread(_undo_rule, user["handle"], rs_id, str(f.get("confirm", "")))
            if not err:
                # Show every result; a refused app deletion remains retryable.
                return _routing_view(con, user, undo_results=results, panel="routing-rule-" + rs_id)
        else:
            return _not_found()
        if err:
            return _routing_view(con, user, 409, rs_error=err, panel="routing-rule-" + rs_id)
        return RedirectResponse(pages.panel_path("routing-rule-" + rs_id), status_code=303)
    finally:
        con.close()


def _undo_shown(user, rs_id, pattern, window, text):
    con = db.connect(create=False)
    try:
        sources, _partial = _content_filter(con, user, text)
        return routing.undo_shown(con, _issue, user["handle"], rs_id, pattern.strip(), window, sources)
    finally:
        con.close()


def _undo_rule(actor, rs_id, confirmation):
    con = db.connect(create=False)
    try:
        return routing.undo_rule_copies(con, _issue, actor, rs_id, confirmation)
    finally:
        con.close()


@app.post("/_hmc/receipts/{rid}/wrong")
async def receipt_wrong(request: Request, rid: str):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if not rid.isdigit():
            return _not_found()
        st, reason = await asyncio.to_thread(_receipt_call, routing.wrong_copy, user, int(rid))
        if st != 200:
            return _receipts_view(con, request, user, status=st, error=reason)
        return RedirectResponse(_back(f, "undone"), status_code=303)
    finally:
        con.close()


async def routing_rule_enabled(request: Request, rs_id: str):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not routing.toggle_ruleset(con, user["handle"], rs_id, bool(f.get("enabled"))):
            return _not_found()
        if f.get("return_to") == "settings":
            return RedirectResponse(f"/_hmc/settings?m=saved#routing-rule-{quote(rs_id, safe='')}", status_code=303)
        return RedirectResponse(pages.panel_path("routing-rule-" + rs_id) + "?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/routing/rulesets")
async def routing_rulesets(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        rs = {"id": f.get("id", "").strip(), "label": f.get("label", "").strip(), "source": f.get("source", ""),
              "target": f.get("target", ""), "hint": f.get("hint", "").strip(),
              "prompts": f.get("prompts", "").splitlines(),
              "examples": [u.strip() for u in f.get("examples", "").splitlines() if u.strip()],
              "coupling": f.get("coupling", "").strip(), "enabled": bool(f.get("enabled"))}
        bad = [u for u in rs["examples"] if not routing.URI.match(u)]
        err = f"examples: not an hm:// address: {bad[0]}" if bad else routing.save_ruleset(con, user["handle"], rs)
        if err:
            known = any(r["id"] == rs["id"] for r in routing.rule_views(con))
            return _routing_view(con, user, 400, rs_typed=rs, rs_error=err,
                                 panel="routing-rule-" + (rs["id"] if known else "new"))
        return RedirectResponse(pages.panel_path("routing-rule-" + rs["id"]) + "?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/routing/readiness")
async def routing_readiness(request: Request):
    form = await request.form()
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        text = str(form.get("record") or "").strip()
        up = form.get("file")
        cap = measure._contract.CLASSIFY_MAX_BYTES
        if not text and up is not None and not isinstance(up, str):
            raw = await up.read(cap + 1)
            if len(raw) > cap:
                return _routing_view(con, user, 400, rd_error=i18n.t('rt.record_big'))
            text = raw.decode("utf-8", "replace").strip()
        if len(text.encode('utf-8')) > cap:
            return _routing_view(con, user, 400, rd_error=i18n.t('rt.record_big'))
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        err = routing.import_readiness(con, user["handle"], body) if body is not None else "not JSON"
        if err:
            return _routing_view(con, user, 400, rd_typed=text, rd_error=err)
        return RedirectResponse("/_hmc/routing?m=imported", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/routing/settings")
async def routing_settings(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = {k: f[k] for k in settings.ROUTING + settings.UPLOAD if k in f}
        clean, error = _checked(typed)
        if error:
            return _routing_view(con, user, 400, lim_typed=typed, lim_error=error)
        for key in [k for k in clean if clean[k] != settings.get(k, con)]:
            settings.put(con, user["handle"], key, clean[key])
        return RedirectResponse("/_hmc/routing?m=saved", status_code=303)
    finally:
        con.close()


# --- The person API (contract 1.12, §4 "The person API"; HMC#269, docs/architecture.md) -------
# A JSON twin of each screen for a native client. Every route calls the domain functions its
# HTML handler calls (accounts, access, links, attention, settings, central), so the two cannot
# disagree on what is allowed; only the reply differs. Auth is the routing API's: Bearer or the
# hm_access cookie, 401 without, 404 to a non-admin on an admin route, as the pages.

async def _json_body(request: Request):
    """(dict, None) or (None, the 400)."""
    try:
        body = await request.json() if (await request.body()).strip() else {}
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "expected a JSON object"}, status_code=400)
    return body, None


def _account_json(con, user) -> dict:
    # `language` is the household's, read-only here (hmkit 5.35.0, hmkit#228): settings/config
    # is admin only, and a non-admin's phone fell back to the device language for §13 labels.
    lang = central.ref_fields(central.get_ref(con, "hm/language")).get("value", "") or ""
    return {"handle": user["handle"], "display": user["display"], "email": user["email"] or "",
            "is_admin": bool(user["is_admin"]), "language": lang}


def _person_json(con, p, cols=None, levels=None, shown=None) -> dict:
    cols = access.columns(con) if cols is None else cols
    levels = access.rows(con) if levels is None else levels
    shown = links.shown(con) if shown is None else shown
    lv, failed = {}, {}
    for c in cols:
        r = levels.get((c["app"], p["handle"]))
        cur = r["level"] if r else "off"
        if "on" in access.options(c) and cur != "off":
            cur = "on"          # an on/off app's `user` reads `on`, as on the page
        lv[c["app"]] = cur
        if r and (r["error"] or not r["applied"]):
            failed[c["app"]] = r["error"] or "not applied"
    return {"handle": p["handle"], "display": p["display"], "email": p["email"] or "",
            "is_admin": bool(p["is_admin"]), "disabled": bool(p["disabled"]), "sign_in": bool(p["sign_in"]),
            "created": routing.iso(p["created"]), "access": lv, "failed": failed,
            "links": sorted(lid for lid, h in shown if h == p["handle"]),
            "passkeys": not p["passkeys_off"] if "passkeys_off" in p.keys() else True}


def _own_account(con, user) -> dict:
    """Account as its own person reads it: the People row and the profile (contract 2.3), which
    is the person's alone and never on an admin's People list."""
    return {**_account_json(con, user), "profile": profile.read(con, user["handle"]),
            "style": iconset.of(user)}


@app.get("/_hmc/api/account")
def api_account(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        return early or _own_account(con, user)
    finally:
        con.close()


@app.patch("/_hmc/api/account")
async def api_account_patch(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        # Style is checked before anything is written: a refused PATCH writes nothing.
        if "style" in body and body["style"] not in iconset.STYLES:
            return JSONResponse({"error": "style: " + " or ".join(iconset.STYLES)}, status_code=400)
        if "email" in body:
            if not isinstance(body["email"], str):
                return JSONResponse({"error": "email: a string"}, status_code=400)
            problem = accounts.update(con, user["handle"], user["handle"], email=body["email"])
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
        if "profile" in body:
            problem = profile.write(con, user["handle"], user["handle"], body["profile"])
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
        if "style" in body:
            iconset.put(con, user["handle"], body["style"])
        return _own_account(con, accounts.get(con, user["handle"]))
    finally:
        con.close()


# --- The sync board (contract 1.66 §4, syncboard.py) -------------------------------------------
# Any signed-in person, about themselves; another person's board is never readable.

@app.get("/_hmc/api/sync-board")
def api_sync_board(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        return early or JSONResponse(syncboard.read(con, user["handle"]), headers={"Cache-Control": "no-store"})
    finally:
        con.close()


@app.put("/_hmc/api/sync-board")
async def api_sync_board_put(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        st, out = syncboard.save(con, user["handle"], request.headers.get("if-match"), body)
        if st == 200:
            db.audit(con, user["handle"], "sync-board.save", user["handle"], f"revision {out['revision']}, {out['preset']}")
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


@app.put("/_hmc/api/sync-board/devices/{device}")
async def api_sync_board_device(request: Request, device: str):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        st, out = syncboard.report(con, user["handle"], device, body)
        return JSONResponse(out, status_code=st)
    finally:
        con.close()


def _sync_page(con, user, flash: str = "", error: str = "", status: int = 200):
    board = syncboard.read(con, user["handle"])
    app_ = con.execute("SELECT name FROM apps WHERE app=?", (board["app"],)).fetchone() if board["app"] else None
    return _html(pages.sync(user, board, app_["name"] if app_ else board["app"] or "", flash, error), status)


@app.get("/_hmc/sync")
def sync_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con)
        return early or _sync_page(con, user, _msg(request))
    finally:
        con.close()


@app.post("/_hmc/sync")
async def sync_submit(request: Request):
    """The page's two forms as one `PUT sync-board`: a preset alone, or every row and cleanup."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con)
        if early:
            return early
        if f.get("preset"):
            body = {"preset": f["preset"]}
        else:
            days = f.get("after_days", "").strip()
            if days and not days.isdigit():
                return _sync_page(con, user, error=i18n.t("sync.err_days"), status=400)
            body = {"sync": f.get("sync") == "on",
                    "rows": {k[4:]: v for k, v in f.items() if k.startswith("row:")},
                    "cleanup": {"after_days": int(days) if days else None, "keep_favourites": f.get("keep_favourites") == "on"}}
        st, out = syncboard.save(con, user["handle"], f.get("revision", ""), body)
        if st == 412:
            return _sync_page(con, user, error=i18n.t("sync.err_stale"), status=409)
        if st != 200:
            return _sync_page(con, user, error=out["error"], status=400)
        db.audit(con, user["handle"], "sync-board.save", user["handle"], f"revision {out['revision']}, {out['preset']}")
        return RedirectResponse("/_hmc/sync?m=sync", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/api/account/passphrase")
async def api_account_passphrase(request: Request):
    """The epoch moves, so every refresh token dies; the caller gets a new pair (login's body)."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con)
        if early:
            return early
        problem = accounts.change_own(con, user["handle"], str(body.get("current") or ""), str(body.get("new") or ""))
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        out = _grant(con, accounts.active(con, user["handle"]))
    finally:
        con.close()
    resp = JSONResponse(out)
    _set_cookies(resp, out["access_token"], out["refresh_token"])
    return resp


def _attention_json(con, handle: str) -> dict:
    found = attention.for_user(attention.items(con), handle)
    items = []
    for i in attention.listed(found):
        up = None
        if i.get("update"):
            app_ = i["key"][6:].split("@")[0]
            act = i["update"]["action"].rsplit("/", 1)[1]
            up = {"app": app_, "tag": i["update"]["tag"], "running": i["update"].get("running", ""),
                  "busy": ops.busy(app_) if app_ != "hmc" else False, "action": "hmc" if app_ == "hmc" else act}
        a = i["ack"]
        items.append({"key": i["key"], "severity": i["severity"], "text": i["text"], "href": i["href"],
                      "ack": {"by": a["by"], "at": routing.iso(a["at"]), "reason": a["reason"] or ""} if a else None,
                      "update": up, "subject": i.get("subject", ""), "status": i.get("status", ""),
                      "reason": i.get("reason", ""), "facts": i.get("facts", []),
                      "app": i.get("app"), "badge": i.get("badge")})     # 1.51, spec §4
    return {"summary": attention.summary(found), "items": items}


@app.get("/_hmc/api/attention")
def api_attention(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or _attention_json(con, user["handle"])
    finally:
        con.close()


@app.post("/_hmc/api/attention/ack")
async def api_attention_ack(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        why = attention.acknowledge(con, user["handle"], str(body.get("key") or ""), str(body.get("reason") or ""),
                                    body.get("dismiss") is True)
        if why:
            return JSONResponse({"error": why}, status_code=400)
        return _attention_json(con, user["handle"])
    finally:
        con.close()


@app.get("/_hmc/api/people")
def api_people(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        cols, levels, shown = access.columns(con), access.rows(con), links.shown(con)
        return {"people": [_person_json(con, p, cols, levels, shown) for p in accounts.all_users(con)],
                "apps": [{"app": c["app"], "name": c["name"], "levels": list(access.options(c))} for c in cols],
                "links": [{"id": l["id"], "label": l["name"]} for l in links.all_links(con)]}
    finally:
        con.close()


@app.post("/_hmc/api/people")
async def api_people_new(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        problem = accounts.create(con, user["handle"], str(body.get("handle") or ""), str(body.get("display") or ""),
                                  str(body.get("passphrase") or ""), body.get("is_admin") is True,
                                  sign_in=body.get("sign_in") is not False)
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        return JSONResponse(_person_json(con, accounts.get(con, str(body["handle"]))), status_code=201)
    finally:
        con.close()


@app.get("/_hmc/api/people/{handle}")
def api_person(handle: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = accounts.get(con, handle)
        return _person_json(con, p) if p else _not_found()
    finally:
        con.close()


@app.patch("/_hmc/api/people/{handle}")
async def api_person_patch(handle: str, request: Request):
    """People's profile, admin and disable actions in one call; each part as the page does it."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = accounts.get(con, handle)
        if not p:
            return _not_found()
        for k, t in (("display", str), ("email", str), ("is_admin", bool), ("disabled", bool)):
            if k in body and not isinstance(body[k], t):
                return JSONResponse({"error": f"{k}: wrong type"}, status_code=400)
        changes = {k: body[k] for k in ("display", "email", "is_admin", "disabled") if k in body}
        if "display" in changes and not changes["display"].strip():
            changes["display"] = p["handle"]
        problem = accounts.update(con, user["handle"], p["handle"], **changes) if changes else None
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        # A profile or disable change reaches every app from `app/state` (people) at once; nothing
        # is sent to them (contract 2.0).
        return _person_json(con, accounts.get(con, p["handle"]))
    finally:
        con.close()


@app.put("/_hmc/api/people/{handle}/access")
async def api_person_access(handle: str, request: Request):
    """People's one Save for one person: each level HMC's own row, applied at once, and the link tiles."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = accounts.get(con, handle)
        if not p:
            return _not_found()
        want_lv, want_ln = body.get("levels") or {}, body.get("links") or {}
        if not isinstance(want_lv, dict) or not isinstance(want_ln, dict):
            return JSONResponse({"error": "levels and links are objects"}, status_code=400)
        cols = {c["app"]: c for c in access.columns(con)}
        for a, lv in want_lv.items():
            if a not in cols or lv not in access.options(cols[a]):
                return JSONResponse({"error": f"{a}: unknown app or level"}, status_code=400)
        for lid, on in want_ln.items():
            if not isinstance(on, bool) or not links.get(con, lid):
                return JSONResponse({"error": f"{lid}: unknown link"}, status_code=400)
        cur = _person_json(con, p, list(cols.values()))
        failed = []
        for a, lv in want_lv.items():
            if lv == cur["access"][a]:
                continue
            row = registry.get(con, a)
            problem = access.set_level(con, user["handle"], row, p["handle"], lv)
            if problem:
                failed.append(f"{row['name']}: {problem}")
        for lid, on in want_ln.items():
            if on != (lid in cur["links"]):
                links.set_shown(con, user["handle"], lid, p["handle"], on)
        out = _person_json(con, p)
        if failed:
            return JSONResponse({"error": "Not applied: " + "; ".join(failed), **out}, status_code=502)
        return out
    finally:
        con.close()


@app.post("/_hmc/api/people/{handle}/passphrase")
async def api_person_passphrase(handle: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = accounts.get(con, handle)
        if not p:
            return _not_found()
        if body.get("allow_sign_in") is True:
            # A person who did not sign in may from now on; the passphrase is shown once, as a reset's.
            pw = accounts.allow_sign_in(con, user["handle"], p["handle"])
            return {"passphrase": pw} if pw else JSONResponse({"error": "this person signs in already"},
                                                                status_code=400)
        if body.get("reset") is True and demo.fixed(con, p["handle"]):
            return _bad(demo.FIXED)
        if body.get("reset") is True:
            # Shown once, in this reply, never in a URL or a log (onboarding.md §4).
            return {"passphrase": accounts.reset_passphrase(con, user["handle"], p["handle"])}
        problem = accounts.set_passphrase(con, user["handle"], p["handle"], str(body.get("passphrase") or ""))
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        return _person_json(con, p)
    finally:
        con.close()


# Settings as hm-settings/1 (§6): HMC's dotted keys as words, the household refs by their names.
_REF_KEYS = {"timezone": "hm/timezone", "language": "hm/language", "theme": "hm/theme", "openai_key": "llm/openai",
             "anthropic_key": "llm/anthropic", "gemini_key": "llm/gemini"}
_SETTING_GROUP = {**{k: "operations" for k in settings.OPERATIONS}, **{k: "attention" for k in settings.ATTENTION},
                  **{k: "routing" for k in settings.ROUTING}, **{k: "upload" for k in settings.UPLOAD},
                  **{k: "audit" for k in settings.AUDIT},
                  "alarm.tg_chat": "alarm", "ai.tier": "ai", "ai.ollama": "ai", "ai.host_watts": "ai",
                  "ai.review_auto": "ai", "ai.review_every": "ai", "ai.model_feed": "ai",
                  **{k: "location" for k in settings.LOCATION}, "modules": "modules"}
_SETTING_INT = set(settings.RANGES)       # how a key is drawn lives in settings (RANGES, CHOICES)


def _default_apps(con) -> list:
    """routing.default_app's choices: the apps that take uploads, after "the first that can"."""
    return [("", "First app that accepts the type")] + [(r["app"], r["app"]) for r in routing.apps_with(con, "ingest")]


def _setting_choices(con, key: str) -> list | None:
    current = settings.get(key, con)
    if key == "routing.default_app":
        return settings.choices(key, current, _default_apps(con))
    return settings.choices(key, current)


def _schema_row(con, key: str, group: str) -> dict:
    _, default, _, label, what, _ = settings.KEYS[key]
    opts = _setting_choices(con, key)
    typ = ("int" if key in _SETTING_INT else "enum" if opts is not None else
           "url" if key in settings.URLS else "string")
    d = {"key": _word(key), "layer": "instance", "type": typ, "label": label, "help": what, "group": group,
         "default": _setting_value(key, default)}
    if opts is not None:
        d["choices"] = [v for v, _ in opts]
    d.update(_LOCATION_SCHEMA.get(key, {}))
    return d


# docs/architecture.md: what a native client needs to draw Location like the page does, in
# contract 1.34's words (§6): depends_on keeps a field off until the one above is set,
# choices_url lists a country's cities, each filling the timezone, and action is Ask AI, which
# sends only what it names: never the address.
_LOCATION_SCHEMA = {
    "location.city": {"depends_on": "location_country", "choices_url": "/_hmc/api/geo/cities?country={location_country}"},
    "location.zip": {"depends_on": "location_city"},
    "location.address": {"depends_on": "location_zip"},
    "ai.kwh_price": {"action": {"label": "Ask AI", "url": "/_hmc/api/settings/kwh-price/ask",
                                "sends": ["location_country", "location_city", "location_zip", "ai_currency"]}},
    "ai.kwh_price_as_of": {"layer": "deploy"},     # read-only: HMC dates the price when it changes
}


def _word(key: str) -> str:
    return key.replace(".", "_")


def _setting_value(key: str, raw: str):
    return int(raw) if key in _SETTING_INT and raw.lstrip("-").isdigit() else raw


def _settings_schema(con) -> dict:
    out = []
    for word, rid in _REF_KEYS.items():
        meta = pages.CATALOG_META[rid]
        if meta["secret"]:
            out.append({"key": word, "layer": "instance", "type": "secret",
                        "ref": "llm" if rid == "llm/openai" else rid, "label": meta["label"],
                        "group": "household"})
        else:
            out.append({"key": word, "layer": "instance", "type": "enum", "label": meta["label"], "group": "household",
                        "choices": [c for c, _ in meta["choices"]]})
    out.append({"key": "alarm_token", "layer": "instance", "type": "secret", "label": "Alarm bot token",
                "help": "Telegram bot token. Kept only after Telegram accepts it.", "group": "alarm"})
    out += [_schema_row(con, key, group) for key, group in _SETTING_GROUP.items()]
    country = next(r for r in out if r["key"] == "location_country")
    country["type"] = "enum"
    country["choices"] = [""] + [c for c, _ in places.countries()]
    country["choices_labels"] = {c: n for c, n in places.countries()}
    return {"schema": "hm-settings/1", "settings": out}


def _settings_config(con) -> dict:
    vals = {}
    for word, rid in _REF_KEYS.items():
        row = central.get_ref(con, rid)
        if pages.CATALOG_META[rid]["secret"]:
            fp = row["secret_fp"] if row else None
            vals[word] = {"set": bool(fp), "owner": "hmc", "ref": None, "source": "page" if fp else "default",
                          **({"fp": fp} if fp else {})}
        else:
            v = central.ref_fields(row).get("value", "")
            vals[word] = {"value": v, "owner": "hmc", "ref": None, "source": "page" if row else "default"}
    st = settings.alarm_state()
    token, src = settings.alarm_token()
    vals["alarm_token"] = {"set": bool(token), "owner": "hmc", "ref": None,
                           "source": {"saved": "page", "environment": "env"}.get(src, "default"),
                           **({"fp": central.fp(token)} if token else {})}
    for key in _SETTING_GROUP:
        v, src = settings.source(key, con)
        vals[_word(key)] = {"value": _setting_value(key, v), "owner": "hmc", "ref": None,
                            "source": {"saved": "page", "environment": "env"}.get(src, "default")}
    return {"values": vals}


@app.post("/_hmc/api/settings/alarm/test")
async def api_alarm_test(request: Request):
    """HMC#554: Send test. One message with the token and chat in effect; 200 with Telegram's
    answer when it was delivered, 409 when either is unset, 502 when Telegram refused it."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        token, _ = settings.alarm_token()
        chat, _ = settings.alarm_chat()
        if not (token and chat):
            return JSONResponse({"error": "set the bot token and the chat id first"}, status_code=409)
        status, why = await asyncio.to_thread(
            settings.tg_send, token, chat, f"HMC test alarm from {config.ORIGIN}, sent by {user['handle']}.")
        db.audit(con, user["handle"], "alarm-test", "telegram", f"http={status}")
        if status != 200:
            return JSONResponse({"error": f"Telegram answered {why}"}, status_code=502)
        return {"result": f"Telegram answered {why}"}
    finally:
        con.close()


def _ref_json(con, ref_id: str) -> dict:
    row = central.get_ref(con, ref_id)
    secret = central.is_secret_ref(ref_id)
    out = {"ref": ref_id, "secret": secret,
           "holdings": [{k: h[k] for k in ("app", "key", "fp", "status", "detail", "pushed_at")}
                        for h in central.holdings_for_ref(con, ref_id)]}
    if secret:
        out.update({"set": bool(row and row["secret_fp"]), "fp": row["secret_fp"] if row else None,
                    "stored": bool(row and row["secret_enc"])})
    else:
        out["fields"] = central.ref_fields(row)
    return out


@app.get("/_hmc/api/settings/refs/{ref_id:path}")
def api_settings_ref(ref_id: str, request: Request):
    """HMC#554: one household ref's page as JSON: its value (a secret's fingerprint only) and
    which apps hold it, with each holding's push status."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if ref_id not in central.CATALOG:
            return _not_found()
        return _ref_json(con, ref_id)
    finally:
        con.close()


@app.post("/_hmc/api/settings/refs/{ref_id:path}/forget")
def api_settings_ref_forget(ref_id: str, request: Request):
    """HMC#554: drop a secret ref's sealed value, keep its fingerprint (central.forget_secret)."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if ref_id not in central.CATALOG or not central.is_secret_ref(ref_id):
            return _not_found()
        central.forget_secret(con, user["handle"], ref_id)
        return _ref_json(con, ref_id)
    finally:
        con.close()


@app.get("/_hmc/api/settings/schema")
def api_settings_schema(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or _settings_schema(con)
    finally:
        con.close()


@app.get("/_hmc/api/settings/config")
def api_settings_config(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or _settings_config(con)
    finally:
        con.close()


@app.put("/_hmc/api/settings/config")
async def api_settings_put(request: Request):
    """§6 all or nothing: every value is checked (the alarm token with Telegram) before any is written."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return await _settings_write(con, user, body)
    finally:
        con.close()


async def _settings_write(con, user, body):
    """The PUT's write, shared with declarations apply: all checked, then all written."""
    by_word = {_word(k): k for k in _SETTING_GROUP}
    if not body:
        return JSONResponse({"error": "expected {\"<key>\": {\"value\": v}}"}, status_code=400)
    plain, refs, token = {}, {}, None
    for word, entry in body.items():
        if not isinstance(entry, dict) or "value" not in entry:
            return JSONResponse({"error": f"{word}: expected {{\"value\": v}}"}, status_code=400)
        v = entry["value"]
        if word == "ai_kwh_price_as_of":
            return JSONResponse({"error": f"{word}: read-only, set when the price changes"}, status_code=400)
        if word in by_word:
            key = by_word[word]
            if key in _SETTING_INT and (not isinstance(v, int) or isinstance(v, bool)):
                return JSONResponse({"error": f"{word}: an integer"}, status_code=400)
            if key not in _SETTING_INT and not isinstance(v, str):
                return JSONResponse({"error": f"{word}: a string"}, status_code=400)
            try:
                plain[key] = settings.check(key, str(v))
            except ValueError as e:
                return JSONResponse({"error": f"{word}: {e}"}, status_code=400)
        elif word in _REF_KEYS:
            rid = _REF_KEYS[word]
            if not isinstance(v, str) or (pages.CATALOG_META[rid]["secret"] and not v.strip()):
                return JSONResponse({"error": f"{word}: a non-empty string"}, status_code=400)
            if not pages.CATALOG_META[rid]["secret"] and not pages.choice_ok(rid, v.strip()):
                return JSONResponse({"error": f"{word}: choose one of the listed values"}, status_code=400)
            refs[rid] = pages.current_choice(rid, v.strip())
        elif word == "alarm_token":
            if not isinstance(v, str) or not v.strip():
                return JSONResponse({"error": "alarm_token: a non-empty string"}, status_code=400)
            token = v.strip()
        else:
            return JSONResponse({"error": f"{word}: unknown key"}, status_code=400)
    if token:
        result = await asyncio.to_thread(settings.check_bot, token)
        if not result["ok"]:
            db.audit(con, user["handle"], "alarm-token-refused", "telegram", f"fp={central.fp(token)}")
            return JSONResponse({"error": "alarm_token: Telegram refused it: " + result["detail"]}, status_code=400)
        settings.alarm_save(token, result)
        db.audit(con, user["handle"], "alarm-token-set", "telegram", f"fp={central.fp(token)} bot={result['bot'] or ''}")
    if any(k in settings.LOCATION for k in plain):
        try:
            plain.update(_location_values(con, plain, refs))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    for key, v in plain.items():
        if key == "modules":               # installs what a module turned on is missing
            modules.save(con, user["handle"], v)
        elif v != settings.get(key, con):  # an unchanged value must not pin the env seed
            settings.put(con, user["handle"], key, v)
    for rid, v in refs.items():
        secret = pages.CATALOG_META[rid]["secret"]
        central.upsert_ref(con, user["handle"], rid, {} if secret else {"value": v}, v if secret else None)
    if "hm/timezone" in refs or any(k in settings.LOCATION for k in plain):
        _hold_home(con, user["handle"])
    return _settings_config(con)


# --- Declarations (hm#325 step 1, docs/architecture.md) ------------------------------------

def _declared(con) -> dict:
    return declare.export(_settings_config(con), _app_state(con))


def _app_state(con) -> dict:
    """declare.apps with each app's declared files (appfiles.py); a file that cannot be read is
    `files_error`, which holds that app's file changes and fails the export."""
    state = declare.apps(con)
    for app_, st in state.items():
        if appfiles.specs(app_):
            try:
                st["files"] = appfiles.read("declarations", app_)
            except appfiles.Error as e:
                st["files_error"] = str(e)
    return state


def _install_of(con, app_: str, want: dict) -> tuple[str | None, dict, str | None]:
    """(catalogue product, tags, None) that installs a missing app, or (None, {}, why)."""
    if app_ in catalogue.NAMES:         # an HM app (HMC#311): its newest tag, Update moves it after
        return (app_, {}, None) if app_ not in catalogue.taken(con) else (None, {}, "already in HMC")
    for c in catalogue.entry_rows(con):
        if app_ in c["apps"] and c["deploy"]:
            doc = catalogue.entries()[c["product"]]
            tags = {app_: want["tag"]} if "tag" in want else {}
            bad = ([c["why"]] if c["why"] else []) + catalogue.carry_errors(doc, {}, {}) \
                + catalogue.tag_errors(doc, tags)
            if bad:
                return None, {}, "; ".join(bad)
            return c["product"], tags, None
    return None, {}, "no catalogue entry installs it"


def _why_not(con, doc: dict) -> dict:
    """declare.plan's `why`: each app change of the document that cannot be applied."""
    cur, why = declare.apps(con), {}
    for app_, want in (doc.get("apps") or {}).items():
        if app_ == "hmc":
            why[app_] = "HMC updates itself from its own Update button"
        elif ops.busy(app_):
            why[app_] = "another operation is running"
        elif app_ not in cur:
            why[app_] = _install_of(con, app_, want)[2]
        else:
            if "tag" in want and not ops.TAG.match(want["tag"]):
                why[f"{app_}.tag"] = "not an image tag"
            if "image" in want and not REPO.match(want["image"]):
                why[f"{app_}.image"] = "a repository is host/path, no tag"
            if "overrides" in want and ops.settings(con, app_)["baseline"] is None:
                why[f"{app_}.overrides"] = "no shipped baseline to apply overrides over"
            if want.get("public") and not edge.HOST.match(want["public"]):
                why[f"{app_}.public"] = "not a hostname"
    return {k: v for k, v in why.items() if v}


def _plan(con, doc: dict) -> list[dict]:
    state, why = _app_state(con), _why_not(con, doc)
    why.update({f"{a}.files": st["files_error"] for a, st in state.items() if "files_error" in st})
    return declare.plan(declare.export(_settings_config(con), state), doc, why)


def _check_apps(steps: dict, who: str) -> tuple[dict, str | None]:
    """{app: (manifest, image)} to store for every app whose image or overrides change, all
    checked by the agent before any is written; or the first refusal."""
    con = _con()
    try:
        out = {}
        for app_, st in steps.items():
            if "image" not in st and "overrides" not in st:
                continue
            s = ops.settings(con, app_)
            m = s["manifest"]
            wanted = (overrides.compose(s["baseline"], st["overrides"], m) if "overrides" in st
                      else overrides.strip(m))
            image = f"{st['image']}:{ops.repo_tag(m['image'])}" if "image" in st else None
            try:
                out[app_] = ops.check_manifest(con, app_, wanted, who, image)
            except ops.SettingsError as e:
                return {}, f"{app_}: {e}"
        return out, None
    finally:
        con.close()


def _op_ok(op: int) -> bool:
    con = _con()
    try:
        row = con.execute("SELECT state FROM ops WHERE id=?", (op,)).fetchone()
        return bool(row) and row["state"] == "ok"
    finally:
        con.close()


def _write_files(steps: dict, wanted: dict, who: str) -> str | None:
    """Writes each changed app file from the document (appfiles.py), before anything else of
    the apply; the first refusal, or None. The restart that reads them is _declared_app's."""
    for app_, st in sorted(steps.items()):
        for key in st.get("files", []):
            try:
                appfiles.write(who, app_, key, wanted[app_]["files"][key])
            except appfiles.Error as e:
                return str(e)
    return None


def _declared_app(app_: str, st: dict, who: str) -> None:
    """One app's changes on its ops thread, in order: Update (the stored manifest, the tag), or
    a restart when only its files changed, then the public name. A step that fails stops the
    ones after it; its op row says why."""
    if "files" in st and not {"image", "tag", "overrides"} & set(st):
        if not _op_ok(ops.restart(app_, who)):
            return
    if {"image", "tag", "overrides"} & set(st):
        con = _con()
        try:
            tag = st.get("tag") or ops.repo_tag(ops.settings(con, app_)["manifest"]["image"])
        finally:
            con.close()
        if not _op_ok(ops.update(app_, tag, who, _issue)):
            return
    if "public" in st:
        con = _con()
        try:
            row = edge.get(con, app_)
        finally:
            con.close()
        if row and not _op_ok(edge.retire(app_, who)):
            return
        if st["public"]:
            edge.publish(app_, st["public"], who)


def _start_apps(con, steps: dict, who: str, wanted: dict) -> tuple[list[str], dict]:
    """Start each app's thread and at most one install. ([started app], {app: why not})."""
    started, failed, installing = [], {}, False
    for app_, st in sorted(steps.items()):
        if "install" in st:
            if installing:
                failed[app_] = "one install at a time: apply again when it is done"
                continue
            product, tags, why = _install_of(con, app_, wanted.get(app_) or {})
            if not why:
                why = (_apply_apps(who, [(product, {})]) if product in catalogue.NAMES
                       else None if catalogue.install_product(product, who, tags=tags)
                       else "an install is already running")
            if why:
                failed[app_] = why
                continue
            installing = True
        else:
            try:
                ops.run_in_thread(app_, _declared_app, app_, st, who)
            except ops.Busy as e:
                failed[app_] = str(e)
                continue
        started.append(app_)
    return started, failed


@app.get("/_hmc/api/declarations")
def api_declarations(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        state = _app_state(con)
        bad = [st["files_error"] for st in state.values() if "files_error" in st]
        if bad:
            return JSONResponse({"error": "; ".join(bad)}, status_code=502)
        return declare.export(_settings_config(con), state)
    finally:
        con.close()


@app.get("/_hmc/api/declarations/facts")
def api_declarations_facts(request: Request):
    """The export as a menu `facts` read (menu.py): its parts under `values`."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        doc = _declared(con)
        return {"values": {k: doc[k] for k in ("settings", "secrets", "apps")}}
    finally:
        con.close()


async def _declarations_doc(request: Request, confirm: str | None = None):
    """The document from the body: the document itself, or a native menu form's `{document:
    lines}` (menu.py), which for `confirm` must also carry that word (the menu's 400)."""
    body, early = await _json_body(request)
    if early:
        return None, early
    if "document" in body and "declarations" not in body:
        if confirm and body.get("confirm") != confirm:
            return None, JSONResponse({"error": f"confirm must be {confirm}"}, status_code=400)
        raw = body["document"]
        body, why = _declarations_text("\n".join(raw) if isinstance(raw, list) else str(raw))
        if why:
            return None, JSONResponse({"error": why}, status_code=400)
    errs = declare.errors(body)
    if errs:
        return None, JSONResponse({"error": "; ".join(errs)}, status_code=400)
    return body, None


@app.post("/_hmc/api/declarations/plan")
async def api_declarations_plan(request: Request):
    """What applying the document would change. Writes nothing."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        doc, early = await _declarations_doc(request)
        return early or {"changes": _plan(con, doc)}
    finally:
        con.close()


async def _apply_declarations(con, user, doc: dict):
    """Applies what the plan marks `apply`: shared by the API and the System page. Every app
    manifest is checked by the agent, then the settings written through the settings config's
    write (all or nothing), then the manifests stored and each app's work started on its ops
    thread (an Update, the public name) with at most one install. {applied, failed, changes},
    or the refusal as a JSONResponse: app work lands after the answer, so plan again to see it."""
    who = user["handle"]
    changes = _plan(con, doc)
    body, steps = declare.settings_body(changes), declare.app_steps(changes)
    manifests, refused = await asyncio.to_thread(_check_apps, steps, who)
    if refused:
        return JSONResponse({"error": refused}, status_code=400)
    refused = await asyncio.to_thread(_write_files, steps, doc.get("apps") or {}, who)
    if refused:
        return JSONResponse({"error": refused}, status_code=400)
    if body:
        out = await _settings_write(con, user, body)
        if isinstance(out, JSONResponse):
            return out
        db.audit(con, who, "declarations-apply", "settings", ",".join(sorted(body)))
    for app_, m in manifests.items():
        ops.save_settings(con, app_, manifest=m)
        db.audit(con, who, "ops.deployment", app_, "declarations")
    started, failed = _start_apps(con, steps, who, doc.get("apps") or {})
    if started:
        db.audit(con, who, "declarations-apply", "apps", ",".join(started))
    applied = sorted(body) + sorted(c["key"] for c in changes
                                    if c["part"] in ("apps", "files")
                                    and c["key"].partition(".")[0].partition(":")[0] in started
                                    and c["apply"])
    return {"applied": applied, "failed": failed, "changes": _plan(con, doc)}


@app.post("/_hmc/api/declarations/apply")
async def api_declarations_apply(request: Request):
    """Applies what the plan marks `apply` (_apply_declarations)."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        doc, early = await _declarations_doc(request, confirm="apply")
        return early or await _apply_declarations(con, user, doc)
    finally:
        con.close()


def _declarations_text(text: str) -> tuple[dict | None, str]:
    """(document, None) from the page's pasted text, or (None, why)."""
    try:
        doc = json.loads(text) if text.strip() else None
    except ValueError as e:
        return None, f"not JSON: {e}"
    errs = ["paste the document"] if doc is None else declare.errors(doc)
    return (None, "; ".join(errs)) if errs else (doc, "")


@app.post("/_hmc/system/declarations")
async def system_declarations(request: Request):
    """System › Declarations (part C): plan a pasted document, then apply it. The same calls
    as the API, so the page and a client see the same changes."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        text = f.get("document", "")
        doc, error = _declarations_text(text)
        if error:
            return _html(_system_page(con, user, declarations=pages.declarations_fold(text, error=error)), 400)
        if f.get("action") != "apply":
            return _html(_system_page(con, user, declarations=pages.declarations_fold(text, _plan(con, doc))))
        out = await _apply_declarations(con, user, doc)
        if isinstance(out, JSONResponse):
            why = json.loads(out.body)["error"]
            return _html(_system_page(con, user, declarations=pages.declarations_fold(
                text, _plan(con, doc), error=i18n.t("decl.refused", why=why))), 400)
        return _html(_system_page(con, user, declarations=pages.declarations_fold(text, out["changes"], out)))
    finally:
        con.close()


# --- Registry as JSON (contract 1.12 Part B, hmkit 5.31; HMC#269) -----------------------------
# Same domain calls as the Registry and app pages (registry, access, services, links, central).

def _app_json(row) -> dict:
    doc = json.loads(row["contract"])
    return {"app": row["app"], "name": row["name"], "label": row["label"] or "", "version": str(doc.get("version", "")),
            "state": row["state"], "base_path": row["base_path"], "upstream": row["upstream"],
            "icon": doc.get("icon"), "health": doc.get("health"),
            "enrolled": routing.iso(row["enrolled_at"])}


def _app_detail_json(con, user, row) -> dict:
    try:
        mine = ops.app_row(con, user["handle"], row["app"], cached=True)
    except agent.Unreachable:
        mine = None
    rep = services.report(con, row)
    return {**_app_json(row), "ops": mine, "backup": rep["backup"],
            "monitoring": rep["monitoring"]}


def _link_json(l) -> dict:
    return {"id": l["id"], "label": l["name"], "url": l["url"],
            "icon": f"/_hmc/links/{l['id']}/icon" if l["icon"] else None}


def _reg_app(request, con, app_: str):
    """(user, row, None) for an admin and a non-adapter app this registry knows, else the reply."""
    user, early = _routing_user(request, con, admin=True)
    if early:
        return None, None, early
    row = registry.get(con, app_)
    if not row or row["state"] == "adapter":
        return None, None, _not_found()
    return user, row, None


@app.get("/_hmc/api/registry")
def api_registry(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        rows = registry.all_apps(con)
        enrolled = {r["app"] for r in rows}
        managed = [r["app"] for r in con.execute("SELECT app FROM app_ops WHERE manifest IS NOT NULL ORDER BY app")
                   if r["app"] not in enrolled]
        try:
            cat = catalogue.entry_rows(con)
        except ValueError:
            cat = []
        return {"apps": [_app_json(r) for r in rows if r["state"] != "adapter"], "managed": managed,
                "links": [_link_json(l) for l in links.all_links(con)], "catalogue": cat}
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}")
def api_registry_app(app_: str, request: Request):
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        return early or _app_detail_json(con, user, row)
    finally:
        con.close()


@app.patch("/_hmc/api/registry/{app_}")
async def api_registry_rename(app_: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        if not isinstance(body.get("label", ""), str):
            return JSONResponse({"error": "label: a string"}, status_code=400)
        registry.rename(con, user["handle"], app_, body.get("label", ""))
        catalogue.display_env(con, app_)
        return _app_detail_json(con, user, registry.get(con, app_))
    finally:
        con.close()


@app.post("/_hmc/api/registry/{app_}/recheck")
def api_registry_recheck(app_: str, request: Request):
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        registry.recheck(con, user["handle"], app_)
        return _app_detail_json(con, user, registry.get(con, app_))
    finally:
        con.close()


def _reg_backup_app(request, con, app_: str):
    """As _reg_app, and also a catalogue app HMC deployed (contract 1.24): the web gives its
    adapter page a Backup fold (_adapter_folds), so the menu does too."""
    user, early = _routing_user(request, con, admin=True)
    if early:
        return None, None, early
    row = registry.get(con, app_)
    if not row or (row["state"] == "adapter" and ops.settings(con, app_)["manifest"] is None):
        return None, None, _not_found()
    return user, row, None


def _backup_values(con, row, leaf: str) -> dict:
    """The 1.24 reads of the Backup forms: what is set now, as the form's own keys."""
    if leaf == "state":
        return {"values": pages.backup_facts(services.schedule_state(con, row["app"]))}
    if leaf == "backup":
        return {"values": {"enrolled": bool(services.enrolled(con, row["app"], "backup"))}}
    st = services.schedule_state(con, row["app"])
    return {"values": {"yaml": pages.schedule_yaml(st) if st and not st.get("error") else ""}}


async def _reg_service(request: Request, app_: str, act, leaf: str | None = None):
    """Backup and Monitoring writes: `act(con, user, row, body)` raises services.Step for a refusal.
    `leaf` names a Backup write, which a catalogue app HMC deployed may take too (1.24); it
    answers the form's read, as it has no Registry detail."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, row, early = (_reg_backup_app if leaf else _reg_app)(request, con, app_)
        if early:
            return early
        try:
            problem = act(con, user, row, body)
        except services.Step as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        if row["state"] == "adapter":
            return _backup_values(con, row, leaf)
        return _app_detail_json(con, user, registry.get(con, app_))
    finally:
        con.close()


def _backup_enroll(con, user, row, body):
    if not isinstance(body.get("enrolled"), bool):
        return "enrolled: true or false"
    (services.enroll_backup if body["enrolled"] else services.unenroll_backup)(con, row["app"], user["handle"])


def _backup_run(con, user, row, body):
    services.run_app(con, row["app"], user["handle"])


def _backup_schedule(con, user, row, body):
    if not isinstance(body.get("yaml"), str):
        return "yaml: a string"
    services.set_schedule(con, row["app"], body["yaml"], user["handle"])


def _monitoring(con, user, row, body):
    if "enrolled" not in body and "on" not in body:
        return "expected enrolled or on"
    if "enrolled" in body:
        if not isinstance(body["enrolled"], bool):
            return "enrolled: true or false"
        (services.enroll_monitoring if body["enrolled"] else services.unenroll_monitoring)(
            con, row["app"], user["handle"])
    if "on" in body:
        if not isinstance(body["on"], list) or not all(isinstance(c, str) for c in body["on"]):
            return "on: a list of checks"
        services.set_checks(con, row["app"], set(body["on"]), user["handle"])


@app.put("/_hmc/api/registry/{app_}/backup")
async def api_registry_backup(app_: str, request: Request):
    return await _reg_service(request, app_, _backup_enroll, "backup")


@app.post("/_hmc/api/registry/{app_}/backup/run")
async def api_registry_backup_run(app_: str, request: Request):
    return await _reg_service(request, app_, _backup_run, "backup")


@app.put("/_hmc/api/registry/{app_}/backup/schedule")
async def api_registry_backup_schedule(app_: str, request: Request):
    return await _reg_service(request, app_, _backup_schedule, "schedule")


@app.put("/_hmc/api/registry/{app_}/monitoring")
async def api_registry_monitoring(app_: str, request: Request):
    return await _reg_service(request, app_, _monitoring)


@app.get("/_hmc/api/registry/{app_}/public-name")
@app.get("/_hmc/api/registry/{app_}/monitoring")
def api_registry_form_read(app_: str, request: Request):
    """The 1.24 reads of the Public name and Monitoring forms: what is set now."""
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        if request.url.path.endswith("/public-name"):
            return {"values": {"label": row["label"] or ""}}
        return {"values": {"enrolled": bool(services.enrolled(con, app_, "monitoring"))}}
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}/backup")
@app.get("/_hmc/api/registry/{app_}/backup/schedule")
@app.get("/_hmc/api/registry/{app_}/backup/state")
async def api_registry_backup_read(app_: str, request: Request):
    # a thread: the schedule is read live from zerobyte
    return await asyncio.to_thread(_registry_backup_read, app_, request)


def _registry_backup_read(app_: str, request: Request):
    con = _con()
    try:
        user, row, early = _reg_backup_app(request, con, app_)
        if early:
            return early
        return _backup_values(con, row, request.url.path.rpartition("/")[2])
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}/router")
def api_registry_router(app_: str, request: Request):
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        return early or {"values": {"text": route_snippet(row)}}
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}/trust")
def api_registry_trust(app_: str, request: Request):
    """The sign-in trust settings HMC wrote for the app: public keys and names, no secret."""
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        trust = registry.trust_config(app_, signer().jwks())
        return {"values": {"text": "\n".join(f"{k}: '{v}'" for k, v in trust.items())}}
    finally:
        con.close()


def _app_items(row) -> list[dict] | None:
    """The `settings` an enrolled app declares (§6), or None where the page is not found. A provider
    key it still declares is left out (contract 2.21, `central.withheld`): nobody sets it."""
    if row["state"] != "enrolled":
        return None
    items = appstate.declared(json.loads(row["contract"]))
    return None if items is None else [s for s in items if not central.withheld(s.get("ref"))]


@app.get("/_hmc/api/registry/{app_}/settings/schema")
def api_registry_settings_schema(app_: str, request: Request):
    """The configuration node's schema (contract 2.0 §4 Menu): the app's declared items, from the
    document HMC stored at enrol. The old `registry/{app}/admin/schema` asked the app."""
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        items = _app_items(row)
        place = request.query_params.get("place")
        return _not_found() if items is None or place not in (None, "plugins", "app") \
            else {"schema": "hm-settings/1", "settings": appstate.placed(items, place)}
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}/settings/config")
def api_registry_settings_config(app_: str, request: Request):
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        items = _app_items(row)
        place = request.query_params.get("place")
        return _not_found() if items is None or place not in (None, "plugins", "app") \
            else _app_config(con, row, appstate.placed(items, place))
    finally:
        con.close()


@app.put("/_hmc/api/registry/{app_}/settings/config")
async def api_registry_settings_put(app_: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        items = _app_items(row)
        if items is None:
            return _not_found()
        # 4.02.0: a central-ref item is HMC Settings' alone (appstate.placed), so a key the
        # pages no longer draw is refused here as unknown, not set by a second door
        return _app_config_write(con, user, row, appstate.placed(items, None), body)
    finally:
        con.close()


def _app_config(con, row, items: list[dict]) -> dict:
    """An app's §6 config from HMC's own rows (contract 2.0): `value` and `source` per key, a
    `secret` as `set` and `fp` and never its value, a key bound to a household value with its
    `ref`; plus `refs` (the household values each declared ref kind may take, ids and titles only)
    and `held` (the keys HMC holds, as the web chooser shows them), contract 1.24."""
    app_ = row["app"]
    held = {h["key"]: h for h in central.holdings_for_app(con, app_)}
    paged = {r["key"] for r in con.execute("SELECT key FROM app_values WHERE app=?", (app_,))}
    types = {s["key"]: s["type"] for s in items}
    out = {}
    for k, v in appstate.values(con, app_, items).items():
        e = {"owner": "hmc", "ref": held[k]["ref"] if k in held else None,
             "source": "page" if k in paged else "default"}
        if types[k] == "secret":
            e.update(set=bool(v), fp=central.fp(v) if v else None)
        else:
            e["value"] = v
        out[k] = e
    kinds = sorted({s["ref"] for s in items if s.get("ref")})
    refs = {k: [{"id": r["id"], "title": pages.CATALOG_META.get(r["id"], {}).get("label", r["id"])}
                for r in central.eligible_refs(con, k)] for k in kinds}
    return {"values": out, "refs": refs,
            "held": {k: {"ref": h["ref"], "status": h["status"], "detail": h["detail"] or ""} for k, h in held.items()}}


def _app_config_write(con, user, row, items: list[dict], body):
    """`PUT {key: {value}}` or `{key: {ref}}`, all or nothing: every entry is checked before any is
    stored. A `{"ref"}` entry binds the key to that household value (central.create_holding), a
    `{"release": true}` entry drops the binding; a value sent with a ref is checked against the
    household fingerprint and not stored (the household's is what the app reads)."""
    app_ = row["app"]
    if not isinstance(body, dict) or not body:
        return JSONResponse({"error": "expected {\"<key>\": {\"value\": v}}"}, status_code=400)
    kinds = {s["key"]: s.get("ref") for s in items}
    hold, release, literal = {}, [], {}
    for key, entry in body.items():
        if key not in kinds:
            return JSONResponse({"error": f"{key}: not a declared setting"}, status_code=400)
        if not isinstance(entry, dict):
            return JSONResponse({"error": f"{key}: expected {{\"value\": v}}"}, status_code=400)
        if entry.get("release") is True:
            release.append(key)
        elif entry.get("ref") is not None:
            ok = {r["id"] for r in central.eligible_refs(con, kinds[key])} if kinds[key] else set()
            if entry["ref"] not in ok:
                return JSONResponse({"error": f"{key}: not one of its household values"}, status_code=400)
            typed = entry.get("value")
            if typed is not None:       # a client that sends the key it holds: it must be the household's
                ref = central.get_ref(con, entry["ref"])
                if (not isinstance(typed, str) or not central.is_secret_ref(entry["ref"])
                        or not ref["secret_fp"] or central.fp(typed) != ref["secret_fp"]):
                    return JSONResponse({"error": f"{key}: not the household value of {entry['ref']}"},
                                        status_code=400)
            hold[key] = entry["ref"]
        elif central.withheld(kinds[key]):
            return JSONResponse({"error": f"{key}: provider keys stay in HMC; the gateway calls with them"},
                                status_code=400)
        elif "value" in entry:
            literal[key] = entry["value"]
        else:
            return JSONResponse({"error": f"{key}: expected {{\"value\": v}}"}, status_code=400)
    problem = appstate.store(con, user["handle"], app_, items, literal) if literal else None
    if problem:
        return JSONResponse({"error": problem}, status_code=400)
    for key in release:
        if central.holding(con, app_, key):
            central.release_holding(con, user["handle"], app_, key)
    for key, rid in hold.items():
        existing = central.holding(con, app_, key)
        if not existing or existing["ref"] != rid:
            central.create_holding(con, user["handle"], app_, key, rid)
    return _app_config(con, row, items)


# --- The administration menu as data (contract 1.21 §4 Menu, HMC#301; app/menu.py) --------

@app.get("/_hmc/api/menu")
def api_menu(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con)
        return early or menu.menu(con, user)
    finally:
        con.close()


@app.get("/_hmc/api/menu/apps/{app_}")
def api_menu_app(app_: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if app_ == "hmc":
            return {"children": menu.sections("apps/hmc", menu.hmc_nodes(user["handle"]), "HMC")}
        nodes = menu.app_nodes(con, app_, user["handle"]) if registry.APP_NAME.match(app_) else None
        if nodes is None:
            return _not_found()
        # contract 1.71 (HMC#557): the app's own nodes, after HMC's; read afresh, nothing on failure
        row = registry.get(con, app_)
        if appmenu.declared(row):
            nodes += appmenu.nodes(row, _issue(registry.GOVERNOR))
        hm = bool(row) and row["state"] != "adapter"
        return {"children": menu.sections(("apps/hm/" if hm else "apps/catalogue/") + app_, nodes,
                                          (row["name"] if row else "") or app_)}
    finally:
        con.close()


async def _menu_send(con, row, actor: str, w: dict, method: str, path: str, values: dict, form, query: str = ""):
    """A write the app's menu names, as the proxy and the web page both send it: the confirm word
    and each file's type and size checked by HMC first, then forwarded as the governor (multipart
    when the form holds a file), audited `app.menu`. (status, answer); 400 with nothing sent."""
    parts = []
    limit = routing.max_bytes()
    for x in appmenu.files_of(w):
        f = form.get(x["key"]) if form is not None else None
        if f is None or isinstance(f, str) or not f.filename:
            return 400, {"error": f"{x['key']}: choose a file"}
        mime = (f.content_type or "application/octet-stream").split(";")[0].strip().lower()
        size = f.size if f.size is not None else len(await f.read())
        if size > x.get("max_bytes", limit):
            return 400, {"error": f"{x['key']}: over {x.get('max_bytes', limit)} bytes"}
        if not appmenu.accepts(x, mime):
            return 400, {"error": f"{x['key']}: not {', '.join(x['accepts'])}"}
        parts.append((x["key"], f.filename, mime, f.file, size))
    word = (w.get("confirm") or {}).get("word")
    if word and values.get("confirm") != word:
        return 400, {"error": f"confirm: type {word}"}
    gov = _issue(registry.GOVERNOR)
    if parts:
        chunks, length, ctype = appmenu.multipart(values, parts)
        st, body = await run_in_threadpool(appmenu.call, method, row, path, gov, actor, chunks, ctype, length, query)
    else:
        st, body = await run_in_threadpool(appmenu.call, method, row, path, gov, actor,
                                           json.dumps(values).encode(), "application/json", None, query)
    db.audit(con, actor, "app.menu", row["app"], f"{method} {path} -> {st or 502}")
    return st, body


@app.api_route("/_hmc/api/registry/{app_}/app/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def api_app_menu_proxy(app_: str, path: str, request: Request):
    """Contract 1.71 §4 Menu, the proxy: a method and path the app's last valid menu names, for
    HMC's admin, forwarded as the governor with X-HM-Actor. HMC checks `confirm` and each file's
    type and size before the app sees the request; the app checks them again."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_) if registry.APP_NAME.match(app_) else None
        if not appmenu.declared(row):
            return _not_found()
        gov = _issue(registry.GOVERNOR)
        found = await run_in_threadpool(lambda: appmenu.route(app_, appmenu.last(row, gov), request.method, path))
        if not found:
            return _not_found()
        how, w = found
        q, actor = request.url.query, user["handle"]
        if request.method == "GET":
            st, body = await run_in_threadpool(appmenu.call, "GET", row, path, gov, actor, query=q,
                                               timeout=appmenu.TIMEOUT if how == "load" else 30)
            if st == 200 and how == "load":
                kids, errs = appmenu.loaded(app_, w, body)
                if kids is None:
                    return JSONResponse({"error": "the app's answer is not a menu: " + "; ".join(errs[:3])},
                                        status_code=502)
                body = {"children": kids}
        else:
            files = appmenu.files_of(w)
            form = None
            if files:
                limit = routing.max_bytes()
                if int(request.headers.get("content-length") or 0) > limit + 65536:
                    return JSONResponse({"error": f"over HMC's upload limit of {limit // 1048576} MB"}, status_code=413)
                if not (request.headers.get("content-type") or "").startswith("multipart/form-data"):
                    return JSONResponse({"error": "a form with a file is multipart/form-data"}, status_code=400)
                form = await request.form()
                try:
                    values = json.loads(form.get("body") or "{}")
                except (TypeError, ValueError):
                    values = None
            else:
                raw = await request.body()
                try:
                    values = json.loads(raw or b"{}")
                except ValueError:
                    values = None
            if not isinstance(values, dict):
                return JSONResponse({"error": "the body is a JSON object"}, status_code=400)
            st, body = await _menu_send(con, row, actor, w, request.method, path, values, form, q)
        if not st:
            return JSONResponse({"error": f"{app_} did not answer"}, status_code=502)
        return JSONResponse(body, status_code=st, headers={"Cache-Control": "no-store"})
    finally:
        con.close()


@app.get("/_hmc/api/menu/apps/{app_}/settings")
def api_menu_app_settings(app_: str, request: Request):
    """A catalogue app's Settings nodes (contract 1.36): asked of its setup script when the
    group opens, so a script that is slow or failing costs this node and not the menu."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            nodes = menu.setup_nodes(con, app_, user["handle"]) if registry.APP_NAME.match(app_) else None
        except setup.Failed as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        return _not_found() if nodes is None else {"children": nodes}
    finally:
        con.close()


@app.get("/_hmc/api/menu/catalogue")
def api_menu_store(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or {"children": menu.store(con)}
    finally:
        con.close()


@app.get("/_hmc/api/menu/catalogue/{product}")
def api_menu_product(product: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        nodes = menu.product_nodes(con, product, user["handle"])
        return _not_found() if nodes is None else {"children": nodes}
    finally:
        con.close()


@app.post("/_hmc/api/links")
async def api_link_add(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        link_id, url = str(body.get("id") or "").strip().lower(), str(body.get("url") or "").strip()
        problem = links.create(con, user["handle"], link_id, str(body.get("label") or ""), url)
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        if body.get("icon") == "site":
            data = await asyncio.to_thread(links.fetch_icon, url)
            if data:
                links.set_icon(con, user["handle"], link_id, data, "from the site")
        return JSONResponse(_link_json(links.get(con, link_id)), status_code=201)
    finally:
        con.close()


@app.patch("/_hmc/api/links/{link_id}")
async def api_link_edit(link_id: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        link = links.get(con, link_id)
        if not link:
            return _not_found()
        problem = links.update(con, user["handle"], link_id, str(body.get("label", link["name"])),
                               str(body.get("url", link["url"])).strip())
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        return _link_json(links.get(con, link_id))
    finally:
        con.close()


@app.delete("/_hmc/api/links/{link_id}")
def api_link_delete(link_id: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not links.delete(con, user["handle"], link_id):
            return _not_found()
        return Response(status_code=204)
    finally:
        con.close()


@app.api_route("/_hmc/api/links/{link_id}/icon", methods=["PUT", "DELETE"])
async def api_link_icon(link_id: str, request: Request):
    data = await request.body() if request.method == "PUT" else b""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not links.get(con, link_id):
            return _not_found()
        if request.method == "DELETE":
            links.clear_icon(con, user["handle"], link_id)
        else:
            problem = links.set_icon(con, user["handle"], link_id, data[:links.MAX_ICON + 1], "uploaded")
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
        return _link_json(links.get(con, link_id))
    finally:
        con.close()


@app.post("/_hmc/api/links/{link_id}/icon/site")
async def api_link_icon_site(link_id: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        link = links.get(con, link_id)
        if not link:
            return _not_found()
        data = await asyncio.to_thread(links.fetch_icon, link["url"])
        if data:
            links.set_icon(con, user["handle"], link_id, data, "from the site")
        return _link_json(links.get(con, link_id))
    finally:
        con.close()


# --- People ---------------------------------------------------------------

def _issue(handle: str) -> str:
    """A token for `handle`. A person's carries the `apps` claim (contract 1.65 §3): an app in
    managed-only mode reads the person's level from it and refuses a token without its entry, so
    a call HMC makes on someone's behalf (a routed upload, a settings push) needs it as much as
    the browser's cookie does. hmedia 7.00.0 answered every routed upload 403 (2026-12-01)."""
    if handle == registry.GOVERNOR:
        return signer().issue(handle)
    con = db.connect()
    try:
        return _issue_for(con, handle)
    finally:
        con.close()


def _visible_apps(con, handle: str) -> list[dict]:
    """No grant, no app (docs/architecture.md §A): HMC's own stored level, applied."""
    apps = [registry.listing(r) for r in access.visible(con, handle)]
    # 1.57: a catalogue app declares no version; the tag HMC installed is its version. From
    # HMC's own table, no agent call, so the list answers while the agent is slow.
    for a in apps:
        if not a["version"]:
            m = ops.settings(con, a["app"])["manifest"]
            a["version"] = (ops.repo_tag(m.get("image")) if m else None) or ""
    return apps


def _people_page(request, con, user, flash="", error="", status=200, opened="", notice=""):
    # `opened` (or ?p= after a redirect) re-opens the person just acted on:
    # a POST must not lose your place (hmkit blocks/settings.md).
    return _html(pages.people(user, accounts.all_users(con), access.columns(con), access.rows(con),
                              flash=flash or _msg(request), error=error, suggestion=accounts.suggest(),
                              links=links.all_links(con), shown=links.shown(con),
                              opened=opened or request.query_params.get("p", ""), notice=notice,
                              passkeys=({p["handle"]: passkeys.count(con, p["handle"]) for p in accounts.all_users(con)}
                                        if passkeys.rp_id() else None),
                              profiles={p["handle"]: profile.read(con, p["handle"]) for p in accounts.all_users(con)},
                              demo_people=dict(demo.PEOPLE) if demo.on(con) else None),
                 status)


def _people_back(m: str, handle: str) -> RedirectResponse:
    return RedirectResponse(f"/_hmc/people?m={m}&p={quote(handle, safe='')}", status_code=303)


@app.get("/_hmc/people")
def people(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        return early or _people_page(request, con, user)
    finally:
        con.close()


@app.post("/_hmc/people/new")
async def people_new(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        problem = accounts.create(con, user["handle"], f.get("handle", ""), f.get("display", ""),
                                  f.get("passphrase", ""), f.get("is_admin") == "1",
                                  sign_in=f.get("no_sign_in") != "1")
        if problem:
            return _people_page(request, con, user, error=problem, status=400)
        return _people_back("added", accounts.norm(f.get("handle", "")))
    finally:
        con.close()


@app.post("/_hmc/people/_save")
async def people_save(request: Request):
    """People's one Save: every select of the page, applied where it
    differs from what is stored. `lv:<handle>:<app>` is an app level (docs/architecture.md §A, HMC's row,
    applied at once), `ln:<handle>:<link>` a link tile (HMC#25, HMC's own record). One app refusing
    does not stop the rest; the page says which did."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        people_ = {p["handle"]: p for p in accounts.all_users(con)}
        cols = {c["app"]: c for c in access.columns(con)}
        levels = access.rows(con)
        shown = links.shown(con)
        failed, changed = [], 0
        for k, v in f.items():
            kind, _, rest = k.partition(":")
            handle, _, target = rest.partition(":")
            if handle not in people_:
                continue
            if kind == "lv" and target in cols:
                r = levels.get((target, handle))
                cur = r["level"] if r else "off"
                if "on" in access.options(cols[target]) and cur != "off":
                    cur = "on"
                if v == cur:
                    continue
                row = registry.get(con, target)
                problem = access.set_level(con, user["handle"], row, handle, v)
                changed += 1
                if problem:
                    failed.append(f"{row['name']} for {handle}: {problem}")
            elif kind == "ln" and links.get(con, target) and v in ("on", "off"):
                if (v == "on") == ((target, handle) in shown):
                    continue
                links.set_shown(con, user["handle"], target, handle, v == "on")
                changed += 1
        if failed:
            return _people_page(request, con, user, error=i18n.t("people.not_applied_list", list="; ".join(failed)), status=409)
        return RedirectResponse(f"/_hmc/people?m={'saved' if changed else 'unchanged'}", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/people/{handle}")
async def people_edit(handle: str, request: Request):
    f = await _form(request)
    action = f.get("action", "")
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        person = accounts.get(con, handle)
        if not person:
            return _not_found()
        if action == "reset":
            pw = accounts.reset_passphrase(con, user["handle"], handle)
            # Shown once, on this page, never in a URL or a log (onboarding.md §4).
            return _people_page(request, con, user, notice=pages.passphrase_shown(person["handle"], pw),
                                opened=handle)
        if action == "allow-sign-in":
            pw = accounts.allow_sign_in(con, user["handle"], handle)
            if pw is None:
                return _people_page(request, con, user, error=i18n.t("people.signs_in_already"), status=400,
                                    opened=handle)
            return _people_page(request, con, user, notice=pages.passphrase_shown(person["handle"], pw),
                                opened=handle)
        if action == "setpw":
            # Typed by the admin: never echoed back, not even in the error path.
            problem = accounts.set_passphrase(con, user["handle"], handle, f.get("passphrase", ""))
            if problem:
                return _people_page(request, con, user, error=problem, status=400, opened=handle)
            return _people_back("pwset", handle)
        if action == "profile":
            problem = accounts.update(con, user["handle"], handle, display=f.get("display", ""),
                                      email=f.get("email", ""))
            if problem:
                return _people_page(request, con, user, error=problem, status=400, opened=handle)
            return _people_back("saved", handle)
        if action == "facts":
            # Manage profile: the person's contract 2.3 profile, set by an admin (a child has no Account)
            changes, problem = profile.form_changes(f)
            problem = problem or profile.write(con, user["handle"], handle, changes)
            if problem:
                return _people_page(request, con, user, error=problem, status=400, opened=handle)
            return _people_back("saved", handle)
        changes = {"admin": {"is_admin": True}, "unadmin": {"is_admin": False},
                   "disable": {"disabled": True}, "enable": {"disabled": False}}.get(action)
        if changes is None:
            return _people_page(request, con, user, error=i18n.t("people.unknown_action"), status=400, opened=handle)
        problem = accounts.update(con, user["handle"], handle, **changes)
        if problem:
            return _people_page(request, con, user, error=problem, status=400, opened=handle)
        return _people_back("saved", handle)
    finally:
        con.close()


@app.put("/_hmc/api/people/{handle}/passkeys")
async def api_people_passkeys(handle: str, request: Request):
    """HMC#554: the per-account passkeys switch, `{"allowed": bool}`. 404 where no RP ID is set.
    Off ends that person's sessions; when it is the caller's own, the reply carries a fresh token
    pair (as POST login does) so the switch does not sign the caller out."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        person = accounts.get(con, handle)
        if not person or not passkeys.rp_id():
            return _not_found()
        if not isinstance(body.get("allowed"), bool):
            return _bad("expected {\"allowed\": true|false}")
        passkeys.set_allowed(con, user["handle"], person["handle"], body["allowed"])
        out = {"handle": person["handle"], "passkeys": body["allowed"]}
        grant = _grant(con, accounts.active(con, user["handle"])) if person["handle"] == user["handle"] else None
    finally:
        con.close()
    resp = JSONResponse({**out, **(grant or {})})
    if grant:
        _set_cookies(resp, grant["access_token"], grant["refresh_token"])
    return resp


@app.post("/_hmc/people/{handle}/passkeys")
async def people_passkeys(handle: str, request: Request):
    """The per-account switch beside the passphrase reset (HMC#337). Absent (404) where no RP ID
    is set. Turning it off ends that person's sessions; when it is the admin's own, this device
    is handed a fresh pair so the switch does not sign the admin out."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        person = accounts.get(con, handle)
        if not person or not passkeys.rp_id() or f.get("allow") not in ("on", "off"):
            return _not_found()
        passkeys.set_allowed(con, user["handle"], person["handle"], f["allow"] == "on")
        out = _grant(con, accounts.active(con, user["handle"])) if person["handle"] == user["handle"] else None
    finally:
        con.close()
    resp = _people_back("saved", handle)
    if out:
        _set_cookies(resp, out["access_token"], out["refresh_token"])
    return resp


@app.post("/_hmc/people/{handle}/access")
async def people_access(handle: str, request: Request):
    """The per-app dropdown: off, user, admin (docs/architecture.md §A). HMC's row, applied at once; the
    app reads it from `app/state` and the token's `apps` claim."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        person = accounts.get(con, handle)
        row = registry.get(con, f.get("app", ""))
        if not person or not row or not any(c["app"] == row["app"] for c in access.columns(con)):
            return _not_found()
        problem = access.set_level(con, user["handle"], row, person["handle"], f.get("level", ""))
        if problem:
            return _people_page(request, con, user, error=f"{row['name']}: {problem}", status=409, opened=handle)
        return _people_back("saved", handle)
    finally:
        con.close()


@app.post("/_hmc/people/{handle}/link")
async def people_link(handle: str, request: Request):
    """Who sees a link's tile (HMC#25). Nothing to push: a link has no
    accounts HMC governs, so this is HMC's own record and applies at once."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        person = accounts.get(con, handle)
        link = links.get(con, f.get("link", ""))
        if not person or not link:
            return _not_found()
        links.set_shown(con, user["handle"], link["id"], person["handle"], f.get("shown") == "on")
        return _people_back("saved", handle)
    finally:
        con.close()


# --- Registry -------------------------------------------------------------

def route_snippet(row) -> str:
    """The router to add in the hm repo, in the shape routers.yml really uses:
    PathPrefix without the trailing slash, so `/<app>` reaches the app and gets
    its own 308 to `/<app>/`; a priority above HMC's catch-all router."""
    app_, base = row["app"], row["base_path"].rstrip("/")
    host = urlsplit(config.ORIGIN).netloc
    return (f"# hm repo: traefik/dynamic/routers.yml, beside the `hmc` router\n"
            f"hmc-{app_}:\n"
            f"  rule: \"Host(`{host}`) && PathPrefix(`{base}`)\"\n"
            f"  entryPoints: [websecure]\n"
            f"  service: {app_}\n"
            f"  middlewares: [intranet]\n"
            f"  priority: 100\n"
            f"  tls: {{}}\n")


def _registry_html(con, user, **kw) -> str:
    """The registry lists enrolled apps and, apart, apps HMC took over without
    enrolling (resilio, forge: no contract). Their only page is operations, and
    before this nothing linked to it."""
    rows = registry.all_apps(con)
    enrolled = {r["app"] for r in rows}
    managed = [r["app"] for r in con.execute("SELECT app FROM app_ops WHERE manifest IS NOT NULL ORDER BY app")
               if r["app"] not in enrolled]
    return pages.registry_page(user, rows, managed=managed, **kw)


def _product_html(con, user, product: str, error: str = "", asked=None) -> str | None:
    """The product page, None for a product not in the catalogue. Lists its versions from
    each image's registry: an agent call, so callers run it on a thread. `asked`: an open
    instance request for this product (HMC#670), which fills the install form."""
    if product in catalogue.NAMES:
        # an HM app (HMC#311): installed at its newest tag from the image's label, no picker
        found = catalogue.hm_rows(con, user["handle"], product)[0]
        r = instreq.get(con, asked) if asked else None
        r = r if r and r["product"] == product and r["state"] == "open" else None
        if r:
            u = con.execute("SELECT display FROM users WHERE handle=?", (r["handle"],)).fetchone()
            r["who"] = (u["display"] if u else "") or r["handle"]
        waiting = away.rows(con, product)
        return pages.product_page(user, found, [], offsite.restorable(con) if waiting else {}, error=error, asked=r,
                                  waiting=waiting)
    found = {c["product"]: c for c in catalogue.entry_rows(con) if c["deploy"]}.get(product)
    if not found:
        return None
    return pages.product_page(user, found, catalogue.versions(product, user["handle"]),
                              offsite.restorable(con), error=error,
                              install=catalogue.install_state(con, product), waiting=away.rows(con, product))


def _network_fold(user, app_):
    if ops.busy(app_):
        return pages.network_part(app_, None, i18n.t("net.busy"))
    try:
        rows = webaccess.listing(user["handle"]).get("resources", [])
        names = (app_, catalogue.own_label(app_))   # bckp's policy is hmbckp's, its hostname
        row = next((r for n in names for r in rows if n and r["resource"] == n), None)
        return pages.network_part(row["resource"] if row else app_, row, app=app_)
    except agent.Error as exc:
        return pages.network_part(app_, None, str(exc))


def _app_parts(con, user, row, acted=False, part: str = ""):
    """What the app's page is drawn from (apppage.sections). `part` is the one page being drawn:
    only its nodes are asked of the app; the list ("") shows none of their bodies."""
    # contract 1.71 (HMC#557): the app's own nodes after HMC's, read afresh as the group opens
    if not acted and not ops.busy(row["app"]) and ops.settings(con, row["app"])["manifest"]:
        _agent_ahead(user["handle"], row["app"])
    app_, base = row["app"], row["base_path"]
    body = appmenu.read(row, _issue(registry.GOVERNOR)) if appmenu.declared(row) else None
    placed = {}
    for n in (body or {}).get("children", []):      # contract 2.1/2.2: each in its section
        placed.setdefault(n.get("place") or "app", []).append(n)

    def bodies(where: str, nodes: list):
        return _patient(app_, nodes, _part_body(user, row)) if part == where else lambda node: ""
    facts = {p: [n for n in placed.get(p, []) if n.get("kind") == "facts"] for p in ("status", "observability")}
    rest = {p: [n for n in placed.get(p, []) if n not in facts.get(p, [])] for p in ("status", "observability", "app")}
    parts = _ops_folds(con, user, app_, acted, _app_facts(row),
                       pages.status_facts(facts["status"], bodies("status", facts["status"]))) | _service_folds(con, row)
    parts["network"] = _network_fold(user, app_)
    if reset.routes(row):
        # Loaded once the page is there: the counts are read on every open (§15: current)
        path = f"/_hmc/registry/{app_}/reset"
        parts["reset"] = pages.lazy_fold(i18n.t("app.reset"), path + "?fragment=1", path)
    parts["settings"] = pages.fold(pages.e(i18n.t("bar.settings")), "")
    parts["people"] = pages.persons_link(app_, persons.proposed(con, app_)) if persons.declared(row) else ""
    parts["menu-status"] = pages.app_menu_rows(app_, rest["status"], base)
    seen = bodies("observability", facts["observability"])
    parts["menu-observability"] = ("".join(pages.plugin_part(app_, n, base, seen) for n in facts["observability"])
                                   + pages.app_menu_rows(app_, rest["observability"], base))
    parts["menu-app"] = pages.app_menu_rows(app_, rest["app"], base)
    # contract 2.12: the app's plugins are its own; one Plugins row, whose page holds their settings,
    # their state and a row per plugin ("behind a Plugins button")
    plugins, count = "", 0
    if appstate.placed(appstate.declared(json.loads(row["contract"])) or [], "plugins"):
        path = f"/_hmc/admin/apps/{app_}?place=plugins"
        plugins = pages.part(pages.e(i18n.t("app.plugin_settings")),
                             pages.slot(path, i18n.t("app.plugin_settings")))
    own = placed.get("plugins", [])
    if own:
        plugins += pages.plugin_rows(app_, own, base, _part_body(user, row) if part == "plugins" else None)
        count = pages.plugin_count(own)
    parts["plugins"] = pages.fold(pages.e(i18n.t("app.plugins")), plugins, sub=str(count or "")) if plugins else ""
    return parts


# --- Reset data (contract 1.20 §15, HMC#296; app/reset.py). Web only, admin only. -----------

def _reset_page(request, con, user, row, error: str = "", scope: str = "", status: int = 200):
    scopes, why = reset.scopes(row, _issue(user["handle"]))
    done = reset.outcome(con, row["app"], request.query_params.get("done", "")) if not error else None
    embedded = request.query_params.get("fragment") == "1"
    body = pages.reset_panel(user, row, scopes, error or why, done, scope, embedded=embedded)
    return _html(pages.scope_ids(body, row["app"] + "-reset") if embedded else body,
                 status if error or not why else 502)


def _reset_run(handle: str, row, scope: str, confirm: str):
    """Off the event loop (the snapshot may take minutes), on its own connection: sqlite's
    connection stays in the thread that opened it."""
    con = _con()
    try:
        return reset.run(con, handle, row, _issue(handle), scope, confirm)
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}/reset")
def api_registry_reset_scopes(app_: str, request: Request):
    """HMC#554: what Reset can remove, read from the app now (counts are never cached, §15).
    404 when the app declares no reset with a backup; 502 with the reason when it cannot answer."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not reset.routes(row):
            return _not_found()
        scopes, why = reset.scopes(row, _issue(user["handle"]))
        return {"scopes": scopes} if scopes is not None else JSONResponse({"error": why}, status_code=502)
    finally:
        con.close()


@app.post("/_hmc/api/registry/{app_}/reset")
async def api_registry_reset(app_: str, request: Request):
    """{scope, confirm}: the page's Reset. `confirm` is the app's id, typed; a snapshot is taken
    first and the reply is the audit record (scope, snapshot, removed). 400 for a mistyped
    confirm or no scope (no snapshot taken), 502 when the app refuses."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not reset.routes(row):
            return _not_found()
        done, problem = await asyncio.to_thread(_reset_run, user["handle"], row, str(body.get("scope", "")),
                                                str(body.get("confirm", "")))
        if problem:
            typed = problem.startswith("type ") or problem.startswith("choose ")
            return JSONResponse({"error": problem}, status_code=400 if typed else 502)
        return done
    finally:
        con.close()


@app.get("/_hmc/registry/{app_}/reset")
def registry_reset_page(app_: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not reset.routes(row):
            return _not_found()
        return _reset_page(request, con, user, row)
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/reset")
async def registry_reset(app_: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not reset.routes(row):
            return _not_found()
        scope = f.get("scope", "")
        done, problem = await asyncio.to_thread(_reset_run, user["handle"], row, scope, f.get("confirm", ""))
        if problem:
            typed = problem.startswith("type ") or problem.startswith("choose ")
            return _reset_page(request, con, user, row, problem, scope, 400 if typed else 502)
        return RedirectResponse(f"/_hmc/registry/{app_}/reset?done={done['audit']}", status_code=303)
    finally:
        con.close()


# --- Persons: the people an app found (contract 2.8 `people`, HMC#619; app/persons.py). Admin only. --

def _persons_row(con, app_: str):
    row = registry.get(con, app_)
    return row if persons.declared(row) else None


def _persons_page(request, con, user, row, error: str = "", status: int = 200, stale: bool = False):
    return _html(pages.persons_page(user, row, persons.last(con, row["app"]), appstate.household(con),
                                    error=error, flash=_msg(request), stale=stale), status)


@app.get("/_hmc/apps/{app_}/people")
async def app_people_page(app_: str, request: Request):
    def build():
        con = _con()
        try:
            user, early = _page_user(request, con, admin=True)
            if early:
                return early
            row = _persons_row(con, app_)
            if not row:
                return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
            # read as the page opens, so what it shows is what the app holds; the last answer stands
            # when the app does not answer
            fresh = persons.read(con, _issue, row)
            return _persons_page(request, con, user, row, stale=not fresh)
        finally:
            con.close()
    return await run_in_threadpool(build)


@app.post("/_hmc/apps/{app_}/people/{pid}/{action}")
async def app_people_act(app_: str, pid: str, action: str, request: Request):
    f = await _form(request)

    def build():
        con = _con()
        try:
            user, early = _page_user(request, con, admin=True)
            if early:
                return early
            row = _persons_row(con, app_)
            if not row or action not in persons.ACTIONS:
                return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('menu.nothing_here'))}</p>", user), 404)
            ok, what = persons.act(con, _issue, user["handle"], row, pid, action,
                                   f.get("name", "") if action == "name" else f.get("handle", ""))
            if not ok:
                return _persons_page(request, con, user, row, error=what, status=400)
            return RedirectResponse(f"/_hmc/apps/{quote(app_, safe='')}/people?m={what}", status_code=303)
        finally:
            con.close()
    return await run_in_threadpool(build)


@app.get("/_hmc/api/registry/{app_}/people")
async def api_registry_people(app_: str, request: Request):
    """The Persons page as data: the app's `people` as it answers now, else the last answer."""
    def build():
        con = _con()
        try:
            user, row, early = _reg_app(request, con, app_)
            if early:
                return early
            if not persons.declared(row):
                return _not_found()
            fresh = persons.read(con, _issue, row)
            got = persons.last(con, app_)
            return {"label": got["label"], "people": got["people"], "as_of": got["at"], "fresh": fresh} if got \
                else JSONResponse({"error": f"{app_} has not answered"}, status_code=502)
        finally:
            con.close()
    return await run_in_threadpool(build)


@app.post("/_hmc/api/registry/{app_}/people/{pid}/{action}")
async def api_registry_people_act(app_: str, pid: str, action: str, request: Request):
    """One Persons button: `add`, `same` {handle}, `ignore`, `undo`, `name` {name}. 400 with the
    reason when it is refused, 404 for an unknown action."""
    body, early = await _json_body(request)
    if early:
        return early

    def build():
        con = _con()
        try:
            user, row, early = _reg_app(request, con, app_)
            if early:
                return early
            if not persons.declared(row) or action not in persons.ACTIONS:
                return _not_found()
            ok, what = persons.act(con, _issue, user["handle"], row, pid, action,
                                   str(body.get("name" if action == "name" else "handle", "")))
            return {"ok": True, "done": what} if ok else JSONResponse({"error": what}, status_code=400)
        finally:
            con.close()
    return await run_in_threadpool(build)


@app.get("/_hmc/api/registry/{app_}/people/count")
def api_registry_people_count(app_: str, request: Request):
    """The Persons row's `sub` (contract 2.7 `link`): how many people wait for a decision."""
    con = _con()
    try:
        user, row, early = _reg_app(request, con, app_)
        if early:
            return early
        n = persons.proposed(con, app_) if persons.declared(row) else 0
        return {"values": {"sub": i18n.t("persons.waiting", n=n) if n else ""}}
    finally:
        con.close()


# --- An app's own menu nodes, the web page (contract 1.71 §4 Menu, HMC#557 phase 2b) ----------

def _menu_values(inputs: list, form) -> tuple[dict, str]:
    """A posted HTML form as the JSON object the node's form sends (§13 types); a file stays in
    the form for _menu_send. ("", problem) when a value cannot be read."""
    out = {}
    for x in inputs:
        k, t = x["key"], x.get("type", "string")
        if t == "file":
            continue
        if t == "bool":
            out[k] = form.get(k) == "true"
        elif t == "set":
            picked = [v for v in form.getlist(k) if isinstance(v, str)]
            out[k] = [c for c in x.get("choices") or [] if str(c) in picked]
        elif t in ("lines", "items"):
            v = form.get(k)
            out[k] = [l.strip() for l in (v if isinstance(v, str) else "").splitlines() if l.strip()]
        else:
            v = form.get(k)
            v = v if isinstance(v, str) else ""
            if t == "int":
                if v.strip():
                    try:
                        out[k] = int(v)
                    except ValueError:
                        return {}, f"{appmenu.text(x.get('label')) or k}: a whole number"
            elif v or t == "string":
                out[k] = v
    return out, ""


def _menu_data(row, node: dict, gov: str, actor: str, flt: str = ""):
    """(data, error) of a node's read, list or load, asked of the app as the proxy would."""
    src = node.get("load") or node.get("read") or node.get("list")
    if not src:
        return None, ""
    # contract 2.10: a resource with filters is read with the one shown, the first by default
    fl = [f["id"] for f in node.get("filters") or []]
    query = "lines=200" if node.get("kind") == "log" else \
        urlencode({"filter": flt if flt in fl else fl[0]}) if fl else ""
    st, ans = appmenu.call("GET", row, src, gov, actor, query=query,
                           timeout=appmenu.TIMEOUT if "load" in node else 30)
    if st == 200 and "load" in node:
        kids, errs = appmenu.loaded(row["app"], node, ans)
        return (ans["children"], "") if kids is not None else \
            (None, "The app's answer is not a menu: " + "; ".join(errs[:3]))
    if st == 200:
        return ans, ""
    return None, (f"{row['app']} did not answer." if not st else
                  (ans or {}).get("error") if isinstance(ans, dict) and ans.get("error") else i18n.t("menu.answered", st=st))


def _patient(app_: str, nodes: list, body_of):
    """`body_of` for the app's own status, all asked at once: an app that takes seconds to say how it
    is does not hold HMC's page (hmfoto's 1.7 s, HMC#735)."""
    asked = {n["id"]: _ahead(body_of, n) for n in nodes}
    end = time.monotonic() + PATIENCE

    def get(node):
        try:
            return asked[node["id"]].result(max(0.0, end - time.monotonic()))
        except concurrent.futures.TimeoutError:
            return pages.slot(pages.menu_url(app_, node["id"]), pages.menu_text(node.get("title")) or node["id"])
    return get


def _part_body(user, row, flt: str = ""):
    """`body_of` for pages.plugin_part: the node's body read from the app now, so a part sits open on
    the page with nothing fetched after load. Blocking: callers run it on a thread."""
    return lambda node: _menu_node_html(user, row, node["id"], True, flt=flt) or ""


def _menu_node_html(user, row, ident: str, embedded: bool, **kw) -> str | None:
    """The node's page, its read, list or load asked of the app as the proxy would; None for an
    id the app's last menu does not name. A child of a facts node (contract 2.10) is drawn as its
    parent, the card it sits in. A group in the app's `plugins` place draws every child open on its
    page; Back goes to the parent group's page, else the app's. Blocking: callers run it on a thread."""
    gov = _issue(registry.GOVERNOR)
    body = appmenu.last(row, gov)
    node = appmenu.find(row["app"], body, ident)
    if not node:
        return None
    up = appmenu.parent(row["app"], body, ident)
    if up and up.get("kind") == "facts":
        node = up
        up = appmenu.parent(row["app"], body, node["id"])
    if not embedded:
        top = node
        while top and appmenu.parent(row["app"], body, top["id"]):
            top = appmenu.parent(row["app"], body, top["id"])
        # the app's page draws a wrapper group `plugins` as its children, so Back skips it
        wrapper = up and up is top and up["id"].rsplit("/", 1)[-1] == "plugins" and (up.get("place") or "app") == "plugins"
        kw["back"] = pages.group_url(row["app"], up["id"]) if up and not wrapper else f"/_hmc/registry/{row['app']}"
        if node.get("kind") == "group" and (top.get("place") or "app") == "plugins":
            kw["body_of"] = _part_body(user, row, kw.get("flt") or "")
    data, error = _menu_data(row, node, gov, user["handle"], kw.get("flt") or "")
    if node.get("kind") == "facts":
        kw["kids"] = [(c, *_menu_data(row, c, gov, user["handle"], kw.get("flt") or ""))
                      for c in node.get("children") or []]
    kw["error"] = kw.get("error") or error
    html = pages.app_menu_node(user, row, node, data, embedded=embedded, **kw)
    return pages.scope_ids(html, row["app"] + "-menu") if embedded else html


def _menu_row(con, app_: str):
    row = registry.get(con, app_) if registry.APP_NAME.match(app_) else None
    return row if appmenu.declared(row) else None


def _menu_page(app_: str, ident: str, request: Request, group: bool):
    """An app node's page: a group's at `/_hmc/apps/<app>/menu/<id>`, any other node's at
    `/_hmc/registry/<app>/menu/<id>` (the path its forms post to). The other path redirects, so a node
    has one page."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = _menu_row(con, app_)
        node = row and appmenu.find(app_, appmenu.last(row, _issue(registry.GOVERNOR)), ident)
        if not node:
            return _not_found()
        if (node.get("kind") == "group") != group:
            url = (pages.group_url if node.get("kind") == "group" else pages.menu_url)(app_, ident)
            return RedirectResponse(url + (f"?{request.url.query}" if request.url.query else ""), status_code=303)
        html = _menu_node_html(user, row, ident, bool(request.query_params.get("fragment")),
                               flt=request.query_params.get("filter", ""))
        return _html(html) if html else _not_found()
    finally:
        con.close()


@app.get("/_hmc/registry/{app_}/menu/{ident:path}")
def registry_menu_node(app_: str, ident: str, request: Request):
    return _menu_page(app_, ident, request, False)


@app.get("/_hmc/apps/{app_}/menu/{ident:path}")
def apps_menu_group(app_: str, ident: str, request: Request):
    return _menu_page(app_, ident, request, True)


@app.post("/_hmc/registry/{app_}/menu/{ident:path}")
async def registry_menu_send(app_: str, ident: str, request: Request):
    """A node's form, a create (`?create=1`), an item's action (`?action=<id>&item=<id>`) or a node's
    command (`?command=<id>`, contract 2.7: an action with no item), posted from HMC's page: read
    as the node's form says, sent as the proxy sends it, and answered with the node's page, so it
    works with JavaScript off."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = _menu_row(con, app_)
        if not row:
            return _not_found()
        body = await run_in_threadpool(appmenu.last, row, _issue(registry.GOVERNOR))
        node = appmenu.find(app_, body, ident)
        q = request.query_params
        w = path = None
        if node and q.get("action"):
            w = next((a for a in node.get("actions") or [] if a["id"] == q["action"]), None)
            item = q.get("item", "")
            if w and item and "/" not in item:
                path = w["path"].replace("{id}", quote(item, safe=""))
        elif node and q.get("command"):
            w = next((c for c in node.get("commands") or [] if c["id"] == q["command"]), None)
            path = w and w["path"]
        elif node and q.get("create"):
            w = node.get("create")
            path = w and w["submit"]["path"]
        elif node and node.get("kind") == "form":
            w, path = node, node["submit"]["path"]
        if not path:
            return _not_found()
        method = w.get("method") or w["submit"]["method"]
        form = await request.form()
        values, problem = _menu_values(w.get("form") or [], form)
        if w.get("confirm"):
            c = form.get("confirm")
            values["confirm"] = c if isinstance(c, str) else ""
        st, ans = (400, {"error": problem}) if problem else \
            await _menu_send(con, row, user["handle"], w, method, path, values, form)
        kw, once = {"flt": q.get("filter", "")}, None
        if 200 <= st < 300:
            kw["flash"] = "Done."
            key = w.get("once")
            if key and isinstance(ans, dict) and ans.get(key) is not None:
                once = (key, str(ans[key]))
        else:
            kw["error"] = (f"{app_} did not answer." if not st else
                           ans["error"] if isinstance(ans, dict) and ans.get("error") else i18n.t("menu.answered", st=st))
            if w is node:
                kw["values"] = {k: v for k, v in values.items() if k != "confirm"}
        html = await run_in_threadpool(lambda: _menu_node_html(user, row, ident, False, once=once, **kw))
        resp = _html(html or "", 200 if 200 <= st < 300 else 502 if not st else 400)
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        con.close()


@app.get("/_hmc/registry/catalogue")
def registry_catalogue(request: Request):
    """The Apps catalogue tiles, with HM release availability on ARM hosts."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            rows, error = catalogue.sections(con, user["handle"]), ""
        except ValueError as e:          # a bad entry is a bug here; the page still opens
            rows, error = [], str(e)
        return _html(pages.catalogue_page(user, rows, error=error))
    finally:
        con.close()


@app.get("/_hmc/registry/catalogue/{product}")
async def registry_product(product: str, request: Request):
    # a thread: the versions are the registry's (agent), the restore offer waits on zerobyte
    return await asyncio.to_thread(_registry_product, product, request)


def _registry_product(product: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        page = _product_html(con, user, product, asked=request.query_params.get("request"))
        return _not_found() if page is None else _html(page)
    finally:
        con.close()


@app.post("/_hmc/registry/catalogue/{product}/install")
async def registry_catalogue_install(product: str, request: Request):
    f = await _form(request)
    names = [a["name"] for a in (catalogue.entries().get(product) or {"apps": []})["apps"]]
    tags = {n: f[n] for n in names if f.get(n)}
    # a thread: the page it may show lists an opened copy's snapshots, which waits on zerobyte
    return await asyncio.to_thread(_registry_catalogue_install, product, request, f.get("restore") == "1", tags,
                                   f.get("name"), f.get("display"), f.get("request"))


def _registry_catalogue_install(product: str, request: Request, restore: bool, tags: dict | None = None,
                                name=None, display=None, asked=None):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if product in catalogue.NAMES:
            _, error = _hm_install(con, user["handle"], product, name, display, asked, restore)
            if error:
                return _html(_product_html(con, user, product, error=error, asked=asked), 409)
            return RedirectResponse("/_hmc/registry?m=installing", status_code=303)
        found = {c["product"]: c for c in catalogue.entry_rows(con) if c["deploy"]}.get(product)
        if not found:
            return _not_found()
        bad = catalogue.tag_errors(catalogue.entries()[product], tags or {})
        if bad:
            return _html(_product_html(con, user, product, error="; ".join(bad)), 400)
        if found["why"] or not catalogue.install_product(product, user["handle"], restore=restore, tags=tags):
            return _html(_product_html(con, user, product,
                                       error=found["why"] or "An install is already running."), 409)
        # back to the product: its page shows the install running, then how it ended
        return RedirectResponse(f"/_hmc/registry/catalogue/{product}", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/catalogue/{product}/forget")
async def registry_catalogue_forget(product: str, request: Request):
    """An app the restored HMC knows is not wanted here (away.drop)."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        for r in away.rows(con, product):
            if f.get("name") in (None, "", r["app"]):
                away.drop(con, user["handle"], r["app"])
        return RedirectResponse(f"/_hmc/registry/catalogue/{product}", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/catalogue/{product}/refuse")
async def registry_catalogue_refuse(product: str, request: Request):
    """An admin refuses a person's instance request (HMC#670)."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        r = instreq.get(con, f.get("request"))
        if not r or r["product"] != product or not instreq.decide(con, r["id"], user["handle"], "refused"):
            return _html(_product_html(con, user, product, error="That request is no longer open."), 409) \
                if product in catalogue.NAMES else _not_found()
        return RedirectResponse(f"/_hmc/registry/catalogue/{product}", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/registry")
def registry_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        return early or _html(_registry_html(con, user, flash=_msg(request),
                                                  links=links.all_links(con)))
    finally:
        con.close()


async def _upload(request: Request, name: str) -> bytes:
    """The bytes of one uploaded file, at most MAX_ICON + 1 so an oversize file
    is refused by set_icon, never read whole."""
    item = (await request.form()).get(name)
    if item is None or isinstance(item, str):
        return b""
    return await item.read(links.MAX_ICON + 1)


async def _apply_icon(request: Request, con, actor: str, link_id: str, how: str, url: str) -> str:
    """(HMC#32) One icon action for a link: "site" fetches the site's own icon,
    "upload" takes the file, "remove" drops it. Returns the flash key, or
    raises ValueError with the problem for the page."""
    if how == "remove":
        links.clear_icon(con, actor, link_id)
        return "icon-removed"
    if how == "upload":
        problem = links.set_icon(con, actor, link_id, await _upload(request, "icon_file"), "uploaded")
        if problem:
            raise ValueError(problem)
        return "icon"
    if how == "site":
        data = await asyncio.to_thread(links.fetch_icon, url)
        if not data or links.set_icon(con, actor, link_id, data, "from the site"):
            return "icon-none"
        return "icon"
    return ""


@app.post("/_hmc/registry/links")
async def registry_link_add(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        link_id, url = f.get("id", "").strip().lower(), f.get("url", "").strip()
        problem = links.create(con, user["handle"], link_id, f.get("name", ""), url)
        if problem:
            return _html(_registry_html(con, user, error=problem,
                                             links=links.all_links(con)), 400)
        # The link exists whatever happens to its icon: a site that offers none,
        # or a bad upload, is said on the page, never a reason to lose the link.
        try:
            got = await _apply_icon(request, con, user["handle"], link_id, f.get("icon_source", ""), url)
        except ValueError as exc:
            return _html(_registry_html(con, user, error=f"Link added; {exc}",
                                             links=links.all_links(con)), 400)
        return RedirectResponse("/_hmc/registry?m=" + ("linked-noicon" if got == "icon-none" else "linked"),
                                status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/links/{link_id}/edit")
async def registry_link_edit(link_id: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not links.get(con, link_id):
            return _not_found()
        problem = links.update(con, user["handle"], link_id, f.get("name", ""), f.get("url", "").strip())
        if problem:
            return _html(_registry_html(con, user, error=problem,
                                             links=links.all_links(con)), 400)
        return RedirectResponse("/_hmc/registry?m=link-saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/links/{link_id}/icon")
async def registry_link_icon(link_id: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        link = links.get(con, link_id)
        if not link or f.get("action") not in ("site", "upload", "remove"):
            return _not_found()
        try:
            got = await _apply_icon(request, con, user["handle"], link_id, f["action"], link["url"])
        except ValueError as exc:
            return _html(_registry_html(con, user, error=str(exc),
                                             links=links.all_links(con)), 400)
        return RedirectResponse(f"/_hmc/registry?m={got}", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/links/{link_id}/icon")
def link_icon(link_id: str, request: Request):
    """Served only to a person who may see the tile (an admin, or one it is
    shown to): an icon is the link, and "no grant, no app" holds for links.
    The CSP sandbox is for SVG: an <img> never runs its script, but the same
    URL opened directly would, same-origin with HMC."""
    con = _con()
    try:
        user = _user(request, con)
        link = links.get(con, link_id)
        if not user or not link or not link["icon"] or not (
                user["is_admin"] or (link_id, user["handle"]) in links.shown(con)):
            return _not_found()
        return Response(link["icon"], media_type=link["icon_type"], headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=31536000, immutable"})
    finally:
        con.close()


@app.post("/_hmc/registry/links/{link_id}/delete")
def registry_link_delete(link_id: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not links.delete(con, user["handle"], link_id):
            return _not_found()
        return RedirectResponse("/_hmc/registry?m=unlinked", status_code=303)
    finally:
        con.close()


def _adapter_folds(con, user, app_: str, acted: bool = False) -> dict:
    """An app HMC runs but has not enrolled: the operation folds, and Backup when HMC deployed
    it (plan §7 part 6: Vaultwarden and Resilio are enrolled from here). Monitoring stays on
    the contract page: it reads `health` and `observability`, which an adapter has not.
    Logs and a fresh agent read only after an operation, as on the app page: asked on every
    view, Resilio's journald logs took 10 s and the service worker showed Offline (part 5)."""
    parts = _ops_folds(con, user, app_, acted)
    parts["network"] = _network_fold(user, app_)
    found = catalogue.entry_of(app_)
    row = registry.get(con, app_)
    if found and found[1].get("admin_page") and (url := catalogue.admin_url(found[1], row)):
        parts["admin_link"] = pages.admin_link(url)
    if row and ops.settings(con, app_)["manifest"] is not None and "backup" in modules.on(con):
        parts["backup"] = pages.backup_fold(app_, services.backup(con, row))
    return parts


def _service_folds(con, row) -> dict:
    """HMC#62: Backup and Monitoring. A service that does not answer shows in the fold, never
    as a broken page."""
    on = modules.on(con)
    if not on:
        return {}
    rep = services.report(con, row)
    folds = {"backup": lambda a, b: pages.backup_fold(a, b, title=i18n.t("app.backup_this")),
             "monitoring": pages.monitoring_fold}
    return {k: fold(row["app"], rep[k]) for k, fold in folds.items() if k in on}


def _app_facts(row) -> tuple:
    """The Status table's first rows on an app page: where HMC mounts it and reaches it."""
    try:
        version = str(json.loads(row["contract"] or "{}").get("version") or "")
    except (ValueError, AttributeError):
        version = ""
    # HMC#391: the version the app announces, beside the image tag the agent reports
    return ((i18n.t("ops.version"), version), (i18n.t("ops.mount"), f"{row['base_path']}/" if row["base_path"] else ""),
            (i18n.t("ops.upstream"), row["upstream"] or ""))


def _app_sections(con, user, row, part: str = "", acted: bool = False, override=None) -> tuple:
    """(the parts of an installed app's page, what else apppage.draw needs). HMC deploys and governs
   : only a pending app needs a line above the list."""
    app_ = row["app"]
    parts = _app_parts(con, user, row, acted, part) | (override or {})
    pending = "" if row["state"] == "enrolled" else "<p>" + pages.th(
        "app.pending", hm="<code>hm</code>", managed="<code>managed_by: hmc</code>") + "</p>"
    return (apppage.sections(parts, row, registry.trust_config(app_, signer().jwks()), route_snippet(row)),
            {"hm": True, "top": pending, "own": parts.get("people", "") + parts.get("menu-app", ""), "icon": pages.app_icon(row)})


def _run_page(con, user, app_: str, error: str = "", flash: str = "", override=None, status: int = 200):
    """What a POST that does not redirect answers for an app HMC runs but has not enrolled."""
    row = registry.get(con, app_)
    parts = _adapter_folds(con, user, app_, bool(error or flash) or LIMITS_DRAFT.get() is not None) | (override or {})
    return _html(apppage.draw(user, app_, row["name"] if row else app_, apppage.sections(parts),
                              apppage.posted(pages.PATH.get()), hm=False, flash=flash, error=error), status)


def _registry_detail(con, user, row, error: str = "", flash: str = "", override=None, status: int | None = None):
    """What a POST that does not redirect answers: the part its form is on. `override` replaces
    folds by name: a refused edit comes back where it was typed."""
    acted = bool(error) or LIMITS_DRAFT.get() is not None
    part = apppage.posted(pages.PATH.get())
    found, page = _app_sections(con, user, row, part, acted, override)
    return _html(apppage.draw(user, row["app"], row["name"] or row["app"], found, part, flash=flash, error=error, **page),
                 status or (400 if error else 200))


def _part_asked(request) -> str:
    """The part an address from before the flat page meant, `?open=…` or an operation's answer."""
    q = request.query_params
    return q["open"] if q.get("open") in ("status", "deployment") else "status" if q.get("m") == "started" else ""


def _part_page(app_: str, part: str, request: Request, hm: bool):
    """The app's list (`part` empty) or one part. An enrolled app has ONE page, at
    /_hmc/registry/<app>; an app HMC only runs has the same one at /_hmc/ops/<app>, where every
    operation's form lands and is sent on. A part the app lacks now (an operation is running) is
    its status."""
    if part and part not in apppage.PARTS:
        return _not_found()
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        row = registry.get(con, app_)
        enrolled = bool(row) and row["state"] != "adapter"
        if hm and not row:
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('web.no_app'))}</p>", user), 404)
        asked = part or _part_asked(request)
        q = urlencode([(k, v) for k, v in request.query_params.items() if k != "open"])
        if hm != enrolled or asked != part or asked in ("settings", "setup"):
            to = apppage.url(app_, asked, enrolled)
            return RedirectResponse(to + (("&" if "?" in to else "?") + q if q else ""), status_code=303)
        acted = part == "status" and "m" in request.query_params
        if enrolled:
            found, page = _app_sections(con, user, row, part, acted)
        else:
            parts = _adapter_folds(con, user, app_, acted)
            found, page = apppage.sections(parts), {"hm": False, "top": parts.get("admin_link", "")}
        if part and part not in [p.id for p in found]:
            return RedirectResponse(apppage.url(app_, "status", hm) + (f"?{q}" if q else ""), status_code=303)
        return _html(apppage.draw(user, app_, (row["name"] if row else "") or app_, found, part, flash=_msg(request),
                                  **page))
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/backup")
async def registry_backup(app_: str, request: Request):
    """HMC#62: enroll the app in zerobyte (adopt or create its schedule), or stop."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row:
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('web.no_app'))}</p>", user), 404)
        try:
            if f.get("enroll") == "1":
                services.enroll_backup(con, app_, user["handle"])
            else:
                services.unenroll_backup(con, app_, user["handle"])
        except services.Step as e:
            return _ops_error(con, user, app_, str(e))
        page = "ops" if row["state"] == "adapter" else "registry"     # an adapter's page is Operations
        return RedirectResponse(f"/_hmc/{page}/{app_}/backup?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/backup/run")
async def registry_backup_run(app_: str, request: Request):
    """Back up now: zerobyte runs the app's schedule at once."""
    await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row:
            return _not_found()
        try:
            services.run_app(con, app_, user["handle"])
        except services.Step as e:
            return _ops_error(con, user, app_, str(e))
        page = "ops" if row["state"] == "adapter" else "registry"
        return RedirectResponse(f"/_hmc/{page}/{app_}/backup?m=backup-started", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/backup/schedule")
async def registry_backup_schedule(app_: str, request: Request):
    """Change schedule: the YAML of the schedule's cron and retention, written to zerobyte. A
    refused edit comes back in the Backup fold as typed, the fold open."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row:
            return _not_found()
        try:
            services.set_schedule(con, app_, f.get("yaml", ""), user["handle"])
        except services.Step as e:
            fold_ = pages.backup_fold(app_, services.backup(con, row), str(e), f.get("yaml", ""),
                                      title="" if row["state"] == "adapter" else i18n.t("app.backup_this"))
            if row["state"] == "adapter":
                return _run_page(con, user, app_, override={"backup": fold_}, status=400)
            return _registry_detail(con, user, row, override={"backup": fold_}, status=400)
        page = "ops" if row["state"] == "adapter" else "registry"
        return RedirectResponse(f"/_hmc/{page}/{app_}/backup?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/monitoring/checks")
async def registry_monitoring_checks(app_: str, request: Request):
    """The Monitoring table's Save: the ticked checks stay watched, the rest are dropped."""
    on = {v for v in (await request.form()).getlist("on") if isinstance(v, str)}
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row or row["state"] == "adapter":
            return _not_found()
        try:
            services.set_checks(con, app_, on, user["handle"])
        except services.Step as e:
            return _registry_detail(con, user, row, error=str(e))
        return RedirectResponse(f"/_hmc/registry/{app_}/observability?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/monitoring")
async def registry_monitoring(app_: str, request: Request):
    """HMC#62 part 4: Prometheus targets, Grafana dashboard and "down" rule, or stop."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row or row["state"] == "adapter":
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('web.no_app'))}</p>", user), 404)
        try:
            if f.get("enroll") == "1":
                services.enroll_monitoring(con, app_, user["handle"])
            else:
                services.unenroll_monitoring(con, app_, user["handle"])
        except services.Step as e:
            return _registry_detail(con, user, row, error=str(e))
        return RedirectResponse(f"/_hmc/registry/{app_}/observability?m=saved", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/api/registry/{app_}/monitoring-package")
def api_registry_monitoring_package(app_: str, request: Request):
    """HMC#554: the Grafana package for a monitoring stack HMC does not run, as the page's zip."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row or row["state"] == "adapter":
            return _not_found()
        return Response(services.package(con, row), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{app_}-monitoring.zip"'})
    finally:
        con.close()


@app.get("/_hmc/registry/{app_}/monitoring-package")
def registry_monitoring_package(app_: str, request: Request):
    """HMC#62 describe mode: the Grafana package for a monitoring stack HMC does not run."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        if not row or row["state"] == "adapter":
            return _html(pages.layout(i18n.t("rt.not_found"), f"<p>{pages.e(i18n.t('web.no_app'))}</p>", user), 404)
        return Response(services.package(con, row), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{app_}-monitoring.zip"'})
    finally:
        con.close()


@app.get("/_hmc/metrics")
def hmc_metrics(request: Request):
    """HMC's own exposition (part 7, metrics.py): LAN callers only, 404 to anything that came
    through Traefik or the tunnel, so the route does not show."""
    if not metrics.allowed(request.client.host if request.client else None, request.headers):
        return JSONResponse({"error": "not found"}, status_code=404)
    return PlainTextResponse(metrics.exposition(), media_type="text/plain; version=0.0.4")


@app.post("/_hmc/api/backup/hook/{app_}")
def api_backup_hook(app_: str, request: Request):
    """HMC#62: zerobyte's pre-backup webhook. Authenticated by the bearer secret HMC put in the
    schedule at enroll, and only on the LAN port: a request that came through Traefik or the
    tunnel carries X-Forwarded-For, which zerobyte's direct call never does. 200 after the
    app's snapshot; anything else fails zerobyte's run, so no copy is made without it."""
    con = _con()
    try:
        if (request.headers.get("x-forwarded-for") or request.headers.get("cf-connecting-ip")
                or not services.hook_ok(con, app_, request.headers.get("authorization"))):
            return JSONResponse({"error": "not found"}, status_code=404)
        status, body = services.hook(con, app_, _issue)
        return JSONResponse(body, status_code=status)
    finally:
        con.close()


@app.get("/_hmc/registry/{app_}")
def registry_detail(app_: str, request: Request):
    return _part_page(app_, "", request, True)


# After every address of its own under /_hmc/registry/<app>/
@app.get("/_hmc/registry/{app_}/{part}")
def registry_part(app_: str, part: str, request: Request):
    return _part_page(app_, part, request, True)


@app.post("/_hmc/registry/{app_}/name")
async def registry_rename(app_: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not registry.rename(con, user["handle"], app_, f.get("label", "")):
            return _not_found()
        catalogue.display_env(con, app_)
        return RedirectResponse(f"/_hmc/admin/apps/{app_}?place=app&m=renamed", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/registry/{app_}/recheck")
def registry_recheck(app_: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not registry.get(con, app_):
            return _not_found()
        registry.recheck(con, user["handle"], app_)
        return RedirectResponse(f"/_hmc/registry/{app_}/status?m=rechecked", status_code=303)
    finally:
        con.close()


# --- Central admin (S3, docs/architecture.md §C/§C2) ---------------------------------

def _coerce_setting(val: str, typ: str):
    if typ == "bool":
        return val in ("1", "true", "on", "yes")
    if typ == "int":
        try:
            return int(val)
        except ValueError:
            return 0
    return val


def _settings_page(con, user, alarm_typed=None, alarm_error="", often_typed=None,
                   models_typed=None, models_error="", loc_typed=None, loc_error="", loc_note="", lang_typed=None,
                   price_typed=None, price_error="", mfilter=None,
                   add_typed=None, add_error="", remove_error="", shutdown_error="", shutdown_typed="",
                   ladder_typed=None, ladder_error="", ai_typed=None, ai_error="", push_typed=None, push_error="",
                   node=None, **kw) -> str:
    """Settings, the household's values (HMC#148), with the per-app settings links beside the refs.
    `node` is the page asked for (a GET of `/_hmc/settings/<node>`); a POST's answer is the node it
    acted on (menuweb.answer)."""
    # a bare saved answer (only a flash) is redirected to its page; anything typed or shown is drawn
    plain = not any(v for k, v in locals().items() if k not in ("con", "user", "kw", "node")) and set(kw) <= {"flash"}
    refs = {rid: central.get_ref(con, rid) for rid in central.CATALOG if rid in pages.CATALOG_META}

    def household() -> str:
        vals = {**{k: settings.get(k, con) for k in settings.LOCATION}, **(loc_typed or {})}
        tz = (loc_typed or {}).get("timezone", central.ref_fields(refs.get("hm/timezone")).get("value", ""))
        return pages.household_fold(pages.language_field(refs.get("hm/language"), lang_typed), vals, tz,
                                    bool(house.providers(con)), loc_error, loc_note)

    def ai_tokens() -> str:
        now = int(time.time())
        return pages.ai_tokens_fold(refs, settings.get("ai.ollama", con), settings.get("ai.threads", con),
                                    models.threads_auto(), aigate.months(con, now), limits=_limits_view(con),
                                    split=aigate.split(con, now), forecast=aiprofile.forecast(con, now),
                                    error=ai_error, typed=ai_typed)

    def alarms() -> str:
        chat, chat_src = settings.alarm_chat()
        return pages.notifications_fold(bool(settings.alarm_token()[0]), chat or "", chat_src,
                                        _setting_rows(con, settings.ATTENTION), alarm_typed, often_typed, alarm_error,
                                        push=push.shown(), push_typed=push_typed, push_error=push_error)
    title = lambda key: pages.e(i18n.t(key))
    # HMC#616: the page is the menu tree; each node's richer web fold is registered under its id and
    # drawn only when it is shown (HMC#734).
    web = {"settings/household": menuweb.Section(title("settings.household"), household, lambda: ""),
           "settings/ai-tokens": menuweb.Section(title("settings.ai_tokens"), ai_tokens),
           "settings/models": menuweb.Section(title("mdl.title"), lambda: _models_fold(
               con, models_typed, models_error, price_typed, price_error, mfilter, add_typed, add_error, remove_error,
               shutdown_error, shutdown_typed, ladder_typed, ladder_error)),
           "settings/alarms": menuweb.Section(title("settings.notifications"), alarms),
           # HMC#516: Routing is its own page and journey; Settings links to it instead of carrying a copy.
           "settings/routing": pages.routing_settings_fold(len(routing.workflows(con)), len(routing.rulesets(con)), 0)}
    return menuweb.answer("settings", user, menu.page_nodes(con, "settings"), web, node, plain, **kw)


def _setting_rows(con, keys) -> list:
    rows = []
    for key in keys:
        _, _, _, label, what, _ = settings.KEYS[key]
        value, src = settings.source(key, con)
        rows.append((key, label, what, value, src))
    return rows


def _system_page(con, user, cf_result=None, ops_typed=None, ops_error="", policy_typed=None,
                 policy_error="", policy_changed=None, node=None, **kw) -> str:
    """System, HMC itself (HMC#148): version, operations defaults, host policy and recovery
    code, Cloudflare, API tokens, Audit and Attention. `node` and `plain` as `_settings_page`."""
    plain = not any(v for k, v in locals().items() if k not in ("con", "user", "kw", "node")) and set(kw) <= {"flash", "waits"}
    # What a POST showed or refused: taken here, so the page's own arguments are left in kw.
    decl = kw.pop("declarations", None)     # a Declarations POST's answer: the fold shown open
    err = {k: kw.pop(f"{k}_error", "") for k in ("modules", "host", "updates", "space", "space_set", "certificate",
                                                 "certificate_set", "monitoring", "house", "troubleshoot",
                                                 "troubleshoot_set", "offsite", "tv", "radio", "passphrase", "demo")}
    typed = {k: kw.pop(f"{k}_typed", None) for k in ("space", "certificate", "troubleshoot", "radio")}
    task_errors = kw.pop("task_errors", None)
    shown = kw.pop("shown", None)
    waits = kw.pop("waits", False)          # an open by address: Backup's page comes before its content
    on = modules.on(con)
    title = lambda key, **say: pages.e(i18n.t(key, **say))

    def version() -> str:
        try:
            hs = agent.read(user["handle"], "hmc_status")
            attention.note_hmc_status(hs)
            own = pages.hmc_update_fold(config.VERSION, hs, selfupdate.newer(hs["tags"]), None)
        except agent.Error as e:
            own = pages.hmc_update_fold(config.VERSION, None, [], str(e))
        apps = (menuweb.block(pages.updates_fold(attention.UPDATES["plan"], _app_names(con), attention.UPDATES["at"],
                                                 autoupdate.values(con), autoupdate.apps(con), err["updates"]), "system/updates")
                if "updates" in on else "")
        return pages.fold(title("ver.page"), menuweb.block(own, "system/version") + apps, open_=bool(err["updates"]),
                          sub=newer())

    def newer() -> str:
        """HMC's version, and how much has a newer one: HMC itself and, with Updates on, each app."""
        due = len(attention.UPDATES["apps"]) if "updates" in on else 0
        return pages.version_sub(config.VERSION, due + bool(selfupdate.newer(attention.UPDATES["hmc"])))

    def host_page() -> str:
        try:
            return pages.host_fold(host.shown(agent.call(user["handle"], "host.state")), err["host"])
        except agent.Error as e:
            return pages.host_fold(None, err["host"] or f"Agent: {e}")

    def policy() -> str:
        try:
            pol = agent.call(user["handle"], "policy")
        except agent.Error as e:
            return pages.host_policy_fold(None, False, policy_error or f"Agent: {e}")
        return pages.host_policy_fold(pol["policy"], pol["passphrase_set"], policy_error,
                                      policy_typed, policy_changed, pol.get("shipped"))

    def recovery_sub() -> str:
        return title("ref.set") if onboard.recovery_at(con) else title("ref.not_set")

    def recovery() -> str:
        try:
            known = agent.call(user["handle"], "policy")["passphrase_set"]
        except agent.Error:
            known = None
        return pages.fold(title("rec.page"), menuweb.block(pages.recovery_fold(onboard.recovery_at(con)), "system/recovery")
                          + menuweb.block(pages.policy_passphrase_fold(known, err["passphrase"]), "system/policy-passphrase"),
                          open_=bool(err["passphrase"]), sub=recovery_sub())

    def devices() -> str:
        return pages.fold(title("sys.tvs"), menuweb.block(pages.tvs_fold(webos.listed(con), err["tv"]), "system/tvs")
                          + menuweb.block(pages.tv_package_fold(webos.package()), "system/tv-package")
                          + menuweb.block(pages.radio_fold(settings.get(radio.KEY, con), err["radio"], typed["radio"]),
                                          "system/radio"), open_=bool(err["tv"] or err["radio"]))

    def cloud() -> str:
        cf = pages.cloudflare_fold(cloudflare.state(), cloudflare.default_zone(), cloudflare.PERMISSIONS, cf_result)
        cert = pages.system_certificate_fold(origin.view(), _setting_rows(con, settings.ORIGIN), err["certificate"],
                                             typed["certificate"], err["certificate_set"])
        return pages.fold(title("sys.tunnels"), menuweb.block(cf, "system/cloudflare")
                          + menuweb.block(cert, "system/certificate"))

    def observability() -> str:
        obs = ""
        if "monitoring" in on:
            obs = (menuweb.block(pages.system_monitoring_fold(services.self_report(con), err["monitoring"]), "system/monitoring")
                   + menuweb.block(pages.system_exceptions_fold(_troubleshoot_view(con), err["troubleshoot"]), "system/exceptions")
                   + menuweb.block(pages.operations_fold(_setting_rows(con, settings.TROUBLESHOOT), typed["troubleshoot"],
                                                         err["troubleshoot_set"], action="/_hmc/system/exceptions/settings",
                                                         title=i18n.t("ts.schedule")), "system/exceptions-schedule"))
        return pages.fold(title("app.observability"), obs + pages.system_house_fold(house.report(con), err["house"]))

    def defaults() -> str:
        """The settings every app starts from, then the same as a document (one box is no page)."""
        return pages.fold(title("sys.defaults"), menuweb.block(pages.operations_fold(
            _setting_rows(con, settings.OPERATIONS), ops_typed, ops_error, title=i18n.t("operations.defaults")),
            "system/operations") + menuweb.block(decl or pages.declarations_fold(), "system/declarations"),
            open_=bool(ops_error or decl))

    # HMC#616: the page is the menu tree; each node's page is registered under its id and drawn only
    # when it is shown. A page that asks another service gives its row the last background look (HMC#734).
    page, inside = menuweb.Section, menuweb.Inside
    web = {"system/version": page(title("ver.page"), version, newer),
           "system/updates": inside("system/version"), "system/updates-auto": inside("system/version"),
           "system/host": page(title("host.title"), host_page, lambda: title("host.up", up=host.uptime())),
           "system/operations": page(title("sys.defaults"), defaults, lambda: ""),
           "system/demo": page(title("demo.title"), lambda: pages.demo_fold(demo.state(), demo.EVERY, err["demo"])),
           "system/modules": page(title("mod.title"), lambda: pages.modules_fold(on, modules.MODULES, err["modules"])),
           "system/loadtests": page(title("task.loadtests"), lambda: tasks.loadtests(con, task_errors), lambda: ""),
           "system/declarations": inside("system/operations"),
           "system/offsite": page(title("bk.title"), pages.backup_slot if waits else lambda: _backup_fold(con, err["offsite"]),
               lambda: pages.backup_known(offsite.KNOWN)) if "backup" in on else "",
           "system/space": page(title("spc.title"), lambda: pages.system_space_fold(
               space.view(con), _setting_rows(con, settings.SPACE), err["space"], typed["space"], err["space_set"])),
           "system/house": page(title("app.observability"), observability, lambda: ""),
           "system/monitoring": inside("system/house"), "system/exceptions": inside("system/house"),
           "system/exceptions-schedule": inside("system/house"),
           "system/cloudflare": page(title("sys.tunnels"), cloud, lambda: ""),
           "system/certificate": inside("system/cloudflare"),
           "system/policy": page(title("pol.title"), policy),
           "system/recovery": page(title("rec.page"), recovery, recovery_sub),
           "system/policy-passphrase": inside("system/recovery"),
           "system/tokens": page(title("tok.title"), lambda: pages.api_tokens_fold(
               apitokens.listing(con), apitokens.SCOPES, shown)),
           "system/tvs": page(title("sys.tvs"), devices, lambda: ""),
           "system/tv-package": inside("system/tvs"), "system/radio": inside("system/tvs"),
           "system/diag": menuweb.link_row("/_hmc/diag", i18n.t("aud.diag"), str(len(routing.diag_files())),
                                           node="system/diag")}
    kw.pop("scopes", None)
    return menuweb.answer("system", user, menu.page_nodes(con, "system"), web, node, plain, **kw)


def _backup_fold(con, error: str = "") -> str:
    return pages.system_backup_fold(services.system_report(con), pages.offsite_section(offsite.report(con), error))


def _troubleshoot_view(con) -> dict:
    money, cur = troubleshoot.spent(con)
    last = troubleshoot.last_run(con)
    m, svc, why = services.mode(con, "monitoring")
    ready = bool(svc) and services.loki_source(con) is not None
    return {"spent": f"{money:.2f} {cur} / {settings.get('troubleshoot.month_cap', con)} {cur}",
            "last": f"{pages._when(last['at'])}, {last['line']}" if last else "",
            "next": troubleshoot.next_at(con, int(time.time())) if ready else None,
            "running": troubleshoot._state["running"], "ready": ready,
            "why": "" if ready else (why if not svc else "Install Logs (Loki) from the App Store first."),
            "items": troubleshoot.items(con)}


def _review_state(con) -> dict:
    """What the catalogue's review block shows (docs/architecture.md)."""
    last = jobs.view(con.execute("SELECT * FROM jobs WHERE kind='modelreview' ORDER BY created DESC, rowid DESC "
                                 "LIMIT 1").fetchone())
    job = modelreview.pending(con)
    auto, every, key = settings.get("ai.review_auto", con), settings.get("ai.review_every", con), bool(modelreview.reviewer(con))
    return {"auto": auto, "every": every, "next": modelreview.next_at(auto, every, time.time()) if key else None,
            "reviewer": modelreview.reviewer_name(con), "key": key, "last": last,
            "pending": len(job["result"]["changes"]) if job else 0}


def _models_fold(con, typed=None, error: str = "", price_typed=None, price_error: str = "",
                 mfilter=None, add_typed=None, add_error: str = "",
                 remove_error: str = "", shutdown_error: str = "", shutdown_typed: str = "",
                 ladder_typed=None, ladder_error: str = "") -> str:
    rows = models.current(con)
    decl = models.declared(con)
    t, ep = models.tier(con), settings.get("ai.ollama", con)
    missing = None
    if t in models.LOCAL_TIERS and ep:
        tags, _ = models.ollama_models(ep, timeout=1.0)
        missing = None if tags is None else [m for m in models.needs(t) if not models.held(m, tags)]
    view = modelcat.view(con)
    own = models.overrides(con)
    unlinked, custom = models.unlinked(con, decl), models.custom(con, rows)
    # A refused household row comes back with its form (typed) and shows in its table; a refused
    # tier or pull has none and shows at the top of the fold.
    grid = pages.purpose_grid(view, rows, decl, own, custom, unlinked, error if typed else "", typed,
                              recommend=modelreview.recommended(con, view))
    return pages.models_fold(t, unlinked, rows, "" if typed else error,
                             open_=bool(price_error or typed or add_error or add_typed or remove_error
                                        or shutdown_error),
                             engine=models.engine_state(), missing=missing,
                             catalogue=pages.catalogue_fold(view, rows, decl, own, price_error, price_typed,
                                                            review=_review_state(con), flt=mfilter, add_typed=add_typed,
                                                            add_error=add_error, remove_error=remove_error,
                                                            shutdowns=pages.shutdowns_block(retire.retiring(con), {
                                                                (m["backend"], m["model"]): retire.replacements(con, m["backend"], m["model"])
                                                                for m in retire.retiring(con)}, shutdown_error, shutdown_typed,
                                                                {"url": settings.get(modelfeed.KEY, con), "state": modelfeed.state(con)}), new=modelnew.state(con)),
                             grid=grid + pages.ladder_fold(view, rows, decl, own, ladder.household(con), ladder.own(con),
                                                           _gateway_apps(con), ladder_error, ladder_typed),
                             has_key=_has_ai_key(con), custom=custom)


def _gateway_apps(con) -> set:
    """The enrolled apps that declare `ai.gateway` (contract 2.19)."""
    out = set()
    for r in registry.enrolled(con):
        try:
            if (json.loads(r["contract"] or "{}").get("ai") or {}).get("gateway"):
                out.add(r["app"])
        except (ValueError, AttributeError):
            continue
    return out


def _limits_view(con) -> list[dict]:
    """Settings › AI tokens: per cloud provider its limit, this month's spend and
    the currency its prices are in."""
    lim, got, now = ladder.limits(con), ladder.spent(con, int(time.time())), int(time.time())
    cur = {r["backend"]: modelcat.unit_currency(r["price_unit"] or "") for r in
           con.execute("SELECT backend, MAX(price_unit) AS price_unit FROM models_catalogue WHERE removed_at IS NULL GROUP BY backend")}
    return [{"backend": b, "limit": lim.get(b), "spent": got.get(b, (0.0, ""))[0],
             "currency": got.get(b, (0.0, ""))[1] or cur.get(b) or "USD", "over": ladder.over(con, b, now)}
            for b in ("anthropic", "openai", "gemini")]


def _has_ai_key(con) -> bool:
    return bool((central.get_ref(con, "llm/openai") or {"secret_fp": None})["secret_fp"])


def _sizing_body(con, user, action: str, warn: str = "", ollama: str | None = None) -> str:
    """Sizing (docs/architecture.md): the agent's host facts, what Ollama holds, the proposal."""
    try:
        facts, ferr = agent.read(user["handle"], "host_facts"), ""
    except agent.Error as e:
        facts, ferr = None, str(e)
    ep = settings.get("ai.ollama", con) if ollama is None else ollama
    tags, terr = models.ollama_models(ep)
    deployable = "" if ep else models.engine_endpoint(con)
    return pages.sizing_body(facts, ferr, ep, tags, terr, models.propose(facts, _has_ai_key(con), ep or deployable),
                             models.tier(con), action, warn=warn, deployable=bool(deployable))


def _apply_sizing(con, handle: str, tier: str, ollama: str, facts=None, start: bool = True) -> tuple[str | None, str]:
    """(error, warning). Sets the tier and the endpoint, rewrites the rows and hands each set
    purpose to the apps that declare it. Above the proposal is allowed, with the warning.
    A local tier with no endpoint takes the catalogue's Ollama (D5b); `start` deploys it and
    pulls the tier's models now, the first setup leaves that to its end (`_advance`), after
    the apps it installs."""
    try:
        ollama = settings.check("ai.ollama", ollama)
    except ValueError as e:
        return f"Ollama endpoint: {e}", ""
    if tier not in models.TIER_NAMES:
        return "Choose a tier.", ""
    if tier in models.LOCAL_TIERS and not ollama:
        ollama = models.engine_endpoint(con)
        if not ollama:
            return f"Tier {tier} runs Ollama and HMC cannot deploy one here: give its endpoint, or choose external or off.", ""
    warn = ""
    if facts is not None:
        proposed, why = models.propose(facts, _has_ai_key(con), ollama)
        if models.rank(tier) < models.rank(proposed):
            warn = f"{tier} is above the proposal ({proposed}: {why}); the engine may not fit."
    models.apply_tier(con, handle, tier, ollama)
    models.link(con, handle)
    if start:
        _start_engine(con, handle)
    return None, warn


def _start_engine(con, handle: str) -> bool:
    """Deploy and pull for the household's tier (models.start_engine); False when it is not a
    local tier or a run is already going."""
    return models.start_engine(models.tier(con) or "", settings.get("ai.ollama", con), handle)


def _advance(con, handle: str, step: str) -> str:
    """onboard.advance; the step that ends the flow also starts the AI engine, after the apps."""
    before = onboard.step(con)
    after = onboard.advance(con, handle, step)
    if after == "done" and before != "done":
        _start_engine(con, handle)
    return after


@app.get("/_hmc/settings")
def settings_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        flt = {k: request.query_params.get(k, "")[:80] for k in ("where", "purpose", "app", "sort")}
        return _html(_settings_page(con, user, flash=_msg(request), mfilter=flt))
    finally:
        con.close()


@app.get("/_hmc/system")
def system_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        return _html(_system_page(con, user, flash=_msg(request)))
    finally:
        con.close()


def _network_topology(rows):
    """What the Web access board draws, from local facts only (HMC#637): HMC's origin host, the
    apps on their own tunnel, the apps on HMC's origin, the registered apps, which app a policy
    belongs to, and the Traefik names of each policy (empty when its API cannot be asked)."""
    con = _con()
    try:
        known = [r['app'] for r in con.execute("SELECT app FROM apps WHERE state IN ('enrolled','adapter') ORDER BY app")]
        on_origin = [r['app'] for r in con.execute(     # as edge.hosts: these reach the WAN through HMC's tunnel
            "SELECT app FROM apps WHERE state IN ('enrolled','adapter') "
            "AND COALESCE(base_path,'') NOT IN ('','/') ORDER BY app")]
        own = [{'app': r['app'], 'host': r['host']} for r in con.execute("SELECT app, host FROM app_edge ORDER BY app")]
    finally:
        con.close()
    owner = {r['resource']: next((a for a in known + ['hmc'] if a == r['resource'] or catalogue.own_label(a) == r['resource']),
                                 r['resource']) for r in rows}
    hosts = {}
    # A router names its policy as a middleware (hmc-access-<resource>), not by its own name:
    # hmbckp's router is `zerobyte`, hmtrip's `hmc-agent-hmtrip`.
    for router in edge._routers() or []:
        found = re.findall(r"Host\(`([^`]+)`\)", router.get('rule', ''))
        for m in router.get('middlewares') or []:
            name = str(m).split('@')[0].removeprefix('hmc-access-')
            if name in owner and found and str(m).startswith('hmc-access-'):
                hosts.setdefault(name, []).extend(h for h in found if h not in hosts.get(name, []))
    return {'origin': urlsplit(config.ORIGIN).hostname or '', 'edge': own, 'apps': on_origin,
            'known': known, 'owner': owner, 'hosts': hosts}


def _web_access_page(user, error='', status=200, selected=None):
    try:
        rows = webaccess.listing(user['handle'])['resources']
    except agent.Error as exc:
        rows, error, status = [], str(exc), 503
    if selected is not None and not error and not any(r['resource'] == selected for r in rows):
        return _not_found()
    topo = _network_topology(rows) if selected is None and not error else None
    return _html(pages.web_access_page(user, rows, error, selected, topo), status)


@app.get('/_hmc/system/web-access')
def web_access_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        return early or _web_access_page(user)
    finally:
        con.close()


@app.post('/_hmc/system/web-access/{resource}')
async def web_access_save(resource: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        form = await _form(request)
        try:
            webaccess.save(con, user['handle'], resource, {
                'revision': form.get('revision'),
                'source_ranges': form.get('source_ranges', '').split()})
        except (agent.Error, ValueError) as exc:
            status = 409 if 'policy changed' in str(exc) else 400
            app_ = form.get('app') if registry.APP_NAME.fullmatch(form.get('app') or '') else resource
            if form.get('return_to') == 'app' and registry.APP_NAME.fullmatch(app_):
                # A refused inline edit must retain both the draft and the app's
                # controls. Keep its submitted revision so stale writes still fail.
                network = pages.network_part(resource, {
                    'revision': form.get('revision', ''),
                    'source_ranges': form.get('source_ranges', '').splitlines()}, str(exc), app=app_)
                row = registry.get(con, app_)
                if row and row['state'] != 'adapter':
                    return _registry_detail(con, user, row, override={'network': network}, status=status)
                return _run_page(con, user, app_, override={'network': network}, status=status)
            return _web_access_page(user, str(exc), status, resource)
        app_ = form.get('app') if registry.APP_NAME.fullmatch(form.get('app') or '') else resource
        return RedirectResponse(f'/_hmc/ops/{quote(app_, safe="")}/web?m=saved' if form.get('return_to') == 'app' else '/_hmc/system/web-access', status_code=303)
    finally:
        con.close()


@app.get('/_hmc/system/web-access/{resource}')
def web_access_resource(resource: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        return early or _web_access_page(user, selected=resource)
    finally:
        con.close()


@app.get("/_hmc/system/radio")
def radio_page(request: Request):
    """The alarm on the household's HMRadio (hmradio#2); without an address, the page that takes one."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if not early and not settings.get(radio.KEY, con):
            return RedirectResponse("/_hmc/system/tvs", status_code=303)
        return early or _html(pages.radio_page(user, radio.view(con), flash=_msg(request)))
    finally:
        con.close()


@app.post("/_hmc/system/radio")
async def radio_host_page(request: Request):
    return await run_in_threadpool(_radio_host_page, request, await _form(request))


def _radio_host_page(request: Request, f: dict):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            radio.set_host(con, user["handle"], f.get("host"))
        except ValueError as exc:
            return _html(_system_page(con, user, node="system/tvs", radio_error=str(exc), radio_typed=f.get("host", "")), 400)
        return RedirectResponse("/_hmc/system/tvs?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/system/radio/alarm")
async def radio_alarm_page(request: Request):
    return await run_in_threadpool(_radio_alarm_page, request, await _form(request))


def _radio_alarm_page(request: Request, f: dict):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = None
        try:
            typed = radio.from_form(f)
            radio.set_alarm(con, user["handle"], typed)
        except radio.Error as exc:
            return _html(pages.radio_page(user, radio.view(con), str(exc), typed), exc.status)
        return RedirectResponse("/_hmc/system/radio?m=saved", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/api/system/radio")
def api_radio(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or radio.view(con)
    finally:
        con.close()


@app.put("/_hmc/api/system/radio")
async def api_radio_host(request: Request):
    """{host}: the radio's address, empty to forget it."""
    body, early = await _json_body(request)
    return early or await run_in_threadpool(_api_radio, request, body, False)


@app.put("/_hmc/api/system/radio/alarm")
async def api_radio_alarm(request: Request):
    """Any of {enabled, hour, minute, days, station, volume}: written to the radio."""
    body, early = await _json_body(request)
    return early or await run_in_threadpool(_api_radio, request, body, True)


def _api_radio(request: Request, body: dict, alarm: bool):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        try:
            if alarm:
                radio.set_alarm(con, user["handle"], body)
            else:
                radio.set_host(con, user["handle"], body.get("host"))
        except radio.Error as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except ValueError as exc:
            return _bad(str(exc))
        return radio.view(con)
    finally:
        con.close()


@app.get('/_hmc/api/system/web-access')
def api_web_access(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            return webaccess.listing(user['handle'])
        except agent.Error as exc:
            return JSONResponse({'error': str(exc)}, status_code=503)
    finally:
        con.close()


@app.put('/_hmc/api/system/web-access/{resource}')
async def api_web_access_save(resource: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        body, early = await _json_body(request)
        if early:
            return early
        try:
            return webaccess.save(con, user['handle'], resource, body)
        except agent.Unreachable as exc:
            return JSONResponse({'error': str(exc)}, status_code=503)
        except (agent.Error, ValueError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=409 if 'policy changed' in str(exc) else 400)
    finally:
        con.close()


SYSTEM_BACKUP = {"run": services.run_system, "own": services.own_schedule, "putback": services.put_back, "release": services.release,
                 "delete": services.delete_schedule, "delete-volume": services.delete_volume}


@app.post("/_hmc/system/backup")
async def system_backup(request: Request):
    """HMC#62 part 6: own, put back, release or delete a zerobyte schedule that is not one
    app's, or delete a volume no schedule uses. Each is the operator's click, audited."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        do = SYSTEM_BACKUP.get(f.get("action", ""))
        if not do or not f.get("ref"):
            return _html(_system_page(con, user, error=i18n.t("bk.unknown")), 400)
        try:
            line = do(con, f["ref"], user["handle"])
        except services.Step as e:
            return _html(_system_page(con, user, error=str(e)), 400)
        return _html(_system_page(con, user, flash=line[0].upper() + line[1:] + "."))
    finally:
        con.close()


@app.post("/_hmc/system/offsite")
async def system_offsite(request: Request):
    """HMC#36 (gdrive.py, offsite.py): save or remove the admin's own Google client; connect Google
    Drive with a device code, check, cancel; connect S3, SFTP or MEGA from their forms; disconnect
    any of them; save which schedule copies where."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        action, flash = f.get("action", ""), ""
        try:
            if action == "client_save":
                flash = gdrive.save_client(f.get("client_id", ""), f.get("client_secret", ""), user["handle"]) + "."
                db.audit(con, user["handle"], "backup.offsite.client", "gdrive",
                         f"client {f.get('client_id', '').strip()} saved")
            elif action == "client_remove":
                flash = gdrive.remove_client() + "."
                db.audit(con, user["handle"], "backup.offsite.client", "gdrive", "client removed")
            elif action == "connect" and f.get("target", "gdrive") == "gdrive":
                gdrive.start(user["handle"], _issue)
                db.audit(con, user["handle"], "backup.offsite.start", "gdrive", "device code asked")
            elif action == "connect":
                # restic init over the network, and for MEGA maybe zerobyte's restart: not on the loop
                flash = await asyncio.to_thread(offsite.connect, f.get("target", ""), f, user["handle"], _issue) + "."
            elif action == "cancel":
                gdrive.cancel()
            elif action == "disconnect":
                flash = offsite.disconnect(con, f.get("target", "gdrive"), user["handle"]) + "."
            elif action == "recreate":
                flash = offsite.recreate(con, f.get("target", ""), user["handle"]) + "."
            elif action == "schedules":
                flash = offsite.set_schedules(con, f, user["handle"]) + "."
            elif action != "check":
                return _html(_system_page(con, user, offsite_error="Unknown action."), 400)
        except (gdrive.Error, services.Step) as e:
            return _html(_system_page(con, user, offsite_error=str(e)), 400)
        return _html(_system_page(con, user, flash=flash))
    finally:
        con.close()


@app.post("/_hmc/system/host/{action}")
async def system_host(request: Request, action: str):
    """System › Host's buttons. Reboot and shut down ask for their own word."""
    form = await request.form()
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if action not in (*host.ACTIONS, "cancel"):
            return _html(_system_page(con, user, host_error=i18n.t("host.unknown")), 404)
        if action in host.ACTIONS and host.ACTIONS[action][1] and form.get("confirm", "").strip() != action:
            return _html(_system_page(con, user, host_error=i18n.t("host.confirm", word=action)), 400)
        try:
            out = (agent.call(user["handle"], "host.cancel") if action == "cancel"
                   else agent.call(user["handle"], "host.schedule", action=action))
        except agent.Error as e:
            return _html(_system_page(con, user, host_error=f"Agent: {e}"), 409)
        if action == "cancel":
            flash = (i18n.t("host.cancelled", what=i18n.t(f"host.done.{out['cancelled']}")) if out["cancelled"]
                     else i18n.t("host.none_scheduled"))
        else:
            flash = i18n.t("host.scheduled", when=pages.host_when(out))
        return _html(_system_page(con, user, flash=flash))
    finally:
        con.close()


@app.post("/_hmc/system/modules")
async def system_modules(request: Request):
    """docs/architecture.md: the setup page's switches, later."""
    names = (await request.form()).getlist("module")
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        before = modules.on(con)
        error = _apply_modules(con, user["handle"], names)
        if error:
            return _html(_system_page(con, user, modules_error=error), 400)
        con.commit()
        now = modules.on(con)
        flash = i18n.t("mod.unchanged") if now == before else i18n.t("mod.now", list=", ".join(
            pages.module_say(n, title) for n, title, _, _ in modules.MODULES if n in now) or i18n.t("mod.none"))
        return _html(_system_page(con, user, flash=flash))
    finally:
        con.close()


@app.post("/_hmc/system/monitoring")
async def system_monitoring(request: Request):
    """HMC#62 part 7: monitor HMC itself, with the overview and infrastructure dashboards, or stop."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            if f.get("enroll") == "1":
                line = "Monitoring HMC: " + services.enroll_self(con, user["handle"])
            else:
                line = "HMC monitoring stopped: " + services.unenroll_self(con, user["handle"])
            con.commit()
        except services.Step as e:
            return _html(_system_page(con, user, monitoring_error=str(e)), 400)
        return _html(_system_page(con, user, flash=line + "."))
    finally:
        con.close()


@app.post("/_hmc/system/space")
async def system_space(request: Request):
    """HMC#338: Measure now, or Clean now for one class. A safe class asks for the word `clean`; a
    manual one for its own name, so a stray tap cannot throw away what a person may want back.
    Both run in the background (a clean takes minutes) and the fold reports when they are done."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if f.get("action") == "measure":
            ok = space.start_measure()
            return _html(_system_page(con, user, flash=i18n.t("spc.measuring") if ok else i18n.t("spc.busy")))
        cls = f.get("cls", "")
        if f.get("action") != "clean" or cls not in space.SAFE + space.MANUAL:
            return _html(_system_page(con, user, space_error=i18n.t("spc.unknown")), 400)
        manual = cls in space.MANUAL
        word = cls if manual else "clean"
        if (f.get("confirm") or "").strip() != word:
            return _html(_system_page(con, user, space_error=i18n.t("host.confirm", word=word)), 400)
        if not space.start_clean(user["handle"], [cls], manual):
            return _html(_system_page(con, user, space_error=i18n.t("spc.other_job")), 400)
        return _html(_system_page(con, user, flash=i18n.t("spc.cleaning", what=_lower(i18n.t(f"spc.label.{cls}")))))
    finally:
        con.close()


def _lower(label: str) -> str:
    """A label inside a sentence: lower case, but German nouns keep their capital."""
    return label if i18n.lang() == "de" else label.lower()


@app.post("/_hmc/system/exceptions")
async def system_exceptions(request: Request):
    """The Exceptions page's buttons: run, or approve|dismiss with the exception's id."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        a, fp = f.get("action", ""), f.get("id", "")
        try:
            if a == "run":
                troubleshoot.start(con, user["handle"])
                return RedirectResponse("/_hmc/system/exceptions?m=started", status_code=303)
            if a == "approve" and re.fullmatch(r"[0-9a-f]{16}", fp):
                troubleshoot.approve(con, fp, user["handle"])
            elif a == "dismiss" and re.fullmatch(r"[0-9a-f]{16}", fp):
                troubleshoot.dismiss(con, fp, user["handle"])
            else:
                return _html(_system_page(con, user, troubleshoot_error="unknown action"), 400)
        except troubleshoot.Unavailable as e:
            return _html(_system_page(con, user, troubleshoot_error=str(e)), 400)
        con.commit()
        return RedirectResponse("/_hmc/system/exceptions?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/system/exceptions/settings")
async def system_exceptions_settings(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = {k: f.get(k, "") for k in settings.TROUBLESHOOT}
        clean, errors = {}, []
        for key in settings.TROUBLESHOOT:
            try:
                clean[key] = settings.check(key, typed[key])
            except ValueError as e:
                errors.append(f"{pages.setting_say(key, settings.KEYS[key][3], '')[0]}: {e}")
        if errors:
            return _html(_system_page(con, user, troubleshoot_typed=typed, troubleshoot_set_error=" ".join(errors)), 400)
        for key in [k for k in settings.TROUBLESHOOT if clean[k] != settings.get(k, con)]:
            settings.put(con, user["handle"], key, clean[key])
        con.commit()
        return RedirectResponse("/_hmc/system/exceptions?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/system/space/settings")
async def system_space_settings(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = {k: f.get(k, "") for k in settings.SPACE}
        clean, errors = {}, []
        for key in settings.SPACE:
            try:
                clean[key] = settings.check(key, typed[key])
            except ValueError as e:
                errors.append(f"{pages.setting_say(key, settings.KEYS[key][3], '')[0]}: {e}")
        if errors:
            return _html(_system_page(con, user, space_typed=typed, space_set_error=" ".join(errors)), 400)
        for key in [k for k in settings.SPACE if clean[k] != settings.get(k, con)]:
            settings.put(con, user["handle"], key, clean[key])
        return RedirectResponse("/_hmc/system/space?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/system/certificate")
async def system_certificate(request: Request):
    """HMC#454: Check now, or Renew now for a self-signed certificate. Renewal takes seconds (a
    key, then Traefik's reload), so it runs in the request and the page says how it went."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if f.get("action") == "check":
            await asyncio.to_thread(origin.check)
            return _html(_system_page(con, user, flash=i18n.t("cert.checked_flash")))
        if f.get("action") != "renew":
            return _html(_system_page(con, user, certificate_error=i18n.t("spc.unknown")), 400)
        try:
            line = await asyncio.to_thread(origin.renew, user["handle"])
        except agent.Error as e:
            return _html(_system_page(con, user, certificate_error=f"Agent: {e}"), 400)
        return _html(_system_page(con, user, flash=line))
    finally:
        con.close()


@app.post("/_hmc/system/certificate/settings")
async def system_certificate_settings(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = {k: f.get(k, "") for k in settings.ORIGIN}
        clean, errors = {}, []
        for key in settings.ORIGIN:
            try:
                clean[key] = settings.check(key, typed[key])
            except ValueError as e:
                errors.append(f"{settings.KEYS[key][3]}: {e}")
        if errors:
            return _html(_system_page(con, user, certificate_typed=typed, certificate_set_error=" ".join(errors)), 400)
        for key in [k for k in settings.ORIGIN if clean[k] != settings.get(k, con)]:
            settings.put(con, user["handle"], key, clean[key])
        return RedirectResponse("/_hmc/system/certificate?m=saved", status_code=303)
    finally:
        con.close()


@app.post("/_hmc/system/house")
async def system_house(request: Request):
    """HMC#232: ask the text model for House checks, or accept or reject one. A decision is
    written to Grafana at once (services.apply_self), not at the next tick."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            action = f.get("action")
            if action in ("ask", "choose"):
                line = f"Asking {house.start(con, user['handle'], action)}; the proposal fills in the background"
            elif action in ("accept", "reject", "accept-chosen"):
                line = (house.accept_chosen(con, user["handle"]) if action == "accept-chosen" else
                        house.decide(con, int(f.get("id") or 0), action == "accept", user["handle"]))
                con.commit()
                line += "; Grafana: " + services.apply_self(con, "hmc", f"House checks changed by {user['handle']}")
            else:
                raise house.Unavailable("unknown action")
            con.commit()
        except (house.Unavailable, services.Step, ValueError) as e:
            return _html(_system_page(con, user, house_error=str(e)), 400)
        return _html(_system_page(con, user, flash=line + "."))
    finally:
        con.close()


def _moved(request: Request, to: str):
    """An old URL of HMC's own pages (HMC#148) sends a signed-in admin to its new home, the
    query (the flash) kept; the browser keeps the #fragment. It signs the caller in first,
    like every route: a stranger is sent to the login, not told where the page went."""
    con = _con()
    try:
        _, early = _page_user(request, con, admin=True)
        if early:
            return early
    finally:
        con.close()
    q = request.url.query
    return RedirectResponse(to + (f"?{q}" if q and "#" not in to else ""), 303)


@app.get("/_hmc/admin/refs")
def central_refs(request: Request):
    """The old settings page was split into Settings and System."""
    return _moved(request, "/_hmc/settings")


@app.post("/_hmc/admin/api-tokens")
async def api_token_create(request: Request):
    form = await request.form()
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        name = str(form.get("name", ""))
        scopes = [v for v in form.getlist("scope") if isinstance(v, str)]
        try:
            token = apitokens.create(con, user["handle"], name, scopes)
        except ValueError as e:
            return _html(_system_page(con, user, error=str(e)), 400)
        # The one time the text exists outside the caller's hands; the page is no-store.
        return _html(_system_page(con, user, shown=(name.strip(), token)))
    finally:
        con.close()


@app.post("/_hmc/admin/api-tokens/{token_id}/scopes")
async def api_token_scopes(token_id: str, request: Request):
    form = await request.form()
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        scopes = [v for v in form.getlist("scope") if isinstance(v, str)]
        try:
            ok = token_id.isdigit() and apitokens.edit_scopes(con, user["handle"], int(token_id), scopes)
        except ValueError as e:
            return _html(_system_page(con, user, error=str(e)), 400)
        if not ok:
            return _not_found()
        return _html(_system_page(con, user, flash=i18n.t("tok.scopes_saved")))
    finally:
        con.close()


@app.post("/_hmc/admin/api-tokens/{token_id}/revoke")
def api_token_revoke(token_id: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not (token_id.isdigit() and apitokens.revoke(con, user["handle"], int(token_id))):
            return _not_found()
        return _html(_system_page(con, user, flash=i18n.t("tok.revoked_flash")))
    finally:
        con.close()


@app.post("/_hmc/admin/tvs")
async def tv_add_page(request: Request):
    """System › TVs: add a TV in developer mode (HMC#673)."""
    f = await _form(request)
    return await run_in_threadpool(_tv_add_page, request, f)


def _tv_add_page(request: Request, f: dict):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        person = f.get("person", "").strip() or user["handle"]
        if not accounts.active(con, person):
            return _html(_system_page(con, user, node="system/tvs", tv_error="No such person."))
        st, out = webos.add(con, f.get("name"), f.get("host", "").strip(), f.get("passphrase"), person)
        if st != 201:
            return _html(_system_page(con, user, node="system/tvs", tv_error=out["error"]))
        db.audit(con, user["handle"], "tv.add", out["id"], f"{out['name']} {out['host']} for {person}")
        return _html(_system_page(con, user, node="system/tvs", flash=f"{out['name']} added."))
    finally:
        con.close()


@app.post("/_hmc/admin/tvs/package")
async def tv_package_page(request: Request):
    form = await request.form()
    f = form.get("file")
    data = await f.read() if hasattr(f, "read") else b""
    return await run_in_threadpool(_tv_package_page, request, data)


def _tv_package_page(request: Request, data: bytes):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        st, out = webos.store(data)
        if st != 200:
            return _html(_system_page(con, user, node="system/tvs", tv_error=out["error"]))
        db.audit(con, user["handle"], "tv.package", "hmtv", f"{out['size']} bytes {out['sha256'][:12]}")
        return _html(_system_page(con, user, node="system/tvs", flash="HMTv package kept."))
    finally:
        con.close()


@app.post("/_hmc/admin/tvs/{tid}/{what}")
def tv_act_page(tid: str, what: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if what == "install":
            st, out = webos.install(con, tid, user["handle"], config.ORIGIN)
            db.audit(con, user["handle"], "tv.install", tid, out.get("step") or out.get("error", ""))
            if st != 200:
                return _html(_system_page(con, user, node="system/tvs", tv_error=out.get("step") or out["error"]))
            return _html(_system_page(con, user, node="system/tvs", flash="HMTv installed and started."))
        if what == "remove" and webos.remove(con, tid):
            db.audit(con, user["handle"], "tv.remove", tid)
            return _html(_system_page(con, user, node="system/tvs", flash="TV removed."))
        return _not_found()
    finally:
        con.close()


@app.post("/_hmc/admin/settings")
async def operations_save(request: Request):
    """S6c Part A: the four operations settings. All are validated before any is kept, so a
    refused form changes nothing. A field equal to what is already in effect is not stored:
    saving the form untouched must not turn the pod's starting values into saved ones."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = {k: f.get(k, "") for k in settings.OPERATIONS}
        clean, errors = {}, []
        for key in settings.OPERATIONS:
            try:
                clean[key] = settings.check(key, typed[key])
            except ValueError as e:
                errors.append(f"{pages.setting_say(key, settings.KEYS[key][3], '')[0]}: {e}")
        if errors:
            return _html(_system_page(con, user, ops_typed=typed, ops_error=" ".join(errors)), 400)
        changed = [k for k in settings.OPERATIONS if clean[k] != settings.get(k, con)]
        for key in changed:
            settings.put(con, user["handle"], key, clean[key])
        return _html(_system_page(con, user, flash=i18n.t("operations.saved", n=len(changed)) if changed
                                else i18n.t("msg.unchanged")))
    finally:
        con.close()


@app.get("/_hmc/attention")
def attention_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        found = attention.for_user(attention.items(con), user["handle"])
        for i in found:      # an update already running shows as such, not as a second Update
            if i.get("update") and i["key"].startswith("newer:"):
                i["update"]["busy"] = ops.busy(i["key"][6:].split("@")[0])
        return _html(pages.attention_page(user, found, attention.summary(found), flash=_msg(request),
                                          show_dismissed=request.query_params.get("dismissed") == "1"))
    finally:
        con.close()


@app.get("/_hmc/attention/item")
def attention_item(request: Request, key: str = ""):
    """HMC#332: one item's Details, facts and context only. Nothing here starts or acknowledges."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        i = next((x for x in attention.for_user(attention.items(con), user["handle"]) if x["key"] == key), None)
        return _html(pages.attention_item_page(user, i), 200 if i else 404)
    finally:
        con.close()


@app.post("/_hmc/attention/ack")
async def attention_ack(request: Request):
    """HMC#47: acknowledge one item, or with `dismiss=1` also take it off the list. A red one
    needs a reason, which goes into the audit."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        dismiss = f.get("dismiss") == "1"
        why = attention.acknowledge(con, user["handle"], f.get("key", ""), f.get("reason", ""), dismiss)
        if why:
            found = attention.for_user(attention.items(con), user["handle"])
            return _html(pages.attention_page(user, found, attention.summary(found), error=why), 400)
        return RedirectResponse(f"/_hmc/attention?m={'dismissed' if dismiss else 'acked'}", status_code=303)
    finally:
        con.close()


def _checked(typed: dict) -> tuple[dict, str]:
    """(settings keys as stored, "" or what is wrong with each) of a form's values."""
    clean, errors = {}, []
    for key, value in typed.items():
        try:
            clean[key] = settings.check(key, value)
        except ValueError as e:
            errors.append(f"{pages.setting_say(key, settings.KEYS[key][3], '')[0]}: {e}")
    return clean, " ".join(errors)


@app.post("/_hmc/admin/alarms")
async def alarms_save(request: Request):
    """Settings › Notifications: the Telegram bot token (kept only after getMe says ok), the chat id
    and how often attention items are sent (HMC#47)."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        token, chat = f.get("token", "").strip(), f.get("chat", "").strip()
        if "quiet_start" in f or "quiet_end" in f:
            start, end = f.get("quiet_start", ""), f.get("quiet_end", "")
            f["attention.quiet"] = f"{start}-{end}" if start or end else ""
        often = {k: f[k] for k in settings.ATTENTION if k in f}
        clean, error = _checked(often)
        if not error and (token or chat or settings.alarm_chat()[0]):   # no Telegram yet: the rest still saves
            error = await _apply_alarm(con, user["handle"], token, chat)
        if error:
            return _html(_settings_page(con, user, alarm_typed=chat, often_typed=often, alarm_error=error), 400)
        for key in [k for k in clean if clean[k] != settings.get(k, con)]:
            settings.put(con, user["handle"], key, clean[key])
        return _html(_settings_page(con, user, flash=i18n.t("alarm.kept")))
    finally:
        con.close()


@app.post("/_hmc/admin/alarms/test")
async def alarms_test(request: Request):
    """Send one message with the token and chat in effect and say what Telegram answered."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        token, _ = settings.alarm_token()
        chat, _ = settings.alarm_chat()
        if not (token and chat):
            return _html(_settings_page(con, user, alarm_error=i18n.t("alarm.test_first")), 400)
        status, why = await asyncio.to_thread(
            settings.tg_send, token, chat, f"HMC test alarm from {config.ORIGIN}, sent by {user['handle']}.")
        db.audit(con, user["handle"], "alarm-test", "telegram", f"http={status}")
        if status != 200:
            return _html(_settings_page(con, user, alarm_error=i18n.t("alarm.test_failed", why=why)), 400)
        return _html(_settings_page(con, user, flash=i18n.t("alarm.test_sent", why=why)))
    finally:
        con.close()


@app.post("/_hmc/admin/push")
async def push_save(request: Request):
    """Settings › Notifications, Phones: the Apple key, kept only after Apple takes it."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        why = await _apply_push(con, user["handle"], f)
        if why:
            typed = {k: f.get(k, "") for k in push.CREDENTIAL if k != "key"}
            return _html(_settings_page(con, user, push_typed=typed, push_error=i18n.t("push.refused", why=why)), 400)
        return _html(_settings_page(con, user, flash=i18n.t("push.kept")))
    finally:
        con.close()


@app.post("/_hmc/admin/push/remove")
async def push_remove(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        push.forget()
        db.audit(con, user["handle"], "push-key-remove", "apns")
        return _html(_settings_page(con, user, flash=i18n.t("push.removed")))
    finally:
        con.close()


@app.post("/_hmc/admin/push/test")
async def push_test(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        n, why = await run_in_threadpool(_push_test, user["handle"])
        db.audit(con, user["handle"], "push-test", "apns", f"sent={n}")
        if not n:
            return _html(_settings_page(con, user, push_error=i18n.t("push.test_failed", why=why)), 400)
        return _html(_settings_page(con, user, flash=i18n.t("push.test_sent", n=n)))
    finally:
        con.close()


def _push_test(handle: str):
    con = _con()        # the page's own connection stays on its thread
    try:
        return push.test(con, {"handle": handle})
    finally:
        con.close()


def _policy_form(f) -> tuple[dict, dict]:
    """The typed fields as shown back, and as the agent takes them: lists split on commas and
    whitespace, an empty image as null. The agent validates; HMC only shapes."""
    typed = {key: f.get(f"p.{key}", "").strip() for key, _, _ in pages.POLICY_FIELDS}
    policy = {k: (v or None) if k.endswith("_image") else [x for x in v.replace(",", " ").split() if x]
              for k, v in typed.items()}
    return typed, policy


@app.post("/_hmc/admin/policy")
async def policy_save(request: Request):
    """S6c Part B: the agent's allow.json, saved by the agent itself behind its passphrase.
    The passphrase passes through to the agent and nowhere else: not the audit line, not the
    page shown back."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed, policy = _policy_form(f)
        try:
            r = await asyncio.to_thread(agent.call, user["handle"], "policy_set",
                                        policy=policy, passphrase=f.get("passphrase", ""))
        except agent.Error as e:
            return _html(_system_page(con, user, policy_typed=typed, policy_error=i18n.t("pol.not_saved", why=e)), 400)
        return _html(_system_page(con, user, policy_changed=r["changed"], flash=i18n.t("pol.saved")))
    finally:
        con.close()


@app.post("/_hmc/admin/recovery")
async def recovery_new(request: Request):
    """A new recovery code, shown once; the old one stops working. The admin's own passphrase
    first, so a session left open on a shared screen cannot mint one."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if not accounts.check_passphrase(f.get("passphrase", ""), user["pw_hash"]):
            return _html(_system_page(con, user, error=i18n.t("rec.wrong")), 403)
        code = onboard.new_recovery(con, user["handle"])
    finally:
        con.close()
    return _html(pages.recovery_shown(code, "/_hmc/system", i18n.t("rec.stored_system"),
                                      title=i18n.t("rec.new_title")))


def _running_ops() -> str:
    """Why HMC's own update waits: its restart would interrupt these (ops.running)."""
    return (f"an operation is running on {', '.join(ops.running())}; HMC's restart would "
            "interrupt it. Update HMC when it has finished.")


@app.post("/_hmc/admin/hmc/update")
async def hmc_update(request: Request):
    """Ask the agent to move HMC to a newer tag. The answer is the last page this HMC renders
    for it: the agent restarts HMC, and the next one reads the outcome (selfupdate.py)."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        tag = f.get("tag", "")
        if tag not in selfupdate.newer([tag]):
            return _html(_system_page(con, user, error=i18n.t("ver.not_newer", tag=tag or i18n.t("ver.no_tag"),
                                                              now=selfupdate.current_tag())), 400)
        if ops.running():
            return _html(_system_page(con, user, error=i18n.t("ver.not_started", why=_running_ops())), 409)
        try:
            await asyncio.to_thread(agent.call, user["handle"], "hmc_update", tag=tag, by=user["handle"])
        except agent.Error as e:
            return _html(_system_page(con, user, error=i18n.t("ver.not_started", why=e)), 400)
        return _html(_system_page(con, user, flash=i18n.t("ver.started", tag=tag, now=selfupdate.current_tag())))
    finally:
        con.close()


async def _hmc_repository(con, who: str, repo) -> tuple[str, int]:
    """HMC's own image from another repository, at the version it runs: the agent's update, so an
    unhealthy one goes back on its own. Updates and the App Store follow it. ("", 202) or why not."""
    repo = repo.strip() if isinstance(repo, str) else ""
    if not REPO.match(repo):
        return "the image repository is host/path, no tag", 400
    if ops.running():
        return _running_ops(), 409
    tag = selfupdate.current_tag()
    try:
        await asyncio.to_thread(agent.call, who, "hmc_update", tag=tag, repo=repo, by=who)
    except agent.Error as e:
        return str(e), 502
    db.audit(con, who, "hmc-repository", repo, tag)
    return "", 202


@app.post("/_hmc/admin/hmc/repository")
async def hmc_repository_page(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        why, code = await _hmc_repository(con, user["handle"], f.get("repository"))
        if why:
            return _html(_system_page(con, user, error=i18n.t("ver.not_started", why=why)), 400 if code == 502 else code)
        now = selfupdate.current_tag()
        return _html(_system_page(con, user, flash=i18n.t("ver.started", tag=f"{f['repository'].strip()}:{now}", now=now)))
    finally:
        con.close()


@app.post("/_hmc/admin/hmc/limits")
async def hmc_limits_page(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        st, why = hmc_limits_apply(con, user["handle"], f.get("memory", "").strip(),
                                   f.get("cpu", "").strip())   # the agent only spawns
        if why is not None:
            return _html(_system_page(con, user, error=i18n.t("ver.lim_refused", why=why)), 400)
        return _html(_system_page(con, user, flash=i18n.t("ver.lim_started", to=st["to"], was=st["from"])))
    finally:
        con.close()


@app.post("/_hmc/admin/policy/passphrase")
async def policy_passphrase(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            await asyncio.to_thread(agent.call, user["handle"], "policy_passphrase",
                                    passphrase=f.get("passphrase", ""), new_passphrase=f.get("new_passphrase", ""))
        except agent.Error as e:
            return _html(_system_page(con, user, passphrase_error=i18n.t("pol.pp_not_changed", why=e)), 400)
        return _html(_system_page(con, user, flash=i18n.t("pol.pp_changed")))
    finally:
        con.close()


@app.post("/_hmc/admin/cloudflare")
async def cloudflare_save(request: Request):
    """Part E step 0: keep HMC's Cloudflare token only after it proves every permission."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        token, zone = f.get("token", "").strip(), f.get("zone", "").strip().lower().rstrip(".")
        if not token:
            token = cloudflare.token() or ""
        if not token or not zone:
            return _html(_system_page(con, user, error=i18n.t("cf.enter")), 400)
        result = await asyncio.to_thread(cloudflare.check, token, zone)
        if not result["ok"]:
            db.audit(con, user["handle"], "cloudflare-refused", zone, f"fp={central.fp(token)}")
            return _html(_system_page(con, user, cf_result=result,
                                    error=i18n.t("cf.refused_missing", what=", ".join(cloudflare.missing(result)))), 400)
        cloudflare.save(token, result)
        db.audit(con, user["handle"], "cloudflare-set", zone, f"fp={central.fp(token)}")
        return _html(_system_page(con, user, flash=i18n.t("cf.kept")))
    finally:
        con.close()


@app.post("/_hmc/admin/refs/{ref_id:path}/forget")
def central_ref_forget(ref_id: str, request: Request):
    """HMC#60: drop the sealed value of a secret ref, keep its fingerprint. Declared
    before the save route below, whose `:path` would otherwise swallow `/forget`."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if ref_id not in central.CATALOG or not central.is_secret_ref(ref_id):
            return _not_found()
        central.forget_secret(con, user["handle"], ref_id)
        return _html(pages.central_ref_detail(user, ref_id, central.get_ref(con, ref_id),
                                              central.holdings_for_ref(con, ref_id),
                                              flash="Stored value forgotten."))
    finally:
        con.close()


@app.post("/_hmc/admin/refs/{ref_id:path}")
async def central_refs_save(ref_id: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if ref_id not in pages.CATALOG_META:   # ai/* is saved through Models, as one form
            return _not_found()
        meta = pages.CATALOG_META[ref_id]
        fields = {}
        if meta["field"]:
            fname = meta["field"][0]
            fields[fname] = f.get(fname, "").strip()
            if not pages.choice_ok(ref_id, fields[fname]):
                return _html(_settings_page(con, user, error=i18n.t("ref.choose_listed", label=meta["label"])), 400)
        secret = f.get("secret", "").strip() or None
        central.upsert_ref(con, user["handle"], ref_id, fields, secret)
        return _html(_settings_page(con, user, flash=i18n.t("msg.saved")))
    finally:
        con.close()


@app.get("/_hmc/admin/refs/{ref_id:path}")
def central_ref_page(ref_id: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if ref_id not in central.CATALOG:
            return _not_found()
        row = central.get_ref(con, ref_id)
        holdings = central.holdings_for_ref(con, ref_id)
        return _html(pages.central_ref_detail(user, ref_id, row, holdings))
    finally:
        con.close()


@app.get("/_hmc/admin/apps/{app_}")
def central_app_page(app_: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        place = request.query_params.get("place", "")
        items = _app_items(row) if row else None
        if items is None and place == "app" and row and row["state"] != "adapter":
            items = []          # nothing declared: its name in HMC is still set here
        if items is None or place not in ("", "plugins", "app"):
            return _not_found()
        items = appstate.placed(items, place or None)
        cfg = _app_config(con, row, items)
        refs_by_setting = {s["ref"]: central.eligible_refs(con, s["ref"]) for s in items if s.get("ref")}
        held = {h["key"]: h for h in central.holdings_for_app(con, app_)}
        checked_by = {r["key"]: r for r in con.execute(
            "SELECT key, set_by, set_at FROM app_values WHERE app=? AND value_json='true'", (app_,))}
        return _html(pages.scope_ids(pages.central_app(user, row, {"settings": items}, cfg["values"], refs_by_setting,
                                       held, flash=_msg(request), embedded=request.query_params.get("fragment") == "1",
                                       place=place, checked_by=checked_by), app_ + "-config" + (f"-{place}" if place else "")))
    finally:
        con.close()


@app.post("/_hmc/admin/apps/{app_}")
async def central_app_save(app_: str, request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        row = registry.get(con, app_)
        place = request.query_params.get("place", "")
        items = _app_items(row) if row else None
        if items is None and place == "app" and row and row["state"] != "adapter":
            items = []          # nothing declared: its name in HMC is still set here
        if items is None or place not in ("", "plugins", "app"):
            return _not_found()
        # only the items this form drew: a key it did not show would read as "literal" and
        # release its household value (contract 2.1 place, central refs drawn nowhere)
        items = appstate.placed(items, place or None)
        # Only what the admin CHANGED is written, in ONE store: re-sending every value on the form
        # would turn every setting into a stored page value on any Save (source `page`), and one
        # write per key would throw away the contract's all-or-nothing.
        current = _app_config(con, row, items)["values"]
        literal, release, hold = {}, [], {}
        for s in items:
            if s["layer"] != "instance":
                continue
            key = s["key"]
            mode = f.get(f"mode:{key}", "literal")
            existing = central.holding(con, app_, key)
            if s["type"] in ("location", "costs") and mode == "literal":
                continue        # never typed: held from hm/location or ai/costs, or left alone
            if mode != "literal":
                if not existing or existing["ref"] != mode:
                    hold[key] = mode
                continue
            if existing:
                release.append(key)
            name = f"value:{key}"
            if name not in f and not (s["type"] == "bool" and f"checkbox:{key}" in f):
                continue
            val = f.get(name, "")
            if s["type"] == "secret":
                if val:
                    literal[key] = val
                continue
            value = _coerce_setting(val, s["type"])
            previous = (current.get(key) or {}).get("value")
            if name not in f and previous is None and not existing:
                continue  # An unset checkbox also looks unchecked.
            if existing or previous != value:
                literal[key] = value        # released from a holding: the typed value is now its own
        problem = appstate.store(con, user["handle"], app_, items, literal) if literal else None
        if problem:
            return RedirectResponse(f"/_hmc/admin/apps/{app_}?m=refused" + (f"&place={place}" if place else ""), status_code=303)
        for key in release:
            central.release_holding(con, user["handle"], app_, key)
        for key, rid in hold.items():
            central.create_holding(con, user["handle"], app_, key, rid)
        if place == "app" and "label" in f and " ".join(f["label"].split()) != (row["label"] or ""):
            registry.rename(con, user["handle"], app_, f["label"])
            catalogue.display_env(con, app_)
        return RedirectResponse(f"/_hmc/admin/apps/{app_}?m=saved" + (f"&place={place}" if place else ""), status_code=303)
    finally:
        con.close()


# --- the audit trail (HMC#76, docs/architecture.md) ----------------------------------
# Admins read it here; a machine reads it at /_hmc/api/audit with an `audit.read` token. Reading
# it is not itself audited: Grafana polling the API would bury what it is there to show.

AUDIT_PAGE = 100
AUDIT_EXPORT_MAX = 50000


def _audit_filters(request: Request) -> dict:
    return {k: request.query_params.get(k, "").strip() for k in auditlog.FILTERS
            if request.query_params.get(k, "").strip()}


def _audit_view(con, request: Request, user, status: int = 200, flash: str = "", error: str = "",
                ret_typed=None, ret_error: str = ""):
    f = _audit_filters(request)
    before = request.query_params.get("before", "")
    try:
        rows = auditlog.query(con, f, before=int(before) if before.isdigit() else None, limit=AUDIT_PAGE + 1)
    except ValueError as e:
        rows, error, status = [], str(e), 400
    older = rows[AUDIT_PAGE - 1]["id"] if len(rows) > AUDIT_PAGE else None
    retention = pages.operations_fold(_setting_rows(con, settings.AUDIT), ret_typed, ret_error,
                                      action="/_hmc/audit/settings", title=i18n.t("aud.retention"))
    return _html(pages.audit_page(user, rows[:AUDIT_PAGE], f, older, retention, flash=flash, error=error), status)


def _jsonl(rows, name: str, truncated: bool) -> Response:
    body = "".join(auditlog.line(r) + "\n" for r in rows)
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    if truncated:
        headers["X-HMC-Truncated"] = str(AUDIT_EXPORT_MAX)
    return Response(body, media_type="application/x-ndjson", headers=headers)


def _audit_export(con, f: dict):
    """Oldest first, at most AUDIT_EXPORT_MAX; a header says when there were more."""
    rows = auditlog.query(con, f, limit=AUDIT_EXPORT_MAX + 1, newest_first=False)
    return _jsonl(rows[:AUDIT_EXPORT_MAX], "hmc-audit.jsonl", len(rows) > AUDIT_EXPORT_MAX)


@app.get("/_hmc/audit")
def audit(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        return _audit_view(con, request, user, flash=_msg(request))
    finally:
        con.close()


# --- Files (HMC#33, docs/architecture.md) -------------------------------------------------------

def _files_view(con, user, root: str, path: str, status: int = 200, error: str = "", flash: str = ""):
    who = user["handle"]
    try:
        rts = filesmod.roots(who)
        # one root is no choice: its folder is the page (look_acceptance.py, "relay")
        root = root or (rts[0]["name"] if len(rts) == 1 and not error else "")
        lst = filesmod.listing(who, root, path) if root else None
    except filesmod.Refused as e:
        if root and not error:
            return _files_view(con, user, "", "", 400, str(e))
        rts, lst, error = [], None, error or str(e)
    return _html(pages.files_page(user, rts, lst, error=error, flash=flash), status)


@app.get("/_hmc/files")
def files_page(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        q = request.query_params
        return _files_view(con, user, q.get("root", ""), q.get("path", ""), flash=_msg(request))
    finally:
        con.close()


@app.get("/_hmc/files/download")
def files_download(request: Request):
    """An attachment, octet-stream, nosniff: an uploaded page is never rendered in HMC's origin."""
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        root, path = request.query_params.get("root", ""), request.query_params.get("path", "")
        try:
            size, body = filesmod.download(user["handle"], root, path)
        except filesmod.Refused as e:
            parent = path.rsplit("/", 1)[0] if "/" in path else ""
            return _files_view(con, user, root, parent, 400, str(e))
        name = path.rsplit("/", 1)[-1] or "download"
        return StreamingResponse(body, media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            "Content-Length": str(size), "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
    finally:
        con.close()


@app.post("/_hmc/files")
async def files_action(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if int(request.headers.get("content-length") or 0) > filesmod.UPLOAD_MAX + 65536:
            return _files_view(con, user, "", "", 413, i18n.t("fm.too_big", mb=filesmod.UPLOAD_MAX >> 20))
        form = await request.form()
        f = {k: (v if isinstance(v, str) else "") for k, v in form.items()}
        root, path = f.get("root", ""), f.get("path", "")
        try:
            if f.get("action") == "upload":
                ups = [u for u in form.getlist("file") if not isinstance(u, str) and u.filename]
                if not ups:
                    raise filesmod.Refused("choose a file to upload")
                for u in ups:
                    await asyncio.to_thread(filesmod.upload, user["handle"], root, path, u.filename,
                                            u.file, bool(f.get("overwrite")))
                code = "files-uploaded"
            else:
                code = await asyncio.to_thread(filesmod.act, user["handle"], f)
        except filesmod.Refused as e:
            return _files_view(con, user, root, path, 400, str(e))
        q = urlencode({"root": root, **({"path": path} if path else {}), "m": code})
        return RedirectResponse(f"/_hmc/files?{q}", 303)
    finally:
        con.close()


@app.get("/_hmc/audit.jsonl")
def audit_download(request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        try:
            return _audit_export(con, _audit_filters(request))
        except ValueError as e:
            return _audit_view(con, request, user, 400, error=str(e))
    finally:
        con.close()


@app.post("/_hmc/audit/settings")
async def audit_settings(request: Request):
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        typed = {k: f.get(k, "") for k in settings.AUDIT}
        clean, errors = {}, []
        for key in settings.AUDIT:
            try:
                clean[key] = settings.check(key, typed[key])
            except ValueError as e:
                errors.append(f"{settings.KEYS[key][3]}: {e}")
        if errors:
            return _audit_view(con, request, user, 400, ret_typed=typed, ret_error=" ".join(errors))
        for key in [k for k in settings.AUDIT if clean[k] != settings.get(k, con)]:
            settings.put(con, user["handle"], key, clean[key])
        return RedirectResponse("/_hmc/audit?m=saved", status_code=303)
    finally:
        con.close()


# --- MCP server for agents (docs/architecture.md, HMC#66; docs/operations.md) -------------------------------
# A scoped API token only: an agent works under its own audited name, never as a person.

@app.api_route("/_hmc/mcp", methods=["GET", "POST", "DELETE"])
async def api_mcp(request: Request):
    header = request.headers.get("authorization", "")
    tok = header[7:].strip() if header.startswith("Bearer ") else None
    con = _con()
    try:
        row, status, error = apitokens.check(con, tok, None, _address(request))
    finally:
        con.close()
    if status:
        reply = JSONResponse({"error": error}, status_code=status)
        if status == 401:
            reply.headers["WWW-Authenticate"] = 'Bearer realm="hmc"'
        return reply
    if request.method != "POST":
        # No server-initiated stream and no session to end (Streamable HTTP allows 405 for both).
        return JSONResponse({"error": "POST JSON-RPC to this endpoint"}, status_code=405,
                            headers={"Allow": "POST"})
    try:
        body = json.loads(await request.body() or b"null")
    except ValueError:
        return JSONResponse(mcp._error(None, -32700, "parse error"), status_code=400)
    scopes = set(row["scopes"].split())
    batch = isinstance(body, list)
    # The loopback blocks; run it off the event loop so HMC can answer its own call.
    port = (request.scope.get("server") or (None, 8000))[1] or 8000
    replies = [await run_in_threadpool(mcp.handle, m, scopes, tok, config.VERSION, port)
               for m in (body if batch else [body])]
    replies = [r for r in replies if r is not None]
    if not replies:
        return Response(status_code=202)
    return JSONResponse(replies if batch else replies[0])


@app.get("/_hmc/api/audit")
def api_audit(request: Request):
    """JSONL for `since until actor action target result` (docs/architecture.md), scope `audit.read`.
    A session is not accepted (the /ops/* rule): a read key for a dashboard is not a login."""
    con = _con()
    try:
        _row, early = _ops_api(request, con, "audit.read")
        if early:
            return early
        try:
            return _audit_export(con, _audit_filters(request))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        con.close()


# --- System, Files, Audit as JSON (contract 1.12 Part C, hmkit 5.32; HMC#269) ---------------
# Same domain calls as the System, Files and Audit pages. Host policy, the recovery code,
# Cloudflare, off-site and house setup stay web pages (`pages`): rare, long, secrets typed once.

def _token_json(r) -> dict:
    stamp = lambda v: routing.iso(v) if v else None
    return {"id": r["id"], "name": r["name"], "scopes": r["scopes"].replace(",", " ").split(),
            "created_by": r["created_by"], "created": stamp(r["created_at"]), "last_used": stamp(r["last_used_at"]),
            "revoked": stamp(r["revoked_at"])}


def _system_json(con, user) -> dict:
    try:
        hs = agent.read(user["handle"], "hmc_status")
        attention.note_hmc_status(hs)
        version = {"running": config.VERSION, "newer": selfupdate.newer(hs["tags"]), "error": None}
    except agent.Error as e:
        version = {"running": config.VERSION, "newer": [], "error": str(e)}
    at = onboard.recovery_at(con)
    return {"version": version, "backup": services.system_report(con), "monitoring": services.self_report(con),
            "offsite": offsite.report(con), "house": house.report(con), "attention": attention.light(user["handle"]),
            "api_tokens": [_token_json(r) for r in apitokens.listing(con)], "scopes": list(apitokens.SCOPES),
            "recovery": {"set": bool(at), "at": routing.iso(at) if at else None},
            "pages": {"policy": "/_hmc/system/policy", "recovery": "/_hmc/system/recovery",
                      "cloudflare": "/_hmc/system/cloudflare", "offsite": "/_hmc/system/offsite",
                      "house": "/_hmc/system/monitoring"}}


@app.get("/_hmc/api/system")
def api_system(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or _system_json(con, user)
    finally:
        con.close()


@app.post("/_hmc/api/system/update")
async def api_system_update(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        tag = str(body.get("tag") or "")
        if tag not in selfupdate.newer([tag]):
            return JSONResponse({"error": f"{tag or 'no tag'} is not newer than {selfupdate.current_tag()}"},
                                status_code=400)
        if ops.running():
            return JSONResponse({"error": f"HMC update not started: {_running_ops()}"}, status_code=409)
        try:
            await asyncio.to_thread(agent.call, user["handle"], "hmc_update", tag=tag, by=user["handle"])
        except agent.Error as e:
            return JSONResponse({"error": f"HMC update not started: {e}"}, status_code=502)
        return JSONResponse({"tag": tag, "from": selfupdate.current_tag()}, status_code=202)
    finally:
        con.close()


@app.post("/_hmc/api/system/repository")
async def api_system_repository(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        why, code = await _hmc_repository(con, user["handle"], body.get("repository"))
        if why:
            return JSONResponse({"error": f"HMC update not started: {why}"}, status_code=code)
        return JSONResponse({"tag": selfupdate.current_tag(), "repository": body["repository"].strip()},
                            status_code=202)
    finally:
        con.close()


@app.post("/_hmc/api/system/backup")
async def api_system_backup(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        do = SYSTEM_BACKUP.get(str(body.get("action") or ""))
        if not do or not isinstance(body.get("ref"), str) or not body["ref"]:
            return JSONResponse({"error": "Unknown backup action."}, status_code=400)
        try:
            line = do(con, body["ref"], user["handle"])
        except services.Step as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return {"line": line, "backup": services.system_report(con)}
    finally:
        con.close()


def _scopes_arg(body):
    scopes = body.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        return None
    return scopes


@app.post("/_hmc/api/api-tokens")
async def api_tokens_create(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        scopes = _scopes_arg(body)
        if scopes is None:
            return JSONResponse({"error": "scopes: a list"}, status_code=400)
        try:
            token = apitokens.create(con, user["handle"], str(body.get("name") or ""), scopes)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        row = con.execute("SELECT * FROM api_tokens WHERE name=?", (str(body["name"]).strip(),)).fetchone()
        # The text is in this reply only: HMC keeps its hash.
        return JSONResponse({**_token_json(row), "token": token}, status_code=201)
    finally:
        con.close()


@app.put("/_hmc/api/api-tokens/{token_id}/scopes")
async def api_tokens_scopes(token_id: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not token_id.isdigit():      # a str path param: an int one answered 422 before auth
            return _not_found()
        token_id = int(token_id)
        scopes = _scopes_arg(body)
        if scopes is None:
            return JSONResponse({"error": "scopes: a list"}, status_code=400)
        try:
            if not apitokens.edit_scopes(con, user["handle"], token_id, scopes):
                return _not_found()
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return _token_json(con.execute("SELECT * FROM api_tokens WHERE id=?", (token_id,)).fetchone())
    finally:
        con.close()


@app.delete("/_hmc/api/api-tokens/{token_id}")
def api_tokens_revoke(token_id: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not token_id.isdigit() or not apitokens.revoke(con, user["handle"], int(token_id)):
            return _not_found()
        return _token_json(con.execute("SELECT * FROM api_tokens WHERE id=?", (int(token_id),)).fetchone())
    finally:
        con.close()


def _files_refused(e) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/_hmc/api/files")
def api_files_roots(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            return {"roots": filesmod.roots(user["handle"])}
        except filesmod.Refused as e:
            return _files_refused(e)
    finally:
        con.close()


def _listing_json(lst: dict) -> dict:
    return {k: lst.get(k) for k in ("root", "path", "entries", "truncated", "readonly")}


@app.get("/_hmc/api/files/{root}")
def api_files_list(root: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            return _listing_json(filesmod.listing(user["handle"], root, request.query_params.get("path", "")))
        except filesmod.Refused as e:
            return _files_refused(e)
    finally:
        con.close()


@app.get("/_hmc/api/files/{root}/download")
def api_files_download(root: str, request: Request):
    """An attachment, octet-stream, nosniff, as the page's download: never rendered in HMC's origin."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        path = request.query_params.get("path", "")
        try:
            size, body = filesmod.download(user["handle"], root, path)
        except filesmod.Refused as e:
            return _files_refused(e)
        name = path.rsplit("/", 1)[-1] or "download"
        return StreamingResponse(body, media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            "Content-Length": str(size), "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
    finally:
        con.close()


@app.post("/_hmc/api/files/{root}/upload")
async def api_files_upload(root: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if int(request.headers.get("content-length") or 0) > filesmod.UPLOAD_MAX + 65536:
            return JSONResponse({"error": f"At most {filesmod.UPLOAD_MAX >> 20} MB at once."}, status_code=413)
        form = await request.form()
        path = form.get("path") if isinstance(form.get("path"), str) else ""
        ups = [u for u in form.getlist("file") if not isinstance(u, str) and u.filename]
        try:
            if not ups:
                raise filesmod.Refused("choose a file to upload")
            for u in ups:
                await asyncio.to_thread(filesmod.upload, user["handle"], root, path, u.filename, u.file,
                                        form.get("overwrite") == "1")
            return _listing_json(filesmod.listing(user["handle"], root, path))
        except filesmod.Refused as e:
            return _files_refused(e)
    finally:
        con.close()


@app.post("/_hmc/api/files/{root}/act")
async def api_files_act(root: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        f = {k: str(v) for k, v in body.items() if isinstance(v, (str, int)) and not isinstance(v, bool)}
        f["root"] = root
        if f.get("action") not in ("mkdir", "rename", "delete", "chmod", "chown"):
            return JSONResponse({"error": "unknown action"}, status_code=400)
        try:
            await asyncio.to_thread(filesmod.act, user["handle"], f)
            return _listing_json(filesmod.listing(user["handle"], root, f.get("path", "")))
        except filesmod.Refused as e:
            return _files_refused(e)
    finally:
        con.close()


@app.get("/_hmc/api/audit/events")
def api_audit_events(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        q = request.query_params
        try:
            limit = int(q.get("limit") or 100)
            before = int(q["before"]) if q.get("before") else None
        except ValueError:
            return JSONResponse({"error": "before and limit are integers"}, status_code=400)
        if not 1 <= limit <= 500:
            return JSONResponse({"error": "limit: 1 to 500"}, status_code=400)
        try:
            rows = auditlog.query(con, _audit_filters(request), before=before, limit=limit + 1)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        page = rows[:limit]
        return {"events": [auditlog.event(r) for r in page], "next": page[-1]["id"] if len(rows) > limit else None}
    finally:
        con.close()


# --- Operations (S6 Part B, docs/architecture.md B2) --------------------------------
# Every host change goes through the agent (app/agent.py); app/ops.py is the
# state machine. A long operation runs in a thread and the page shows its row.

# An app's page asks several services, each for its own part: side by side, not one after another
# (HMC#735). A part that outlasts PATIENCE is drawn as a slot and filled in once the page is there.
_AHEAD = concurrent.futures.ThreadPoolExecutor(8, thread_name_prefix="page")
PATIENCE = 0.2


def _ahead(fn, *args):
    """`fn` started on its own thread, with this request's language and its other context."""
    return _AHEAD.submit(copy_context().run, fn, *args)


def _agent_ahead(who: str, app_: str) -> None:
    """The agent reads the app's page makes, started together: `agent.read` gives a second caller
    the answer of the call in flight."""
    def warm(verb):
        try:
            agent.read(who, verb, app_)
        except agent.Error:
            pass                 # the page asks again and says why
    for verb in ("status", "secret.status"):
        _ahead(warm, verb)


def _ops_folds(con, user, app_: str, open_: bool = False, facts=(), own: str = "") -> dict:
    """The app page's operation folds by name: status, redeploy, deployment, public, logs
    (each "" when it does not apply). open_ is "the operator just acted": the Status fold
    opens on the result and the agent is asked fresh; otherwise its cached read
    (agent.py) keeps the page fast."""
    who = user["handle"]
    get = agent.call if open_ else agent.read
    if not open_ and not ops.busy(app_) and ops.settings(con, app_)["manifest"]:
        _agent_ahead(who, app_)
    if ops.busy(app_):
        # The app's own operation holds its lock in the agent; another app's does not
        # (agent threads, 2026-10-19), so only this app's page waits for it.
        # Secrets keep their place while a secret change restarts the app: without it the
        # fold the operator just used vanished until the operation ended (2026-11-08).
        return pages.ops_fold(app_, None, "", ops.history(con, app_), [], "", ops.settings(con, app_),
                              True, open_, facts=facts, own=own) | {"secrets": pages.secrets_busy_fold()}
    try:
        st = get(who, "status", app_)
    except agent.Error as e:
        return pages.ops_fold(app_, None, str(e), ops.history(con, app_), [], "", ops.settings(con, app_),
                              ops.busy(app_), open_, facts=facts, own=own)
    tags, tags_err = [], ""
    if st.get("owner") == "hmc":
        try:
            tags = ops.known_tags(con, app_, who, st.get("rootful"))
        except agent.Error as e:
            tags_err = str(e)
    lines = None
    if st.get("owner") != "absent" and open_:
        # Right after an operation the lines are part of the answer; otherwise the fold
        # loads them when opened (pages.logs_fold_lazy).
        try:
            lines = appcontrol.masked(get(who, "logs", app_, lines=pages.LOG_LINES)["lines"][-pages.LOG_LINES:])
        except agent.Error:
            lines = None
    pub = ""
    if st.get("owner") == "hmc":
        row = edge.get(con, app_)
        pub = pages.edge_part(app_, row, edge.tunnel_status(app_) if row else "",
                              cloudflare.state(), ops.busy(app_))
    mv = None
    if st.get("owner") == "hmc" and st.get("rootful") is True and not st.get("moved"):
        try:
            mv = get(who, "move", app_, dry_run=True)
        except agent.Error:
            mv = None       # no section rather than a button that cannot be judged
    dep = ""
    cfg = ops.settings(con, app_)
    if st.get("owner") == "hmc" and cfg["manifest"]:
        dep = pages.deployment_fold(app_, cfg, _manifest_yaml(cfg["manifest"]), ops.busy(app_),
                                    release=_release_row(con, app_))
    hmc_run = st.get("owner") == "hmc"
    parts = pages.ops_fold(app_, st, "", ops.history(con, app_), tags, tags_err, cfg, ops.busy(app_), open_, mv,
                           facts, lines=lines if hmc_run else None, limits=LIMITS_DRAFT.get(),
                           others=_other_instances(con, app_), own=own)
    found = catalogue.entry_of(app_)
    kf = ""
    if found and (found[1].get("admin") or found[1].get("key")):
        kf = pages.keys_fold(app_, found[1], keys.state(con, app_), ops.busy(app_))
    sf = ""
    if setup.entry(app_) and st.get("owner") == "hmc":
        # S7a D5a: the script runs in a one-off container, so this asks even when the app
        # is down, which is when a fresh tvblock needs it (no TV paired, so no start). Seconds, so
        # the fold asks when it opens.
        path = f"/_hmc/ops/{app_}/setup"
        sf = pages.lazy_fold(i18n.t("setup.title"), path + "?fragment=1", path, open_=open_ or st.get("unit") != "active")
    sec = ""
    if st.get("owner") == "hmc" and cfg["manifest"]:
        try:
            ss = get(who, "secret.status", app_)
        except agent.Error as e:
            ss = {"error": str(e)}
        sec = pages.secrets_fold(app_, "hmc", ss, ops.busy(app_), settings.get("secrets.reveal", con) == "on",
                                 catalogue.declared_secrets(app_, cfg["manifest"].get("image")))
    elif st.get("owner") == "hand":
        sec = pages.secrets_fold(app_, "hand", None, False, False)
    return parts | {"deployment": dep, "public": pub, "logs": "" if hmc_run else (pages.logs_fold(lines) if lines is not None
                                                   else pages.logs_fold_lazy(app_) if st.get("owner") != "absent"
                                                   else ""), "keys": kf,
                    "setup": sf, "secrets": sec}


def _manifest_yaml(m: dict) -> str:
    """The part of HMC's manifest the YAML view edits (overrides.strip): house keys left out."""
    return yaml.safe_dump(overrides.strip(m), sort_keys=True, default_flow_style=False,
                          allow_unicode=True, width=1000)


def _ops_user(request, app_: str):
    """(con, user, early). An app name that could never be one is a 404."""
    if not registry.APP_NAME.match(app_):
        return None, None, _not_found()
    con = _con()
    user, early = _page_user(request, con, admin=True)
    if early:
        con.close()
    return con, user, early


def _ops_done(app_: str, m: str = "started", back: str = "") -> RedirectResponse:
    """Where an operation's form lands: its page of the app, or Attention when it was started there."""
    if back == "attention":
        return RedirectResponse(f"/_hmc/attention?m=update-started&app={quote(app_, safe='')}", status_code=303)
    part = apppage.posted(pages.PATH.get())
    if m == "started" and part != "secrets":     # what runs, and its last lines, are on the status
        part = "status"
    return RedirectResponse(f"/_hmc/ops/{app_}/{part}?m={m}", status_code=303)


def _ops_error(con, user, app_: str, error: str) -> HTMLResponse:
    row = registry.get(con, app_)
    if row and row["state"] != "adapter":     # an adapter's page is this one (D1)
        return _registry_detail(con, user, row, error=error)
    return _run_page(con, user, app_, error=error, status=400)


@app.get("/_hmc/ops/{app_}/logs")
def ops_logs(app_: str, request: Request):
    """The Logs fold's lines, fetched when it opens; `fragment=1` is the fold body alone."""
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            text = "\n".join(appcontrol.masked(agent.read(user["handle"], "logs", app_,
                                                         lines=pages.LOG_LINES)["lines"][-pages.LOG_LINES:]))
        except agent.Error as e:
            text = i18n.t("ops.no_logs", error=str(e))
        body = pages.copy_block(text or i18n.t("ops.no_output"))
        if request.query_params.get("fragment"):
            return _html(body)
        return _html(pages.layout(i18n.t("ops.logs_title", app=app_), body, user, back=f"/_hmc/registry/{app_}"))
    finally:
        con.close()


# A refused limits change renders the page again with what was typed (HMC#391): the Status
# fold's Limits item reads this while the page is drawn.
LIMITS_DRAFT: ContextVar = ContextVar("limits_draft", default=None)


@app.get("/_hmc/ops/{app_}/metrics")
async def ops_metrics(app_: str, request: Request):
    """The Status fold's Last 2 hours, fetched when it opens: Prometheus through Grafana,
    bounded (appcontrol.DEADLINE), in a thread so the loop never waits on it."""
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    con.close()

    def read():
        c = _con()
        try:
            return appcontrol.series(c, app_)
        finally:
            c.close()
    body = pages.metrics_body(app_, await asyncio.to_thread(read))
    if request.query_params.get("fragment"):
        return _html(body)
    return _html(pages.layout(i18n.t("ops.metrics_title", app=app_), body, user, back=f"/_hmc/ops/{app_}/status"))


def _control(request: Request, app_: str, verb: str, f: dict):
    """Start, Stop, Restart from the Status fold. Stop and Restart need their word typed; HMC
    is never controlled here (System > Host has Restart HMC)."""
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        if app_ == "hmc":
            return _ops_error(con, user, app_, "HMC restarts from System, Host, Restart HMC.")
        if not ops.settings(con, app_)["manifest"]:
            return _ops_error(con, user, app_, "HMC does not run this app.")
        if verb in pages.CONTROL_WORDS and f.get("confirm", "").strip() != verb:
            return _ops_error(con, user, app_, i18n.t(f"ops.type_error_{verb}", word=verb))
        fn = ops.stop if verb == "stop" else ops.restart
        try:
            op = ops.begin(app_, verb, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        ops.run_in_thread(app_, fn, app_, user["handle"], op=op)
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/start")
async def ops_start(app_: str, request: Request):
    """The agent's `restart` starts a stopped unit (v_stop: Restart starts it again); the row
    says start, so the record reads what the operator did."""
    return _control(request, app_, "start", await _form(request))


@app.post("/_hmc/ops/{app_}/stop")
async def ops_stop(app_: str, request: Request):
    return _control(request, app_, "stop", await _form(request))


@app.post("/_hmc/ops/{app_}/restart")
async def ops_restart(app_: str, request: Request):
    return _control(request, app_, "restart", await _form(request))


def _memory_saved(con, who: str, app_: str, memory: str) -> None:
    """The operator's memory for the app (sizing.set_memory), audited; empty is the solution size's.
    The caller has checked the value (appcontrol.limits_error)."""
    now = sizing.set_memory(con, app_, memory, who)
    db.audit(con, who, "ops.memory", app_, f"memory {now}" if now else "memory from the solution size")


def limits_apply(con, app_: str, who: str, memory: str, cpu: str):
    """(op, None) or (None, the refusal): the typed limits checked as the agent would, saved
    through save_manifest (the agent's plan validates the whole manifest first, nothing stored
    on a refusal), then the running tag redeployed with them as an update with its row. One
    path for the web form and the menu's PUT."""
    if app_ == "hmc":
        return None, "HMC's own limits are hm's, not changed here."
    cfg = ops.settings(con, app_)
    m = cfg["manifest"]
    if not m:
        return None, "HMC does not run this app."
    why = appcontrol.limits_error(memory, cpu)
    if why:
        return None, why
    # Memory is the operator's when typed, else the solution size's (HMC#258, app/sizing-grades.txt),
    # kept in memory_override; the update sends it. Empty or the size's own value clears it.
    if not sizing.override(app_, con):
        try:
            sizing.row(app_, con)
        except sizing.Unsized as e:
            if not memory:
                return None, str(e)
    wanted = overrides.strip(m)
    # The stored memory is left as it was: the apply sends the grade's whatever it says.
    lim = {k: v for k, v in (("memory", (m.get("limits") or {}).get("memory")), ("cpu", cpu)) if v}
    if lim:
        wanted["limits"] = lim
    else:
        wanted.pop("limits", None)
    tag = m["image"][len(ops.repo_of(m["image"])) + 1:]
    if not ops.TAG.match(tag or ""):
        return None, "The running image has no tag to redeploy."
    if ops.busy(app_):
        return None, f"{app_}: another operation is running"
    try:
        after = ops.save_manifest(con, app_, wanted, who)
    except ops.SettingsError as e:
        return None, str(e)
    changed = [overrides.label(p) for p, _ in overrides.leaves(overrides.diff(m, after))]
    db.audit(con, who, "ops.limits", app_, ("changed " + ", ".join(changed))[:300] if changed else "no change")
    if memory != sizing.shown(app_, None, con).get("memory", ""):
        _memory_saved(con, who, app_, memory)
    try:
        op = ops.begin(app_, "limits", who)
    except ops.Busy as e:
        return None, str(e)
    ops.run_in_thread(app_, ops.update, app_, tag, who, _issue, op=op)
    return op, None


@app.post("/_hmc/ops/{app_}/limits")
async def ops_limits(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        typed = {k: f.get(k, "").strip() for k in ("memory", "cpu")}
        op, why = limits_apply(con, app_, user["handle"], typed["memory"], typed["cpu"])
        if why is None:
            return _ops_done(app_)
        token = LIMITS_DRAFT.set((typed, why))
        try:
            row = registry.get(con, app_)
            if row and row["state"] != "adapter":
                return _registry_detail(con, user, row, status=400)
            return _run_page(con, user, app_, status=400)
        finally:
            LIMITS_DRAFT.reset(token)
    finally:
        con.close()


def _other_instances(con, app_: str) -> tuple:
    """The other installed instances of app_'s product, for the update fold's "every instance"."""
    row = registry.get(con, app_)
    product = catalogue.product_of(row) if row else app_
    return tuple(a for a in catalogue.instances(con, product) if a != app_)


def _every(con, app_: str, tag: str, how: str, who: str, unsaved: bool) -> None:
    """Update every instance of app_'s product, app_ first as the canary (HMC#670, ops.every).
    Raises ops.Busy when app_ itself is busy; a later busy one stops the chain there."""
    row = registry.get(con, app_)
    product = catalogue.product_of(row) if row else app_
    apps = [app_] + [a for a in catalogue.instances(con, product) if a != app_]
    op = ops.begin(app_, how, who)
    db.audit(con, who, "ops.every", app_, f"tag={tag} apps={','.join(apps)}"[:300], op=str(op))
    threading.Thread(target=ops.every, args=(apps, tag, how, who, _issue, signer().jwks()),
                     kwargs={"unsaved": unsaved, "first_op": op},
                     name=f"ops-every-{product}", daemon=True).start()


@app.post("/_hmc/ops/{app_}/update")
async def ops_update(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        tag = f.get("tag", "")
        if not ops.TAG.match(tag):
            return _ops_error(con, user, app_, "Pick a tag.")
        try:
            if f.get("every") == "1":
                _every(con, app_, tag, "update", user["handle"], f.get("unsaved") == "1")
            else:
                ops.run_in_thread(app_, _unsaved(ops.update, f.get("unsaved") == "1"),
                                  app_, tag, user["handle"], _issue)
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_, back=f.get("back", ""))
    finally:
        con.close()


@app.get("/_hmc/ops/{app_}")
def ops_page(app_: str, request: Request):
    return _part_page(app_, "", request, False)


@app.get("/_hmc/ops/{app_}/setup")
def ops_setup_form(app_: str, request: Request):
    """The set-up fold's form, asked when it opens; `fragment=1` is the fold's body alone."""
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        if not setup.entry(app_):
            return _not_found()
        try:
            fold = pages.setup_fold(app_, setup.read(user["handle"], app_))
        except setup.Failed as e:
            fold = pages.setup_fold(app_, None, str(e))
        body = menuweb.body(fold)
        if request.query_params.get("fragment"):
            return _html(body)
        return _html(pages.layout(i18n.t("setup.title"), body, user, back=f"/_hmc/registry/{app_}"))
    finally:
        con.close()


# After every address of its own under /_hmc/ops/<app>/
@app.get("/_hmc/ops/{app_}/{part}")
def ops_part(app_: str, part: str, request: Request):
    return _part_page(app_, part, request, False)


@app.post("/_hmc/ops/{app_}/setup")
async def ops_setup(app_: str, request: Request):
    """S7a D5a: one change through the catalogue entry's settings script: Save, or a field's
    own op (pair a TV, remove one). A save asks the form again first, so what is sent is
    every field the script declares and nothing the request made up."""
    form = await request.form()
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        op, who = form.get("op") or "", user["handle"]
        if not isinstance(op, str) or not setup.OP.match(op):
            return _ops_error(con, user, app_, "Unknown setting.")
        try:
            if op == "save":
                req = {"op": "save", "values": setup.values(setup.read(who, app_), form)}
            else:
                req = {"op": op, **{k: form.get(k) for k in ("value", "id")
                                    if isinstance(form.get(k), str)}}
            msg = setup.change(who, app_, req)
        except setup.Failed as e:
            return _ops_error(con, user, app_, str(e))
        db.audit(con, who, "app.setup", app_, op)
        row = registry.get(con, app_)
        if row and row["state"] != "adapter":
            return _registry_detail(con, user, row, flash=msg)
        return _run_page(con, user, app_, flash=msg)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/key")
def ops_key(app_: str, request: Request):
    """S7a D2: the catalogue entry's key step again, with the admin secret HMC holds."""
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        found = catalogue.entry_of(app_)
        if not found or not found[1].get("key"):
            return _ops_error(con, user, app_, "This app has no key step.")
        a = found[1]
        try:
            ops.run_in_thread(app_, keys.run_step, app_, a["key"], a["admin"]["user"], user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


def _secret_names(con, app_: str) -> list:
    return list((ops.settings(con, app_)["manifest"] or {}).get("secrets") or [])


@app.post("/_hmc/ops/{app_}/secret")
async def ops_secret_set(app_: str, request: Request):
    """HMC#72: replace one secret value. Same names only; the agent refuses anything else too."""
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        name, value = f.get("name", ""), f.get("value", "")
        action = f.get("action", "set")
        if action not in ("set", "create", "delete"):
            return _ops_error(con, user, app_, "Invalid secret action.")
        if action == "create" and (not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", name) or name in _secret_names(con, app_)):
            return _ops_error(con, user, app_, "Purpose must be a new uppercase environment variable.")
        if app_ == "hmc" or (action != "create" and name not in _secret_names(con, app_)):
            return _ops_error(con, user, app_, "Not one of this app's secrets.")
        if action == "create" and not value:
            value = secrets.token_urlsafe(32)  # empty create generates; set must be typed
        if action != "delete" and (not value or len(value) > 65536 or "\x00" in value):
            return _ops_error(con, user, app_, "Type the new value.")
        try:
            ops.run_in_thread(app_, ops.secret_set, app_, name, value, user["handle"], None, action)
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/secret/reveal")
async def ops_secret_reveal(app_: str, request: Request):
    """HMC#72 break the glass: off unless the install turned it on; the admin re-enters their
    passphrase and gives a reason; the value is shown once, never cached, and the page goes
    back to the app after 60 s. Audited with the reason and sent to the Alarm chat at once."""
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        if settings.get("secrets.reveal", con) != "on" or app_ == "hmc":
            return _not_found()
        name, reason = f.get("name", ""), " ".join(f.get("reason", "").split())
        if name not in _secret_names(con, app_):
            return _ops_error(con, user, app_, "Not one of this app's secrets.")
        if not 8 <= len(reason) <= 200:
            return _ops_error(con, user, app_, "Give a reason (8 to 200 characters).")
        addr = _address(request)
        if accounts.throttled(con, user["handle"], addr) or \
                not accounts.authenticate(con, user["handle"], f.get("passphrase", ""), addr):
            db.audit(con, user["handle"], "secret.reveal", app_, f"{name}: passphrase refused",
                     result="denied", fields={"name": name, "reason": reason})
            return _ops_error(con, user, app_, "Passphrase not accepted.")
        try:
            out = agent.call(user["handle"], "secret.reveal", app_, name=name)
        except agent.Error as e:
            return _ops_error(con, user, app_, str(e))
        db.audit(con, user["handle"], "secret.reveal", app_, f"{name}: {reason}", fields={"name": name, "reason": reason})
        ops.alarm(f"HMC: {user['handle']} revealed {app_} {name}. Reason: {reason}. Rotate it afterwards.")
        r = _html(pages.secret_revealed(user, app_, name, out["value"]))
        r.headers["Cache-Control"] = "no-store"
        r.headers["Refresh"] = f"60; url=/_hmc/ops/{app_}/status"
        return r
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/rollback")
def ops_rollback(app_: str, request: Request):
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            ops.run_in_thread(app_, ops.rollback, app_, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/check")
def ops_check(app_: str, request: Request):
    """Check again: running, health, contract and image, on what is there (ops.check)."""
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            ops.run_in_thread(app_, ops.check, app_, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_, "check-started")
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/move")
def ops_move(app_: str, request: Request):
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            ops.run_in_thread(app_, ops.move, app_, user["handle"], _issue)
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/unmove")
def ops_unmove(app_: str, request: Request):
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            ops.run_in_thread(app_, ops.unmove, app_, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/finalize")
def ops_finalize(app_: str, request: Request):
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            ops.run_in_thread(app_, ops.finalize, app_, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


async def _api_thread(request: Request, app_: str, scope: str, fn, shape=None):
    """HMC#554: an app's edge and deploy buttons, as the page runs them: claim the app, run `fn`
    in a thread, 202 at once; the result lands in the Operations history. 409 while busy.
    `shape(body)` turns the JSON body into fn's arguments, (args, None) or (None, error), and
    runs only after auth: a stranger learns nothing from a 400."""
    con = _con()
    try:
        row, early = _ops_api(request, con, scope)
        if early:
            return early
        if not registry.APP_NAME.match(app_):
            return _not_found()
        args = ()
        if shape:
            body, early = await _json_body(request)
            if early:
                return early
            args, error = shape(body)
            if error:
                return _bad(error)
        try:
            ops.run_in_thread(app_, fn, app_, *args, row["actor"])
        except ops.Busy as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        return JSONResponse({"started": fn.__name__}, status_code=202)
    finally:
        con.close()


def _publish_args(body):
    host = str(body.get("host", "")).strip().lower()
    return ((host,), None) if edge.HOST.match(host) else (None, "host: a hostname")


def _deploy_args(body):
    manifest, secrets = body.get("manifest"), body.get("secrets") or {}
    if not isinstance(manifest, dict):
        return None, "manifest: a JSON object"
    if not isinstance(secrets, dict) or not all(isinstance(v, str) for v in secrets.values()):
        return None, "secrets: {NAME: value} strings"
    return (manifest, {str(k).strip(): v for k, v in secrets.items()}), None


@app.post("/_hmc/api/ops/apps/{app_}/publish")
async def api_ops_publish(app_: str, request: Request):
    """{host}: publish the app on the edge under that hostname (edge.publish)."""
    return await _api_thread(request, app_, "apps.update", edge.publish, _publish_args)


@app.post("/_hmc/api/ops/apps/{app_}/retire")
async def api_ops_retire(app_: str, request: Request):
    """Take the app off the edge (edge.retire)."""
    return await _api_thread(request, app_, "apps.update", edge.retire)


@app.post("/_hmc/api/ops/apps/{app_}/deploy")
async def api_ops_deploy(app_: str, request: Request):
    """{manifest: {...}, secrets?: {NAME: value}}: deploy from a pasted manifest. The secret
    values go into the agent call only, never stored, as from the page."""
    return await _api_thread(request, app_, "apps.install", ops.deploy, _deploy_args)


@app.post("/_hmc/ops/{app_}/publish")
async def ops_publish(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        host = f.get("host", "").strip().lower()
        if not edge.HOST.match(host):
            return _ops_error(con, user, app_, "Enter a hostname.")
        try:
            ops.run_in_thread(app_, edge.publish, app_, host, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/retire")
def ops_retire(app_: str, request: Request):
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            ops.run_in_thread(app_, edge.retire, app_, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/deploy")
async def ops_deploy(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        try:
            manifest = json.loads(f.get("manifest", ""))
        except ValueError:
            return _ops_error(con, user, app_, "The manifest is not JSON.")
        if not isinstance(manifest, dict):
            return _ops_error(con, user, app_, "The manifest is a JSON object.")
        # Values exist for this request only: into the agent call, never stored.
        secrets = {}
        for line in f.get("secrets", "").splitlines():
            if line.strip():
                name, sep, value = line.partition("=")
                if not sep:
                    return _ops_error(con, user, app_, "Secret values are NAME=value lines.")
                secrets[name.strip()] = value
        try:
            ops.run_in_thread(app_, ops.deploy, app_, manifest, secrets, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/settings")
async def ops_settings(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        hp = f.get("health_path", "")
        try:
            dl = int(f.get("deadline_s", ""))
        except ValueError:
            dl = 0
        if not (hp == "" or hp.startswith("/") and len(hp) <= 200 and hp.isprintable() and " " not in hp) or not 10 <= dl <= 1800:
            return _ops_error(con, user, app_, "Health path is empty or starts with /; the deadline is 10 to 1800 seconds.")
        ops.save_settings(con, app_, health_path=hp, deadline_s=dl)
        db.audit(con, user["handle"], "ops.settings", app_, f"health_path={hp} deadline_s={dl}")
        return _ops_done(app_, "opsaved")
    finally:
        con.close()


# --- Deployment settings and the two new redeploys (docs/architecture.md Parts B, C) ------------------

REPO = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]([a-z0-9._-]*[a-z0-9])?)+$")
QUANTITY = re.compile(r"^[0-9]+(\.[0-9]+)?(m|Ki|Mi|Gi|Ti)?$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _deploy_saved(con, user, app_: str, wanted: dict, image: str | None, what: str):
    try:
        before = ops.settings(con, app_)["manifest"]
        after = ops.save_manifest(con, app_, wanted, user["handle"], image=image)
    except ops.SettingsError as e:
        return _ops_error(con, user, app_, str(e))
    changed = [overrides.label(p) for p, _ in overrides.leaves(overrides.diff(before or {}, after))]
    db.audit(con, user["handle"], what, app_, ("changed " + ", ".join(changed))[:300] if changed else "no change")
    return _ops_done(app_, "depsaved")


@app.post("/_hmc/ops/{app_}/manifest")
async def ops_manifest_form(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        m = ops.settings(con, app_)["manifest"]
        if not m:
            return _not_found()
        try:
            wanted, image = _deployment_wanted(app_, con, m, f.get("repo", ""), f.get("memory", ""), f.get("cpu", ""),
                                               f.get("env", ""))
        except ValueError as e:
            return _ops_error(con, user, app_, str(e))
        if f.get("memory", "").strip() != sizing.shown(app_, None, con).get("memory", ""):
            _memory_saved(con, user["handle"], app_, f.get("memory", ""))
        return _deploy_saved(con, user, app_, wanted, image, "ops.deployment")
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/manifest/yaml")
async def ops_manifest_yaml(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        if not ops.settings(con, app_)["manifest"]:
            return _not_found()
        try:
            wanted = yaml.safe_load(f.get("yaml", ""))
        except yaml.YAMLError as e:
            return _ops_error(con, user, app_, f"Not YAML: {str(e).splitlines()[0][:200]}")
        return _deploy_saved(con, user, app_, wanted, None, "ops.deployment-yaml")
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/manifest/reset")
async def ops_manifest_reset(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        s = ops.settings(con, app_)
        key = f.get("key", "")
        path = None
        if key:
            paths = {overrides.label(p): p for p, _ in overrides.leaves(s["overrides"] or {})}
            if key not in paths:
                return _ops_error(con, user, app_, f"{key} is not changed from shipped.")
            path = paths[key]
        try:
            ops.reset(con, app_, user["handle"], path)
        except ops.SettingsError as e:
            return _ops_error(con, user, app_, str(e))
        db.audit(con, user["handle"], "ops.deployment-reset", app_, key or "all")
        return _ops_done(app_, "depsaved")
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/refresh")
async def ops_refresh(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        tag = f.get("tag", "")
        if not ops.TAG.match(tag):
            return _ops_error(con, user, app_, "Pick a tag.")
        choices = {k[len("choice:"):]: v for k, v in f.items() if k.startswith("choice:")}
        try:
            if f.get("every") == "1":
                _every(con, app_, tag, "refresh", user["handle"], f.get("unsaved") == "1")
            else:
                ops.run_in_thread(app_, _unsaved(ops.refresh, f.get("unsaved") == "1"),
                                  app_, tag, user["handle"], _issue, signer().jwks(), choices)
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        return _ops_done(app_, back=f.get("back", ""))
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/reinstall")
async def ops_reinstall(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        tag = f.get("tag", "")
        if not ops.TAG.match(tag):
            return _ops_error(con, user, app_, "Pick a tag.")
        if f.get("confirm", "").strip() != app_:
            return _ops_error(con, user, app_, f"Type {app_} to confirm a fresh redeploy; nothing was changed.")
        keep = f.get("keep_data") == "1"
        try:
            ops.run_in_thread(app_, functools.partial(ops.reinstall, keep_data=keep), app_, tag,
                              user["handle"], _issue, signer().jwks())
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        db.audit(con, user["handle"], "ops.reinstall", app_, f"tag={tag} keep_data={int(keep)}")
        return _ops_done(app_)
    finally:
        con.close()


@app.post("/_hmc/ops/{app_}/uninstall")
async def ops_uninstall(app_: str, request: Request):
    f = await _form(request)
    con, user, early = _ops_user(request, app_)
    if early:
        return early
    try:
        if f.get("confirm", "").strip() != app_:
            return _ops_error(con, user, app_, f"Type {app_} to confirm the uninstall; nothing was changed.")
        data = "aside" if f.get("data") == "aside" else "keep"
        try:
            ops.run_in_thread(app_, functools.partial(ops.uninstall, data=data, issue=_issue), app_, user["handle"])
        except ops.Busy as e:
            return _ops_error(con, user, app_, str(e))
        db.audit(con, user["handle"], "ops.uninstall.start", app_, f"data={data}")
        return _ops_done(app_)
    finally:
        con.close()


# --- Settings models and System, the menu's JSON twins (contract 1.22 §4 Menu, HMC#301) ---
# The same checks as the web forms above, answering {values}/{error} instead of a page. The
# System routes take an admin's own Bearer (or session), never an API token: they change the
# host, and a token (ChatOps holds one) is for app updates. A passphrase in a body goes to the
# one check that reads it: never into a read, the audit line or the answer.

def _system_person(request: Request, con):
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer ") and header[7:].strip().startswith(apitokens.PREFIX):
        return None, _not_found()
    return _routing_user(request, con, admin=True)


def _bad(error: str, **kw) -> JSONResponse:
    return JSONResponse({"error": error, **kw}, status_code=400)


def _text(v) -> str:
    return ", ".join(map(str, v)) if isinstance(v, (list, tuple)) else "" if v is None else str(v)


def _models_tier_values(con) -> dict:
    return {"tier": models.tier(con), "ollama": settings.get("ai.ollama", con) or ""}


@app.get("/_hmc/api/models/tier")
def api_models_tier(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or {"values": _models_tier_values(con)}
    finally:
        con.close()


@app.put("/_hmc/api/models/tier")
async def api_models_tier_put(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        tier, ollama = body.get("tier"), body.get("ollama", "")
        if tier not in models.TIER_NAMES or not isinstance(ollama, str):
            return _bad("Choose a tier, and give the Ollama endpoint as text.")
        error, warn = _apply_sizing(con, user["handle"], tier, ollama)
        return _bad(error) if error else {"values": _models_tier_values(con), "warning": warn}
    finally:
        con.close()


@app.get("/_hmc/api/models/engine")
def api_models_engine(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        st, t, ep = models.engine_state(), models.tier(con), settings.get("ai.ollama", con)
        missing = ""
        if t in models.LOCAL_TIERS and ep:
            tags, _ = models.ollama_models(ep, timeout=1.0)
            missing = "unknown: Ollama did not answer" if tags is None else \
                _text([m for m in models.needs(t) if not models.held(m, tags)])
        pulls = [f"{m} {p.get('state', '')}".strip() for m, p in st["pulls"].items()]
        return {"values": {"state": st["engine"] or ("running" if st["running"] else "idle"),
                           "model": _text(pulls), "missing": missing}}
    finally:
        con.close()


@app.post("/_hmc/api/models/pull")
async def api_models_pull(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if _start_engine(con, user["handle"]):
            return {"started": True}
        return _bad("Nothing to pull: the tier is not local, or a pull is running.")
    finally:
        con.close()


def _pword(p: str) -> str:
    return p.replace(".", "-")


@app.get("/_hmc/api/models/schema")
def api_models_schema(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        out = []
        for p in models.PURPOSES:
            out.append({"key": _pword(p), "layer": "instance", "type": "purpose", "ref": models.REF[p], "label": p,
                        "help": models.JOBS[p], "choices": [b for b in models.BACKENDS if b != "none"],
                        "group": "purposes"})
            out.append({"key": _pword(p) + "-local", "layer": "instance", "type": "bool",
                        "label": f"{p}: local only", "help": "Never sent to a cloud backend.", "group": "local"})
        return {"schema": "hm-settings/1", "settings": out}
    finally:
        con.close()


def _models_config(con) -> dict:
    out = {}
    for p, row in models.current(con).items():
        src = "page" if row["value"] is not None else "default"
        out[_pword(p)] = {"value": row["value"] or {"backend": "none", "model": None, "endpoint": None},
                          "owner": "hmc", "ref": None, "source": src}
        out[_pword(p) + "-local"] = {"value": row["local_only"], "owner": "hmc", "ref": None, "source": src}
    return {"values": out}


@app.get("/_hmc/api/models/config")
def api_models_config(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or _models_config(con)
    finally:
        con.close()


@app.put("/_hmc/api/models/config")
async def api_models_config_put(request: Request):
    """§6 all or nothing, the checks of models_save: every row is checked before any is written,
    and a saved row is handed to the apps that declare its purpose."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not body:
            return _bad("expected {\"<key>\": {\"value\": v}}")
        by = {_pword(p): p for p in models.PURPOSES}
        now = models.current(con)
        rows = {p: now[p]["value"] for p in models.PURPOSES}
        local = {p: now[p]["local_only"] for p in models.PURPOSES}
        touched = set()
        for word, entry in body.items():
            if not isinstance(entry, dict) or "value" not in entry:
                return _bad(f"{word}: expected {{\"value\": v}}")
            v = entry["value"]
            if word.endswith("-local") and word[:-6] in by:
                if not isinstance(v, bool):
                    return _bad(f"{word}: true or false")
                local[by[word[:-6]]] = v
                touched.add(by[word[:-6]])
            elif word in by:
                if not isinstance(v, dict) or not isinstance(v.get("backend"), str):
                    return _bad(f"{word}: a purpose value {{backend, model, endpoint}}")
                rows[by[word]] = v
                touched.add(by[word])
            else:
                return _bad(f"{word}: unknown key")
        values = {}
        for p in touched:
            v = rows[p] or {"backend": "none"}
            try:
                values[p] = models.check(p, v["backend"], v.get("model") or "", v.get("endpoint") or "", local[p], con)
            except ValueError as e:
                return _bad(str(e))
        models.save(con, user["handle"], values, {p: local[p] for p in values})
        models.link(con, user["handle"], purposes=tuple(sorted(values)))
        return _models_config(con)
    finally:
        con.close()


# --- Models catalogue, per-app choices and measuring for native clients (HMC#408) ----------
# The menu's settings/models/catalogue, …/apps/<function> and …/measurement read these; the
# writes reuse the page's checks (modelcat.save_prices, _app_choices), so a refusal is 400
# {error} with nothing stored and nothing sent to an app. Reads change nothing.

def _yes(b) -> str:
    return "yes" if b else "no"


def _catalogue_items(con) -> dict:
    view = modelcat.view(con)
    cur = view["currency"]
    items = []
    for r in view["rows"]:
        if r["cloud"]:
            price = (f'{r["price_in"]:g} in / {r["price_out"]:g} out {r["price_unit"]}' if r["price_in"] is not None
                     else "no price")
            as_of = (r["price_as_of"] or "") + (" (seeded estimate)" if r["price_as_of"] == modelcat.SEEDED else "")
            speed = power = "not applicable: priced per token"
        else:
            price, as_of = "electricity only", r["cost_measured_at"] or ""
            speed = f'{r["s_per_job"]:g} s per job' if r["s_per_job"] else "unmeasured"
            power = (f'{r["watts"]:g} W, {r["watts_source"] or "source unknown"}' if r["watts"] else "unmeasured")
        facts = {"backend": r["backend"], "privacy": r["privacy"], "local": _yes(not r["cloud"]),
                 "key": "not needed" if not r["cloud"] else ("held" if not r["key"] else "no key"),
                 "currency": cur, "price": price, "price_as_of": as_of, "speed": speed, "power": power,
                 "functions": ", ".join(r["purposes"])}
        for p in r["purposes"]:
            facts[f"capability_{_pword(p)}"] = r["capability"][p]          # "<value> <metric>, <date>" or "unmeasured"
            facts[f"cost_{_pword(p)}"] = modelcat.overview_cost(r, p, cur)  # per 1000 jobs, its currency named
        items.append({"id": modelcat.model_id(r["backend"], r["model"]), "title": r["model"], "facts": facts})
    return {"items": items}


@app.get("/_hmc/api/models/catalogue")
def api_models_catalogue(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or _catalogue_items(con)
    finally:
        con.close()


@app.get("/_hmc/api/models/shutdowns")
def api_models_shutdowns(request: Request):
    """HMC#554: Model shutdowns as JSON. Every catalogue model with an end date, soonest first,
    who uses it now, and what may replace it (the same backend's models that do not retire)."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return {"shutdowns": [{**r, "replacements": retire.replacements(con, r["backend"], r["model"])}
                              for r in retire.retiring(con)]}
    finally:
        con.close()


@app.put("/_hmc/api/models/shutdowns")
async def api_models_shutdown_put(request: Request):
    """{backend, model, retires_on, replacement?}: one model's end date (YYYY-MM-DD) and its
    replacement, the page's checks (retire.note); an empty date clears it."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            retire.note(con, user["handle"], str(body.get("backend", "")), str(body.get("model", "")),
                        str(body.get("retires_on") or "").strip(), body.get("replacement") or None)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return _bad(str(exc))
        return api_models_shutdowns(request)
    finally:
        con.close()


@app.post("/_hmc/api/models/new")
async def api_models_new(request: Request):
    """Check for new models now (modelnew.py): the state the check left: checked, asked, added, failed."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        await asyncio.to_thread(modelnew.tick, True, user["handle"])
        return modelnew.state(con)
    finally:
        con.close()


@app.post("/_hmc/api/models/shutdowns/notice")
async def api_models_shutdown_notice(request: Request):
    """{notice}: a provider's pasted shutdown notice; the catalogue models it names get its date.
    The reply names the date and the models, as the page's flash does."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        try:
            got = retire.note_notice(con, user["handle"], str(body.get("notice", ""))[:20000])
        except ValueError as exc:
            return _bad(str(exc))
        return {"date": got["date"], "models": [m for m, _ in got["models"]]}
    finally:
        con.close()


@app.put("/_hmc/api/models/catalogue/{mid}/price")
async def api_models_price(mid: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        row = next((r for r in modelcat.view(con)["rows"] if modelcat.model_id(r["backend"], r["model"]) == mid), None)
        if not row:
            return _not_found()
        if not row["cloud"]:
            return _bad(f"{row['model']} runs locally: it costs electricity, not a price")
        m = row["model"]
        form = {f"in:{m}": _text(body.get("price_in")), f"out:{m}": _text(body.get("price_out")),
                f"asof:{m}": _text(body.get("as_of"))}
        if not form[f"in:{m}"] and not form[f"out:{m}"]:
            return _bad(f"{m}: give both the input and the output price")
        try:
            changed = modelcat.save_prices(con, user["handle"], form)
        except ValueError as exc:
            return _bad(str(exc))
        if changed:
            modelcat.push_costs(con, user["handle"])   # contract 1.42
        return {"done": True, "changed": bool(changed)}
    finally:
        con.close()


@app.post("/_hmc/api/models/catalogue")
async def api_models_add(request: Request):
    """Add a model (docs/architecture.md 5): {backend, model, functions: [...], price_in, price_out}."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
    finally:
        con.close()
    fns = body.get("functions")
    if isinstance(fns, str):
        fns = [x.strip() for x in fns.split(",") if x.strip()]
    typed = {"backend": _text(body.get("backend")), "model": _text(body.get("model")),
             "price_in": _text(body.get("price_in")), "price_out": _text(body.get("price_out")),
             "purpose": [f for f in fns or [] if isinstance(f, str)]}
    try:
        line = await asyncio.to_thread(_catalogue_add, user["handle"], typed)
    except ValueError as exc:
        return _bad(str(exc))
    return {"done": True, "message": line}


@app.delete("/_hmc/api/models/catalogue/{mid}")
def api_models_remove(mid: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        row = next((r for r in modelcat.view(con)["rows"] if modelcat.model_id(r["backend"], r["model"]) == mid), None)
        if not row:
            return _not_found()
        try:
            modelcat.remove(con, user["handle"], row["backend"], row["model"])
        except ValueError as exc:
            return _bad(str(exc))
        modelcat.push_costs(con, user["handle"])   # contract 1.42
        return {"done": True}
    finally:
        con.close()


@app.get("/_hmc/api/menu/models/apps")
def api_menu_models_apps(request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        return early or {"children": menu.models_apps(con)}
    finally:
        con.close()


def _purpose_of(word: str) -> str | None:
    return {_pword(p): p for p in models.PURPOSES}.get(word)


def _choice_items(con, p: str) -> dict:
    view = modelcat.view(con)
    by_key = {(r["backend"], r["model"]): r for r in view["rows"]}
    rows, own, decl = models.current(con), models.overrides(con), models.declared(con)
    waiting = set(models.unlinked(con, decl)[p])
    items = []
    for a in decl[p]:
        o = own.get((a, p))
        v = o["value"] if o else rows[p]["value"]
        lo = o["local_only"] if o else rows[p]["local_only"]
        r = by_key.get((v["backend"], v["model"])) if v else None
        model = "not set" if not v else "off" if v["backend"] == "none" else f'{v["model"]} ({v["backend"]})'
        items.append({"id": a, "title": a, "facts": {
            "choice": "own" if o else "household default",
            "model": model, "model_id": modelcat.model_id(v["backend"], v["model"]) if v and v["backend"] != "none" else "",
            "local_only": _yes(lo), "local_only_from": "this app" if o else "household",
            "cloud": _yes(v and v["backend"] in models.CLOUD),
            "privacy": r["privacy"] if r else ("" if not v or v["backend"] == "none" else "not in the catalogue"),
            "cost": (modelcat.overview_cost(r, p, view["currency"]) if r else "") if v and v["backend"] != "none" else "",
            "handed_over": _yes(a not in waiting)}})
    return {"items": items}


@app.get("/_hmc/api/models/choices/{word}")
def api_models_choices(word: str, request: Request):
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = _purpose_of(word)
        return _choice_items(con, p) if p else _not_found()
    finally:
        con.close()


@app.put("/_hmc/api/models/choices/{word}/{app_}")
async def api_models_choice_set(word: str, app_: str, request: Request):
    """{choice, local_only}: `choice` is `default` (the household's), `off`, or a catalogue
    model's id from models/catalogue. The page's checks: one listed for this function, Local only
    before the key. 400 stores and sends nothing."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        p = _purpose_of(word)
        if not p or app_ not in models.declared(con)[p]:
            return _not_found()
        choice, lo = body.get("choice"), body.get("local_only", False)
        if not isinstance(choice, str) or not isinstance(lo, bool):
            return _bad("expected {\"choice\": text, \"local_only\": true or false}")
        if choice == "default":
            pick = ""
        elif choice == "off":
            pick = "none|"
        else:
            row = next((r for r in modelcat.view(con)["rows"] if modelcat.model_id(r["backend"], r["model"]) == choice), None)
            if not row:
                return _bad(f"{_model_title(p)}: choose one of the listed models")
            pick = f'{row["backend"]}|{row["model"]}'
        try:
            changed = _app_choices(con, user["handle"], app_, [(p, pick, lo)])
        except ValueError as exc:
            return _bad(str(exc))
        item = next(i for i in _choice_items(con, p)["items"] if i["id"] == app_)
        return {"done": True, "changed": changed, "facts": item["facts"]}
    finally:
        con.close()


def _rung_word(v: dict | None) -> str | None:
    return None if v is None else "off" if ladder.empty(v) else f'{v["backend"]}|{v["model"]}'


@app.get("/_hmc/api/models/ladder")
def api_models_ladder(request: Request):
    """The ladder fold as JSON (HMC#658): per function the household's rungs, then each app on the
    gateway declaring it. A rung is `<backend>|<model>`, `off`, or null (an app: follows the
    household's; the household: not set)."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        decl, cur, own, hh, mine, gw = (models.declared(con), models.current(con), models.overrides(con),
                                         ladder.household(con), ladder.own(con), _gateway_apps(con))
        rows = []
        for p in ladder.LADDERED:
            if not decl.get(p):
                continue
            rows.append({"purpose": p, "for": "household", "basic": _rung_word(cur[p]["value"]),
                         **{r: _rung_word(hh[p][r]) for r in ladder.UPPER}})
            for a in (x for x in decl[p] if x in gw):
                o = own.get((a, p))
                rows.append({"purpose": p, "for": a, "basic": _rung_word(o["value"] if o else cur[p]["value"]),
                             **{r: _rung_word(mine.get((a, p, r))) for r in ladder.UPPER}})
        return {"ladder": rows}
    finally:
        con.close()


@app.put("/_hmc/api/models/ladder")
async def api_models_ladder_set(request: Request):
    """{"cells": [{"for", "purpose", "rung", "choice"}]}: `for` is `household` or an app, `choice`
    `<backend>|<model>`, `off`, or `default` (an app follows the household's). 400 stores nothing."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        cells = body.get("cells")
        if not isinstance(cells, list) or not all(isinstance(c, dict) for c in cells):
            return _bad('expected {"cells": [{"for", "purpose", "rung", "choice"}]}')
        try:
            todo = _ladder_cells(con, [("" if c.get("for") == "household" else str(c.get("for") or ""),
                                        c.get("purpose"), c.get("rung"),
                                        {"off": "none|", "default": ""}.get(c.get("choice"), c.get("choice") or ""))
                                       for c in cells])
        except ValueError as exc:
            return _bad(str(exc))
        for scope, p, rung, value in todo:
            ladder.set_rung(con, user["handle"], scope, p, rung, value)
        return {"done": True}
    finally:
        con.close()


@app.get("/_hmc/api/ai/limits")
def api_ai_limits(request: Request):
    """Monthly limits per cloud provider, with this month's spend and the currency."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        return {"limits": _limits_view(con)}
    finally:
        con.close()


@app.put("/_hmc/api/ai/limits")
async def api_ai_limits_set(request: Request):
    """{"limits": {provider: amount | null}}. 400 stores nothing."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        if not isinstance(body.get("limits"), dict):
            return _bad('expected {"limits": {provider: amount or null}}')
        try:
            todo = _limit_cells(body["limits"])
        except ValueError as exc:
            return _bad(str(exc))
        for b, amount in todo:
            ladder.set_limit(con, user["handle"], b, amount)
        return {"done": True, "limits": _limits_view(con)}
    finally:
        con.close()


@app.get("/_hmc/api/models/measurement")
def api_models_measurement(request: Request):
    """The newest Measure local models job as facts: its state, bounded progress (completed of
    total), when it finished, and per model what was measured or why it was not."""
    con = _con()
    try:
        user, early = _routing_user(request, con, admin=True)
        if early:
            return early
        job = jobs.view(con.execute("SELECT * FROM jobs WHERE kind='benchmark' ORDER BY created DESC, rowid DESC "
                                    "LIMIT 1").fetchone())
        if not job:
            return {"values": {"state": "never measured", "progress": "", "finished": "", "result": ""}}
        pr = job["progress"] or {}
        progress = (f'{pr.get("phase", "")} ({pr["completed"]} of {pr["total"]})'.strip()
                    if isinstance(pr.get("total"), int) and pr["total"] else pr.get("phase", ""))
        done = job["state"] not in jobs.ACTIVE
        result = ""
        if job["state"] == "failed":
            result = job["error"] or "failed"
        for r in ((job["result"] or {}).get("rows") or []):
            if r.get("skipped"):
                line = f'{r["model"]}: unmeasured, {r["skipped"]}'
            else:
                line = (f'{r["model"]}: {r["s_per_job"]:g} s per job, '
                        + (f'{r["watts"]:g} W ({r["watts_source"]})' if r.get("watts") else "power unmeasured"))
            result += ("; " if result else "") + line
        finished = time.strftime("%Y-%m-%d %H:%M", time.localtime(job["updated"])) if done and job.get("updated") else ""
        return {"values": {"state": job["state"], "progress": progress, "finished": finished, "result": result}}
    finally:
        con.close()


def _policy_values(pol: dict) -> dict:
    return {**{k: _text(pol["policy"].get(k)) for k, _, _ in pages.POLICY_FIELDS},
            "passphrase_set": "yes" if pol.get("passphrase_set") else "no"}


@app.get("/_hmc/api/system/policy")
def api_system_policy(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        try:
            return {"values": _policy_values(agent.call(user["handle"], "policy"))}
        except agent.Error as e:
            return JSONResponse({"error": f"Agent: {e}"}, status_code=502)
    finally:
        con.close()


@app.put("/_hmc/api/system/policy")
async def api_system_policy_put(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        _, policy = _policy_form({f"p.{k}": str(body.get(k) or "") for k, _, _ in pages.POLICY_FIELDS})
        try:
            r = await asyncio.to_thread(agent.call, user["handle"], "policy_set", policy=policy,
                                        passphrase=str(body.get("passphrase") or ""))
            pol = await asyncio.to_thread(agent.call, user["handle"], "policy")
        except agent.Error as e:
            return _bad(f"Host policy not saved: {e}")
        return {"values": _policy_values(pol), "changed": r.get("changed")}
    finally:
        con.close()


@app.post("/_hmc/api/system/policy/passphrase")
async def api_system_policy_passphrase(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        try:
            await asyncio.to_thread(agent.call, user["handle"], "policy_passphrase",
                                    passphrase=str(body.get("passphrase") or ""),
                                    new_passphrase=str(body.get("new_passphrase") or ""))
        except agent.Error as e:
            return _bad(f"Passphrase not changed: {e}")
        return {}
    finally:
        con.close()


@app.get("/_hmc/api/system/recovery")
def api_system_recovery(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        at = onboard.recovery_at(con)
        return {"values": {"made": time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else "never"}}
    finally:
        con.close()


@app.post("/_hmc/api/system/recovery")
async def api_system_recovery_new(request: Request):
    """The menu's `once` `code`: shown once, the old code stops working. confirm "new" first, then
    the admin's own passphrase, as the web form."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if body.get("confirm") != "new":
            return _bad("confirm must be new: the old code stops working")
        if not accounts.check_passphrase(str(body.get("passphrase") or ""), user["pw_hash"]):
            return _bad("Recovery code: that is not your passphrase.")
        return {"code": onboard.new_recovery(con, user["handle"])}
    finally:
        con.close()


def _cloudflare_values() -> dict:
    st = cloudflare.state() or {}
    return {"values": {"zone": st.get("zone") or cloudflare.default_zone(), "token": st.get("fp") or "",
                       "checked": "yes" if st else "no"}}


@app.get("/_hmc/api/system/cloudflare")
def api_system_cloudflare(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _cloudflare_values()
    finally:
        con.close()


@app.put("/_hmc/api/system/cloudflare")
async def api_system_cloudflare_put(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        token = str(body.get("token") or "").strip() or cloudflare.token() or ""
        zone = str(body.get("zone") or "").strip().lower().rstrip(".")
        if not token or not zone:
            return _bad("Cloudflare: enter the zone and the token.", missing=[])
        result = await asyncio.to_thread(cloudflare.check, token, zone)
        if not result["ok"]:
            db.audit(con, user["handle"], "cloudflare-refused", zone, f"fp={central.fp(token)}")
            missing = cloudflare.missing(result)
            return _bad("Cloudflare token refused, missing: " + ", ".join(missing), missing=missing)
        cloudflare.save(token, result)
        db.audit(con, user["handle"], "cloudflare-set", zone, f"fp={central.fp(token)}")
        return _cloudflare_values()
    finally:
        con.close()


_WHERE = ("endpoint", "bucket", "host", "user", "path", "mega_user", "email", "folder")


def _offsite_where(kind: str) -> str:
    st = offsite.state(kind)
    return ", ".join(str(st[k]) for k in _WHERE if st.get(k))


@app.get("/_hmc/api/system/offsite")
def api_system_offsite(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        mode, _, why = services.mode(con, "backup")
        pend = gdrive.pending()
        device = f"{pend['user_code']} at {pend['url']}" if pend.get("state") == "waiting" else pend.get("error", "")
        states = {k: ("connected: " + _offsite_where(k)) if offsite.connected(k) else "not connected"
                  for k in offsite.KINDS}
        return {"values": {"mode": mode if mode == "enroll" else f"{mode}: {why}", **states, "device": device,
                           "sftp_public": offsite.sftp_public() if mode == "enroll" else ""}}
    finally:
        con.close()


@app.get("/_hmc/api/system/offsite/targets")
def api_system_offsite_targets(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        return {"items": [{"id": k, "title": offsite.LABEL[k],
                           "facts": {"state": "connected" if offsite.connected(k) else "not connected",
                                     "where": _offsite_where(k)}} for k in offsite.KINDS]}
    finally:
        con.close()


@app.post("/_hmc/api/system/offsite/targets/{kind}/{action}")
async def api_system_offsite_target(kind: str, action: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if kind not in offsite.KINDS or action not in ("disconnect", "recreate"):
            return _not_found()
        if body.get("confirm") != action:
            return _bad(f"confirm must be {action}")
        try:
            do = offsite.disconnect if action == "disconnect" else offsite.recreate
            return {"done": await asyncio.to_thread(_offsite_call, do, kind, user["handle"])}
        except (gdrive.Error, services.Step) as e:
            return _bad(str(e))
    finally:
        con.close()


def _offsite_call(do, kind: str, who: str) -> str:
    """offsite.disconnect/recreate in a worker thread, on its own connection."""
    con = _con()
    try:
        return do(con, kind, who)
    finally:
        con.close()


@app.get("/_hmc/api/system/offsite/schedules")
def api_system_offsite_schedules(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        rep = offsite.report(con)
        if rep.get("error"):
            return JSONResponse({"error": rep["error"]}, status_code=502)
        return {"items": [{"id": r["sid"], "title": r["name"],
                           "facts": {**{k: "on" if c["on"] else "off" for k, c in r["cells"].items()},
                                     "size": pages._size(r["size"]) if r["size"] else ""}}
                          for r in rep["rows"]]}
    finally:
        con.close()


@app.put("/_hmc/api/system/offsite/schedules/{sid}")
async def api_system_offsite_schedule(sid: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if any(not isinstance(v, bool) for v in body.values()):
            return _bad("each target: true or false")
        try:
            return {"done": offsite.set_schedule(con, sid, {k for k, v in body.items() if v}, user["handle"])}
        except (gdrive.Error, services.Step) as e:
            return _bad(str(e))
    finally:
        con.close()


@app.put("/_hmc/api/system/offsite/gdrive/client")
async def api_system_gdrive_client(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        cid = str(body.get("client_id") or "")
        try:
            done = gdrive.save_client(cid, str(body.get("client_secret") or ""), user["handle"])
        except gdrive.Error as e:
            return _bad(str(e))
        db.audit(con, user["handle"], "backup.offsite.client", "gdrive", f"client {cid.strip()} saved")
        return {"done": done}
    finally:
        con.close()


@app.post("/_hmc/api/system/offsite/gdrive/{action}")
async def api_system_gdrive(action: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        try:
            if action not in ("connect", "cancel"):
                return _not_found()
            if action == "connect":
                gdrive.start(user["handle"], _issue)
                db.audit(con, user["handle"], "backup.offsite.start", "gdrive", "device code asked")
                return {"done": "Approve the code shown under Off-site state"}
            gdrive.cancel()
            return {"done": "Cancelled"}
        except gdrive.Error as e:
            return _bad(str(e))
    finally:
        con.close()


@app.post("/_hmc/api/system/offsite/gdrive/client/delete")
async def api_system_gdrive_client_delete(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if body.get("confirm") != "delete":
            return _bad("confirm must be delete")
        try:
            done = gdrive.remove_client()
        except gdrive.Error as e:
            return _bad(str(e))
        db.audit(con, user["handle"], "backup.offsite.client", "gdrive", "client removed")
        return {"done": done}
    finally:
        con.close()


_OFFSITE_KEYS = {"s3": ("endpoint", "bucket", "access_key_id", "secret_access_key"),
                 "sftp": ("host", "port", "user", "path", "known_hosts"),
                 "mega": ("mega_user", "mega_password", "mega_code")}


@app.post("/_hmc/api/system/offsite/connect/{kind}")
async def api_system_offsite_connect(kind: str, request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if kind not in _OFFSITE_KEYS:
            return _not_found()
        f = {k: "" if body.get(k) is None else str(body[k]) for k in _OFFSITE_KEYS[kind] + ("restic_password",)}
        try:
            return {"done": await asyncio.to_thread(offsite.connect, kind, f, user["handle"], _issue)}
        except (gdrive.Error, services.Step) as e:
            return _bad(str(e))
    finally:
        con.close()


def _monitoring_values(con) -> dict:
    r = services.self_report(con)
    state = "monitored" if r["enrolled"] else "not monitored" if r["mode"] == "enroll" else f"{r['mode']}: {r['why']}"
    return {"values": {"state": state, "detail": r["detail"] or "", "apps": str(r["apps"])}}


def _release_row(con, app_: str) -> dict | None:
    """The updates module's row for one app (docs/architecture.md); None when it is off."""
    return attention.UPDATES["plan"].get(app_) if "updates" in modules.on(con) else None


def _app_names(con) -> dict:
    return {r["app"]: dict(r).get("label") or dict(r).get("name") or r["app"] for r in registry.all_apps(con)}


def _updates_rows(con) -> list[dict]:
    """The updates module's rows, as the APIs give them: one per HMC app, by name."""
    return [{"app": app, "running": r["tag"], "newest": r["newest"], "decision": r["decision"],
             "reason": r["reason"], "stale": r["stale"]}
            for app, r in sorted(attention.UPDATES["plan"].items())]


def _demo_refused(con):
    """The Demo node exists on a demo only."""
    return None if demo.on(con) else _not_found()


@app.post("/_hmc/system/demo")
async def system_demo(request: Request):
    """The schedule, or `action` reset/keep for the host's timer."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        early = early or _demo_refused(con)
        if early:
            return early
        action = f.get("action", "")
        every = f.get("every", "")
        error = (demo.ask(con, user["handle"], action) if action else
                 demo.set_schedule(con, user["handle"], int(every) if every.isdecimal() else 0, f.get("at", "")))
        if error:
            return _html(_system_page(con, user, demo_error=error), 400)
        return _html(_system_page(con, user, flash=i18n.t(f"demo.asked.{action}" if action else "demo.saved")))
    finally:
        con.close()


@app.get("/_hmc/api/system/demo")
def api_system_demo(request: Request):
    con = _con()
    try:
        _, early = _system_person(request, con)
        return early or _demo_refused(con) or {"values": demo.state()}
    finally:
        con.close()


@app.put("/_hmc/api/system/demo")
async def api_system_demo_put(request: Request):
    """{every, at}; one left out keeps its value."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        early = early or _demo_refused(con)
        if early:
            return early
        if not isinstance(body, dict) or not set(body) <= {"every", "at"}:
            return _bad("{every, at}")
        now = demo.state()
        every = body.get("every", now["every"])
        error = demo.set_schedule(con, user["handle"], int(every) if isinstance(every, str) and every.isdecimal()
                                  else every, body.get("at", now["at"]))
        return _bad(error) if error else {"values": demo.state()}
    finally:
        con.close()


@app.post("/_hmc/api/system/demo/{action}")
def api_system_demo_action(action: str, request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        early = early or _demo_refused(con)
        if early:
            return early
        error = demo.ask(con, user["handle"], action)
        return _bad(error) if error else {"values": demo.state()}
    finally:
        con.close()


def _modules_values(con) -> dict:
    on = modules.on(con)
    return {"values": {n: n in on for n in modules.NAMES}}


@app.get("/_hmc/api/system/modules")
def api_system_modules(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _modules_values(con)
    finally:
        con.close()


@app.put("/_hmc/api/system/modules")
async def api_system_modules_put(request: Request):
    """{module: bool}; a module left out keeps its state."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if not isinstance(body, dict) or not set(body) <= set(modules.NAMES) or not all(
                isinstance(v, bool) for v in body.values()):
            return _bad(f"{{module: true or false}}, modules {', '.join(modules.NAMES)}")
        on = (modules.on(con) | {n for n, v in body.items() if v}) - {n for n, v in body.items() if not v}
        error = _apply_modules(con, user["handle"], sorted(on))
        if error:
            return _bad(error)
        con.commit()
        return _modules_values(con)
    finally:
        con.close()


@app.get("/_hmc/api/system/monitoring")
def api_system_monitoring(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _monitoring_values(con)
    finally:
        con.close()


@app.put("/_hmc/api/system/monitoring")
async def api_system_monitoring_put(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if not isinstance(body.get("enrolled"), bool):
            return _bad("enrolled: true or false")
        try:
            (services.enroll_self if body["enrolled"] else services.unenroll_self)(con, user["handle"])
            con.commit()
        except services.Step as e:
            return _bad(str(e))
        return _monitoring_values(con)
    finally:
        con.close()


@app.get("/_hmc/api/system/updates/auto")
def api_system_updates_auto(request: Request):
    """Automatic updates (autoupdate.py): the window and one switch per app, HMC first."""
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or autoupdate.values(con)
    finally:
        con.close()


@app.put("/_hmc/api/system/updates/auto")
async def api_system_updates_auto_put(request: Request):
    """{window?: "HH:MM-HH:MM", <app>: bool...}; an app left out keeps its switch."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if not isinstance(body, dict):
            return _bad("{window, <app>: true or false}")
        try:
            autoupdate.save(con, user["handle"], body)
        except ValueError as e:
            return _bad(str(e))
        con.commit()
        return autoupdate.values(con)
    finally:
        con.close()


@app.post("/_hmc/system/updates/auto")
async def system_updates_auto(request: Request):
    """The Updates fold's form: the window and a checkbox per app (unticked = opted out)."""
    f = await _form(request)
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        body = {"window": f.get("window", "")} | {a: f.get(f"auto_{a}") == "1" for a, *_ in autoupdate.apps(con)}
        try:
            autoupdate.save(con, user["handle"], body)
        except ValueError as e:
            return _html(_system_page(con, user, updates_error=str(e)), 400)
        return RedirectResponse("/_hmc/system/updates?m=saved", status_code=303)
    finally:
        con.close()


@app.get("/_hmc/api/system/updates")
def api_system_updates(request: Request):
    """Native System > Updates: a resource list, one item per app (Part E)."""
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if "updates" not in modules.on(con):
            return _bad("the updates module is off")
        names = _app_names(con)
        return {"items": [{"id": r["app"], "title": names.get(r["app"], r["app"]),
                           "facts": {k: r[k] or "" for k in ("decision", "running", "newest", "reason")}}
                          for r in _updates_rows(con)]}
    finally:
        con.close()


# --- System › Observability › Exceptions (HMC#681, troubleshoot.py) ---------------------------------
@app.get("/_hmc/api/system/troubleshoot")
def api_system_troubleshoot(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        money, cur = troubleshoot.spent(con)
        last = troubleshoot.last_run(con)
        return {**troubleshoot.values(con), "spent": f"{money:.2f} {cur}",
                "last_run": (pages._when(last["at"]) + ": " + last["line"]) if last else "never",
                "running": troubleshoot._state["running"]}
    finally:
        con.close()


@app.put("/_hmc/api/system/troubleshoot")
async def api_system_troubleshoot_put(request: Request):
    """{mode?, every?, month_cap?, run_max?}: each one a setting, validated as Settings does."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if not isinstance(body, dict):
            return _bad("{mode, every, month_cap, run_max}")
        try:
            for k in settings.TROUBLESHOOT:
                short = k.split(".", 1)[1]
                if short in body:
                    settings.put(con, user["handle"], k, str(body[short]))
        except ValueError as e:
            return _bad(str(e))
        con.commit()
        return troubleshoot.values(con)
    finally:
        con.close()


@app.get("/_hmc/api/system/troubleshoot/forge")
def api_system_troubleshoot_forge(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        f = troubleshoot.forge(con)
        return {"url": f["url"], "hmc_repo": f["hmc_repo"], "token": "held" if f["token"] else "none"}
    finally:
        con.close()


@app.put("/_hmc/api/system/troubleshoot/forge")
async def api_system_troubleshoot_forge_put(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if not isinstance(body, dict):
            return _bad("{url, hmc_repo, token}")
        try:
            troubleshoot.set_forge(con, user["handle"], str(body.get("url") or ""), str(body.get("token") or ""),
                                   str(body.get("hmc_repo") or ""))
        except ValueError as e:
            return _bad(str(e))
        con.commit()
        f = troubleshoot.forge(con)
        return {"url": f["url"], "hmc_repo": f["hmc_repo"], "token": "held" if f["token"] else "none"}
    finally:
        con.close()


@app.get("/_hmc/api/system/troubleshoot/reports")
def api_system_troubleshoot_reports(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        return {"items": troubleshoot.items(con)}
    finally:
        con.close()


@app.post("/_hmc/api/system/troubleshoot/run")
@app.post("/_hmc/api/system/troubleshoot/reports/{fp}/{action}")
async def api_system_troubleshoot_act(request: Request, fp: str = "", action: str = ""):
    """run (in the background, as the schedule does), or <fp>/approve|dismiss|file."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        h = user["handle"]
        try:
            if not fp:
                return {"started": troubleshoot.start(con, h)}
            if not re.fullmatch(r"[0-9a-f]{16}", fp) or action not in ("approve", "file", "dismiss"):
                return _not_found()
            if action == "file":
                link = troubleshoot.file(con, fp, h)
                con.commit()
                return {"done": f"filed: {link}"}
            if action == "approve":
                troubleshoot.approve(con, fp, h)
                con.commit()
                return {"done": "approved"}
            troubleshoot.dismiss(con, fp, h)
            con.commit()
            return {"done": "dismissed"}
        except troubleshoot.Unavailable as e:
            return _bad(str(e))
    finally:
        con.close()


@app.get("/_hmc/api/system/house")
def api_system_house(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        rep = house.report(con)
        return {"items": [{"id": str(r["id"]), "title": r["title"],
                           "facts": {"job": r["job"], "state": r["state"] + (" (chosen)" if r.get("pick") else ""),
                                     "reason": r["reason"]}}
                          for r in rep["proposed"] + rep["accepted"]]}
    finally:
        con.close()


@app.post("/_hmc/api/system/house/{target}")
@app.post("/_hmc/api/system/house/{target}/{action}")
async def api_system_house_act(target: str, request: Request, action: str = ""):
    """ask {scope}, accept-chosen, or <id>/accept|reject; a decision is written to Grafana at
    once, as the web form."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        h = user["handle"]
        try:
            if target == "ask" and not action:
                if body.get("scope") not in ("all", "chosen"):
                    return _bad("scope: all or chosen")
                return {"started": house.start(con, h, "ask" if body["scope"] == "all" else "choose")}
            if target == "accept-chosen" and not action:
                line = house.accept_chosen(con, h)
            elif target.isdigit() and action in ("accept", "reject"):
                line = house.decide(con, int(target), action == "accept", h)
            else:
                return _not_found()
            con.commit()
            line += "; Grafana: " + services.apply_self(con, "hmc", f"House checks changed by {h}")
            con.commit()
            return {"done": line}
        except (house.Unavailable, services.Step, ValueError) as e:
            return _bad(str(e))
    finally:
        con.close()


# --- System › Space (HMC#338): the Space fold as nodes. Reads answer from the cached measurement
# (space.view), never an agent call, so they answer while the host agent is slow or down.
def _space_values(con) -> dict:
    v = space.view(con)
    fs = "; ".join(f"{f['mount']} {f['percent']} % full, {space.fmt_bytes(f['avail'])} free" for f in v["filesystems"])
    stores = "; ".join(f"{s['store']}: {space.fmt_bytes(s['size'])}, {space.fmt_bytes(s['reclaimable'])} unused"
                       for s in v["stores"] if s.get("error") is None)
    rec = v["last"]
    last = ("never" if not rec else f"{pages._when(rec['at'])} by {rec['by']}: "
            + (rec["error"] or ", ".join(f"{space.LABEL.get(k, k)} {c.get('removed', 0)} removed, "
                                         f"{space.fmt_bytes(c.get('bytes', 0))}" for k, c in rec["classes"].items()) or "nothing to do"))
    return {"values": {
        "measured": pages._when(v["measured_at"]) if v["measured_at"] else "not measured yet",
        "state": v["running"] and f"{v['running']} running" or v["error"] or "idle",
        "filesystems": fs or "unknown", "images": stores or "unknown",
        "apps": ", ".join(f"{a['app']} {space.fmt_bytes(a['bytes'])}" for a in v["apps"][:8]) or "unknown",
        "journal": space.fmt_bytes(v["journal"]), "last_cleanup": last}}


def _space_items(con, classes) -> dict:
    v = space.view(con)
    out = []
    for cls in classes:
        c = (v["candidates"] or {}).get(cls) or {"count": 0, "bytes": 0}
        out.append({"id": cls, "title": space.LABEL[cls],
                    "facts": {"count": str(c["count"]), "size": space.fmt_bytes(c["bytes"]),
                              "consequence": space.CONSEQUENCE[cls]}})
    return {"items": out}


# --- System › Certificate (HMC#454): the cached check, a fresh one, a renewal.
def _certificate_values() -> dict:
    v = origin.view()
    c = v["cert"]
    return {"values": {
        "checked": pages._when(v["checked_at"]) if v["checked_at"] else "not checked yet",
        "name": (", ".join(c["names"]) or c["subject"]) if c else "unknown",
        "issuer": c["issuer"] if c else "unknown",
        "expires": time.strftime("%Y-%m-%d", time.localtime(c["not_after"])) if c else "unknown",
        "days_left": str(int(v["days_left"])) if c else "unknown",
        "kind": "public" if v["public"] else "self-signed" if v["managed"] else "private" if c else "unknown",
        "trust": ("current" if (v["trust"] or {}).get("current") else "stale" if (v["trust"] or {}).get("present")
                  else "none") if v["managed"] else "not needed",
        "renewable": "yes" if v["managed"] else "no", "error": v["error"] or ""}}


@app.get("/_hmc/api/system/certificate")
def api_system_certificate(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _certificate_values()
    finally:
        con.close()


@app.post("/_hmc/api/system/certificate/check")
async def api_system_certificate_check(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
    finally:
        con.close()
    await asyncio.to_thread(origin.check)
    return _certificate_values()


@app.post("/_hmc/api/system/certificate/renew")
async def api_system_certificate_renew(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
    finally:
        con.close()
    try:
        return {"done": await asyncio.to_thread(origin.renew, user["handle"])}
    except agent.Error as e:
        return _bad(str(e))


@app.get("/_hmc/api/system/space")
def api_system_space(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _space_values(con)
    finally:
        con.close()


@app.post("/_hmc/api/system/space/measure")
async def api_system_space_measure(request: Request):
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or {"started": space.start_measure()}
    finally:
        con.close()


@app.get("/_hmc/api/system/space/cleanable")
def api_system_space_cleanable(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _space_items(con, space.SAFE)
    finally:
        con.close()


@app.get("/_hmc/api/system/space/manual/{cls}")
def api_system_space_manual(cls: str, request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        return _space_items(con, [cls]) if cls in space.MANUAL else _not_found()
    finally:
        con.close()


async def _space_clean(request: Request, cls: str, item: str, classes: tuple, word: str):
    """The confirm word is the class name for a manual class: the same words as the web fold."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        if cls not in classes or item != cls:
            return _not_found()
        if body.get("confirm") != word:
            return _bad(f"confirm must be {word}")
        if not space.start_clean(user["handle"], [cls], cls in space.MANUAL):
            return _bad("another space job is running")
        return {"started": True}
    finally:
        con.close()


@app.post("/_hmc/api/system/space/cleanable/{cls}/clean")
async def api_system_space_clean(cls: str, request: Request):
    return await _space_clean(request, cls, cls, space.SAFE, "clean")


@app.post("/_hmc/api/system/space/manual/{cls}/{item}/clean")
async def api_system_space_manual_clean(cls: str, item: str, request: Request):
    return await _space_clean(request, cls, item, space.MANUAL, cls)


def _space_schema(con) -> dict:
    return {"schema": "hm-settings/1", "settings": [_schema_row(con, key, "space") for key in settings.SPACE]}


@app.get("/_hmc/api/system/space/settings/schema")
def api_system_space_schema(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _space_schema(con)
    finally:
        con.close()


def _space_config(con) -> dict:
    vals = {}
    for key in settings.SPACE:
        v, src = settings.source(key, con)
        vals[_word(key)] = {"value": _setting_value(key, v), "owner": "hmc", "ref": None,
                            "source": {"saved": "page", "environment": "env"}.get(src, "default")}
    return {"values": vals}


@app.get("/_hmc/api/system/space/settings/config")
def api_system_space_config(request: Request):
    con = _con()
    try:
        user, early = _system_person(request, con)
        return early or _space_config(con)
    finally:
        con.close()


@app.put("/_hmc/api/system/space/settings/config")
async def api_system_space_config_put(request: Request):
    """§6 all or nothing, the checks of the web form: every value is checked before any is written."""
    body, early = await _json_body(request)
    if early:
        return early
    con = _con()
    try:
        user, early = _system_person(request, con)
        if early:
            return early
        by_word = {_word(k): k for k in settings.SPACE}
        if not body:
            return _bad("expected {\"<key>\": {\"value\": v}}")
        plain = {}
        for word, entry in body.items():
            if word not in by_word:
                return _bad(f"{word}: unknown key")
            if not isinstance(entry, dict) or "value" not in entry:
                return _bad(f"{word}: expected {{\"value\": v}}")
            key, v = by_word[word], entry["value"]
            if key in _SETTING_INT and (not isinstance(v, int) or isinstance(v, bool)):
                return _bad(f"{word}: an integer")
            if key not in _SETTING_INT and not isinstance(v, str):
                return _bad(f"{word}: a string")
            try:
                plain[key] = settings.check(key, str(v))
            except ValueError as e:
                return _bad(f"{word}: {e}")
        for key, v in plain.items():
            if v != settings.get(key, con):
                settings.put(con, user["handle"], key, v)
        return _space_config(con)
    finally:
        con.close()



# --- A menu node is a page (hmkit blocks/settings.md; HMC#613) -------------------------------------
# Last, so every page that has its own route under /_hmc/settings or /_hmc/system (the web-access
# pages) is matched first: a node's path is built from its id and answers only what is not taken.

# Pages that joined another (HMC#731): how often to notify, and the upload limits beside Routing's.
_SETTINGS_MOVED = {"attention": "/_hmc/settings/alarms", "upload": "/_hmc/routing"}


@app.get("/_hmc/settings/{leaf:path}")
def settings_node(leaf: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        if leaf in _SETTINGS_MOVED:
            return RedirectResponse(_SETTINGS_MOVED[leaf], status_code=303)
        flt = {k: request.query_params.get(k, "")[:80] for k in ("where", "purpose", "app", "sort")}
        page = _settings_page(con, user, node=f"settings/{leaf}", flash=_msg(request), mfilter=flt)
        return _html(page) if page is not None else _not_found()
    finally:
        con.close()


@app.get("/_hmc/system/{leaf:path}")
def system_node(leaf: str, request: Request):
    con = _con()
    try:
        user, early = _page_user(request, con, admin=True)
        if early:
            return early
        ask = request.query_params
        if leaf == "offsite" and ask.get("fragment") and "backup" in modules.on(con):
            return _html(pages.outline(menuweb.body(_backup_fold(con))))
        page = _system_page(con, user, node=f"system/{leaf}", flash=_msg(request), waits=not ask.get("whole"))
        return _html(page) if page is not None else _not_found()
    finally:
        con.close()
