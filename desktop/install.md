# AI Team OS desktop installation

[简体中文](install.zh-CN.md) · [Release downloads](https://github.com/CronusL-1141/AI-company/releases)

Desktop builds are candidates until a release lists all five installers, `desktop-candidate.json` and `SHA256SUMS`. Use the release notes to check the operating systems that passed native testing. For releases without desktop installers, use the [existing installation paths](../docs/installation.md#choose-an-installation-path).

## Pick the download

Select the package with your version in place of `X.Y.Z`. The application bundles CPython 3.12, the Python packages and the Dashboard. Install Claude Code or Codex separately if you plan to use that host.

| System | File ending | Installation |
|---|---|---|
| Apple silicon Mac | `macos-arm64.dmg` | Open the disk image, drag AI Team OS to Applications, eject the image and start the installed copy. |
| Intel Mac | `macos-x64.dmg` | Use the Intel disk image and follow the same steps. |
| Windows x64 | `windows-x64-setup.exe` | Run the current-user installer. It includes an offline WebView2 installer. |
| Debian or Ubuntu x86_64 | `linux-deb.deb` | Run `sudo apt install ./AI-Team-OS-X.Y.Z-linux-deb.deb` from the download folder. |
| Fedora x86_64 | `linux-rpm.rpm` | Run `sudo dnf install ./AI-Team-OS-X.Y.Z-linux-rpm.rpm` from the download folder. |

### System requirements

- Both **Mac** disk images require macOS 11.0 or later. The dashboard uses the system WebKit and needs [Safari 16.4 features](https://tailwindcss.com/docs/compatibility). Install the available macOS and Safari updates before opening the app. The original Big Sur WebKit is too old. [Apple lists Safari 16.4 for Big Sur](https://support.apple.com/en-us/102843).
- On **Windows**, use an x64 desktop with Microsoft Edge WebView2 Runtime. The package includes the offline Evergreen installer for computers missing the runtime. Check that your Windows version supports the current runtime and that your organization allows it to install.
- On **Linux**, use an x86_64 graphical session with glibc 2.34 or later, GTK 3 and WebKitGTK 4.1. Let `apt` or `dnf` resolve the package dependencies, including the display utilities. If any are unavailable for your distribution, use the browser installation.

Compare the SHA-256 value for the exact filename in the release. For example, use `shasum -a 256 <file>` on macOS, `Get-FileHash -Algorithm SHA256 <file>` in Windows PowerShell, or `sha256sum <file>` on Linux. This checks the downloaded bytes. Check the source and the publisher separately.

The first desktop distribution uses no commercial release identity. macOS may report an unverified developer. If you trust the source and have verified the file, follow [Apple's first-open instructions](https://support.apple.com/en-us/102445) where your device policy allows. [Windows SmartScreen](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation) may display a warning. Your organization may block installation. Linux uses the system package manager for WebKitGTK and display dependencies. If the operating system rejects a package, keep your working browser or source installation and consult the device administrator. Leave system protection enabled.

## First launch

1. Open AI Team OS. The app installs automatically and takes you to the task board. The first launch may take a minute or two. **Start at login** defaults to on only when the desktop app manages startup for the selected database. Signing in starts the local service and leaves the window closed. The app preserves your existing preference. For on-demand startup, turn off **Start at login** in Settings or pass `--no-resident` when you first run `aiteam-app desktop setup`. On-demand startup also works if your system has no user service manager.
2. If the window finds two existing databases, it shows each path, size and last modification time. Choose which one to open. Both databases stay in place. For terminal setup, review the options with `aiteam-app desktop setup --dry-run` and add `--data-dir` with the chosen directory's absolute path. If a disk holding your tasks is offline, reconnect it. The app, browser, CLI and MCP can use the same service and database. Closing the window leaves the service running.
3. Open Settings and find the package command. Use its absolute path if `aiteam-app` is missing from PATH or `aiteam` still resolves to a source installation. The installer preserves existing terminal commands.
4. Connect each host and configuration folder individually. Preview the change first. An active Claude Code plugin can conflict with the desktop connection. Choose which installation manages that profile before retrying. The original transport is preserved for an existing Codex stdio profile. On Windows, if the HTTP helper cannot be verified, keep the original configuration or connect only hooks. Restart the selected host or open a fresh session and complete any host trust prompts.

If the database already has a registered startup source, the app connects to it. A stopped on-demand service starts from that registered installation. A paused service waits for you to start it, and a managed service uses its original manager. If the app finds an enabled, up-to-date host configured to start a service for this database but no source has registered, it can connect to a running service. Open that host once to register its source, or explicitly switch to the desktop app. Read any notice about an older launcher and update the installation it identifies before switching.

```sh
aiteam-app desktop status
aiteam-app desktop doctor --json
aiteam-app service resident status --json
aiteam-app adapter status --json
```

## Common operations

| Situation | Action |
|---|---|
| A profile was skipped | Reconnect an offline disk. **Forget this connection** removes only the desktop record and its recovery data. Use it only when the original profile is permanently gone. If the source checkout or Python is missing, restore it or explicitly choose **Disconnect without restoring the source registration**. Review skipped profiles before uninstalling. |
| Move a Claude Code profile | On macOS and Linux, set `CLAUDE_CONFIG_DIR` to the new location and reopen Claude Code. If an earlier candidate used absolute Hook paths, upgrade and run `aiteam-app desktop repair` while the original location is still accessible, then reopen the host before moving the folder. |
| The desktop API was paused | Run `aiteam-app service start` or choose **启动服务**. A deliberate stop keeps login startup paused until you start it again. |
| Change login startup | When the desktop app is the startup source, use Settings or `aiteam-app service resident on` / `off`. Refresh after reconnecting and check registration, process and build separately. |
| Make the desktop app the startup source | Preview `aiteam-app desktop switch --to package --dry-run`. Follow the [switching guide](maintenance.md#切换更新和恢复) to apply the change. |
| The original port is occupied | Check the address and database with `desktop status`. Resolve the conflict before retrying. Existing host connections keep the old address. |
| Start a visible host session | Use the task wall or `aiteam-app launch` explicitly. On Windows and Linux, the system terminal owns the window. If no suitable graphical terminal is available, copy the single command shown into a terminal, using PowerShell where indicated. An uncertain result may mean the window already opened. |
| A new version is available | Settings can check the public release. Download the installer yourself. Install it, open that copy once and use `aiteam-app desktop update --dry-run` to review the selection. Run `aiteam-app desktop update` when ready. If the desktop service is busy, wait for it to become idle and run `aiteam-app desktop update --finish`. Another installation can continue to provide the service after the update. Reconnect both hosts as needed. |
| An update was interrupted | Run `aiteam-app desktop repair`. Compare the installed and running builds. `aiteam-app desktop rollback` requires a compatible database schema. |
| Remove the desktop installation | Disconnect one profile in Settings or preview full removal with `aiteam-app desktop uninstall --dry-run`. The Windows uninstaller runs user-level cleanup. On macOS and Linux, run `aiteam-app desktop uninstall` before removing the application. Close processes using the files and retry from the independent installation medium to finish cleanup. |

Removing the app directly may leave user-level commands and host registrations. Use the remaining package command or reinstall the same medium to finish cleanup. Tasks, source checkouts, system Python, user-edited files and independent terminal sessions are retained.
