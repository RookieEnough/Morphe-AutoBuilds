import json
import logging
import time
from pathlib import Path
from src import (
    utils,
    apkpure,
    session,
    uptodown,
    aptoide,
    apkmirror,
    github,
    apkcombo,
    apkfab,
    codeberg,
    androidapksbox,
)


class UnknownPatchCompatibilityError(ValueError):
    """Raised when the patch CLI cannot tell us which app versions the patches
    support. Building the store's latest in this situation risks shipping a
    build with silently skipped patches, so the build must fail loudly instead
    of falling back to latest."""


class UpstreamUnavailableError(RuntimeError):
    """No reachable source offers the exact build the patches were made for.

    Patch authors name specific versionCodes; mirrors often serve a different
    upload under the same version string. Nothing in this repository can fix
    that - it clears up when a mirror publishes the build or the patches move
    to an available one - so the nightly run reports it and keeps the previous
    APK instead of failing the whole job.
    """


_rejected_abis: set[str] = set()

# Build-target preference order. A universal APK installs on every device, so
# it is always attempted first; arm64-v8a covers all current 64-bit devices and
# is the next best; armeabi-v7a is the last resort (32-bit only devices, and the
# single-ABI downloads some mirrors serve for a "universal" request).
ARCH_PRIORITY = ("universal", "arm64-v8a", "armeabi-v7a")

_ARCH_ALIASES = {
    "arm-v7a": "armeabi-v7a",
    "armv7": "armeabi-v7a",
    "armv7a": "armeabi-v7a",
    "arm64": "arm64-v8a",
    "aarch64": "arm64-v8a",
}

# How the last download picked its app version. "latest" means the patches were
# version-agnostic and the store's newest version was used, which the update
# planner needs to know to rebuild when the app (not the patches) updates.
_last_version_mode: str | None = None


def set_version_mode(mode: str) -> None:
    global _last_version_mode
    _last_version_mode = mode


def get_version_mode() -> str | None:
    return _last_version_mode


def normalize_arch(arch: str | None) -> str:
    """Return a canonical architecture name (defaults to ``universal``)."""
    value = (arch or "universal").strip().lower()
    if not value:
        return "universal"
    return _ARCH_ALIASES.get(value, value)


def fallback_arches(arch: str | None) -> list[str]:
    """Return the build targets to try, in order, after ``arch`` fails.

    ``universal`` degrades to ``arm64-v8a`` and then ``armeabi-v7a``;
    ``arm64-v8a`` degrades to ``armeabi-v7a``. Unknown targets have no
    fallback, so an explicitly requested architecture stays explicit.
    """
    value = normalize_arch(arch)
    if value not in ARCH_PRIORITY:
        return []
    return list(ARCH_PRIORITY[ARCH_PRIORITY.index(value) + 1:])


def clear_rejected_abis() -> None:
    _rejected_abis.clear()


def record_rejected_abis(abis) -> None:
    for abi in abis or ():
        norm = utils._normalize_abi(abi)
        if norm in utils.KNOWN_ABIS and norm not in ("x86", "x86_64"):
            _rejected_abis.add(norm)


def get_rejected_abis() -> set[str]:
    return set(_rejected_abis)

# Release download hosts (notably Codeberg) occasionally answer with a
# transient 502/504 or reset the connection. A single quick retry lost the
# whole app build when both attempts hit the same short outage, so back off and
# try a few times before giving up.
_DOWNLOAD_ATTEMPTS = 4


def download_resource(url: str, name: str = None) -> Path:
    last_error = None
    for attempt in range(_DOWNLOAD_ATTEMPTS):
        filepath = Path(name) if name else None
        try:
            res = session.get(url, stream=True, timeout=180)
            res.raise_for_status()
            final_url = res.url

            if not name:
                name = utils.extract_filename(res, fallback_url=final_url)

            filepath = Path(name)
            total_size = int(res.headers.get('content-length', 0))
            downloaded_size = 0

            with filepath.open("wb") as file:
                for chunk in res.iter_content(chunk_size=8192):
                    if chunk:
                        file.write(chunk)
                        downloaded_size += len(chunk)

            logging.info(
                f"URL: {final_url} [{downloaded_size}/{total_size}] -> \"{filepath}\" [1]"
            )
            return filepath
        except Exception as e:
            last_error = e
            if filepath and filepath.exists():
                filepath.unlink(missing_ok=True)
            if attempt < _DOWNLOAD_ATTEMPTS - 1:
                wait = 2 * (attempt + 1)
                logging.warning(
                    f"Download reset for {url} ({e}); retrying in {wait}s "
                    f"({attempt + 2}/{_DOWNLOAD_ATTEMPTS})..."
                )
                time.sleep(wait)
                continue
            raise last_error

