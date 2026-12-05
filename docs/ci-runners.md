# CI runner routing

Portable CI uses the restored `tanvrit` pool with `[self-hosted, Linux, ARM64]`
from 2026-11-30. New portable checks verify the actual Linux/aarch64 host.
Previously the fleet used Linux X64 from 2026-11-01 and a temporary macOS ARM64
release fallback while Linux ARM64 was offline. Existing in-flight releases retain
their original workflow source; native and host-specific exceptions below remain.

Only jobs that genuinely need macOS stay on `[self-hosted, macOS, ARM64]`:
Xcode/xcodebuild, iOS/macOS signing and notarization, Kotlin/Native Apple
targets, and host-specific maintenance. The macOS notes below apply to those.

## Runner preparation

Register an Apple Silicon macOS runner in the `tanvrit` group and grant the calling
repositories access to that group. The default GitHub runner labels must include
`self-hosted`, `macOS`, and `ARM64`. Public repositories also require group access.
A workflow change cannot make an offline or inaccessible runner accept jobs.

- Install Xcode/Command Line Tools and Homebrew for the runner user. Each workflow
  continues to select its own JDK and Node versions and can select a different
  Python after the shared preparation step when its target requires one.
- `.github/actions/macos-ci-tools` provisions missing GNU command tools, Bash, jq
  and OpenSSL through Homebrew, and exports their paths. It also selects Homebrew
  `python@3.14` for the current job and later steps through `GITHUB_PATH`, supporting
  both the `bin/python3` and versioned `libexec/bin/python3` layouts. It verifies
  Python >= 3.11 and stdlib `tomllib` before declaring the runner ready. Missing
  Python is installed through the same bounded Homebrew provisioning path;
  existing packages are reused without global relinking, upgrading or system-Python changes.
  Concurrent registrations retry explicit Homebrew busy-lock errors; other install
  failures stop the job immediately.
- Docker jobs require Docker Desktop, Colima, or a configured Docker context with a
  Linux-container engine. When the engine is installed but stopped (logout, reboot,
  update, idle quit), the action starts the engine behind the active context —
  `colima start [--profile P]` for a `colima[-P]` context, otherwise Docker Desktop
  via `open -g -a Docker.app` (Colima as the fallback) — and waits up to
  `CI_DOCKER_START_TIMEOUT` seconds (default 240). It still fails before a build if
  only the CLI exists or the engine never accepts connections.
  These persistent engine launchers alone omit `RUNNER_TRACKING_ID`, so the job
  that starts a shared engine cannot kill it during orphan cleanup while another
  runner registration is using it. The preparation shell, readiness checks and
  job-owned processes retain normal tracking; each job still removes its own containers.
- Compose UI tests require the runner user to own an active console login. Start
  the runner as that user's LaunchAgent and keep the login session active. A system
  LaunchDaemon does not supply a native window server. These tests run directly on
  macOS; Linux overrides retain Xvfb where applicable.
- `.github/actions/android-sdk` reads compileSdk from the catalog or tracked module
  declarations, including `compileSdk { version = release(37) { minorApiLevel = 1 } }`.
  The explicit `compile-sdk` input and catalog values accept whole or minor API
  levels. An explicit `37.1` requires exactly `platforms;android-37.1`; `37.0`
  cannot satisfy it. Integer inputs keep their existing behavior (API37 installs
  `platforms;android-37.0`). The SHA-pinned setup action selects the host OS
  command-line tools archive.
  Android SDK paths are exported through Actions environment files.
- The existing `gradle-home` action continues to isolate caches by runner and trust
  level. Credentials, release signing, deployment gates and artifact versions are unchanged.

## Native and host-specific jobs

These jobs retain their actual target OS or explicitly selected host. They are not
silently skipped or relabelled as macOS builds:

