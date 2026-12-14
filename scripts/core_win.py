"""Windows (MSIX) implementation of raycast-zh: in-place zh-CN localization for Raycast for Windows.

Differences from the macOS implementation in ``core.py``:

* The app ships as an MSIX package installed under ``C:\\Program Files\\WindowsApps``.
  Files there are owned by ``TrustedInstaller`` and only readable by users, so an
  in-place patch requires elevation plus a targeted ``takeown``/``icacls`` grant.
* There is no code signature to restore: Windows only validates ``AppxBlockMap.xml``
  during install/update, never at launch, so rewriting loose ``.js``/``.mjs`` files
  does not invalidate the executable's Authenticode signature.
* Backups are file-level (only the files we rewrite) because the package is ~540 MB
  while the patched payload is a fraction of that.
"""

from __future__ import annotations

import ctypes
import dataclasses
import enum
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree


RESOURCE_SUBPATH = "Raycast"
PATCH_MARKER_REL = Path("Raycast") / ".raycast-zh-patch.json"
BACKUP_META_NAME = "backup-meta.json"
BACKUP_FILES_DIR = "files"
PACKAGE_NAME = "Raycast.Raycast"
PACKAGE_DIR_GLOB = "Raycast.Raycast_*"
DEFAULT_WINDOWSAPPS = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
ENV_BACKUP_DIR = "RAYCAST_ZH_BACKUP_DIR"
PACKAGE_REPOSITORY_KEY = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
    r"\AppModel\Repository\Packages"
)
REQUIRED_URL_SCHEMES: tuple[str, ...] = ("raycast", "com.raycast")

PACKAGE_DIR_RE = re.compile(r"^Raycast\.Raycast_(?P<version>[0-9.]+)_(?P<arch>[a-zA-Z0-9]+)__(?P<hash>[a-z0-9]+)$")


class RaycastPatchError(RuntimeError):
    """Raised when a preflight, patch, backup, or restore invariant fails."""


class AppPatchState(str, enum.Enum):
    ORIGINAL = "original"
    PATCHED = "patched"


@dataclasses.dataclass(frozen=True)
class AppStatus:
    app_path: str
    package_family: str
    version: str
    architecture: str
    supported_versions: list[str]
    version_supported: bool
    is_running: bool
    running_processes: list[str]
    patch_state: str
    patch_metadata: dict[str, Any] | None
    patch_marker: str
    backup_dir: str
    backup_exists: bool
    backup_complete: bool
    backup_file_count: int
    url_schemes: list[str]
    required_url_schemes: list[str]
    missing_url_schemes: list[str]
    url_schemes_complete: bool
    writable: bool
    elevated: bool
    frontend_files: int
    executable: str


@dataclasses.dataclass(frozen=True)
class PatchOptions:
    app_path: Path | None
    locale_dir: Path
    backup_root: Path
    dry_run: bool = False
    force: bool = False
    allow_unsupported_version: bool = False
    take_ownership: bool = False


@dataclasses.dataclass(frozen=True)
class PatchResult:
    mode: str
    target_app: str
    version: str
    already_patched: bool
    dry_run: bool
    backup_dir: str | None
    files_modified: int
    localized_occurrences: int
    ast_verified: int
    syntax_checked: int
    total_modified_bytes: int
    url_schemes: list[str]
    patch_marker: str
    ast_summary: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class RestoreResult:
    target_app: str
    version: str
    dry_run: bool
    backup_dir: str
    files_restored: int
    archived_backup_dir: str | None


@dataclasses.dataclass(frozen=True)
class PackageInfo:
    install_dir: Path
    version: str
    architecture: str
    package_family: str
    executable: str
    protocols: list[str]
    manifest_version: str


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_locale_dir() -> Path:
    return repo_root() / "locales" / "zh-CN"


