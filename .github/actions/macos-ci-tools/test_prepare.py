import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).with_name("prepare.sh")


class PrepareMacTest(unittest.TestCase):
    def run_fixture(self, **overrides):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            binary = root / "bin"
            binary.mkdir()
            fixture_sdk = root / "sdk-fixture/Library/Android/sdk"
            (fixture_sdk / "platforms").mkdir(parents=True)
            prefix = root / "prefix"
            for formula in ["bash", "coreutils", "findutils", "grep", "gh", "jq", "openssl@3", "python@3.14"]:
                (prefix / formula / "libexec/gnubin").mkdir(parents=True)
                (prefix / formula / "bin").mkdir()
            python_dir = prefix / "python@3.14" / overrides.pop("TEST_PYTHON_LAYOUT", "libexec/bin")
            python_dir.mkdir(parents=True, exist_ok=True)
            # Execute the action's actual Python probe with controlled interpreter facts.
            # Keep this fixture runnable even on the old Python used by the failing runner.
            python_probe = r"""
import builtins, os, pathlib, sys, types
with (pathlib.Path(os.environ["FIXTURE"]) / "python-calls").open("a") as trace:
    trace.write("qualified\n")
sys.version_info = (3, 10) if os.environ.get("TEST_PYTHON_MODE") == "old" else (3, 14)
sys.version = ".".join(map(str, sys.version_info)) + " fixture"
sys.modules["tomllib"] = types.ModuleType("tomllib")
original_import = builtins.__import__
def import_module(name, *args, **kwargs):
    if name == "tomllib" and os.environ.get("TEST_PYTHON_MODE") == "missing-tomllib":
        raise ImportError("Fixture interpreter lacks tomllib")
    return original_import(name, *args, **kwargs)
builtins.__import__ = import_module
exec(compile(sys.stdin.read(), "<action-python-probe>", "exec"))
"""
            python_launcher = "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -c " + shlex.quote(python_probe) + ' "$@"\n'
            (root / "python-fixture").write_text(python_launcher)
            if overrides.get("TEST_MISSING") != "python@3.14" and overrides.get("TEST_PYTHON_MODE") != "missing-binary":
                (python_dir / "python3").write_text(python_launcher)
                (python_dir / "python3").chmod(0o755)
            if overrides.get("TEST_MISSING") != "gh":
                github_cli = prefix / "gh/bin/gh"
                github_cli.write_text("#!/bin/sh\nexit 0\n")
                github_cli.chmod(0o755)
            scripts = {
                "uname": '#!/bin/sh\nif [ "$1" = -s ]; then echo "${TEST_OS:-Darwin}"; else echo arm64; fi\n',
                "brew": r"""#!/bin/sh
echo "$*" >> "$FIXTURE/brew-calls"
case "$1" in
  list) [ "$3" != "${TEST_MISSING:-}" ] || [ -f "$FIXTURE/installed-$3" ] ;;
  install)
    if [ "${TEST_BUSY:-}" = true ] &&
        { [ ! -f "$FIXTURE/busy-seen" ] || [ "${TEST_ALWAYS_BUSY:-}" = true ]; }; then
      touch "$FIXTURE/busy-seen"; echo "A brew process has already locked this package"; exit 1
    fi
    if [ "${TEST_STALE_BREW:-}" = true ] &&
        { [ ! -f "$FIXTURE/brew-updated" ] || [ "${TEST_STILL_STALE:-}" = true ]; }; then
      printf "Error: ncurses: undefined method \`compatibility_version' for #<Class:0x123>\\n"
      exit 1
    fi
    if [ "${TEST_OTHER_DSL:-}" = true ]; then
      echo "Error: ncurses: undefined method 'different_method' for #<Class:0x123>"; exit 1
    fi
    if [ "${TEST_INSTALL_FAIL:-}" = true ]; then echo "Permission denied"; exit 1; fi
    touch "$FIXTURE/installed-$2"; echo "$2" >> "$FIXTURE/installed"
    if [ "$2" = gh ]; then
      printf '#!/bin/sh\nexit 0\n' > "$FIXTURE/prefix/gh/bin/gh"
      chmod 755 "$FIXTURE/prefix/gh/bin/gh"
    elif [ "$2" = python@3.14 ]; then
      cp "$FIXTURE/python-fixture" "$FIXTURE_PYTHON_DIR/python3"
      chmod 755 "$FIXTURE_PYTHON_DIR/python3"
    fi ;;
  update)
    if [ "${TEST_UPDATE_FAIL:-}" = true ]; then echo "Synthetic Homebrew update failed"; exit 1; fi
    touch "$FIXTURE/brew-updated" ;;
  --prefix) echo "$FIXTURE/prefix/$2" ;;
  *) exit 2 ;;
esac
""",
                "docker": '#!/bin/sh\nif [ "$1" = context ]; then echo "${TEST_DOCKER_CONTEXT:-desktop-linux}"; exit 0; fi\nif [ "${TEST_DOCKER_FAIL:-}" = true ] && [ ! -f "$FIXTURE/engine-started" ]; then exit 1; fi\nif [ "$2" = --format ]; then echo "${TEST_DOCKER_OS:-linux}"; fi\n',
                "open": '#!/bin/sh\necho "$@" >> "$FIXTURE/started"\n[ "${TEST_ENGINE_NEVER_STARTS:-}" = true ] || touch "$FIXTURE/engine-started"\n',
                "sleep": "#!/bin/sh\nexit 0\n",
                "python3": '#!/bin/sh\necho old >> "$FIXTURE/python-calls"\nexit 89\n',
                "native-stat": '#!/bin/sh\n[ "$1" = -f ] && [ "$2" = %Su ] && [ "$3" = /dev/console ] || exit 2\nif [ "${TEST_CONSOLE_OWNER:-other}" = current ]; then id -un; else echo fixture-other-user; fi\n',
                "launchctl": '#!/bin/sh\n[ "${TEST_GUI_SESSION:-false}" = true ]\n',
            }
            for tool in ["sha256sum", "timeout", "jq", "openssl"]:
                scripts[tool] = "#!/bin/sh\nexit 0\n"
            if overrides.pop("TEST_COLIMA", "") == "true":
                scripts["colima"] = '#!/bin/sh\necho "colima $*" >> "$FIXTURE/started"\n[ "${TEST_ENGINE_NEVER_STARTS:-}" = true ] || touch "$FIXTURE/engine-started"\n'
            applications = root / "Applications"
            applications.mkdir()
            if overrides.pop("TEST_DOCKER_DESKTOP", "") == "true":
                (applications / "Docker.app").mkdir()
            for name, text in scripts.items():
                if name in ("open", "colima", "docker"):
                    trace = 'printf "%s|%s|%s\\n" "' + name + '" "${RUNNER_TRACKING_ID-absent}" "$TEST_SHARED_CONTEXT" >> "$FIXTURE/process-tracking"\n'
                    if name in ("open", "colima"):
                        trace += '/bin/sh -c \'printf "%s|%s|%s\\n" "engine-child" "${RUNNER_TRACKING_ID-absent}" "$TEST_SHARED_CONTEXT" >> "$FIXTURE/process-tracking"\'\n'
                    text = text.replace("#!/bin/sh\n", "#!/bin/sh\n" + trace, 1)
                path = binary / name
                path.write_text(text)
                path.chmod(0o755)
            env = dict(os.environ, RUNNER_TEMP=directory, FIXTURE=directory, FIXTURE_PYTHON_DIR=str(python_dir), ANDROID_HOME=str(fixture_sdk), ANDROID_SDK_ROOT=str(fixture_sdk), PATH=os.pathsep.join([str(binary), "/usr/bin", "/bin"]), MACOS_CI_APPLICATION_DIRS=str(applications), GITHUB_PATH=str(root / "paths"), GITHUB_ENV=str(root / "environment"), RUNNER_TRACKING_ID="fixture-job-owned", TEST_SHARED_CONTEXT="preserved")
            env.pop("CI_REQUIRE_GITHUB_CLI", None)
            env.update(overrides)
            # Darwin's absolute stat path must not accidentally invoke Linux stat.
            # Replace only that native probe in the isolated test copy; its arguments
            # and the production console-owner/LaunchAgent decision remain intact.
            fixture_source = SCRIPT.read_text()
            self.assertEqual(fixture_source.count("/usr/bin/stat"), 1)
            fixture_script = root / "prepare-fixture.sh"
            fixture_script.write_text(fixture_source.replace("/usr/bin/stat", shlex.quote(str(binary / "native-stat"))))
            result = subprocess.run(["/bin/bash", str(fixture_script)], env=env, capture_output=True, text=True)
            files = {name: (root / name).read_text() if (root / name).exists() else "" for name in ["paths", "environment", "installed", "started", "brew-calls", "python-calls", "process-tracking"]}
            if result.returncode == 0 and overrides.get("TEST_FOLLOWUP_PYTHON") == "true":
                # Actions prepends GITHUB_PATH entries for subsequent steps, last entry first.
                following_env = dict(env, PATH=os.pathsep.join(list(reversed(files["paths"].splitlines())) + [env["PATH"]]))
                following = subprocess.run(["/bin/bash", "-c", "command -v python3; python3 - <<'PY'\nimport sys, tomllib\nassert sys.version_info >= (3, 11)\nPY"], env=following_env, capture_output=True, text=True)
                files["following-python-status"] = following.returncode
                files["following-python-path"] = following.stdout.strip()
                files["python-calls"] = (root / "python-calls").read_text() if (root / "python-calls").exists() else ""
            return result, files

    def test_selects_qualified_homebrew_python_over_an_older_path_for_this_and_following_steps(self):
        for layout in ("bin", "libexec/bin"):
            with self.subTest(layout=layout):
                result, files = self.run_fixture(TEST_PYTHON_LAYOUT=layout, TEST_FOLLOWUP_PYTHON="true")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(files["python-calls"].splitlines(), ["qualified", "qualified"])
                self.assertEqual(files["following-python-status"], 0)
                self.assertTrue(files["following-python-path"].endswith("/python@3.14/" + layout + "/python3"))
                self.assertEqual(files["installed"], "")
                self.assertIn("provides stdlib tomllib", result.stdout)

    def test_installs_missing_python_through_the_existing_bounded_brew_retry(self):
        result, files = self.run_fixture(TEST_MISSING="python@3.14", TEST_BUSY="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(files["installed"].strip(), "python@3.14")
        self.assertEqual(files["brew-calls"].splitlines().count("install python@3.14"), 2)
        self.assertEqual(files["python-calls"].splitlines(), ["qualified"])
        self.assertFalse(any(call.startswith(("upgrade", "link", "unlink", "reinstall")) for call in files["brew-calls"].splitlines()))

    def test_rejects_old_missing_stdlib_or_missing_homebrew_python_without_system_fallback(self):
        for mode, message in (("old", ">= 3.11"), ("missing-tomllib", "stdlib tomllib"), ("missing-binary", "Homebrew python3")):
            with self.subTest(mode=mode):
                result, files = self.run_fixture(TEST_PYTHON_MODE=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stdout + result.stderr)
                self.assertNotIn("old", files["python-calls"].splitlines())

    def test_prepares_gnu_paths_and_reuses_the_existing_mac_sdk(self):
        result, files = self.run_fixture()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("coreutils/libexec/gnubin", files["paths"])
        self.assertIn("ANDROID_HOME=", files["environment"])
        self.assertIn("Library/Android/sdk", files["environment"])
        self.assertEqual(files["installed"], "")

    def test_installs_only_the_missing_formula(self):
        result, files = self.run_fixture(TEST_MISSING="findutils")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(files["installed"].strip(), "findutils")

    def test_installs_only_missing_gh_without_logging_credentials(self):
        token = "synthetic-github-credential-never-log"
        result, files = self.run_fixture(TEST_MISSING="gh", CI_REQUIRE_GITHUB_CLI="true", GH_TOKEN=token)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(files["installed"].strip(), "gh")
        self.assertIn("gh/bin", files["paths"])
        self.assertEqual(files["brew-calls"].splitlines().count("install gh"), 1)
        self.assertFalse(any(call.startswith(("upgrade", "update")) for call in files["brew-calls"].splitlines()))
        self.assertNotIn(token, result.stdout + result.stderr + "".join(files.values()))

    def test_reuses_installed_gh_and_adds_its_binary_to_ci_path(self):
        result, files = self.run_fixture(CI_REQUIRE_GITHUB_CLI="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("list --versions gh", files["brew-calls"].splitlines())
        self.assertIn("gh/bin", files["paths"])
        self.assertEqual(files["installed"], "")
        self.assertNotIn("install gh", files["brew-calls"].splitlines())

    def test_default_and_explicit_false_do_not_probe_or_install_github_cli(self):
        for values in ({}, {"CI_REQUIRE_GITHUB_CLI": "false"}):
            with self.subTest(values=values):
                result, files = self.run_fixture(TEST_MISSING="gh", **values)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(files["installed"], "")
                self.assertNotIn("gh/bin", files["paths"])
                self.assertFalse(any(" gh" in call for call in files["brew-calls"].splitlines()))
                for formula in ("bash", "coreutils", "findutils", "grep", "jq", "openssl@3"):
                    self.assertIn("list --versions " + formula, files["brew-calls"].splitlines())

    def test_rejects_invalid_github_cli_opt_in_before_homebrew_without_value_echo(self):
        for value in ("", "TRUE", "yes", "1", "invalid-private-canary"):
            with self.subTest(value=value):
                result, files = self.run_fixture(CI_REQUIRE_GITHUB_CLI=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(files["brew-calls"], "")
                self.assertIn("github_cli must be true or false", result.stdout + result.stderr)
                if value:
                    self.assertNotIn(value, result.stdout + result.stderr)

    def test_waits_for_a_concurrent_homebrew_install(self):
        result, files = self.run_fixture(TEST_MISSING="findutils", TEST_BUSY="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(files["installed"].strip(), "findutils")
        self.assertIn("Waiting for concurrent Homebrew", result.stdout)

    def test_does_not_retry_a_permission_failure(self):
        result, files = self.run_fixture(TEST_MISSING="findutils", TEST_INSTALL_FAIL="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Permission denied", result.stdout)
        self.assertNotIn("Waiting for concurrent Homebrew", result.stdout)
        self.assertNotIn("update", files["brew-calls"].splitlines())

    def test_updates_stale_brew_once_and_retries_the_missing_formula(self):
        result, files = self.run_fixture(TEST_MISSING="bash", TEST_STALE_BREW="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = files["brew-calls"].splitlines()
        self.assertEqual(calls.count("update"), 1)
        self.assertEqual(calls.count("install bash"), 2)
        self.assertEqual(files["installed"].strip(), "bash")
        self.assertFalse(any(call.startswith(("upgrade", "update-reset")) for call in calls))

    def test_does_not_update_again_if_the_known_dsl_error_persists(self):
        result, files = self.run_fixture(TEST_MISSING="bash", TEST_STALE_BREW="true", TEST_STILL_STALE="true")
        self.assertNotEqual(result.returncode, 0)
        calls = files["brew-calls"].splitlines()
        self.assertEqual(calls.count("update"), 1)
        self.assertEqual(calls.count("install bash"), 2)
        self.assertEqual(files["installed"], "")

    def test_a_failed_update_stops_without_retrying_the_install(self):
        result, files = self.run_fixture(TEST_MISSING="bash", TEST_STALE_BREW="true", TEST_UPDATE_FAIL="true")
        self.assertNotEqual(result.returncode, 0)
        calls = files["brew-calls"].splitlines()
        self.assertEqual(calls.count("update"), 1)
        self.assertEqual(calls.count("install bash"), 1)
        self.assertIn("Synthetic Homebrew update failed", result.stdout)

    def test_an_unrelated_undefined_method_error_is_fatal_without_updating(self):
        result, files = self.run_fixture(TEST_MISSING="bash", TEST_OTHER_DSL="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("update", files["brew-calls"].splitlines())
        self.assertEqual(files["brew-calls"].splitlines().count("install bash"), 1)

    def test_busy_install_still_recovers_before_the_stale_brew_retry(self):
        result, files = self.run_fixture(TEST_MISSING="bash", TEST_BUSY="true", TEST_STALE_BREW="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = files["brew-calls"].splitlines()
        self.assertEqual(calls.count("update"), 1)
        self.assertEqual(calls.count("install bash"), 3)
        self.assertIn("Waiting for concurrent Homebrew", result.stdout)

    def test_busy_install_keeps_its_existing_sixty_attempt_bound(self):
        result, files = self.run_fixture(TEST_MISSING="bash", TEST_BUSY="true", TEST_ALWAYS_BUSY="true")
        self.assertNotEqual(result.returncode, 0)
        calls = files["brew-calls"].splitlines()
        self.assertEqual(calls.count("install bash"), 60)
        self.assertNotIn("update", calls)
        self.assertIn("Timed out waiting for Homebrew", result.stdout)

    def test_rejects_a_non_mac_host(self):
        result, files = self.run_fixture(TEST_OS="Linux")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(files["installed"], "")

    def test_requires_a_running_docker_engine_when_requested(self):
        result, _ = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_FAIL="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker CLI alone is insufficient", result.stdout)

    def test_starts_an_installed_docker_desktop_and_waits_for_it(self):
        result, files = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_FAIL="true", TEST_DOCKER_DESKTOP="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("-g -a", files["started"])
        self.assertIn("Docker.app", files["started"])

    def test_starts_the_colima_profile_behind_the_active_context(self):
        result, files = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_FAIL="true", TEST_COLIMA="true", TEST_DOCKER_CONTEXT="colima-ci")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(files["started"].strip(), "colima start --profile ci")

    def test_starts_the_default_colima_profile(self):
        result, files = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_FAIL="true", TEST_COLIMA="true", TEST_DOCKER_CONTEXT="colima")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(files["started"].strip(), "colima start")

    def test_only_shared_engine_launchers_and_their_children_leave_job_cleanup_custody(self):
        cases = (
            {"TEST_DOCKER_DESKTOP": "true"},
            {"TEST_COLIMA": "true", "TEST_DOCKER_CONTEXT": "colima-ci"},
            {"TEST_COLIMA": "true", "TEST_DOCKER_CONTEXT": "colima"},
            {"TEST_COLIMA": "true", "TEST_DOCKER_CONTEXT": "default"},
        )
        for case in cases:
            with self.subTest(case=case):
                result, files = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_FAIL="true", **case)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rows = [line.split("|") for line in files["process-tracking"].splitlines()]
                launchers = [row for row in rows if row[0] in ("open", "colima")]
                self.assertEqual(len(launchers), 1)
                self.assertEqual(launchers[0][1:], ["absent", "preserved"])
                self.assertIn(["engine-child", "absent", "preserved"], rows)
                checks = [row for row in rows if row[0] == "docker"]
                self.assertGreaterEqual(len(checks), 3)
                self.assertTrue(all(row[1:] == ["fixture-job-owned", "preserved"] for row in checks))
                self.assertNotIn("RUNNER_TRACKING_ID", files["environment"])

    def test_fails_when_a_started_engine_never_becomes_ready(self):
        result, files = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_FAIL="true", TEST_DOCKER_DESKTOP="true", TEST_ENGINE_NEVER_STARTS="true", CI_DOCKER_START_TIMEOUT="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker.app", files["started"])
        self.assertIn("Docker CLI alone is insufficient", result.stdout)

    def test_does_not_start_an_engine_when_one_is_running(self):
        result, files = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_DESKTOP="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(files["started"], "")

    def test_requires_linux_containers(self):
        result, _ = self.run_fixture(CI_REQUIRE_DOCKER="true", TEST_DOCKER_OS="windows")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires Linux containers", result.stdout)

    def test_accepts_a_running_linux_docker_engine(self):
        result, _ = self.run_fixture(CI_REQUIRE_DOCKER="true")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refuses_gui_tests_without_a_runner_gui_session(self):
        for owner, session in (("other", "true"), ("current", "false")):
            with self.subTest(owner=owner, session=session):
                result, _ = self.run_fixture(CI_REQUIRE_GUI="true", TEST_CONSOLE_OWNER=owner, TEST_GUI_SESSION=session)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("LaunchAgent", result.stdout)

    def test_accepts_gui_tests_only_for_the_runner_console_owner_with_a_gui_session(self):
        result, _ = self.run_fixture(CI_REQUIRE_GUI="true", TEST_CONSOLE_OWNER="current", TEST_GUI_SESSION="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
