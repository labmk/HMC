"""S7a Part A: the third-party catalogue entries (catalogue/*.yaml, docs/architecture.md)."""
import copy
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from app import catalogue as C, iconset  # noqa: E402

VALUES = {"tz": "Europe/Berlin", "origin": "https://hmc.example.org", "zone": "example.org",
          "public": "https://app.example.org", "lan": "http://10.0.0.2:9898",
          "hmc": "http://10.0.0.2:8144", "root": ""}


def _allow(m, app="x"):
    """The operator's allowlist as it must read before this manifest installs: its
    registry, host network or rootful, and the host grant (S7a D4) exactly as the entry asks."""
    host = m["image"].split("/", 1)[0] + "/"
    h = m.get("host") or {}
    grant = {"paths": {x["path"]: "ro" if x["readonly"] else "rw" for x in h.get("paths", [])},
             "devices": h.get("devices", []),
             "capabilities": [c for c in m.get("capabilities", []) if c in A.HOST_CAPABILITIES],
             **({"podman_socket": True} if h.get("podman_socket") else {})}
    return {**A.DEFAULT_ALLOW, "registries": [host], "host_network": ["*"], "rootful": ["*"],
            "host": {app: grant} if h else {}}


def test_every_entry_loads():
    got = C.entries()
    assert {"grafana", "vaultwarden", "resilio", "unifi", "ollama", "tvblock",
            "zerobyte", "forgejo"} <= set(got)


@pytest.mark.parametrize("product", sorted(C.entries()))
def test_every_manifest_passes_the_agent(product, monkeypatch):
    monkeypatch.setattr(A, "pwd", type("P", (), {"getpwnam": staticmethod(
        lambda u: type("U", (), {"pw_uid": 10145}))}))
    for a in C.entries()[product]["apps"]:
        m = C.fill(a["manifest"], VALUES)
        v = A.validate(a["name"], m, _allow(m, a["name"]))
        y = A.render({"root": "/srv"}, a["name"], v)
        assert m["image"] in y and "{" not in "".join(v["env"].values())


def test_house_values_match_what_runs():
    # A redeploy must land on the names HMC already manages (app_ops), or it is a second copy.
    e = C.entries()
    assert [a["name"] for a in e["vaultwarden"]["apps"]] == ["ward"]
    assert [a["name"] for a in e["ollama"]["apps"]] == ["ai"]
    assert [a["name"] for a in e["unifi"]["apps"]] == ["wifidb", "wifi"]
    assert [a["name"] for a in e["grafana"]["apps"]] == ["prometheus", "blackbox", "grafana"]


def test_forgejo_keeps_its_own_host_and_sign_in():
    """HMC#317: deployed, on its own host (every remote and image names the forge), with its own
    login: the catalogue's OIDC client is for an app under HMC's origin."""
    f = C.entries()["forgejo"]
    (a,) = f["apps"]
    assert f["deploy"] is True and f["signin"]["kind"] == "own" and C.tier(f) == "deploy"
    assert a["name"] == "forge" and a["path"] is False and a["port"] == 3300
    env = C.fill(a["manifest"], VALUES)["env"]
    assert env["FORGEJO__SERVER__ROOT_URL"] == f"https://forge.{VALUES['zone']}/"


def test_services_without_ui_have_no_tile():
    e = C.entries()
    assert e["ollama"]["tile"] is False and e["tvblock"]["tile"] is False


def test_zerobyte_needs_the_operators_host_grant():
    """S7a D4: no longer blocked, but the agent still refuses it without the grant, and the
    grant is the hand pod's: the host root read-only, the repository and restore writable."""
    (a,) = C.entries()["zerobyte"]["apps"]
    assert C.entries()["zerobyte"]["blocked_by"] is None and a["name"] == "bckp"
    m = C.fill(a["manifest"], VALUES)
    no_grant = {**_allow(m, "bckp"), "host": {}}
    with pytest.raises(A.Refused, match="no host grant"):
        A.validate("bckp", m, no_grant)
    g = _allow(m, "bckp")["host"]["bckp"]
    assert g == {"paths": {"/": "ro", "/data/backups": "rw", "/data/restore": "rw"},
                 "devices": ["/dev/fuse"],
                 "capabilities": ["DAC_READ_SEARCH", "FSETID", "SETFCAP", "SYS_ADMIN"]}
    assert m["env"]["TRUSTED_ORIGINS"] == VALUES["lan"]


GOOD = {"product": "demo", "title": "Demo", "summary": "s", "tile": True, "deploy": True,
        "signin": {"kind": "own"}, "people": "onoff", "cannot": ["x"], "blocked_by": None,
        "apps": [{"name": "demo", "health": "/", "path": True, "port": 80,
                  "manifest": {"image": "docker.io/x/demo:1.0", "env": {"TZ": "{tz}"}}}]}


