"""HMC#300: the sign-in form says Username and offers a hold-to-reveal passphrase."""
import re

from app import pages


def test_login_says_username_and_keeps_autofill_semantics():
    page = pages.login()
    assert ">Username</label>" in page and ">Name</label>" not in page
    user = re.search(r'<input id="f-user"[^>]*>', page).group(0)
    assert 'autocomplete="username"' in user
    pw = re.search(r'<input id="f-passphrase"[^>]*>', page).group(0)
    assert 'type="password"' in pw and 'autocomplete="current-password"' in pw


def test_reveal_button_is_hidden_until_script_and_names_its_field():
    page = pages.login()
    button = re.search(r'<button[^>]*class="hmc-reveal"[^>]*>', page).group(0)
    assert 'type="button"' in button and " hidden" in button
    assert 'data-reveal="f-passphrase"' in button and 'aria-controls="f-passphrase"' in button
    assert 'aria-pressed="false"' in button and 'aria-label="Hold to show passphrase"' in button


def test_other_name_fields_say_username():
    for page in (pages.setup("s"), pages.recover_page("s")):
        assert ">Username</label>" in page and "user handle" not in page


def test_field_without_reveal_has_no_button():
    assert "hmc-reveal" not in pages.field("Passphrase", "p", kind="password")
