"""hmc-agent (docs/architecture.md Parts A and B1): manifest validation, every A5 refusal, the
rendered YAML per layout case, ownership, rollback state, the audit line, and
tags. Runs against the fake driver and a temporary <root>; no podman, no root."""
import base64
import hashlib
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import hmc_agent as A  # noqa: E402
from driver.fake import FakeDriver  # noqa: E402

ALLOW = {"registries": ["localhost/", "ghcr.io/"], "rootful": ["traefik"],
         "host_network": ["unifi"], "middlewares": ["intranet", "hmc-edge"],
         "postgres_image": "docker.io/library/postgres"}


@pytest.fixture
def env(tmp_path):
    cfg = {**A.DEFAULT_CONFIG, "root": str(tmp_path), "traefik_dir": str(tmp_path / "dyn")}
    (tmp_path / "dyn").mkdir()
    drv = FakeDriver(tmp_path / "units")

    def call(verb, **req):
        return A.handle(cfg, ALLOW, drv, {"verb": verb, **req})
    return cfg, drv, call, tmp_path


def man(**kw):
    return {"image": "localhost/hmdemo:v1000", "ports": [{"container": 3000, "host": 3500}],
            "env": {"HMDEMO_BASE_PATH": "/hmdemo"},
            "volumes": [{"name": "data", "mount": "/data"}], "run_as": 1000, **kw}


# ------------------------------------------------------------ schema in step
def test_schema_and_validator_name_the_same_fields():
    schema = json.loads((AGENT / "manifest.schema.json").read_text())
    props = schema["properties"]
    assert set(props) == A.MANIFEST_KEYS
    assert schema["additionalProperties"] is False
    vol = props["volumes"]
    assert vol["maxItems"] == 6
    assert vol["items"]["properties"]["name"]["pattern"] == A.VOLUME_NAME.pattern
    assert vol["items"]["properties"]["name"]["not"]["pattern"] == A.RESERVED_VOLUME.pattern
    assert vol["items"]["properties"]["mount"]["pattern"] == A.MOUNT.pattern
    assert props["readonly_root"]["type"] == "boolean"
    tm = props["tmpfs"]
    assert tm["maxItems"] == 2 and set(tm["items"]["required"]) == {"mount", "size_mb"}
    assert tm["items"]["properties"]["size_mb"]["minimum"] == 1
    assert tm["items"]["properties"]["size_mb"]["maximum"] == 4096
    pr = props["probe"]
    assert pr["required"] == ["exec"] and set(pr["properties"]) == {"exec", *A.PROBE_DEFAULTS}
    assert pr["properties"]["exec"]["maxItems"] == 8
    assert pr["properties"]["exec"]["items"]["maxLength"] == 256
    for k, d in A.PROBE_DEFAULTS.items():
        assert pr["properties"][k]["default"] == d
    lim = props["limits"]["properties"]
    assert set(lim) == {"memory", "cpu"}
    assert lim["memory"]["pattern"] == A.LIMIT_MEMORY.pattern
    assert lim["cpu"]["pattern"] == A.LIMIT_CPU.pattern
    assert props["limits"]["additionalProperties"] is False
    assert props["ports"]["items"]["properties"]["protocol"]["enum"] == list(A.PROTOCOLS)
    sh = props["shared"]
    assert sh["maxItems"] == 4 and set(sh["items"]["required"]) == {"name", "mount", "readonly"}
    assert sh["items"]["properties"]["readonly"] == {"const": True}
    assert sh["items"]["properties"]["mount"]["pattern"] == A.MOUNT.pattern
    assert sh["items"]["properties"]["name"]["pattern"] == A.VOLUME_NAME.pattern
    assert props["capabilities"]["items"]["enum"] == list(A.CAPABILITIES + A.HOST_CAPABILITIES)
    assert props["capabilities"]["uniqueItems"] is True
    sc = props["sidecars"]
    assert sc["maxItems"] == 2 and set(sc["items"]["required"]) == {"name", "command"}
    assert set(sc["items"]["properties"]) == {"name", "command", "probe", "readonly"}
    assert sc["items"]["properties"]["name"]["pattern"] == A.VOLUME_NAME.pattern
    assert tuple(sc["items"]["properties"]["name"]["not"]["enum"]) == A.SIDECAR_RESERVED
    assert sc["items"]["properties"]["command"]["maxItems"] == 16
    assert sc["items"]["properties"]["command"]["items"]["maxLength"] == 256
    assert sc["items"]["properties"]["probe"] == {"$ref": "#/properties/probe"}


