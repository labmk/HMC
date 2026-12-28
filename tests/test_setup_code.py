"""The installer's setup code on /_hmc/setup (docs/architecture.md).

install/hmc-install writes the sha256 of the 16 hex digits to <data>/setup-code
and prints the code once. While that file exists, nobody becomes the first
admin without it; the first admin removes it.
"""
import hashlib

from app import accounts, config
from conftest import ADMIN, ADMIN_PW

CODE = "0a1b-2c3d-4e5f-6789"


def plant():
    (config.DATA / "setup-code").write_text(hashlib.sha256(CODE.replace("-", "").encode()).hexdigest() + "\n")


def post(client, **extra):
    return client.post("/_hmc/setup", data={"handle": ADMIN, "display": "M", "passphrase": ADMIN_PW, **extra},
                       follow_redirects=False)


def test_form_asks_for_the_code_only_when_planted(client):
    assert 'name="code"' not in client.get("/_hmc/setup").text
    plant()
    assert 'name="code"' in client.get("/_hmc/setup").text


def test_missing_or_wrong_code_makes_no_admin(client):
    plant()
    for extra in ({}, {"code": "0a1b-2c3d-4e5f-6780"}, {"code": ""}):
        r = post(client, **extra)
        assert r.status_code == 403
        assert ADMIN_PW in r.text and CODE not in r.text     # answers kept, code never echoed
    assert (config.DATA / "setup-code").exists()
    assert client.get("/_hmc/login", follow_redirects=False).headers["location"] == "/_hmc/setup"


def test_right_code_in_any_case_makes_the_admin_and_is_spent(client):
    plant()
    r = post(client, code="  0A1B 2C3D-4E5F6789 ")
    assert r.status_code == 200 and 'href="/_hmc/login?m=setup"' in r.text
    assert not (config.DATA / "setup-code").exists()
    assert not accounts.setup_code_required()


def test_no_planted_code_is_the_old_first_use(client):
    assert post(client).status_code == 200
