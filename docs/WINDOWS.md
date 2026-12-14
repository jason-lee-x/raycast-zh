# raycast-zh on Windows

In-place Simplified Chinese localization for **Raycast for Windows** (MSIX build from the Microsoft Store / WinGet).

This is the Windows port of the macOS patcher. The localization engine is identical — the same `locales/zh-CN` dictionary, the same Acorn-based AST rewriter — but everything around it (installation layout, permissions, backups) is different, because a Windows app is not a signed `.app` bundle.

---

## Why it works at all

Raycast 2.0 uses one React + TypeScript frontend and one Node backend on **both** platforms; only the native shell differs (Swift/AppKit on macOS, C#/.NET 8 + WPF on Windows). The Windows package therefore contains the same Vite-built bundles:

```
C:\Program Files\WindowsApps\Raycast.Raycast_<version>_<arch>__<hash>\
├── AppxManifest.xml          ← version, package family, protocol registrations
└── Raycast\
    ├── frontend\*.js         ← the React UI (what gets localized)
    ├── backend\index.mjs     ← the Node backend (what gets localized)
    └── *.dll / node.exe ...  ← untouched
```

Measured on `2.16.2.0` (x64): 260 JS bundles scanned, **156 files modified, 29,174 strings localized**, with AST isomorphism and `node --check` syntax verification on every rewritten file.

## What is different from macOS

| | macOS | Windows |
|---|---|---|
| Install location | `/Applications/Raycast.app` | `C:\Program Files\WindowsApps\Raycast.Raycast_*` |
| Write access | user-writable | `TrustedInstaller`-owned, read-only for users |
| Code signature | re-signed inside-out after patching (`codesign`) | **nothing to re-sign** — `AppxBlockMap.xml` is only verified during install/update |
| URL schemes | 4 (`raycast`, `raycast-x`, `com.raycast`, `com.raycast-x`) | 2 (`raycast`, `com.raycast`) |
| Backup | whole `.app` bundle | only the files that get rewritten (~34 MB) |
| Updates | must rebuild the copy after each Raycast update | Store/App Installer updates overwrite the patched files |

## Requirements

- Windows 10 or 11, x64 or ARM64
- Raycast for Windows installed (`winget install --id 9PFXXSHC64H3 --source msstore`)
- Node.js 18+ on `PATH` (the AST patcher)
- Python 3.9+ on `PATH`
- An **elevated** PowerShell for the actual patch

## Usage

All commands are run from the repository root.

```powershell
# 1. Inspect: version, package family, protocols, running state, write access, backup
.\scripts\install.ps1 -CheckOnly
#    or: py -3 scripts\cli.py check

# 2. Preview without touching disk (safe while Raycast is running)
.\scripts\install.ps1 -DryRun

# 3. Quit Raycast completely (tray icon included), then patch in place
.\scripts\install.ps1 -Elevate

# 4. Roll back to the original files
.\scripts\install.ps1 -Elevate -Restore
```

`-Elevate` relaunches the script with an Administrator token (one UAC prompt). The elevated run passes `--take-ownership`, which runs `takeown` + `icacls` on three folders only — `Raycast\`, `Raycast\frontend\`, `Raycast\backend\` — and grants the current user write access. Nothing else in the package is touched.

Equivalent raw commands:

```powershell
py -3 scripts\cli.py patch --take-ownership      # elevated
py -3 scripts\cli.py patch --dry-run
py -3 scripts\cli.py restore --dry-run
py -3 scripts\cli.py check --json
```

Useful options: `--app <package dir>` to target a specific install (e.g. a throwaway copy), `--backup-dir <dir>` to move the backup root (default `%LOCALAPPDATA%\raycast-zh\backups`), `--force` to re-apply, `--allow-unsupported-version` for a Raycast build that is not in `manifest.json`.

## What the patcher does, step by step

1. Resolve the package directory (registry `AppModel\Repository\Packages`, since `WindowsApps` cannot be enumerated by a normal user).
2. Read `AppxManifest.xml` for the version and the `raycast` / `com.raycast` protocol registrations.
3. Refuse to run if the version is unsupported or Raycast is running.
4. Dry-run the AST patcher to get the exact list of files that will change.
5. Copy **only those files** into the backup slot with per-file SHA-256.
6. Rewrite the bundles (`tmp` file + atomic rename per file).
7. Write `Raycast\.raycast-zh-patch.json`.
8. Re-run the AST patcher in dry-run: it must now report **0** matches. If anything still matches, the patch is rolled back from the backup automatically.

## Risks you should know about

- **Store updates revert the patch.** Raycast for Windows auto-updates; a new version replaces the bundles. Run `check`, then `patch --force` again after each update. The old backup is kept per version, so nothing is lost.
- **ACL changes persist.** `--take-ownership` leaves your user with write access to the three resource folders. Reinstalling Raycast restores the original ACLs.
- **`AppxBlockMap.xml` no longer matches the files on disk.** Windows does not verify it at launch, but Store *Repair*/*Reset* will re-download the package and discard the patch.
- **The WPF shell stays English.** Tray menu, native context menus and native dialogs live in `Raycast.dll`; localizing those would require decompiling and re-signing the .NET assembly. Not attempted.
- **WebView2 caches compiled JS.** If the UI still shows English after patching, close Raycast fully and clear `%LOCALAPPDATA%\Raycast\` cache, or just restart the app.

## Recovery

The patch is file-level and reversible:

```powershell
py -3 scripts\cli.py restore --take-ownership   # from an elevated shell
```

If no backup exists (e.g. the backup folder was deleted), reinstall Raycast from the Microsoft Store — that always yields a pristine package:

```powershell
winget install --id 9PFXXSHC64H3 --source msstore --force
```

## Extending the dictionary

The dictionary is shared with the macOS build, so improvements benefit both. Windows-only strings (tray menu, window-management settings, game search) are not all covered yet. To find gaps:

```powershell
py -3 scripts\cli.py patch --dry-run --json > dry-run.json
```

Then inspect the English strings that remain in `Raycast\frontend\*.js` and add them to `locales/zh-CN/static.json` (`core` for high-confidence UI text, `extended` for the rest) or `templates.json` for template literals.
