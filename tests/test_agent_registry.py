"""HMC#735: an image's labels read from its registry, nothing pulled."""
import io
import json
import urllib.error

import pytest

from agent.driver import registry

D = "sha256:" + "a" * 64
CONF = "sha256:" + "b" * 64
AMD = "sha256:" + "c" * 64
LOGIN = "dXNlcjpwYXNz"          # user:pass, synthetic


class Answer(io.BytesIO):
    def __init__(self, doc, headers=None):
        super().__init__(json.dumps(doc).encode())
        self.headers = headers or {}


@pytest.fixture
def web(monkeypatch):
    """A registry that wants a token from `realm`, and what was asked of whom with which login."""
    seen = []
    pages = {"realm": "https://reg.example/token"}

    def urlopen(req, timeout):
        url, auth = req.full_url, req.unredirected_hdrs.get("Authorization", "")
        seen.append((url, auth))
        assert "Authorization" not in req.headers          # a redirect would carry it along
        if "/token?" in url:
            return Answer({"token": "T"})
        if auth != "Bearer T":
            raise urllib.error.HTTPError(url, 401, "", {
                "WWW-Authenticate": f'Bearer realm="{pages["realm"]}",service="reg",scope="repository:o/x:pull"'}, None)
        if url.endswith("/manifests/v1"):
            return Answer({"manifests": [{"digest": D, "platform": {"architecture": "arm64"}},
                                         {"digest": AMD, "platform": {"architecture": "amd64"}}]},
                          {"Docker-Content-Digest": D})
        if url.endswith("/manifests/" + AMD):
            return Answer({"config": {"digest": CONF}})
        if url.endswith("/blobs/" + CONF):
            return Answer({"config": {"Labels": {"hm.deploy": "{}"}}})
        raise urllib.error.HTTPError(url, 404, "", {}, None)
    monkeypatch.setattr(registry.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(registry.platform, "machine", lambda: "x86_64")
    pages["seen"] = seen
    return pages


def test_the_label_of_this_architecture_with_the_login_at_the_registrys_own_realm(web):
    assert registry.labels("reg.example/o/x:v1", LOGIN) == (D, {"hm.deploy": "{}"})
    assert [a for u, a in web["seen"] if "/token?" in u] == [f"Basic {LOGIN}"]


def test_the_login_never_goes_to_another_host(web):
    web["realm"] = "https://auth.elsewhere.example/token"
    registry.labels("reg.example/o/x:v1", LOGIN)
    assert not [1 for _, a in web["seen"] if LOGIN in a]
    web["realm"] = "http://reg.example/token"
    with pytest.raises(registry.Error, match="https"):
        registry.labels("reg.example/o/x:v1", LOGIN)


def test_a_failure_is_an_error_that_names_no_login(web, monkeypatch):
    with pytest.raises(registry.Error, match="404") as e:
        registry.labels("reg.example/o/x:v9", LOGIN)
    assert LOGIN not in str(e.value)
    monkeypatch.setattr(registry, "MOST", 10)
    with pytest.raises(registry.Error, match="too large"):
        registry.labels("reg.example/o/x:v1", LOGIN)


def test_login_of():
    assert registry.login_of({"auths": {"reg.example": {"auth": LOGIN}}}, "reg.example") == LOGIN
    assert registry.login_of({"auths": {"reg.example": {"auth": "not base64\r\n"}}}, "reg.example") == ""
    assert registry.login_of({}, "reg.example") == ""


@pytest.mark.parametrize("index", [True, False])
def test_an_amd64_only_release_is_unavailable_for_arm(web, monkeypatch, index):
    monkeypatch.setattr(registry.platform, "machine", lambda: "aarch64")
    get = registry._get

    def amd64_only(url, *args, **kwargs):
        if url.endswith("/manifests/v1"):
            body = {"manifests": [{"digest": AMD, "platform": {"os": "linux", "architecture": "amd64"}}]}
            return json.dumps(body if index else {"config": {"digest": CONF}}).encode(), {}
        if url.endswith("/blobs/" + CONF):
            return json.dumps({"architecture": "amd64", "os": "linux"}).encode(), {}
        return get(url, *args, **kwargs)

    monkeypatch.setattr(registry, "_get", amd64_only)
    with pytest.raises(registry.UnsupportedPlatform, match="no Linux arm64 image"):
        registry.labels("reg.example/o/x:v1", LOGIN)
