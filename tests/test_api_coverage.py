"""Every web route HMC serves to a person has a JSON twin a native app can call (HMC#554,
docs/architecture.md). Each web route is in exactly one of three tables: COVERED names the
JSON route(s) that do the same thing, EXEMPT says why no app needs one, GAPS names work still to
do (empty when HMC#554 closed). A new web route in none of them fails, and so does a mapping to a JSON route that is gone.

Keys and values drop the `/_hmc/` and `/_hmc/api/` prefixes. A web form that posts several
actions to one route is covered only when every action is; a route with one uncovered action
stays in GAPS until it is."""
from fastapi.routing import APIRoute

from app.web import app

API = "/_hmc/api/"


def _key(method, path):
    return f"{method} {path[len('/_hmc/'):] if path.startswith('/_hmc/') else path}"


def _routes():
    web, api = set(), set()
    for r in app.routes:
        if not isinstance(r, APIRoute):
            continue
        for m in r.methods - {"HEAD"}:
            if r.path.startswith(API):
                api.add(f"{m} {r.path[len(API):]}")
            else:
                web.add(_key(m, r.path))
    return web, api


COVERED = {
    # Home, account, sign-in
    "GET ": ["GET menu", "GET apps", "GET badges"],
    "GET info": ["GET apps", "GET system/hmc"],
    "GET login": ["POST login"],
    "POST login": ["POST login", "POST login/code"],
    "POST logout": ["POST logout"],
    "GET account": ["GET account"],
    "POST account": ["PATCH account", "POST account/passphrase"],
    "POST passkeys/register/begin": ["POST passkeys/register/begin"],
    "POST passkeys/register/finish": ["POST passkeys/register/finish"],
    "POST passkeys/login/begin": ["POST passkeys/login/begin"],
    "POST passkeys/login/finish": ["POST passkeys/login/finish"],
    "POST passkeys/{pid}/rename": ["POST passkeys/{pid}/rename"],
    "POST passkeys/{pid}/delete": ["POST passkeys/{pid}/delete"],
    "GET sync": ["GET sync-board"],
    "POST sync": ["PUT sync-board", "PUT sync-board/devices/{device}"],
    # Upload, receipts, search, files
    "GET upload": ["GET ingest/sources"],
    "POST upload": ["POST ingest", "POST ingest/uploads", "PUT ingest/uploads/{uid}/parts/{n}",
                    "POST ingest/uploads/{uid}/complete"],
    "POST share": ["POST ingest", "POST ingest/uploads"],
    "GET share": ["GET ingest/sources"],
    "POST upload/send": ["POST ingest/{sid}/send", "DELETE ingest/{sid}"],
    "GET receipts": ["GET receipts"],
    "GET receipts/{rid}": ["GET receipts"],
    "POST receipts/{rid}/undo": ["POST receipts/{rid}/undo"],
    "POST receipts/{rid}/wrong": ["POST receipts/{rid}/wrong"],
    "POST receipts/{rid}/again": ["POST receipts/{rid}/again"],
    "POST jobs/{jid}/cancel": ["POST jobs/{jid}/cancel"],
    "GET search": ["GET search"],
    "GET open": ["GET resolve"],
    "GET files": ["GET files", "GET files/{root}"],
    "POST files": ["POST files/{root}/act", "POST files/{root}/upload"],
    "GET files/download": ["GET files/{root}/download"],
    # Attention, audit
    "GET attention": ["GET attention"],
    "GET attention/item": ["GET attention"],
    "POST attention/ack": ["POST attention/ack"],
    "GET audit": ["GET audit"],
    "GET diag": ["GET diag"],
    "GET diag/{name}": ["GET diag/{name}"],
    "GET audit.jsonl": ["GET audit/events"],
    "POST audit/settings": ["PUT settings/config"],
    # Settings
    "GET settings": ["GET settings/schema", "GET settings/config"],
    "POST admin/settings": ["PUT settings/config"],
    "POST admin/alarms": ["PUT settings/config"],
    "POST admin/location": ["GET location", "PUT settings/config"],
    "POST admin/location/ask-price": ["POST settings/kwh-price/ask"],
    "GET admin/refs/{ref_id:path}": ["GET settings/refs/{ref_id:path}"],
    "POST admin/refs/{ref_id:path}/forget": ["POST settings/refs/{ref_id:path}/forget"],
    "POST admin/alarms/test": ["POST settings/alarm/test"],
    "POST admin/push": ["GET settings/push", "PUT settings/push"],
    "POST admin/push/remove": ["DELETE settings/push"],
    "POST admin/push/test": ["POST settings/push/test"],
    "POST admin/refs/{ref_id:path}": ["PUT settings/config"],
    "GET admin/apps/{app_}": ["GET registry/{app_}/settings/schema", "GET registry/{app_}/settings/config"],
    "POST admin/apps/{app_}": ["PUT registry/{app_}/settings/config"],
    "POST admin/api-tokens": ["POST api-tokens"],
    "POST admin/api-tokens/{token_id}/scopes": ["PUT api-tokens/{token_id}/scopes"],
    "POST admin/api-tokens/{token_id}/revoke": ["DELETE api-tokens/{token_id}"],
    "POST admin/tvs": ["POST tvs"],
    "POST admin/tvs/package": ["PUT tvs/package"],
    "POST admin/tvs/{tid}/{what}": ["POST tvs/{tid}/install", "DELETE tvs/{tid}"],
    "POST admin/policy": ["GET system/policy", "PUT system/policy"],
    "POST admin/policy/passphrase": ["POST system/policy/passphrase"],
    "POST admin/recovery": ["GET system/recovery", "POST system/recovery"],
    "POST admin/cloudflare": ["GET system/cloudflare", "PUT system/cloudflare"],
    "POST admin/hmc/update": ["POST system/update"],
    "POST admin/hmc/repository": ["POST system/repository"],
    "POST admin/hmc/limits": ["GET ops/apps/{app_}/limits", "PUT ops/apps/{app_}/limits"],
    # Models
    "POST admin/ai-tokens": ["PUT settings/config", "GET ai/limits", "PUT ai/limits"],
    "POST admin/models": ["GET models/schema", "PUT models/config",
                          "GET models/choices/{word}", "PUT models/choices/{word}/{app_}"],
    "POST admin/models/tier": ["GET models/tier", "PUT models/tier"],
    "GET admin/sizing": ["GET models/tier"],
    "POST admin/sizing": ["PUT models/tier"],
    "POST admin/models/pull": ["POST models/pull"],
    "POST admin/models/add": ["POST models/catalogue"],
    "POST admin/models/remove": ["DELETE models/catalogue/{mid}"],
    "POST admin/models/prices": ["PUT models/catalogue/{mid}/price"],
    "POST admin/models/give": ["PUT models/choices/{word}/{app_}"],
    "POST admin/models/ladder": ["GET models/ladder", "PUT models/ladder"],
    "POST admin/models/feed": ["PUT settings/config"],
    "POST admin/models/new": ["POST models/new"],
    "POST admin/models/review-schedule": ["PUT settings/config"],
    "POST admin/models/shutdowns": ["GET models/shutdowns", "PUT models/shutdowns"],
    "POST admin/models/shutdowns/notice": ["POST models/shutdowns/notice"],
    "GET admin/tasks/{kind}": ["GET tasks/{kind}", "GET jobs/{jid}"],
    "POST admin/tasks/{kind}/{action}": ["POST tasks/{kind}", "POST tasks/{kind}/{action}"],
    # People
    "GET people": ["GET people"],
    "POST people/new": ["POST people"],
    "POST people/{handle}": ["PATCH people/{handle}", "POST people/{handle}/passphrase"],
    "POST people/_save": ["PUT people/{handle}/access"],
    "POST people/{handle}/access": ["PUT people/{handle}/access"],
    "POST people/{handle}/link": ["PUT people/{handle}/access"],
    "POST people/{handle}/passkeys": ["GET people/{handle}", "PUT people/{handle}/passkeys"],
    # Apps: registry, catalogue, links
    "GET registry": ["GET registry", "GET ops/apps"],
    "GET registry/{app_}": ["GET registry/{app_}", "GET ops/apps/{app_}"],
    "GET registry/{app_}/{part}": ["GET registry/{app_}", "GET ops/apps/{app_}", "GET menu/apps/{app_}"],
    "POST registry/{app_}/name": ["PATCH registry/{app_}"],
    "POST registry/{app_}/recheck": ["POST registry/{app_}/recheck"],
    "GET registry/{app_}/menu/{ident:path}": ["GET menu/apps/{app_}", "GET registry/{app_}/app/{path:path}"],
    "GET apps/{app_}/menu/{ident:path}": ["GET menu/apps/{app_}", "GET registry/{app_}/app/{path:path}"],
    "POST registry/{app_}/menu/{ident:path}": ["POST registry/{app_}/app/{path:path}",
                                               "PUT registry/{app_}/app/{path:path}",
                                               "PATCH registry/{app_}/app/{path:path}",
                                               "DELETE registry/{app_}/app/{path:path}"],
    "POST registry/{app_}/backup": ["GET registry/{app_}/backup", "PUT registry/{app_}/backup"],
    "POST registry/{app_}/backup/run": ["POST registry/{app_}/backup/run"],
    "POST registry/{app_}/backup/schedule": ["GET registry/{app_}/backup/schedule",
                                             "PUT registry/{app_}/backup/schedule"],
    "POST registry/{app_}/monitoring": ["GET registry/{app_}/monitoring", "PUT registry/{app_}/monitoring"],
    "POST registry/{app_}/monitoring/checks": ["PUT registry/{app_}/monitoring"],
    "GET registry/{app_}/monitoring-package": ["GET registry/{app_}/monitoring-package"],
    "GET apps/{app_}/people": ["GET registry/{app_}/people"],
    "POST apps/{app_}/people/{pid}/{action}": ["POST registry/{app_}/people/{pid}/{action}"],
    "GET registry/{app_}/reset": ["GET registry/{app_}/reset"],
    "POST registry/{app_}/reset": ["POST registry/{app_}/reset"],
    "GET registry/catalogue": ["GET ops/catalogue", "GET menu/catalogue"],
    "GET registry/catalogue/{product}": ["GET ops/catalogue/{product}", "GET menu/catalogue/{product}"],
    "POST registry/catalogue/{product}/install": ["POST ops/catalogue/{product}/install"],
    "POST registry/catalogue/{product}/forget": ["POST ops/catalogue/{product}/forget"],
    "POST registry/catalogue/{product}/refuse": ["POST ops/catalogue/{product}/refuse"],
    "POST account/instances": ["POST account/instances"],
    "POST account/routing": ["PUT account/routing"],
    "GET send/new": ["GET sends/targets"],
    "POST send": ["POST sends"],
    "GET send/{sid}": ["GET sends/{sid}"],
    "POST send/{sid}": ["POST sends/{sid}"],
    "POST registry/links": ["POST links"],
    "POST registry/links/{link_id}/edit": ["PATCH links/{link_id}"],
    "POST registry/links/{link_id}/icon": ["PUT links/{link_id}/icon", "DELETE links/{link_id}/icon",
                                           "POST links/{link_id}/icon/site"],
    "POST registry/links/{link_id}/delete": ["DELETE links/{link_id}"],
    # Apps: operations
    "GET ops/{app_}": ["GET ops/apps/{app_}", "GET ops/apps/{app_}/operations"],
    "GET ops/{app_}/{part}": ["GET ops/apps/{app_}", "GET menu/apps/{app_}"],
    "GET ops/{app_}/logs": ["GET ops/apps/{app_}/logs"],
    "GET ops/{app_}/setup": ["GET ops/apps/{app_}/setup/{name}"],
    "GET ops/{app_}/metrics": ["GET ops/apps/{app_}/metrics"],
    "POST ops/{app_}/start": ["POST ops/apps/{app_}/start"],
    "POST ops/{app_}/stop": ["POST ops/apps/{app_}/stop"],
    "POST ops/{app_}/restart": ["POST ops/apps/{app_}/restart"],
    "POST ops/{app_}/update": ["POST ops/apps/{app_}/update"],
    "POST ops/{app_}/rollback": ["POST ops/apps/{app_}/rollback"],
    "POST ops/{app_}/check": ["POST ops/apps/{app_}/check"],
    "POST ops/{app_}/refresh": ["POST ops/apps/{app_}/refresh"],
    "POST ops/{app_}/reinstall": ["POST ops/apps/{app_}/reinstall"],
    "POST ops/{app_}/uninstall": ["POST ops/apps/{app_}/uninstall"],
    "POST ops/{app_}/move": ["POST ops/apps/{app_}/move"],
    "POST ops/{app_}/unmove": ["POST ops/apps/{app_}/unmove"],
    "POST ops/{app_}/finalize": ["POST ops/apps/{app_}/finalize"],
    "POST ops/{app_}/publish": ["POST ops/apps/{app_}/publish"],
    "POST ops/{app_}/retire": ["POST ops/apps/{app_}/retire"],
    "POST ops/{app_}/deploy": ["POST ops/apps/{app_}/deploy"],
    "POST ops/{app_}/key": ["POST ops/apps/{app_}/key"],
    "POST ops/{app_}/setup": ["GET ops/apps/{app_}/setup/{name}", "POST ops/apps/{app_}/setup/{name}",
                              "POST ops/apps/{app_}/setup/{name}/{item}"],
    "POST ops/{app_}/limits": ["GET ops/apps/{app_}/limits", "PUT ops/apps/{app_}/limits"],
    "POST ops/{app_}/secret": ["GET ops/apps/{app_}/secrets", "PUT ops/apps/{app_}/secrets/{name}"],
    "POST ops/{app_}/secret/reveal": ["POST ops/apps/{app_}/secrets/{name}/reveal"],
    "POST ops/{app_}/settings": ["GET ops/apps/{app_}/deployment/schema", "PUT ops/apps/{app_}/deployment/config"],
    "POST ops/{app_}/manifest": ["GET ops/apps/{app_}/manifest", "PUT ops/apps/{app_}/manifest"],
    "POST ops/{app_}/manifest/yaml": ["PUT ops/apps/{app_}/manifest"],
    "POST ops/{app_}/manifest/reset": ["PUT ops/apps/{app_}/manifest"],
    # Routing
    "GET routing": ["GET routing", "GET menu/routing"],
    "GET routing/upload/{key}": ["GET routing", "GET menu/routing"],
    "GET routing/rule/{key}": ["GET routing/rulesets/{rs_id}", "GET menu/routing"],
    "GET routing/activity": ["GET receipts"],
    "POST routing/activity/again": ["POST receipts/again"],
    "POST routing/workflows": ["PUT routing/workflows"],
    "POST routing/link": ["PUT routing/workflows", "PUT routing/rulesets/{rs_id}"],
    "POST routing/rulesets": ["POST routing/rulesets"],
    "POST routing/readiness": ["POST routing/readiness"],
    "GET routing/rulesets/{rs_id}/label": ["GET routing/rulesets/{rs_id}/label"],
    "POST routing/rulesets/{rs_id}/{action}": ["PUT routing/rulesets/{rs_id}", "PUT routing/rulesets/{rs_id}/label",
                                               "POST routing/rulesets/{rs_id}/{action}/{revision}",
                                               "POST routing/rulesets/{rs_id}/{action}/{revision}/{measurement}",
                                               "POST routing/rulesets/{rs_id}/undo"],
    "POST routing/settings": ["PUT settings/config"],
    # System
    "GET system": ["GET system"],
    # a menu node's page (HMC#613): the node is the tree's node, which hm-menu/1 serves to a client
    "GET settings/{leaf:path}": ["GET menu"],
    "GET system/{leaf:path}": ["GET menu"],
    "POST system/backup": ["POST system/backup"],
    "POST system/certificate": ["GET system/certificate", "POST system/certificate/check",
                                "POST system/certificate/renew"],
    "POST system/certificate/settings": ["PUT settings/config"],
    "POST system/declarations": ["POST declarations/plan", "POST declarations/apply"],
    "POST system/host/{action}": ["POST ops/host/{action}"],
    "POST system/house": ["GET system/house", "POST system/house/{target}", "POST system/house/{target}/{action}"],
    "POST system/exceptions": ["POST system/troubleshoot/run", "POST system/troubleshoot/reports/{fp}/{action}"],
    "POST system/exceptions/settings": ["PUT system/troubleshoot"],
    "POST system/demo": ["GET system/demo", "PUT system/demo", "POST system/demo/{action}"],
    "POST system/modules": ["GET system/modules", "PUT system/modules"],
    "POST system/updates/auto": ["GET system/updates/auto", "PUT system/updates/auto"],
    "POST system/monitoring": ["GET system/monitoring", "PUT system/monitoring"],
    "POST system/offsite": ["GET system/offsite", "PUT system/offsite/gdrive/client",
                            "POST system/offsite/gdrive/client/delete", "POST system/offsite/gdrive/{action}",
                            "POST system/offsite/targets/{kind}/{action}", "PUT system/offsite/schedules/{sid}"],
    "POST system/space": ["GET system/space", "POST system/space/measure",
                          "POST system/space/cleanable/{cls}/clean", "POST system/space/manual/{cls}/{item}/clean"],
    "POST system/space/settings": ["GET system/space/settings/config", "PUT system/space/settings/config"],
    "GET system/radio": ["GET system/radio"],
    "POST system/radio": ["PUT system/radio"],
    "POST system/radio/alarm": ["PUT system/radio/alarm"],
    "GET system/web-access": ["GET system/web-access"],
    "GET system/web-access/{resource}": ["GET system/web-access"],
    "POST system/web-access/{resource}": ["PUT system/web-access/{resource}"],
    "GET system/web-access/adoption": ["GET system/web-access"],
    "POST system/web-access/adoption": ["POST system/web-access/adopt"],
}