# ------------------------------------------------------------ A5 refusals
@pytest.mark.parametrize("bad, why", [
    ({"privileged": True}, "unknown manifest field"),
    ({"capabilities": ["NET_ADMIN"]}, "capabilities: distinct names"),
    ({"capabilities": ["CHOWN", "CHOWN"]}, "capabilities: distinct names"),
    ({"capabilities": "CHOWN"}, "capabilities: distinct names"),
    ({"capabilities": ["SYS_ADMIN"]}, "not in the operator's host grant"),
    ({"hostPID": True}, "unknown manifest field"),
    ({"hostPath": "/etc"}, "unknown manifest field"),
    ({"image": "docker.io/library/alpine"}, "registry not in the allowlist"),
    ({"image": "localhost/x; rm -rf /"}, "not a valid reference"),
    ({"network": "host"}, "not on the operator's allowlist"),
    ({"rootful": True}, "not on the operator's allowlist"),
    ({"ports": [{"container": 80, "host": 80}]}, "below 1025"),
    ({"volumes": [{"name": "../etc", "mount": "/x"}]}, "volumes"),
    ({"volumes": [{"name": "Data", "mount": "/x"}]}, "volumes"),
    ({"volumes": [{"name": "tmpfs-1", "mount": "/x"}]}, "volumes"),
    ({"volumes": [{"name": "data", "mount": "/x"}, {"name": "data", "mount": "/y"}]}, "volumes"),
    ({"volumes": [{"name": f"v{i}", "mount": f"/v{i}"} for i in range(7)]}, "at most 6"),
    ({"volumes": [{"name": "data", "mount": "/x"}, {"name": "a", "mount": "/x"}]}, "used twice"),
    ({"readonly_root": "yes"}, "readonly_root"),
    ({"tmpfs": [{"mount": "/tmp", "size_mb": 0}]}, "tmpfs.size_mb"),
    ({"tmpfs": [{"mount": "/tmp", "size_mb": 4097}]}, "tmpfs.size_mb"),
    ({"tmpfs": [{"mount": "/a", "size_mb": 1}, {"mount": "/b", "size_mb": 1},
                {"mount": "/c", "size_mb": 1}]}, "at most 2"),
    ({"tmpfs": [{"mount": "/a/../b", "size_mb": 1}]}, "tmpfs"),
    ({"tmpfs": [{"mount": "/tmp", "size_mb": 1, "host": "/etc"}]}, "tmpfs"),
    ({"tmpfs": [{"mount": "/data", "size_mb": 1}]}, "used twice"),
    ({"probe": {"period": 5}}, "probe"),
    ({"probe": {"exec": ["true"], "privileged": True}}, "probe"),
    ({"probe": {"exec": []}}, "probe.exec"),
    ({"probe": {"exec": ["x"] * 9}}, "probe.exec"),
    ({"probe": {"exec": ["x" * 257]}}, "probe.exec"),
    ({"probe": {"exec": ["true"], "period": 0}}, "probe.period"),
    ({"probe": {"exec": ["true"], "timeout": 301}}, "probe.timeout"),
    ({"probe": {"exec": ["true"], "failures": 21}}, "probe.failures"),
    ({"probe": {"exec": ["true"], "initial_delay": 3601}}, "probe.initial_delay"),
    ({"limits": {"memory": "512M"}}, "limits"),
    ({"limits": {"memory": "100000Mi"}}, "limits"),
    ({"limits": {"cpu": "1"}}, "limits"),
    ({"limits": {"cpu": "500m", "pids": "9"}}, "limits"),
    ({"volumes": [{"name": "data", "mount": "/x", "host": "/etc"}]}, "volumes"),
    ({"volumes": [{"name": "data", "mount": "/a/../../etc"}]}, "volumes"),
    ({"run_as": 0}, "run_as"),
    ({"env": {"lower": "x"}}, "env"),
    ({"secrets": ["A"], "env": {"A": "x"}}, "both a plain env and a secret"),
    ({"resources": {"postgres": {}}}, "resources.postgres"),
    ({"resources": {"redis": {}}}, "only postgres"),
    ({"resources": {"postgres": {"version": "17", "shared": "x"}}}, "reserved"),
    ({"resources": {"postgres": {"version": "12"}}, "secrets": ["PGPASSWORD"]}, "major"),
    ({"resources": {"postgres": {"version": "17"}}}, "PGPASSWORD"),
    ({"resources": {"postgres": {"version": "17"}}, "secrets": ["PGPASSWORD"],
      "env": {"PGHOST": "x"}}, "PGHOST"),
    ({"volumes": [{"name": "postgres", "mount": "/pg"}]}, "volumes"),
    ({"volumes": [{"name": "shared-x", "mount": "/x"}]}, "volumes"),
    # sidecars
    ({"sidecars": [{"name": "Poller", "command": ["x"]}]}, "sidecars: name"),
    ({"sidecars": [{"name": "../x", "command": ["x"]}]}, "sidecars: name"),
    ({"sidecars": [{"name": "app", "command": ["x"]}]}, "never app, postgres or tunnel"),
    ({"sidecars": [{"name": "postgres", "command": ["x"]}]}, "never app, postgres or tunnel"),
    ({"sidecars": [{"name": "tunnel", "command": ["x"]}]}, "never app, postgres or tunnel"),
    ({"sidecars": [{"name": "a", "command": ["x"]}, {"name": "a", "command": ["x"]}]}, "distinct"),
    ({"sidecars": [{"name": n, "command": ["x"]} for n in "abc"]}, "at most 2"),
    ({"sidecars": [{"name": "a"}]}, "sidecars: each"),
    ({"sidecars": [{"name": "a", "command": ["x"], "image": "localhost/y"}]}, "sidecars: each"),
    ({"sidecars": [{"name": "a", "command": ["x"], "ports": []}]}, "sidecars: each"),
    ({"sidecars": [{"name": "a", "command": []}]}, "sidecars.command"),
    ({"sidecars": [{"name": "a", "command": ["x"] * 17}]}, "sidecars.command"),
    ({"sidecars": [{"name": "a", "command": ["x" * 257]}]}, "sidecars.command"),
    ({"sidecars": [{"name": "a", "command": [""]}]}, "sidecars.command"),
    ({"sidecars": [{"name": "a", "command": ["x"], "readonly": ["nope"]}]}, "sidecars.readonly"),
    ({"sidecars": [{"name": "a", "command": ["x"], "readonly": ["data", "data"]}]}, "sidecars.readonly"),
    ({"tmpfs": [{"mount": "/tmp", "size_mb": 1}],
      "sidecars": [{"name": "a", "command": ["x"], "readonly": ["tmpfs-1"]}]}, "sidecars.readonly"),
    ({"sidecars": [{"name": "a", "command": ["x"], "probe": {"exec": []}}]}, "sidecars.probe.exec"),
    ({"sidecars": [{"name": "a", "command": ["x"], "probe": {"exec": ["x"], "period": 0}}]},
     "sidecars.probe.period"),
    # ports
    ({"ports": [{"container": 1, "host": 3500, "protocol": "sctp"}]}, "ports.protocol"),
    ({"ports": [{"container": 1, "host": 3500, "protocol": "TCP"}]}, "ports.protocol"),
    ({"ports": [{"container": 1, "host": 3500}, {"container": 2, "host": 3500}]}, "same protocol"),
    ({"ports": [{"container": 1, "host": 3500, "protocol": "tcp"},
                {"container": 2, "host": 3500}]}, "same protocol"),
    ({"ports": [{"container": 1, "host": 3500, "protocol": "both"},
                {"container": 2, "host": 3500, "protocol": "udp"}]}, "same protocol"),
    ({"ports": [{"container": 1, "host": 3500, "protocol": "udp"},
                {"container": 2, "host": 3500, "protocol": "udp"}]}, "same protocol"),
    # shared
    ({"shared": [{"name": "m", "mount": "/m", "readonly": False}]}, "shared.readonly must be true"),
    ({"shared": [{"name": "m", "mount": "/m", "readonly": "yes"}]}, "shared.readonly must be true"),
    ({"shared": [{"name": "m", "mount": "/m"}]}, "shared: each"),
    ({"shared": [{"name": "m", "mount": "/m", "readonly": True, "host": "/etc"}]}, "shared: each"),
    ({"shared": [{"name": "../m", "mount": "/m", "readonly": True}]}, "shared: each"),
    ({"shared": [{"name": "m", "mount": "/a/../m", "readonly": True}]}, "shared: each"),
    ({"shared": [{"name": "m", "mount": "/m", "readonly": True}] * 2}, "shared: each"),
    ({"shared": [{"name": f"m{i}", "mount": f"/m{i}", "readonly": True} for i in range(5)]},
     "at most 4"),
    ({"shared": [{"name": "m", "mount": "/data", "readonly": True}]}, "used twice"),
    ({"shared": [{"name": "m", "mount": "/m", "readonly": True},
                 {"name": "n", "mount": "/m", "readonly": True}]}, "used twice"),
    ({"tmpfs": [{"mount": "/m", "size_mb": 1}],
      "shared": [{"name": "m", "mount": "/m", "readonly": True}]}, "used twice"),
])
def test_refusals(env, bad, why):
    _, drv, call, _ = env
    r = call("apply", app="hmdemo", manifest=man(**bad))
    assert not r["ok"] and why in r["error"]
    assert not any(c[0] in ("install_unit", "restart") for c in drv.calls)


@pytest.mark.parametrize("limits", [{}, {"cpu": "500m"}])
def test_tmpfs_needs_a_memory_limit(env, limits):
    # G19: podman ignores the tmpfs size, so limits.memory is its only bound
    _, drv, call, _ = env
    r = call("apply", app="hmdemo", manifest=man(tmpfs=[{"mount": "/tmp", "size_mb": 8}],
                                                  limits=limits))
    assert not r["ok"] and "tmpfs" in r["error"] and "limits.memory" in r["error"]
    assert not any(c[0] in ("install_unit", "restart") for c in drv.calls)


def test_app_units_restart_a_failed_start():
    unit = A.render_unit(A.DEFAULT_CONFIG, "hmdemo", False)
    assert "[Service]\nRestart=on-failure\nRestartSec=10\n" in unit
    assert unit.index("[Kube]") < unit.index("[Service]") < unit.index("[Install]")


def test_tmpfs_with_a_memory_limit_is_accepted():
    m = A.validate("hmdemo", man(tmpfs=[{"mount": "/tmp", "size_mb": 8}],
                                 limits={"memory": "64Mi"}), ALLOW)
    assert m["tmpfs"] == [{"mount": "/tmp", "size_mb": 8}]
    assert A.validate("hmdemo", man(limits={}), ALLOW)["tmpfs"] == []   # no tmpfs, no demand


def test_allowlisted_apps_may_have_host_network_and_rootful():
    assert A.validate("unifi", man(network="host"), ALLOW)["network"] == "host"
    assert A.validate("traefik", man(rootful=True, ports=[{"container": 443, "host": 443}]),
                      ALLOW)["rootful"]


def test_wildcard_allows_every_app():
    allow = {**ALLOW, "rootful": ["*"], "host_network": ["*"]}
    m = A.validate("hmnew", man(rootful=True, network="host"), allow)
    assert m["rootful"] and m["network"] == "host"


@pytest.mark.parametrize("app", ["Hmc", "a", "hm-trip", "../x", "x" * 25, None, 7])
def test_app_name_rule(env, app):
    r = env[2]("status", app=app)
    assert not r["ok"] and "app name" in r["error"]


def test_unknown_verb(env):
    r = env[2]("exec", app="hmdemo", cmd="sh")
    assert not r["ok"] and "unknown verb" in r["error"]


# ------------------------------------------------------------ rendering
def test_render_full_layout(env):
    cfg, *_ , root = env
    m = A.validate("hmdemo", man(secrets=["HMDEMO_SECRET"],
                                 volumes=[{"name": n, "mount": f"/{n}"} for n in A.LAYOUT]), ALLOW)
    y = A.render(cfg, "hmdemo", m)
    assert y.startswith(A.MARKER)
    for n in A.LAYOUT:
        assert f'"path": ' not in y and f'path: "{root}/data/hmdemo/{n}"' in y
    assert 'secretRef:\n' in y and 'name: "hmdemo-secret"' in y
    assert "runAsUser: 1000" in y and '- "ALL"' in y and "allowPrivilegeEscalation: false" in y
    assert "hostNetwork" not in y and "privileged" not in y


def test_render_pod_conventions(env):
    cfg = env[0]
    y = A.render(cfg, "hmdemo", A.validate("hmdemo", man(), ALLOW))
    assert "metadata:\n  name: \"hmdemo\"\n  labels:\n    app: \"hmdemo\"\n" \
           "    hm-stack: \"hmdemo\"\n" in y
    assert 'restartPolicy: "Always"' in y and "enableServiceLinks: false" in y
    assert '- name: "app"' in y and "readOnlyRootFilesystem" not in y
    assert "livenessProbe" not in y and "resources" not in y and "emptyDir" not in y


