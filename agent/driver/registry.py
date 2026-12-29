"""An image's labels from its registry, without a pull (HMC#735): the manifest, then the config blob
it names, a few kB each. Stdlib only. The login is the caller's; it goes to the registry's own host
and nowhere else, and never into an error."""
import base64
import json
import platform
import re
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 15
MOST = 4 * 1024 * 1024          # a config blob holds the image's history and labels, not its files
INDEX = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
ARCH = {"x86_64": "amd64", "aarch64": "arm64"}
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class Error(RuntimeError):
    pass


class UnsupportedPlatform(Error):
    pass


def architecture() -> str:
    machine = platform.machine()
    return ARCH.get(machine, machine)


def _get(url: str, auth: str = "", accept: str = "") -> tuple[bytes, dict]:
    req = urllib.request.Request(url, headers={"Accept": accept} if accept else {})
    if auth:
        req.add_unredirected_header("Authorization", auth)     # a blob may redirect to a storage host
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        body = r.read(MOST + 1)
        if len(body) > MOST:
            raise Error("the registry's answer is too large")
        return body, dict(r.headers)


def _token(challenge: str, host: str, login: str) -> str:
    """The Authorization a 401 asks for: Basic as it is, Bearer from the realm the registry names."""
    if challenge.lower().startswith("basic"):
        return f"Basic {login}" if login else ""
    ask = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = urllib.parse.urlsplit(ask.get("realm", ""))
    if realm.scheme != "https":
        raise Error("the registry names no https token address")
    query = urllib.parse.urlencode({k: ask[k] for k in ("service", "scope") if k in ask})
    body, _ = _get(f"{ask['realm']}?{query}", f"Basic {login}" if login and realm.netloc == host else "")
    doc = json.loads(body)
    return f"Bearer {doc.get('token') or doc.get('access_token') or ''}"


def login_of(auths: dict, host: str) -> str:
    """The base64 user:password of `host` in a containers auth.json, or ""."""
    raw = ((auths.get("auths") or {}).get(host) or {}).get("auth") or ""
    try:
        base64.b64decode(raw, validate=True)
    except ValueError:
        return ""
    return raw


def labels(image: str, login: str = "") -> tuple[str, dict]:
    """(digest, labels) of `host/repo:tag`. Raises Error with the reason."""
    name, _, tag = image.rpartition(":")
    host, _, repo = name.partition("/")
    base, accept, auth = f"https://{host}/v2/{repo}", ", ".join(INDEX + MANIFEST), ""
    try:
        try:
            body, head = _get(f"{base}/manifests/{tag}", accept=accept)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            auth = _token(e.headers.get("WWW-Authenticate") or "", host, login)
            body, head = _get(f"{base}/manifests/{tag}", auth, accept)
        digest = next((v for k, v in head.items() if k.lower() == "docker-content-digest"), "")
        doc = json.loads(body)
        arch = architecture()
        if "manifests" in doc:
            one = next((m["digest"] for m in doc["manifests"]
                        if (m.get("platform") or {}).get("architecture") == arch
                        and (m.get("platform") or {}).get("os", "linux") == "linux"), "")
            if not DIGEST.match(one):
                raise UnsupportedPlatform(f"no Linux {arch} image")
            doc = json.loads(_get(f"{base}/manifests/{one}", auth, accept)[0])
        blob = doc["config"]["digest"]
        if not DIGEST.match(blob):
            raise Error("a manifest without a config")
        conf = json.loads(_get(f"{base}/blobs/{blob}", auth)[0])
        if conf.get("architecture", arch) != arch or conf.get("os", "linux") != "linux":
            raise UnsupportedPlatform(f"no Linux {arch} image")
        return digest, (conf.get("config") or {}).get("Labels") or {}
    except urllib.error.HTTPError as e:
        raise Error(f"the registry answered {e.code}") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Error(f"the registry gave no label ({type(e).__name__})") from None
