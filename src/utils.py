import json
import io
import os
import re
import shutil
import time
import logging
import zipfile
from typing import List, Optional
from github.GithubException import BadCredentialsException
from src import gh
from sys import exit
import subprocess
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs, quote
from src import session

def _parseparam(s):
    while s[:1] == ";":
        s = s[1:]
        end = s.find(";")
        while end > 0 and (s.count('"', 0, end) - s.count('\\"', 0, end)) % 2:
            end = s.find(";", end + 1)
        if end < 0:
            end = len(s)
        f = s[:end]
        yield f.strip()
        s = s[end:]


def parse_header(line):
    """Parse a Content-type like header.
    Return the main content-type and a dictionary of options.
    """
    parts = _parseparam(";" + line)
    key = parts.__next__()
    pdict = {}
    for p in parts:
        i = p.find("=")
        if i >= 0:
            name = p[:i].strip().lower()
            value = p[i + 1 :].strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
                value = value.replace("\\\\", "\\").replace('\\"', '"')
            pdict[name] = value
    return key, pdict

def find_file(files: list[Path], prefix: str = None, suffix: str = None, contains: str = None, exclude: list = None) -> Path | None:
    """Find a file with various matching criteria"""
    if exclude is None:
        exclude = []
    
    for file in files:
        # Skip excluded patterns
        if any(excl.lower() in file.name.lower() for excl in exclude):
            continue
            
        # Check all criteria
        matches = True
        
        if prefix and not file.name.startswith(prefix):
            matches = False
            
        if suffix:
            suff_tuple = tuple(suffix) if isinstance(suffix, (list, tuple)) else suffix
            if not file.name.endswith(suff_tuple):
                matches = False
            
        if contains and contains.lower() not in file.name.lower():
            matches = False
            
        if matches:
            return file
    
    # If not found with exclude, try without exclude (for fallback)
    if exclude:
        for file in files:
            matches = True
            
            if prefix and not file.name.startswith(prefix):
                matches = False
                
            if suffix and not file.name.endswith(suffix):
                matches = False
                
            if contains and contains.lower() not in file.name.lower():
                matches = False
                
            if matches:
                return file
    
    return None

def find_apksigner() -> str | None:
    on_path = shutil.which("apksigner")
    if on_path:
        return on_path

    sdk_roots = [
        "/usr/local/lib/android/sdk",  # GitHub Actions runner default
        os.environ.get("ANDROID_HOME"),
        os.environ.get("ANDROID_SDK_ROOT"),
    ]

    for root in sdk_roots:
        if not root:
            continue
        build_tools_dir = Path(root) / "build-tools"
        if not build_tools_dir.exists():
            continue
        versions = sorted(build_tools_dir.iterdir(), reverse=True)
        for version_dir in versions:
            apksigner_path = version_dir / "apksigner"
            if apksigner_path.exists() and apksigner_path.is_file():
                return str(apksigner_path)

    logging.error(
        "No apksigner found. Install Android SDK build-tools and either put "
        "apksigner on PATH or set ANDROID_HOME/ANDROID_SDK_ROOT."
    )
    return None

def run_process(
    command: List[str],
    cwd: Optional[Path] = None,
    capture: bool = False,
    stream: bool = False,
    silent: bool = False,
    check: bool = True,
    shell: bool = False
) -> Optional[str]:
    process = subprocess.Popen(
        command,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        # Tool output can contain non-UTF-8 bytes (Java console encoding, app
        # names with accents such as "Pokécardex"). Never let a stray byte turn
        # into UnicodeDecodeError and abort a build.
        errors="replace",
        shell=shell
    )

    output_lines = []

    try:
        for line in iter(process.stdout.readline, ''):
            if line:
                if not silent:
                    print(line.rstrip(), flush=True)
                if capture:
                    output_lines.append(line)
        process.stdout.close()
        return_code = process.wait()

        output = ''.join(output_lines).strip() if capture else None

        if check and return_code != 0:
            # Include captured output so callers can diagnose and optionally retry.
            raise subprocess.CalledProcessError(return_code, command, output=output)

        return output

    except FileNotFoundError as e:
        # Let callers handle this (e.g., fallback to another tool).
        raise e
    except Exception as e:
        # Do not exit() here; callers (workflow) may want to retry with a different
        # version/source or emit a clearer error message.
        raise e

