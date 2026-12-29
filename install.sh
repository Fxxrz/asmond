#!/bin/bash
# macOS direct installer. The Python installer below uses only the stdlib.
# Saved copies are retained; only our own temporary downloads are cleaned up.
set -euo pipefail

fail() { printf 'Asmond installer: %s\n' "$*" >&2; exit 1; }
[[ "$(/usr/bin/uname -s)" == Darwin ]] || fail 'This system is not supported. Asmond requires macOS.'
case "$(/usr/bin/uname -m)" in arm64|x86_64) ;; *) fail 'Unsupported Mac architecture.' ;; esac
[[ "$(/usr/bin/id -u)" != 0 ]] || fail 'Run as your normal user, not with sudo.'
[[ "$(/usr/sbin/sysctl -in sysctl.proc_translated 2>/dev/null || true)" != 1 ]] || fail 'Open a native terminal, not a Rosetta terminal.'

requested_python=''
previous=''
for argument in "$@"; do
    if [[ "$previous" == --python ]]; then requested_python="$argument"; fi
    case "$argument" in
        --python=*) requested_python="${argument#--python=}" ;;
        --help|-h)
            printf '%s\n' 'Asmond direct installer (macOS only)' \
                'Options: --prefix DIR --bin-dir DIR --python FILE --version X.Y.Z' \
                '         --channel stable|nightly --yes --add-path --allow-shadow --update --rollback' \
                'Local testing: --archive FILE --sha256 HASH --version X.Y.Z[-dev.N]' \
                'No root install, source builds or automatic Homebrew migration.'
            exit 0 ;;
    esac
    previous="$argument"
done

usable_python() {
    # /usr/bin/python3 can be a CLT stub that otherwise opens an installation UI.
    if [[ "$1" == /usr/bin/python3 ]] && ! /usr/bin/xcode-select -p >/dev/null 2>&1; then return 1; fi
    [[ -x "$1" ]] && "$1" -I -c 'import ctypes,curses,platform,sys; assert sys.version_info >= (3,10) and sys.maxsize > 2**32; assert platform.system()=="Darwin"; assert platform.machine()==sys.argv[1]' "$(/usr/bin/uname -m)" >/dev/null 2>&1
}

python_bin=''
if [[ -n "$requested_python" ]]; then
    usable_python "$requested_python" || fail 'The selected Python must be native, 64-bit, version 3.10+, with ctypes and curses.'
    python_bin="$requested_python"
else
    for candidate in "$(command -v python3 2>/dev/null || true)" \
        /opt/homebrew/opt/python@3.14/bin/python3.14 /usr/local/opt/python@3.14/bin/python3.14 \
        /Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14 \
        /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 \
        /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 \
        /usr/bin/python3; do
        if usable_python "$candidate"; then python_bin="$candidate"; break; fi
    done
fi

bootstrap_temp=''
cleanup() { if [[ -n "$bootstrap_temp" ]]; then /bin/rm -f "$bootstrap_temp/python.pkg"; /bin/rmdir "$bootstrap_temp" 2>/dev/null || true; fi; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ -z "$python_bin" ]]; then
    # This opt-in fallback never builds Python. Pin changes require reviewing the
    # official python.org release metadata and its macOS installer digest.
    printf '%s\n' 'No suitable Python was found. Download the signed Python.org 3.14.10 installer?' \
        'This installs Python system-wide and macOS will request administrator approval.'
    answer=''
    if ! { printf 'Continue? [y/N] ' >/dev/tty; read -r answer </dev/tty; } 2>/dev/null; then
        fail 'Install Python 3.10+ first, or provide --python /absolute/path/to/python3.'
    fi
    case "$answer" in y|Y|yes|YES) ;; *) fail 'Cancelled; Python was not installed.' ;; esac
    bootstrap_temp="$(/usr/bin/mktemp -d /tmp/asmond-python.XXXXXX)"
    /usr/bin/curl --disable --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
        --connect-timeout 15 --max-time 300 --max-filesize 150000000 \
        --output "$bootstrap_temp/python.pkg" 'https://www.python.org/ftp/python/3.14.10/python-3.14.10-macos11.pkg'
    actual="$(/usr/bin/shasum -a 256 "$bootstrap_temp/python.pkg")"
    [[ "${actual%% *}" == 286c7018aa2730f6747ca433dccdc2b31be45f078a9ea0ffa44d5f06368fd2d7 ]] || fail 'Python package checksum mismatch.'
    signature="$(/usr/sbin/pkgutil --check-signature "$bootstrap_temp/python.pkg")" || fail 'Invalid Python package signature.'
    [[ "$signature" == *'Developer ID Installer: Python Software Foundation'* ]] || fail 'Unexpected Python package signer.'
    /usr/sbin/spctl --assess --type install "$bootstrap_temp/python.pkg" || fail 'macOS did not accept the Python package.'
    /usr/bin/sudo /usr/sbin/installer -pkg "$bootstrap_temp/python.pkg" -target /
    python_bin=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14
    usable_python "$python_bin" || fail 'Python installation did not complete. Rerun this installer after installing Python.'
