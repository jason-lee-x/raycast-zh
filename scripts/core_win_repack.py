"""Repack Raycast for Windows into a separate, self-contained MSIX package.

Why in-place patching does not work
-----------------------------------
On Raycast for Windows 2.16.x the installed package cannot be written by
anybody outside the package itself:

* ``C:\\Program Files\\WindowsApps\\Raycast.Raycast_<ver>_x64__<hash>\\Raycast``
  carries a SYSTEM_ACCESS_FILTER_ACE::

      (XA;OICIID;0x1200a9;;;BU;(WIN://SYSAPPID Contains "Raycast.Raycast_<hash>"))

  When the condition is false the access check fails outright, regardless of
  what the DACL says. ``takeown`` and ``icacls`` both report success and change
  nothing; ``robocopy /B`` (SeRestorePrivilege) is refused; and a scheduled task
  running as SYSTEM is refused too, because SYSTEM is a *mandatory* member of
  BUILTIN\\Users and carries no SYSAPPID.
* ``<uap10:PackageIntegrity><uap10:Content Enforcement="on"/>`` re-verifies the
  payload at launch, so a successful write would still be rejected.
* ``Raycast.exe`` refuses to run without package identity: it writes
  ``%LOCALAPPDATA%\\Raycast\\package-identity-relaunch.txt`` and exits, so a
  portable copy is not an option either.

What this module does instead
-----------------------------
1. Copy the package payload to a writable folder (``%LOCALAPPDATA%\\raycast-zh\\repack``).
2. Localize it there with the same AST patcher the macOS build uses.
3. Rewrite ``AppxManifest.xml``: new package identity, no content-integrity
   enforcement, and protocol names that do not collide with the Store build.
4. Register it with ``Add-AppxPackage -Register`` (development package: no
   certificate needed, but Developer Mode must be on).

The result is a normal packaged app with its own identity, so Raycast is happy,
and its payload stays writable for future re-patches.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core_win import (
    PACKAGE_NAME,
    RESOURCE_SUBPATH,
    RaycastPatchError,
    absolute,
    assert_required_url_schemes,
    is_app_running,
    load_manifest,
    log,
    modified_rel_files,
    resolve_app_path,
    resource_dir,
    run_ast_patcher,
    running_processes,
)

APPX_NS = "http://schemas.microsoft.com/appx/manifest/foundation/windows10"
NAMESPACES = {
    "": APPX_NS,
    "uap": "http://schemas.microsoft.com/appx/manifest/uap/windows10",
    "uap6": "http://schemas.microsoft.com/appx/manifest/uap/windows10/6",
    "uap10": "http://schemas.microsoft.com/appx/manifest/uap/windows10/10",
    "rescap": "http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities",
    "desktop6": "http://schemas.microsoft.com/appx/manifest/desktop/windows10/6",
    "desktop7": "http://schemas.microsoft.com/appx/manifest/desktop/windows10/7",
    "desktop": "http://schemas.microsoft.com/appx/manifest/desktop/windows10",
    "com": "http://schemas.microsoft.com/appx/manifest/com/windows10",
    "build": "http://schemas.microsoft.com/developer/appx/2015/build",
    "mp": "http://schemas.microsoft.com/appx/2014/phone/manifest",
}

DEFAULT_IDENTITY = "RaycastZh.Raycast"
DEFAULT_DISPLAY_NAME = "Raycast 中文"
PROTOCOL_SUFFIX = "-zh"
REPACK_MARKER_REL = Path("Raycast") / ".raycast-zh-repack.json"
UPDATER_SCRIPT = "raycast_update_and_relaunch.ps1"

# Files that describe the *original* package and would be stale or misleading
# in a loose layout. ``Add-AppxPackage -Register`` does not need any of them.
EXCLUDED_FILES = ("AppxBlockMap.xml", "AppxSignature.p7x", "Package.appinstaller")
EXCLUDED_DIRS = ("AppxMetadata", "microsoft.system.package.metadata")


def _q(name: str) -> str:
    """Qualify a tag name with the AppX foundation namespace."""
    return f"{{{APPX_NS}}}{name}"


def _tag(prefix: str, name: str) -> str:
    return f"{{{NAMESPACES[prefix]}}}{name}"


@dataclass(frozen=True)
class RepackOptions:
    app_path: Path | None
    locale_dir: Path
    target_dir: Path
    identity_name: str = DEFAULT_IDENTITY
    publisher: str | None = None
    display_name: str = DEFAULT_DISPLAY_NAME
    takeover_protocols: bool = False
    disable_updater: bool = False
    register: bool = True
    dry_run: bool = False
    force: bool = False
    allow_unsupported_version: bool = False


@dataclass(frozen=True)
class RepackResult:
    mode: str
    source_app: str
    target_dir: str
    version: str
    identity_name: str
    package_family_name: str
    files_copied: int
    files_modified: int
    localized_occurrences: int
    protocols: list[str]
    registered: bool
    already_built: bool
    dry_run: bool
    manifest_path: str
    marker_path: str


@dataclass(frozen=True)
class RepackStatus:
    identity_name: str
    registered: bool
    package_full_name: str | None
    install_location: str | None
    status: str | None
    target_dir: str
    target_exists: bool
    marker: dict[str, Any] | None


def default_repack_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or "."
    return Path(base) / "raycast-zh" / "repack"


def _register_namespaces() -> None:
    for prefix, uri in NAMESPACES.items():
        ET.register_namespace(prefix, uri)


def _serialize_manifest(tree: ET.ElementTree, root: ET.Element, path: Path) -> None:
    """Write the manifest so the deployment validator accepts it.

    ElementTree only emits ``xmlns:`` declarations for prefixes that are actually
    used, but ``IgnorableNamespaces`` may still list prefixes that are not (the
    Raycast manifest lists ``uap6`` and ``build``). The validator rejects a
    manifest whose ``IgnorableNamespaces`` names an undeclared prefix with
    ``0x80080204``, so prune the list down to what was really written.
    """
    probe = ET.tostring(root, encoding="utf-8")
    match = re.search(rb"<Package\b[^>]*>", probe)
    declared = set()
    if match:
        declared = {name.decode("ascii") for name in re.findall(rb"xmlns:([A-Za-z0-9]+)=", match.group(0))}

    ignorable = root.get("IgnorableNamespaces", "")
    if ignorable:
        kept = [prefix for prefix in ignorable.split() if prefix in declared]
        if kept:
            root.set("IgnorableNamespaces", " ".join(kept))
        else:
            del root.attrib["IgnorableNamespaces"]

    tree.write(path, encoding="utf-8", xml_declaration=True)


def rewrite_manifest(
    source_manifest: Path,
    target_manifest: Path,
    *,
    identity_name: str,
    display_name: str,
    publisher: str | None = None,
    takeover_protocols: bool = False,
) -> dict[str, Any]:
    """Produce a manifest for the repacked copy.

    Returns a summary describing what changed. Raises ``RaycastPatchError`` when
    the source manifest does not look like the Raycast package manifest.
    """
    if not source_manifest.is_file():
        raise RaycastPatchError(f"AppxManifest.xml not found: {source_manifest}")

    _register_namespaces()
    try:
        tree = ET.parse(source_manifest)
    except ET.ParseError as err:
        raise RaycastPatchError(f"Could not parse {source_manifest}: {err}") from err
    root = tree.getroot()

    identity = root.find(_q("Identity"))
    if identity is None:
        raise RaycastPatchError("AppxManifest.xml has no <Identity> element")
    if not identity.get("Name", "").startswith(PACKAGE_NAME):
        raise RaycastPatchError(
            f"Unexpected package identity {identity.get('Name')!r}; "
            f"expected something starting with {PACKAGE_NAME!r}"
        )

    original_publisher = identity.get("Publisher", "")
    identity.set("Name", identity_name)
    if publisher:
        identity.set("Publisher", publisher)
    version = identity.get("Version", "")

    properties = root.find(_q("Properties"))
    removed_integrity = False
    if properties is not None:
        display = properties.find(_q("DisplayName"))
        if display is not None:
            display.text = display_name
        publisher_display = properties.find(_q("PublisherDisplayName"))
        if publisher_display is not None:
            publisher_display.text = "raycast-zh (unofficial)"
        # Content integrity enforcement re-verifies the payload against the
        # original block map at launch; the repacked copy no longer matches it.
        integrity = properties.find(_tag("uap10", "PackageIntegrity"))
        if integrity is not None:
            properties.remove(integrity)
            removed_integrity = True

    protocols_before: list[str] = []
    protocols_after: list[str] = []
    dropped_extensions: list[str] = []

    applications = root.find(_q("Applications"))
    if applications is None:
        raise RaycastPatchError("AppxManifest.xml has no <Applications> element")

    for application in applications.findall(_q("Application")):
        visual = application.find(_tag("uap", "VisualElements"))
        if visual is not None:
            visual.set("DisplayName", display_name)
            visual.set("Description", f"{display_name}（非官方简体中文补丁版）")
            tile = visual.find(_tag("uap", "DefaultTile"))
            if tile is not None:
                tile.set("ShortName", display_name)

        extensions = application.find(_q("Extensions"))
        if extensions is None:
            continue
        for extension in list(extensions):
            category = extension.get("Category", "")
            if category == "windows.protocol":
                protocol = extension.find(_tag("uap", "Protocol"))
                if protocol is None:
                    continue
                name = protocol.get("Name", "")
                protocols_before.append(name)
                if takeover_protocols:
                    protocols_after.append(name)
                else:
                    renamed = name if name.endswith(PROTOCOL_SUFFIX) else f"{name}{PROTOCOL_SUFFIX}"
                    protocol.set("Name", renamed)
                    protocols_after.append(renamed)
                label = protocol.find(_tag("uap", "DisplayName"))
                if label is not None:
                    label.text = f"{display_name} {name} 协议"
            elif category in ("windows.comServer", "windows.toastNotificationActivation"):
                # The COM/Toast CLSID belongs to the Store package; registering a
                # second package with the same CLSID breaks activation for both.
                extensions.remove(extension)
                dropped_extensions.append(category)

    target_manifest.parent.mkdir(parents=True, exist_ok=True)
    _serialize_manifest(tree, root, target_manifest)

    return {
        "version": version,
        "identity_name": identity_name,
        "publisher": identity.get("Publisher", original_publisher),
        "original_publisher": original_publisher,
        "removed_integrity": removed_integrity,
        "protocols_before": protocols_before,
        "protocols_after": protocols_after,
        "dropped_extensions": dropped_extensions,
    }


def _run(cmd: list[str], *, timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)


def _powershell(script: str, *, timeout: float = 600.0) -> tuple[int, str]:
    if shutil.which("powershell") is None:
        raise RaycastPatchError("powershell.exe was not found on PATH")
    proc = _run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        timeout=timeout,
    )
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode, output


def remove_tree(path: Path) -> None:
    """Delete a directory tree on Windows.

    ``shutil.rmtree`` chokes on the read-only attribute and on files still held
    open by a leftover helper process, both of which are common in a 500 MB
    package payload. ``Remove-Item -Recurse -Force`` clears the read-only bit and
    reports a usable error, so prefer it and keep rmtree as a fallback.
    """
    if not path.exists():
        return
    if shutil.which("powershell"):
        code, output = _powershell(
            f"Remove-Item -LiteralPath '{path}' -Recurse -Force -ErrorAction Stop", timeout=1800
        )
        if code == 0 and not path.exists():
            return
        if code != 0:
            raise RaycastPatchError(f"Could not delete {path}: {output[:400]}")
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        raise RaycastPatchError(f"Could not delete {path}")


def copy_payload(source: Path, target: Path, *, force: bool) -> int:
    """Mirror the package payload into a writable folder. Returns file count."""
    if target.exists():
        if not force:
            raise RaycastPatchError(
                f"{target} already exists. Pass --force to rebuild it from scratch."
            )
        remove_tree(target)
    target.mkdir(parents=True, exist_ok=True)

    cmd = [
        "robocopy",
        str(source),
        str(target),
        "/E",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NP",
        "/R:1",
        "/W:1",
        "/XF",
        *EXCLUDED_FILES,
        "/XD",
        *EXCLUDED_DIRS,
    ]
    proc = _run(cmd, timeout=1800)
    # robocopy uses bit flags: 0-7 are success, >=8 is a real failure.
    if proc.returncode >= 8:
        detail = ((proc.stdout or "") + (proc.stderr or "")).strip()[:600]
        raise RaycastPatchError(f"robocopy failed (exit {proc.returncode}): {detail}")

    return sum(1 for path in target.rglob("*") if path.is_file())


def query_registered(identity_name: str) -> dict[str, Any] | None:
    script = (
        f"$p = Get-AppxPackage -Name '{identity_name}' -ErrorAction SilentlyContinue; "
        "if ($null -eq $p) { 'null' } else { $p | Select-Object Name, PackageFullName, "
        "PackageFamilyName, InstallLocation, Status, Version | ConvertTo-Json -Compress }"
    )
    code, output = _powershell(script, timeout=120)
    if code != 0:
        raise RaycastPatchError(f"Could not query installed packages: {output}")
    if not output or output.strip() == "null":
        return None
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return None


def register_package(manifest: Path, identity_name: str) -> dict[str, Any]:
    if shutil.which("powershell") is None:
        raise RaycastPatchError("powershell.exe was not found on PATH")
    script = (
        f"Add-AppxPackage -Register '{manifest}' -ErrorAction Stop; "
        f"$p = Get-AppxPackage -Name '{identity_name}' -ErrorAction Stop; "
        "$p.PackageFullName + '|' + $p.PackageFamilyName"
    )
    code, output = _powershell(script)
    if code != 0:
        raise RaycastPatchError(
            "Add-AppxPackage -Register failed. Developer Mode must be enabled "
            f"(Settings > System > For developers). Output: {output[:600]}"
        )
    tail = output.splitlines()[-1].strip() if output else ""
    full_name, _, family = tail.partition("|")
    return {"package_full_name": full_name.strip(), "package_family_name": family.strip()}


def unregister_package(identity_name: str) -> bool:
    script = (
        f"$p = Get-AppxPackage -Name '{identity_name}' -ErrorAction SilentlyContinue; "
        "if ($null -eq $p) { 'absent' } else { $p | Remove-AppxPackage -ErrorAction Stop; 'removed' }"
    )
    code, output = _powershell(script)
    if code != 0:
        raise RaycastPatchError(f"Could not remove {identity_name}: {output[:600]}")
    return "removed" in output


def register_fresh(manifest: Path, identity_name: str) -> dict[str, Any]:
    """Register the loose layout, replacing any previous registration.

    Developer-mode registration refuses to overwrite an existing package of the
    same version (``0x80073CFB``), so drop the old registration first. For a
    loose layout that only unregisters the app - the files stay in place.
    """
    if query_registered(identity_name) is not None:
        log("      dropping the previous registration first (developer mode forbids same-version re-register)")
        unregister_package(identity_name)
    return register_package(manifest, identity_name)


def repack_is_running(target_dir: Path) -> list[str]:
    """Processes whose executable lives inside the repacked folder."""
    try:
        import psutil  # type: ignore
    except ImportError:
        psutil = None

    root = str(target_dir).lower()
    names: list[str] = []
    if psutil is not None:
        for proc in psutil.process_iter(["name", "exe"]):
            exe = (proc.info.get("exe") or "").lower()
            if exe.startswith(root):
                names.append(proc.info.get("name") or str(proc.pid))
        return names

    script = (
        "Get-Process -ErrorAction SilentlyContinue | ForEach-Object { "
        "try { $p = $_.Path } catch { $p = $null }; "
        f"if ($p -and $p.StartsWith('{target_dir}', 'OrdinalIgnoreCase')) {{ $_.ProcessName }} }}"
    )
    code, output = _powershell(script, timeout=120)
    if code == 0:
        names = [line.strip() for line in output.splitlines() if line.strip()]
    return names


def read_repack_marker(target_dir: Path) -> dict[str, Any] | None:
    marker = target_dir / REPACK_MARKER_REL
    if not marker.is_file():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _stop_repack(target_dir: Path) -> None:
    """Close the repacked app (and its bundled node backend) before touching it."""
    if not repack_is_running(target_dir):
        return
    _powershell(
        "Get-Process -ErrorAction SilentlyContinue | ForEach-Object { "
        "try { $p = $_.Path } catch { $p = $null }; "
        f"if ($p -and $p.StartsWith('{target_dir}', 'OrdinalIgnoreCase')) {{ "
        "Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue } }",
        timeout=120,
    )
    time.sleep(2)


def _marker_payload(
    *,
    version: str,
    locale: str,
    opts: RepackOptions,
    summary: dict[str, Any],
    source_app: str,
    localized: int,
    files_modified: int,
    registered: bool = False,
) -> dict[str, Any]:
    return {
        "tool": "raycast-zh",
        "schemaVersion": 1,
        "mode": "repack",
        "platform": "win32",
        "locale": locale,
        "raycastVersion": version,
        "identityName": opts.identity_name,
        "publisher": summary["publisher"],
        "displayName": opts.display_name,
        "takeoverProtocols": opts.takeover_protocols,
        "sourceApp": source_app,
        "protocols": summary["protocols_after"],
        "localizedOccurrences": localized,
        "filesModified": files_modified,
        "registered": registered,
        "builtAt": datetime.now(timezone.utc).isoformat(),
    }


def _write_marker(target_dir: Path, payload: dict[str, Any]) -> Path:
    marker = target_dir / REPACK_MARKER_REL
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return marker


def repack_app(opts: RepackOptions) -> RepackResult:
    opts = dataclasses.replace(
        opts,
        app_path=absolute(opts.app_path) if opts.app_path else None,
        locale_dir=absolute(opts.locale_dir),
        target_dir=absolute(opts.target_dir),
    )
    manifest_data = load_manifest(opts.locale_dir)
    info = resolve_app_path(opts.app_path)
    source_res = resource_dir(info)
    version = info.version

    supported = list(manifest_data.get("supportedVersions", []))
    if version not in supported and not opts.allow_unsupported_version:
        raise RaycastPatchError(
            f"Unsupported Raycast for Windows version {version}. Supported versions: "
            f"{', '.join(supported) or '(none)'}. Pass --allow-unsupported-version to try anyway."
        )

    assert_required_url_schemes(info, stage="Preflight protocol check")
    log(f"Source:  {info.install_dir}")
    log(f"Target:  {opts.target_dir}")
    log(f"Version: {version} ({info.architecture})")

    preview = run_ast_patcher(
        source_res, opts.locale_dir, dry_run=True, label="[1/5] scanning bundles"
    )
    rel_files = modified_rel_files(preview)
    if not rel_files:
        raise RaycastPatchError(
            "Nothing to localize: the AST patcher matched 0 strings in the source package."
        )
    log(
        f"      {preview.get('filesScanned', 0)} bundles scanned, {len(rel_files)} to rewrite, "
        f"{preview.get('totalLocalizedOccurrences', 0)} strings"
    )

    existing = read_repack_marker(opts.target_dir)
    payload_current = (
        existing is not None
        and not opts.force
        and not opts.dry_run
        and existing.get("raycastVersion") == version
        and existing.get("identityName") == opts.identity_name
        and existing.get("localizedOccurrences") == preview.get("totalLocalizedOccurrences")
    )
    if payload_current:
        registered_now = query_registered(opts.identity_name)
        manifest_stale = (
            bool(existing.get("takeoverProtocols", False)) != opts.takeover_protocols
            or existing.get("displayName", DEFAULT_DISPLAY_NAME) != opts.display_name
            or (opts.publisher is not None and existing.get("publisher") != opts.publisher)
            or (opts.register and not existing.get("registered", False))
        )
        if not manifest_stale and (registered_now is not None or not opts.register):
            return RepackResult(
                mode="repack",
                source_app=str(info.install_dir),
                target_dir=str(opts.target_dir),
                version=version,
                identity_name=opts.identity_name,
                package_family_name=(registered_now or {}).get("PackageFamilyName", ""),
                files_copied=0,
                files_modified=int(existing.get("filesModified", 0)),
                localized_occurrences=int(existing.get("localizedOccurrences", 0)),
                protocols=list(existing.get("protocols", [])),
                registered=registered_now is not None,
                already_built=True,
                dry_run=False,
                manifest_path=str(opts.target_dir / "AppxManifest.xml"),
                marker_path=str(opts.target_dir / REPACK_MARKER_REL),
            )

        # The payload is current, but the manifest settings or the registration
        # are not (flag changed, Remove-AppxPackage, a failed first attempt).
        # Both are cheap to redo - no need to copy 500 MB again.
        log("      payload is current; refreshing the manifest and the registration")
        _stop_repack(opts.target_dir)
        summary = rewrite_manifest(
            info.install_dir / "AppxManifest.xml",
            opts.target_dir / "AppxManifest.xml",
            identity_name=opts.identity_name,
            display_name=opts.display_name,
            publisher=opts.publisher,
            takeover_protocols=opts.takeover_protocols,
        )
        _write_marker(
            opts.target_dir,
            _marker_payload(
                version=version,
                locale=manifest_data.get("locale", "zh-CN"),
                opts=opts,
                summary=summary,
                source_app=str(info.install_dir),
                localized=int(existing.get("localizedOccurrences", 0)),
                files_modified=int(existing.get("filesModified", 0)),
            ),
        )
        family = (registered_now or {}).get("PackageFamilyName", "")
        if opts.register:
            outcome = register_fresh(opts.target_dir / "AppxManifest.xml", opts.identity_name)
            family = outcome["package_family_name"]
            log(f"      ok ({outcome['package_full_name']})")
            _write_marker(
                opts.target_dir,
                _marker_payload(
                    version=version,
                    locale=manifest_data.get("locale", "zh-CN"),
                    opts=opts,
                    summary=summary,
                    source_app=str(info.install_dir),
                    localized=int(existing.get("localizedOccurrences", 0)),
                    files_modified=int(existing.get("filesModified", 0)),
                    registered=True,
                ),
            )
        return RepackResult(
            mode="repack",
            source_app=str(info.install_dir),
            target_dir=str(opts.target_dir),
            version=version,
            identity_name=opts.identity_name,
            package_family_name=family,
            files_copied=0,
            files_modified=int(existing.get("filesModified", 0)),
            localized_occurrences=int(existing.get("localizedOccurrences", 0)),
            protocols=list(summary["protocols_after"]),
            registered=opts.register,
            already_built=False,
            dry_run=False,
            manifest_path=str(opts.target_dir / "AppxManifest.xml"),
            marker_path=str(opts.target_dir / REPACK_MARKER_REL),
        )

    if opts.dry_run:
        return RepackResult(
            mode="repack",
            source_app=str(info.install_dir),
            target_dir=str(opts.target_dir),
            version=version,
            identity_name=opts.identity_name,
            package_family_name="",
            files_copied=0,
            files_modified=len(rel_files),
            localized_occurrences=int(preview.get("totalLocalizedOccurrences", 0)),
            protocols=[f"{p}{PROTOCOL_SUFFIX}" for p in info.protocols],
            registered=False,
            already_built=False,
            dry_run=True,
            manifest_path=str(opts.target_dir / "AppxManifest.xml"),
            marker_path=str(opts.target_dir / REPACK_MARKER_REL),
        )

    running = repack_is_running(opts.target_dir)
    if running:
        raise RaycastPatchError(
            "The repacked Raycast is running ({}). Quit it completely and retry.".format(", ".join(running))
        )

    log("[2/5] copying payload")
    file_count = copy_payload(info.install_dir, opts.target_dir, force=True)
    log(f"      ok ({file_count} files)")

    target_res = opts.target_dir / RESOURCE_SUBPATH
    if not target_res.is_dir():
        raise RaycastPatchError(
            f"The copied payload has no {RESOURCE_SUBPATH}/ folder - Raycast changed its layout."
        )

    log("[3/5] localizing")
    stats = run_ast_patcher(target_res, opts.locale_dir, dry_run=False, label="      patching")
    verify = run_ast_patcher(target_res, opts.locale_dir, dry_run=True, label="      verifying")
    leftover = int(verify.get("totalLocalizedOccurrences", 0))
    if leftover:
        raise RaycastPatchError(
            f"Post-patch verification failed: {leftover} strings still match the dictionary."
        )
    log(f"      {stats.get('totalLocalizedOccurrences', 0)} strings across {stats.get('filesModified', 0)} files")

    if opts.disable_updater:
        updater = target_res / UPDATER_SCRIPT
        if updater.is_file():
            updater.rename(updater.with_suffix(".ps1.disabled"))
            log("      updater neutralized (raycast_update_and_relaunch.ps1.disabled)")

    log("[4/5] rewriting AppxManifest.xml")
    manifest_summary = rewrite_manifest(
        info.install_dir / "AppxManifest.xml",
        opts.target_dir / "AppxManifest.xml",
        identity_name=opts.identity_name,
        display_name=opts.display_name,
        publisher=opts.publisher,
        takeover_protocols=opts.takeover_protocols,
    )
    log(
        "      identity {orig} -> {new}; protocols {before} -> {after}{integrity}".format(
            orig=PACKAGE_NAME,
            new=manifest_summary["identity_name"],
            before=",".join(manifest_summary["protocols_before"]),
            after=",".join(manifest_summary["protocols_after"]),
            integrity="; content integrity enforcement removed" if manifest_summary["removed_integrity"] else "",
        )
    )

    marker_path = _write_marker(
        opts.target_dir,
        _marker_payload(
            version=version,
            locale=manifest_data.get("locale", "zh-CN"),
            opts=opts,
            summary=manifest_summary,
            source_app=str(info.install_dir),
            localized=int(stats.get("totalLocalizedOccurrences", 0)),
            files_modified=int(stats.get("filesModified", 0)),
        ),
    )

    registered = False
    package_full_name = ""
    family = ""
    if opts.register:
        log("[5/5] registering the package")
        if is_app_running():
            log(f"      note: the Store build is running ({', '.join(running_processes())}); "
                "it will be closed before registration")
            _powershell("Get-Process -Name 'Raycast' -ErrorAction SilentlyContinue | "
                        "Where-Object { $_.Path -notlike '*raycast-zh*' } | Stop-Process -Force")
        result = register_fresh(opts.target_dir / "AppxManifest.xml", opts.identity_name)
        package_full_name = result["package_full_name"]
        family = result["package_family_name"]
        registered = True
        log(f"      ok ({package_full_name})")
        marker_path = _write_marker(
            opts.target_dir,
            _marker_payload(
                version=version,
                locale=manifest_data.get("locale", "zh-CN"),
                opts=opts,
                summary=manifest_summary,
                source_app=str(info.install_dir),
                localized=int(stats.get("totalLocalizedOccurrences", 0)),
                files_modified=int(stats.get("filesModified", 0)),
                registered=True,
            ),
        )
    else:
        log("[5/5] registration skipped (--no-register)")

    return RepackResult(
        mode="repack",
        source_app=str(info.install_dir),
        target_dir=str(opts.target_dir),
        version=version,
        identity_name=opts.identity_name,
        package_family_name=family,
        files_copied=file_count,
        files_modified=int(stats.get("filesModified", 0)),
        localized_occurrences=int(stats.get("totalLocalizedOccurrences", 0)),
        protocols=manifest_summary["protocols_after"],
        registered=registered,
        already_built=False,
        dry_run=False,
        manifest_path=str(opts.target_dir / "AppxManifest.xml"),
        marker_path=str(marker_path),
    )


def repack_status(identity_name: str, target_dir: Path) -> RepackStatus:
    target_dir = absolute(target_dir)
    registered = query_registered(identity_name)
    return RepackStatus(
        identity_name=identity_name,
        registered=registered is not None,
        package_full_name=(registered or {}).get("PackageFullName"),
        install_location=(registered or {}).get("InstallLocation"),
        status=(registered or {}).get("Status"),
        target_dir=str(target_dir),
        target_exists=target_dir.is_dir(),
        marker=read_repack_marker(target_dir),
    )


def unrepack_app(identity_name: str, target_dir: Path, *, purge: bool, dry_run: bool = False) -> dict[str, Any]:
    target_dir = absolute(target_dir)
    running = repack_is_running(target_dir) if target_dir.is_dir() else []
    if running and not dry_run:
        raise RaycastPatchError(
            "The repacked Raycast is running ({}). Quit it first.".format(", ".join(running))
        )
    registered = query_registered(identity_name)
    removed = False
    if registered is not None and not dry_run:
        removed = unregister_package(identity_name)
    purged = False
    if purge and target_dir.is_dir() and not dry_run:
        remove_tree(target_dir)
        purged = True
    return {
        "identity_name": identity_name,
        "was_registered": registered is not None,
        "removed": removed,
        "target_dir": str(target_dir),
        "purged": purged,
        "dry_run": dry_run,
    }