def test_render_new_fields(env):
    cfg, *_, root = env
    m = A.validate("hmdemo", man(
        volumes=[{"name": "data", "mount": "/data"}, {"name": "storage", "mount": "/storage"}],
        readonly_root=True, tmpfs=[{"mount": "/tmp", "size_mb": 64}],
        probe={"exec": ["curl", "-fsS", "http://127.0.0.1:3000/h"], "initial_delay": 20},
        limits={"memory": "512Mi", "cpu": "500m"}), ALLOW)
    y = A.render(cfg, "hmdemo", m)
    assert "allowPrivilegeEscalation: false\n        readOnlyRootFilesystem: true\n" in y
    assert f'path: "{root}/data/hmdemo/storage"' in y
    assert ('    - name: "tmpfs-1"\n      emptyDir:\n        medium: "Memory"\n'
            '        sizeLimit: "64Mi"\n') in y
    assert '        - name: "tmpfs-1"\n          mountPath: "/tmp"\n' in y
    assert ("      livenessProbe:\n        exec:\n          command:\n"
            '            - "curl"\n            - "-fsS"\n'
            '            - "http://127.0.0.1:3000/h"\n'
            "        initialDelaySeconds: 20\n        periodSeconds: 30\n"
            "        timeoutSeconds: 10\n        failureThreshold: 3\n") in y
    assert ('      resources:\n        limits:\n          memory: "512Mi"\n'
            '          cpu: "500m"\n') in y


def test_render_limits_may_be_partial(env):
    cfg = env[0]
    y = A.render(cfg, "hmdemo", A.validate("hmdemo", man(limits={"cpu": "250m"}), ALLOW))
    assert 'cpu: "250m"' in y and "memory" not in y


def test_host_names_resolve_to_the_host_from_a_bridge_pod(env):
    """ward, 2026-10-11: a rootless pod could not reach HMC's public name for OIDC discovery."""
    cfg = env[0]
    m = A.validate("hmdemo", man(host_names=["hmc.example.org"]), ALLOW)
    y = yaml.safe_load(A.render(cfg, "hmdemo", m))
    assert y["spec"]["hostAliases"] == [{"ip": A.ROOTLESS_HOST_GATEWAY, "hostnames": ["hmc.example.org"]}]
    allow = {**ALLOW, "rootful": ["hmdemo"]}
    y = yaml.safe_load(A.render(cfg, "hmdemo", A.validate("hmdemo", man(rootful=True, host_names=["hmc.example.org"]), allow)))
    assert y["spec"]["hostAliases"][0]["ip"] == cfg["upstream"]
    assert "hostAliases" not in A.render(cfg, "hmdemo", A.validate("hmdemo", man(), ALLOW))
    for bad in (["not a name"], "hmc.example.org", ["a.example.org"] * 5, ["localhost"]):
        with pytest.raises(A.Refused, match="host_names"):
            A.validate("hmdemo", man(host_names=bad), ALLOW)
    with pytest.raises(A.Refused, match="host-network"):
        A.validate("unifi", man(network="host", host_names=["hmc.example.org"]), ALLOW)


def test_render_no_volumes_and_host_network(env):
    cfg = env[0]
    y = A.render(cfg, "unifi", A.validate("unifi", man(volumes=[], network="host"), ALLOW))
    assert "hostNetwork: true" in y and "volumes" not in y and "hostPath" not in y


def test_render_quotes_every_string(env):
    cfg = env[0]
    y = A.render(cfg, "hmdemo", A.validate("hmdemo", man(env={"X": "a: b\n- c #d"}), ALLOW))
    assert 'value: "a: b\\n- c #d"' in y


SIDE = {"name": "poller", "command": ["python", "-m", "demo.poller"]}
SHARED = {"name": "models", "mount": "/models", "readonly": True}


def test_validate_fills_the_new_fields_in():
    m = A.validate("hmdemo", man(), ALLOW)
    assert m["sidecars"] == [] and m["shared"] == [] and m["ports"][0]["protocol"] == "tcp"
    m = A.validate("hmdemo", man(sidecars=[SIDE]), ALLOW)
    assert m["sidecars"] == [{**SIDE, "probe": None, "readonly": []}]


def test_render_tcp_stays_without_the_key_and_udp_and_both_are_explicit(env):
    cfg = env[0]
    y = A.render(cfg, "hmdemo", A.validate("hmdemo", man(), ALLOW))
    assert "protocol" not in y
    ports = [{"container": 8888, "host": 8888},
             {"container": 55555, "host": 55555, "protocol": "both"},
             {"container": 9, "host": 3509, "protocol": "udp"}]
    c = yaml.safe_load(A.render(cfg, "hmdemo", A.validate("hmdemo", man(ports=ports), ALLOW))
                       )["spec"]["containers"][0]
    assert c["ports"] == [
        {"containerPort": 8888, "hostPort": 8888},
        {"containerPort": 55555, "hostPort": 55555, "protocol": "TCP"},
        {"containerPort": 55555, "hostPort": 55555, "protocol": "UDP"},
        {"containerPort": 9, "hostPort": 3509, "protocol": "UDP"}]
    # tcp and udp of one host port are two ports, not a clash
    A.validate("hmdemo", man(ports=[{"container": 1, "host": 3500, "protocol": "tcp"},
                                    {"container": 1, "host": 3500, "protocol": "udp"}]), ALLOW)


def test_render_sidecar_is_the_app_under_another_command(env):
    cfg = env[0]
    m = A.validate("hmdemo", man(
        secrets=["S"], readonly_root=True, tmpfs=[{"mount": "/tmp", "size_mb": 8}],
        limits={"memory": "64Mi"},
        volumes=[{"name": "data", "mount": "/data"}, {"name": "incoming", "mount": "/in"}],
        probe={"exec": ["true"]},
        sidecars=[{**SIDE, "readonly": ["incoming"],
                   "probe": {"exec": ["pgrep", "-f", "poller"], "period": 60}}]), ALLOW)
    pod = yaml.safe_load(A.render(cfg, "hmdemo", m))
    app, side = pod["spec"]["containers"]
    assert side["name"] == "poller" and side["command"] == SIDE["command"]
    for k in ("image", "env", "envFrom", "securityContext"):
        assert side[k] == app[k], k
    assert "ports" not in side and "resources" not in side
    assert [(v["name"], v.get("readOnly")) for v in side["volumeMounts"]] == [
        ("data", None), ("incoming", True), ("tmpfs-1", None)]
    assert all("readOnly" not in v for v in app["volumeMounts"])
    assert side["livenessProbe"]["periodSeconds"] == 60
    assert side["livenessProbe"]["exec"]["command"] == ["pgrep", "-f", "poller"]
    assert app["livenessProbe"]["exec"]["command"] == ["true"]


def test_render_sidecars_come_before_postgres_and_tunnel(env):
    cfg = env[0]
    allow = {**ALLOW, "cloudflared_image": "docker.io/cloudflare/cloudflared:latest"}
    m = A.validate("hmdemo", man(
        sidecars=[SIDE, {"name": "other", "command": ["x"]}], secrets=["PGPASSWORD"],
        resources={"postgres": {"version": "17"}, "tunnel": {}}), allow)
    names = [c["name"] for c in yaml.safe_load(A.render(cfg, "hmdemo", m))["spec"]["containers"]]
    assert names[:3] == ["app", "poller", "other"] and names[3:] == ["postgres", "cloudflared"]


def test_render_shared_is_a_readonly_hostpath_outside_the_app_dir(env):
    cfg, *_, root = env
    m = A.validate("hmdemo", man(shared=[SHARED], sidecars=[SIDE]), ALLOW)
    pod = yaml.safe_load(A.render(cfg, "hmdemo", m))
    assert {"name": "shared-models", "hostPath": {"path": f"{root}/data/shared/models",
                                                  "type": "Directory"}} in pod["spec"]["volumes"]
    for c in pod["spec"]["containers"]:
        assert {"name": "shared-models", "mountPath": "/models", "readOnly": True} in c["volumeMounts"]


def test_apply_refuses_a_missing_shared_folder_and_fs_ensure_never_makes_it(env):
    _, drv, call, root = env
    kw = {"shared": [SHARED]}
    r = call("fs.ensure", app="hmdemo", manifest=man(**kw))
    assert r["ok"] and r["out"]["created"] == list(A.LAYOUT)
    assert not (root / "data/shared").exists()
    r = call("apply", app="hmdemo", manifest=man(**kw))
    assert not r["ok"] and "shared folder missing (models)" in r["error"]
    assert not any(c[0] in ("install_unit", "restart") for c in drv.calls)
    (root / "data/shared/models").mkdir(parents=True, mode=0o755)
    before = oct((root / "data/shared/models").stat().st_mode)
    assert call("apply", app="hmdemo", manifest=man(**kw))["ok"]
    assert call("fs.ensure", app="hmdemo", manifest=man(**kw))["ok"]
    assert oct((root / "data/shared/models").stat().st_mode) == before
    assert sorted(p.name for p in (root / "data/shared").iterdir()) == ["models"]


def test_rollback_to_a_manifest_with_a_shared_folder_needs_it_too(env):
    _, _, call, root = env
    (root / "data/shared/models").mkdir(parents=True)
    kw = {"shared": [SHARED]}
    assert call("fs.ensure", app="hmdemo", manifest=man(**kw))["ok"]
    assert call("apply", app="hmdemo", manifest=man(**kw))["ok"]
    assert call("apply", app="hmdemo", manifest=man(image="localhost/hmdemo:v1001"))["ok"]
    (root / "data/shared/models").rmdir()
    r = call("rollback", app="hmdemo")
    assert not r["ok"] and "shared folder missing" in r["error"]


# ------------------------------------------------------------ apply / ownership / rollback
def deploy(call, **kw):
    assert call("fs.ensure", app="hmdemo", manifest=man(**kw))["ok"]
    return call("apply", app="hmdemo", manifest=man(**kw))