def normalize_version(version: str) -> list[int]:
    parts = version.split('.')
    normalized = []
    for part in parts:
        match = re.match(r'(\d+)', part)
        if match:
            normalized.append(int(match.group(1)))
        else:
            normalized.append(0)
    
    # Include build number in comparison for versions like "6.6 build 002"
    build_match = re.search(r'build\s+(\d+)', version, re.IGNORECASE)
    if build_match:
        normalized.append(int(build_match.group(1)))
    
    # Also check for parentheses format like "32.30.0(1575420)"
    paren_match = re.search(r'\((\d+)\)$', version)
    if paren_match:
        normalized.append(int(paren_match.group(1)))
    
    return normalized

def get_highest_version(versions: list[str]) -> str | None:
    if not versions:
        return None
    highest_version = versions[0]
    for v in versions[1:]:
        if normalize_version(v) > normalize_version(highest_version):
            highest_version = v
    return highest_version

def _reports_no_compatible_versions(output: str) -> bool:
    """True when the patch CLI explicitly reports that it has nothing for the app.

    Morphe/ReVanced print e.g. ``No compatible versions found in: patches.mpp``
    when no patch in the bundle targets the queried package. That is a definite
    "unsupported", not "patches are version-agnostic": building the store's
    latest in that case can only produce an APK that no patch applies to.
    """
    return re.search(r"no compatible versions", output or "", re.IGNORECASE) is not None


_VERSION_CODE_RE = re.compile(
    r"(ARM64_V8A|ARMEABI_V7A|ARMEABI|x86_64|x86)\s*=\s*(\d+)", re.IGNORECASE
)
_VERSION_CODE_ARCH = {
    "arm64_v8a": "arm64-v8a",
    "armeabi_v7a": "armeabi-v7a",
    "armeabi": "armeabi",
    "x86_64": "x86_64",
    "x86": "x86",
}
# version -> {arch: versionCode}, as declared by the patch CLI.
_version_codes: dict[str, dict[str, int]] = {}
_VERSION_LINE_RE = re.compile(
    r"(?P<version>\d[\w.+()\-]*)\s*\[versionCodes:\s*(?P<codes>[^\]]+)\]"
)


def remember_version_codes(cli_output: str) -> None:
    """Record the version -> ABI -> versionCode table the patch CLI prints.

    Morphe CLI prints one line per supported version, for example::

        6.7.8 [versionCodes: ARM64_V8A=5454, ARMEABI_V7A=5454] (1 patch)
        6.7.9 [versionCodes: ARM64_V8A=5455, ARMEABI_V7A=5455] (1 patch)

    Codes are per version, not per app: comparing a 6.7.8 download against the
    6.7.9 code would reject a perfectly good build.
    """
    _version_codes.clear()
    for match in _VERSION_LINE_RE.finditer(cli_output or ""):
        version = match.group("version").strip()
        codes: dict[str, int] = {}
        for abi, code in _VERSION_CODE_RE.findall(match.group("codes")):
            arch = _VERSION_CODE_ARCH.get(abi.lower())
            if arch:
                codes[arch] = int(code)
        if version and codes:
            _version_codes[version] = codes


def _codes_for_version(version: str | None) -> dict[str, int] | None:
    if not version:
        return None
    direct = _version_codes.get(version.strip())
    if direct is not None:
        return direct
    target = normalize_version(version)
    if not target:
        return None
    for known, codes in _version_codes.items():
        if normalize_version(known) == target:
            return codes
    return None


def preferred_version_code(arch: str | None, version: str | None = None) -> int | None:
    """Return the patch-declared versionCode for ``arch`` at ``version``.

    Returns None when the CLI declared nothing for that version or ABI. Without
    an explicit ``version`` the answer is only given when every declared version
    agrees on the code; otherwise None (no evidence, callers must not reject).
    """
    normalized = (arch or "universal").strip().lower()
    if normalized in ("universal", "noarch", ""):
        normalized = "arm64-v8a"

    codes = _codes_for_version(version)
    if codes is not None:
        return codes.get(normalized)

    known = {c[normalized] for c in _version_codes.values() if normalized in c}
    return known.pop() if len(known) == 1 else None


