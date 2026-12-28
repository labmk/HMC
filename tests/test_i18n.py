"""HMC's translations (hmkit blocks/i18n.md): the catalogues agree with en.json, every key the
code asks for exists, no scope shadows the translator, and a page follows the request's language."""
import ast
import json
import re
from pathlib import Path

from app import db, central, i18n
from conftest import ADMIN

ROOT = Path(__file__).resolve().parent.parent
FIELD = re.compile(r"{(\w*)")


def _files():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(i18n.DIR.glob("*.json"))}


def test_every_catalogue_has_the_english_keys_and_placeholders():
    files = _files()
    en = files["en"]["strings"]
    assert {"en", "de", "ru"} <= set(files)
    for code, data in files.items():
        assert data["_meta"]["code"] == code and data["_meta"]["label"], code
        strings = data["strings"]
        assert not set(en) - set(strings), (code, "gap", sorted(set(en) - set(strings)))
        assert not set(strings) - set(en), (code, "orphan", sorted(set(strings) - set(en)))
        for key, text in strings.items():
            assert set(FIELD.findall(text)) == set(FIELD.findall(en[key])), (code, key)


def _calls():
    """(file, line, literal key or f-string prefix + "*") for every t(...) and pages.th(...) in
    app/; th's own body passes its key on, and its callers are checked instead."""
    for path in sorted((ROOT / "app").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        inner = {id(n) for d in ast.walk(tree) if isinstance(d, ast.FunctionDef) and d.name == "th" for n in ast.walk(d)}
        for node in ast.walk(tree):
            if id(node) in inner:
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("t", "th") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant):
                    yield path.name, node.lineno, arg.value
                elif isinstance(arg, ast.JoinedStr) and isinstance(arg.values[0], ast.Constant):
                    yield path.name, node.lineno, arg.values[0].value + "*"
                else:
                    yield path.name, node.lineno, None


def test_every_key_the_code_asks_for_exists():
    en = _files()["en"]["strings"]
    calls = list(_calls())
    assert calls
    for name, line, key in calls:
        assert key, f"{name}:{line}: t() needs a literal key or an f-string with a literal prefix"
        if key.endswith("*"):
            assert any(k.startswith(key[:-1]) for k in en), (name, line, key)
        else:
            assert key in en, (name, line, key)


def test_no_scope_binds_t_and_calls_the_translator():
    """A local `t` makes every t('...') in its scope a call on something else: hmtree's dialog
    threw on open (hmkit blocks/i18n.md). Python scopes are functions, lambdas and comprehensions."""
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ListComp, ast.SetComp,
              ast.DictComp, ast.GeneratorExp)
    bad = []
    for path in sorted((ROOT / "app").glob("*.py")):
        for scope in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(scope, scopes):
                continue
            names = list(ast.walk(scope))
            binds = any(isinstance(n, ast.Name) and n.id == "t" and isinstance(n.ctx, ast.Store) for n in names) \
                or any(isinstance(n, ast.arg) and n.arg == "t" for n in names)
            calls = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "t" for n in names)
            if binds and calls:
                bad.append(f"{path.name}:{scope.lineno}")
    assert not bad, bad


def test_pick_ranks_by_q_and_ignores_what_hmc_does_not_ship():
    assert i18n.pick("de-DE,de;q=0.9,en;q=0.8") == "de"
    assert i18n.pick("fr-FR, ru;q=0.5, en;q=0.7") == "en"
    assert i18n.pick("fr") is None and i18n.pick(None) is None
    assert i18n.choose("fr", lambda: "ru") == "ru"
    assert i18n.choose("fr", lambda: "hy") == "en"


def test_a_page_follows_the_request_language(admin):
    de = admin.get("/_hmc/people", headers={"Accept-Language": "de-DE,de;q=0.9"})
    assert '<html lang="de">' in de.text and ">Personen</a>" in de.text and ">Abmelden</button>" in de.text
    assert "Accept-Language" in de.headers["vary"]
    ru = admin.get("/_hmc/people", headers={"Accept-Language": "ru"})
    assert '<html lang="ru">' in ru.text and ">Выйти</button>" in ru.text
    en = admin.get("/_hmc/people", headers={"Accept-Language": "fr"})
    assert '<html lang="en">' in en.text and ">Sign out</button>" in en.text