def test_apply_needs_layout(env):
    r = env[2]("apply", app="hmdemo", manifest=man())
    assert not r["ok"] and "fs.ensure" in r["error"]


def test_fs_ensure_creates_layout_once(env):
    _, _, call, root = env
    r = call("fs.ensure", app="hmdemo", manifest=man())
    assert r["out"]["created"] == list(A.LAYOUT) and r["out"]["uid"] == 51000
    assert all((root / "data/hmdemo" / n).is_dir() for n in A.LAYOUT)
    assert call("fs.ensure", app="hmdemo", manifest=man())["out"]["created"] == []


def test_fs_ensure_refuses_a_folder_another_user_owns(env):
    """2026-11-09: the old hand runner's /data/ci (hmci, 0750) was kept as it was, and the
    rootless unit failed on it after HMC had written everything."""
    _, drv, call, root = env
    base = root / "data/hmdemo"
    base.mkdir(parents=True, mode=0o750)
    base.chmod(0o750)
    drv.foreign = {base.stat().st_uid}
    r = call("fs.ensure", app="hmdemo", manifest=man())
    assert not r["ok"] and "belongs to" in r["error"] and "move it aside" in r["error"]
    assert list(base.iterdir()) == []
    drv.foreign = set()
    assert call("fs.ensure", app="hmdemo", manifest=man())["out"]["created"] == list(A.LAYOUT)


def test_fs_ensure_keeps_a_moved_apps_searchable_folder(env):
    """2026-11-09: apps moved from rootful pods keep the old uid on /data/<app> (hmfoto 10172,
    0755) with subuid-owned volumes inside; refusing them failed four hmedia refreshes."""
    _, drv, call, root = env
    base = root / "data/hmdemo"
    base.mkdir(parents=True)
    base.chmod(0o755)
    drv.foreign = {base.stat().st_uid}
    assert call("fs.ensure", app="hmdemo", manifest=man())["out"]["created"] == list(A.LAYOUT)


def test_fs_ensure_makes_every_declared_volume(env):
    _, _, call, root = env
    vols = [{"name": "data", "mount": "/data"}, {"name": "storage", "mount": "/storage"}]
    r = call("fs.ensure", app="hmdemo", manifest=man(volumes=vols))
    assert r["out"]["created"] == [*A.LAYOUT, "storage"]
    assert (root / "data/hmdemo/storage").is_dir()
    assert call("apply", app="hmdemo", manifest=man(volumes=vols))["ok"]
    (root / "data/hmdemo/storage").rmdir()
    r = call("apply", app="hmdemo", manifest=man(volumes=vols, image="localhost/hmdemo:v1001"))
    assert not r["ok"] and "storage" in r["error"] and "fs.ensure" in r["error"]


def test_apply_then_status(env):
    _, drv, call, root = env
    r = deploy(call)
    assert r["ok"] and r["out"]["previous"] is None
    assert (root / "cnfg/apps/kube/hmdemo.yaml").read_text().startswith(A.MARKER)
    assert ("restart", "hmdemo", False) in drv.calls
    s = call("status", app="hmdemo")["out"]
    assert s["owner"] == "hmc" and s["image"] == "localhost/hmdemo:v1000"


def test_rootless_files_live_where_the_rootless_user_can_read_them(env):
    # kube play runs as hmapps; cnfg/pods is closed to it (other pods' keys), so a
    # rootless app's YAML is in cnfg/apps/kube and its unit points there (B4 drill).
    _, drv, call, root = env
    assert deploy(call)["ok"]
    assert not (root / "cnfg/pods/kube/hmdemo.yaml").exists()
    unit = (drv.unit_dir / "hmdemo.kube").read_text()
    assert f"Yaml={root}/cnfg/apps/kube/hmdemo.yaml" in unit


def test_hand_managed_app_is_never_touched(env):
    _, drv, call, root = env
    kube = root / "cnfg/pods/kube/hmdemo.yaml"
    kube.parent.mkdir(parents=True)
    kube.write_text("# written by the hm repo\napiVersion: v1\n")
    call("fs.ensure", app="hmdemo", manifest=man())
    for verb, extra in [("apply", {"manifest": man()}), ("restart", {}), ("rollback", {}),
                        ("logs", {})]:
        r = call(verb, app="hmdemo", **extra)
        assert not r["ok"] and "hand-managed" in r["error"], verb
    assert kube.read_text().startswith("# written by the hm repo")
    assert call("status", app="hmdemo")["out"]["owner"] == "hand"


def test_update_and_rollback(env):
    _, drv, call, _ = env
    deploy(call)
    r = call("apply", app="hmdemo", manifest=man(image="localhost/hmdemo:v1001"))
    assert r["out"] == {"app": "hmdemo", "image": "localhost/hmdemo:v1001",
                        "previous": "localhost/hmdemo:v1000"}
    r = call("rollback", app="hmdemo")
    assert r["ok"] and r["out"]["image"] == "localhost/hmdemo:v1000"
    s = call("status", app="hmdemo")["out"]
    assert s["image"] == "localhost/hmdemo:v1000" and s["previous"] == "localhost/hmdemo:v1001"


def test_rollback_without_previous(env):
    deploy(env[2])
    r = env[2]("rollback", app="hmdemo")
    assert not r["ok"] and "no previous" in r["error"]


def test_rollback_rechecks_the_allowlist(env):
    cfg, drv, call, _ = env
    deploy(call, image="ghcr.io/labmk/hmdemo:v1000")
    call("apply", app="hmdemo", manifest=man())
    narrowed = {**ALLOW, "registries": ["localhost/"]}
    r = A.handle(cfg, narrowed, drv, {"verb": "rollback", "app": "hmdemo"})
    assert not r["ok"] and "registry" in r["error"]


def test_rootful_cannot_flip_in_apply(env):
    cfg, drv, call, _ = env
    allow = {**ALLOW, "rootful": ["hmdemo"]}
    A.handle(cfg, allow, drv, {"verb": "fs.ensure", "app": "hmdemo", "manifest": man()})
    A.handle(cfg, allow, drv, {"verb": "apply", "app": "hmdemo", "manifest": man()})
    r = A.handle(cfg, allow, drv, {"verb": "apply", "app": "hmdemo", "manifest": man(rootful=True)})
    assert not r["ok"] and "S6b" in r["error"]


def test_secrets_go_to_podman_not_the_file(env):
    _, drv, call, root = env
    call("fs.ensure", app="hmdemo", manifest=man())
    r = call("apply", app="hmdemo", manifest=man(secrets=["HMDEMO_SECRET"]))
    assert not r["ok"] and "declared names" in r["error"]
    r = call("apply", app="hmdemo", manifest=man(secrets=["HMDEMO_SECRET"]),
             secrets={"HMDEMO_SECRET": "s3cr3t-value"})
    assert r["ok"] and drv.secrets["hmdemo-secret"] == {"HMDEMO_SECRET": "s3cr3t-value"}
    for p in root.rglob("*"):
        if p.is_file():
            assert "s3cr3t-value" not in p.read_text(), p


def test_apply_keep_secret_needs_the_same_names(env):
    _, drv, call, _ = env
    call("fs.ensure", app="hmdemo", manifest=man())
    r = call("apply", app="hmdemo", manifest=man(secrets=["HMDEMO_SECRET"]), keep_secret=True)
    assert not r["ok"] and "keep_secret" in r["error"]          # nothing to keep yet
    assert call("apply", app="hmdemo", manifest=man(secrets=["HMDEMO_SECRET"]),
                secrets={"HMDEMO_SECRET": "v"})["ok"]
    drv.calls.clear()
    r = call("apply", app="hmdemo", manifest=man(image="localhost/hmdemo:v1001",
                                                  secrets=["HMDEMO_SECRET"]), keep_secret=True)
    assert r["ok"] and not [c for c in drv.calls if c[0] == "put_secret"]
    r = call("apply", app="hmdemo", manifest=man(secrets=["OTHER"]), keep_secret=True)
    assert not r["ok"] and "keep_secret" in r["error"]


def test_audit_line_has_no_secret(env, capsys):
    _, _, call, _ = env
    call("fs.ensure", app="hmdemo", manifest=man())
    call("apply", app="hmdemo", manifest=man(secrets=["S"]), secrets={"S": "s3cr3t-value"})
    err = capsys.readouterr().err
    assert "verb=apply app=hmdemo args=" in err and "s3cr3t-value" not in err


def test_pull_checks_registry(env):
    _, drv, call, _ = env
    assert not call("pull", app="hmdemo", image="docker.io/evil:latest")["ok"]
    assert call("pull", app="hmdemo", image="ghcr.io/m/hmdemo:v1001")["ok"]
    assert ("pull", "ghcr.io/m/hmdemo:v1001", False) in drv.calls


def test_pull_skips_local_images(env):
    _, drv, call, _ = env
    r = call("pull", app="hmdemo", image="localhost/hmdemo:v1001")
    assert r["ok"] and r["out"]["skipped"] is True and "id" not in r["out"]
    assert not any(c[0] == "pull" for c in drv.calls)


