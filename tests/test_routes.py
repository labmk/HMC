"""Route inventory (hmkit security.md, the publication pass): every route not on
the allowlist refuses a stranger. Walks the router, not a sample."""
from app import web


def test_retired_native_settings_menu_routes_return_not_found(admin):
    for path in ("", "/apps/hmc", "/catalogue", "/catalogue/hmtree"):
        assert admin.get(f"/_hmc/api/menu{path}", follow_redirects=False).status_code == 404


def test_every_route_outside_the_allowlist_refuses_a_stranger(client):
    from conftest import setup_admin
    setup_admin(client)
    client.cookies.clear()
    seen = 0
    for route in web.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/") or path in web.ALLOW_ANON or path.startswith("/_hmc/static/"):
            continue
        concrete = path.replace("{handle}", "mikolas").replace("{app_}", "hmtrip")
        for method in route.methods - {"HEAD"}:
            r = client.request(method, concrete, follow_redirects=False)
            ok = r.status_code in (401, 404) or (r.status_code == 303 and
                                                 r.headers["location"].startswith("/_hmc/login"))
            assert ok, (method, path, r.status_code)
            seen += 1
    assert seen >= 15
