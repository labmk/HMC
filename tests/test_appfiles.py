"""App files (hm#325 step 3 Part A, docs/architecture.md): a catalogue app's configuration files
in the declarations. The export carries them as lines, the plan of the export is empty, an edit
plans one `files` change, apply writes it through the agent's Files verbs and restarts the app;
an undeclared path is refused, an unreadable file fails the export."""
import pytest

from app import appfiles, catalogue, files
from test_declarations import D, _fake_ops, _held
from test_person_api import H, _bearer

SPECS = ["config/app.yml", "provisioning/"]


@pytest.fixture
def fs(monkeypatch):
    """The agent's `data` root as a dict {path: bytes}; folders are implied by their files."""
    tree = {"hmdemo/config/app.yml": b"a: 1\nb: 2\n",
            "hmdemo/provisioning/alerting/rules.yaml": b"rules: []\n",
            "hmdemo/provisioning/top.yaml": b"x\n",
            "hmdemo/config/token": b"secret-not-listed\n"}
    made = []

    def listing(who, root, path):
        pre = path.rstrip("/") + "/"
        names = {}
        for p in tree:
            if p.startswith(pre):
                head, _, rest = p[len(pre):].partition("/")
                names[head] = "dir" if rest else "file"
        if not names and not any(m == path for m in made):
            raise files.Refused("files: No such file or directory")
        return {"entries": [{"name": n, "type": t} for n, t in sorted(names.items())]}

    def download(who, root, path):
        if path not in tree:
            raise files.Refused(f"files: {path}: No such file or directory")
        return len(tree[path]), iter([tree[path]])

    def upload(who, root, path, name, fh, overwrite=False):
        tree[f"{path}/{name}"] = fh.read()

    def act(who, f):
        made.append(f"{f['path']}/{f['name']}")
        return "files-made"

    monkeypatch.setattr(files, "listing", listing)
    monkeypatch.setattr(files, "download", download)
    monkeypatch.setattr(files, "upload", upload)
    monkeypatch.setattr(files, "act", act)
    real = catalogue.entry_of
    monkeypatch.setattr(catalogue, "entry_of",
                        lambda app: ({}, {"name": app, "files": SPECS}) if app == "hmdemo" else real(app))
    tree["made"] = made
    return tree


def _restarts(monkeypatch):
    from app import ops
    done = []

    def restart(app_, who, op=None):
        n = ops._start(app_, "restart", "t", None, None)
        ops._set(n, "ok")
        done.append(app_)
        return n
    monkeypatch.setattr(ops, "restart", restart)
    return done


def test_export_carries_files_and_plans_to_nothing(admin, fs):
    tok = _bearer(admin)
    _held()
    doc = admin.get(D, headers=H(tok)).json()
    got = doc["apps"]["hmdemo"]["files"]
    assert got == {"config/app.yml": ["a: 1", "b: 2", ""],
                   "provisioning/alerting/rules.yaml": ["rules: []", ""], "provisioning/top.yaml": ["x", ""]}
    assert "secret-not-listed" not in str(doc)                  # a file beside it is not listed
    assert admin.post(D + "/plan", headers=H(tok), json=doc).json() == {"changes": []}


def test_edit_plans_one_change_and_apply_writes_and_restarts(admin, fs, monkeypatch):
    tok = _bearer(admin)
    _held()
    _fake_ops(monkeypatch)
    restarted = _restarts(monkeypatch)
    want = {"declarations": 1, "apps": {"hmdemo": {"files": {
        "config/app.yml": ["a: 1", "b: 3", "c: 4", ""],
        "provisioning/new/one.yaml": ["n", ""]}}}}
    ch = admin.post(D + "/plan", headers=H(tok), json=want).json()["changes"]
    assert ch == [
        {"part": "files", "key": "hmdemo:config/app.yml", "from": "2 lines", "to": "3 lines", "apply": True},
        {"part": "files", "key": "hmdemo:provisioning/new/one.yaml", "from": "absent", "to": "1 line", "apply": True}]
    r = admin.post(D + "/apply", headers=H(tok), json=want).json()
    assert r["applied"] == ["hmdemo:config/app.yml", "hmdemo:provisioning/new/one.yaml"] and r["failed"] == {}
    assert fs["hmdemo/config/app.yml"] == b"a: 1\nb: 3\nc: 4\n"
    assert fs["hmdemo/provisioning/new/one.yaml"] == b"n\n"
    assert fs["made"] == ["hmdemo/provisioning/new"]            # its folder made first
    assert restarted == ["hmdemo"]                              # once, for both files
    assert r["changes"] == []