# Tools (CLI patches) are immutable within one build process. The ABI fallback
# may call run_build several times, so cache them instead of re-downloading the
# whole patch bundle for every architecture attempt.
_required_cache: dict[str, tuple[list[Path], str]] = {}


def download_required(source: str) -> tuple[list[Path], str]:
    cached = _required_cache.get(source)
    if cached and all(path.exists() for path in cached[0]):
        logging.info(f"Reusing already downloaded tools for source {source}")
        return list(cached[0]), cached[1]

    source_path = Path("sources") / f"{source}.json"
    with source_path.open() as json_file:
        repos_info = json.load(json_file)

    # Handle bundle format
    if isinstance(repos_info, dict) and "bundle_url" in repos_info:
        result = download_from_bundle(repos_info)
        _required_cache[source] = (list(result[0]), result[1])
        return result
    
    # Handle old list format
    name = repos_info[0]["name"]
    downloaded_files = []

    for repo_info in repos_info[1:]:
        release = utils.detect_release(repo_info)
        entry_name = (
            repo_info.get("repo")
            or repo_info.get("project")
            or repo_info.get("name")
            or ""
        ).lower()

        for asset in release["assets"]:
            asset_name = asset["name"]
            asset_url = asset["browser_download_url"]
            if asset_name.endswith(".asc"):
                continue

            # Keep the existing Morphe-specific asset filtering.
            if "morphe-patches" in entry_name or "morphe-cli" in entry_name:
                if asset_name.endswith(".mpp") or (
                    asset_name.lower().endswith(".jar")
                ):
                    downloaded_files.append(download_resource(asset_url))
            else:
                downloaded_files.append(download_resource(asset_url))

    _required_cache[source] = (list(downloaded_files), name)
    return downloaded_files, name

def download_from_bundle(bundle_info: dict) -> tuple[list[Path], str]:
    """Download resources from a bundle URL"""
    bundle_url = bundle_info["bundle_url"]
    name = bundle_info.get("name", "bundle-patches")
    
    logging.info(f"Downloading bundle from {bundle_url}")
    
    # Download the bundle JSON
    with session.get(bundle_url) as res:
        res.raise_for_status()
        bundle_data = res.json()
    
    downloaded_files = []
    
    # Check API version and structure
    if "patches" in bundle_data:
        # API v4 format
        patches = bundle_data.get("patches", [])
        integrations = bundle_data.get("integrations", [])
        
        # Download patches (JAR files)
        for patch in patches:
            if "url" in patch:
                filepath = download_resource(patch["url"])
                downloaded_files.append(filepath)
                logging.info(f"Downloaded patch: {patch.get('name', 'unknown')}")
        
        # Download integrations (APK files)
        for integration in integrations:
            if "url" in integration:
                filepath = download_resource(integration["url"])
                downloaded_files.append(filepath)
                logging.info(f"Downloaded integration: {integration.get('name', 'unknown')}")
    
    # Also download CLI (still needed) - try ReVanced CLI first
    try:
        cli_release = utils.detect_github_release("revanced", "revanced-cli", "latest")
        for asset in cli_release["assets"]:
            if asset["name"].endswith(".asc"):
                continue
            if asset["name"].endswith(".jar") and "cli" in asset["name"].lower():
                filepath = download_resource(asset["browser_download_url"])
                downloaded_files.append(filepath)
                logging.info("Downloaded ReVanced CLI")
                break
    except Exception as e:
        logging.warning(f"Could not download ReVanced CLI: {e}")
    
    return downloaded_files, name

def _download_links(links: list[str]) -> Path | None:
    """Download one or more variant files for a single app version.

    A single link downloads exactly as before. Multiple links are
    per-device variants of the same version (same base APK, different
    config splits): download each under a part name, combine them into one
    bundle with the union of their entries, and return it under the first
    file's name so downstream merge/patch steps see a single bundle.
    """
    if len(links) == 1:
        return download_resource(links[0])

    first = download_resource(links[0])
    parts = [first]
    for i, link in enumerate(links[1:], start=1):
        part_name = f"{first.stem}__part{i}{first.suffix}"
        parts.append(download_resource(link, name=part_name))

    combined = first.with_name(f"{first.stem}__combined{first.suffix}")
    result = utils.combine_bundles(parts, combined)
    for p in parts:
        p.unlink(missing_ok=True)
    if result is None:
        return None
    result.replace(first)
    logging.info(f"Combined {len(parts)} variants into {first.name}")
    return first