fi

"$python_bin" -I - "$@" <<'ASMOND_INSTALLER_PY'
from __future__ import annotations

import argparse
import contextlib
import ctypes
from datetime import datetime
import errno
from functools import cache
import gzip
import hashlib
import io
import json
import os
import platform
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
import zlib

REPOSITORY = "Fxxrz/asmond"
MANAGER = "asmond-direct-v1"
LEGACY_RUNTIME_FILES = (
    "asmond.py", "asmond_cpu.py", "asmond_formatting.py", "asmond_layout.py",
    "asmond_metrics_memory.py", "asmond_models.py", "asmond_ports.py",
    "asmond_powermetrics.py", "asmond_process.py", "asmond_record.py", "asmond_settings.py",
    "asmond_smc.py", "asmond_system.py",
)
RUNTIME_FILES = (
    'asmond.py',
    'asmond_app/__init__.py',
    'asmond_app/asmond_cli.py',
    'asmond_app/asmond_cpu.py',
    'asmond_app/asmond_formatting.py',
    'asmond_app/asmond_input.py',
    'asmond_app/asmond_layout.py',
    'asmond_app/asmond_metrics_memory.py',
    'asmond_app/asmond_models.py',
    'asmond_app/asmond_ports.py',
    'asmond_app/asmond_powermetrics.py',
    'asmond_app/asmond_process.py',
    'asmond_app/asmond_record.py',
    'asmond_app/asmond_rendering.py',
    'asmond_app/asmond_settings.py',
    'asmond_app/asmond_smc.py',
    'asmond_app/asmond_system.py',
)
DOCUMENT_FILES = ("install.sh", "LICENSE", "README.md", "SECURITY.md", "man/asmond.1", "docs/direct-install.md", "docs/recording.md")
PACKAGE_FILES = RUNTIME_FILES + DOCUMENT_FILES
LEGACY_PACKAGE_FILES = LEGACY_RUNTIME_FILES + DOCUMENT_FILES
PACKAGE_LAYOUTS = (frozenset(PACKAGE_FILES), frozenset(LEGACY_PACKAGE_FILES))
VERSION_PATTERN = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-dev(?:\.([0-9]{14})\.g([a-f0-9]{12})|\.([1-9][0-9]*))?)?"
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024


class InstallError(Exception):
    pass


def version_tuple(value, *, development=False):
    if not isinstance(value, str) or len(value) > 96:
        raise InstallError("Invalid version.")
    match = re.fullmatch(VERSION_PATTERN, value)
    if not match or (match[4] and not development):
        raise InstallError("Only stable release versions are accepted by the stable channel.")
    if match[5]:
        try:
            datetime.strptime(match[5], "%Y%m%d%H%M%S")
        except ValueError as exc:
            raise InstallError("Invalid nightly build timestamp.") from exc
    return tuple(int(match[i]) for i in (1, 2, 3)) + (0 if match[4] else 1, int(match[5] or match[7] or 0))


def version_channel(version):
    version_tuple(version, development=True)
    return "nightly" if re.fullmatch(VERSION_PATTERN, version)[5] else "stable"


def require_channel_version(version, channel, *, local=False):
    if channel not in ("stable", "nightly"):
        raise InstallError("Choose the stable or nightly channel.")
    version_tuple(version, development=local or channel == "nightly")
    if version_channel(version) != channel:
        raise InstallError("Release version does not belong to the selected channel.")


def command_name(channel):
    return "asmond-nightly" if channel == "nightly" else "asmond"


def clean_path(value):
    path = Path(value).expanduser().absolute()
    if any(ord(char) < 32 or ord(char) == 127 for char in str(path)):
        raise InstallError("Paths must not contain control characters.")
    return path


# Darwin sys/acl.h: extended ACL type, entry iteration and rights that can
# change a file, directory entry or security metadata.
ACL_TYPE_EXTENDED = 0x100
ACL_FIRST_ENTRY, ACL_NEXT_ENTRY = 0, -1
ACL_EXTENDED_ALLOW, ACL_EXTENDED_DENY = 1, 2
ACL_MUTATING_RIGHTS = (
    (1 << 2) | (1 << 5)  # write/append data, add file/subdirectory
    | (1 << 4) | (1 << 6)  # delete, delete child
    | (1 << 8) | (1 << 10)  # write attributes and extended attributes
    | (1 << 12) | (1 << 13)  # write security, change owner
)