def test_files_with_an_update_restart_through_the_update(admin, fs, monkeypatch):
    tok = _bearer(admin)
    _held()
    done = _fake_ops(monkeypatch)
    restarted = _restarts(monkeypatch)
    want = {"declarations": 1, "apps": {"hmdemo": {"tag": "v1030", "files": {"config/app.yml": ["z", ""]}}}}
    admin.post(D + "/apply", headers=H(tok), json=want)
    assert done == [("update", "hmdemo", "v1030")] and restarted == []
    assert fs["hmdemo/config/app.yml"] == b"z\n"


def test_undeclared_path_and_bad_lines_are_refused(admin, fs):
    tok = _bearer(admin)
    _held()
    for files_ in ({"config/token": ["x"]}, {"../etc/passwd": ["x"]}, {"provisioning/": ["x"]},
                   {"config/app.yml": "a: 1"}, {"config/app.yml": ["a\nb"]}):
        doc = {"declarations": 1, "apps": {"hmdemo": {"files": files_}}}
        r = admin.post(D + "/plan", headers=H(tok), json=doc)
        assert r.status_code == 400, files_


def test_unreadable_file_fails_export_and_holds_the_plan(admin, fs, monkeypatch):
    tok = _bearer(admin)
    _held()
    fs["hmdemo/config/app.yml"] = b"\xff\xfe"
    r = admin.get(D, headers=H(tok))
    assert r.status_code == 502 and "not UTF-8" in r.json()["error"]
    want = {"declarations": 1, "apps": {"hmdemo": {"files": {"config/app.yml": ["a", ""]}}}}
    ch = admin.post(D + "/plan", headers=H(tok), json=want).json()["changes"]
    assert ch[0]["apply"] is False and "not UTF-8" in ch[0]["why"]


def test_catalogue_checks_files():
    base = {"name": "x", "health": None, "path": False, "port": None,
            "manifest": {"image": "r/x:1", "volumes": [{"name": "config", "mount": "/c"},
                                                       {"name": "host", "mount": "/h", "path": "/etc"}]}}
    ok = catalogue._files_errors("$", {**base, "files": ["config/a.yml", "config/sub/"]})
    assert ok == []
    for bad in ([], ["a.yml"], ["host/x"], ["other/x"], ["config/../x"], ["config/a", "config/a"], "config/a"):
        assert catalogue._files_errors("$", {**base, "files": bad}), bad
    for doc in catalogue.entries().values():                    # the shipped entries are sound
        assert catalogue.entry_errors(doc, doc["product"]) == []
    assert appfiles.size(["a", ""]) == "1 line" and appfiles.size(["a", "b"]) == "2 lines"


def test_starters_are_files_of_their_apps():
    # each one the declarations carry once written; Prometheus, the prober and Grafana's data
    # source did not start on a new host without them (Part D VM pair)
    assert set(catalogue.starters("prometheus")) == {"config/prometheus.yml"}
    assert set(catalogue.starters("blackbox")) == {"config/config.yml"}
    # and the site-board instruction (2.98.0; Grafana no longer provisions the folder, 2.99.0)
    assert set(catalogue.starters("grafana")) == {"provisioning/datasources/prometheus.yml",
                                                  "provisioning/dashboards/site/README.txt"}
    for d in catalogue.STARTERS.iterdir():
        assert catalogue.entry_of(d.name), d.name
        for key in catalogue.starters(d.name):
            assert appfiles.declared(d.name, key), (d.name, key)
    assert catalogue.starters("hmdemo") == {}


def test_a_starter_never_writes_over_a_file(fs):
    assert appfiles.write_new(H, "hmdemo", "config/app.yml", ["a: 9"]) is False
    assert fs["hmdemo/config/app.yml"] == b"a: 1\nb: 2\n"
    assert appfiles.write_new(H, "hmdemo", "provisioning/datasources/p.yml", ["x: 1", ""]) is True
    assert fs["hmdemo/provisioning/datasources/p.yml"] == b"x: 1\n"