def get_supported_versions(package_name: str, cli: str, patches: str) -> Optional[list[str]]:
    """Return the app versions the patch bundle declares compatibility with.

    Returns:
        list[str]: specific compatible versions, highest first. The caller must
            build one of these and must NOT fall back to the store's latest.
        []: the CLI query succeeded but no specific versions were declared
            (patches are version-agnostic); building latest is safe.
        None: the CLI query itself failed, so patch compatibility is unknown.
            The caller must NOT build; guessing latest risks shipping a build
            with silently skipped patches.
    """
    # Morphe CLI and ReVanced CLI have different list-versions syntax
    cli_name = Path(cli).name.lower()
    is_morphe_cli = 'morphe' in cli_name
    is_revanced_v6_or_newer = 'revanced-cli-6' in cli_name or 'revanced-cli-7' in cli_name or 'revanced-cli-8' in cli_name

    if is_morphe_cli:
        # Morphe CLI docs officially describe `list-patches --with-packages --with-versions`
        # (and the output tends to include more complete version information than
        # `list-versions`, which may only show "most common" compatible versions).
        #
        # We still try `list-versions` first because it's lighter, but if it
        # yields too little info we fall back to parsing `list-patches`.
        cmd = [
            'java', '-jar', cli,
            'list-versions',
            '-f', package_name,
            '--patches', patches
        ]
    elif is_revanced_v6_or_newer:
        cmd = [
            'java', '-jar', cli,
            'list-versions',
            '-p', patches, '-b',
            '-f', package_name
        ]
    else:
        # ReVanced CLI: pass patches as positional arg
        cmd = [
            'java', '-jar', cli,
            'list-versions',
            '-f', package_name,
            patches
        ]

    # We want the raw output even if the CLI returns a non-zero exit code (bad
    # args, missing patches, etc.) so we can decide what to do.
    output = run_process(cmd, capture=True, silent=True, check=False)

    # Morphe CLI omits disabled-by-default patches and experimental targets
    # unless -u (--count-unused-patches) and -x (--include-experimental) are passed.
    if is_morphe_cli and (not output or len(output.splitlines()) <= 2):
        retry_out = run_process([*cmd, "-u", "-x"], capture=True, silent=True, check=False)
        if retry_out and len(retry_out.splitlines()) > 2:
            retry_first = retry_out.splitlines()[0].strip().lower()
            if 'usage:' not in retry_first and 'unmatched argument' not in retry_first and 'error' not in retry_first:
                output = retry_out

    if not output:
        logging.warning("No output returned from list-versions command")
        return None

    lines = output.splitlines()
    logging.info(f"CLI raw output lines: {lines}")
    remember_version_codes(output)

    # Detect CLI error/usage output (wrong syntax, unrecognized args, etc.)
    first_line = lines[0].strip().lower()
    if 'usage:' in first_line or 'unmatched argument' in first_line or 'error' in first_line:
        logging.warning(f"CLI returned error/usage output, cannot determine version")
        return None

    if len(lines) <= 2:
        if _reports_no_compatible_versions(output):
            logging.warning(
                f"Patch bundle reports no compatible versions for {package_name}; "
                "treating the app as unsupported instead of building a stock APK"
            )
            return None
        logging.warning("Output has no version lines")
        return []

    versions = []
    for line in lines[2:]:
        line = line.strip()
        if line and 'Any' not in line:
            # Parse version - may include "build XXX" suffix
            # Format: "6.6 build 002" or "32.30.0(1575420)" or just "6.6"
            parts = line.split()
            if parts:
                version = parts[0]
                # Validate it looks like a version (starts with a digit)
                if not version[0].isdigit():
                    continue
                # Check if next parts are "build XXX"
                if len(parts) >= 3 and parts[1].lower() == 'build':
                    version = f"{parts[0]} build {parts[2]}"
                versions.append(version)

    # If Morphe CLI only returned a tiny "most common" list (or nothing),
    # attempt to derive a fuller candidate set from `list-patches`.
    if is_morphe_cli and len(versions) <= 1:
        try:
            alt_cmd = [
                "java", "-jar", cli,
                "list-patches",
                "--with-packages",
                "--with-versions",
                "--patches", patches,
            ]
            alt_out = run_process(alt_cmd, capture=True, silent=True, check=False) or ""
            derived: list[str] = []
            for ln in alt_out.splitlines():
                if package_name not in ln:
                    continue
                # Grab any versions mentioned on the same line as the package name.
                for m in re.finditer(r"\d+(?:\.\d+)+(?:\(\d+\))?", ln):
                    derived.append(m.group(0))
            if derived:
                versions.extend(derived)
        except Exception:
            pass

    if not versions:
        if _reports_no_compatible_versions(output):
            logging.warning(
                f"Patch bundle reports no compatible versions for {package_name}; "
                "treating the app as unsupported instead of building a stock APK"
            )
            return None
        logging.warning("No supported versions found")
        return []

    # Sort highest -> lowest.
    versions = sorted(set(versions), key=normalize_version, reverse=True)
    logging.info(f"CLI parsed versions: {versions}")
    return versions