@cache
def darwin_acl_api():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    pointer = ctypes.c_void_p
    for name, result, arguments in (
        ("acl_get_link_np", pointer, (ctypes.c_char_p, ctypes.c_int)),
        ("acl_get_entry", ctypes.c_int, (pointer, ctypes.c_int, ctypes.POINTER(pointer))),
        ("acl_get_tag_type", ctypes.c_int, (pointer, ctypes.POINTER(ctypes.c_int))),
        ("acl_get_permset_mask_np", ctypes.c_int, (pointer, ctypes.POINTER(ctypes.c_uint64))),
        ("acl_get_qualifier", pointer, (pointer,)),
        ("acl_free", ctypes.c_int, (pointer,)),
        ("mbr_uid_to_uuid", ctypes.c_int, (ctypes.c_uint32, pointer)),
    ):
        function = getattr(lib, name)
        function.restype = result
        function.argtypes = arguments
    return lib


@cache
def trusted_acl_principals(uid):
    lib = darwin_acl_api()
    trusted = set()
    for owner in (0, uid):
        identity = (ctypes.c_ubyte * 16)()
        if lib.mbr_uid_to_uuid(owner, identity) != 0:
            raise InstallError("Could not verify macOS ACL user identities.")
        trusted.add(bytes(identity))
    return trusted


def require_safe_acl(path):
    lib = darwin_acl_api()
    acl = lib.acl_get_link_np(os.fsencode(path), ACL_TYPE_EXTENDED)
    error = f"Could not verify macOS ACL: {path}"
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:
            return  # Darwin also uses ENOENT when an existing item has no ACL.
        raise InstallError(error)
    entry, tag, rights = ctypes.c_void_p(), ctypes.c_int(), ctypes.c_uint64()
    index = ACL_FIRST_ENTRY
    try:
        while lib.acl_get_entry(acl, index, ctypes.byref(entry)) == 0:
            index = ACL_NEXT_ENTRY
            if lib.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                raise InstallError(error)
            if tag.value == ACL_EXTENDED_DENY:
                continue
            if tag.value != ACL_EXTENDED_ALLOW:
                raise InstallError(error)
            if lib.acl_get_permset_mask_np(entry, ctypes.byref(rights)) != 0:
                raise InstallError(error)
            if not rights.value & ACL_MUTATING_RIGHTS:
                continue
            identity = lib.acl_get_qualifier(entry)
            if not identity:
                raise InstallError(error)
            try:
                if ctypes.string_at(identity, 16) not in trusted_acl_principals(os.getuid()):
                    raise InstallError(f"Unsafe macOS ACL allows another principal to modify: {path}")
            finally:
                lib.acl_free(identity)
        if ctypes.get_errno() != errno.EINVAL:  # End of a Darwin ACL.
            raise InstallError(error)
    finally:
        lib.acl_free(acl)


def owned_regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise InstallError(f"Not a private, owned regular file: {path}")
    require_safe_acl(path)


def read_json(path):
    owned_regular(path)
    if path.stat().st_size > 16384:
        raise InstallError("Installation metadata is too large.")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise InstallError("Invalid installation metadata.")
    return value


