"""The published image carries the host agent (docs/architecture.md).

hm tools/hmc-agent-install copies /app/agent out of the pinned HMC image, so an
image without it would install nothing, and one built from a context that
excludes it would fail only on a host.
"""
import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENT_FILES = ["agent/hmc_agent.py", "agent/driver/quadlet.py", "agent/hmc-agent.service"]


def test_dockerfile_copies_agent():
    lines = [l.split() for l in (ROOT / "Dockerfile").read_text().splitlines()]
    assert ["COPY", "agent/", "./agent/"] in lines
    assert ["WORKDIR", "/app"] in lines


def test_build_context_keeps_agent():
    patterns = [p.strip() for p in (ROOT / ".containerignore").read_text().splitlines()
                if p.strip() and not p.startswith("#")]
    for f in AGENT_FILES:
        assert (ROOT / f).is_file(), f
        parts = Path(f).parts
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        hit = [p for p in patterns for x in prefixes if fnmatch.fnmatch(x, p)]
        assert not hit, f"{f} excluded by {hit}"


def test_publish_only_from_main_after_suite():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    publish = ci.split("\n  publish:\n", 1)[1]
    assert "needs: tests" in publish
    assert publish.count("github.ref == 'refs/heads/main'") == 1
    assert "secrets.GITHUB_TOKEN" in publish


def test_agent_unit_leaves_its_directory_to_the_agent():
    """systemd's RuntimeDirectory setup chowned the agent's container_file_t socket from init_t,
    SELinux denied it and the agent never started again (testbox, 2026-10-09). The agent makes
    the directory itself."""
    unit = (ROOT / "agent/hmc-agent.service").read_text()
    assert not [l for l in unit.splitlines() if l.startswith("RuntimeDirectory")]
    agent = (ROOT / "agent/hmc_agent.py").read_text()
    assert "os.makedirs(os.path.dirname(SOCK), exist_ok=True)" in agent