def get_supported_version(package_name: str, cli: str, patches: str) -> Optional[str]:
    """Backwards compatible helper: returns the highest compatible version, if any.

    Returns None when the CLI query fails OR when patches are version-agnostic.
    """
    versions = get_supported_versions(package_name, cli, patches)
    return versions[0] if versions else None

def _sanitize_filename(name: str) -> str:
    """Replace OS-reserved characters so titles like 'SoundCloud: ...' work cross-platform."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', unquote(name)).strip(" .")
    return cleaned or "download.apk"


def extract_filename(response, fallback_url=None) -> str:
    cd = response.headers.get('content-disposition')
    if cd:
        _, params = parse_header(cd)
        filename = params.get('filename') or params.get('filename*')
        if filename:
            return _sanitize_filename(filename)

    parsed = urlparse(response.url)
    query_params = parse_qs(parsed.query)
    rcd = query_params.get('response-content-disposition')
    if rcd:
        _, params = parse_header(unquote(rcd[0]))
        filename = params.get('filename') or params.get('filename*')
        if filename:
            return _sanitize_filename(filename)

    path = urlparse(fallback_url or response.url).path
    return _sanitize_filename(Path(path).name)

def gh_api_request(endpoint: str) -> dict:
    """Make a GitHub API request using the 'gh' CLI as it handles tokens more robustly in Actions"""
    env = os.environ.copy()
    # Ensure GH_TOKEN is set for the gh cli
    if "GITHUB_TOKEN" in env and "GH_TOKEN" not in env:
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
        
    try:
        result = subprocess.run(
            ["gh", "api", endpoint],
            capture_output=True,
            text=True,
            env=env,
            check=True
        )
        return json.loads(result.stdout)
    except Exception as e:
        logging.debug(f"gh api {endpoint} failed: {e}")
        raise


def fetch_json(url: str, headers: dict | None = None) -> dict | list:
    response = session.get(url, headers=headers or {})
    response.raise_for_status()
    return response.json()


def normalize_source_entry(entry: dict) -> dict:
    provider = (entry.get("provider") or "github").lower().strip()
    tag = (entry.get("tag") or "latest").strip() or "latest"

    if provider in ("github", "codeberg"):
        user = (entry.get("user") or "").strip()
        repo = (entry.get("repo") or "").strip()
        if not user or not repo:
            raise ValueError(f"{provider} source entries require user and repo")
        return {
            "provider": provider,
            "tag": tag,
            "user": user,
            "repo": repo,
            "identity": f"{user}/{repo}",
        }

    if provider == "gitlab":
        project = (entry.get("project") or "").strip()
        if not project:
            raise ValueError("gitlab source entries require project")
        return {
            "provider": provider,
            "tag": tag,
            "project": project,
            "identity": project,
        }

    raise ValueError(f"Unsupported source provider: {provider}")


def normalize_release(tag_name: str, published_at: str, assets: list[dict]) -> dict:
    return {
        "tag_name": tag_name or "?",
        "published_at": published_at or "?",
        "assets": [
            {
                "name": asset.get("name", ""),
                "browser_download_url": asset.get("browser_download_url")
                or asset.get("direct_asset_url")
                or asset.get("url", ""),
            }
            for asset in assets
            if asset.get("name")
        ],
    }


def detect_release(entry: dict) -> dict:
    normalized = normalize_source_entry(entry)
    provider = normalized["provider"]

    if provider == "github":
        release = detect_github_release(normalized["user"], normalized["repo"], normalized["tag"])
        return normalize_release(
            release.get("tag_name"),
            release.get("published_at") or release.get("created_at"),
            release.get("assets") or [],
        )

    if provider == "gitlab":
        return detect_gitlab_release(normalized["project"], normalized["tag"])

    if provider == "codeberg":
        return detect_codeberg_release(normalized["user"], normalized["repo"], normalized["tag"])

    raise ValueError(f"Unsupported source provider: {provider}")


def detect_gitlab_release(project: str, tag: str) -> dict:
    encoded = quote(project, safe="")
    if tag == "latest":
        data = fetch_json(f"https://gitlab.com/api/v4/projects/{encoded}/releases/permalink/latest")
    elif tag in ("", "dev", "prerelease"):
        releases = fetch_json(f"https://gitlab.com/api/v4/projects/{encoded}/releases")
        if not isinstance(releases, list) or not releases:
            raise ValueError(f"No releases found for GitLab project {project}")
        data = releases[0]
    else:
        data = fetch_json(f"https://gitlab.com/api/v4/projects/{encoded}/releases/{quote(tag, safe='')}")

    if not isinstance(data, dict):
        raise ValueError(f"Unexpected GitLab release response shape for {project}/{tag}")
    assets = (data.get("assets") or {}).get("links") or []
    return normalize_release(data.get("tag_name"), data.get("released_at"), assets)


def detect_codeberg_release(user: str, repo: str, tag: str) -> dict:
    base = f"https://codeberg.org/api/v1/repos/{user}/{repo}/releases"
    if tag == "latest":
        data = fetch_json(f"{base}/latest")
    elif tag in ("", "dev", "prerelease"):
        releases = fetch_json(base)
        if not isinstance(releases, list) or not releases:
            raise ValueError(f"No releases found for Codeberg repo {user}/{repo}")
        data = releases[0]
    else:
        data = fetch_json(f"{base}/tags/{quote(tag, safe='')}")

    if not isinstance(data, dict):
        raise ValueError(f"Unexpected Codeberg release response shape for {user}/{repo}/{tag}")
    return normalize_release(data.get("tag_name"), data.get("published_at"), data.get("assets") or [])

def _select_release_by_tag(releases: list[dict], tag: str, user: str, repo: str) -> dict:
    """Pick the matching newest release dict for '', 'dev', or 'prerelease'."""
    if not releases:
        raise ValueError(f"No releases found for {user}/{repo}")
    if tag == "":
        return max(releases, key=lambda x: x['created_at'])
    if tag == "dev":
        devs = [r for r in releases if 'dev' in r['tag_name'].lower()]
        if not devs:
            raise ValueError(f"No dev release found for {user}/{repo}")
        return max(devs, key=lambda x: x['created_at'])
    pres = [r for r in releases if r['prerelease']]
    if not pres:
        raise ValueError(f"No prerelease found for {user}/{repo}")
    return max(pres, key=lambda x: x['created_at'])


def detect_github_release(user: str, repo: str, tag: str) -> dict:
    if tag == "latest":
        release_lookup = "latest"
    elif tag in ["", "dev", "prerelease"]:
        release_lookup = tag or "most recent"
    else:
        release_lookup = tag

    # Small sleep to avoid hammering the API and mitigate transient 401s
    time.sleep(1)

    max_retries = 3
    for attempt in range(max_retries):
        try:
            # Prefer 'gh' CLI as it handles tokens more robustly in Actions environment
            if attempt < 2 and shutil.which("gh"):
                logging.info(f"Fetching release {tag} for {user}/{repo} (attempt {attempt + 1})...")
                
                if tag == "latest":
                    data = gh_api_request(f"repos/{user}/{repo}/releases/latest")
                    return data
                elif tag in ["", "dev", "prerelease"]:
                    data = gh_api_request(f"repos/{user}/{repo}/releases")
                    if not isinstance(data, list):
                        # Handle case where API might return a single object (unlikely for /releases)
                        data = [data]
                    return _select_release_by_tag(data, tag, user, repo)
                else:
                    data = gh_api_request(f"repos/{user}/{repo}/releases/tags/{tag}")
                    return data
            else:
                # Fallback to PyGithub
                logging.warning(f"Falling back to PyGithub for {user}/{repo}...")
                repo_obj = gh.get_repo(f"{user}/{repo}")
                if tag == "latest":
                    release = repo_obj.get_latest_release()
                    return release.raw_data
                if tag in ["", "dev", "prerelease"]:
                    releases = [r.raw_data for r in repo_obj.get_releases()[:20]]
                    return _select_release_by_tag(releases, tag, user, repo)
                return repo_obj.get_release(tag).raw_data
                    
        except Exception as e:
            if attempt < max_retries - 1:
                wait_time = (attempt + 1) * 3
                logging.warning(f"Attempt {attempt + 1} failed for {user}/{repo}: {e}. Retrying in {wait_time}s...")
                time.sleep(wait_time)
                continue
            
            # Special message for 401 on external repos
            err_msg = str(e).lower()
            if "401" in err_msg or "unauthorized" in err_msg or "bad credentials" in err_msg:
                is_external = user.lower() not in (os.environ.get("GITHUB_REPOSITORY", "").lower())
                if is_external:
                    logging.error(
                        "❌ 401 Unauthorized for external repository %s/%s. "
                        "The default GITHUB_TOKEN in Actions cannot access private external repositories. "
                        "If this repo is private, please use a Personal Access Token (PAT) with 'repo' scope "
                        "stored as a secret (e.g., CUSTOM_GH_TOKEN) and update your workflow.",
                        user, repo
                    )
                raise RuntimeError("Bad GitHub credentials for release lookup") from e
            
            logging.error(f"Error fetching release {tag} for {user}/{repo} after {max_retries} attempts: {e}")
            raise

def detect_source_type(cli_file: Path, patches_file: Path) -> str:
    """Detect if we're using Morphe or ReVanced based on downloaded files"""
    if cli_file and "morphe" in cli_file.name.lower() and patches_file and patches_file.suffix == ".mpp":
        return "morphe"
    elif cli_file and "revanced" in cli_file.name.lower() and patches_file and patches_file.suffix in [".jar", ".rvp"]:
        return "revanced"
    return "unknown"


