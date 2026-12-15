"""Tests for the Windows repack path (``core_win_repack.py``).

These exercise the parts that do not need a real Raycast installation: manifest
rewriting, marker bookkeeping, and the decisions the CLI makes about rebuilding.
Run with ``python -m unittest tests.test_win_repack`` from the repo root.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from core_win import RaycastPatchError  # noqa: E402
from core_win_repack import (  # noqa: E402
    APPX_NS,
    DEFAULT_DISPLAY_NAME,
    DEFAULT_IDENTITY,
    RepackOptions,
    _marker_payload,
    _write_marker,
    read_repack_marker,
    rewrite_manifest,
)

MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10" xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10" xmlns:uap6="http://schemas.microsoft.com/appx/manifest/uap/windows10/6" xmlns:uap10="http://schemas.microsoft.com/appx/manifest/uap/windows10/10" xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities" xmlns:desktop6="http://schemas.microsoft.com/appx/manifest/desktop/windows10/6" xmlns:desktop7="http://schemas.microsoft.com/appx/manifest/desktop/windows10/7" xmlns:desktop="http://schemas.microsoft.com/appx/manifest/desktop/windows10" xmlns:com="http://schemas.microsoft.com/appx/manifest/com/windows10" IgnorableNamespaces="uap uap6 rescap desktop7 build" xmlns:build="http://schemas.microsoft.com/developer/appx/2015/build" xmlns:mp="http://schemas.microsoft.com/appx/2014/phone/manifest">
  <Identity Name="Raycast.Raycast" Publisher="CN=AE73154B-7136-4580-AC07-F58AB0FA8E9C" Version="2.16.2.0" ProcessorArchitecture="x64" />
  <Properties>
    <DisplayName>Raycast</DisplayName>
    <PublisherDisplayName>Raycast Technologies Ltd.</PublisherDisplayName>
    <Logo>Images\\Production\\MsixLogo.png</Logo>
    <uap10:PackageIntegrity>
      <uap10:Content Enforcement="on" />
    </uap10:PackageIntegrity>
    <desktop6:FileSystemWriteVirtualization>disabled</desktop6:FileSystemWriteVirtualization>
  </Properties>
  <Applications>
    <Application Id="Raycast" Executable="Raycast\\Raycast.exe" uap10:TrustLevel="mediumIL" EntryPoint="Windows.FullTrustApplication">
      <uap:VisualElements DisplayName="Raycast" Description="Say hello to Raycast." BackgroundColor="transparent" Square150x150Logo="Images\\Production\\Square150x150Logo.png" Square44x44Logo="Images\\Production\\Square44x44Logo.png">
        <uap:DefaultTile Wide310x150Logo="Images\\Production\\Wide310x150Logo.png" ShortName="Raycast"></uap:DefaultTile>
      </uap:VisualElements>
      <Extensions>
        <uap:Extension Category="windows.protocol" desktop7:Scope="user">
          <uap:Protocol Name="com.raycast">
            <uap:DisplayName>Raycast OAuth sign-in protocol</uap:DisplayName>
          </uap:Protocol>
        </uap:Extension>
        <uap:Extension Category="windows.protocol" desktop7:Scope="user">
          <uap:Protocol Name="raycast">
            <uap:DisplayName>Raycast Deeplink protocol</uap:DisplayName>
          </uap:Protocol>
        </uap:Extension>
        <desktop:Extension Category="windows.fullTrustProcess" Executable="Raycast\\Raycast.UIAccess.exe">
          <desktop:FullTrustProcess>
            <desktop:ParameterGroup GroupId="UIAccessGroup" Parameters="/uiaccess" />
          </desktop:FullTrustProcess>
        </desktop:Extension>
        <desktop:Extension Category="windows.toastNotificationActivation">
          <desktop:ToastNotificationActivation ToastActivatorCLSID="FA056661-34FB-4D21-9AB0-42D0DEE49759" />
        </desktop:Extension>
        <com:Extension Category="windows.comServer">
          <com:ComServer>
            <com:ExeServer Executable="Raycast\\Raycast.exe" DisplayName="Raycast" Arguments="-ToastActivated">
              <com:Class Id="FA056661-34FB-4D21-9AB0-42D0DEE49759" />
            </com:ExeServer>
          </com:ComServer>
        </com:Extension>
      </Extensions>
    </Application>
  </Applications>
  <Capabilities>
    <Capability Name="internetClient" />
    <rescap:Capability Name="allowElevation" />
    <rescap:Capability Name="runFullTrust" />
  </Capabilities>
  <build:Metadata>
    <build:Item Name="VisualStudio" Version="17.0" />
  </build:Metadata>
</Package>
"""


class ManifestRewriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.source = self.tmp / "source.xml"
        self.source.write_text(MANIFEST, encoding="utf-8")
        self.target = self.tmp / "out.xml"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _rewrite(self, **kwargs):
        defaults = dict(identity_name=DEFAULT_IDENTITY, display_name=DEFAULT_DISPLAY_NAME)
        defaults.update(kwargs)
        return rewrite_manifest(self.source, self.target, **defaults)

    def _root(self) -> ET.Element:
        return ET.parse(self.target).getroot()

    def test_identity_is_replaced(self) -> None:
        summary = self._rewrite()
        identity = self._root().find(f"{{{APPX_NS}}}Identity")
        assert identity is not None
        self.assertEqual(identity.get("Name"), DEFAULT_IDENTITY)
        # Publisher stays so the package family hash is unchanged and predictable.
        self.assertEqual(identity.get("Publisher"), "CN=AE73154B-7136-4580-AC07-F58AB0FA8E9C")
        self.assertEqual(identity.get("Version"), "2.16.2.0")
        self.assertEqual(summary["version"], "2.16.2.0")

    def test_publisher_override(self) -> None:
        self._rewrite(publisher="CN=raycast-zh")
        identity = self._root().find(f"{{{APPX_NS}}}Identity")
        assert identity is not None
        self.assertEqual(identity.get("Publisher"), "CN=raycast-zh")

    def test_display_name_is_replaced(self) -> None:
        self._rewrite()
        root = self._root()
        properties = root.find(f"{{{APPX_NS}}}Properties")
        assert properties is not None
        self.assertEqual(properties.find(f"{{{APPX_NS}}}DisplayName").text, DEFAULT_DISPLAY_NAME)
        self.assertIn("unofficial", properties.find(f"{{{APPX_NS}}}PublisherDisplayName").text)
        self.assertNotIn("Raycast Technologies", self.target.read_text(encoding="utf-8"))

    def test_package_integrity_is_removed(self) -> None:
        summary = self._rewrite()
        self.assertTrue(summary["removed_integrity"])
        text = self.target.read_text(encoding="utf-8")
        self.assertNotIn("PackageIntegrity", text)
        self.assertNotIn("Enforcement", text)

    def test_protocols_get_a_zh_suffix_by_default(self) -> None:
        summary = self._rewrite()
        self.assertEqual(summary["protocols_before"], ["com.raycast", "raycast"])
        self.assertEqual(summary["protocols_after"], ["com.raycast-zh", "raycast-zh"])
        text = self.target.read_text(encoding="utf-8")
        self.assertIn('Name="raycast-zh"', text)
        self.assertIn('Name="com.raycast-zh"', text)

    def test_takeover_keeps_original_protocols(self) -> None:
        summary = self._rewrite(takeover_protocols=True)
        self.assertEqual(summary["protocols_after"], ["com.raycast", "raycast"])
        self.assertEqual(summary["protocols_before"], summary["protocols_after"])

    def test_com_and_toast_extensions_are_dropped(self) -> None:
        summary = self._rewrite()
        self.assertIn("windows.comServer", summary["dropped_extensions"])
        self.assertIn("windows.toastNotificationActivation", summary["dropped_extensions"])
        text = self.target.read_text(encoding="utf-8")
        # The CLSID belongs to the Store package; a second package claiming it
        # breaks activation for both.
        self.assertNotIn("FA056661-34FB-4D21-9AB0-42D0DEE49759", text)
        self.assertNotIn("ComServer", text)

    def test_full_trust_helper_survives(self) -> None:
        self._rewrite()
        self.assertIn("windows.fullTrustProcess", self.target.read_text(encoding="utf-8"))

    def test_ignorable_namespaces_only_lists_declared_prefixes(self) -> None:
        """Regression: the validator rejects an undeclared prefix (0x80080204).

        ElementTree drops xmlns declarations for prefixes it does not use, so a
        stale ``IgnorableNamespaces="... uap6 ..."`` makes Add-AppxPackage fail
        with "the manifest does not declare the XML prefix".
        """
        self._rewrite()
        text = self.target.read_text(encoding="utf-8")
        root_tag = re.search(r"<Package\b[^>]*>", text)
        assert root_tag is not None
        declared = set(re.findall(r"xmlns:([A-Za-z0-9]+)=", root_tag.group(0)))
        ignorable = re.search(r'IgnorableNamespaces="([^"]*)"', root_tag.group(0))
        if ignorable:
            for prefix in ignorable.group(1).split():
                self.assertIn(prefix, declared, f"{prefix} is listed as ignorable but not declared")

    def test_capabilities_are_preserved(self) -> None:
        self._rewrite()
        text = self.target.read_text(encoding="utf-8")
        self.assertIn('Name="allowElevation"', text)
        self.assertIn('Name="runFullTrust"', text)
        self.assertIn('Name="internetClient"', text)

    def test_foreign_package_is_rejected(self) -> None:
        self.source.write_text(
            MANIFEST.replace('Name="Raycast.Raycast"', 'Name="Someone.Else"'), encoding="utf-8"
        )
        with self.assertRaises(RaycastPatchError):
            self._rewrite()

    def test_missing_identity_is_rejected(self) -> None:
        self.source.write_text("<Package></Package>", encoding="utf-8")
        with self.assertRaises(RaycastPatchError):
            self._rewrite()

    def test_missing_manifest_is_rejected(self) -> None:
        self.source.unlink()
        with self.assertRaises(RaycastPatchError):
            self._rewrite()

    def test_output_is_valid_xml(self) -> None:
        self._rewrite()
        ET.parse(self.target)  # raises on malformed output


class MarkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.target_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _opts(self, **kwargs) -> RepackOptions:
        defaults = dict(app_path=None, locale_dir=Path("locales/zh-CN"), target_dir=self.target_dir)
        defaults.update(kwargs)
        return RepackOptions(**defaults)

    def _summary(self, protocols=("com.raycast-zh", "raycast-zh")) -> dict:
        return {
            "version": "2.16.2.0",
            "identity_name": DEFAULT_IDENTITY,
            "publisher": "CN=AE73154B-7136-4580-AC07-F58AB0FA8E9C",
            "original_publisher": "CN=AE73154B-7136-4580-AC07-F58AB0FA8E9C",
            "removed_integrity": True,
            "protocols_before": ["com.raycast", "raycast"],
            "protocols_after": list(protocols),
            "dropped_extensions": [],
        }

    def test_roundtrip(self) -> None:
        payload = _marker_payload(
            version="2.16.2.0",
            locale="zh-CN",
            opts=self._opts(),
            summary=self._summary(),
            source_app=r"C:\Program Files\WindowsApps\Raycast.Raycast_2.16.2.0_x64__qypenmj9wpt2a",
            localized=29174,
            files_modified=156,
            registered=True,
        )
        _write_marker(self.target_dir, payload)
        loaded = read_repack_marker(self.target_dir)
        assert loaded is not None
        self.assertEqual(loaded["localizedOccurrences"], 29174)
        self.assertEqual(loaded["filesModified"], 156)
        self.assertEqual(loaded["identityName"], DEFAULT_IDENTITY)
        self.assertTrue(loaded["registered"])
        self.assertFalse(loaded["takeoverProtocols"])
        self.assertEqual(loaded["protocols"], ["com.raycast-zh", "raycast-zh"])

    def test_marker_records_manifest_affecting_flags(self) -> None:
        """The rebuild decision compares these against the CLI flags."""
        payload = _marker_payload(
            version="2.16.2.0",
            locale="zh-CN",
            opts=self._opts(takeover_protocols=True, display_name="Raycast 中文版"),
            summary=self._summary(("com.raycast", "raycast")),
            source_app="x",
            localized=1,
            files_modified=1,
        )
        self.assertTrue(payload["takeoverProtocols"])
        self.assertEqual(payload["displayName"], "Raycast 中文版")
        self.assertFalse(payload["registered"])

    def test_missing_marker_returns_none(self) -> None:
        self.assertIsNone(read_repack_marker(self.target_dir))

    def test_corrupt_marker_returns_none(self) -> None:
        marker = self.target_dir / "Raycast" / ".raycast-zh-repack.json"
        marker.parent.mkdir(parents=True)
        marker.write_text("{not json", encoding="utf-8")
        self.assertIsNone(read_repack_marker(self.target_dir))

    def test_marker_is_json_serializable(self) -> None:
        payload = _marker_payload(
            version="2.16.2.0",
            locale="zh-CN",
            opts=self._opts(),
            summary=self._summary(),
            source_app="x",
            localized=1,
            files_modified=1,
        )
        json.dumps(payload, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
