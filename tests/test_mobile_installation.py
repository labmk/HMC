import pytest
from conftest import section
from app import db, settings


def test_installation_notices_on_signed_in_launcher_only(admin):
    home = admin.get('/_hmc/').text
    assert 'data-install="ios"' in home
    assert 'Contact your administrator' in home
    # Android has a default link now, so its notice shows only once the setting is emptied
    con = db.connect()
    try:
        settings.put(con, 'mikolas', 'mobile.android_url', '')
    finally:
        con.close()
    home = admin.get('/_hmc/').text
    assert 'data-install="android"' in home and 'not available for download yet' in home
    admin.cookies.clear()
    assert 'data-install=' not in admin.get('/_hmc/').text


def test_saved_installation_links_replace_notices(admin):
    con = db.connect()
    try:
        settings.put(con, 'mikolas', 'mobile.ios_url', 'https://apps.example/ios?id=a&source=home')
        settings.put(con, 'mikolas', 'mobile.android_url', 'https://apps.example/android.apk')
    finally:
        con.close()
    home = admin.get('/_hmc/').text
    assert 'href="https://apps.example/ios?id=a&amp;source=home"' in home
    assert 'href="https://apps.example/android.apk"' in home
    assert 'data-install=' not in home
    system = section(admin, 'system')
    assert 'name="mobile.ios_url"' in system and 'name="mobile.android_url"' in system


@pytest.mark.parametrize('url', ['javascript:alert(1)', '//example.com/app.apk',
                               'https://user:pass@example.com/app.apk', 'https://example.com/has space',
                               'https://example.com:invalid/app.apk'])
def test_installation_url_validation(url):
    with pytest.raises(ValueError):
        settings.check('mobile.android_url', url)


# ---- HMC#351: the Android link is a setting; HMC no longer serves an APK ---------------------
LATEST = 'https://github.com/labmk/hmdroid/releases/latest/download/HMC.apk'


def test_android_default_is_hmdroids_latest_release():
    assert settings.KEYS['mobile.android_url'][1] == LATEST
    assert settings.get('mobile.android_url') == LATEST


def test_mobile_page_links_the_setting(admin):
    home = admin.get('/_hmc/').text
    assert f'href="{LATEST}"' in home and 'data-install="android"' not in home
    assert 'needs Android' not in home


def test_migration_rewrites_the_self_served_link_only(client):
    con = db.connect()
    try:
        settings.put(con, 'mikolas', 'mobile.android_url', 'https://hmc.example/_hmc/mobile/HMC-0.07.0.apk')
        settings.migrate(con)
        assert settings.get('mobile.android_url', con) == LATEST
        row = con.execute("SELECT actor, detail FROM audit WHERE action='setting-set' ORDER BY rowid DESC LIMIT 1").fetchone()
        assert row['actor'] == 'hmc' and row['detail'].endswith('->' + LATEST)
        for other in ('https://apps.example/android.apk', ''):
            settings.put(con, 'mikolas', 'mobile.android_url', other)
            settings.migrate(con)
            assert settings.get('mobile.android_url', con) == other
    finally:
        con.close()


def test_apk_route_is_gone(admin):
    assert admin.get('/_hmc/mobile/HMC-0.07.0.apk').status_code == 404