def download_platform(
    app_name: str,
    platform: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    try:
        config_path = Path("apps") / platform / f"{app_name}.json"
        config = None
        if config_path.exists():
            with config_path.open() as json_file:
                config = json.load(json_file)
        else:
            # Fallback: search other platform config directories for this app
            for other_platform in ["apkmirror", "uptodown", "apkpure", "aptoide", "github", "apkcombo", "apkfab", "androidapksbox"]:
                if other_platform == platform:
                    continue
                other_path = Path("apps") / other_platform / f"{app_name}.json"
                if other_path.exists():
                    try:
                        with other_path.open() as json_file:
                            other_cfg = json.load(json_file)
                        if other_cfg.get("package"):
                            aliases = []
                            for p_dir in ["apkmirror", "uptodown", "apkpure", "aptoide", "apkcombo", "apkfab", "androidapksbox"]:
                                p_file = Path("apps") / p_dir / f"{app_name}.json"
                                if p_file.exists():
                                    try:
                                        p_data = json.loads(p_file.read_text(encoding="utf-8"))
                                        if p_data.get("name") and p_data["name"] not in aliases:
                                            aliases.append(p_data["name"])
                                    except Exception:
                                        pass
                            config = {
                                "name": other_cfg.get("name", app_name),
                                "aliases": aliases,
                                "package": other_cfg["package"],
                                "version": other_cfg.get("version", ""),
                                "arch": other_cfg.get("arch", "universal"),
                                "type": other_cfg.get("type", "APK"),
                                "dpi": other_cfg.get("dpi", "nodpi"),
                                "org": other_cfg.get("org", app_name)
                            }
                            logging.info(f"Synthesized {platform} config for {app_name} from {other_platform}")
                            break
                    except Exception:
                        continue

        if not config or not config.get("package"):
            raise FileNotFoundError(f"Config file not found for {app_name} on {platform}")
        
        # Override arch only if explicitly specified non-universal, or if config has no arch set
        if arch and arch != "universal":
            config['arch'] = arch
        elif 'arch' not in config or not config['arch']:
            config['arch'] = arch or "universal"

        platform_module = globals()[platform]

        # Candidate versions (highest -> lowest):
        # - If config pins a version: only try that.
        # - Else if override provided (retry path): try only that.
        # - Else ask the patching CLI for compatible versions and try those.
        #
        # Policy: build ONLY what the patches declare compatibility with.
        # The store's latest version is NEVER appended as a fallback: if the
        # patches target specific versions and none of them are downloadable,
        # building latest would ship with patches silently skipped. Fail loudly
        # instead. Latest is only used when the patches are version-agnostic
        # (CLI query succeeded but declared no specific versions).
        pinned = (config.get("version") or "").strip()
        if override_version:
            candidates = [override_version]
            version_mode = "override"
        elif pinned:
            candidates = [pinned]
            version_mode = "pinned"
        else:
            compat = utils.get_supported_versions(config["package"], cli, patches)
            if compat is None:
                raise UnknownPatchCompatibilityError(
                    f"Cannot determine patch-compatible versions for {app_name} "
                    f"(package {config['package']}): the patch bundle reports no "
                    f"supported versions for it, or the CLI could not be queried. "
                    f"Refusing to fall back to latest to avoid shipping a build "
                    f"with silently skipped patches."
                )
            elif compat:
                candidates = compat
                version_mode = "compat"
            else:
                try:
                    latest = platform_module.get_latest_version(app_name, config)
                except Exception as e:
                    logging.debug(f"Could not get latest version for {app_name} on {platform}: {e}")
                    latest = None
                candidates = [latest] if latest else []
                version_mode = "latest"
        set_version_mode(version_mode)

        last_error: Exception | None = None
        for version in candidates:
            if not version:
                continue
            # Some platforms (APKPure) list several per-device variant
            # downloads for one version; fetch all of them and combine, so
            # the bundle carries every variant's splits (notably all ABIs).
            links: list[str] = []
            multi = getattr(platform_module, "get_download_links", None)
            if callable(multi):
                try:
                    links = multi(version, app_name, config) or []
                except Exception as e:
                    logging.debug(f"get_download_links failed for {app_name}: {e}")
                    links = []
            if not links:
                download_link = platform_module.get_download_link(version, app_name, config)
                if download_link:
                    links = [download_link]
            if not links:
                last_error = ValueError(f"No download link found for {app_name} version {version}")
                continue
            try:
                filepath = _download_links(links)
                if filepath is None:
                    raise ValueError(f"Failed to combine variant downloads for {app_name} version {version}")
                filepath = utils.ensure_usable_apk(filepath, app_name, version)
                if filepath is None:
                    last_error = ValueError(f"Unusable download for {app_name} version {version}")
                    continue
                ok_abi, abis = utils.has_required_abis(filepath, arch)
                if not ok_abi:
                    logging.warning(
                        f"Discarding download from {platform} for {app_name} v{version}: "
                        f"it provides ABIs {sorted(abis)}, which do not cover {arch or 'universal'}; trying next candidate"
                    )
                    record_rejected_abis(abis)
                    filepath.unlink(missing_ok=True)
                    last_error = ValueError(f"Incompatible ABIs {sorted(abis)} for {app_name} v{version}")
                    continue
                return filepath, version, candidates
            except Exception as e:
                last_error = e
                continue

        raise last_error or ValueError(f"No downloadable versions found for {app_name} on {platform}")

    except UnknownPatchCompatibilityError:
        # Policy refusal: never swallow this as a download error. The build
        # must fail loudly so the version mismatch gets fixed instead of
        # shipping a broken latest build.
        raise
    except Exception as e:
        logging.error(f"Unexpected error: {e}")
        return None, None, []

# Order mirrors are asked for a version. Kept in the same order as the
# download_* methods in src/__main__.py.
_CANDIDATE_PLATFORMS = (
    "apkmirror",
    "apkpure",
    "aptoide",
    "uptodown",
    "apkfab",
    "androidapksbox",
    "github",
    "codeberg",
    "apkcombo",
)


def _platform_config(app_name: str, platform: str) -> dict | None:
    path = Path("apps") / platform / f"{app_name}.json"
    if not path.exists():
        return None
    try:
        with path.open() as f:
            config = json.load(f)
    except Exception:
        return None
    return config if config.get("package") else None


def resolve_candidate_versions(
    app_name: str, cli: str, patches: str
) -> tuple[list[str], str]:
    """Resolve the versions to try once, highest priority first.

    The app's pinned version wins; otherwise the patch CLI's compatible
    versions are used, highest first; version-agnostic patches fall back to
    the store's latest version. This mirrors the rules ``download_platform``
    used to apply per source, but lets ``run_build`` try each version across
    every mirror before accepting an older version from one mirror.
    """
    configs = []
    for platform in _CANDIDATE_PLATFORMS:
        config = _platform_config(app_name, platform)
        if config:
            configs.append((platform, config))
    if not configs:
        raise FileNotFoundError(
            f"Config file not found for {app_name} on any supported platform"
        )

    for _, config in configs:
        pinned = (config.get("version") or "").strip()
        if pinned:
            return [pinned], "pinned"

    compat_by_package: dict[str, list[str] | None] = {}
    saw_agnostic = False
    for platform, config in configs:
        package = config["package"]
        if package not in compat_by_package:
            compat_by_package[package] = utils.get_supported_versions(
                package, cli, patches
            )
        compat = compat_by_package[package]
        if compat is None:
            continue
        if compat:
            return list(compat), "compat"
        saw_agnostic = True
        module = globals().get(platform)
        get_latest = getattr(module, "get_latest_version", None)
        if callable(get_latest):
            try:
                latest = get_latest(app_name, config)
            except Exception as e:
                logging.debug(
                    f"Could not get latest version for {app_name} on {platform}: {e}"
                )
                latest = None
            if isinstance(latest, str) and latest.strip():
                return [latest.strip()], "latest"

    if compat_by_package and all(v is None for v in compat_by_package.values()):
        raise UnknownPatchCompatibilityError(
            f"Cannot determine patch-compatible versions for {app_name}: the "
            f"patch bundle reports no supported versions for its package(s), "
            f"or the CLI could not be queried. Refusing to fall back to latest "
            f"to avoid shipping a build with silently skipped patches."
        )
    return [], "latest" if saw_agnostic else ""

# Update the specific download functions
def download_apkmirror(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "apkmirror", cli, patches, arch, override_version)

def download_github(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "github", cli, patches, arch, override_version)

def download_codeberg(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "codeberg", cli, patches, arch, override_version)

def download_apkpure(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "apkpure", cli, patches, arch, override_version)

def download_aptoide(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "aptoide", cli, patches, arch, override_version)

def download_uptodown(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "uptodown", cli, patches, arch, override_version)

def download_apkcombo(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "apkcombo", cli, patches, arch, override_version)

def download_apkfab(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "apkfab", cli, patches, arch, override_version)

def download_androidapksbox(
    app_name: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
) -> tuple[Path | None, str | None, list[str]]:
    return download_platform(app_name, "androidapksbox", cli, patches, arch, override_version)

def download_apkeditor() -> Path:
    max_retries = 3
    for attempt in range(max_retries):
        try:
            release = utils.detect_github_release("REAndroid", "APKEditor", "latest")

            for asset in release["assets"]:
                if asset["name"].startswith("APKEditor") and asset["name"].endswith(".jar"):
                    return download_resource(asset["browser_download_url"])

            raise RuntimeError("APKEditor .jar file not found in the latest release")
        except Exception as e:
            if attempt == max_retries - 1:
                raise RuntimeError(f"Failed to download APKEditor after {max_retries} attempts: {e}")
            logging.warning(f"APKEditor download attempt {attempt + 1} failed: {e}. Retrying...")
            time.sleep(2)  # Wait 2 seconds before retry
