"""Deployment settings as a delta (docs/architecture.md, app/overrides.py): RFC 7386 both ways,
the house keys kept out of the delta, and the 3-way conflict rule."""
from app import overrides as O

BASE = {"image": "r/a:v1", "secrets": ["K"], "rootful": False,
        "env": {"A": "1", "B": "2", "APP_HMC_JWKS": "{}", "APP_BASE_PATH": "/a"},
        "limits": {"memory": "2Gi", "cpu": "1000m"}, "volumes": [{"name": "data", "mount": "/d"}]}


def test_merge_follows_rfc7386():
    assert O.merge({"a": 1, "b": {"c": 2}}, {"b": {"c": None, "d": 3}}) == {"a": 1, "b": {"d": 3}}
    assert O.merge({"l": [1, 2]}, {"l": [3]}) == {"l": [3]}      # lists replaced whole
    assert O.merge({"a": 1}, {"a": {"x": 1}}) == {"a": {"x": 1}}
    src = {"a": {"b": 1}}
    O.merge(src, {"a": {"b": None}})
    assert src == {"a": {"b": 1}}                                # inputs untouched


def test_diff_round_trips():
    target = {**BASE, "env": {"A": "9", "C": "3"}, "limits": {"memory": "3Gi"}, "new": [1]}
    patch = O.diff(BASE, target)
    assert O.merge(BASE, patch) == target
    assert patch["env"] == {"A": "9", "B": None, "C": "3", "APP_HMC_JWKS": None, "APP_BASE_PATH": None}
    assert O.diff(BASE, BASE) == {}


def test_house_keys_never_in_the_delta():
    eff = {**BASE, "image": "r/a:v9", "secrets": ["K", "L"],
           "env": {**BASE["env"], "APP_HMC_JWKS": '{"keys":[]}'}, "resources": {"tunnel": {"x": 1}}}
    assert O.delta(BASE, eff) == {}
    out = O.compose(BASE, {"env": {"A": "5", "APP_HMC_JWKS": "evil"}, "image": "evil"}, eff)
    assert out["image"] == "r/a:v9" and out["secrets"] == ["K", "L"]
    assert out["env"]["APP_HMC_JWKS"] == '{"keys":[]}' and out["env"]["A"] == "5"
    assert out["resources"] == {"tunnel": {"x": 1}}


def test_override_survives_a_baseline_change():
    mine = O.compose(BASE, {"limits": {"cpu": "4000m"}}, BASE)
    ov = O.delta(BASE, mine)
    new = {**BASE, "image": "r/a:v2", "limits": {"memory": "3Gi", "cpu": "1000m"}, "env": {**BASE["env"], "N": "x"}}
    assert O.conflicts(BASE, new, ov) == []
    out = O.compose(new, ov, new)
    assert out["limits"] == {"memory": "3Gi", "cpu": "4000m"} and out["env"]["N"] == "x"


def test_conflict_only_when_both_sides_changed_the_key():
    ov = {"limits": {"memory": "4Gi"}, "env": {"B": None}}
    new = {**BASE, "limits": {"memory": "3Gi", "cpu": "1000m"}}
    cs = O.conflicts(BASE, new, ov)
    assert [c["path"] for c in cs] == [("limits", "memory")]
    assert cs[0]["mine"] == "4Gi" and cs[0]["was"] == "2Gi" and cs[0]["shipped"] == "3Gi"
    # the image now ships what the operator had: nothing to ask
    assert O.conflicts(BASE, {**BASE, "limits": {"memory": "4Gi"}}, {"limits": {"memory": "4Gi"}}) == []


def test_without_a_baseline_every_difference_is_asked():
    cur = {**BASE, "env": {**BASE["env"], "DB": "mine.db"}, "run_as": 10172}
    new = {**BASE, "run_as": 10160, "limits": {"memory": "3Gi", "cpu": "1000m"}}
    cs = O.conflicts(None, new, O.delta(new, cur))
    keys = {O.label(c["path"]) for c in cs}
    assert keys == {"env.DB", "run_as", "limits.memory"}
    assert all(c["was"] is O.MISSING for c in cs)


def test_drop_prunes_empty_parents():
    assert O.drop({"a": {"b": 1}, "c": 2}, ("a", "b")) == {"c": 2}
    assert O.drop({"a": {"b": 1, "d": 2}}, ("a", "b")) == {"a": {"d": 2}}
    assert O.drop({"a": 1}, ("x", "y")) == {"a": 1}
