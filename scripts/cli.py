#!/usr/bin/env python3
"""Command-line interface for raycast-zh.

Dispatches to the macOS implementation (``core.py``) or the Windows/MSIX
implementation (``core_win.py``) depending on the host platform.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    from core_win import (
        PatchOptions,
        RaycastPatchError,
        check_app,
        default_backup_root,
        default_locale_dir,
        patch_app,
        restore_app,
    )
    from core_win_repack import (
        DEFAULT_DISPLAY_NAME,
        DEFAULT_IDENTITY,
        RepackOptions,
        default_repack_dir,
        repack_app,
        repack_status,
        unrepack_app,
    )
else:
    from core import (
        DEFAULT_APP_PATH,
        PatchOptions,
        RaycastPatchError,
        check_app,
        default_backup_root,
        default_locale_dir,
        patch_app,
        restore_app,
    )


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    if IS_WINDOWS:
        parser.add_argument(
            "--app",
            type=Path,
            default=None,
            help="Raycast MSIX package directory (default: auto-detect the newest installed package)",
        )
    else:
        parser.add_argument(
            "--app",
            type=Path,
            default=DEFAULT_APP_PATH,
            help="Path to Raycast.app (default: /Applications/Raycast.app)",
        )
    parser.add_argument(
        "--locale-dir",
        type=Path,
        default=default_locale_dir(),
        help="Path to locale dictionary directory (default: locales/zh-CN)",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=default_backup_root(),
        help="Backup root directory (override via RAYCAST_ZH_BACKUP_DIR)",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")


def build_parser() -> argparse.ArgumentParser:
    description = (
        "AST-based Simplified Chinese localization tool for Raycast (Windows/MSIX in-place patcher)."
        if IS_WINDOWS
        else "AST-based Simplified Chinese localization & macOS 26/27 inside-out re-signing tool for Raycast."
    )
    parser = argparse.ArgumentParser(prog="raycast-zh", description=description)
    sub = parser.add_subparsers(dest="command", required=True)

    check_help = (
        "Inspect Raycast version, patch state, protocol registrations, backup, and write permissions"
        if IS_WINDOWS
        else "Inspect Raycast version, patch state, URL schemes, backup, and code signature"
    )
    p_check = sub.add_parser("check", help=check_help)
    _add_common_args(p_check)

    patch_help = (
        "Back up the affected bundle files and apply zh-CN localization in place"
        if IS_WINDOWS
        else "Back up, apply zh-CN AST localization, and re-sign Raycast"
    )
    p_patch = sub.add_parser("patch", help=patch_help)
    _add_common_args(p_patch)

    if IS_WINDOWS:
        p_patch.add_argument(
            "--take-ownership",
            action="store_true",
            help=(
                "Deprecated, accepted for compatibility: the patcher no longer changes ACLs "
                "(MSIX access filters make ownership changes useless; writes are handed to SYSTEM instead)"
            ),
        )
    else:
        p_patch.add_argument(
            "--sign",
            default=None,
            help="Signing identity: '-' (default ad-hoc), 'auto' (detect local cert), or exact certificate name (env: RAYCAST_ZH_SIGN_IDENTITY)",
        )
        p_patch.add_argument(
            "--output",
            type=Path,
            default=None,
            help="Write localized copy to a separate .app path without modifying --app",
        )
        p_patch.add_argument(
            "--bundle-id",
            default=None,
            help="Override CFBundleIdentifier (preserving all 4 official CFBundleURLTypes schemes for deep links and browser OAuth callbacks while stripping document/service registrations) for isolated side-by-side copies",
        )
        p_patch.add_argument(
            "--profile-dir",
            type=Path,
            default=None,
            help="Prepare an isolated profile HOME directory and safely symlink real user ~/Applications into it",
        )
        p_patch.add_argument(
            "--disable-updater",
            action="store_true",
            help="Remove Updater/UpdaterDaemon/LaunchAgents before re-signing to prevent silent overwrites",
        )

    p_patch.add_argument(
        "--allow-unsupported-version",
        action="store_true",
        help="Allow AST patching on Raycast versions not listed in manifest.json",
    )
    p_patch.add_argument("--dry-run", action="store_true", help="Simulate the AST patch without modifying any file")
    p_patch.add_argument("--force", action="store_true", help="Re-apply the patch even if it is already applied")

    restore_help = (
        "Restore the original bundle files from the pre-patch backup"
        if IS_WINDOWS
        else "Losslessly restore the original backed-up Raycast.app"
    )
    p_restore = sub.add_parser("restore", help=restore_help)
    _add_common_args(p_restore)
    p_restore.add_argument("--dry-run", action="store_true", help="Verify backup and preview restore without modifying files")

    if IS_WINDOWS:
        p_repack = sub.add_parser(
            "repack",
            help=(
                "Build a separate localized copy of Raycast as its own MSIX package "
                "(in-place patching is blocked by the MSIX access filter)"
            ),
        )
        _add_common_args(p_repack)
        p_repack.add_argument(
            "--target-dir",
            type=Path,
            default=default_repack_dir(),
            help=f"Where to build the localized copy (default: {default_repack_dir()})",
        )
        p_repack.add_argument(
            "--identity",
            default=DEFAULT_IDENTITY,
            help=f"Package identity for the copy (default: {DEFAULT_IDENTITY})",
        )
        p_repack.add_argument(
            "--display-name",
            default=DEFAULT_DISPLAY_NAME,
            help=f"Name shown in the Start menu (default: {DEFAULT_DISPLAY_NAME})",
        )
        p_repack.add_argument(
            "--publisher",
            default=None,
            help="Override the manifest Publisher (default: keep the original DN)",
        )
        p_repack.add_argument(
            "--takeover-protocols",
            action="store_true",
            help=(
                "Register raycast:// and com.raycast instead of the -zh variants, so deep links "
                "and extension OAuth callbacks reach the localized copy instead of the Store build"
            ),
        )
        p_repack.add_argument(
            "--disable-updater",
            action="store_true",
            help="Neutralize the bundled Store-update script so it cannot reinstall the English build",
        )
        p_repack.add_argument(
            "--no-register",
            action="store_true",
            help="Build the folder but do not register the package",
        )
        p_repack.add_argument(
            "--allow-unsupported-version",
            action="store_true",
            help="Allow repacking a Raycast version not listed in manifest.json",
        )
        p_repack.add_argument("--dry-run", action="store_true", help="Report what would be localized, change nothing")
        p_repack.add_argument("--force", action="store_true", help="Rebuild the copy from the source package")

        p_unrepack = sub.add_parser("unrepack", help="Remove the repacked package registration")
        p_unrepack.add_argument("--identity", default=DEFAULT_IDENTITY, help="Package identity to remove")
        p_unrepack.add_argument("--target-dir", type=Path, default=default_repack_dir(), help="Folder holding the copy")
        p_unrepack.add_argument("--purge", action="store_true", help="Also delete the copied folder")
        p_unrepack.add_argument("--json", action="store_true", help="Emit structured JSON output")

    return parser


def _print_check_macos(status: object) -> None:
    data = dataclasses.asdict(status)
    print(f"App:            {data['app_path']}")
    print(f"Version:        {data['version']} ({'supported' if data['version_supported'] else 'unsupported'})")
    print(f"Architecture:   {data['architecture']}")
    print(f"Bundle ID:      {data['bundle_id']}")
    print(f"Running:        {'yes' if data['is_running'] else 'no'}")
    print(f"Patch State:    {data['patch_state']}")
    print(f"Signature:      {'valid' if data['signature_valid'] else 'INVALID'}")
    if data["signature_authorities"]:
        print(f"Authority:      {', '.join(data['signature_authorities'])}")
    if data["team_identifier"]:
        print(f"Team ID:        {data['team_identifier']}")
    if data["signature_error"]:
        print(f"Signature Err:  {data['signature_error']}")
    if data["url_schemes_complete"]:
        print(f"URL Schemes:    complete ({', '.join(data['url_schemes'])})")
    else:
        found = ", ".join(data["url_schemes"]) if data["url_schemes"] else "(none)"
        missing = ", ".join(data["missing_url_schemes"])
        print(f"URL Schemes:    INCOMPLETE (missing: {missing}; found: {found})")
    print(f"Nested Targets: {len(data['nested_code_targets'])}")
    print(f"Backup:         {'complete' if data['backup_complete'] else 'none'} ({data['backup_dir']})")
    print(f"Local Certs:    {len(data['available_identities'])} detected")


def _print_check_windows(status: object) -> None:
    data = dataclasses.asdict(status)
    print(f"App:            {data['app_path']}")
    print(f"Package:        {data['package_family']}")
    print(f"Version:        {data['version']} ({'supported' if data['version_supported'] else 'unsupported'})")
    print(f"Architecture:   {data['architecture']}")
    print(f"Executable:     {data['executable']}")
    print(f"Frontend JS:    {data['frontend_files']} files")
    running = "yes ({})".format(", ".join(data["running_processes"])) if data["is_running"] else "no"
    print(f"Running:        {running}")
    print(f"Patch State:    {data['patch_state']}")
    if data["url_schemes_complete"]:
        print(f"Protocols:      complete ({', '.join(data['url_schemes'])})")
    else:
        found = ", ".join(data["url_schemes"]) if data["url_schemes"] else "(none)"
        missing = ", ".join(data["missing_url_schemes"])
        print(f"Protocols:      INCOMPLETE (missing: {missing}; found: {found})")
    print(f"Writable:       {'yes' if data['writable'] else 'no (needs elevated shell + --take-ownership)'}")
    print(f"Elevated:       {'yes' if data['elevated'] else 'no'}")
    backup_state = "complete" if data["backup_complete"] else ("incomplete" if data["backup_exists"] else "none")
    count = f", {data['backup_file_count']} files" if data["backup_file_count"] else ""
    print(f"Backup:         {backup_state} ({data['backup_dir']}{count})")
    print(f"Marker:         {data['patch_marker']}")
    if data["patch_metadata"]:
        print(f"Patched At:     {data['patch_metadata'].get('patchedAt', 'unknown')}")


def _print_patch_macos(result: object) -> None:
    data = dataclasses.asdict(result)
    profile = data.get("profile_setup")
    if data["already_patched"] and not data["dry_run"]:
        print(f"Already localized ({data['version']}): {data['target_app']} (use --force to re-apply from backup).")
        if data.get("url_schemes"):
            print(f"URL Schemes:    {', '.join(data['url_schemes'])}")
        if profile:
            print(
                f"Profile Apps:   {profile['applications_link_status']} "
                f"({profile['applications_link']} -> {profile['applications_target']})"
            )
        return
    prefix = "[dry-run] " if data["dry_run"] else ""
    ast_info = data["ast_summary"]
    print(f"{prefix}Mode:           {data['mode']}")
    print(f"{prefix}Target:         {data['target_app']}")
    print(f"{prefix}Version:        {data['version']}")
    print(f"{prefix}Localized:      {ast_info.get('totalLocalizedOccurrences', 0)} UI strings across {ast_info.get('filesModified', 0)} files")
    print(f"{prefix}AST Verified:   {ast_info.get('astVerified', 0)}/{ast_info.get('filesModified', 0)} (syntax checked: {ast_info.get('syntaxChecked', 0)})")
    print(f"{prefix}Signing Plan:   {data['sign_plan']['display_label']} ({data['nested_targets_signed']} nested targets + main app)")
    if data.get("url_schemes"):
        print(f"{prefix}URL Schemes:    {', '.join(data['url_schemes'])}")
    if data["backup_dir"]:
        print(f"{prefix}Backup:         {data['backup_dir']}")
    if profile:
        print(
            f"{prefix}Profile Apps:   {profile['applications_link_status']} "
            f"({profile['applications_link']} -> {profile['applications_target']})"
        )


def _print_patch_windows(result: object) -> None:
    data = dataclasses.asdict(result)
    if data["already_patched"] and not data["dry_run"]:
        print(f"Already localized ({data['version']}): {data['target_app']} (use --force to re-apply).")
        if data["backup_dir"]:
            print(f"Backup:         {data['backup_dir']}")
        return
    prefix = "[dry-run] " if data["dry_run"] else ""
    print(f"{prefix}Mode:           {data['mode']}")
    print(f"{prefix}Target:         {data['target_app']}")
    print(f"{prefix}Version:        {data['version']}")
    print(f"{prefix}Localized:      {data['localized_occurrences']} UI strings across {data['files_modified']} files")
    print(f"{prefix}AST Verified:   {data['ast_verified']}/{data['files_modified']} (syntax checked: {data['syntax_checked']})")
    print(f"{prefix}Payload:        {data['total_modified_bytes'] / (1024 * 1024):.1f} MB")
    if data.get("url_schemes"):
        print(f"{prefix}Protocols:      {', '.join(data['url_schemes'])}")
    if data["backup_dir"]:
        print(f"{prefix}Backup:         {data['backup_dir']}")
    print(f"{prefix}Marker:         {data['patch_marker']}")
    if not data["dry_run"]:
        print(f"{prefix}Rollback:       raycast-zh restore")


def _print_restore_macos(result: object) -> None:
    data = dataclasses.asdict(result)
    prefix = "[dry-run] " if data["dry_run"] else ""
    print(f"{prefix}Restored:       {data['target_app']} ({data['version']})")
    print(f"{prefix}Signature:      {'valid' if data['signature_valid'] else 'INVALID'}")
    print(f"{prefix}Backup Used:    {data['backup_dir']}")
    if data["archived_backup_dir"]:
        print(f"{prefix}Archived To:    {data['archived_backup_dir']}")


def _print_restore_windows(result: object) -> None:
    data = dataclasses.asdict(result)
    prefix = "[dry-run] " if data["dry_run"] else ""
    print(f"{prefix}Restored:       {data['target_app']} ({data['version']})")
    print(f"{prefix}Files:          {data['files_restored']}")
    print(f"{prefix}Backup Used:    {data['backup_dir']}")
    if data["archived_backup_dir"]:
        print(f"{prefix}Archived To:    {data['archived_backup_dir']}")


print_check = _print_check_windows if IS_WINDOWS else _print_check_macos
print_patch = _print_patch_windows if IS_WINDOWS else _print_patch_macos
print_restore = _print_restore_windows if IS_WINDOWS else _print_restore_macos


def _print_repack(result: object) -> None:
    data = dataclasses.asdict(result)
    if data["already_built"]:
        state = "registered" if data["registered"] else "built, not registered"
        print(f"Already repacked ({data['version']}): {data['target_dir']} - {state}. Use --force to rebuild.")
        return
    prefix = "[dry-run] " if data["dry_run"] else ""
    print(f"{prefix}Mode:           repack")
    print(f"{prefix}Source:         {data['source_app']}")
    print(f"{prefix}Target:         {data['target_dir']}")
    print(f"{prefix}Version:        {data['version']}")
    print(f"{prefix}Identity:       {data['identity_name']}")
    if data["files_copied"]:
        print(f"{prefix}Payload:        {data['files_copied']} files copied")
    print(f"{prefix}Localized:      {data['localized_occurrences']} UI strings across {data['files_modified']} files")
    if data["protocols"]:
        print(f"{prefix}Protocols:      {', '.join(data['protocols'])}")
    print(f"{prefix}Registered:     {'yes' if data['registered'] else 'no'}")
    if data["package_family_name"]:
        print(f"{prefix}Launch:         shell:AppsFolder\\{data['package_family_name']}!Raycast")
    if not data["dry_run"]:
        print(f"{prefix}Manifest:       {data['manifest_path']}")
        print(f"{prefix}Uninstall:      raycast-zh unrepack --purge")


def _print_unrepack(result: dict) -> None:
    prefix = "[dry-run] " if result["dry_run"] else ""
    state = "registered" if result["was_registered"] else "not registered"
    print(f"{prefix}Identity:       {result['identity_name']} ({state})")
    if result["removed"]:
        print(f"{prefix}Removed:        package registration")
    if result["purged"]:
        print(f"{prefix}Purged:         {result['target_dir']}")
    if not result["dry_run"] and not result["removed"] and not result["purged"]:
        print(f"{prefix}Nothing to do.")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            status = check_app(args.app, args.locale_dir, args.backup_dir)
            if args.json:
                print(json.dumps(dataclasses.asdict(status), ensure_ascii=False, indent=2))
            else:
                print_check(status)
                if IS_WINDOWS:
                    info = repack_status(DEFAULT_IDENTITY, default_repack_dir())
                    state = "registered" if info.registered else ("built, not registered" if info.target_exists else "none")
                    print(f"Repack:         {state} ({info.identity_name})")
            return 0

        if args.command == "patch":
            if IS_WINDOWS:
                opts = PatchOptions(
                    app_path=args.app,
                    locale_dir=args.locale_dir,
                    backup_root=args.backup_dir,
                    dry_run=args.dry_run,
                    force=args.force,
                    allow_unsupported_version=args.allow_unsupported_version,
                    take_ownership=args.take_ownership,
                )
            else:
                opts = PatchOptions(
                    app_path=args.app,
                    locale_dir=args.locale_dir,
                    backup_root=args.backup_dir,
                    sign_arg=args.sign,
                    output_app=args.output,
                    bundle_id=args.bundle_id,
                    profile_dir=args.profile_dir,
                    disable_updater=args.disable_updater,
                    allow_unsupported_version=args.allow_unsupported_version,
                    dry_run=args.dry_run,
                    force=args.force,
                )
            result = patch_app(opts)
            if args.json:
                print(json.dumps(dataclasses.asdict(result), ensure_ascii=False, indent=2))
            else:
                print_patch(result)
            return 0

        if args.command == "restore":
            result = restore_app(args.app, args.backup_dir, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(dataclasses.asdict(result), ensure_ascii=False, indent=2))
            else:
                print_restore(result)
            return 0

        if args.command == "repack":
            opts = RepackOptions(
                app_path=args.app,
                locale_dir=args.locale_dir,
                target_dir=args.target_dir,
                identity_name=args.identity,
                publisher=args.publisher,
                display_name=args.display_name,
                takeover_protocols=args.takeover_protocols,
                disable_updater=args.disable_updater,
                register=not args.no_register,
                dry_run=args.dry_run,
                force=args.force,
                allow_unsupported_version=args.allow_unsupported_version,
            )
            result = repack_app(opts)
            if args.json:
                print(json.dumps(dataclasses.asdict(result), ensure_ascii=False, indent=2))
            else:
                _print_repack(result)
            return 0

        if args.command == "unrepack":
            outcome = unrepack_app(
                args.identity, args.target_dir, purge=args.purge, dry_run=False
            )
            if args.json:
                print(json.dumps(outcome, ensure_ascii=False, indent=2))
            else:
                _print_unrepack(outcome)
            return 0

        parser.error(f"Unknown command: {args.command}")
        return 2
    except RaycastPatchError as err:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(err)}, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
            print(f"Error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
