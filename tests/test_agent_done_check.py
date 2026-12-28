"""S6b done check (docs/architecture.md), on a fake unit tree."""
import sys
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent / "agent"
sys.path.insert(0, str(AGENT))

import done_check as D  # noqa: E402

NAMED = {"rootful": ["bckp", "monhost"], "host_network": ["traefik"]}


def tree(tmp_path, rootful=("bckp", "monhost"), users=None):
    units = tmp_path / D.UNITS
    (units / "users").mkdir(parents=True)
    for n in rootful:
        (units / f"{n}.kube").write_text("")
    for uid, apps in ({"10145": ["hmtrip", "wifi"]} if users is None else users).items():
        (units / "users" / uid).mkdir()
        for n in apps:
            (units / "users" / uid / f"{n}.kube").write_text("")
    return tmp_path


def run(root, allow, down=(), users=None):
    names = users or {"10145": "hmapps", "10144": "hmc"}
    return D.check(root, allow, active=lambda u, unit: unit[:-8] not in down,
                   user_of=names.get)


def test_clean(tmp_path):
    assert run(tree(tmp_path), NAMED) == []


def test_star_is_a_finding_even_when_everything_runs(tmp_path):
    out = run(tree(tmp_path), {"rootful": ["*"], "host_network": ["*"]})
    assert sum('holds "*"' in f for f in out) == 2
    # "*" does not name a rootful unit
    assert "rootful bckp: not named on allow.json rootful" in out


def test_unnamed_rootful_unit(tmp_path):
    out = run(tree(tmp_path, rootful=("bckp", "monhost", "ci")), NAMED)
    assert out == ["rootful ci: not named on allow.json rootful"]


def test_inactive_rootless_unit_names_its_user(tmp_path):
    root = tree(tmp_path, users={"10145": ["hmtrip"], "10144": ["hmc"]})
    assert run(root, NAMED, down=("hmc",)) == ["rootless hmc: hmc unit not active"]


def test_unknown_uid(tmp_path):
    root = tree(tmp_path, users={"10999": ["x"]})
    assert run(root, NAMED) == ["rootless x: uid 10999 has no user"]


def test_main_exit_code(tmp_path, capsys):
    root = tree(tmp_path, rootful=(), users={})
    allow = tmp_path / "allow.json"
    allow.write_text('{"rootful": ["*"], "host_network": []}')
    assert D.main(["--root", str(root), "--allow", str(allow)]) == 1
    assert capsys.readouterr().out.strip().endswith("1 finding(s)")
    allow.write_text('{"rootful": [], "host_network": []}')
    assert D.main(["--root", str(root), "--allow", str(allow)]) == 0