OIDC = {"kind": "oidc", "redirect": "/cb", "client_id": "CID", "client_secret": "CSEC"}


def test_a_good_entry_has_no_errors():
    assert C.entry_errors(GOOD, "demo") == []
    d = copy.deepcopy(GOOD)
    d["signin"] = OIDC
    d["apps"][0]["manifest"]["secrets"] = ["CID", "CSEC", "OTHER"]
    assert C.entry_errors(d, "demo") == []
    d["signin"] = {**OIDC, "pkce": False}     # a product that cannot send PKCE (Files)
    assert C.entry_errors(d, "demo") == []


@pytest.mark.parametrize("change,needle", [
    (lambda d: d.update(product="other"), "file's name"),
    (lambda d: d.update(extra=1), "unknown key"),
    (lambda d: d.pop("cannot"), "required"),
    (lambda d: d.update(cannot=[]), "at least one sentence"),
    (lambda d: d.update(signin={"kind": "oidc"}), "takes exactly"),
    (lambda d: d.update(signin={"kind": "oidc", "redirect": "cb"}), "a path on the product"),
    (lambda d: d.update(signin={"kind": "saml"}), "one of"),
    (lambda d: d.update(signin={**OIDC, "pkce": True}), "false, or left out"),
    (lambda d: d.update(signin={"kind": "header", "header": "X", "pkce": False}), "takes exactly"),
    (lambda d: d.update(people="none"), "no tile"),
    (lambda d: d.update(deploy=False), "deploys nothing"),
    (lambda d: d.update(apps=[]), "at least one app"),
    (lambda d: d["apps"][0]["manifest"].update(image="docker.io/x/demo:latest"), "never latest"),
    (lambda d: d["apps"][0]["manifest"].update(image="docker.io/x/demo"), "never latest"),
    (lambda d: d["apps"][0]["manifest"]["env"].update(A="{secret}"), "unknown placeholder"),
    (lambda d: d["apps"][0].update(port=None), "needs a port"),
    (lambda d: d["apps"][0].update(line=1.0), "line: a quoted"),
    (lambda d: d["apps"][0].update(line="2.0"), "the pinned tag is in"),
    (lambda d: d["apps"].append(copy.deepcopy(d["apps"][0])), "each name once"),
    (lambda d: d["apps"][0].update(name="demo-db"), "letters and digits"),
    (lambda d: d["apps"][0].update(path="yes"), "path: true or false"),
    (lambda d: (d["apps"][0].update(path=False), d["apps"][0]["manifest"]["env"].update(U="{public}")),
     "needs path: true"),
    (lambda d: d.update(signin=OIDC), "lists client_id and client_secret"),
    (lambda d: d.update(signin={**OIDC, "client_id": None}), "name two of the app's secrets"),
    (lambda d: (d.update(signin={"kind": "header", "header": "X-User"}), d["apps"][0].update(path=False)),
     "needs an app with path: true"),
    (lambda d: d["apps"][0].update(admin_page="/admin"), "{public}, {lan}, {lans} or {own}"),
    (lambda d: d["apps"][0].update(admin_page="{lan}/../x"), "{public}, {lan}, {lans} or {own}"),
    (lambda d: (d["apps"][0].update(path=False), d["apps"][0].update(admin_page="{public}/admin")),
     "{public} needs path: true"),
    (lambda d: (d["apps"][0].update(port=None), d["apps"][0].update(admin_page="{lan}/")), "it needs a port"),
])
def test_bad_entries_are_named(change, needle):
    d = copy.deepcopy(GOOD)
    change(d)
    assert any(needle in e for e in C.entry_errors(d, "demo")), C.entry_errors(d, "demo")


def test_fill_replaces_or_refuses():
    m = {"env": {"A": "{origin}/x", "B": ["{tz}"]}, "n": 3}
    assert C.fill(m, VALUES) == {"env": {"A": "https://hmc.example.org/x", "B": ["Europe/Berlin"]}, "n": 3}
    with pytest.raises(ValueError, match="public"):
        C.fill({"e": "{public}"}, {"tz": "UTC"})


def test_agent_args_reach_the_pod():
    v = A.validate("prometheus", {"image": "localhost/p:1", "args": ["--a", "--b=1"]}, A.DEFAULT_ALLOW)
    assert v["args"] == ["--a", "--b=1"]
    assert '- "--b=1"' in A.render({"root": "/srv"}, "prometheus", v)
    assert "args" not in A.render({"root": "/srv"}, "p", A.validate("p", {"image": "localhost/p:1"},
                                                                   A.DEFAULT_ALLOW))
    with pytest.raises(A.Refused, match="args"):
        A.validate("p", {"image": "localhost/p:1", "args": [""]}, A.DEFAULT_ALLOW)
    with pytest.raises(A.Refused, match="args"):
        A.validate("p", {"image": "localhost/p:1", "args": ["x"] * 17}, A.DEFAULT_ALLOW)


