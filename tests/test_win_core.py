"""Tests for the Windows/MSIX implementation (core_win.py).

These run on any platform that has Node.js available; only the fixtures are
Windows-shaped (an AppxManifest.xml plus a Raycast resource folder).
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCALE_DIR = REPO_ROOT / "locales" / "zh-CN"

sys.path.insert(0, str(REPO_ROOT / "scripts"))

import core_win  # noqa: E402
from core_win import (  # noqa: E402
    PatchOptions,
    RaycastPatchError,
    backup_slot_for,
    check_app,
    find_valid_backup,
    missing_required_url_schemes,
    patch_app,
    read_package_info,
    restore_app,
    sha256_file,
)

MANIFEST_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
         xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10">
  <Identity Name="Raycast.Raycast" Publisher="CN=Test" Version="{version}" ProcessorArchitecture="x64" />
  <Applications>
    <Application Id="UIAccess" Executable="Raycast\\Raycast.UIAccess.exe" />
    <Application Id="Raycast" Executable="Raycast\\Raycast.exe">
      <Extensions>
        <uap:Extension Category="windows.protocol">
{protocols}
        </uap:Extension>
      </Extensions>
    </Application>
  </Applications>
</Package>
"""


def _sample_dictionary_entries(limit: int = 3) -> list[tuple[str, str]]:
    """Pick a few plain English -> Chinese pairs that are safe to embed in a JS object literal."""
    static = json.loads((LOCALE_DIR / "static.json").read_text(encoding="utf-8"))
    picked: list[tuple[str, str]] = []
    for key, value in sorted(static["core"].items()):
        if not key or not value or key != key.strip() or value == key:
            continue
        if any(ch in key for ch in '"\\\n\t'):
            continue
        if len(key) < 4 or len(key) > 40:
            continue
        picked.append((key, value))
        if len(picked) >= limit:
            break
    if len(picked) < limit:
        raise AssertionError("Could not find usable dictionary entries for the fixture")
    return picked


class WinFixture:
    def __init__(self, root: Path, version: str = "2.16.2.0", protocols: list[str] | None = None) -> None:
        self.root = root
        self.package_dir = root / "Raycast.Raycast_2.16.2.0_x64__testhash"
        self.res_dir = self.package_dir / "Raycast"
        self.frontend = self.res_dir / "frontend"
        self.backend = self.res_dir / "backend"
        self.frontend.mkdir(parents=True, exist_ok=True)
        self.backend.mkdir(parents=True, exist_ok=True)

        schemes = ["raycast", "com.raycast"] if protocols is None else protocols
        protocol_xml = "\n".join(f'          <uap:Protocol Name="{name}" />' for name in schemes)
        (self.package_dir / "AppxManifest.xml").write_text(
            MANIFEST_TEMPLATE.format(version=version, protocols=protocol_xml),
            encoding="utf-8",
        )

        self.entries = _sample_dictionary_entries()
        body = ", ".join(
            f"{prop}: {json.dumps(english)}"
            for prop, (english, _) in zip(("title", "label", "description"), self.entries)
        )
        self.js_file = self.frontend / "main-window-test.js"
        self.js_file.write_text(f"export const sample = {{ {body} }};\n", encoding="utf-8")
        (self.backend / "index.mjs").write_text("export const noop = 1;\n", encoding="utf-8")

    def options(self, backup_root: Path, **overrides) -> PatchOptions:
        payload = dict(
            app_path=self.package_dir,
            locale_dir=LOCALE_DIR,
            backup_root=backup_root,
            dry_run=False,
            force=False,
            allow_unsupported_version=False,
            take_ownership=False,
        )
        payload.update(overrides)
        return PatchOptions(**payload)