def strip_zip_entries(zip_path: Path, patterns: list[str]) -> bool:
    """Strip matching file patterns from a ZIP archive; return True if modified."""
    if not zip_path or not zip_path.exists():
        return False

    import fnmatch
    try:
        with zipfile.ZipFile(zip_path, 'r') as zin:
            if not any(any(fnmatch.fnmatch(item.filename, p) for p in patterns) for item in zin.infolist()):
                return False
    except Exception as e:
        logging.debug(f"Failed inspecting zip before strip: {e}")
        return False

    if shutil.which("zip"):
        try:
            run_process(["zip", "--delete", str(zip_path)] + patterns, silent=True, check=False)
            return True
        except Exception:
            pass

    # Pure Python fallback using zipfile
    temp_zip = zip_path.with_suffix(".tmp.zip")
    try:
        modified = False
        with zipfile.ZipFile(zip_path, 'r') as zin:
            with zipfile.ZipFile(temp_zip, 'w', compression=zin.compression) as zout:
                for item in zin.infolist():
                    if any(fnmatch.fnmatch(item.filename, p) for p in patterns):
                        modified = True
                        continue
                    zout.writestr(item, zin.read(item.filename))
        if modified:
            zip_path.unlink()
            temp_zip.rename(zip_path)
            return True
        temp_zip.unlink(missing_ok=True)
    except Exception as e:
        logging.debug(f"Failed to strip zip entries: {e}")
        if temp_zip.exists():
            temp_zip.unlink(missing_ok=True)
    return False