EXEMPT = {
    "GET /": "redirects to the home page",
    "GET /_hmc": "redirects to the home page",
    "GET search/index": "the web settings search: names with web addresses, already JSON; a native app searches the menu it reads",
    "GET healthz": "liveness probe, no person",
    "POST ai/run": "the AI gateway (contract 2.19, 2.20): an app's own key, no person; it is a JSON route already",
    "POST ai/embed": "embeddings through the gateway (contract 2.21): an app's own key, no person; a JSON route already",
    "GET version": "public version string; already machine-readable",
    "GET manifest.webmanifest": "browser install metadata",
    "GET sw.js": "browser service worker",
    "GET offline": "browser offline page",
    "GET open/{app_}": "the web bar over a framed product; a native app opens the app itself",
    "GET static/{name}": "the web page's own CSS, JS and icons",
    "GET tiles/{z}/{x}/{y}.png": "map tiles for the web map; a native app draws its own",
    "GET /.well-known/apple-app-site-association": "read by iOS itself, already JSON",
    "GET oidc/.well-known/openid-configuration": "OIDC provider protocol, already JSON",
    "GET oidc/jwks": "OIDC provider protocol, already JSON",
    "GET oidc/authorize": "OIDC provider protocol",
    "POST oidc/token": "OIDC provider protocol, already JSON",
    "GET oidc/userinfo": "OIDC provider protocol, already JSON",
    "POST oidc/userinfo": "OIDC provider protocol, already JSON",
    "GET auth/verify/{app_name}": "Traefik forward-auth, no person",
    "GET app/signin": "the web sign-in hand-off; a native app signs in with POST login",
    "GET links/{link_id}/icon": "an image the tile shows; GET menu carries the link",
    "GET upload/{sid}/thumb": "browser preview of the person's own spooled file; the phone holds it",
    "GET metrics": "Prometheus exposition, LAN only, no person",
    "GET mcp": "MCP protocol endpoint, already an API",
    "POST mcp": "MCP protocol endpoint, already an API",
    "DELETE mcp": "MCP protocol endpoint, already an API",
    "GET admin/refs": "redirects to Settings (moved page)",
    # Before anyone holds a token: the installer has setup/api and setup/restore/api.
    "GET setup": "first-run setup in the browser; headless twin is setup/api",
    "POST setup": "first-run setup in the browser; headless twin is setup/api",
    "POST setup/api": "already the headless JSON setup",
    "GET setup/{step}": "first-run setup in the browser; headless twin is setup/api",
    "POST setup/{step}": "first-run setup in the browser; headless twin is setup/api",
    "POST setup/{step}/skip": "first-run setup in the browser; headless twin is setup/api",
    "GET setup/restore": "restore in the browser; headless twin is setup/restore/api",
    "POST setup/restore": "restore in the browser; headless twin is setup/restore/api",
    "POST setup/restore/api": "already the headless JSON restore",
    "GET recover": "recovery code sign-in, before any session or token exists",
    "POST recover": "recovery code sign-in, before any session or token exists",
}

# Empty since HMC#554 closed. A web route added before its JSON twin goes here, with its area,
# rather than into EXEMPT.
GAPS: dict[str, str] = {}


def test_every_web_route_is_classified():
    web, _ = _routes()
    tables = [set(COVERED), set(EXEMPT), set(GAPS)]
    missing = sorted(web - set().union(*tables))
    assert not missing, f"web routes with no JSON twin, exemption or gap entry: {missing}"
    both = sorted((tables[0] & tables[1]) | (tables[0] & tables[2]) | (tables[1] & tables[2]))
    assert not both, f"in more than one table: {both}"


def test_no_stale_entries():
    web, _ = _routes()
    stale = sorted((set(COVERED) | set(EXEMPT) | set(GAPS)) - web)
    assert not stale, f"entries for web routes that no longer exist: {stale}"


def test_mapped_json_routes_exist():
    _, api = _routes()
    gone = sorted({j for js in COVERED.values() for j in js} - api)
    assert not gone, f"COVERED names JSON routes that do not exist: {gone}"

