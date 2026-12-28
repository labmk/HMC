"""What an update brings: parsed from a GitHub release or an hm.changes
label, the possible break said whatever the text says, a missing text said as missing."""
import json

from app import releasenotes as rn

OLLAMA = """## What's Changed
* Faster model loads on CUDA by @someone in https://github.com/ollama/ollama/pull/1
* `ollama ps` shows context length by @x in https://github.com/ollama/ollama/pull/2
* Fixed a crash when [a model](https://x.y) unloads
* Better errors
* Fifth line

**Full Changelog**: https://github.com/ollama/ollama/compare/v0.40.15...v0.40.16
"""

GRAFANA = """# Features
- Dashboards: new panel picker
### Breaking changes
- Removed the legacy alerting API
- Angular plugins no longer load
"""


def test_github_text_is_cut_to_whats_new_and_breaking():
    got = rn.parse_text(OLLAMA)
    assert got["new"] == ["Faster model loads on CUDA", "ollama ps shows context length",
                          "Fixed a crash when a model unloads", "Better errors"]
    assert got["more"] == 1 and got["breaking"] == []
    got = rn.parse_text(GRAFANA)
    assert got["new"] == ["Dashboards: new panel picker"]
    assert got["breaking"] == ["Removed the legacy alerting API", "Angular plugins no longer load"]


def test_github_release_tried_as_v_tag_and_cached():
    asked = []

    def fetch(url):
        asked.append(url)
        return {"body": OLLAMA, "html_url": "https://github.com/ollama/ollama/releases/tag/v0.40.16"} \
            if url.endswith("/v0.40.16") else None
    n = rn.notes("github:ollama/ollama", "0.40.15", "0.40.16", fetch=fetch)
    assert n["known"] and n["new"][0] == "Faster model loads on CUDA" and n["breaking"] == []
    assert n["url"].endswith("/tag/v0.40.16")
    assert asked == ["https://api.github.com/repos/ollama/ollama/releases/tags/0.40.16",
                     "https://api.github.com/repos/ollama/ollama/releases/tags/v0.40.16"]
    rn.notes("github:ollama/ollama", "0.40.15", "0.40.16", fetch=fetch)
    assert len(asked) == 2
    facts = rn.facts(n)
    assert facts[0] == {"label": "What's new", "value": "\n".join(n["new"]) + "\nand 1 more"}
    assert facts[1] == {"label": "Breaking changes", "value": "None noted"}


def test_a_major_step_is_a_possible_break_and_a_link_only_source_is_not_listed():
    n = rn.notes("https://www.mongodb.com/docs/manual/release-notes/", "6.0.9", "9.0.4")
    assert not n["known"] and n["url"].startswith("https://www.mongodb.com")
    assert n["breaking"] == ["Major version 6 to 9: check the release notes before updating."]
    assert [f["value"] for f in rn.facts(n)] == ["Not listed", n["breaking"][0], n["url"]]
    assert rn.sentence("wifidb", "6.0.9", "9.0.4", n) == (
        "wifidb 6.0.9 to 9.0.4. Breaking: Major version 6 to 9: check the release notes before updating.")


def test_github_miss_is_asked_again():
    asked = []
    rn.notes("github:a/b", "1.0.0", "1.0.1", fetch=lambda u: asked.append(u))
    rn.notes("github:a/b", "1.0.0", "1.0.1", fetch=lambda u: asked.append(u))
    assert len(asked) == 4


def test_label_entries_between_running_and_newest():
    label = json.dumps([{"version": "0.07.0", "title": "Albums out", "breaking": "Draft table renamed"},
                        {"version": "0.06.1", "title": "A fix"},
                        {"version": "0.06.0", "title": "Running already"}, "junk", {"version": "x"}])
    n = rn.notes(None, "v0060", "v0070", label)
    assert n["new"] == ["Albums out", "A fix"] and n["breaking"] == ["Draft table renamed"] and n["known"]
    assert rn.notes(None, "v0060", "v0070", "not json")["known"] is False
