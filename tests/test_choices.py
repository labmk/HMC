"""A value from a known set is a dropdown, a number a number field: a text
box is left only for open values and typed confirmations. Covers HMC's own settings on the web
and in the native schema, an app's declared settings, and the native Update/Redeploy tag."""
import re

from app import menu, ops, pages, settings
from app.web import _coerce_setting
from test_menu import API
from test_person_api import H, _bearer


def _control(html: str, name: str) -> str:
    m = re.search(rf'<(input|select)\b[^>]*name="{re.escape(name)}"[^>]*>', html)
    assert m, name
    return m.group(0)


def test_space_settings_are_dropdowns_and_number_fields():
    rows = [(k, settings.KEYS[k][3], settings.KEYS[k][4], settings.KEYS[k][1], "default") for k in settings.SPACE]
    html = pages.operations_fold(rows, {"space.journal_max": "750M"})
    assert _control(html, "space.auto").startswith("<select")
    assert '<option value="weekly" selected>Weekly</option>' in html
    assert _control(html, "space.journal_max").startswith("<select")
    assert '<option value="750M" selected>750M</option>' in html        # a value set elsewhere stays
    days = _control(html, "space.image_days")
    assert 'type="number"' in days and 'min="1"' in days and 'max="365"' in days


def test_default_app_offers_the_apps_that_take_uploads():
    rows = [("routing.default_app", "Default target", "", "", "default")]
    html = pages.operations_fold(rows, extra={"routing.default_app": [("", "First app that accepts the type"),
                                                                      ("hmedia", "hmedia")]})
    assert _control(html, "routing.default_app").startswith("<select")
    assert '<option value="" selected>First app that accepts the type</option>' in html


def test_an_app_bool_reads_back_and_saves_as_itself():
    # It was a text box showing "True", and Save coerced "True" to false.
    s = {"key": "notify", "type": "bool", "label": "Notify"}
    html = pages._setting_input(s, True)
    assert 'type="checkbox"' in _control(html, "value:notify")
    assert 'value="true" checked> Notify</label>' in html
    assert ' checked' not in _control(pages._setting_input(s, False), "value:notify")
    assert _coerce_setting("true", "bool") is True and _coerce_setting("false", "bool") is False


def test_an_app_enum_and_int_have_their_controls():
    html = pages._setting_input({"key": "mode", "type": "enum", "label": "Mode", "choices": ["a", "b"]}, "b")
    assert '<option value="b" selected>b</option>' in html and 'aria-label="Mode"' in html
    assert 'type="number"' in pages._setting_input({"key": "n", "type": "int", "label": "N"}, 3)
    assert 'type="text"' in pages._setting_input({"key": "s", "type": "string", "label": "S"}, None)


def test_native_schema_carries_the_choices(admin):
    tok = _bearer(admin)
    sp = {s["key"]: s for s in admin.get(API + "system/space/settings/schema", headers=H(tok)).json()["settings"]}
    assert sp["space_auto"]["type"] == "enum" and sp["space_auto"]["choices"] == ["off", "daily", "weekly"]
    assert sp["space_journal_max"]["type"] == "enum" and "1G" in sp["space_journal_max"]["choices"]
    hh = {s["key"]: s for s in admin.get(API + "settings/schema", headers=H(tok)).json()["settings"]}
    assert hh["routing_default_app"]["type"] == "enum" and hh["routing_default_app"]["choices"][0] == ""
    assert hh["secrets_reveal"]["choices"] == ["off", "on"] and hh["routing_max_mb"]["type"] == "int"


def test_native_tag_is_a_choice_and_falls_back_to_text(monkeypatch):
    monkeypatch.setattr(ops, "known_tags", lambda con, app, who: ["v2", "v1"])
    assert menu._tag_field(None, "x", "admin") == {"key": "tag", "type": "enum", "label": "Tag",
                                                   "choices": ["v2", "v1"], "default": "v2"}

    def down(con, app, who):
        raise RuntimeError("registry down")
    monkeypatch.setattr(ops, "known_tags", down)
    assert menu._tag_field(None, "x", "admin")["type"] == "string"