# ------------------------------------------------------------ S7a D4a shipped grants
def test_shipped_grants_are_the_catalogues():
    """agent/grants.json is what the deployable catalogue needs, exactly: a new entry, a new
    image repository or a changed host grant updates it in the same PR. Regenerate with
    python3 -c 'import json; from app import catalogue as C; print(json.dumps(C.grants(), indent=2))'"""
    shipped = json.loads((AGENT / "grants.json").read_text())
    assert shipped == C.grants()
    assert C.HOST_CAPABILITIES == A.HOST_CAPABILITIES


@pytest.mark.parametrize("product", sorted(p for p, d in C.entries().items() if d.get("deploy")))
def test_every_entry_installs_on_a_fresh_host(product, monkeypatch):
    """The installer's first allow.json plus the shipped grants, no "*" and no root edit."""
    monkeypatch.setattr(A, "GRANTS", AGENT / "grants.json")
    fresh = {**A.DEFAULT_ALLOW, "registries": ["forge.example.org/"],
             "middlewares": ["intranet", "hmc-edge"], "postgres_image": "docker.io/library/postgres"}
    for a in C.entries()[product]["apps"]:
        A.validate(a["name"], C.fill(a["manifest"], VALUES), A.effective(fresh))
        # an hmc-install host: HMC fills {root} with its HMC_HOST_ROOT, the agent its grants
        A.validate(a["name"], C.fill(a["manifest"], {**VALUES, "root": "/srv/hm"}),
                   A.effective(fresh, "/srv/hm"))


def test_an_app_that_asks_the_origin_resolves_it_to_this_host(monkeypatch):
    """ward, 2026-10-11: Vaultwarden's OIDC discovery asks {origin} from a bridge pod."""
    monkeypatch.setattr(C.config, "ORIGIN", "https://hmc.example.org")
    monkeypatch.setattr(C.cloudflare, "default_zone", lambda: "example.org")
    monkeypatch.setattr(C.hmcset, "get", lambda k: "10.0.0.2")
    e = C.entries()
    assert C.app_manifest(e["vaultwarden"]["apps"][0], "Europe/Berlin")["host_names"] == ["hmc.example.org"]
    grafana = next(a for a in e["grafana"]["apps"] if a["name"] == "grafana")
    assert "host_names" not in C.app_manifest(grafana, "Europe/Berlin")      # host network
    assert "host_names" not in C.app_manifest(e["ollama"]["apps"][0], "Europe/Berlin")


def test_exporter_entries_render_what_the_host_rows_need(monkeypatch):
    """HMC#231: node-exporter reads the host root on the host's network; podman-exporter holds
    the apps' user's podman socket, as that user (uid 0 inside its rootless pod)."""
    monkeypatch.setattr(A, "pwd", type("P", (), {"getpwnam": staticmethod(
        lambda u: type("U", (), {"pw_uid": 10145}))}))
    e = C.entries()
    node, pod = e["node-exporter"]["apps"][0], e["podman-exporter"]["apps"][0]
    assert (node["scrape"], node["port"], pod["scrape"], pod["port"]) == ("/metrics", 9100, "/metrics", 9882)
    def pod_of(a, cfg):
        m = C.fill(a["manifest"], VALUES)
        y = A.render(cfg, a["name"], A.validate(a["name"], m, _allow(m, a["name"])))
        return m, yaml.safe_load(y.split("\n", 1)[1])["spec"]
    _, spec = pod_of(node, {"root": "/srv"})
    c = spec["containers"][0]
    assert spec["hostNetwork"] and "--path.rootfs=/host/root" in c["args"]
    assert {"name": "host-1", "mountPath": "/host/root", "readOnly": True} in c["volumeMounts"]
    m, spec = pod_of(pod, {"root": "/srv", "rootless_user": "hmapps"})
    c = spec["containers"][0]
    assert c["securityContext"]["runAsUser"] == 0
    assert c["securityContext"]["seLinuxOptions"] == {"type": "spc_t"}
    assert "seLinuxOptions" not in pod_of(node, {"root": "/srv"})[1]["containers"][0]["securityContext"]
    assert {"name": "podman-socket", "mountPath": "/run/podman/podman.sock"} in c["volumeMounts"]
    assert {"name": "podman-socket", "hostPath": {"path": "/run/user/10145/podman/podman.sock",
                                                  "type": "Socket"}} in spec["volumes"]
    # no grant, no socket; and without the socket, no uid 0
    with pytest.raises(A.Refused, match="podman_socket: not in"):
        A.validate(pod["name"], m, {**_allow(m, pod["name"]), "host": {pod["name"]: {"paths": {}}}})
    with pytest.raises(A.Refused, match="run_as must be an integer 1"):
        A.validate(pod["name"], {**m, "host": None}, _allow({**m, "host": None}, pod["name"]))
    assert C.grants()["host"][pod["name"]]["podman_socket"] is True


