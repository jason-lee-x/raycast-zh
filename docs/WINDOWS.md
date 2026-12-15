# raycast-zh on Windows

Simplified Chinese localization for **Raycast for Windows** (MSIX build from the Microsoft Store / WinGet).

The localization engine is the macOS one: the same `locales/zh-CN` dictionary, the same Acorn-based AST rewriter. Measured on `2.16.2.0` (x64): 260 JS bundles scanned, **156 files rewritten, 29,174 strings localized**, with AST isomorphism and `node --check` syntax verification on every file.

What is *not* the same is how the localized files reach the running app. On Windows the answer is: they don't go into the installed package at all. See below.

---

## Why the payload is shared

Raycast 2.0 uses one React + TypeScript frontend and one Node backend on **both** platforms; only the native shell differs (Swift/AppKit on macOS, C#/.NET + WPF on Windows). The Windows package therefore contains the same Vite-built bundles:

```
C:\Program Files\WindowsApps\Raycast.Raycast_<version>_<arch>__<hash>\
├── AppxManifest.xml          ← identity, version, protocol registrations
└── Raycast\
    ├── frontend\*.js         ← the React UI (what gets localized)
    ├── backend\index.mjs     ← the Node backend (what gets localized)
    └── *.dll / node.exe ...  ← untouched
```

## In-place patching is impossible on 2.16.x — and that is not a permissions problem

Three independent mechanisms, each verified on `2.16.2.0` x64:

**1. The package folder carries a SYSTEM_ACCESS_FILTER_ACE.**

```
(XA;OICIID;0x1200a9;;;BU;(WIN://SYSAPPID Contains "Raycast.Raycast_qypenmj9wpt2a"))
```

When the condition is false — the caller is in `BUILTIN\Users` and carries no package identity — the access check **fails outright**, regardless of the DACL. `takeown` and `icacls` both report success and change nothing; `Get-Acl` happily shows you `FullControl`; the write is still refused. Administrators are members of `Users`, so an elevated shell is blocked identically.

**2. No other identity helps either.**

| Attempt | Result |
|---|---|
| Elevated `robocopy /B` (SeRestorePrivilege) | `ERROR 5 (0x5) Accessing Destination Directory … Access is denied` |
| Scheduled task running as `NT AUTHORITY\SYSTEM` | `Access is denied` |

SYSTEM fails because `whoami /groups` shows it is a **mandatory** member of `BUILTIN\Users` and carries no SYSAPPID claim — so the same filter ACE applies. It can write to `C:\Windows\Temp` without complaint; it cannot touch the package folder.

**3. `<uap10:PackageIntegrity><uap10:Content Enforcement="on"/></uap10:PackageIntegrity>`**

Even a successful write would be re-verified at launch against the original block map.

And a portable copy is not an escape hatch, because **Raycast requires package identity to run at all**. Started outside a package it writes:

```
%LOCALAPPDATA%\Raycast\package-identity-relaunch.txt
Detected missing package identity but could not infer package family name from install path.
```

…then exits.

## The approach that works: repack as a second package

Give Raycast a package identity it owns, over files it can write:

1. Copy the payload to `%LOCALAPPDATA%\raycast-zh\repack` (~540 MB, writable).
2. Localize it there with the shared AST patcher.
3. Rewrite `AppxManifest.xml`: new identity (`RaycastZh.Raycast`), drop the content-integrity enforcement, rename the protocols to `raycast-zh` / `com.raycast-zh`, drop the COM/toast CLSID that belongs to the Store build.
4. Register it with `Add-AppxPackage -Register` — a development package, so **no certificate and no admin rights** are needed, but Developer Mode must be on.

The Store build is left untouched, so uninstalling this copy is a complete rollback.

| | macOS | Windows (repack) |
|---|---|---|
| Target | patched in place inside `Raycast.app` | a separate package with its own identity |
| Write access | user-writable | user-writable (own copy under `%LOCALAPPDATA%`) |
| Code signature | re-signed inside-out (`codesign`) | none — development package |
| URL schemes | 4 official schemes preserved | 2, renamed to `*-zh` (see caveats) |
| Backup | whole `.app` bundle | the Store build *is* the backup |
| Updates | rebuild the copy after each Raycast update | `repack --force` after each Raycast update |
| Uninstall | restore the backup | `unrepack --purge` |

## Requirements

- Windows 10 2004+ or Windows 11, x64 or ARM64
- Raycast for Windows installed (`winget install --id 9PFXXSHC64H3 --source msstore`)
- **Developer Mode enabled** (Settings → System → For developers). Registration of a loose layout needs it.
- Node.js 18+ and Python 3.9+ on `PATH`
- ~1.1 GB free under `%LOCALAPPDATA%` (the copy plus the source package)

No administrator rights are required for `repack`.

## Usage

```powershell
# 1. Inspect the installed package (version, protocols, state, existing repack)
py -3 scripts\cli.py check

# 2. Preview the localization, change nothing
py -3 scripts\cli.py repack --dry-run

# 3. Build and register the localized copy (~90s)
py -3 scripts\cli.py repack

# 4. Launch it
explorer.exe "shell:AppsFolder\RaycastZh.Raycast_qypenmj9wpt2a!Raycast"

# 5. Remove the registration (add --purge to delete the 540 MB copy too)
py -3 scripts\cli.py unrepack --purge
```

Options:

| Flag | Effect |
|---|---|
| `--target-dir <dir>` | Build somewhere else (default `%LOCALAPPDATA%\raycast-zh\repack`) |
| `--identity <name>` | Package name (default `RaycastZh.Raycast`); the family hash comes from the publisher, so changing this yields a clean second copy |
| `--display-name <name>` | Start-menu label (default `Raycast 中文`) |
| `--publisher <DN>` | Override the manifest publisher (changes the package family hash) |
| `--takeover-protocols` | Register `raycast://` and `com.raycast` instead of the `-zh` variants |
| `--disable-updater` | Rename the bundled Store-update script so it cannot reinstall the English build |
| `--no-register` | Build the folder only |
| `--force` | Rebuild from the source package |
| `--allow-unsupported-version` | Try a Raycast build that is not in `manifest.json` |

Re-running `repack` is cheap when nothing changed: the marker file records the localized string count, the manifest-affecting flags and the registration state, so an unchanged run only re-registers (and refuses to copy 540 MB again).

## What `repack` does, step by step

1. Resolve the package directory (registry `AppModel\Repository\Packages` — `WindowsApps` cannot be enumerated by a normal user).
2. Read `AppxManifest.xml` for the version and the protocol registrations; refuse an unsupported version.
3. Dry-run the AST patcher to learn the exact file list and string count.
4. If a current build already exists, stop here (or refresh only the manifest and the registration).
5. Robocopy the payload to the target folder, excluding `AppxBlockMap.xml`, `AppxSignature.p7x`, `AppxMetadata\` and `microsoft.system.package.metadata\` — all of them describe the *original* package and would be stale.
6. Localize, then re-run the patcher in dry-run: it must report **0** matches.
7. Rewrite the manifest.
8. Write `Raycast\.raycast-zh-repack.json`.
9. Drop any previous registration (developer mode refuses same-version re-register with `0x80073CFB`), then `Add-AppxPackage -Register`.

## Caveats

- **Two Raycasts, one hotkey.** The Store build stays installed and keeps its global hotkey and its own startup entry. Run one at a time, and remove the other from Startup if the conflict annoys you.
- **Data is shared.** `FileSystemWriteVirtualization` is disabled in the manifest, so both builds read and write `%LOCALAPPDATA%\Raycast` — settings, extensions and history carry over. That also means an English and a Chinese build cannot hold *different* settings.
- **Deep links still go to the Store build.** `raycast://` and `com.raycast` remain registered by `Raycast.Raycast`; this copy registers `raycast-zh` / `com.raycast-zh`. Extension OAuth callbacks may therefore land in the English build. `--takeover-protocols` registers the original names instead, but Windows does not guarantee which of two packages wins, and it was not verifiable on the test machine — treat it as experimental.
- **The bundled updater is useless here.** `raycast_update_and_relaunch.ps1` installs the Store MSIX under its own family name; it cannot overwrite this copy, but it will keep the English build current. Use `--disable-updater` if you would rather it stop trying.
- **Store updates make the copy stale.** Run `repack --force` after a Raycast update. The marker file records which version the copy was built from.
- **The WPF shell stays English.** Tray menu, native context menus and native dialogs live in `Raycast.dll`; the package does ship `zh-Hans` satellite resources for them, so those follow the Windows display language, not this patch. The React UI has no i18n layer at all — which is why this patch exists.
- **It is an unsigned development package.** Windows will not verify it and will not update it. Re-registering after a Windows feature update may be necessary.
- **WebView2 caches compiled JS.** If the UI still looks English, close the app and clear `%LOCALAPPDATA%\Raycast\EBWebView`, or just restart it.

## Recovery

```powershell
py -3 scripts\cli.py unrepack --purge     # unregister + delete the copy
```

Or, from PowerShell directly:

```powershell
Get-AppxPackage RaycastZh.Raycast | Remove-AppxPackage
```

Nothing under `C:\Program Files\WindowsApps` was ever modified, so the Store build is always intact. If it does get into a bad state:

```powershell
winget install --id 9PFXXSHC64H3 --source msstore --force
```

## The legacy `patch` subcommand

`py -3 scripts\cli.py patch` (and `install.ps1 -Elevate`) still exist: they localize the installed package in place, with a file-level backup and a SYSTEM hand-off for the copy-back. On 2.16.x they stop at `[2/4] checking write access` with an explicit error, because of the access filter described above. They are kept for older builds that lack the filter, and as the implementation of record for what does *not* work. Use `repack`.

## Extending the dictionary

The dictionary is shared with the macOS build, so improvements benefit both. Windows-only strings (tray menu, window-management settings, game search) are not all covered yet. To find gaps:

```powershell
py -3 scripts\cli.py repack --dry-run --json > dry-run.json
```

Then inspect the English strings that remain in `Raycast\frontend\*.js` and add them to `locales/zh-CN/static.json` (`core` for high-confidence UI text, `extended` for the rest) or `templates.json` for template literals.