def check_apk_integrity(apk_path: Path) -> bool:
    """Validate that APK is a valid uncorrupted zip archive."""
    if not apk_path or not apk_path.exists() or apk_path.stat().st_size == 0:
        return False
    try:
        if not zipfile.is_zipfile(apk_path):
            return False
        with zipfile.ZipFile(apk_path, 'r') as z:
            bad_file = z.testzip()
            if bad_file is not None:
                return False
        return True
    except Exception:
        return False


BUNDLE_SUFFIXES = (".xapk", ".apks", ".apkm")


def _is_bundle(path: Path) -> bool:
    """Return True if the file is an APK bundle (XAPK/APKS/APKM or a zip
    containing APK files). Bundle containers are not Android-signed; the
    APK inside is."""
    if not path or not path.exists():
        return False
    if path.suffix.lower() in BUNDLE_SUFFIXES:
        return True
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path, "r") as z:
                return any(n.lower().endswith(".apk") for n in z.namelist())
    except Exception:
        pass
    return False


def ensure_usable_apk(apk_path: Path, app_name: str, version: str) -> Path | None:
    """Return ``apk_path`` if it is a usable download.

    Follows the pattern of proven auto-builders (e.g. nikhilbadyal/docker-py-revanced):
    only verify the file is a valid zip archive. Do NOT check Android signatures
    here: bundle containers (XAPK/APKS/APKM) are not signed, and the patcher
    itself reports truly unusable input. Signature pre-checks caused good
    downloads to be discarded.

    Bundle files pass through for the downstream APKEditor merge; standalone
    APKs pass through for direct patching.
    """
    if not apk_path or not apk_path.exists() or apk_path.stat().st_size == 0:
        logging.warning(f"Download missing or empty for {app_name}; discarding")
        return None

    if not check_apk_integrity(apk_path):
        logging.warning(f"Download {apk_path.name} is not a valid zip; discarding")
        apk_path.unlink(missing_ok=True)
        return None

    if _is_bundle(apk_path):
        logging.info(f"Bundle {apk_path.name} passes zip integrity; leaving for APKEditor merge")
    else:
        logging.info(f"APK {apk_path.name} passes zip integrity check")

    return apk_path