def test_exporter_scrape_needs_a_port():
    doc = {**C.entries()["node-exporter"]}
    doc["apps"] = [{**doc["apps"][0], "port": None, "health": None}]
    assert any(".scrape:" in x for x in C.entry_errors(doc, "node-exporter"))


def test_third_party_titles_name_the_upstream():
    """Operator, 2026-10-31 (HMC#315): `Name (upstream name)`, so a person sees what it is for
    and which product it is. Files is the exception (HMC#722)."""
    bad = {p: d["title"] for p, d in C.entries().items() if p != "files" and not re.match(r"^.+ \(.+\)$", d["title"])}
    assert bad == {}


def test_every_app_is_drawn_in_every_style_on_a_white_square():
    """hmkit webapp.md §3: each app has both drawings, full-bleed white ground; a sketchy one is ink
    with one colour, or that colour whole. A missing drawing or a second colour is a mistake here."""
    got = C.entries()
    assert got["grafana"]["icon"] == "grafana" and got["vaultwarden"]["icon"] == "vaultwarden"
    assert C.icons()["ward"] == "icon-sketchy-vaultwarden.svg" and "zerobyte" not in C.icons()
    drawn = {f.stem.split("-", 2)[2] for f in (Path(C.config.APP_DIR) / "static").glob("icon-*-*.svg")}
    assert drawn >= (set(C.NAMES) - {"hmedia"}) | {"hmfoto", "hmeme", "hmc"} | {d["icon"] for d in got.values() if "icon" in d}
    for name in drawn:
        for style in iconset.STYLES:
            svg = (Path(C.config.APP_DIR) / "static" / f"icon-{style}-{name}.svg").read_text()
            assert 'viewBox="0 0 512 512"' in svg and '<rect width="512" height="512" fill="#fff"/>' in svg
            if style == "sketchy":
                colours = {c.lower() for c in re.findall(r'#[0-9a-fA-F]{6}\b', svg)} - {"#0b0b0b"}
                assert len(colours) <= 1, f"more than one colour in {name}: {colours}"
    bad = copy.deepcopy(got["grafana"])
    for icon in ("missing", "../icon", "grafana.svg", 3):
        bad["icon"] = icon
        assert any(e.startswith("$.icon") for e in C.entry_errors(bad, "grafana")), icon


def test_an_admin_page_is_an_address_hmc_knows(monkeypatch):
    """deployed products' admin pages are links on HMC, automatically."""
    d = copy.deepcopy(GOOD)
    d["apps"][0]["admin_page"] = "{public}/admin"
    assert C.entry_errors(d, "demo") == []
    a = d["apps"][0]
    assert C.admin_url(a) == C.public(a["name"]) + "/admin"
    lans = {**a, "admin_page": "{lans}/"}
    assert C.admin_url(lans, {"upstream": "http://10.0.0.2:8443/"}) == "https://10.0.0.2:8443/"
    # 2.86.0 built it from ops.upstream, host.containers.internal: no browser resolves that
    assert C.admin_url(lans, {"upstream": "http://host.containers.internal:8443/"}) == ""
    assert C.admin_url(lans, None) == ""
    for host in ("127.0.0.1", "localhost", "[::1]"):
        assert C.admin_url(lans, {"upstream": f"http://{host}:8443/"}) == "", host
    # zerobyte's login keeps a Secure cookie for its own name: the {lan} link never signed in
    monkeypatch.setattr(C.cloudflare, "default_zone", lambda: "example.org")
    own = {**a, "admin_page": "{own}/", "path": False}
    assert C.admin_url(own, None) == "https://hmdemo.example.org/"
    # 2.86.1 hid any host on net.local_hosts, and live that lists homesrv's LAN address
    monkeypatch.setattr(C.hmcset, "local_hosts", lambda: frozenset({"10.0.0.2"}))
    assert C.admin_url(lans, {"upstream": "http://10.0.0.2:8443/"}) == "https://10.0.0.2:8443/"
    pages = {x["name"]: x.get("admin_page") for doc in C.entries().values() for x in doc["apps"]}
    assert pages["ward"] == "{public}/admin" and pages["resilio"] == "{lan}/gui/"
