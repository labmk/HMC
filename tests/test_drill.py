"""The install drill (docs/architecture.md T1): against the kit's mock app. An app enters the registry
through the install gate (registry.enroll, which the App Store calls) and shows as installed."""
import pytest

from app import db, registry
from conftest import enroll_app


def test_install_list_recheck(admin, mock_hmc):
    ok, report = enroll_app("demo", f"{mock_hmc}/demo/")
    assert ok, report
    # Installed is not visible to people: nobody has a level in it until it is governed
    # (docs/architecture.md §A, no grant, no app).
    assert admin.get("/_hmc/api/apps").json()["apps"] == []
    reg = admin.get("/_hmc/registry").text
    assert "installed" in reg and "enrolled" not in reg and 'href="/_hmc/registry/catalogue"' in reg
    detail = admin.get("/_hmc/registry/demo/deployment").text
    assert "HMDEMO_HMC_JWKS" in detail and "PathPrefix(`/demo`)" in admin.get("/_hmc/registry/demo/web").text
    assert "Unenroll" not in detail
    assert admin.post("/_hmc/registry/demo/recheck", follow_redirects=False).status_code == 303


def test_a_failing_gate_writes_nothing(admin, mock_hmc):
    ok, report = enroll_app("other", f"{mock_hmc}/demo/")
    assert not ok and "names the app" in report["error"]
    assert not enroll_app("demo", f"{mock_hmc}/nothing/")[0]
    assert "Nothing installed" in admin.get("/_hmc/registry").text
