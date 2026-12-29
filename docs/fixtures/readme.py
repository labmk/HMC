"""HMC's public demo setup with only public App Store tiles and fictional people."""
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
BASE = "http://readme.test"
ADMIN_PASSPHRASE = "fictional admin phrase for documentation"
SHOWN = {
    "hmtrip": "HMTrip", "hmtree": "HMTree", "hmbi": "HMBI", "hmedia": "HMFoto",
    "hmchatops": "HMChatOps", "hmfin": "HMFin", "hmarchivist": "HMArchive",
    "hmnews": "HMNews", "hmcards": "HMCards", "hmgames": "HMGames",
}


@contextmanager
def scenario(scratch):
    os.environ.update(HMC_DEMO="1", HMC_DEMO_TZ="UTC", HMC_INSECURE_COOKIE="1", HMC_ORIGIN=BASE,
                      HMC_DATA=str(scratch), HMC_AGENT_SOCK=str(scratch / "no-agent.sock"))
    from app import access, catalogue, db, demo, registry, web

    chosen = []

    def queue(_actor, apps):
        chosen.extend(item[0] for item in apps)

    with patch.object(web, "_apply_apps", queue):
        with TestClient(web.app, base_url=BASE, headers={"Origin": BASE}) as client:
            response = client.post("/_hmc/setup/api", json={"passphrase": ADMIN_PASSPHRASE})
            assert response.status_code == 201
            assert set(chosen) == set(catalogue.NAMES) == SHOWN.keys()
            with db.connect() as conn:
                people = conn.execute("SELECT handle, display FROM users WHERE is_admin = 0 ORDER BY handle").fetchall()
                assert [tuple(row) for row in people] == list(demo.PEOPLE)
                for product, title in SHOWN.items():
                    app = "hmfoto" if product == "hmedia" else product
                    report = {"contract": {"app": app, "name": title, "base_path": "/" + app, "managed_by": "hmc"}}
                    with patch.object(registry, "gate", return_value=(True, report)):
                        assert registry.enroll(conn, "admin", app, "http://app.example")[0]
                    conn.execute("UPDATE apps SET product=? WHERE app=?", (product, app))
                    row = registry.get(conn, app)
                    assert access.set_level(conn, "admin", row, "admin", "admin") is None
            login = client.post("/_hmc/api/login", json={"user": "admin", "passphrase": ADMIN_PASSPHRASE})
            assert login.status_code == 200

            def check(page):
                for title in SHOWN.values():
                    page.get_by_text(title, exact=True).first.wait_for(state="visible")
                assert not page.get_by_text("HMCrunchy", exact=True).count()

            yield client, "/_hmc/", (860, 455), check