def default_backup_root() -> Path:
    env_dir = os.environ.get(ENV_BACKUP_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "raycast-zh" / "backups"


def load_manifest(locale_dir: Path) -> dict[str, Any]:
    manifest_path = locale_dir / "manifest.json"
    if not manifest_path.is_file():
        raise RaycastPatchError(f"Locale manifest not found: {manifest_path}")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def absolute(path: Path) -> Path:
    """Resolve a user-supplied path to an absolute one (keeps backup metadata portable)."""
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:
        return False


def current_user() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    return f"{domain}\\{user}" if domain else user


def parse_package_dir_name(name: str) -> tuple[str, str, str] | None:
    match = PACKAGE_DIR_RE.match(name)
    if not match:
        return None
    return match.group("version"), match.group("arch"), match.group("hash")


def _version_key(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in version.split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def find_install_dir(windowsapps: Path | None = None) -> Path:
    """Locate the newest installed Raycast MSIX package directory.

    ``C:\\Program Files\\WindowsApps`` itself cannot be enumerated by a standard
    user, so the package repository registry key is consulted first; directory
    enumeration is only a fallback (it works in an elevated shell).
    """
    candidates: list[tuple[tuple[int, ...], Path]] = []

    for path in _package_dirs_from_registry():
        parsed = parse_package_dir_name(path.name)
        if parsed is not None:
            candidates.append((_version_key(parsed[0]), path))

    if not candidates:
        root = windowsapps or DEFAULT_WINDOWSAPPS
        try:
            entries = list(root.iterdir()) if root.is_dir() else []
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir():
                continue
            parsed = parse_package_dir_name(entry.name)
            if parsed is None:
                continue
            candidates.append((_version_key(parsed[0]), entry))

    if not candidates:
        raise RaycastPatchError(
            "Raycast for Windows is not installed (no Raycast.Raycast_* package found). "
            "Install it from the Microsoft Store or via `winget install --id 9PFXXSHC64H3 --source msstore`."
        )
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _package_dirs_from_registry() -> list[Path]:
    try:
        import winreg
    except ImportError:
        return []

    found: list[Path] = []
    try:
        root_key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, PACKAGE_REPOSITORY_KEY)
    except OSError:
        return []
    with root_key:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(root_key, index)
            except OSError:
                break
            index += 1
            if not name.startswith(f"{PACKAGE_NAME}_"):
                continue
            try:
                sub_key = winreg.OpenKey(root_key, name)
            except OSError:
                continue
            with sub_key:
                for value_name in ("PackageRootFolder", "PackageRoot"):
                    try:
                        raw, _ = winreg.QueryValueEx(sub_key, value_name)
                    except OSError:
                        continue
                    if isinstance(raw, str) and raw:
                        candidate = Path(raw)
                        if (candidate / "AppxManifest.xml").is_file():
                            found.append(candidate)
                        break
    return found


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def read_package_info(install_dir: Path) -> PackageInfo:
    install_dir = install_dir.resolve()
    manifest_path = install_dir / "AppxManifest.xml"
    if not manifest_path.is_file():
        raise RaycastPatchError(f"Not a Raycast MSIX package directory (AppxManifest.xml missing): {install_dir}")

    try:
        tree = ElementTree.parse(manifest_path)
    except ElementTree.ParseError as err:
        raise RaycastPatchError(f"Failed to parse AppxManifest.xml: {err}") from err
    root = tree.getroot()

    identity: dict[str, str] = {}
    protocols: list[str] = []
    executables: list[str] = []
    for node in root.iter():
        name = _localname(node.tag)
        if name == "Identity":
            identity = {key: value for key, value in node.attrib.items()}
        elif name == "Protocol":
            scheme = node.attrib.get("Name", "").strip()
            if scheme:
                protocols.append(scheme)
        elif name == "Application":
            exe = node.attrib.get("Executable", "")
            if exe:
                executables.append(exe)

    # The package ships several applications (UIAccess helper, system service, ...).
    # Report the main launcher when present.
    executable = next(
        (exe for exe in executables if exe.lower().replace("/", "\\").endswith("\\raycast.exe")),
        executables[0] if executables else "",
    )

    version = identity.get("Version", "")
    arch = identity.get("ProcessorArchitecture", "")
    pkg_name = identity.get("Name", PACKAGE_NAME)
    publisher_id = install_dir.name.rsplit("__", 1)[-1] if "__" in install_dir.name else ""
    family = f"{pkg_name}_{publisher_id}" if publisher_id else pkg_name

    if not version:
        parsed = parse_package_dir_name(install_dir.name)
        version = parsed[0] if parsed else "unknown"
    if not arch:
        parsed = parse_package_dir_name(install_dir.name)
        arch = parsed[1] if parsed else "unknown"

    return PackageInfo(
        install_dir=install_dir,
        version=version,
        architecture=arch,
        package_family=family,
        executable=executable,
        protocols=protocols,
        manifest_version=version,
    )


def resolve_app_path(app_path: Path | None) -> PackageInfo:
    """Accept either the MSIX package directory, its inner ``Raycast`` dir, or nothing (auto-detect)."""
    if app_path is None:
        return read_package_info(find_install_dir())

    candidate = app_path.expanduser()
    if not candidate.exists():
        raise RaycastPatchError(f"Path does not exist: {candidate}")
    if (candidate / "AppxManifest.xml").is_file():
        return read_package_info(candidate)
    if (candidate.parent / "AppxManifest.xml").is_file():
        return read_package_info(candidate.parent)
    raise RaycastPatchError(
        f"{candidate} is not a Raycast MSIX package directory (no AppxManifest.xml). "
        "Pass the package folder, e.g. C:\\Program Files\\WindowsApps\\Raycast.Raycast_<version>_<arch>__<hash>"
    )


def resource_dir(info: PackageInfo) -> Path:
    res_dir = info.install_dir / RESOURCE_SUBPATH
    if not res_dir.is_dir():
        raise RaycastPatchError(
            f"Raycast resource directory not found: {res_dir}. The package layout may have changed in this version."
        )
    if not (res_dir / "frontend").is_dir():
        raise RaycastPatchError(f"Raycast frontend bundle not found: {res_dir / 'frontend'}")
    return res_dir


def missing_required_url_schemes(schemes: list[str] | tuple[str, ...]) -> list[str]:
    present = {scheme.strip().lower() for scheme in schemes if isinstance(scheme, str) and scheme.strip()}
    return [scheme for scheme in REQUIRED_URL_SCHEMES if scheme not in present]


def assert_required_url_schemes(info: PackageInfo, *, stage: str) -> list[str]:
    schemes = info.protocols
    missing = missing_required_url_schemes(schemes)
    if missing:
        found = ", ".join(schemes) if schemes else "(none)"
        raise RaycastPatchError(
            f"{stage}: AppxManifest.xml is missing required Raycast protocol(s): {', '.join(missing)} "
            f"(found: {found}; required: {', '.join(REQUIRED_URL_SCHEMES)}). "
            "Browser OAuth callbacks for extensions rely on these protocol registrations."
        )
    return schemes


def running_processes() -> list[str]:
    try:
        proc = subprocess.run(
            ["tasklist", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            errors="replace",
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    names: list[str] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        name = line.split('","', 1)[0].strip('"').lower()
        if name.startswith("raycast") and name not in names:
            names.append(name)
    return names


def is_app_running() -> bool:
    """True when the Raycast UI process is alive.

    Helper processes (``Raycast.SystemService.exe``, ``Raycast.UIAccess.exe``) are
    intentionally tolerated: they hold no handles on the JS bundles and are owned
    by a protected token, so a normal user cannot stop them anyway.
    """
    return "raycast.exe" in running_processes()


def is_installed_package(install_dir: Path) -> bool:
    """True when the target is the package currently installed for this user.

    Patching a throwaway copy must not be blocked by the running app, so the
    "quit Raycast first" guard is scoped to the real installation only.
    """
    try:
        installed = find_install_dir()
    except RaycastPatchError:
        return False
    try:
        return installed.resolve() == install_dir.resolve()
    except OSError:
        return False


def is_writable_file(path: Path) -> bool:
    try:
        with path.open("r+b"):
            return True
    except OSError:
        return False


def is_writable_dir(path: Path) -> bool:
    probe = path / f".raycast-zh-write-probe-{os.getpid()}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace")


def work_root() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "raycast-zh" / "work"


def run_as_system(commands: str, *, timeout: float = 300.0, log_path: Path | None = None) -> tuple[int, str]:
    """Run a .cmd script as NT AUTHORITY\\SYSTEM through a one-shot scheduled task.

    MSIX package folders carry a SYSTEM_ACCESS_FILTER_ACE
    (``XA;...;BU;(WIN://SYSAPPID Contains "<pkg>")``). Any process in
    ``BUILTIN\\Users`` -- administrators included -- fails that access check
    unless it carries the package identity, which is why takeown/icacls cannot
    make the folder writable. SYSTEM is not a member of that group, so it is the
    only practical identity that can write there.
    """
    if not is_elevated():
        raise RaycastPatchError(
            "Writing into the Raycast package requires SYSTEM-level access. "
            "Re-run this command from an elevated (Administrator) terminal."
        )

    work = work_root() / f"job-{os.getpid()}-{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    script_path = work / "job.cmd"
    done_path = work / "job.done"
    effective_log = log_path or (work / "job.log")

    body = "@echo off\r\n" + commands.strip("\r\n") + f'\r\necho %ERRORLEVEL%> {_quote(done_path)}\r\n'
    try:
        script_path.write_text(body, encoding="ascii")
    except UnicodeEncodeError as err:
        raise RaycastPatchError(f"Internal error: non-ASCII path in the SYSTEM job script: {err}") from err

    task_name = f"raycast-zh-{os.getpid()}-{int(time.time())}"
    created = _run(
        ["schtasks", "/create", "/tn", task_name, "/tr", str(script_path),
         "/sc", "once", "/st", "00:00", "/ru", "SYSTEM", "/rl", "HIGHEST", "/f"]
    )
    if created.returncode != 0:
        detail = (created.stderr or created.stdout).strip()
        raise RaycastPatchError(
            f"Could not create the SYSTEM task needed to write into the package folder: {detail}"
        )

    try:
        started = _run(["schtasks", "/run", "/tn", task_name])
        if started.returncode != 0:
            detail = (started.stderr or started.stdout).strip()
            raise RaycastPatchError(f"Could not start the SYSTEM task: {detail}")

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if done_path.is_file():
                break
            time.sleep(0.5)
        else:
            raise RaycastPatchError(
                f"The SYSTEM copy task did not finish within {int(timeout)}s. Nothing was changed."
            )
    finally:
        _run(["schtasks", "/delete", "/tn", task_name, "/f"])

    try:
        exit_code = int(done_path.read_text(encoding="ascii", errors="ignore").strip() or "-1")
    except ValueError:
        exit_code = -1
    log_text = effective_log.read_text(encoding="utf-8", errors="replace") if effective_log.is_file() else ""
    shutil.rmtree(work, ignore_errors=True)
    return exit_code, log_text


def _quote(path: Path) -> str:
    return f'"{path}"'


def copy_into_package(staging_res_dir: Path, res_dir: Path, rel_files: list[str]) -> str:
    """Copy patched files back into the package. Returns 'direct' or 'system'."""
    errors: list[str] = []
    for rel in rel_files:
        src = staging_res_dir / Path(*rel.split("/"))
        dst = res_dir / Path(*rel.split("/"))
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        except PermissionError:
            errors.append(rel)
            break
        except OSError as err:
            raise RaycastPatchError(f"Failed to write {dst}: {err}") from err
    if not errors:
        return "direct"

    log("      package folder is locked down (MSIX access filter) - handing the copy to SYSTEM")
    work = work_root()
    work.mkdir(parents=True, exist_ok=True)
    log_path = work / "job-robocopy.log"
    if log_path.is_file():
        log_path.unlink()

    body = (
        f'robocopy {_quote(staging_res_dir)} {_quote(res_dir)} /IS /IT /S /NJH /NJS /NP /R:1 /W:1'
        f' > {_quote(log_path)} 2>&1'
    )
    code, _ = run_as_system(body, log_path=log_path)
    detail = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    if log_path.is_file():
        log_path.unlink()
    if code >= 8 or code < 0:
        raise RaycastPatchError(f"robocopy failed inside the SYSTEM task (exit {code}): {detail.strip()[:400]}")
    return "system"


def probe_system_write(res_dir: Path) -> None:
    """Verify up-front that the SYSTEM hand-off can write into the package folder."""
    probe_name = f".raycast-zh-probe-{os.getpid()}.txt"
    work = work_root()
    work.mkdir(parents=True, exist_ok=True)
    probe_src = work / probe_name
    probe_src.write_text("probe", encoding="ascii")
    target = res_dir / probe_name
    code_path = work / "job-probe.code"
    if code_path.is_file():
        code_path.unlink()
    body = (
        f'copy /y {_quote(probe_src)} {_quote(target)} >nul 2>&1\r\n'
        f'if exist {_quote(target)} (echo 0> {_quote(code_path)}) else (echo 1> {_quote(code_path)})\r\n'
        f'del /f /q {_quote(target)} >nul 2>&1'
    )
    run_as_system(body, timeout=120)
    ok = code_path.is_file() and code_path.read_text(encoding="ascii", errors="ignore").strip() == "0"
    if code_path.is_file():
        code_path.unlink()
    probe_src.unlink(missing_ok=True)
    if not ok:
        raise RaycastPatchError(
            "Even SYSTEM could not write into the Raycast package folder. "
            "Nothing was changed. Your Raycast build may be protected more aggressively than expected; "
            "please open an issue with the output of `raycast-zh check --json`."
        )


def log(message: str = "") -> None:
    print(message, flush=True)


def run_ast_patcher(
    res_dir: Path,
    locale_dir: Path,
    *,
    dry_run: bool,
    label: str | None = None,
) -> dict[str, Any]:
    node_bin = shutil.which("node")
    if not node_bin:
        raise RaycastPatchError("Node.js (`node`) is required on PATH to run the AST localization patcher.")
    patcher = Path(__file__).resolve().parent / "ast_patcher.mjs"
    cmd = [
        node_bin,
        str(patcher),
        "--app",
        str(res_dir.parent),
        "--locale-dir",
        str(locale_dir),
        "--resource-subpath",
        RESOURCE_SUBPATH,
        "--json",
    ]
    if dry_run:
        cmd.append("--dry-run")

    if label:
        log(f"{label} ...")
    started = time.monotonic()
    # stderr is inherited on purpose: the patcher reports progress there, and a
    # silent multi-minute run is indistinguishable from a hang.
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=None, text=True, errors="replace")
    if proc.returncode != 0:
        raise RaycastPatchError(
            f"AST patcher failed (exit {proc.returncode}). See the messages above for the failing bundle."
        )
    if label:
        log(f"{label} done in {time.monotonic() - started:.1f}s")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as err:
        raise RaycastPatchError(f"AST patcher returned unparsable output: {err}") from err


def modified_rel_files(ast_summary: dict[str, Any]) -> list[str]:
    files = ast_summary.get("modifiedFiles") or []
    result: list[str] = []
    for item in files:
        rel = str(item.get("file", "")).replace("\\", "/")
        if rel:
            result.append(rel)
    return sorted(result)


def backup_slot_for(install_dir: Path, version: str, backup_root: Path) -> Path:
    key = hashlib.sha256(str(install_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    return backup_root / version / key


def read_backup_meta(backup_dir: Path) -> dict[str, Any] | None:
    meta_path = backup_dir / BACKUP_META_NAME
    if not meta_path.is_file():
        return None
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def verify_backup(backup_dir: Path, meta: dict[str, Any]) -> tuple[bool, str | None]:
    files_root = backup_dir / BACKUP_FILES_DIR
    for entry in meta.get("files", []):
        rel = entry.get("path", "")
        expected = entry.get("sha256", "")
        target = files_root / Path(*rel.split("/"))
        if not target.is_file():
            return False, f"missing backup file: {rel}"
        actual = sha256_file(target)
        if expected and actual != expected:
            return False, f"sha256 mismatch: {rel}"
    return True, None


def find_valid_backup(install_dir: Path, version: str, backup_root: Path) -> tuple[Path, dict[str, Any]] | None:
    direct = backup_slot_for(install_dir, version, backup_root)
    meta = read_backup_meta(direct)
    if meta:
        ok, _ = verify_backup(direct, meta)
        if ok:
            return direct, meta

    if not backup_root.is_dir():
        return None
    key = hashlib.sha256(str(install_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    candidates: list[tuple[str, Path, dict[str, Any]]] = []
    for version_dir in backup_root.iterdir():
        if not version_dir.is_dir():
            continue
        slot = version_dir / key
        meta = read_backup_meta(slot)
        if not meta:
            continue
        ok, _ = verify_backup(slot, meta)
        if ok:
            candidates.append((str(meta.get("createdAt", "")), slot, meta))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, slot, meta = candidates[0]
    return slot, meta


def ensure_backup(
    install_dir: Path,
    version: str,
    res_dir: Path,
    rel_files: list[str],
    backup_root: Path,
) -> tuple[Path, dict[str, Any]]:
    slot = backup_slot_for(install_dir, version, backup_root)
    existing = read_backup_meta(slot)
    if existing:
        ok, reason = verify_backup(slot, existing)
        if ok and sorted(item.get("path") for item in existing.get("files", [])) == rel_files:
            return slot, existing
        if ok:
            # A different file set was backed up before (e.g. locale dictionary changed).
            # Keep the original pristine copy: it is still the true pre-patch state.
            return slot, existing
        raise RaycastPatchError(
            f"Existing backup at {slot} failed integrity verification ({reason}). Refusing to overwrite it."
        )

    if slot.exists():
        shutil.rmtree(slot)
    files_root = slot / BACKUP_FILES_DIR
    files_root.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    for rel in rel_files:
        src = res_dir / Path(*rel.split("/"))
        if not src.is_file():
            raise RaycastPatchError(f"Cannot back up missing file: {src}")
        dst = files_root / Path(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        entries.append({"path": rel, "sha256": sha256_file(dst), "bytes": dst.stat().st_size})

    meta = {
        "schemaVersion": 2,
        "platform": "win32",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "installDir": str(install_dir.resolve()),
        "version": version,
        "resourceSubpath": RESOURCE_SUBPATH,
        "files": entries,
    }
    tmp_meta = slot / f"{BACKUP_META_NAME}.tmp.{os.getpid()}"
    tmp_meta.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_meta, slot / BACKUP_META_NAME)
    return slot, meta


def restore_files_from_backup(slot: Path, meta: dict[str, Any], res_dir: Path) -> int:
    files_root = slot / BACKUP_FILES_DIR
    restored = 0
    for entry in meta.get("files", []):
        rel = entry.get("path", "")
        src = files_root / Path(*rel.split("/"))
        dst = res_dir / Path(*rel.split("/"))
        if not src.is_file():
            raise RaycastPatchError(f"Backup file missing during restore: {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored += 1
    return restored


def restore_from_backup_into_package(slot: Path, meta: dict[str, Any], res_dir: Path) -> int:
    """Restore backed-up files through a staging folder so the MSIX filter is bypassed."""
    files_root = slot / BACKUP_FILES_DIR
    staging = Path(tempfile.mkdtemp(prefix="raycast-zh-restore-"))
    staging_res = staging / RESOURCE_SUBPATH
    try:
        rels: list[str] = []
        for entry in meta.get("files", []):
            rel = str(entry.get("path", "")).replace("\\", "/")
            if not rel:
                continue
            src = files_root / Path(*rel.split("/"))
            if not src.is_file():
                raise RaycastPatchError(f"Backup file missing during restore: {src}")
            dst = staging_res / Path(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            rels.append(rel)
        copy_into_package(staging_res, res_dir, rels)
        return len(rels)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def remove_in_package(path: Path) -> None:
    """Delete a file inside the package, falling back to a SYSTEM task if the filter blocks us."""
    try:
        path.unlink()
        return
    except FileNotFoundError:
        return
    except PermissionError:
        pass
    run_as_system(f'del /f /q {_quote(path)} >nul 2>&1')


def read_patch_marker(install_dir: Path) -> dict[str, Any] | None:
    marker = install_dir / PATCH_MARKER_REL
    if not marker.is_file():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except Exception:
        return None


def write_patch_marker(install_dir: Path, payload: dict[str, Any]) -> Path:
    marker = install_dir / PATCH_MARKER_REL
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return marker


def check_app(app_path: Path | None, locale_dir: Path, backup_root: Path) -> AppStatus:
    locale_dir = absolute(locale_dir)
    backup_root = absolute(backup_root)
    manifest = load_manifest(locale_dir)
    info = resolve_app_path(app_path)
    res_dir = resource_dir(info)
    supported = list(manifest.get("supportedVersions", []))
    marker = read_patch_marker(info.install_dir)
    patch_state = AppPatchState.PATCHED if marker is not None else AppPatchState.ORIGINAL

    slot = backup_slot_for(info.install_dir, info.version, backup_root)
    lookup = find_valid_backup(info.install_dir, info.version, backup_root)
    backup_dir = lookup[0] if lookup else slot
    backup_files = len(lookup[1].get("files", [])) if lookup else 0

    missing = missing_required_url_schemes(info.protocols)
    frontend_files = len(list((res_dir / "frontend").glob("*.js")))
    processes = running_processes()

    return AppStatus(
        app_path=str(info.install_dir),
        package_family=info.package_family,
        version=info.version,
        architecture=info.architecture,
        supported_versions=supported,
        version_supported=info.version in supported,
        is_running=bool(processes),
        running_processes=processes,
        patch_state=patch_state.value,
        patch_metadata=marker,
        patch_marker=str(info.install_dir / PATCH_MARKER_REL),
        backup_dir=str(backup_dir),
        backup_exists=backup_dir.exists() or lookup is not None,
        backup_complete=lookup is not None,
        backup_file_count=backup_files,
        url_schemes=list(info.protocols),
        required_url_schemes=list(REQUIRED_URL_SCHEMES),
        missing_url_schemes=missing,
        url_schemes_complete=not missing,
        writable=is_writable_dir(res_dir / "frontend"),
        elevated=is_elevated(),
        frontend_files=frontend_files,
        executable=info.executable,
    )


def patch_app(opts: PatchOptions) -> PatchResult:
    opts = dataclasses.replace(
        opts,
        app_path=absolute(opts.app_path) if opts.app_path else None,
        locale_dir=absolute(opts.locale_dir),
        backup_root=absolute(opts.backup_root),
    )
    manifest = load_manifest(opts.locale_dir)
    info = resolve_app_path(opts.app_path)
    res_dir = resource_dir(info)
    version = info.version
    supported = list(manifest.get("supportedVersions", []))
    if version not in supported and not opts.allow_unsupported_version:
        raise RaycastPatchError(
            f"Unsupported Raycast for Windows version {version}. Supported versions: "
            f"{', '.join(supported) or '(none)'}. Pass --allow-unsupported-version to try anyway."
        )

    schemes = assert_required_url_schemes(info, stage="Preflight protocol check")
    existing_marker = read_patch_marker(info.install_dir)
    target_is_installed = is_installed_package(info.install_dir)

    if existing_marker is not None and not opts.force and not opts.dry_run:
        if existing_marker.get("locale") == manifest.get("locale") and existing_marker.get("raycastVersion") == version:
            lookup = find_valid_backup(info.install_dir, version, opts.backup_root)
            return PatchResult(
                mode="in-place",
                target_app=str(info.install_dir),
                version=version,
                already_patched=True,
                dry_run=False,
                backup_dir=str(lookup[0]) if lookup else None,
                files_modified=0,
                localized_occurrences=0,
                ast_verified=0,
                syntax_checked=0,
                total_modified_bytes=0,
                url_schemes=schemes,
                patch_marker=str(info.install_dir / PATCH_MARKER_REL),
                ast_summary={"skipped": True, "reason": "already_patched"},
            )

    log(f"Raycast for Windows {version} ({info.architecture})")
    log(f"  package: {info.install_dir}")

    # Fail fast on the running-app guard before spending a minute on the AST preview.
    if not opts.dry_run and target_is_installed and is_app_running():
        names = ", ".join(running_processes())
        raise RaycastPatchError(
            f"Raycast is currently running ({names}). Quit it completely (including the tray icon) and retry."
        )

    preview = run_ast_patcher(
        res_dir,
        opts.locale_dir,
        dry_run=True,
        label="[1/4] scanning bundles",
    )
    rel_files = modified_rel_files(preview)
    if not rel_files:
        raise RaycastPatchError(
            "Nothing to localize: the AST patcher matched 0 strings. "
            "The dictionary may already be applied, or this Raycast build changed its bundle layout."
        )
    payload_mb = int(preview.get("totalModifiedBytes", 0)) / (1024 * 1024)
    log(
        f"      {preview.get('filesScanned', 0)} bundles scanned, "
        f"{len(rel_files)} to rewrite, {preview.get('totalLocalizedOccurrences', 0)} strings, {payload_mb:.1f} MB"
    )

    if opts.dry_run:
        return PatchResult(
            mode="in-place",
            target_app=str(info.install_dir),
            version=version,
            already_patched=existing_marker is not None,
            dry_run=True,
            backup_dir=str(backup_slot_for(info.install_dir, version, opts.backup_root)),
            files_modified=len(rel_files),
            localized_occurrences=int(preview.get("totalLocalizedOccurrences", 0)),
            ast_verified=int(preview.get("astVerified", 0)),
            syntax_checked=int(preview.get("syntaxChecked", 0)),
            total_modified_bytes=int(preview.get("totalModifiedBytes", 0)),
            url_schemes=schemes,
            patch_marker=str(info.install_dir / PATCH_MARKER_REL),
            ast_summary=preview,
        )

    if target_is_installed and is_app_running():
        names = ", ".join(running_processes())
        raise RaycastPatchError(
            f"Raycast is currently running ({names}). Quit it completely (including the tray icon) and retry."
        )

    log("[2/4] checking write access")
    if is_writable_dir(res_dir):
        log("      package folder is writable directly")
    else:
        log("      package folder is not writable by this account - probing the SYSTEM hand-off")
        probe_system_write(res_dir)
        log("      ok")

    log(f"[3/4] backing up {len(rel_files)} files to {opts.backup_root}")
    slot, backup_meta = ensure_backup(info.install_dir, version, res_dir, rel_files, opts.backup_root)
    log(f"      ok ({len(backup_meta.get('files', []))} files)")

    staging_root = Path(tempfile.mkdtemp(prefix="raycast-zh-stage-"))
    staging_res = staging_root / RESOURCE_SUBPATH
    try:
        for rel in rel_files:
            src = res_dir / Path(*rel.split("/"))
            dst = staging_res / Path(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        stats = run_ast_patcher(staging_res, opts.locale_dir, dry_run=False, label="[4/4] applying patch")
        verify = run_ast_patcher(staging_res, opts.locale_dir, dry_run=True, label="      verifying")
        leftover = int(verify.get("totalLocalizedOccurrences", 0))
        if leftover:
            raise RaycastPatchError(
                f"Post-patch verification failed: {leftover} strings still match the dictionary after patching. "
                "The package was not modified."
            )

        marker_payload = {
            "tool": "raycast-zh",
            "schemaVersion": 2,
            "platform": "win32",
            "locale": manifest.get("locale", "zh-CN"),
            "raycastVersion": version,
            "packageFamily": info.package_family,
            "patchedAt": datetime.now(timezone.utc).isoformat(),
            "localizedOccurrences": stats.get("totalLocalizedOccurrences", 0),
            "filesModified": stats.get("filesModified", 0),
            "backupDir": str(slot),
        }
        marker_name = PATCH_MARKER_REL.name
        (staging_res / marker_name).write_text(json.dumps(marker_payload, indent=2) + "\n", encoding="utf-8")

        log(f"      writing {len(rel_files) + 1} files into the package")
        mode = copy_into_package(staging_res, res_dir, rel_files + [marker_name])
        log(f"      ok ({mode})")
    except Exception:
        if slot.is_dir():
            log("      rolling back from backup")
            try:
                restore_from_backup_into_package(slot, backup_meta, res_dir)
                remove_in_package(res_dir / PATCH_MARKER_REL)
                log("      rollback complete")
            except Exception as rollback_err:  # noqa: BLE001 - surface both failures
                log(f"      ROLLBACK FAILED: {rollback_err}")
        raise
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    return PatchResult(
        mode="in-place",
        target_app=str(info.install_dir),
        version=version,
        already_patched=False,
        dry_run=False,
        backup_dir=str(slot),
        files_modified=int(stats.get("filesModified", 0)),
        localized_occurrences=int(stats.get("totalLocalizedOccurrences", 0)),
        ast_verified=int(stats.get("astVerified", 0)),
        syntax_checked=int(stats.get("syntaxChecked", 0)),
        total_modified_bytes=int(stats.get("totalModifiedBytes", 0)),
        url_schemes=schemes,
        patch_marker=str(info.install_dir / PATCH_MARKER_REL),
        ast_summary=stats,
    )


def restore_app(app_path: Path | None, backup_root: Path, dry_run: bool = False) -> RestoreResult:
    backup_root = absolute(backup_root)
    info = resolve_app_path(app_path)
    res_dir = resource_dir(info)
    version = info.version

    if not dry_run and is_installed_package(info.install_dir) and is_app_running():
        raise RaycastPatchError("Raycast is currently running. Quit it completely (including the tray icon) and retry.")

    lookup = find_valid_backup(info.install_dir, version, backup_root)
    if lookup is None:
        direct = backup_slot_for(info.install_dir, version, backup_root)
        direct_meta = read_backup_meta(direct)
        if direct_meta is not None:
            ok, reason = verify_backup(direct, direct_meta)
            if not ok:
                raise RaycastPatchError(
                    f"Backup at {direct} failed integrity verification ({reason}). "
                    "Reinstall Raycast from the Microsoft Store to get a pristine copy."
                )
        raise RaycastPatchError(
            f"No complete backup found for Raycast {version} under {backup_root}. "
            "Reinstall Raycast from the Microsoft Store to get a pristine copy."
        )
    slot, meta = lookup
    files = meta.get("files", [])

    if dry_run:
        return RestoreResult(
            target_app=str(info.install_dir),
            version=version,
            dry_run=True,
            backup_dir=str(slot),
            files_restored=len(files),
            archived_backup_dir=None,
        )

    log(f"Restoring Raycast for Windows {version}")
    log(f"  package: {info.install_dir}")

    restored = restore_from_backup_into_package(slot, meta, res_dir)
    log(f"  restored {restored} files from {slot}")
    remove_in_package(info.install_dir / PATCH_MARKER_REL)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archived = slot.with_name(f"{slot.name}.restored.{timestamp}.{os.getpid()}")
    os.rename(slot, archived)

    return RestoreResult(
        target_app=str(info.install_dir),
        version=version,
        dry_run=False,
        backup_dir=str(slot),
        files_restored=restored,
        archived_backup_dir=str(archived),
    )
