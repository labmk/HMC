"""Contract 2.35 push (app/push.py): who gets a message, once, and a token that never leaves."""
import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import attention, backup, config, db, push
from conftest import ADMIN

I1, I2 = "0f8b3c1e-5a2d-4e7f-9b60-1c2d3e4f5a6b", "7d1e9a42-3b6c-4f80-a5d7-9e8f7a6b5c4d"
T1, T2 = "a1" * 32, "b2" * 32
NOW = time.time()


def pem():
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def cred(**kw):
    return {"key": pem(), "key_id": "ABCDE12345", "team_id": "TEAM123456", "topic": "com.example.app", **kw}


class Apple:
    """What Apple was sent, and what it answers."""
    def __init__(self):
        self.got, self.answer = [], (200, "")

    def __call__(self, env, token, payload, headers):
        self.got.append((env, token, payload, headers))
        return self.answer


@pytest.fixture
def items(monkeypatch):
    found = []
    monkeypatch.setattr(attention, "tick", lambda now=None: None)
    monkeypatch.setattr(push, "tick", lambda now=None: None)
    monkeypatch.setattr(attention, "items", lambda con, now=None: [dict(i) for i in found])
    monkeypatch.setattr(backup, "LAST_ERROR", None)
    monkeypatch.setattr(push, "_SAID", {"why": None})
    for name in ("HMC_ATTENTION_HOUR_MAX", "HMC_ATTENTION_QUIET"):
        monkeypatch.delenv(name, raising=False)
    return found


def item(key="health:demo", severity="yellow", **kw):
    return {"key": key, "severity": severity, "text": "HMdemo is failing", "href": "/", "subject": "HMdemo",
            "status": "Health check failing", "reason": "No answer.", "ack": None, **kw}


def user(con, handle=ADMIN):
    return con.execute("SELECT * FROM users WHERE handle=?", (handle,)).fetchone()


def body(token=T1, name="Phone", **kw):
    return {"platform": "apns", "token": token, "environment": "production", "name": name, **kw}


@pytest.fixture
def con(admin, items):
    push.save(cred())
    c = db.connect()
    yield c
    c.close()


def test_routes_and_token_never_answered(admin, items, caplog):
    assert admin.get("/_hmc/api/push").json() == {"platforms": [], "installations": []}
    assert admin.put(f"/_hmc/api/push/{I1}", json=body()).status_code == 409
    push.save(cred())
    r = admin.put(f"/_hmc/api/push/{I1}", json=body())
    assert r.status_code == 200 and r.json()["kinds"] == ["attention"] and T1 not in r.text
    got = admin.get("/_hmc/api/push")
    assert got.json()["platforms"] == ["apns"] and [i["id"] for i in got.json()["installations"]] == [I1]
    assert T1 not in got.text and T1 not in admin.get("/_hmc/api/audit/events").text and T1 not in caplog.text
    for bad in (body(token="x"), body(name=""), body(environment="beta"), body(platform="fcm"), {**body(), "more": "1"}, []):
        assert admin.put(f"/_hmc/api/push/{I2}", json=bad).status_code == 400
    assert admin.put("/_hmc/api/push/nope", json=body()).status_code == 400
    assert admin.delete(f"/_hmc/api/push/{I1}").status_code == 204 == admin.delete(f"/_hmc/api/push/{I1}").status_code
    assert admin.get("/_hmc/api/push").json()["installations"] == []


def test_new_item_once_and_what_was_open_is_not_news(con, items):
    apple = Apple()
    items.append(item("health:old"))
    assert push.register(con, user(con), I1, body(), NOW)[0] == 200
    assert push.run(con, NOW + 1, apple) == []
    items.append(item())
    assert push.run(con, NOW + 30, apple) == [("health:demo", I1)]
    assert push.run(con, NOW + 60, apple) == []
    env, token, payload, headers = apple.got[0]
    assert (env, token, payload["hm"]) == ("production", T1, {"kind": "attention", "key": "health:demo"})
    assert payload["aps"]["alert"] == {"title": "HMdemo", "body": "Health check failing. No answer"}
    assert len(headers["apns-collapse-id"]) <= 64
    items[1]["severity"] = "red"
    assert push.run(con, NOW + 90, apple) == [("health:demo", I1)]        # a rise to red is sent again
    # a renewal keeps what was already open closed to it
    assert push.register(con, user(con), I1, body(T2), NOW + 100)[0] == 200
    assert push.run(con, NOW + 120, apple) == []


def test_a_short_absence_is_the_same_occurrence(con, items):
    apple = Apple()
    push.register(con, user(con), I1, body(), NOW)
    items.append(item())
    assert push.run(con, NOW + 30, apple)
    kept = items.pop()
    push.run(con, NOW + 60, apple)
    items.append(kept)
    assert push.run(con, NOW + 120, apple) == []            # HMC restarted
    items.clear()
    push.run(con, NOW + 150, apple)
    items.append(kept)
    assert push.run(con, NOW + 150 + push.AWAY + 1, apple) == [("health:demo", I1)]