@unittest.skipUnless(shutil.which("node"), "Node.js is required for the AST patcher")
class WinCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="raycast-zh-win-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fixture = WinFixture(self.tmp / "pkg")
        self.backup_root = self.tmp / "backups"

    def test_read_package_info_parses_manifest(self) -> None:
        info = read_package_info(self.fixture.package_dir)
        self.assertEqual(info.version, "2.16.2.0")
        self.assertEqual(info.architecture, "x64")
        self.assertEqual(info.package_family, "Raycast.Raycast_testhash")
        self.assertEqual(info.executable, "Raycast\\Raycast.exe")
        self.assertEqual(sorted(info.protocols), ["com.raycast", "raycast"])

    def test_missing_required_url_schemes(self) -> None:
        self.assertEqual(missing_required_url_schemes(["raycast", "com.raycast"]), [])
        self.assertEqual(missing_required_url_schemes(["raycast"]), ["com.raycast"])
        self.assertEqual(missing_required_url_schemes([]), ["raycast", "com.raycast"])

    def test_check_reports_original_state(self) -> None:
        status = check_app(self.fixture.package_dir, LOCALE_DIR, self.backup_root)
        self.assertEqual(status.patch_state, "original")
        self.assertTrue(status.version_supported)
        self.assertTrue(status.url_schemes_complete)
        self.assertFalse(status.backup_complete)

    def test_patch_and_restore_roundtrip(self) -> None:
        original_sha = sha256_file(self.fixture.js_file)
        result = patch_app(self.fixture.options(self.backup_root))

        self.assertFalse(result.already_patched)
        self.assertEqual(result.files_modified, 1)
        self.assertGreater(result.localized_occurrences, 0)

        patched = self.fixture.js_file.read_text(encoding="utf-8")
        for english, chinese in self.fixture.entries:
            self.assertNotIn(json.dumps(english), patched)
            self.assertIn(json.dumps(chinese, ensure_ascii=False), patched)

        marker = self.fixture.res_dir / ".raycast-zh-patch.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["raycastVersion"], "2.16.2.0")

        status = check_app(self.fixture.package_dir, LOCALE_DIR, self.backup_root)
        self.assertEqual(status.patch_state, "patched")
        self.assertTrue(status.backup_complete)

        restore = restore_app(self.fixture.package_dir, self.backup_root)
        self.assertEqual(restore.files_restored, 1)
        self.assertFalse(marker.exists())
        self.assertEqual(sha256_file(self.fixture.js_file), original_sha)

    def test_second_patch_is_idempotent(self) -> None:
        patch_app(self.fixture.options(self.backup_root))
        again = patch_app(self.fixture.options(self.backup_root))
        self.assertTrue(again.already_patched)
        self.assertEqual(again.localized_occurrences, 0)

    def test_dry_run_changes_nothing(self) -> None:
        original_sha = sha256_file(self.fixture.js_file)
        result = patch_app(self.fixture.options(self.backup_root, dry_run=True))
        self.assertTrue(result.dry_run)
        self.assertGreater(result.localized_occurrences, 0)
        self.assertEqual(sha256_file(self.fixture.js_file), original_sha)
        self.assertFalse((self.fixture.res_dir / ".raycast-zh-patch.json").exists())
        self.assertFalse(backup_slot_for(self.fixture.package_dir, "2.16.2.0", self.backup_root).exists())

    def test_unsupported_version_is_rejected(self) -> None:
        fixture = WinFixture(self.tmp / "pkg-other", version="9.9.9.0")
        with self.assertRaises(RaycastPatchError):
            patch_app(fixture.options(self.backup_root))
        allowed = patch_app(fixture.options(self.backup_root, allow_unsupported_version=True))
        self.assertGreater(allowed.localized_occurrences, 0)

    def test_missing_protocol_is_rejected(self) -> None:
        fixture = WinFixture(self.tmp / "pkg-noproto", protocols=["raycast"])
        with self.assertRaises(RaycastPatchError) as ctx:
            patch_app(fixture.options(self.backup_root))
        self.assertIn("com.raycast", str(ctx.exception))

    def test_tampered_backup_is_detected(self) -> None:
        patch_app(self.fixture.options(self.backup_root))
        slot = backup_slot_for(self.fixture.package_dir, "2.16.2.0", self.backup_root)
        self.assertIsNotNone(find_valid_backup(self.fixture.package_dir, "2.16.2.0", self.backup_root))

        tampered = slot / "files" / "frontend" / "main-window-test.js"
        tampered.write_text("export const sample = {};\n", encoding="utf-8")
        self.assertIsNone(find_valid_backup(self.fixture.package_dir, "2.16.2.0", self.backup_root))

        with self.assertRaises(RaycastPatchError):
            restore_app(self.fixture.package_dir, self.backup_root)

    def test_restore_without_backup_is_rejected(self) -> None:
        with self.assertRaises(RaycastPatchError):
            restore_app(self.fixture.package_dir, self.backup_root)

    def test_resource_dir_requires_frontend(self) -> None:
        empty = self.tmp / "pkg-empty"
        info = core_win.PackageInfo(
            install_dir=empty,
            version="2.16.2.0",
            architecture="x64",
            package_family="Raycast.Raycast_x",
            executable="Raycast\\Raycast.exe",
            protocols=["raycast", "com.raycast"],
            manifest_version="2.16.2.0",
        )
        with self.assertRaises(RaycastPatchError):
            core_win.resource_dir(info)


if __name__ == "__main__":
    unittest.main()