def test_logs_capped(env):
    deploy(env[2])
    r = env[2]("logs", app="hmdemo", lines=10_000)
    assert len(r["out"]["lines"]) <= A.LOG_MAX and ("logs", "hmdemo", A.LOG_MAX) in env[1].calls


def test_logs_blank_the_apps_own_secret_values(env):
    """A log goes on to ChatOps and Telegram (docs/architecture.md): the values the
    agent holds for the app are replaced; a short one is left, it would match ordinary words."""
    _, drv, call, _ = env
    deploy(call)
    drv.secrets["hmdemo-secret"] = {"API_KEY": "s3cr3t-value-123", "PIN": "1234"}
    drv.log_tail = "\nstarting with key s3cr3t-value-123 and pin 1234"
    last = call("logs", app="hmdemo", lines=5)["out"]["lines"][-1]
    assert "s3cr3t-value-123" not in last and A.REDACTED in last and "1234" in last
    drv.secrets.clear()                       # no secret written by the agent: the log as it is
    assert call("logs", app="hmdemo", lines=1)["out"]["lines"][-1].endswith("pin 1234")


def test_host_failure_is_reported(env):
    _, drv, call, _ = env
    drv.fail.add("restart")
    r = deploy(call)
    assert not r["ok"] and r["error"].startswith("host: ")


# ------------------------------------------------------------ resources.postgres
PG = {"resources": {"postgres": {"version": "17"}}, "secrets": ["PGPASSWORD"]}


def test_postgres_needs_the_operator_image(env):
    cfg, drv, _, _ = env
    r = A.handle(cfg, {**ALLOW, "postgres_image": None}, drv,
                 {"verb": "plan", "app": "hmdemo", "manifest": man(**PG)})
    assert not r["ok"] and "postgres_image" in r["error"]


def test_postgres_refused_with_host_network(env):
    r = env[2]("apply", app="unifi", manifest=man(network="host", **PG))
    assert not r["ok"] and "network host" in r["error"]


