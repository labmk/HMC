"""System › Radio (hmradio#2): the alarm is read from and written to the radio, HMC keeps its address."""
import pytest

from app import radio
from test_menu import settings_menu

HOST = "192.168.15.90"


@pytest.fixture
def box(monkeypatch):
    """An invented radio: its alarm, and the calls HMC made."""
    b = {"alarm": {"enabled": True, "hour": 6, "minute": 5, "days": [0, 1], "station": None, "volume": 50,
                   "fallback": "a.flac", "next": "2030-01-07T06:05:00"}, "puts": [], "down": False}

    def call(host, path, body=None):
        assert host == HOST
        if b["down"]:
            raise radio.Error("the radio does not answer")
        if path == "stations":
            return [{"id": 3, "name": "Jazz <One>", "url": "http://x"}]
        if body is not None:
            if body.get("volume", 50) < 5:
                raise radio.Error("volume: 5 to 100", 400)
            b["puts"].append(body)
            b["alarm"].update(body)
        return b["alarm"]
    monkeypatch.setattr(radio, "_call", call)
    return b


def test_the_page_sets_the_alarm_on_the_radio(admin, box):
    page = admin.get("/_hmc/system/radio").text
    assert 'name="host"' in page and 'name="time"' not in page            # no address yet
    assert admin.post("/_hmc/system/radio", data={"host": "8.8.8.8"}).status_code == 400
    assert admin.post("/_hmc/system/radio", data={"host": HOST}, follow_redirects=False).status_code == 303
    page = admin.get("/_hmc/system/radio").text
    assert 'value="06:05"' in page and "Jazz &lt;One&gt;" in page and "2030-01-07 06:05" in page
    r = admin.post("/_hmc/system/radio/alarm", follow_redirects=False,
                   data={"time": "07:30", "day5": "1", "station": "3", "volume": "40"})
    assert r.status_code == 303
    assert box["puts"] == [{"enabled": False, "hour": 7, "minute": 30, "days": [5], "station": 3, "volume": 40}]
    r = admin.post("/_hmc/system/radio/alarm", data={"time": "08:15", "enabled": "1", "volume": "1"})
    assert r.status_code == 400 and "volume: 5 to 100" in r.text and 'value="08:15"' in r.text   # what was typed stays
    assert admin.post("/_hmc/system/radio/alarm", data={"time": "25:00", "volume": "40"}).status_code == 400
    assert len(box["puts"]) == 1


def test_a_radio_that_is_off_says_so_and_never_slows_system(admin, box):
    assert admin.put("/_hmc/api/system/radio", json={"host": HOST}).json()["alarm"]["hour"] == 6
    assert admin.put("/_hmc/api/system/radio/alarm", json={"hour": 9}).json()["alarm"]["hour"] == 9
    assert admin.put("/_hmc/api/system/radio/alarm", json={"fallback": "x"}).status_code == 400
    box["down"] = True
    r = admin.get("/_hmc/system/radio")
    assert r.status_code == 200 and "does not answer" in r.text
    assert admin.put("/_hmc/api/system/radio/alarm", json={"hour": 9}).status_code == 502
    r = admin.get("/_hmc/system/tvs")
    assert 'href="/_hmc/system/radio"' in r.text and "does not answer" not in r.text
    node = [n for s in settings_menu()["sections"] for n in s.get("children", [])
            if n["id"] == "system/radio"]
    assert node and node[0]["kind"] == "link" and node[0]["href"] == "/_hmc/system/radio"