KNOWN_ABIS = {"arm64-v8a", "armeabi-v7a", "armeabi", "x86", "x86_64"}
_SPLIT_ABI_RE = re.compile(r"config\.([a-z0-9_]+)\.apk$", re.IGNORECASE)


def _normalize_abi(token: str) -> str:
    return token.strip().lower().replace("_", "-")


def download_abis(path: Path) -> set[str]:
    """Return the native ABIs a downloaded APK or bundle provably provides.

    Plain APK: its ``lib/<abi>/`` entries. Bundle (XAPK/APKS/APKM): the
    ``config.<abi>`` split APK names (which is exactly what the APKEditor
    merge will carry into the merged APK) plus any ``lib/<abi>/`` entries.

    An empty set means "no evidence": the app may have no native code at
    all, or its libraries sit inside a bundle's base APK where this listing
    cannot see them. Callers must only reject a download on positive
    evidence (a non-empty set missing a required ABI), never on an empty
    set.
    """
    abis: set[str] = set()
    if not path or not path.exists() or not zipfile.is_zipfile(path):
        return abis
    try:
        with zipfile.ZipFile(path, "r") as z:
            for name in z.namelist():
                parts = name.split("/")
                if len(parts) >= 2 and parts[0] == "lib":
                    abi = _normalize_abi(parts[1])
                    if abi in KNOWN_ABIS:
                        abis.add(abi)
                m = _SPLIT_ABI_RE.search(name)
                if m:
                    abi = _normalize_abi(m.group(1))
                    if abi in KNOWN_ABIS:
                        abis.add(abi)
    except Exception:
        pass
    return abis


def required_abis_for_arch(arch: str | None) -> set[str]:
    """Return the native ABI set required for a target build architecture."""
    normalized = (arch or "universal").strip() or "universal"
    if normalized in ("universal", "noarch"):
        return {"arm64-v8a"}
    return {normalized}