| Repository / workflow / job | Reason |
| --- | --- |
| `platforms/artifactory / release-linux-template.yml / build-linux` | Native Linux DEB/AppImage packaging |
| `platforms/artifactory / release-windows-template.yml / build-windows` | Native Windows MSI/WiX packaging |
| `platforms/compute / agent-release.yml / build` | Preserve target-specific native build/test matrix; Mac legs retain their native architecture |
| `platforms/compute / release-desktop.yml / build` | Preserve target-specific native build/test matrix; Mac legs retain their native architecture |
| `platforms/ai / model-download-gate.yml / download-gate` | Preserve target-specific native build/test matrix; Mac legs retain their native architecture |
| `platforms/ai / release-linux.yml / build-and-publish` | Native Linux x64/arm64 packaging matrix |
| `platforms/ai / release-macos.yml / build-and-publish` | Preserve target-specific native build/test matrix; Mac legs retain their native architecture |
| `platforms/ai / release-windows.yml / build-and-publish` | Native Windows MSI and bundled Windows runtime |
| `platforms/ai / training-smoke-gate.yml / smoke` | Preserve target-specific native build/test matrix; Mac legs retain their native architecture |
| `server / fleet-control.yml / host` | Explicit operator-selected deployment host |
| `server / runner-health.yml / ping-mac-a` | Specific Mac host identity health check |
| `server / runner-health.yml / ping-mac-b` | Specific Mac host identity health check |
| `server / runner-health.yml / fleet-audit` | Explicit operator-selected host health matrix |
| `sdk / runner-health.yml / ping` | Measures the existing Linux X64 host disk, not generic CI |
| `sdk / runner-reclaim.yml / reclaim` | Linux host-specific disk maintenance; never run its /proc and root filesystem cleanup on a Mac |
| `additional/smritidb / release.yml / python-wheels` | Preserve target-specific native build/test matrix; Mac legs retain their native architecture |

## Validation and rollout

The shared preparation and compile SDK selection have executable fixture tests in
`.github/actions/`, exercised on Linux ARM64 by `selftest-macos-ci.yml`. These
isolated fixtures mock host commands; actual LaunchServices behavior is qualified
on macOS. Workflow changes are checked
with YAML parsing, actionlint and the self-hosted runner guard. Publish Artifactory
first because callers consume its shared actions and reusable workflows at `main`.
Only then publish the caller workflow changes. Existing queued runs keep the labels
from their original commit; a new commit creates runs with the new selection.

### macOS display session for Compose tests

The runner LaunchAgent must use `SessionCreate=false`. `SessionCreate=true`
creates a separate security session even under the logged-in user's GUI domain:
AWT then fails with `WindowServer is not available`. This was reproduced with
the same Java 21 display probe under two temporary LaunchAgents on 2026-10-25;
only `false` could initialize `LWCToolkit` and read the screen dimensions.

Keep the GUI login active. Back up the runner plist before changing this setting,
and reload each LaunchAgent only after its current `Runner.Worker` has exited.
Do not interrupt a build or publication to restart the service. Verify an AWT
display probe from a runner job after reloading, then retry failed UI test jobs.
Do not set tests headless or skip Compose tests to work around this host issue.

## Workspace cleanup

Shared release jobs register `tanvrit/artifactory/.github/actions/workspace-cleanup@main`
as their first step. GitHub runs the action's post step in reverse order of
registration, so artifact upload, checkout cleanup and cache post actions can
finish before the job workspace is emptied. The post step runs on success and
failure and is attempted on cancellation. The runner handles its own temporary
folder. Persistent Gradle, npm and tool caches outside the workspace are retained.

Register the same action first in standalone self-hosted jobs.

For coverage across every job on a self-hosted runner, copy `cleanup.cjs` and
the appropriate `runner-completed.sh` (Linux and macOS) or
`runner-completed.ps1` (Windows) from
[`.github/actions/workspace-cleanup`](../.github/actions/workspace-cleanup) into
a `workspace-cleanup` directory directly under each runner installation.
Use files from a reviewed commit, keep the hook outside `_work`, and make the
shell wrapper executable. The wrappers use Node 24 from the runner installation.

In the runner installation's `.env`, set
`ACTIONS_RUNNER_HOOK_JOB_COMPLETED` to the wrapper's absolute path. If a hook
already exists, invoke the wrapper from it after existing cleanup. Restart the
runner service while idle so it reads the new setting. Verify with a successful
job and a deliberately failing test job on that runner, checking that their
workspaces are empty after completion. Forced host termination can stop either
cleanup method before it runs.

See [GitHub's runner job hook documentation](https://docs.github.com/actions/how-tos/manage-runners/self-hosted-runners/run-scripts).
