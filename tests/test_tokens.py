import json

from conftest import ROOT
from app import tokens

VEC = json.loads((ROOT / "vendor/hmkit/contract/vectors.json").read_text())


def test_every_vector_reaches_its_verdict():
    for case in VEC["cases"]:
        verdict, _ = tokens.verify(case["token"], VEC["jwks"], VEC["aud"], VEC["now"])
        assert verdict == case["expect"], case["name"]


def test_issued_token_verifies_and_is_identity_only(tmp_path, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "DATA", tmp_path)
    s = tokens.load_signer()
    tok = s.issue("alice", aud="https://hmc.example", now=1000)
    verdict, claims = tokens.verify(tok, s.jwks(), "https://hmc.example", 1000)
    assert verdict == "valid"
    assert set(claims) == {"iss", "aud", "sub", "iat", "exp", "jti"}
    assert claims["exp"] - claims["iat"] == 900
    assert tokens.verify(tok, s.jwks(), "https://other", 1000)[0] == "aud"
    assert tokens.verify(tok, s.jwks(), "https://hmc.example", 1000 + 900 + 31)[0] == "expired"


def test_key_is_made_once_and_private(tmp_path, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "DATA", tmp_path)
    a, b = tokens.load_signer(), tokens.load_signer()
    assert a.kid == b.kid
    assert (tmp_path / "keys/signing.key").stat().st_mode & 0o077 == 0
