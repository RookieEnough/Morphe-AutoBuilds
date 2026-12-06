"""Offline tests: build tools must not invalidate every app's cache entry.

Every source also lists the patching CLI. morphe-cli publishes several releases
a day and its default-branch SHA moves on every push, so including it in the
per-app signature rebuilt the whole catalog daily while patches and app versions
were unchanged (93 of 166 APKs re-uploaded on 2026-12-03).

Run with: python tests/test_tool_signature.py
"""

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".toolsig-test"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load():
    spec = importlib.util.spec_from_file_location(
        "check_app_updates_toolsig", ROOT / "scripts" / "check_app_updates.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


planner = _load()

PIKO_SOURCE = [
    {"name": "piko-patches"},
    {"user": "MorpheApp", "repo": "morphe-cli", "tag": "latest"},
    {"user": "crimera", "repo": "piko", "tag": "latest"},
]


def _prepare_sources():
    shutil.rmtree(WORK, ignore_errors=True)
    (WORK / "sources").mkdir(parents=True)
    (WORK / "sources" / "piko.json").write_text(json.dumps(PIKO_SOURCE), encoding="utf-8")


def _source_sig(env_mode=None, sig_fn=None):
    _prepare_sources()
    planner._source_sig_cache.clear()
    planner._repo_sig_cache.clear()
    default_sig = lambda user, repo, tag, provider="github": (
        f"v1.0.0@2026-12-02T00:00:00Z@2026-12-02T00:00:00Z|asset.sha|sha:{user}{repo}"
    )
    if env_mode is None:
        os.environ.pop("TOOL_SIGNATURE", None)
    else:
        os.environ["TOOL_SIGNATURE"] = env_mode
    try:
        with mock.patch.object(planner, "fetch_repo_signature", sig_fn or default_sig), \
             mock.patch.object(planner, "SOURCES_DIR", WORK / "sources"):
            return planner.get_source_signature("piko")
    finally:
        os.environ.pop("TOOL_SIGNATURE", None)
        shutil.rmtree(WORK, ignore_errors=True)


def test_cli_is_excluded_from_the_signature_by_default():
    sig = _source_sig()
    assert "morphe-cli" not in sig, f"CLI must not be part of the app signature: {sig}"
    assert "crimera/piko" in sig, "the patch repo must still be tracked"


def test_patch_repo_changes_still_trigger_rebuild():
    base = _source_sig()
    changed = _source_sig(
        sig_fn=lambda user, repo, tag, provider="github": f"{repo}@CHANGED"
    )
    assert base != changed


def test_minor_policy_tracks_only_major_minor():
    sig = _source_sig("minor")
    assert "tool:MorpheApp/morphe-cli@1.0" in sig, sig


def test_exact_policy_keeps_the_full_signature():
    sig = _source_sig("exact")
    assert "tool:MorpheApp/morphe-cli@v1.0.0@" in sig, sig


def test_legacy_signatures_normalise_to_the_new_format():
    legacy = (
        "MorpheApp/morphe-cli@v2.5.0@2026-11-30T13:00:59Z@2026-11-30T13:00:59Z"
        "|morphe-desktop-2.5.0-all.jar:sha256:abc|sha:ab0d0964d67b"
        ";crimera/piko@v3.11.1@2026-11-10T12:59:39Z@2026-11-10T13:14:01Z"
        "|patches-3.11.1.mpp:sha256:dde8|sha:297519632c89"
    )
    normalised = planner._without_tool_segments(legacy)
    assert "morphe-cli" not in normalised
    assert normalised.startswith("crimera/piko@v3.11.1"), normalised


def test_policy_parts_survive_for_the_incoming_signature():
    incoming = "tool:MorpheApp/morphe-cli@2.6;crimera/piko@v3.11.1"
    assert planner._without_tool_segments(incoming, keep_policy_parts=True) == incoming
    assert planner._without_tool_segments(incoming) == "crimera/piko@v3.11.1"


def test_tool_entries_are_recognised():
    assert planner._is_tool_entry({"user": "MorpheApp", "repo": "morphe-cli"})
    assert planner._is_tool_entry({"user": "revanced", "repo": "revanced-cli"})
    assert not planner._is_tool_entry({"user": "crimera", "repo": "piko"})
    assert not planner._is_tool_entry({"name": "piko-patches"})


def main():
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")


if __name__ == "__main__":
    main()