def test_the_household_language_answers_when_the_browser_names_none_hmc_ships(admin):
    con = db.connect()
    try:
        central.upsert_ref(con, ADMIN, "hm/language", {"value": "de"}, None)
    finally:
        con.close()
    assert '<html lang="de">' in admin.get("/_hmc/people", headers={"Accept-Language": "fr"}).text
    assert '<html lang="ru">' in admin.get("/_hmc/people", headers={"Accept-Language": "ru"}).text


def test_the_account_section_follows_the_request_language(admin):
    """The first menu section with translated bodies (docs/architecture.md): Account, Info and
    Photo sync, their flash, and a translated top-level title still has no Back link."""
    de = admin.get("/_hmc/account?m=email", headers={"Accept-Language": "de"}).text
    assert "<h2>Passphrase ändern</h2>" in de and "E-Mail gespeichert." in de and 'class="hmc-back"' not in de
    assert "Noch keine Apps." in admin.get("/_hmc/info", headers={"Accept-Language": "de"}).text
    ru = admin.get("/_hmc/sync", headers={"Accept-Language": "ru"}).text
    assert "Приложение для фото не установлено" in ru and 'class="hmc-back"' not in ru
    en = admin.get("/_hmc/account?m=email", headers={"Accept-Language": "fr"}).text
    assert "<h2>Change passphrase</h2>" in en and "Email saved." in en


def test_the_receipts_section_follows_the_request_language(admin):
    """Receipts (docs/architecture.md): the list, its filters and its flash in de and ru, a
    translated top-level title without Back, and English as it was."""
    de = admin.get("/_hmc/receipts?m=undone", headers={"Accept-Language": "de"}).text
    assert "<title>Zustellung" in de and "Rückgängig: die App hat es entfernt." in de
    assert "jeder Status" in de and "Keine Zustellungen." in de and 'class="hmc-back"><a href="/_hmc/settings"' in de
    ru = admin.get("/_hmc/receipts", headers={"Accept-Language": "ru"}).text
    assert "любой статус" in ru and "Доставок нет." in ru and 'class="hmc-back"' in ru
    en = admin.get("/_hmc/receipts?m=undone", headers={"Accept-Language": "fr"}).text
    assert "any status" in en and "Undone: the app removed it." in en and "No receipts." in en


def test_the_people_section_follows_the_request_language(admin):
    """People (docs/architecture.md): cards, levels, Add and the flash in de and ru; the option
    values stay the stored codes, and English is as it was."""
    de = admin.get("/_hmc/people?m=added", headers={"Accept-Language": "de"}).text
    assert "<title>Personen" in de and "Person hinzugefügt." in de and "Person hinzufügen" in de
    assert 'class="hmc-back"' not in de and ">Admin</span>" in de
    ru = admin.get("/_hmc/people", headers={"Accept-Language": "ru"}).text
    assert "Добавить человека" in ru and "Отображаемое имя" in ru
    en = admin.get("/_hmc/people?m=added", headers={"Accept-Language": "fr"}).text
    assert "Person added." in en and "Add a person" in en and ">admin</span>" in en


def test_the_apps_list_and_an_apps_page_follow_the_request_language(admin):
    """Apps, part one (docs/architecture.md): the list, links and an app's page frame in de
    and ru; English as it was."""
    de = admin.get("/_hmc/registry?m=linked", headers={"Accept-Language": "de"}).text
    assert "<title>Apps" in de and "Link hinzufügen" in de and "Katalog-Apps" in de and 'class="hmc-back"' not in de
    assert "Link hinzugefügt." in de
    ru = admin.get("/_hmc/registry", headers={"Accept-Language": "ru"}).text
    assert "Приложения из каталога" in ru and "Название на плитке" in ru
    en = admin.get("/_hmc/registry?m=linked", headers={"Accept-Language": "fr"}).text
    assert "Catalogue Apps" in en and "Add the link" in en and "Link added. Choose who sees it on People." in en


def test_the_app_store_follows_the_request_language(admin):
    """Apps, part two (docs/architecture.md): the catalogue's tiers and a product's page in de
    and ru; English as it was."""
    de = admin.get("/_hmc/registry/catalogue", headers={"Accept-Language": "de"}).text
    assert "<title>App Store" in de and "Bereitstellen und freigeben" in de
    ru = admin.get("/_hmc/registry/catalogue", headers={"Accept-Language": "ru"}).text
    assert "Развёртывание и доступ" in ru
    en = admin.get("/_hmc/registry/catalogue", headers={"Accept-Language": "fr"}).text
    assert "<title>App Store" in en and "Deploy and expose" in en