def atomic_file(path, content, mode=0o600, *, exclusive=False):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise InstallError(f"Refusing non-regular destination: {path}")
    fd, temporary = tempfile.mkstemp(prefix=".asmond-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
        if exclusive:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def curl_download(url, destination, limit):
    if not url.startswith("https://"):
        raise InstallError("Downloads must use HTTPS.")
    result = subprocess.run([
        "/usr/bin/curl", "--disable", "--fail", "--location", "--silent", "--show-error",
        "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "15",
        "--max-time", "120", "--max-filesize", str(limit), "--output", str(destination), url,
    ], check=False, timeout=130)
    if result.returncode or not destination.is_file() or destination.stat().st_size > limit:
        raise InstallError("Download failed or exceeded its size limit; the active version was not changed.")


def latest_nightly(temporary):
    selected = None
    selected_key = None
    ambiguous = False
    # Bound API traffic and memory; explicit --version remains available for
    # installations whose release history exceeds this search budget.
    for page in range(1, 11):
        metadata = temporary / "releases.json"
        curl_download(f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=100&page={page}", metadata, 2 * 1024 * 1024)
        releases = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(releases, list) or len(releases) > 100:
            raise InstallError("Invalid nightly release list.")
        for release in releases:
            if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not True:
                continue
            tag = release.get("tag_name")
            if not isinstance(tag, str) or not tag.startswith("v"):
                continue
            try:
                require_channel_version(tag[1:], "nightly")
            except InstallError:
                continue
            key = version_tuple(tag[1:], development=True)
            if selected_key is None or key > selected_key:
                selected, selected_key, ambiguous = release, key, False
            elif key == selected_key and tag != selected["tag_name"]:
                ambiguous = True
        if len(releases) < 100:
            if selected is None:
                raise InstallError("No published nightly build is available; the active installation was not changed.")
            if ambiguous:
                raise InstallError("Ambiguous nightly build identity; select an explicit --version.")
            return selected
    raise InstallError("Nightly release search limit reached; select an explicit --version.")


def release_download(version, temporary, *, channel="stable"):
    if channel not in ("stable", "nightly"):
        raise InstallError("Choose the stable or nightly channel.")
    if version:
        require_channel_version(version, channel)
    if channel == "nightly" and not version:
        release = latest_nightly(temporary)
    else:
        endpoint = f"https://api.github.com/repos/{REPOSITORY}/releases/" + (f"tags/v{version}" if version else "latest")
        metadata = temporary / "release.json"
        curl_download(endpoint, metadata, 2 * 1024 * 1024)
        release = json.loads(metadata.read_text(encoding="utf-8"))
    if (not isinstance(release, dict) or release.get("draft") is not False
            or release.get("prerelease") is not (channel == "nightly")):
        raise InstallError(f"GitHub did not return a published {channel} release.")
    tag = release.get("tag_name", "")
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise InstallError("Invalid release tag.")
    actual_version = tag[1:]
    require_channel_version(actual_version, channel)
    if version and version != actual_version:
        raise InstallError("Release tag mismatch.")
    name = f"asmond-{actual_version}.tar.gz"
    base = f"https://github.com/{REPOSITORY}/releases/download/{tag}/"
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise InstallError("Release assets are missing.")
    for asset_name in (name, name + ".sha256"):
        matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == asset_name]
        if len(matches) != 1 or matches[0].get("browser_download_url") != base + asset_name:
            raise InstallError("This release has no verified direct-install assets. It may predate the direct installer; nothing was installed.")
    checksum = temporary / "archive.sha256"
    curl_download(base + name + ".sha256", checksum, 1024)
    text = checksum.read_text(encoding="ascii").strip()
    match = re.fullmatch(r"([a-fA-F0-9]{64})  " + re.escape(name), text)
    if not match:
        raise InstallError("Malformed release checksum.")
    archive = temporary / name
    curl_download(base + name, archive, MAX_ARCHIVE_BYTES)
    return actual_version, archive, match[1].lower()


def extract_package(archive, checksum, version, destination):
    if not re.fullmatch(r"[a-fA-F0-9]{64}", checksum or ""):
        raise InstallError("A SHA-256 digest is required.")
    with archive.open("rb") as handle:
        packed = handle.read(MAX_ARCHIVE_BYTES + 1)
    if len(packed) > MAX_ARCHIVE_BYTES:
        raise InstallError("Archive exceeds its size limit.")
    if hashlib.sha256(packed).hexdigest() != checksum.lower():
        raise InstallError("Asmond archive checksum mismatch.")
    expected_root = f"asmond-{version}"
    contents = {}
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(packed), mode="rb") as compressed:
            unpacked = compressed.read(MAX_ARCHIVE_BYTES + 1)
    except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
        raise InstallError("Invalid or incomplete gzip archive.") from exc
    if len(unpacked) > MAX_ARCHIVE_BYTES:
        raise InstallError("Unpacked archive exceeds its size limit.")
    with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:") as handle:
        for member in handle:
            total += member.size
            parts = PurePosixPath(member.name).parts
            if (total > MAX_ARCHIVE_BYTES or not member.isfile() or len(contents) >= max(map(len, PACKAGE_LAYOUTS))
                    or not parts or parts[0] != expected_root
                    or member.name != str(PurePosixPath(member.name)) or ".." in parts):
                raise InstallError("Unexpected archive structure, link or size.")
            relative = "/".join(parts[1:])
            if relative not in set().union(*PACKAGE_LAYOUTS) or relative in contents:
                raise InstallError("Unexpected or duplicate archive member.")
            stream = handle.extractfile(member)
            if stream is None:
                raise InstallError("Unreadable archive member.")
            contents[relative] = stream.read()
    if frozenset(contents) not in PACKAGE_LAYOUTS:
        raise InstallError("The archive is incomplete.")
    # No extractall: neither links, traversal nor archive permissions are trusted.
    for name, data in contents.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if name in ("asmond.py", "install.sh") else 0o644)
    return PACKAGE_FILES if frozenset(contents) == frozenset(PACKAGE_FILES) else LEGACY_PACKAGE_FILES


