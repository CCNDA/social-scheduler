#!/usr/bin/env python3
"""Verify open-source configuration templates, schema_version, and VERSION/CHANGELOG parity."""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_version_matches_changelog():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert re.match(r"^\d+\.\d+\.\d+$", version), f"Invalid SemVer in VERSION: {version!r}"
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{version}]" in changelog, f"CHANGELOG.md missing section ## [{version}]"


def test_config_templates():
    required_files = [
        "config/site.example.json",
        "config/channels.example.json",
        "config/roles.example.json",
    ]
    for rel in required_files:
        path = ROOT / rel
        assert path.exists(), f"Missing template: {rel}"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data.get("schema_version") == 1, f"{rel} must set schema_version=1"

    site = json.loads((ROOT / "config/site.example.json").read_text(encoding="utf-8"))
    for key in ("org_name", "app_title", "theme"):
        assert key in site, f"site.example.json missing {key}"
    for color_key in ("brand", "ink", "muted", "bg", "card", "danger", "ok"):
        val = site["theme"].get(color_key, "")
        assert re.match(r"^#[0-9a-fA-F]{6}$", val), f"Invalid hex color for theme.{color_key}: {val!r}"

    channels = json.loads((ROOT / "config/channels.example.json").read_text(encoding="utf-8"))
    assert isinstance(channels.get("channels"), list) and len(channels["channels"]) >= 1
    keys = set()
    for ch in channels["channels"]:
        assert ch["key"] not in keys, f"Duplicate channel key: {ch['key']}"
        keys.add(ch["key"])
        assert isinstance(ch.get("fb_enabled"), bool)
        assert isinstance(ch.get("ig_enabled"), bool)

    roles = json.loads((ROOT / "config/roles.example.json").read_text(encoding="utf-8"))
    assert roles.get("service_token_policy") == "deny_write_and_approve"
    assert isinstance(roles.get("routine_categories"), list) and len(roles["routine_categories"]) >= 1


def main():
    test_version_matches_changelog()
    test_config_templates()
    print("OK: config templates & version parity verified")


if __name__ == "__main__":
    main()
