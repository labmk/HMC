"""TVs in developer mode (HMC#673): add with the TV's key, install, pair and launch over SSH.

No TV: the key server and SSH are replaced; the key is generated here, never a real TV's.
"""
import json
import os

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import config, webos
from conftest import login

PASS = "A1B2C3"


@pytest.fixture
def tv(monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", os.urandom(32))
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                          serialization.BestAvailableEncryption(PASS.encode()))
    monkeypatch.setattr(webos, "_fetch_key", lambda host: pem)
    calls = []

    def ssh(argv, data=None, timeout=60):
        cmd = argv[-1]
        calls.append({"argv": argv, "cmd": cmd, "data": data,
                      "key": open(argv[argv.index("-i") + 1]).read() if "-i" in argv else None})
        if "listApps" in cmd:
            return 0, json.dumps({"returnValue": True, "apps": [{"id": webos.APP_ID}]})
        return 0, '{"returnValue": true}'
    monkeypatch.setattr(webos, "_ssh", ssh)
    monkeypatch.setattr(webos, "WAIT", 1)
    return calls


IPK = b"!<arch>\ndebian-binary   invented package"


def test_add_install_pair_and_launch(admin, tv):
    assert admin.post("/_hmc/api/tvs", json={"name": "Living room", "host": "8.8.8.8", "passphrase": PASS}).status_code == 400
    assert admin.post("/_hmc/api/tvs", json={"name": "Living room", "host": "192.168.15.80",
                                              "passphrase": "WRONG1"}).status_code == 400
    t = admin.post("/_hmc/api/tvs", json={"name": "Living room", "host": "192.168.15.80", "passphrase": PASS.lower()})
    assert t.status_code == 201, t.text
    tid = t.json()["id"]
    assert admin.post(f"/_hmc/api/tvs/{tid}/install").status_code == 409             # no package yet
    assert admin.put("/_hmc/api/tvs/package", content=b"PK not an ipk").status_code == 400
    assert admin.put("/_hmc/api/tvs/package", content=IPK).json()["size"] == len(IPK)
    r = admin.post(f"/_hmc/api/tvs/{tid}/install")
    assert r.status_code == 200 and r.json()["step"] == "installed", r.text
    copy, inst = tv[0], tv[1]
    assert (copy["cmd"], copy["data"]) == (f"cat > {webos.TEMP}", IPK)
    assert copy["key"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert "-p" in copy["argv"] and "prisoner@192.168.15.80" in copy["argv"]
    assert "appInstallService/dev/install" in inst["cmd"] and webos.APP_ID in inst["cmd"]
    launch = tv[-1]
    params = json.loads(launch["data"])
    assert params["id"] == webos.APP_ID and params["params"]["hmc"] == config.ORIGIN
    token = params["params"]["token"]
    assert token.startswith("hmd_") and not any(token in " ".join(c["argv"]) for c in tv)
    at = login(admin)["access_token"]
    admin.cookies.clear()
    H = {"Authorization": f"Bearer {token}"}
    assert admin.get("/_hmc/api/widgets", headers=H).json()["surface"] == "room"
    assert [t["result"] for t in admin.get("/_hmc/api/tvs", headers={"Authorization": f"Bearer {at}"}).json()["tvs"]] == ["installed"]
    assert admin.delete(f"/_hmc/api/tvs/{tid}", headers={"Authorization": f"Bearer {at}"}).status_code == 204
    assert admin.get("/_hmc/api/widgets", headers=H).status_code == 401              # its device went with it


def test_a_failed_copy_is_reported_and_pairs_nothing(admin, tv, monkeypatch):
    tid = admin.post("/_hmc/api/tvs", json={"name": "Bedroom", "host": "192.168.15.81", "passphrase": PASS}).json()["id"]
    admin.put("/_hmc/api/tvs/package", content=IPK)
    monkeypatch.setattr(webos, "_ssh", lambda argv, data=None, timeout=60: (255, "Connection refused"))
    r = admin.post(f"/_hmc/api/tvs/{tid}/install")
    assert r.status_code == 502 and "copy failed" in r.json()["step"]
    assert admin.get("/_hmc/api/tvs").json()["tvs"][0]["device"] is None
    assert admin.get("/_hmc/api/devices").json()["devices"] == []


def test_without_a_secrets_key_a_tv_is_not_added(admin, tv, monkeypatch):
    monkeypatch.setattr(config, "SECRETS_KEY", None)
    r = admin.post("/_hmc/api/tvs", json={"name": "x", "host": "192.168.15.82", "passphrase": PASS})
    assert r.status_code == 409


def test_the_system_page_adds_installs_and_removes(admin, tv):
    page = admin.get("/_hmc/system/tvs")
    assert page.status_code == 200 and "Add a TV" in page.text
    r = admin.post("/_hmc/admin/tvs", data={"name": "Hall", "host": "192.168.15.83", "passphrase": PASS})
    assert r.status_code == 200 and "Hall added." in r.text
    r = admin.post("/_hmc/admin/tvs/package", files={"file": ("hmtv.ipk", IPK)})
    assert "HMTv package kept." in r.text
    tid = admin.get("/_hmc/api/tvs").json()["tvs"][0]["id"]
    assert "HMTv installed and started." in admin.post(f"/_hmc/admin/tvs/{tid}/install").text
    assert "TV removed." in admin.post(f"/_hmc/admin/tvs/{tid}/remove").text
    assert admin.post(f"/_hmc/admin/tvs/{tid}/reboot").status_code == 404