def has_required_abis(path: Path, arch: str | None) -> tuple[bool, set[str]]:
    """Check whether ``path`` satisfies ``arch`` based on observable native ABIs.

    Empty ABI set means no native libraries were detected (noarch/Java-only
    or libraries inside a nested base APK), which is accepted per ``download_abis``.
    """
    abis = download_abis(path)
    if not abis:
        return True, abis
    return required_abis_for_arch(arch).issubset(abis), abis


_VERSION_CODE_ATTR_RES_ID = 0x0101021B


def _axml_version_code(data: bytes) -> int | None:
    """Read ``android:versionCode`` from a binary AndroidManifest.xml."""
    import struct

    if len(data) < 8 or struct.unpack_from("<HHI", data)[0] != 0x0003:
        return None
    version_index = None
    offset = 8
    while offset + 8 <= len(data):
        kind, header, size = struct.unpack_from("<HHI", data, offset)
        if header < 8 or size < header or offset + size > len(data):
            return None
        if kind == 0x0180:  # resource map: attribute-name index -> resource id
            for index in range((size - header) // 4):
                value = struct.unpack_from("<I", data, offset + header + index * 4)[0]
                if value == _VERSION_CODE_ATTR_RES_ID:
                    version_index = index
        elif kind == 0x0102:  # first start element (the <manifest> root)
            extension = offset + header
            start, width, count = struct.unpack_from("<HHH", data, extension + 8)
            if width:
                for index in range(count):
                    attribute = extension + start + index * width
                    if attribute + 20 > len(data):
                        break
                    _ns, name, _raw, _vsize, _res, vtype, value = struct.unpack_from(
                        "<IIIHBBI", data, attribute
                    )
                    if version_index is not None and name == version_index and vtype in (0x10, 0x11):
                        return int(value)
            return None
        offset += size
    return None


def read_version_code(path) -> int | None:
    """Return the native ``versionCode`` of an APK or split bundle.

    Mirrors publish several uploads under one version *name* (different rollout
    builds). The patch CLI declares the exact ``versionCodes:`` it was built
    against, so callers use this to reject a download that is the right version
    string but the wrong build.

    A standalone APK carries the manifest at its root; an XAPK/APKM/APKS bundle
    carries it inside the base APK, which is read here too. Returns None when no
    manifest can be found (no evidence -> never reject on None).
    """
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if "AndroidManifest.xml" in names:
                return _axml_version_code(archive.read("AndroidManifest.xml"))
            nested_apks = [n for n in names if n.lower().endswith(".apk")]
            # base.apk first, then the shortest names (the base split).
            nested_apks.sort(key=lambda n: (not n.lower().endswith("base.apk"), len(n)))
            for name in nested_apks:
                try:
                    nested = zipfile.ZipFile(io.BytesIO(archive.read(name)))
                except Exception:
                    continue
                if "AndroidManifest.xml" not in nested.namelist():
                    continue
                code = _axml_version_code(nested.read("AndroidManifest.xml"))
                if code is not None:
                    return code
    except Exception:
        return None
    return None


def combine_bundles(paths: list[Path], out_path: Path) -> Path | None:
    """Combine several bundle files into one bundle holding the union of
    their entries (first occurrence wins on duplicate names).

    Mirrors serve per-device variants of the same app version as separate
    XAPKs whose split sets differ (one carries the arm64-v8a config split,
    another the armeabi-v7a split, a third extra languages). Merging any
    single variant produces an APK that lacks the other variants' splits;
    the union is what a full bundle would have contained.
    """
    try:
        seen: set[str] = set()
        with zipfile.ZipFile(out_path, "w") as zout:
            for p in paths:
                with zipfile.ZipFile(p, "r") as zin:
                    for item in zin.infolist():
                        if item.is_dir() or item.filename in seen:
                            continue
                        seen.add(item.filename)
                        zout.writestr(item, zin.read(item.filename))
        logging.info(
            f"Combined {len(paths)} bundle variants into {out_path.name} "
            f"({len(seen)} unique entries)"
        )
        return out_path
    except Exception as e:
        logging.warning(f"Failed to combine bundle variants: {e}")
        out_path.unlink(missing_ok=True)
        return None