def test_acknowledged_quiet_and_hourly_limit(con, items, monkeypatch):
    apple = Apple()
    push.register(con, user(con), I1, body(), NOW)
    items.append(item("health:a", ack={"by": ADMIN}))
    assert push.run(con, NOW + 30, apple) == []
    items[:] = [item("health:b")]
    monkeypatch.setattr(push.hmcset, "quiet_now", lambda now=None: True)
    assert push.run(con, NOW + 60, apple) == []
    monkeypatch.setattr(push.hmcset, "quiet_now", lambda now=None: False)
    assert push.run(con, NOW + 90, apple) == [("health:b", I1)]
    monkeypatch.setenv("HMC_ATTENTION_HOUR_MAX", "2")
    items[:] = [item(f"health:{x}") for x in "cde"]
    assert len(push.run(con, NOW + 120, apple)) == 1
    assert push.run(con, NOW + 150, apple) == []
    assert len(push.run(con, NOW + 3800, apple)) == 2


def test_a_refused_token_goes_and_an_outage_is_tried_again(con, items):
    apple = Apple()
    push.register(con, user(con), I1, body(), NOW)
    items.append(item())
    apple.answer = (503, "ServiceUnavailable")
    assert push.run(con, NOW + 30, apple) == []
    apple.answer = (200, "")
    assert push.run(con, NOW + 60, apple) == [("health:demo", I1)]
    items.append(item("health:two"))
    apple.answer = (410, "Unregistered")
    assert push.run(con, NOW + 90, apple) == []
    assert push.listed(con, ADMIN, NOW + 90)["installations"] == []


def test_only_administrators_and_a_token_moves(con, items):
    from app import accounts
    apple = Apple()
    accounts.create(con, ADMIN, "anna", "Anna", "harbor lantern pebble orchard")
    push.register(con, user(con), I1, body(), NOW)
    st, out = push.register(con, user(con, "anna"), I2, body(), NOW)       # the same phone, another person
    assert (st, out["kinds"]) == (200, [])
    assert push.listed(con, ADMIN, NOW)["installations"] == []
    items.append(item())
    assert push.run(con, NOW + 30, apple) == [] and apple.got == []
    push.remove(con, ADMIN, I2)
    assert len(push.listed(con, "anna", NOW)["installations"]) == 1
    accounts.set_passphrase(con, ADMIN, "anna", "another long passphrase here")
    assert push.listed(con, "anna", NOW)["installations"] == []
    push.register(con, user(con), I1, body(), NOW)
    assert push.listed(con, ADMIN, NOW + push.KEEP + 1)["installations"] == []


def test_key_is_write_only_and_kept_only_when_apple_takes_it(admin, items, monkeypatch):
    c = cred()
    answer = {"v": (403, "InvalidProviderToken")}
    monkeypatch.setattr(push, "_post_one", lambda *a, **k: answer["v"])
    r = admin.post("/_hmc/admin/push", data=c)
    assert r.status_code == 400 and "InvalidProviderToken" in r.text and push.credential() is None
    assert c["key"].splitlines()[1] not in r.text and c["key_id"] in r.text
    answer["v"] = (400, "BadDeviceToken")
    assert admin.post("/_hmc/admin/push", data=c).status_code == 200
    assert (config.DATA / "keys" / "push-apns.json").stat().st_mode & 0o777 == 0o600
    secret = c["key"].splitlines()[1]
    for path in ("/_hmc/api/settings/push", "/_hmc/settings/alarms", "/_hmc/api/audit/events"):
        r = admin.get(path)
        assert r.status_code == 200 and secret not in r.text, path
    assert admin.get("/_hmc/api/settings/push").json()["key_id"] == "ABCDE12345"
    # an empty key keeps the stored one; a text that is no key is refused without being echoed
    assert admin.put("/_hmc/api/settings/push", json={**c, "key": "", "topic": "com.example.two"}).json()["topic"] == "com.example.two"
    r = admin.put("/_hmc/api/settings/push", json={**c, "key": "SECRET-TEXT"})
    assert r.status_code == 400 and "SECRET-TEXT" not in r.text
    assert admin.post("/_hmc/api/settings/push/test").status_code == 409
    admin.put(f"/_hmc/api/push/{I1}", json=body())
    monkeypatch.setattr(push, "_post_one", lambda *a, **k: (200, ""))
    assert admin.post("/_hmc/admin/push/test").status_code == 200
    assert admin.post("/_hmc/admin/push/remove").status_code == 200 and push.credential() is None


def test_provider_token_is_es256_and_reused(items):
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    c = cred()
    t = push._jwt(c, NOW)
    head, claims, sig = (base64.urlsafe_b64decode(x + "==") for x in t.split("."))
    assert json.loads(head) == {"alg": "ES256", "kid": c["key_id"]} and json.loads(claims)["iss"] == c["team_id"]
    key = serialization.load_pem_private_key(c["key"].encode(), None).public_key()
    key.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
               t.rpartition(".")[0].encode(), ec.ECDSA(hashes.SHA256()))
    assert push._jwt(c, NOW + 60) == t != push._jwt(c, NOW + push.JWT_FOR + 1)