def test_postgres_render(env):
    cfg = env[0]
    pod = yaml.safe_load(A.render(cfg, "hmdemo", A.validate("hmdemo", man(**PG), ALLOW)))
    app, pg = pod["spec"]["containers"]
    env_ = {e["name"]: e.get("value") for e in app["env"]}
    assert env_["PGHOST"] == "127.0.0.1" and env_["PGUSER"] == env_["PGDATABASE"] == "hmdemo"
    assert "PGPASSWORD" not in env_ and app["envFrom"] == [{"secretRef": {"name": "hmdemo-secret"}}]
    assert pg["image"] == "docker.io/library/postgres:17"
    pw = next(e for e in pg["env"] if e["name"] == "POSTGRES_PASSWORD")
    assert pw["valueFrom"]["secretKeyRef"] == {"name": "hmdemo-secret", "key": "PGPASSWORD"}
    assert pg["securityContext"]["runAsUser"] == A.PG_UID
    assert pg["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert "ports" not in pg                     # reached on localhost only
    vol = next(v for v in pod["spec"]["volumes"] if v["name"] == "postgres")
    assert vol["hostPath"]["path"] == str(A.data_dir(cfg, "hmdemo", "postgres"))


def test_postgres_fs_ensure_and_apply(env):
    _, drv, call, root = env
    r = call("fs.ensure", app="hmdemo", manifest=man(**PG))
    assert "postgres" in r["out"]["created"]
    assert (root / "data/hmdemo/postgres").stat().st_mode & 0o777 == 0o700
    assert call("apply", app="hmdemo", manifest=man(**PG), secrets={"PGPASSWORD": "x"})["ok"]
    (root / "data/hmdemo/postgres").rmdir()
    r = call("apply", app="hmdemo", manifest=man(**PG), keep_secret=True)
    assert not r["ok"] and "postgres" in r["error"]


# ------------------------------------------------------------ routers
def test_router_put_and_delete(env):
    cfg, _, call, root = env
    r = call("router.put", app="hmdemo", host="hmc.example.com", prefix="/hmdemo", port=3500,
             middlewares=["intranet", "hmc-edge"])
    assert r["ok"]
    y = (root / "dyn/hmc-hmdemo.yml").read_text()
    assert y.startswith(A.MARKER)
    assert 'rule: "Host(`hmc.example.com`) && PathPrefix(`/hmdemo`)"' in y
    assert 'url: "http://127.0.0.1:3500"' in y
    assert "hmc-agent-hmdemo:" in y and "hmc-hmdemo:" not in y   # hm's hand name stays free
    assert call("router.delete", app="hmdemo")["out"]["removed"] is True
    assert not (root / "dyn/hmc-hmdemo.yml").exists()


def test_router_with_forward_auth(env):
    """S7a Part C: forwardAuth to HMC, then the Cookie emptied, on this router only."""
    import yaml
    cfg, _, call, root = env
    r = call("router.put", app="hmcal", host="hmc.example.com", prefix="/hmcal", port=3600,
             middlewares=["intranet"], auth_header="X-Remote-User")
    assert r["ok"] and r["out"]["auth"] is True
    doc = yaml.safe_load((root / "dyn/hmc-hmcal.yml").read_text())["http"]
    assert doc["routers"]["hmc-agent-hmcal"]["middlewares"] == [
        "intranet", "hmc-agent-hmcal-auth", "hmc-agent-hmcal-nocookie"]
    fa = doc["middlewares"]["hmc-agent-hmcal-auth"]["forwardAuth"]
    assert fa["address"] == "http://127.0.0.1:8144/_hmc/auth/verify/hmcal"
    assert fa["authResponseHeaders"] == ["X-Remote-User", "X-Remote-Groups"]
    assert "Authorization" not in fa["authRequestHeaders"]
    assert doc["middlewares"]["hmc-agent-hmcal-nocookie"] == {
        "headers": {"customRequestHeaders": {"Cookie": ""}}}


def test_router_without_auth_header_has_no_forward_auth(env):
    _, _, call, root = env
    assert call("router.put", app="hmdemo", host="hmc.example.com", prefix="/hmdemo",
                port=3500)["out"]["auth"] is False
    assert "forwardAuth" not in (root / "dyn/hmc-hmdemo.yml").read_text()


@pytest.mark.parametrize("bad", [
    {"host": "x`) || Host(`evil"}, {"prefix": "/a`)"}, {"prefix": "/a/b"}, {"port": 22},
    {"middlewares": ["strip-auth"]},
    {"auth_header": "Authorization"}, {"auth_header": "X-Remote-Groups"},
    {"auth_header": "X-User\r\nX-Evil: 1"}, {"auth_header": 1},
    {"auth_header": "X-Remote-User", "prefix": None},
])
def test_router_refusals(env, bad):
    req = {"host": "hmc.example.com", "prefix": "/hmdemo", "port": 3500, **bad}
    assert not env[2]("router.put", app="hmdemo", **req)["ok"]


def test_router_hand_file_kept(env):
    _, _, call, root = env
    (root / "dyn/hmc-hmdemo.yml").write_text("http: {}\n")
    assert not call("router.put", app="hmdemo", host="hmc.example.com", port=3500)["ok"]
    assert not call("router.delete", app="hmdemo")["ok"]
    assert (root / "dyn/hmc-hmdemo.yml").read_text() == "http: {}\n"


# ------------------------------------------------------------ monitor (HMC#62 part 4)
def test_monitor_put_and_delete(env):
    _, _, call, root = env
    d = root / "data/prometheus/config/hmc"
    r = call("monitor.put", app="hmtree", scrape={"port": 8142, "path": "/hmtree/metrics"},
             probe={"url": "https://hmc.example.com/hmtree/healthz", "instance": "hmc.example.com/hmtree"})
    assert r["ok"] and r["out"] == {"app": "hmtree", "scrape": True, "probe": True}
    text = (d / "scrape/hmtree.yml").read_text()
    assert text.startswith(A.MARKER)
    assert json.loads(text.split("\n", 1)[1]) == [{"targets": ["127.0.0.1:8142"], "labels": {
        "job": "hmtree", "instance": "hmtree", "__metrics_path__": "/hmtree/metrics"}}]
    assert json.loads((d / "probe/hmtree.yml").read_text().split("\n", 1)[1])[0]["labels"] == {
        "instance": "hmc.example.com/hmtree", "app": "hmtree"}
    # the whole state: a part left out is removed
    assert call("monitor.put", app="hmtree", probe={"url": "https://hmc.example.com/hmtree/healthz",
                                                    "instance": "hmc.example.com/hmtree"})["ok"]
    assert not (d / "scrape/hmtree.yml").exists() and (d / "probe/hmtree.yml").exists()
    assert call("monitor.delete", app="hmtree")["out"]["removed"] == 1
    assert call("monitor.delete", app="hmtree")["out"]["removed"] == 0


@pytest.mark.parametrize("bad", [
    {}, {"scrape": {"port": 22, "path": "/m"}}, {"scrape": {"port": 8142, "path": "m"}},
    {"scrape": {"port": 8142, "path": "/a/../b"}}, {"scrape": {"port": 8142, "path": "/m", "host": "x"}},
    {"scrape": {"port": 8142, "path": "/m\nx: 1"}},
    {"probe": {"url": "file:///etc/passwd", "instance": "x"}},
    {"probe": {"url": "https://h.x/a b", "instance": "x"}},
    {"probe": {"url": "https://h.x/a", "instance": "X\"}"}},
])
def test_monitor_refusals(env, bad):
    assert not env[2]("monitor.put", app="hmtree", **bad)["ok"]


def test_monitor_hand_file_kept(env):
    _, _, call, root = env
    p = root / "data/prometheus/config/hmc/probe/hmtree.yml"
    p.parent.mkdir(parents=True)
    p.write_text("- targets: []\n")
    assert not call("monitor.put", app="hmtree", scrape={"port": 8142, "path": "/m"})["ok"]
    assert not (p.parent.parent / "scrape/hmtree.yml").exists()    # refused before either write
    assert not call("monitor.delete", app="hmtree")["ok"]
    assert p.read_text() == "- targets: []\n"


# ------------------------------------------------------------ a pod set up by hand
CONFIGMAP = """# hand-written stack, kept as the operator left it
apiVersion: v1
kind: ConfigMap
metadata:
  name: hmdemo-config
data:
  TZ: Europe/Berlin
  kind: Secret-looking-but-plain-config
"""
POD = """apiVersion: v1
kind: Pod
metadata:
  name: hmdemo
spec:
  containers:
    - name: app
      image: localhost/hmdemo:v1000
      envFrom:
        - secretRef: { name: hmdemo-secret }
"""
SECRET = """apiVersion: v1
kind: Secret
metadata:
  name: hmdemo-secret
stringData:
  HMDEMO_PLAIN: plain-v4lue   # a trailing comment
  HMDEMO_QUOTED: "quo:ted \\"v\\" 5ecret"
  # a comment that must not survive: c0mment-secret
  HMDEMO_BLOCK: |
    block-line-A
    block-line-B

    block-line-D
  HMDEMO_SINGLE: 'it''s-s1ngle'
type: Opaque
"""
UNIT = """# written by the hm repo
[Unit]
Description=hm hmdemo pod

[Kube]
Yaml={kube}

[Install]
WantedBy=default.target
"""
VALUES = {"HMDEMO_PLAIN": "plain-v4lue", "HMDEMO_QUOTED": 'quo:ted "v" 5ecret',
          "HMDEMO_BLOCK": "block-line-A\nblock-line-B\n\nblock-line-D\n",
          "HMDEMO_SINGLE": "it's-s1ngle"}
LEAKS = ["plain-v4lue", "quo:ted", "5ecret", "block-line", "s1ngle", "c0mment-secret"]
ROOTFUL_ALLOW = {**ALLOW, "rootful": ["hmdemo"]}


def hand_app(env, secret=SECRET, unit=None, mode=0o640):
    """A hand-managed hmdemo: kube file, unit, and the data dir its volume needs."""
    cfg, drv, _, root = env
    kube = root / "cnfg/pods/kube/hmdemo.yaml"
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_bytes(f"{CONFIGMAP}---\n{POD}---\n{secret}".encode())
    kube.chmod(mode)
    u = drv.unit_dir / "hmdemo.kube"
    u.parent.mkdir(parents=True, exist_ok=True)
    u.write_text(unit if unit is not None else UNIT.format(kube=kube))
    (root / "data/hmdemo/data").mkdir(parents=True, exist_ok=True)
    return kube, u


def rcall(env, verb, **req):
    cfg, drv, *_ = env
    return A.handle(cfg, ROOTFUL_ALLOW, drv, {"verb": verb, **req})


def tman(**kw):
    return man(rootful=True, secrets=sorted(VALUES), **kw)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_hand_made_pod_has_no_verb_that_changes_its_owner(env):
    """An app is the agent's from its install; the take-over verbs are gone, not refused."""
    kube, _ = hand_app(env)
    before = kube.read_bytes()
    for verb in ("read", "takeover", "release", "adopt"):
        r = rcall(env, verb, app="hmdemo")
        assert not r["ok"] and "unknown verb" in r["error"], (verb, r)
    assert kube.read_bytes() == before
    st = rcall(env, "status", app="hmdemo")["out"]
    assert st["owner"] == "hand" and "taken_over" not in st


# ------------------------------------------------------------ B1: tags
def test_tags_newest_first_deduplicated_and_capped(env):
    _, drv, call, _ = env
    drv.tags["localhost/hmdemo"] = [f"v{1100 - i}" for i in range(80)] + ["v1100", "bad tag", ""]
    r = call("tags", repo="localhost/hmdemo")
    assert r["ok"] and r["out"]["repo"] == "localhost/hmdemo"
    assert r["out"]["tags"] == [f"v{1100 - i}" for i in range(50)]
    assert ("image_tags", "localhost/hmdemo", False) in drv.calls


def test_tags_rootful_flag_selects_the_store(env):
    _, drv, call, _ = env
    call("tags", repo="localhost/hmdemo", rootful=True)
    assert ("image_tags", "localhost/hmdemo", True) in drv.calls


@pytest.mark.parametrize("req", [
    {"repo": "docker.io/library/alpine"}, {"repo": "localhost"}, {"repo": None}, {"repo": 7},
    {"repo": "localhost/x; rm -rf /"}, {"repo": "localhost/../etc"}, {"repo": "localhost/Up"},
    {"repo": "localhost/x:v1"}, {"repo": "localhost/x", "rootful": "yes"}, {},
])
def test_tags_refusals(env, req):
    r = env[2]("tags", **req)
    assert not r["ok"] and ("repo" in r["error"] or "rootful" in r["error"])
    assert not any(c[0] == "image_tags" for c in env[1].calls)


# ------------------------------------------------------------ remove (B3)
def test_remove_undeploys_and_keeps_data(env):
    cfg, drv, call, root = env
    assert call("fs.ensure", app="hmdemo", manifest=man(secrets=["API_KEY"]))["ok"]
    assert call("apply", app="hmdemo", manifest=man(secrets=["API_KEY"]),
                secrets={"API_KEY": "synthetic"})["ok"]
    assert "confirm" in call("remove", app="hmdemo")["error"]
    assert "keep or aside" in call("remove", app="hmdemo", confirm="hmdemo", data="drop")["error"]
    r = call("remove", app="hmdemo", confirm="hmdemo")
    assert r["ok"] and r["out"]["removed"] and not r["out"]["data_moved"]
    assert not (root / "cnfg/apps/kube/hmdemo.yaml").exists()
    assert not (drv.unit_dir / "hmdemo.kube").exists()
    assert not (root / "cnfg/pods/hmc-agent/hmdemo").exists()
    kept = Path(r["out"]["state_kept"])
    assert kept.parent == root / "cnfg/pods/hmc-agent/.removed" and (kept / "current.json").exists()
    assert "hmdemo-secret" not in drv.secrets
    assert (root / "data/hmdemo/data").is_dir()
    assert call("status", app="hmdemo")["out"]["owner"] == "absent"


def test_remove_drops_the_access_policy(env):
    """hmart, 2026-11-14: the policy outlived the app, kept for a re-enrollment that never comes."""
    cfg, drv, call, root = env
    assert call("fs.ensure", app="hmdemo", manifest=man())["ok"]
    assert call("apply", app="hmdemo", manifest=man())["ok"]
    policy = A.web_access_path(cfg, "hmdemo")
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(A.web_access_text("hmdemo", ["10.0.0.0/24"]))
    assert call("remove", app="hmdemo", confirm="hmdemo")["ok"]
    assert not policy.exists()


def test_remove_moves_data_aside(env):
    cfg, drv, call, root = env
    assert call("fs.ensure", app="hmdemo", manifest=man())["ok"]
    assert call("apply", app="hmdemo", manifest=man())["ok"]
    r = call("remove", app="hmdemo", confirm="hmdemo", data="aside")
    assert r["ok"] and r["out"]["data_moved"]
    assert not (root / "data/hmdemo").exists()
    assert (Path(r["out"]["data_kept"]) / "data").is_dir()
    assert Path(r["out"]["data_kept"]).parent == root / "data/.wiped"


def test_remove_clears_a_failed_rootful_first_deploy(env):
    """HMC#315: a first deploy that failed wrote its kube file and unit but no current.json;
    remove must stop the rootful unit, not default to rootless and leave it restarting."""
    cfg, drv, call, root = env
    kube = root / "cnfg/pods/kube/hmdemo.yaml"
    kube.parent.mkdir(parents=True, exist_ok=True)
    kube.write_text(f"{A.MARKER}\n")
    drv.unit_dir.mkdir(parents=True, exist_ok=True)
    (drv.unit_dir / "hmdemo.kube").write_text(f"{A.MARKER}\n")
    r = call("remove", app="hmdemo", confirm="hmdemo")
    assert r["ok"], r
    assert ("remove_unit", "hmdemo", True) in drv.calls
    assert not kube.exists() and not (drv.unit_dir / "hmdemo.kube").exists()
    assert call("status", app="hmdemo")["out"]["owner"] == "absent"


def test_only_a_throwaway_app_loses_its_data(env):
    """HMC#507: an inflow run's instance goes with its data and its state; no other app can."""
    cfg, drv, call, root = env
    assert "<app>load" in call("fs.ensure", app="hmdemo", manifest=man(), throwaway=True)["error"]
    assert call("fs.ensure", app="hmdemo", manifest=man())["ok"]
    assert call("apply", app="hmdemo", manifest=man())["ok"]
    r = call("remove", app="hmdemo", confirm="hmdemo", data="delete")
    assert "not a throwaway" in r["error"] and (root / "data/hmdemo/data").is_dir()
    m = man(secrets=["API_KEY"])
    assert call("fs.ensure", app="hmdemoload", manifest=m, throwaway=True)["ok"]
    assert call("apply", app="hmdemoload", manifest=m, secrets={"API_KEY": "synthetic"})["ok"]
    assert call("apply", app="hmdemoload", manifest=m, keep_secret=True)["ok"]
    (root / "data/hmdemoload/data/x").write_text("x")
    r = call("remove", app="hmdemoload", confirm="hmdemoload", data="delete")
    assert r["ok"] and r["out"]["data_kept"] is None, r
    assert not (root / "data/hmdemoload").exists()
    assert not (root / "cnfg/pods/hmc-agent/hmdemoload").exists()
    assert not list((root / "cnfg/pods/hmc-agent").glob(".removed/hmdemoload*"))
    assert "hmdemoload-secret" not in drv.secrets


def test_a_throwaway_app_starts_empty_and_goes_without_a_unit(env):
    cfg, drv, call, root = env
    (root / "data/hmdemoload").mkdir(parents=True)
    assert "already here" in call("fs.ensure", app="hmdemoload", manifest=man(), throwaway=True)["error"]
    assert "not a throwaway" in call("remove", app="hmdemoload", confirm="hmdemoload", data="delete")["error"]
    (root / "data/hmdemoload").rmdir()
    assert call("fs.ensure", app="hmdemoload", manifest=man(), throwaway=True)["ok"]
    assert call("remove", app="hmdemoload", confirm="hmdemoload", data="delete")["ok"]
    assert not (root / "data/hmdemoload").exists()


def test_remove_refuses_absent_hand_and_hmc(env):
    cfg, drv, call, root = env
    assert "not deployed" in call("remove", app="hmdemo", confirm="hmdemo")["error"]
    assert "stays hand" in call("remove", app="hmc", confirm="hmc")["error"]
    hand_app(env)
    assert "hand-managed" in rcall(env, "remove", app="hmdemo", confirm="hmdemo")["error"]


# ------------------------------------------------------------ A8 capabilities
@pytest.mark.parametrize("rootful", [False, True])
def test_capabilities_add_beside_drop_all_on_app_and_sidecars(env, rootful):
    cfg = env[0]
    allow = {**ALLOW, "rootful": ["hmdemo"]}
    m = A.validate("hmdemo", man(capabilities=["SETUID", "CHOWN", "SETGID"], rootful=rootful,
                                 sidecars=[{"name": "worker", "command": ["w"]}]), allow)
    assert m["capabilities"] == ["CHOWN", "SETGID", "SETUID"]      # the agent's order
    pod = yaml.safe_load(A.render(cfg, "hmdemo", m))
    app, side = pod["spec"]["containers"][:2]
    want = {"drop": ["ALL"], "add": ["CHOWN", "SETGID", "SETUID"]}
    assert app["securityContext"]["capabilities"] == want
    assert side["securityContext"]["capabilities"] == want
    assert app["securityContext"]["allowPrivilegeEscalation"] is False


def test_no_capabilities_renders_drop_all_only(env):
    m = A.validate("hmdemo", man(capabilities=[]), ALLOW)
    pod = yaml.safe_load(A.render(env[0], "hmdemo", m))
    assert pod["spec"]["containers"][0]["securityContext"]["capabilities"] == {"drop": ["ALL"]}


def test_postgres_and_tunnel_never_get_the_apps_capabilities(env):
    m = A.validate("hmdemo", man(capabilities=list(A.CAPABILITIES), **PG), ALLOW)
    pod = yaml.safe_load(A.render(env[0], "hmdemo", m))
    pg = next(c for c in pod["spec"]["containers"] if c["name"] == "postgres")
    assert pg["securityContext"]["capabilities"] == {"drop": ["ALL"]}


def test_a_current_manifest_from_before_capabilities_still_renders(env):
    m = A.validate("hmdemo", man(), ALLOW)
    old = {k: v for k, v in m.items() if k != "capabilities"}
    assert A.render(env[0], "hmdemo", old) == A.render(env[0], "hmdemo", m)


# ------------------------------------------------------------ S7a D4 host grant
GRANT = {"paths": {"/": "ro", "/data/backups": "rw"}, "devices": ["/dev/fuse"],
         "capabilities": ["DAC_READ_SEARCH", "SYS_ADMIN"]}
HOST = {"paths": [{"path": "/", "mount": "/host_root", "readonly": True},
                  {"path": "/data/backups", "mount": "/host_data/backups", "readonly": False}],
        "devices": ["/dev/fuse"]}


def granted(**kw):
    return {**ALLOW, "rootful": ["bckp"], "host": {"bckp": {**GRANT, **kw}}}


def test_host_grant_admits_paths_devices_and_host_capabilities(env):
    m = A.validate("bckp", man(rootful=True, host=HOST,
                               capabilities=["SYS_ADMIN", "CHOWN", "DAC_READ_SEARCH"]), granted())
    assert m["capabilities"] == ["CHOWN", "DAC_READ_SEARCH", "SYS_ADMIN"]
    pod = yaml.safe_load(A.render(env[0], "bckp", m))
    c = pod["spec"]["containers"][0]
    assert {"name": "host-1", "mountPath": "/host_root", "readOnly": True} in c["volumeMounts"]
    assert {"name": "host-2", "mountPath": "/host_data/backups"} in c["volumeMounts"]
    assert {"name": "dev-1", "mountPath": "/dev/fuse"} in c["volumeMounts"]
    vols = {v["name"]: v["hostPath"] for v in pod["spec"]["volumes"]}
    assert vols["host-1"] == {"path": "/", "type": "Directory"}
    assert vols["dev-1"] == {"path": "/dev/fuse", "type": "CharDevice"}
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert "privileged" not in c["securityContext"]


def test_a_block_device_renders_as_one(env, monkeypatch):
    """HMC#315: podman refused smartctl's /dev/sda typed CharDevice; a disk is a block device."""
    m = A.validate("bckp", man(rootful=True, host=HOST,
                               capabilities=["SYS_ADMIN", "CHOWN", "DAC_READ_SEARCH"]), granted())
    monkeypatch.setattr(A.Path, "is_block_device", lambda self: str(self) == "/dev/fuse")
    vols = {v["name"]: v["hostPath"] for v in yaml.safe_load(A.render(env[0], "bckp", m))["spec"]["volumes"]}
    assert vols["dev-1"] == {"path": "/dev/fuse", "type": "BlockDevice"}


@pytest.mark.parametrize("app,allow,kw,why", [
    ("bckp", {**ALLOW, "rootful": ["*"]}, {"host": HOST}, "no host grant"),
    ("bckp", {**granted(), "rootful": []}, {"host": HOST}, "rootful"),
    ("bckp", {**ALLOW, "rootful": ["*"], "host": {"*": GRANT}}, {"host": HOST}, "no host grant"),
    ("other", {**granted(), "rootful": ["*"]}, {"host": HOST}, "no host grant"),
    ("bckp", granted(), {"host": {"paths": [{"path": "/etc", "mount": "/e", "readonly": True}]}},
     "/etc is not in"),
    ("bckp", granted(), {"host": {"paths": [{"path": "/", "mount": "/r", "readonly": False}]}},
     "granted read-only"),
    ("bckp", granted(), {"host": {"devices": ["/dev/kvm"]}}, "/dev/kvm is not in"),
    ("bckp", granted(), {"host": {"devices": ["/dev/../etc"]}}, "host.devices"),
    ("bckp", granted(), {"host": {"paths": [{"path": "/", "mount": "/data", "readonly": True}]}},
     "used twice"),
    ("bckp", granted(), {"host": {"pid": True}}, "host: {paths, devices, podman_socket}"),
    ("bckp", granted(capabilities=["DAC_READ_SEARCH"]), {"capabilities": ["SYS_ADMIN"]},
     "SYS_ADMIN for bckp is not in"),
    ("hmdemo", {**ALLOW, "rootful": ["*"]}, {"capabilities": ["SYS_ADMIN"]}, "not in the operator's host grant"),
    ("bckp", granted(), {"capabilities": ["NET_ADMIN"]}, "capabilities: distinct names"),
])
def test_host_grant_refusals(app, allow, kw, why):
    with pytest.raises(A.Refused, match=re.escape(why)):
        A.validate(app, man(rootful=True, **kw), allow)


def test_apply_refuses_a_missing_host_path_and_never_makes_it(env, tmp_path_factory):
    cfg, drv, _, root = env
    there = tmp_path_factory.mktemp("hostsrc")
    gone = there / "gone"
    allow = granted(paths={str(there): "ro", str(gone): "rw"}, devices=["/dev/null"])
    host = {"paths": [{"path": str(there), "mount": "/src", "readonly": True},
                      {"path": str(gone), "mount": "/repo", "readonly": False}],
            "devices": ["/dev/null"]}

    def call(verb, **req):
        return A.handle(cfg, allow, drv, {"verb": verb, **req})
    m = man(rootful=True, host=host, ports=[])
    assert call("fs.ensure", app="bckp", manifest=m)["ok"]
    r = call("apply", app="bckp", manifest=m)
    assert not r["ok"] and f"host path or device missing ({gone})" in r["error"]
    assert not gone.exists()
    gone.mkdir()
    assert call("apply", app="bckp", manifest=m)["ok"]
    # rollback re-validates against today's allowlist: a withdrawn grant refuses
    assert call("apply", app="bckp", manifest={**m, "image": "localhost/hmdemo:v1001"})["ok"]
    r = A.handle(cfg, {**allow, "host": {}}, drv, {"verb": "rollback", "app": "bckp"})
    assert not r["ok"] and "no host grant" in r["error"]


def test_a_current_manifest_from_before_host_still_renders(env):
    m = A.validate("hmdemo", man(), ALLOW)
    old = {k: v for k, v in m.items() if k != "host"}
    assert A.render(env[0], "hmdemo", old) == A.render(env[0], "hmdemo", m)


def test_example_allowlist_carries_no_host_grant():
    allow = json.loads((AGENT / "allow.example.json").read_text())
    assert allow.get("host") == {}


# ------------------------------------------------------------ run (S7a D5a)
def test_run_is_a_one_off_from_the_current_manifest(env):
    _, drv, call, root = env
    deploy(call, readonly_root=True, tmpfs=[{"mount": "/tmp", "size_mb": 16}],
           limits={"memory": "64Mi"})
    r = call("run", app="hmdemo", argv=["python3", "-c", "print(1)"], stdin='{"op": "read"}')
    assert r["ok"] and r["out"]["exit"] == 0
    args, stdin = drv.ran[-1]
    assert stdin == '{"op": "read"}'
    assert args[args.index("--entrypoint") + 1] == "python3"
    assert args[args.index("--user") + 1] == "1000" and "--read-only" in args
    assert f"{root}/data/hmdemo/data:/data" in args and "/tmp:size=16m" in args
    assert args[-3:] == ["localhost/hmdemo:v1000", "-c", "print(1)"]
    # nothing beyond the app's own data: no port, env or capability
    assert "--cap-drop" in args and not any(a.startswith(("--secret", "-p", "--env")) for a in args)


def test_run_refuses_what_is_not_deployed_or_malformed(env):
    _, _, call, _ = env
    assert "not deployed" in call("run", app="hmdemo", argv=["true"])["error"]
    deploy(call)
    assert not call("run", app="hmdemo", argv=[])["ok"]
    assert not call("run", app="hmdemo", argv=["x"] * 17)["ok"]
    assert not call("run", app="hmdemo", argv=["true"], stdin="x" * (A.RUN_TEXT_MAX + 1))["ok"]


def test_run_answers_a_failing_script_and_keeps_stdin_out_of_the_audit(env, capsys):
    _, drv, call, _ = env
    deploy(call)
    drv.run_answer = lambda args, stdin: (2, "", "Traceback ...\nValueError: bad code")
    r = call("run", app="hmdemo", argv=["python3"], stdin='{"apikey": "s3cr3t-value"}')
    assert r["ok"] and r["out"]["exit"] == 2 and r["out"]["stderr"].endswith("bad code")
    err = capsys.readouterr().err
    assert "verb=run app=hmdemo" in err and "s3cr3t-value" not in err


# ------------------------------------------------------------ seed (docs/architecture.md)
ROOT = __import__("os").geteuid() == 0


def _restored(root, name="hmc-hmdemo-1792487592", uid=40000):
    """What zerobyte's restore leaves: the app directory's contents, owned by the old host's uids
    (40000: inside CI's 65536 mapped uids, and not what this host gives the app)."""
    import os
    src = root / "data/restore" / name
    (src / "data" / "db").mkdir(parents=True)
    (src / "data" / "db" / "app.sqlite").write_bytes(b"x" * 10)
    (src / "config").mkdir()
    (src / "notes.txt").write_text("kept")
    if ROOT:
        for p in [src / "data", src / "data/db", src / "data/db/app.sqlite", src / "config", src / "notes.txt"]:
            os.lchown(p, uid, uid)
        os.lchown(src / "data/db/app.sqlite", 0, 0)     # an owner the old host gave by hand: left, counted
    return src


def test_seed_moves_a_restore_into_the_empty_layout_owned_as_this_host_owns_it(env):
    cfg, drv, call, root = env
    assert call("fs.ensure", app="hmdemo", manifest=man())["ok"]
    src = _restored(root)
    r = call("seed", app="hmdemo", manifest=man(), source=src.name)
    assert r["ok"], r
    out, dst = r["out"], root / "data/hmdemo"
    assert out["moved"] == ["config", "data", "notes.txt"] and not src.exists()
    assert (dst / "data/db/app.sqlite").read_bytes() == b"x" * 10 and (dst / "notes.txt").read_text() == "kept"
    assert out["bytes"] == 14
    if ROOT:
        app_uid = drv.host_uid(1000, False)
        assert (dst / "data/db").stat().st_uid == app_uid == (dst / "data").stat().st_uid
        assert (dst / "config").stat().st_uid == app_uid
        assert (dst / "notes.txt").stat().st_uid == dst.stat().st_uid      # no layout dir: the base's owner
        assert (dst / "data/db/app.sqlite").stat().st_uid == 0 and out["other_owner"] == 1


def test_seed_never_writes_over_data(env):
    cfg, drv, call, root = env
    call("fs.ensure", app="hmdemo", manifest=man())
    (root / "data/hmdemo/data/old.db").write_text("live")
    src = _restored(root)
    r = call("seed", app="hmdemo", manifest=man(), source=src.name)
    assert not r["ok"] and "holds data already" in r["error"]
    assert src.exists() and (root / "data/hmdemo/data/old.db").read_text() == "live"


def test_seed_refuses_a_deployed_app_and_a_source_outside_the_restore_area(env):
    cfg, drv, call, root = env
    call("fs.ensure", app="hmdemo", manifest=man())
    src = _restored(root)
    for bad in ("../hmtree", "hmc-hmtree-1", "hmc-hmdemo-x", None):
        r = call("seed", app="hmdemo", manifest=man(), source=bad)
        assert not r["ok"] and "source:" in r["error"]
    assert "not a directory" in call("seed", app="hmdemo", manifest=man(), source="hmc-hmdemo-1")["error"]
    assert call("apply", app="hmdemo", manifest=man())["ok"]
    r = call("seed", app="hmdemo", manifest=man(), source=src.name)
    assert not r["ok"] and "is deployed" in r["error"] and src.exists()


# ------------------------------------------------------------ hmc_key (contract 1.65 App state)
KEY = "hma_" + "k" * 43


def test_hmc_key_is_its_own_secret_and_an_env_from_it(env):
    cfg, drv, call, _ = env
    hk = {"hmc_key": {"env": "HMDEMO_HMC_APP_KEY"}}
    call("fs.ensure", app="hmdemo", manifest=man())
    r = call("apply", app="hmdemo", manifest=man(resources=hk))
    assert not r["ok"] and "send app_key" in r["error"]
    assert not call("apply", app="hmdemo", manifest=man(resources=hk), app_key="hma_short")["ok"]
    assert not call("apply", app="hmdemo", manifest=man(), app_key=KEY)["ok"]
    assert call("apply", app="hmdemo", manifest=man(resources=hk), app_key=KEY)["ok"]
    assert ("put_secret", "hmdemo", "hmdemo-hmc") in drv.calls
    assert drv.secrets["hmdemo-hmc"] == {"HMDEMO_HMC_APP_KEY": KEY}
    y = A.render(cfg, "hmdemo", A.validate("hmdemo", man(resources=hk), ALLOW))
    assert 'name: "hmdemo-hmc"' in y and KEY not in y
    drv.calls.clear()                                     # an image update keeps the held key
    assert call("apply", app="hmdemo", manifest=man(image="localhost/hmdemo:v1001", resources=hk))["ok"]
    assert not [c for c in drv.calls if c[0] == "put_secret"]
    assert call("apply", app="hmdemo", manifest=man())["ok"]
    assert [c for c in drv.calls if c[0] == "remove_secret" and "hmdemo-hmc" in c]


def test_hmc_key_env_must_be_its_own_name():
    for bad in ({"env": "HMDEMO_TOKEN"}, {"env": "HMDEMO_HMC_APP_KEY", "x": 1}, {}):
        with pytest.raises(A.Refused):
            A.validate("hmdemo", man(resources={"hmc_key": bad}), ALLOW)
    with pytest.raises(A.Refused):
        A.validate("hmdemo", man(env={"HMDEMO_HMC_APP_KEY": "x"}, resources={"hmc_key": {"env": "HMDEMO_HMC_APP_KEY"}}), ALLOW)