def smoke_test(python, release, version):
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    with tempfile.TemporaryDirectory(prefix="asmond-smoke-") as config:
        env["ASMOND_SETTINGS_DIR"] = config
        for arguments in (("--version",), ("report", "--mock", "--json")):
            result = subprocess.run([str(python), "-B", "-E", "-s", str(release / "asmond.py"), *arguments],
                                    cwd=release, env=env, capture_output=True, text=True, timeout=20, check=False)
            if result.returncode:
                raise InstallError("Candidate failed its unprivileged smoke test; the active version was not changed.")
            if arguments == ("--version",):
                if result.stdout.strip() != f"Asmond {version}":
                    raise InstallError("Runtime and archive versions do not match.")
            else:
                report = json.loads(result.stdout)
                if not isinstance(report, dict) or report.get("version") != version:
                    raise InstallError("Candidate report version mismatch.")
    manual = (release / "man/asmond.1").read_text(encoding="utf-8").splitlines()
    if not manual or f'"Asmond {version}"' not in manual[0]:
        raise InstallError("Manual and runtime versions do not match.")


def launcher_bytes(prefix, python, *, channel="stable"):
    settings = ('export ASMOND_SETTINGS_DIR="${ASMOND_SETTINGS_DIR:-$HOME/Library/Application Support/Asmond Nightly}"\n'
                if channel == "nightly" else "")
    return ("#!/bin/sh\n# Managed by Asmond direct installer; not Homebrew.\n"
            + settings + f"release=$(CDPATH= cd -P {shlex.quote(str(prefix / 'current'))} && pwd) || exit 1\n"
            f"exec {shlex.quote(str(python))} -B -E -s \"$release/asmond.py\" \"$@\"\n").encode()


def require_safe_directory_path(path):
    trusted = (0, os.getuid())
    for directory in (*reversed(path.parents), path):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            break  # Remaining components will be created under this checked parent.
        sticky_ancestor = directory != path and bool(info.st_mode & stat.S_ISVTX)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in trusted
                or (info.st_mode & 0o022 and not sticky_ancestor)):
            raise InstallError(f"Unsafe installation or command directory: {directory}")
        require_safe_acl(directory)


@contextlib.contextmanager
def defer_install_signals():
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def owned_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise InstallError("The installation directory must be owned, non-symlink and not group/world writable.")
    require_safe_acl(path)


def read_installation(prefix):
    owned_directory(prefix)
    config = read_json(prefix / ".asmond-install.json")
    if config.get("manager") != MANAGER or config.get("prefix") != str(prefix):
        raise InstallError("Not an Asmond direct installation; Homebrew and source checkouts must use their own updater.")
    for field in ("bin_dir", "python"):
        if not isinstance(config.get(field), str) or str(clean_path(config[field])) != config[field]:
            raise InstallError("Invalid installation paths.")
    channel = config.get("channel", "stable")
    if channel not in ("stable", "nightly"):
        raise InstallError("Invalid installation channel.")
    releases = prefix / "releases"
    owned_directory(releases)
    active = prefix / "current"
    version = None
    if os.path.lexists(active):
        if not active.is_symlink():
            raise InstallError("The active version must be a managed symlink.")
        require_safe_acl(active)
        target = os.readlink(active)
        if not target.startswith("releases/"):
            raise InstallError("The active version points outside the installation.")
        version = target.removeprefix("releases/")
        require_channel_version(version, channel, local=True)
        folder = releases / version
        owned_directory(folder)
        metadata = read_json(folder / ".asmond-release.json")
        if (metadata.get("version") != version or metadata.get("manager") != MANAGER
                or metadata.get("channel", "stable") != channel):
            raise InstallError("Invalid release ownership metadata.")
    return config, version