def test_an_apps_status_and_redeploy_folds_follow_the_request_language():
    """Apps, part three a (docs/architecture.md): Status and update and Redeploy in de and ru;
    the word typed to stop or restart stays the English verb, which the server compares."""
    from app import pages
    st = {"owner": "hmc", "unit": "active", "image": "reg/x:v0100", "previous": "reg/x:v0090"}
    cfg = {"health_path": "/health", "deadline_s": 60, "manifest": {}}
    rows = [{"id": 1, "started": 0, "kind": "update", "from_image": "", "to_image": "", "state": "rolled_back",
             "detail": "", "snapshot": "", "who": "m"}]

    def folds(lang):
        token = i18n.LANG.set(lang)
        try:
            f = pages.ops_fold("x", st, "", rows, ["v0100", "v0110"], "", cfg, False)
            return f["status"] + f["redeploy"] + pages.control_row("/b", "x", True, False)
        finally:
            i18n.LANG.reset(token)
    de, ru, en = folds("de"), folds("ru"), folds("en")
    assert "Status und Update" in de and "Zurück auf v0090" in de and "zurückgesetzt" in de
    assert "Tippe stop, um x zu stoppen" in de and 'pattern="stop"' in de
    assert "Откатить на v0090" in ru and "Развернуть заново" in ru
    assert "Status and update" in en and "Type restart to restart x" in en and "rolled back" in en


def test_receipts_are_one_list_with_the_day_and_a_next_link():
    """One flat list across days, each row saying its day, then Next for the following page; the
    filters apply on change, the time range is a picker, Show only with JavaScript off."""
    from app import pages
    now = 1_800_000_000
    rows = [{"id": i, "result": "delivered", "via": "upload", "app": "a", "at": now - i * 86400,
             "filename": f"f{i}"} for i in range(14)]
    page = pages.receipts_page(None, rows, ["a"], {"range": "7d"}, now=now, more="/_hmc/receipts?before=1")
    assert page.count('<details class="hmc-range">') == 1 and "<summary>Last 7 days</summary>" in page
    assert "Next 14" in page and "Today " in page and "Yesterday " in page and page.count("hmc-receipt\"") == 14
    assert "data-autosubmit" in page and "<noscript><button" in page
    assert 'href="/_hmc/routing/activity?range=24h"' in page and 'href="/_hmc/routing/activity"' in page   # All time drops it


def test_a_script_says_the_catalogue_words_and_english_pages_carry_none():
    """hmc.js carries each word's English as the fallback of say('js.x', ...); the catalogue's
    English must be the same text, or an English page and a German page would disagree on what
    the English is. Only a page in another language carries the words (data-say)."""
    from app import pages
    en = _files()["en"]["strings"]
    src = (ROOT / "app" / "static" / "hmc.js").read_text(encoding="utf-8")
    pairs = re.findall(r"say\('(js\.[\w.]+)', '((?:[^'\\]|\\.)*)'", src)
    assert len(pairs) > 30
    for key, english in pairs:
        assert en.get(key) == english, (key, english, en.get(key))
    # passkey.js reads the same words, through words()
    for name, fn in (("passkey.js", "words"),):
        src = (ROOT / "app" / "static" / name).read_text(encoding="utf-8")
        found = re.findall(fn + r"\('(js\.[\w.]+)', '((?:[^'\\]|\\.)*)'", src)
        assert found, name
        for key, english in found:
            assert en.get(key) == english, (name, key, english, en.get(key))
    # a passkey refusal's code names its key (passkey.js shows `js.passkey_<code>`)
    codes = set(re.findall(r'Refused\(\d+, [^\n]*?, "(\w+)"', (ROOT / "app" / "passkeys.py").read_text()))
    codes |= set(re.findall(r'code: str = "(\w+)"', (ROOT / "app" / "passkeys.py").read_text()))
    assert len(codes) >= 7 and all(f"js.passkey_{c}" in en for c in codes), codes

    def page(lang):
        token = i18n.LANG.set(lang)
        try:
            return pages.layout("x", "", None)
        finally:
            i18n.LANG.reset(token)
    assert "data-say" not in page("en")
    de = page("de")
    assert 'data-say="' in de and "Kopiert" in de and "view.people" in de
