"""Offline tests: build versionCode reading and the wrong-build guard.

Mirrors publish several uploads under one version *name*. Instagram 452.1.0.53.64
exists as build 385811006 (what the piko patches target) and 385914456 (what
APKPure serves); patching the latter applies 0 patches and the build fails.
The pipeline must reject a download whose versionCode differs from the one the
patch CLI declares.

Run with: python tests/test_version_code.py
"""

import runpy
import struct
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import utils  # noqa: E402

HELPERS = runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "play_updates.py"))


def _manifest(version_code: int) -> bytes:
    """Minimal binary AndroidManifest.xml with one android:versionCode."""
    resource_map = struct.pack("<HHII", 0x0180, 8, 12, 0x0101021B)
    attribute = struct.pack("<IIIHBBI", 1, 0, 2, 8, 0, 0x10, version_code)
    root = (
        struct.pack("<HHIII", 0x0102, 16, 56, 1, 0xFFFFFFFF)
        + struct.pack("<IIHHHHHH", 0xFFFFFFFF, 3, 20, 20, 1, 0, 0, 0)
        + attribute
    )
    return struct.pack("<HHI", 3, 8, 8 + len(resource_map) + len(root)) + resource_map + root


def _apk(path: Path, version_code: int, name: str = "AndroidManifest.xml") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, _manifest(version_code))
    return path


def test_reads_version_code_from_apk(tmp=".vc-test"):
    work = Path(tmp)
    work.mkdir(exist_ok=True)
    try:
        apk = _apk(work / "a.apk", 385811006)
        assert utils.read_version_code(apk) == 385811006
    finally:
        for f in work.glob("*"):
            f.unlink()
        work.rmdir()


def test_reads_version_code_after_play_store_rewrite(tmp=".vc-test2"):
    work = Path(tmp)
    work.mkdir(exist_ok=True)
    try:
        apk = work / "b.apk"
        with zipfile.ZipFile(apk, "w") as archive:
            archive.writestr("AndroidManifest.xml", _manifest(385914456))
        HELPERS["disable_play_store_updates"](apk)
        assert utils.read_version_code(apk) == 0x7FFFFFFF
    finally:
        for f in work.glob("*"):
            f.unlink()
        work.rmdir()


def test_missing_or_unparsable_manifest_returns_none(tmp=".vc-test3"):
    work = Path(tmp)
    work.mkdir(exist_ok=True)
    try:
        # A bundle has no root AndroidManifest.xml.
        bundle = work / "b.xapk"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("base/AndroidManifest.xml", _manifest(1))
        assert utils.read_version_code(bundle) is None
        # A corrupt manifest must not raise.
        broken = work / "c.apk"
        with zipfile.ZipFile(broken, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"not-a-manifest")
        assert utils.read_version_code(broken) is None
        # Not a zip at all.
        notzip = work / "d.apk"
        notzip.write_bytes(b"nope")
        assert utils.read_version_code(notzip) is None
    finally:
        for f in work.glob("*"):
            f.unlink()
        work.rmdir()


def test_declared_version_code_is_per_abi():
    utils.remember_version_codes(
        "588.0.0.42.55 [versionCodes: ARM64_V8A=385811006, ARMEABI_V7A=385811005] (65 patches)"
    )
    try:
        assert utils.preferred_version_code("arm64-v8a") == 385811006
        assert utils.preferred_version_code("universal") == 385811006
        assert utils.preferred_version_code("armeabi-v7a") == 385811005
    finally:
        utils.remember_version_codes("")


def test_reads_version_code_from_a_split_bundle(tmp=".vc-test4"):
    """XAPK/APKM carry the manifest inside the base APK, not at the root."""
    work = Path(tmp)
    work.mkdir(exist_ok=True)
    try:
        inner = work / "base.apk"
        _apk(inner, 385811006)
        bundle = work / "b.xapk"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("manifest.json", b"{}")
            archive.writestr("base.apk", inner.read_bytes())
            archive.writestr("split_config.arm64_v8a.apk", b"not-a-zip")
        assert utils.read_version_code(bundle) == 385811006
    finally:
        for f in work.glob("*"):
            f.unlink()
        work.rmdir()


def test_version_codes_are_per_version_not_per_app():
    """Tasker declares 6.7.8=5454 and 6.7.9=5455; each must compare to its own."""
    utils.remember_version_codes(
        "Most common compatible versions:\n"
        "\t6.7.8 [versionCodes: ARM64_V8A=5454, ARMEABI_V7A=5454] (1 patch)\n"
        "\t6.7.9 [versionCodes: ARM64_V8A=5455, ARMEABI_V7A=5455] (1 patch)"
    )
    try:
        assert utils.preferred_version_code("arm64-v8a", "6.7.8") == 5454
        assert utils.preferred_version_code("arm64-v8a", "6.7.9") == 5455
        assert utils.preferred_version_code("universal", "6.7.9") == 5455
        # An undeclared version has no evidence, so nothing may be rejected.
        assert utils.preferred_version_code("arm64-v8a", "9.9.9") is None
        # Without a version the answer is ambiguous, so also None.
        assert utils.preferred_version_code("arm64-v8a") is None
    finally:
        utils.remember_version_codes("")


def test_single_version_output_still_resolves_without_it():
    utils.remember_version_codes(
        "452.1.0.53.64 [versionCodes: ARM64_V8A=385811006, ARMEABI_V7A=385811005] (65 patches)"
    )
    try:
        assert utils.preferred_version_code("arm64-v8a") == 385811006
        assert utils.preferred_version_code("arm64-v8a", "452.1.0.53.64") == 385811006
        assert utils.preferred_version_code("armeabi-v7a", "452.1.0.53.64") == 385811005
    finally:
        utils.remember_version_codes("")


def test_resolve_build_arches_follows_the_build_plan():
    from src import __main__ as pipeline

    config = [
        {"app_name": "instagram", "source": "piko", "arches": ["arm64-v8a"]},
        {"app_name": "youtube-music", "source": "morphe", "arches": ["arm64-v8a", "armeabi-v7a"]},
    ]
    # Scheduled run: the configured set.
    assert pipeline.resolve_build_arches("instagram", "piko", config, "") == ["arm64-v8a"]
    # Manual run asking for a configured arch: honoured.
    assert pipeline.resolve_build_arches("instagram", "piko", config, "arm64-v8a") == ["arm64-v8a"]
    # Manual run asking for an unplanned arch: the plan wins (no orphan asset).
    assert pipeline.resolve_build_arches("instagram", "piko", config, "universal") == ["arm64-v8a"]
    # App not in the plan at all: the request is honoured.
    assert pipeline.resolve_build_arches("other", "src", config, "universal") == ["universal"]
    assert pipeline.resolve_build_arches("other", "src", config, "") == ["universal"]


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
