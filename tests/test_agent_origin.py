"""HMC#454 (docs/architecture.md): the trust bundle a pod gets on a self-signed install,
origin.status and origin.renew. Certificates are made here with `cryptography`; no network, no
openssl command, no Traefik: the served certificate is the agent's `_served`, replaced."""
import datetime
import json
import ssl
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

HOST = "hmc.example.org"
ALLOW = {"registries": ["localhost/"], "rootful": [], "host_network": [], "middlewares": []}


def cert(host=HOST, issuer=None, days=825):
    """PEM bytes of a certificate for `host`, self-signed unless `issuer` names a CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name)
         .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]) if issuer else name)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=days))
         .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False).sign(key, hashes.SHA256()))
    return c.public_bytes(serialization.Encoding.PEM)


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "traefik_dir": str(tmp_path / "traefik/dynamic")}
    (tmp_path / "traefik/dynamic").mkdir(parents=True)
    (tmp_path / "traefik/certs").mkdir()
    system = tmp_path / "system-cas.pem"
    system.write_text("# system CAs\n")
    monkeypatch.setattr(A, "SYSTEM_CAS", (str(system),))
    monkeypatch.setattr(ssl, "get_default_verify_paths",
                        lambda: type("VP", (), {"cafile": None, "openssl_cafile": None})())
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, ALLOW, drv, {"verb": verb, **req})
    return cfg, call, tmp_path, drv


def man(**kw):
    return A.validate("hmdemo", {"image": "localhost/hmdemo:v1000", "ports": [{"container": 3000, "host": 3500}],
                                 "env": {}, "volumes": [{"name": "data", "mount": "/data"}], **kw}, ALLOW)


def own(root, pem):
    (root / "traefik/certs/origin.crt").write_bytes(pem)


def test_public_host_renders_as_before(env):
    """homesrv: no origin.crt, so a pod with host_names gets no bundle and no env."""
    cfg, _, root, _ = env
    y = A.render(cfg, "hmdemo", man(host_names=[HOST]))
    assert "hmc-trust" not in y and "SSL_CERT_FILE" not in y
    own(root, cert(issuer="Example CA"))           # an origin.crt that is not self-signed: the same
    assert A.render(cfg, "hmdemo", man(host_names=[HOST])) == y


def test_self_signed_host_mounts_the_bundle(env):
    cfg, _, root, _ = env
    own(root, cert())
    y = A.render(cfg, "hmdemo", man(host_names=[HOST], env={"NODE_EXTRA_CA_CERTS": "/own.pem"}))
    assert 'mountPath: "/etc/hmc-trust"' in y and "readOnly: true" in y
    assert f'path: "{root}/data/hmc-trust"' in y
    for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        assert f'name: "{k}"\n          value: "/etc/hmc-trust/ca.pem"' in y
    assert 'value: "/own.pem"' in y                # the manifest's own value wins
    assert "hmc-trust" not in A.render(cfg, "hmdemo", man())    # no host_names: never calls HMC


def test_reserved_volume_name(env):
    with pytest.raises(A.Refused):
        man(volumes=[{"name": "hmc-trust", "mount": "/x"}])


def test_trust_write_and_status(env, monkeypatch):
    cfg, call, root, drv = env
    pem = cert()
    own(root, pem)
    p = A.trust_write(cfg)
    text = p.read_text()
    assert text.startswith("# system CAs\n") and pem.decode().strip() in text
    monkeypatch.setattr(A, "_served", lambda cfg, host: {**A._decode(pem), "public": False})
    out = call("origin.status", host=HOST)["out"]
    assert out["managed"] and out["served"]["own"] and not out["served"]["public"]
    assert out["own"]["names"] == [HOST] and out["own"]["not_after"] > 0
    assert out["trust"] == {"present": True, "current": True}
    own(root, cert())                               # renewed elsewhere: the bundle is stale
    assert call("origin.status", host=HOST)["out"]["trust"]["current"] is False


def test_status_without_traefik(env, monkeypatch):
    cfg, call, root, drv = env

    def refused(cfg, host):
        raise ConnectionRefusedError("refused")
    monkeypatch.setattr(A, "_served", refused)
    out = call("origin.status", host=HOST)["out"]
    assert out["served"] is None and "refused" in out["error"] and not out["managed"] and out["own"] is None
    assert call("origin.status", host="not a host")["ok"] is False


def test_renew(env, monkeypatch):
    cfg, call, root, drv = env
    old = cert()
    own(root, old)
    (root / "traefik/certs/origin.key").write_text("old key")
    new = cert()

    def make(host, crt, key):
        assert host == HOST
        crt.write_bytes(new)
        key.write_text("new key")
    monkeypatch.setattr(A, "_make_origin", make)
    monkeypatch.setattr(A, "_served", lambda cfg, host: {**A._decode(new), "public": False})
    for app, names in (("hmcrunchy", [HOST]), ("hmdemo", [])):
        st = root / "cnfg/pods/hmc-agent" / app
        st.mkdir(parents=True)
        (st / "current.json").write_text(json.dumps({"host_names": names, "rootful": False}))
    out = call("origin.renew", host=HOST)
    assert out["ok"], out
    assert out["out"]["renewed"] and out["out"]["served"]
    # a running process keeps the TLS context it built: only the pods that mount the bundle restart
    assert out["out"]["restarted"] == ["hmcrunchy"] and ("restart", "hmcrunchy", False) in drv.calls
    certs = root / "traefik/certs"
    assert (certs / "origin.crt").read_bytes() == new and (certs / "origin.crt.previous").read_bytes() == old
    assert (certs / "origin.key").read_text() == "new key" and (certs / "origin.key.previous").read_text() == "old key"
    assert oct((certs / "origin.key").stat().st_mode & 0o777) == "0o600"
    assert (root / "traefik/dynamic/hmc-origin.yml").read_text().startswith(A.MARKER)
    assert new.decode().strip() in (root / "data/hmc-trust/ca.pem").read_text()


def test_renew_refusals(env):
    cfg, call, root, drv = env
    assert "not HMC's" in call("origin.renew", host=HOST)["error"]
    own(root, cert(issuer="Example CA"))
    assert "not self-signed" in call("origin.renew", host=HOST)["error"]
    own(root, cert())
    assert "not other.example.org" in call("origin.renew", host="other.example.org")["error"]
    own(root, cert())
    (root / "traefik/dynamic/hmc-origin.yml").write_text("hand\n")
    assert "not the agent's" in call("origin.renew", host=HOST)["error"]