def verify_retained(folder, candidate, version, checksum):
    owned_directory(folder)
    metadata = read_json(folder / ".asmond-release.json")
    if not isinstance(checksum, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", checksum) or metadata.get("manager") != MANAGER or metadata.get("version") != version or metadata.get("sha256") != checksum.lower() or metadata.get("channel", "stable") != version_channel(version):
        raise InstallError("An existing version directory has different ownership/content and will not be overwritten.")
    hashes = metadata.get("files")
    if not isinstance(hashes, dict) or frozenset(hashes) not in PACKAGE_LAYOUTS or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in hashes.values()):
        raise InstallError("The retained release has no complete integrity record.")
    allowed = set(hashes) | {".asmond-release.json"}
    for path in folder.rglob("*"):
        if path.is_dir() and not path.is_symlink():
            owned_directory(path)
        else:
            owned_regular(path)
            if path.relative_to(folder).as_posix() not in allowed:
                raise InstallError("Unexpected file in the retained version; nothing was overwritten.")
    for name in hashes:
        owned_regular(folder / name)
        content = (folder / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != hashes[name] or (candidate is not None and content != (candidate / name).read_bytes()):
            raise InstallError("A retained release was modified; it will not be reactivated or overwritten.")


def activate(prefix, version):
    temporary = prefix / (".current-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(f"releases/{version}")
        os.replace(temporary, prefix / "current")
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def ask(text, default=""):
    try:
        # A terminal is nonseekable; Python's buffered r+ stream requires seek.
        with open("/dev/tty", "r", encoding="utf-8") as reader, open("/dev/tty", "w", encoding="utf-8") as writer:
            writer.write(text)
            writer.flush()
            return reader.readline().strip() or default
    except OSError as exc:
        raise InstallError("No interactive terminal. Supply --yes and explicit options for unattended installs.") from exc


def confirm(text):
    return ask(text + " [y/N] ").casefold() in ("y", "yes")


def add_path(bin_dir):
    shell = Path(os.environ.get("SHELL", "")).name
    name = {"zsh": ".zprofile", "bash": ".bash_profile"}.get(shell)
    line = f"export PATH={shlex.quote(str(bin_dir))}:\"$PATH\""
    if name is None:
        print("Add this to your shell profile yourself:\n" + line)
        return
    profile = Path.home() / name
    if profile.exists() or profile.is_symlink():
        owned_regular(profile)
        text = profile.read_text(encoding="utf-8")
        mode = stat.S_IMODE(profile.stat().st_mode)
    else:
        text, mode = "", 0o600
    if line not in text.splitlines():
        atomic_file(profile, (text.rstrip("\n") + "\n\n# Asmond direct installer\n" + line + "\n").encode(), mode)
    print("PATH configured. Open a new login terminal to use the short asmond command.")


def configure_path(bin_dir, args):
    on_path = str(bin_dir) in [str(clean_path(entry).resolve()) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    if on_path:
        return
    if args.add_path or (not args.yes and confirm("Add the command directory to your login-shell PATH?")):
        try:
            add_path(bin_dir)
        except (OSError, InstallError, UnicodeError) as exc:
            print(f"Asmond is installed, but the shell profile was not changed: {exc}\nUse its full command path or configure PATH yourself.")
    else:
        print("The command directory is not on PATH. Add it yourself, or rerun with --add-path; existing shell files were not changed.")


@contextlib.contextmanager
def install_lock(prefix):
    lock = prefix / ".install.lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise InstallError("Another installer may be running. An interrupted hard kill can leave .install.lock; inspect it before removing it.") from exc
    try:
        yield
    finally:
        lock.rmdir()


def undo_new_path(rollback, path, remove):
    identity = path.lstat()

    def undo():
        try:
            if os.path.samestat(identity, path.lstat()):
                remove(path)
        except FileNotFoundError:
            pass

    rollback.callback(undo)


def create_bin_directory(path, rollback):
    if path.is_dir():
        return
    create_bin_directory(path.parent, rollback)
    require_safe_directory_path(path)
    path.mkdir()
    undo_new_path(rollback, path, Path.rmdir)


def install(args):
    if platform.system() != "Darwin" or platform.machine() not in ("arm64", "x86_64"):
        raise InstallError("This system is not supported. Asmond requires a native Intel or Apple Silicon Mac.")
    if os.geteuid() == 0:
        raise InstallError("Run as your normal user, not with sudo.")
    if args.update and args.rollback:
        raise InstallError("Choose update or rollback, not both.")
    if args.archive and (not args.sha256 or not args.version):
        raise InstallError("Local archives require --sha256 and --version.")
    if args.sha256 and not args.archive:
        raise InstallError("--sha256 requires --archive.")
    if args.rollback and (args.archive or args.version):
        raise InstallError("Rollback uses the previous installed version, not a download.")
    requested_channel = args.channel
    default_prefix = "~/.local/share/" + command_name(requested_channel or "stable")
    if not args.prefix and not args.yes:
        args.prefix = ask(f"Install directory [{default_prefix}]: ", default_prefix)
    prefix = clean_path(args.prefix or default_prefix)
    if prefix.is_symlink():
        raise InstallError("The installation directory must not be a symlink.")
    prefix = prefix.parent.resolve() / prefix.name
    if prefix in (Path.home().resolve(), Path("/")) or "Cellar" in prefix.parts or prefix.name in ("bin", "lib", "share", "releases"):
        raise InstallError("Choose a dedicated Asmond directory, never a Homebrew Cellar, home or shared directory.")
    require_safe_directory_path(prefix)
    existing = (prefix / ".asmond-install.json").exists()
    if existing:
        config, current = read_installation(prefix)
        channel = config.get("channel", "stable")
        if requested_channel is not None and requested_channel != channel:
            raise InstallError("This installation belongs to another channel. Stable and Nightly use separate prefixes and commands.")
        python = clean_path(config["python"])
        bin_dir = clean_path(config["bin_dir"])
        if args.bin_dir and clean_path(args.bin_dir).resolve() != bin_dir:
            raise InstallError("An update cannot change the managed bin directory.")
        if args.python and clean_path(args.python).resolve() != python.resolve():
            raise InstallError("An update cannot silently change its Python interpreter.")
    else:
        if args.update or args.rollback:
            raise InstallError("This is not a direct installation. Use brew upgrade asmond for Homebrew, or update your source checkout.")
        if prefix.exists() and (not prefix.is_dir() or any(prefix.iterdir())):
            raise InstallError("Refusing a nonempty, unmanaged installation directory.")
        # Keep a stable selected symlink (for example Homebrew opt/bin), rather
        # than pinning its current Cellar target which brew cleanup may remove.
        python = clean_path(args.python or sys.executable)
        bin_dir = clean_path(args.bin_dir or "~/.local/bin").resolve()
        channel = requested_channel or "stable"
        if channel not in ("stable", "nightly"):
            raise InstallError("Choose the stable or nightly channel.")
        config = {"manager": MANAGER, "prefix": str(prefix), "python": str(python), "bin_dir": str(bin_dir), "channel": channel}
        current = None
    if "Cellar" in bin_dir.parts or any(bin_dir == folder or folder in bin_dir.parents for folder in (prefix / "releases", prefix / "current")):
        raise InstallError("The command directory must be outside Homebrew Cellar and managed release directories.")
    require_safe_directory_path(bin_dir)
    name = command_name(channel)
    command = bin_dir / name
    expected_launcher = launcher_bytes(prefix, python, channel=channel)
    if os.path.lexists(command):
        owned_regular(command)
        if not existing or command.read_bytes() != expected_launcher:
            raise InstallError("An existing asmond command is not owned by this installer; nothing will be overwritten.")
    found = shutil.which(name)
    if not existing and found and Path(found).absolute() != command and not args.allow_shadow:
        raise InstallError("Another asmond is already on PATH. Remove/migrate it yourself, or explicitly choose --allow-shadow for a separate install. Homebrew files are never changed.")
    print(f"Asmond direct installation\n  Channel: {channel}\n  Files: {prefix}\n  Command: {command}\n  Python: {python}")
    if not args.yes and not confirm("Proceed with " + ("rollback?" if args.rollback else "installation/update?")):
        raise InstallError("Cancelled; the active version was not changed.")
    with tempfile.TemporaryDirectory(prefix="asmond-download-") as temporary_name:
        temporary = Path(temporary_name)
        if args.rollback:
            metadata = read_json(prefix / "releases" / current / ".asmond-release.json") if current else {}
            version = metadata.get("previous")
            if version is None:
                raise InstallError("No previous installed version is available for rollback.")
            require_channel_version(version, channel, local=True)
            folder = prefix / "releases" / version
            owned_directory(folder)
            previous_meta = read_json(folder / ".asmond-release.json")
            if (previous_meta.get("manager") != MANAGER or previous_meta.get("version") != version
                    or previous_meta.get("channel", "stable") != channel):
                raise InstallError("The previous release is not managed by this installer.")
            with install_lock(prefix):
                require_safe_directory_path(prefix)
                require_safe_directory_path(bin_dir)
                _config, latest = read_installation(prefix)
                if latest != current or read_json(prefix / "releases" / current / ".asmond-release.json") != metadata:
                    raise InstallError("The active installation changed; retry.")
                verify_retained(folder, None, version, previous_meta.get("sha256", ""))
                smoke_test(python, folder, version)
                activate(prefix, version)
            print(f"Restored Asmond {version}; user settings were preserved.")
            return
        if args.archive:
            version = args.version
            require_channel_version(version, channel, local=True)
            archive, checksum = clean_path(args.archive), args.sha256
        else:
            version, archive, checksum = (release_download(args.version, temporary, channel=channel) if channel == "nightly"
                                          else release_download(args.version, temporary))
        if current and version_tuple(version, development=True) <= version_tuple(current, development=True):
            print(f"Asmond {current} is already current/newer; no downgrade or overwrite performed.")
            configure_path(bin_dir, args)
            return
        staged = temporary / "candidate"
        staged.mkdir()
        package_files = extract_package(archive, checksum, version, staged)
        smoke_test(python, staged, version)
        prefix.mkdir(parents=True, exist_ok=True, mode=0o700)
        require_safe_directory_path(prefix)
        if not existing:
            info = prefix.lstat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise InstallError("Choose an owned directory without group/world write access.")
        # First-install mutations and their undo registration form one transaction.
        signals = contextlib.nullcontext() if existing else defer_install_signals()
        with signals, install_lock(prefix), contextlib.ExitStack() as rollback:
            require_safe_directory_path(prefix)
            require_safe_directory_path(bin_dir)
            if existing:
                _config, latest = read_installation(prefix)
                if latest != current:
                    raise InstallError("The active installation changed; retry.")
            elif (prefix / ".asmond-install.json").exists():
                raise InstallError("Another installer initialized this directory; retry.")
            elif any(path.name != ".install.lock" for path in prefix.iterdir()):
                raise InstallError("The unmanaged destination changed; nothing there was overwritten.")
            if existing:
                bin_dir.mkdir(parents=True, exist_ok=True)
            else:
                create_bin_directory(bin_dir, rollback)
            require_safe_directory_path(bin_dir)
            if not existing and os.path.lexists(command):
                raise InstallError("The command destination changed; it was not overwritten.")
            releases = prefix / "releases"
            releases.mkdir(exist_ok=existing, mode=0o700)
            if not existing:
                undo_new_path(rollback, releases, Path.rmdir)
            owned_directory(releases)
            destination = releases / version
            retained = os.path.lexists(destination)
            if retained:
                # An update after rollback can reactivate an exact verified copy,
                # but must never overwrite different or modified retained files.
                verify_retained(destination, staged, version, checksum)
                smoke_test(python, destination, version)
            else:
                # Stage on the same filesystem so the complete release appears atomically.
                with tempfile.TemporaryDirectory(prefix=".candidate-", dir=releases) as stage_name:
                    stage = Path(stage_name)
                    shutil.copytree(staged, stage / "release")
                    release_meta = {"manager": MANAGER, "version": version, "previous": current, "sha256": checksum.lower(), "channel": channel,
                                    "files": {name: hashlib.sha256((staged / name).read_bytes()).hexdigest() for name in package_files}}
                    atomic_file(stage / "release/.asmond-release.json", (json.dumps(release_meta) + "\n").encode())
                    os.replace(stage / "release", destination)
                    if not existing:
                        undo_new_path(rollback, destination, shutil.rmtree)
            if existing and os.path.lexists(command):
                owned_regular(command)
                if command.read_bytes() != expected_launcher:
                    raise InstallError("The command destination changed; it was not overwritten.")
            atomic_file(command, expected_launcher, 0o755, exclusive=not existing)
            if not existing:
                undo_new_path(rollback, command, Path.unlink)
                metadata = prefix / ".asmond-install.json"
                atomic_file(metadata, (json.dumps(config) + "\n").encode(), exclusive=True)
                undo_new_path(rollback, metadata, Path.unlink)
            # The predecessor belongs to the last activation, not the first
            # installation. Keep the retained payload and file hashes intact.
            with defer_install_signals():
                if retained:
                    release_path = destination / ".asmond-release.json"
                    release_meta = read_json(release_path)
                    if release_meta.get("previous") != current:
                        original = release_path.read_bytes()
                        release_meta["previous"] = current
                        atomic_file(release_path, (json.dumps(release_meta) + "\n").encode())
                        rollback.callback(atomic_file, release_path, original)
                activate(prefix, version)
                rollback.pop_all()
        print(f"Installed Asmond {version}. Settings were preserved.\nRun now: {shlex.quote(str(command))}\nUpdate: {name} --update")
        configure_path(bin_dir, args)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Dependency-free direct Asmond installer; macOS only.")
    for name in ("prefix", "bin-dir", "python", "version", "archive", "sha256"):
        parser.add_argument("--" + name)
    for name in ("yes", "add-path", "allow-shadow", "update", "rollback"):
        parser.add_argument("--" + name, action="store_true")
    parser.add_argument("--channel", choices=("stable", "nightly"), help="stable by default; existing installations retain their channel")
    args = parser.parse_args(argv)
    try:
        install(args)
        return 0
    except (InstallError, OSError, ValueError, RecursionError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"Asmond installer: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(143))
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
ASMOND_INSTALLER_PY
