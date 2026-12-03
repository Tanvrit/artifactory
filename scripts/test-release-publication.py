"""Workflow guard regressions. Synthetic inputs only; never executes a release."""

import ast
import base64
import hashlib
import json
import os
import re
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

import yaml


ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / ".github/workflows/release-android-template.yml"
PUBLIC = {
    "Verify release upload preconditions",
    "Upload to GitHub Release",
    "Mirror to Cloudflare R2",
    "Dispatch manifest update",
}
PLAY = "Upload to Google Play"
PLAY_PREFLIGHT = "Validate explicit Play upload prerequisites"
PLAY_SYMBOLS_CHECK = "Recheck the verified Play symbol ZIP and exact release bundle"
CI_RETENTION = "Retain signed Android verification artifacts"
CI_FALLBACK = "Retain private Android draft fallback"
CI_REQUIRED = "Require private Android CI retention"
CORE = {"Build APK + AAB", "Verify APK + AAB release signatures", "Rename + checksum artifacts"}


def enabled(condition, *, publication, play=False, supported=True, credentials=True,
            retained=False, signature=True, allowlist=True, archive=False, vendor=False):
    """Evaluate the boolean subset used by publication guards, with all calls forbidden."""
    values = {
        "inputs.publish_artifacts": publication,
        "inputs.upload_play_store": play,
        "inputs.retain_ci_artifacts": retained,
        "inputs.vendor_native_symbol_sidecar": "fixture/vendor.zip" if vendor else "",
        "steps.guard.outputs.supported": str(supported).lower(),
        "steps.signature_verify.outcome": "success" if signature else "failure",
        "steps.ci_artifact_allowlist.outcome": "success" if allowlist else "failure",
        "steps.ci_artifact_upload.outcome": "success" if archive else "failure",
        "env.PLAY_SA_PRESENT": str(credentials).lower(),
        "env.ARTIFACTS_TOKEN_PRESENT": str(credentials).lower(),
    }
    text = condition.strip().removeprefix("${{").removesuffix("}}")

    def substitute(match):
        if match[0] not in values:
            raise AssertionError("Unexpected publication guard input: " + match[0])
        return repr(values[match[0]])

    text = re.sub(r"\b(?:inputs|steps|env)\.[A-Za-z0-9_.-]+\b", substitute, text)
    text = text.replace("&&", " and ").replace("||", " or ")
    tree = ast.parse(text.strip(), mode="eval")
    allowed = (ast.Expression, ast.BoolOp, ast.Constant, ast.Compare, ast.Eq,
               ast.NotEq, ast.And, ast.Or, ast.UnaryOp, ast.Not)
    if any(not isinstance(node, allowed) for node in ast.walk(tree)):
        raise AssertionError("Unexpected publication guard expression")
    return bool(eval(compile(tree, "<synthetic-publication-guard>", "eval"), {"__builtins__": {}}))


class AndroidPublicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # BaseLoader preserves YAML's 'on' key and scalar strings consistently.
        cls.workflow = yaml.load(ANDROID.read_text(), Loader=yaml.BaseLoader)
        cls.steps = {step.get("name"): step for step in cls.workflow["jobs"]["build-android"]["steps"] if step.get("name")}

    def test_defaults_preserve_existing_release_callers(self):
        inputs = self.workflow["on"]["workflow_call"]["inputs"]
        self.assertEqual(inputs["publish_artifacts"]["type"], "boolean")
        self.assertEqual(inputs["publish_artifacts"]["default"], "true")
        self.assertEqual(inputs["upload_play_store"]["type"], "boolean")
        self.assertEqual(inputs["upload_play_store"]["default"], "false")
        for name in PUBLIC | {PLAY}:
            self.assertTrue(enabled(self.steps[name]["if"], publication=True), name)

    def test_only_actual_android_build_opts_into_github_cli(self):
        job = self.workflow["jobs"]["build-android"]
        self.assertEqual("90", job["timeout-minutes"])
        prepare = self.steps["Prepare macOS CI tools"]
        self.assertEqual({"github_cli": "true"}, prepare["with"])
        action = yaml.load((ROOT / ".github/actions/macos-ci-tools/action.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual("false", action["inputs"]["github_cli"]["default"])
        self.assertEqual("${{ inputs.github_cli }}", action["runs"]["steps"][0]["env"]["CI_REQUIRE_GITHUB_CLI"])
        # Existing preflights/callers inherit the false default unless explicitly opted in.
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            for name, candidate in workflow.get("jobs", {}).items():
                for step in candidate.get("steps", []):
                    if step.get("uses", "").lower().startswith("tanvrit/artifactory/.github/actions/macos-ci-tools@"):
                        if path != ANDROID or name != "build-android":
                            self.assertNotEqual("true", step.get("with", {}).get("github_cli"), str(path) + ":" + name)

    def test_private_retention_is_opt_in_and_does_not_enable_publication(self):
        value = self.workflow["on"]["workflow_call"]["inputs"]["retain_ci_artifacts"]
        self.assertEqual({"type": "boolean", "required": "false", "default": "false"},
                         {key: value[key] for key in ("type", "required", "default")})
        verify = self.steps["Verify private CI artifact allowlist"]
        upload = self.steps["Retain signed Android verification artifacts"]
        for step in (verify, upload):
            self.assertFalse(enabled(step["if"], publication=True))
            self.assertTrue(enabled(step["if"], publication=False, retained=True))
            self.assertFalse(enabled(step["if"], publication=False, retained=True, supported=False))
            self.assertFalse(enabled(step["if"], publication=False, retained=True, signature=False))
        self.assertNotIn("continue-on-error", verify)
        self.assertEqual("true", upload["continue-on-error"])
        self.assertFalse(enabled(upload["if"], publication=False, retained=True, allowlist=False))
        for name in PUBLIC | {PLAY, PLAY_PREFLIGHT}:
            self.assertFalse(enabled(self.steps[name]["if"], publication=False, retained=True), name)

    def test_retention_upload_has_an_exact_short_lived_signed_file_allowlist(self):
        upload = self.steps["Retain signed Android verification artifacts"]
        audit = yaml.load((ROOT / ".github/workflows/audit-caller-secrets.yml").read_text(), Loader=yaml.BaseLoader)
        audit_uploads = [step["uses"] for job in audit["jobs"].values() for step in job["steps"]
                         if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertIn(upload["uses"], audit_uploads)
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[0-9a-f]{40}$")
        self.assertEqual("3", upload["with"]["retention-days"])
        self.assertEqual("0", upload["with"]["compression-level"])
        self.assertEqual("error", upload["with"]["if-no-files-found"])
        self.assertEqual("android-ci-${{ inputs.product }}-${{ inputs.version }}-${{ github.run_id }}-${{ github.run_attempt }}",
                         upload["with"]["name"])
        prefix = "${{ inputs.product }}-${{ inputs.version }}-android"
        self.assertEqual([prefix + extension for extension in (".apk", ".apk.sha256", ".aab", ".aab.sha256")],
                         upload["with"]["path"].splitlines())
        self.assertNotIn("env", upload)
        names = list(self.steps)
        self.assertLess(names.index("Verify APK + AAB release signatures"), names.index("Verify private CI artifact allowlist"))
        self.assertLess(names.index("Rename + checksum artifacts"), names.index("Verify private CI artifact allowlist"))
        self.assertLess(names.index("Verify private CI artifact allowlist"), names.index("Retain signed Android verification artifacts"))

    def test_draft_fallback_only_follows_failed_opt_in_archive_and_cannot_bypass_retention(self):
        fallback, required = self.steps[CI_FALLBACK], self.steps[CI_REQUIRED]
        self.assertEqual("${{ github.token }}", fallback["env"]["GH_TOKEN"])
        self.assertEqual("github.com", fallback["env"]["GH_HOST"])
        self.assertNotIn("secrets.", json.dumps(fallback))
        self.assertNotIn("continue-on-error", fallback)
        self.assertNotIn("continue-on-error", required)
        self.assertFalse(enabled(fallback["if"], publication=True))
        self.assertTrue(enabled(fallback["if"], publication=False, retained=True))
        for values in ({"archive": True}, {"allowlist": False}, {"signature": False}, {"supported": False}):
            self.assertFalse(enabled(fallback["if"], publication=False, retained=True, **values))
        names = list(self.steps)
        self.assertLess(names.index(CI_RETENTION), names.index(CI_FALLBACK))
        self.assertLess(names.index(CI_FALLBACK), names.index(CI_REQUIRED))
        self.assertLess(names.index(CI_REQUIRED), names.index(PLAY))
        for archive, draft, expected in (("success", "skipped", 0), ("failure", "success", 0),
                                          ("failure", "failure", 1), ("failure", "skipped", 1),
                                          ("skipped", "skipped", 1)):
            result = subprocess.run(["bash", "-c", required["run"]], capture_output=True, text=True,
                                    env={"PATH": os.environ["PATH"], "ARCHIVE_OUTCOME": archive, "DRAFT_OUTCOME": draft})
            self.assertEqual(expected, result.returncode)

    def invoke_draft_fallback(self, scenario="success", *, corrupt=False, symlink=False):
        with tempfile.TemporaryDirectory(prefix="synthetic-private-draft-") as directory:
            root = Path(directory)
            names = []
            for extension in ("apk", "aab"):
                artifact = root / f"fixture-1.0.0-android.{extension}"
                artifact.write_bytes(b"synthetic previously verified signed payload")
                sidecar = Path(str(artifact) + ".sha256")
                sidecar.write_text(hashlib.sha256(artifact.read_bytes()).hexdigest() + "  " + artifact.name + "\n")
                names.extend((artifact.name, sidecar.name))
            if corrupt:
                (root / names[1]).write_text("0" * 64 + "  " + names[0] + "\n")
            if symlink:
                (root / names[1]).rename(root / "unrelated-private-canary")
                (root / names[1]).symlink_to(root / "unrelated-private-canary")
            mock = root / "gh"
            mock.write_text(r'''#!/usr/bin/env python3
import hashlib,json,os,sys,time
from pathlib import Path
args=sys.argv[1:]
scenario=os.environ['SCENARIO']
source='a'*40
tag='ci-android-12345-1'
names=['fixture-1.0.0-android.'+extension for extension in ('apk','apk.sha256','aab','aab.sha256')]
with open('gh-calls.jsonl','a') as log: log.write(json.dumps(args)+'\n')
if args==['api','repos/Fixture/app']:
    if scenario.startswith('http_'):
        sys.stderr.write('SYNTHETIC private token canary https://private.invalid/secret (HTTP '+scenario[5:]+')\n')
        sys.exit(1)
    if scenario=='api_timeout': time.sleep(2)
    if scenario=='malformed_json':
        print('SYNTHETIC private token canary invalid-json'); sys.exit(0)
    if scenario=='wrong_json_shape':
        print('["SYNTHETIC private token canary"]'); sys.exit(0)
    if scenario=='oversized_output':
        print('SYNTHETIC private token canary'*10000); sys.exit(0)
    calls=Path('gh-calls.jsonl').read_text().count('repos/Fixture/app"')
    print(json.dumps({'private':scenario!='public' and not(scenario=='public_after_create' and calls>=2),
                      'full_name':'Other/app' if scenario=='wrong_repo' else 'Fixture/app'}))
elif args==['api','repos/Fixture/app/releases','--method','POST','--input','-']:
    body=json.load(sys.stdin)
    assert body['draft'] is True and body['target_commitish']==source and body['tag_name']==tag
    assert body['generate_release_notes'] is False and body['make_latest']=='false'
    if scenario=='draft_403':
        sys.stderr.write('SYNTHETIC private token canary (HTTP 403)\n'); sys.exit(1)
    if scenario=='existing_release': sys.exit(1)
    print(json.dumps({'id':42,'draft':True,'tag_name':tag,'target_commitish':source,'assets':[]}))
elif args==['release','upload',tag,'--repo','Fixture/app','--',*names]:
    if scenario=='upload_failure': sys.exit(1)
    Path('uploaded').write_text('true')
elif args==['api','repos/Fixture/app/releases/42']:
    assert Path('uploaded').exists()
    assets=[{'id':i+1,'name':name,'state':'uploaded','size':Path(name).stat().st_size,
             'digest':'sha256:'+hashlib.sha256(Path(name).read_bytes()).hexdigest()} for i,name in enumerate(names)]
    if scenario=='extra_asset': assets.append(dict(assets[0],id=9,name='unrelated-file'))
    if scenario=='wrong_digest': assets[0]['digest']='sha256:'+'0'*64
    if scenario=='missing_digest': del assets[0]['digest']
    if scenario=='wrong_size': assets[0]['size']+=1
    print(json.dumps({'id':42,'draft':scenario!='published','tag_name':tag,
                      'target_commitish':'b'*40 if scenario=='wrong_source' else source,'assets':assets}))
else:
    sys.exit(1)
''')
            mock.chmod(0o700)
            # Never fall through to a runner's real gh, including the missing-tool fixture.
            (root / "python3").symlink_to(sys.executable)
            (root / "bash").symlink_to("/bin/bash")
            if scenario == "missing_gh":
                mock.unlink()
            output = root / "output"
            env = {"PATH": str(root), "CI_REPOSITORY": "Fixture/app",
                   "CI_SOURCE_SHA": "a" * 40, "CI_RUN_ID": "12345", "CI_RUN_ATTEMPT": "1",
                   "PRODUCT": "fixture", "VERSION": "1.0.0", "GH_TOKEN": "SYNTHETIC private token canary", "GH_HOST": "github.com",
                   "GITHUB_OUTPUT": str(output), "SCENARIO": scenario}
            if scenario == "missing_token":
                env["GH_TOKEN"] = ""
            elif scenario == "foreign_host":
                env["GH_HOST"] = "foreign.invalid"
            script = self.steps[CI_FALLBACK]["run"]
            if scenario == "api_timeout":
                # Exercise real subprocess timeout handling without a real 90-second wait.
                script = script.replace("timeout=90", "timeout=0.1")
            result = subprocess.run(["bash", "-x", "-c", script], cwd=root,
                                    env=env, capture_output=True, text=True, timeout=30)
            self.assertNotIn("SYNTHETIC private token canary", result.stdout + result.stderr)
            calls = (root / "gh-calls.jsonl").read_text() if (root / "gh-calls.jsonl").exists() else ""
            return result, output.read_text() if output.exists() else "", calls

    def test_private_draft_retains_exact_four_assets_at_source_with_remote_digests(self):
        result, output, calls = self.invoke_draft_fallback()
        self.assertEqual(0, result.returncode, result.stderr)
        receipt = json.loads(result.stdout)["private_ci_draft"]
        self.assertEqual("Fixture/app", receipt["repository"])
        self.assertEqual("ci-android-12345-1", receipt["tag"])
        self.assertEqual("a" * 40, receipt["source_sha"])
        self.assertIs(True, receipt["draft"])
        self.assertEqual(4, len(receipt["assets"]))
        self.assertEqual("release_id=42\nrelease_tag=ci-android-12345-1\nsource_sha=" + "a" * 40 +
                         "\nretention_stage=success\nretention_reason=none\n", output)
        self.assertEqual(3, calls.count('["api", "repos/Fixture/app"]'))

    def test_private_draft_missing_cli_reports_only_a_fixed_failure_enum(self):
        result, output, calls = self.invoke_draft_fallback("missing_gh")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("retention_stage=context\nretention_reason=gh-missing\n", output)
        self.assertEqual("", calls)
        self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_draft_api_failure_stages_and_http_buckets_are_fixed_and_redacted(self):
        for status, reason in (("400", "http-400"), ("401", "http-401"), ("403", "http-403"),
                               ("404", "http-404"), ("409", "http-409"), ("422", "http-422"),
                               ("429", "http-429"), ("500", "http-5xx"), ("503", "http-5xx"),
                               ("418", "command-failed")):
            with self.subTest(status=status):
                result, output, calls = self.invoke_draft_fallback("http_" + status)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual("retention_stage=repository-authority-before-create\nretention_reason=" + reason + "\n", output)
                self.assertNotIn("https://private.invalid", result.stdout + result.stderr)
                self.assertNotIn("releases", calls)
        result, output, _ = self.invoke_draft_fallback("draft_403")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("retention_stage=draft-create\nretention_reason=http-403\n", output)

    def test_draft_timeout_bad_json_and_oversized_response_stay_fatal_and_redacted(self):
        for scenario, reason in (("api_timeout", "timeout"), ("malformed_json", "malformed-json"),
                                 ("wrong_json_shape", "malformed-json"),
                                 ("oversized_output", "output-too-large")):
            with self.subTest(scenario=scenario):
                result, output, _ = self.invoke_draft_fallback(scenario)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual("retention_stage=repository-authority-before-create\nretention_reason=" + reason + "\n", output)

    def test_draft_metadata_step_only_exposes_source_owned_enums_without_masking_failure(self):
        status = next(step for name, step in self.steps.items() if name.startswith("Private Android retention status"))
        self.assertEqual(":", status["run"])
        self.assertEqual("ci_artifact_diagnostic", status["id"])
        self.assertNotIn("uses", status)
        self.assertNotIn("env", status)
        self.assertIn("always()", status["if"])
        self.assertNotIn("continue-on-error", status)
        self.assertNotIn("continue-on-error", self.steps[CI_FALLBACK])
        code = self.steps[CI_FALLBACK]["run"].split("<<'PYTHON'\n", 1)[1].rsplit("\nPYTHON", 1)[0]
        tree = ast.parse(code)
        enums = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                if node.targets[0].id in ("stages", "reasons"):
                    enums[node.targets[0].id] = ast.literal_eval(node.value)
        for field, values in (("retention_stage", enums["stages"]), ("retention_reason", enums["reasons"])):
            emitted = set(re.findall(r"outputs\." + field + r" == '([^']+)' && '[^']+'", status["name"]))
            self.assertEqual(values, emitted)

    def test_draft_refuses_public_foreign_or_changed_scope_and_failed_or_wrong_uploads(self):
        for scenario in ("public", "wrong_repo", "existing_release", "public_after_create", "upload_failure",
                         "extra_asset", "wrong_digest", "missing_digest", "wrong_size", "published", "wrong_source",
                         "missing_token", "foreign_host"):
            with self.subTest(scenario=scenario):
                result, output, calls = self.invoke_draft_fallback(scenario)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual({"retention_stage", "retention_reason"},
                                 {line.split("=", 1)[0] for line in output.splitlines()})
                self.assertIn("Private Android draft retention failed", result.stderr)
                if scenario in ("public", "wrong_repo", "existing_release", "public_after_create"):
                    self.assertNotIn('["release", "upload"', calls)

    def test_draft_revalidates_checksum_and_symlink_guards_before_any_api_call(self):
        for values, reason in (({"corrupt": True}, "checksum-mismatch"), ({"symlink": True}, "artifact-not-regular")):
            result, output, calls = self.invoke_draft_fallback(**values)
            self.assertNotEqual(0, result.returncode)
            self.assertEqual("retention_stage=artifact-verification\nretention_reason=" + reason + "\n", output)
            self.assertEqual("", calls)

    def invoke_retention(self, *, private="true", missing=None, symlink=None, corrupt=None,
                         product="fixture", version="1.0.0"):
        with tempfile.TemporaryDirectory(prefix="synthetic-ci-retention-") as directory:
            root = Path(directory)
            canary = root / "unrelated-private-canary.bin"
            canary.write_bytes(b"synthetic-private-canary")
            paths = []
            for extension in ("apk", "aab"):
                artifact = root / f"fixture-1.0.0-android.{extension}"
                artifact.write_bytes(b"synthetic previously verified artifact payload")
                checksum = Path(str(artifact) + ".sha256")
                checksum.write_text(f"{hashlib.sha256(artifact.read_bytes()).hexdigest()}  {artifact.name}\n")
                paths.extend((artifact, checksum))
            if missing is not None:
                paths[missing].unlink()
            if symlink is not None:
                paths[symlink].unlink()
                paths[symlink].symlink_to(canary)
            if corrupt == "digest":
                paths[1].write_text("0" * 64 + "  " + paths[0].name + "\n")
            elif corrupt == "name":
                paths[1].write_text(f"{hashlib.sha256(paths[0].read_bytes()).hexdigest()}  ../{paths[0].name}\n")
            elif corrupt == "oversize":
                paths[1].write_text("A" * 1025)
            environment = {"PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
                           "REPOSITORY_IS_PRIVATE": private, "PRODUCT": product, "VERSION": version}
            result = subprocess.run(["bash", "-c", self.steps["Verify private CI artifact allowlist"]["run"]],
                                    cwd=root, env=environment, capture_output=True, text=True, timeout=30)
            self.assertEqual(b"synthetic-private-canary", canary.read_bytes())
            self.assertNotIn("synthetic-private-canary", result.stdout + result.stderr)
            self.assertFalse((root / "injected").exists())
            return result

    def test_retention_accepts_only_complete_private_verified_build_files(self):
        result = self.invoke_retention()
        self.assertEqual(0, result.returncode, result.stderr)

    def test_retention_rejects_public_or_missing_private_scope(self):
        for private in ("false", "", "True"):
            with self.subTest(private=private):
                self.assertNotEqual(0, self.invoke_retention(private=private).returncode)

    def test_retention_rejects_each_missing_or_symlinked_file(self):
        for index in range(4):
            with self.subTest(missing=index):
                self.assertNotEqual(0, self.invoke_retention(missing=index).returncode)
            with self.subTest(symlink=index):
                self.assertNotEqual(0, self.invoke_retention(symlink=index).returncode)

    def test_retention_rejects_wrong_checksums_targets_and_oversized_sidecars(self):
        for corrupt in ("digest", "name", "oversize"):
            with self.subTest(corrupt=corrupt):
                self.assertNotEqual(0, self.invoke_retention(corrupt=corrupt).returncode)

    def test_retention_treats_names_as_data_and_rejects_paths_or_shell_injection(self):
        for field, value in (("product", "../fixture"), ("product", "fixture$(touch injected)"),
                             ("version", "1.0.0*"), ("version", "../../private")):
            with self.subTest(field=field):
                self.assertNotEqual(0, self.invoke_retention(**{field: value}).returncode)

    def test_validation_builds_and_verifies_with_no_external_publication_even_with_credentials(self):
        for name in PUBLIC | {PLAY, PLAY_PREFLIGHT}:
            self.assertFalse(enabled(self.steps[name]["if"], publication=False), name)
        for name in CORE:
            self.assertTrue(enabled(self.steps[name]["if"], publication=False), name)
        self.assertIn("assembleRelease", self.steps["Build APK + AAB"]["run"])
        self.assertIn("bundleRelease", self.steps["Build APK + AAB"]["run"])
        self.assertRegex(self.steps["Verify APK + AAB release signatures"]["uses"],
                         r"^Tanvrit/artifactory/\.github/actions/verify-android-signatures@[0-9a-f]{40}$")

    def test_signature_action_is_immutable_available_outside_caller_checkout_and_before_publication(self):
        step = self.steps["Verify APK + AAB release signatures"]
        self.assertNotIn("run", step)
        self.assertEqual("${{ steps.guard.outputs.module_dir }}/build/outputs/apk/release", step["with"]["apk-dir"])
        self.assertEqual("${{ steps.guard.outputs.module_dir }}/build/outputs/bundle/release", step["with"]["bundle-dir"])
        action_commit = step["uses"].rsplit("@", 1)[1]
        self.assertRegex(action_commit, r"^[0-9a-f]{40}$")
        self.assertEqual("e76588023e93f6f73209cfe19fe4ebc5469593e6", action_commit)
        helper = ROOT / ".github/actions/verify-android-signatures/verify-android-bundle.py"
        self.assertEqual("9fc38c566461d29b0767680f6c766870722da3735a18c39c99a2094aa1dd6ead",
                         hashlib.sha256(helper.read_bytes()).hexdigest())
        names = list(self.steps)
        self.assertLess(names.index("Verify APK + AAB release signatures"), names.index("Rename + checksum artifacts"))
        for name in PUBLIC | {PLAY}:
            self.assertLess(names.index("Verify APK + AAB release signatures"), names.index(name))
        self.assertNotIn("APK Sig Block 42", ANDROID.read_text())
        self.assertNotIn("signature-block scan", ANDROID.read_text())

    def test_optional_expected_certificate_preserves_empty_default_and_reaches_signature_gate(self):
        value = self.workflow["on"]["workflow_call"]["inputs"]["expected_certificate_sha256"]
        self.assertEqual("string", value["type"])
        self.assertEqual("false", value["required"])
        self.assertEqual("", value["default"])
        gate = self.steps["Verify APK + AAB release signatures"]
        self.assertEqual("${{ inputs.expected_certificate_sha256 }}", gate["with"]["expected_certificate_sha256"])
        self.assertTrue(enabled(gate["if"], publication=False))
        self.assertNotIn("expected_certificate_sha256", self.steps["Build APK + AAB"]["env"])

    def test_signature_stage_reporter_cannot_override_verifier_failure_or_publish(self):
        gate = self.steps["Verify APK + AAB release signatures"]
        self.assertEqual("signature_verify", gate["id"])
        self.assertNotIn("continue-on-error", gate)
        reporters = [step for name, step in self.steps.items()
                     if name.startswith("Signature verification status — ")]
        self.assertEqual(1, len(reporters))
        reporter = reporters[0]
        self.assertEqual("always() && steps.guard.outputs.supported == 'true' && "
                         "steps.signature_verify.outcome != 'skipped' && steps.signature_verify.outcome != ''",
                         reporter["if"])
        self.assertEqual(":", reporter["run"])
        self.assertNotIn("continue-on-error", reporter)
        self.assertNotIn("env", reporter)
        names = list(self.steps)
        self.assertEqual(names.index("Verify APK + AAB release signatures") + 1,
                         names.index(reporter["name"]))
        self.assertLess(names.index(reporter["name"]), names.index("Rename + checksum artifacts"))

    def test_signature_metadata_name_accepts_only_source_owned_enums(self):
        name = next(name for name in self.steps if name.startswith("Signature verification status — "))
        match = re.fullmatch(r"Signature verification status — \$\{\{ (.+) \}\}", name)
        self.assertIsNotNone(match)
        source = "steps.signature_verify.outputs.verification_stage"
        branches = re.findall(re.escape(source) + r" == '([a-z-]+)' && '([a-z-]+)'", match.group(1))
        self.assertTrue(branches)
        self.assertEqual(" || ".join([f"{source} == '{key}' && '{literal}'" for key, literal in branches] +
                                    ["'diagnostic_unavailable'"]), match.group(1))
        helper = ROOT / ".github/actions/verify-android-signatures/verify-android-bundle.py"
        tree = ast.parse(helper.read_text())
        enum = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "FailureStage")
        known = {node.value.value for node in enum.body if isinstance(node, ast.Assign)}
        allowed = [key for key, literal in branches]
        self.assertTrue(all(key == literal for key, literal in branches))
        self.assertEqual(known | {"success", "apksigner-missing"}, set(allowed))
        self.assertEqual(len(allowed), len(set(allowed)))
        # Actions comparisons ignore case; each matched value must still render
        # a canonical literal, never the source output's original spelling.
        for candidate in allowed + [value.upper() for value in allowed] + ["", "synthetic-private-canary"]:
            label = next((literal for key, literal in branches if candidate.casefold() == key.casefold()),
                         "diagnostic_unavailable")
            self.assertIn(label, set(allowed) | {"diagnostic_unavailable"})
            self.assertNotIn("synthetic-private-canary", label)

    def test_explicit_play_only_upload_never_enables_public_release_or_manifest(self):
        self.assertTrue(enabled(self.steps[PLAY]["if"], publication=False, play=True))
        self.assertFalse(enabled(self.steps[PLAY]["if"], publication=False, play=True, credentials=False))
        self.assertTrue(enabled(self.steps[PLAY_PREFLIGHT]["if"], publication=False, play=True, credentials=False))
        self.assertIn("PLAY_SA_PRESENT", self.steps[PLAY_PREFLIGHT]["run"])
        self.assertIn("exit 1", self.steps[PLAY_PREFLIGHT]["run"])
        self.assertEqual(self.steps[PLAY]["continue-on-error"], "${{ !inputs.upload_play_store && inputs.vendor_native_symbol_sidecar == '' }}")
        for name in PUBLIC:
            self.assertFalse(enabled(self.steps[name]["if"], publication=False, play=True), name)

    def test_real_signature_fixtures_are_required_in_existing_selftest_job(self):
        workflow = yaml.load((ROOT / ".github/workflows/selftest-release-publication.yml").read_text(),
                             Loader=yaml.BaseLoader)
        self.assertEqual("read", workflow["permissions"]["contents"])
        self.assertEqual({"publication-guards"}, set(workflow["jobs"]))
        steps = workflow["jobs"]["publication-guards"]["steps"]
        java = next(step for step in steps if step.get("uses", "").startswith("actions/setup-java@"))
        self.assertEqual("21", java["with"]["java-version"])
        fixture_step = next(step for step in steps if "scripts/test-android-bundle-signatures.py" in step.get("run", ""))
        self.assertNotIn("continue-on-error", fixture_step)
        self.assertNotIn("if", fixture_step)
        self.assertIn("set -euo pipefail", fixture_step["run"])
        for script in ("test-release-publication.py", "test-android-verification-action.py",
                       "test-android-bundle-signatures.py", "test-android-native-debug-symbols.py"):
            self.assertEqual(1, fixture_step["run"].count("scripts/" + script))
            for event in ("pull_request", "push"):
                self.assertIn("scripts/" + script, workflow["on"][event]["paths"])
        for event in ("pull_request", "push"):
            self.assertIn(".github/actions/verify-android-signatures/**", workflow["on"][event]["paths"])

    def test_native_symbols_are_configured_and_checked_on_the_signed_bundle(self):
        plan = self.steps["Prepare Android SDK"]
        self.assertEqual("${{ inputs.android_ndk_version }}", plan["with"]["ndk-version"])
        build = self.steps["Build APK + AAB"]
        self.assertIn('--init-script "$ANDROID_NATIVE_SYMBOLS_INIT_SCRIPT"', build["run"])
        self.assertEqual("${{ inputs.gradle_module }}", build["env"]["ANDROID_RELEASE_SYMBOL_MODULE"])
        names = list(self.steps)
        symbols_name = "Verify native debug symbols in the signed release bundle"
        self.assertLess(names.index("Verify APK + AAB release signatures"), names.index(symbols_name))
        self.assertLess(names.index(symbols_name), names.index("Rename + checksum artifacts"))
        self.assertNotIn("continue-on-error", self.steps[symbols_name])
        self.assertEqual("${{ inputs.required_native_symbol_libraries }}", self.steps[symbols_name]["with"]["require-libraries"])

    def test_vendor_sidecar_is_private_opt_in_and_only_routed_to_the_pinned_play_step(self):
        inputs = self.workflow["on"]["workflow_call"]["inputs"]
        action = self.steps["Verify native debug symbols in the signed release bundle"]
        for input_key, action_key in [("sidecar", "vendor-sidecar"), ("sha256", "vendor-sidecar-sha256"),
                                      ("libraries", "vendor-sidecar-libraries")]:
            workflow_key = "vendor_native_symbol_" + input_key
            self.assertEqual("", inputs[workflow_key]["default"])
            self.assertEqual("${{ inputs." + workflow_key + " }}", action["with"][action_key])
        check = self.steps[PLAY_SYMBOLS_CHECK]
        self.assertFalse(enabled(check["if"], publication=True))
        self.assertFalse(enabled(check["if"], publication=False, vendor=True))
        self.assertFalse(enabled(check["if"], publication=True, vendor=True, credentials=False))
        self.assertTrue(enabled(check["if"], publication=True, vendor=True))
        self.assertTrue(enabled(check["if"], publication=False, play=True, vendor=True))
        play = self.steps[PLAY]
        self.assertEqual("r0adkll/upload-google-play@e738b9dd8f2476ea806d921b64aacd24f34515a5", play["uses"])
        self.assertEqual("${{ steps.native_symbols.outputs.play-symbols-path }}", play["with"]["debugSymbols"])
        self.assertEqual("${{ steps.native_symbols.outputs.play-symbols-path }}", check["env"]["PLAY_SYMBOLS"])
        order = list(self.steps)
        self.assertEqual(order.index(PLAY) - 1, order.index(PLAY_SYMBOLS_CHECK))
        for name in PUBLIC | {CI_RETENTION, CI_FALLBACK}:
            self.assertNotIn("play-symbols-path", json.dumps(self.steps[name]), name)

    def test_verified_supplier_zip_custody_is_rechecked_and_cleaned_before_publication(self):
        directory = ROOT / ".github/actions/verify-android-native-debug-symbols"
        action = yaml.load((directory / "action.yml").read_text(), Loader=yaml.BaseLoader)["runs"]["steps"][0]
        self.assertEqual("${{ github.event.repository.private && 'true' || 'false' }}", action["env"]["CALLER_PRIVATE"])
        elf = runpy.run_path(ROOT / "scripts/test-android-native-debug-symbols.py")["elf"]
        with tempfile.TemporaryDirectory(prefix="synthetic-verified-symbols-") as temporary:
            temp = Path(temporary)
            checkout = temp / "caller checkout"
            checkout.mkdir()
            bundle_dir = checkout / "bundle release"
            bundle_dir.mkdir()
            bundle = bundle_dir / "fixture.aab"
            with ZipFile(bundle, "w") as archive:
                archive.writestr("base/lib/arm64-v8a/libfixture.so", elf())
            supplier = checkout / "supplier.zip"
            with ZipFile(supplier, "w") as archive:
                archive.writestr("arm64-v8a/libfixture.so", elf(symbols="static"))
            output = temp / "output"
            output.touch()
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RUNNER_TEMP": str(temp),
                   "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(temp / "summary"),
                   "GITHUB_WORKSPACE": str(checkout), "ACTION_DIR": str(directory), "BUNDLE_DIR": str(bundle_dir),
                   "REQUIRED_LIBRARIES": "", "VENDOR_SIDECAR": "supplier.zip", "VENDOR_SIDECAR_LIBRARIES": "libfixture.so",
                   "VENDOR_SIDECAR_SHA256": hashlib.sha256(supplier.read_bytes()).hexdigest()}

            def run(script, **variables):
                return subprocess.run(["bash", "-c", script], env=env | variables,
                                      capture_output=True, text=True, timeout=30)

            for rejection in ({"CALLER_PRIVATE": "false"}, {"CALLER_PRIVATE": "true", "VENDOR_SIDECAR_SHA256": "0" * 64},
                              {"CALLER_PRIVATE": "true", "VENDOR_SIDECAR": "../supplier.zip"}):
                result = run(action["run"], **rejection)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual("", output.read_text())
                self.assertFalse(list(temp.glob("android-symbols.*")))
            result = run(action["run"], CALLER_PRIVATE="true")
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual({"bundle-sha256", "play-symbols-path", "play-symbols-sha256"}, set(fields))
            zip_path = Path(fields["play-symbols-path"])
            self.assertEqual(0o700, zip_path.parent.stat().st_mode & 0o777)
            self.assertIn("Supplier entries: 1", (temp / "summary").read_text())
            with ZipFile(zip_path) as archive:
                self.assertEqual(["arm64-v8a/libfixture.so"], archive.namelist())
            renamed = checkout / "fixture-1.0.0-android.aab"
            bundle.rename(renamed)
            sealed = {"PLAY_TRACK": "internal", "RELEASE_BUNDLE": str(renamed),
                      "RELEASE_BUNDLE_SHA256": fields["bundle-sha256"], "PLAY_SYMBOLS": str(zip_path),
                      "PLAY_SYMBOLS_SHA256": fields["play-symbols-sha256"]}
            preflight = self.steps[PLAY_SYMBOLS_CHECK]["run"]
            self.assertEqual(0, run(preflight, **sealed).returncode)
            self.assertNotEqual(0, run(preflight, **(sealed | {"PLAY_TRACK": "internalsharing"})).returncode)
            original_bundle = renamed.read_bytes()
            renamed.write_bytes(b"stale replacement bundle")
            self.assertNotEqual(0, run(preflight, **sealed).returncode)
            renamed.write_bytes(original_bundle)
            zip_path.write_bytes(b"stale replacement symbols")
            self.assertNotEqual(0, run(preflight, **sealed).returncode)
            cleanup = self.steps["Clean up the job-private Play symbol ZIP"]["run"]
            self.assertNotEqual(0, run(cleanup, PLAY_SYMBOLS=str(supplier)).returncode)
            self.assertEqual(0, run(cleanup, PLAY_SYMBOLS=str(zip_path)).returncode)
            self.assertFalse(zip_path.parent.exists())
            self.assertTrue(supplier.is_file())

    def test_normal_pr_smoke_proves_failed_composite_output_and_preserves_original_outcome(self):
        workflow = yaml.load((ROOT / ".github/workflows/selftest-release-publication.yml").read_text(),
                             Loader=yaml.BaseLoader)
        self.assertIn("pull_request", workflow["on"])
        job = workflow["jobs"]["publication-guards"]
        self.assertEqual({"group": "tanvrit", "labels": ["self-hosted", "Linux", "ARM64"]}, job["runs-on"])
        steps = job["steps"]
        fixture = next(step for step in steps if step.get("id") == "signature_metadata_fixture")
        self.assertEqual("true", fixture["continue-on-error"])
        self.assertEqual("./.github/actions/verify-android-signatures", fixture["uses"])
        self.assertNotIn("secrets.", json.dumps(fixture))
        assertion = next(step for step in steps if step.get("name", "").startswith("Signature metadata smoke — "))
        self.assertNotIn("continue-on-error", assertion)
        self.assertEqual("always()", assertion["if"])
        self.assertEqual("${{ steps.signature_metadata_fixture.outcome }}", assertion["env"]["FIXTURE_OUTCOME"])
        self.assertEqual("${{ steps.signature_metadata_fixture.outputs.verification_stage }}",
                         assertion["env"]["FIXTURE_STAGE"])
        self.assertEqual("Signature metadata smoke — ${{ steps.signature_metadata_fixture.outputs.verification_stage "
                         "== 'artifact-discovery' && 'artifact-discovery' || 'diagnostic_unavailable' }}",
                         assertion["name"])
        self.assertIn('"$FIXTURE_OUTCOME" != \'failure\'', assertion["run"])
        self.assertIn('"$FIXTURE_STAGE" != \'artifact-discovery\'', assertion["run"])
        self.assertIn("exit 1", assertion["run"])

    def test_synthetic_metadata_fixture_lifecycle_and_assertions_execute_without_private_tools(self):
        workflow = yaml.load((ROOT / ".github/workflows/selftest-release-publication.yml").read_text(),
                             Loader=yaml.BaseLoader)
        steps = workflow["jobs"]["publication-guards"]["steps"]
        prepare = next(step for step in steps if step.get("id") == "metadata_fixture")
        assertion = next(step for step in steps if step.get("name", "").startswith("Signature metadata smoke — "))
        cleanup = next(step for step in steps if step.get("name") == "Remove job-owned signature metadata fixture")
        self.assertEqual("always()", cleanup["if"])
        action = yaml.load((ROOT / ".github/actions/verify-android-signatures/action.yml").read_text(),
                           Loader=yaml.BaseLoader)
        with tempfile.TemporaryDirectory(prefix="synthetic-metadata-workflow-") as directory:
            temp = Path(directory)
            adjacent = temp / "unrelated-file"
            adjacent.write_text("synthetic-neighbor")
            transport = temp / "prepare-output"
            transport.touch(mode=0o600)
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RUNNER_TEMP": str(temp),
                   "GITHUB_OUTPUT": str(transport)}
            result = subprocess.run(["bash", "-c", prepare["run"]], env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(0, result.returncode)
            smoke = Path(transport.read_text().removeprefix("root=").strip())
            self.assertEqual(0o700, smoke.stat().st_mode & 0o777)
            transport.write_text("")
            result = subprocess.run(["bash", "-c", action["runs"]["steps"][0]["run"]], cwd=ROOT,
                                    env=env | {"ANDROID_HOME": str(smoke / "sdk"),
                                               "APK_DIR": str(smoke / "apks"), "BUNDLE_DIR": str(smoke / "bundles"),
                                               "EXPECTED_CERTIFICATE_SHA256": "",
                                               "VERIFY_ACTION_PATH": str(ROOT / ".github/actions/verify-android-signatures")},
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(1, result.returncode)
            self.assertEqual("verification_stage=artifact-discovery\n", transport.read_text())
            for outcome, stage, expected in [("failure", "artifact-discovery", 0),
                                             ("success", "artifact-discovery", 1),
                                             ("failure", "", 1),
                                             ("failure", "synthetic-private-canary", 1)]:
                result = subprocess.run(["bash", "-c", assertion["run"]], env=env | {
                    "FIXTURE_OUTCOME": outcome, "FIXTURE_STAGE": stage},
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(expected, result.returncode)
                self.assertNotIn("synthetic-private-canary", result.stdout + result.stderr)
            result = subprocess.run(["bash", "-c", cleanup["run"]], env=env | {"SMOKE_ROOT": str(smoke)},
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(0, result.returncode)
            self.assertFalse(smoke.exists())
            self.assertTrue(adjacent.exists())

    def test_unsupported_target_never_builds_or_publishes(self):
        for name in CORE | PUBLIC | {PLAY, PLAY_PREFLIGHT, CI_RETENTION, CI_FALLBACK, CI_REQUIRED, "Verify private CI artifact allowlist"}:
            self.assertFalse(enabled(self.steps[name]["if"], publication=True, play=True,
                                     retained=True, supported=False), name)

    def test_all_current_publication_steps_are_in_guard_inventory(self):
        found = set()
        for name, step in self.steps.items():
            action = step.get("uses", "")
            run = step.get("run", "")
            if step.get("id") == "ci_artifact_diagnostic":
                self.assertEqual(":", run)
                self.assertNotIn("uses", step)
                self.assertNotIn("env", step)
                continue
            if (re.search(r"upload|publish|mirror|dispatch", name, re.I)
                    or re.search(r"softprops/action-gh-release|r0adkll/upload-google-play|peter-evans/repository-dispatch|actions/upload-artifact", action)
                    or "--upload-file" in run or "gh release" in run or step.get("id") == "ci_artifact_fallback"):
                found.add(name)
        self.assertEqual(found, PUBLIC | {PLAY, PLAY_PREFLIGHT, CI_RETENTION, CI_FALLBACK})

    def test_credential_cleanup_is_not_disabled_by_validation(self):
        cleanup = self.steps["Remove temporary Firebase configuration"]
        self.assertIn("always()", cleanup["if"])
        self.assertNotIn("inputs.publish_artifacts", cleanup["if"])
        keystore = self.steps["Remove temporary Android signing keystore"]
        self.assertIn("always()", keystore["if"])
        self.assertNotIn("inputs.publish_artifacts", keystore["if"])
        self.assertIn('"$KEYSTORE_PATH"', keystore["run"])
        decode = self.steps["Decode signing keystore"]
        self.assertEqual(decode["id"], "android-keystore")
        self.assertIn("umask 077", decode["run"])
        self.assertIn('mktemp "$RUNNER_TEMP/release-signing.XXXXXX"', decode["run"])
        self.assertEqual(keystore["env"]["KEYSTORE_PATH"], "${{ steps.android-keystore.outputs.path }}")

    def test_synthetic_keystore_is_private_unique_and_cleaned_without_overwriting_an_existing_file(self):
        decode = self.steps["Decode signing keystore"]["run"]
        self.assertNotIn("secrets.", decode)
        cleanup = self.steps["Remove temporary Android signing keystore"]["run"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "release.keystore"
            existing.write_bytes(b"existing-unrelated-file")
            existing.chmod(0o644)
            env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": directory,
                   "GITHUB_ENV": str(root / "environment"), "GITHUB_OUTPUT": str(root / "output"),
                   "ANDROID_SIGNING_KEYSTORE": base64.b64encode(b"synthetic-key-bytes").decode()}
            result = subprocess.run(["bash", "-c", decode], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            values = dict(line.split("=", 1) for line in (root / "output").read_text().splitlines())
            created = Path(values["path"])
            self.assertNotEqual(created, existing)
            self.assertEqual(created.read_bytes(), b"synthetic-key-bytes")
            self.assertEqual(created.stat().st_mode & 0o777, 0o600)
            self.assertEqual(existing.read_bytes(), b"existing-unrelated-file")
            env["KEYSTORE_PATH"] = str(created)
            result = subprocess.run(["bash", "-c", cleanup], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(created.exists())
            self.assertTrue(existing.exists())

    def test_signing_values_are_scoped_to_build_environment_without_rendered_secret_scripts(self):
        private = {
            "RELEASE_STORE_PASSWORD": "ANDROID_SIGNING_KEYSTORE_PASSWORD",
            "RELEASE_KEY_ALIAS": "ANDROID_SIGNING_KEY_ALIAS",
            "RELEASE_KEY_PASSWORD": "ANDROID_SIGNING_KEY_PASSWORD",
        }
        build = self.steps["Build APK + AAB"]
        self.assertEqual(build["env"]["RELEASE_STORE_FILE"], "${{ steps.android-keystore.outputs.path }}")
        for key, secret in private.items():
            self.assertEqual(build["env"][key], "${{ secrets." + secret + " }}")
            for name, step in self.steps.items():
                self.assertNotIn("secrets." + secret, step.get("run", ""), name)
                self.assertNotIn("GITHUB_ENV", step.get("run", ""), name)
                if name != "Build APK + AAB":
                    self.assertNotIn(key, step.get("env", {}), name)
        for flag in ("--no-daemon", "--no-configuration-cache", "-Pkotlin.compiler.execution.strategy=in-process"):
            self.assertIn(flag, build["run"])

    def test_private_project_cache_is_scoped_to_owned_temporary_directory(self):
        prepare = self.steps["Prepare private Android project cache"]
        cleanup = self.steps["Remove private Android project cache"]
        self.assertIn("umask 077", prepare["run"])
        self.assertIn('mktemp -d "$RUNNER_TEMP/release-project-cache.XXXXXX"', prepare["run"])
        self.assertIn("always()", cleanup["if"])
        self.assertNotIn("inputs.publish_artifacts", cleanup["if"])
        self.assertEqual(self.steps["Build APK + AAB"]["env"]["ANDROID_PROJECT_CACHE"], "${{ steps.android-project-cache.outputs.path }}")
        self.assertIn('--project-cache-dir "$ANDROID_PROJECT_CACHE"', self.steps["Build APK + AAB"]["run"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unrelated = root / "existing-project-cache"
            unrelated.mkdir()
            result = subprocess.run(["bash", "-c", cleanup["run"]], cwd=root,
                                    env={"PATH": os.environ["PATH"], "RUNNER_TEMP": directory,
                                         "ANDROID_PROJECT_CACHE": str(unrelated)}, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(unrelated.exists())

    def test_generated_signing_configuration_cleanup_is_always_and_bounded_without_reading_files(self):
        cleanup = self.steps["Remove generated Android signing configuration"]
        self.assertIn("always()", cleanup["if"])
        self.assertNotIn("inputs.publish_artifacts", cleanup["if"])
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            module = root / "composeApp"
            target = module / "build/intermediates/signing_config_data"
            private_file = target / "release/signingConfigWriterRelease/signing-config-data.json"
            private_file.parent.mkdir(parents=True)
            private_file.write_bytes(b"SYNTHETIC private signing fixture; never read by cleanup")
            private_file.chmod(0o000)
            public_file = module / "build/outputs/apk/release/test.apk"
            public_file.parent.mkdir(parents=True)
            public_file.write_bytes(b"unrelated synthetic artifact")
            env = {"PATH": os.environ["PATH"], "MODULE_DIR": "composeApp"}
            result = subprocess.run(["bash", "-c", cleanup["run"]], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(target.exists())
            self.assertTrue(public_file.exists())
            self.assertNotIn("SYNTHETIC private", result.stdout + result.stderr)
            outside_target = Path(outside) / "build/intermediates/signing_config_data"
            outside_target.mkdir(parents=True)
            result = subprocess.run(["bash", "-c", cleanup["run"]], cwd=root,
                                    env=dict(env, MODULE_DIR=outside), capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(outside_target.exists())

    def test_invalid_synthetic_keystore_is_reported_without_values_and_owned_file_is_cleanable(self):
        fixture = "%%% invalid SYNTHETIC encoded private input %%%"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": directory,
                   "GITHUB_ENV": str(root / "environment"), "GITHUB_OUTPUT": str(root / "output"),
                   "ANDROID_SIGNING_KEYSTORE": fixture}
            result = subprocess.run(["bash", "-x", "-c", self.steps["Decode signing keystore"]["run"]],
                                    cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(fixture, result.stdout + result.stderr)
            self.assertIn("values were withheld", result.stdout)
            created = Path(dict(line.split("=", 1) for line in (root / "output").read_text().splitlines())["path"])
            self.assertEqual(created.stat().st_mode & 0o777, 0o600)
            self.assertFalse((root / "environment").exists())
            result = subprocess.run(["bash", "-c", self.steps["Remove temporary Android signing keystore"]["run"]],
                                    cwd=root, env=dict(env, KEYSTORE_PATH=str(created)), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(created.exists())

    def test_synthetic_build_receives_literal_private_values_without_persistence_on_success_or_failure(self):
        # Execute only a fake Gradle wrapper with synthetic strings. Shell syntax
        # in the fixture must remain literal, never become generated shell source.
        private = {"RELEASE_STORE_PASSWORD": 'SYNTHETIC $(touch injected) "password"\nsecond line',
                   "RELEASE_KEY_ALIAS": "SYNTHETIC `touch injected` alias",
                   "RELEASE_KEY_PASSWORD": "SYNTHETIC key password"}
        build = self.steps["Build APK + AAB"]["run"]
        build = build.replace("${{ inputs.gradle_module }}", "composeApp").replace("${{ inputs.version }}", "0.0.0")
        decode = self.steps["Decode signing keystore"]["run"]
        cleanup = self.steps["Remove temporary Android signing keystore"]["run"]
        for exit_code in (0, 23):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                wrapper = root / "gradlew"
                wrapper.write_text("#!/usr/bin/env python3\nimport os,sys\n"
                                   + "from pathlib import Path\n"
                                   + "assert all(os.environ.get(k) == v for k,v in " + repr(private) + ".items())\n"
                                   + "assert 'ANDROID_SIGNING_KEYSTORE' not in os.environ\n"
                                   + "assert {'--no-daemon','--no-configuration-cache','-Pkotlin.compiler.execution.strategy=in-process'} <= set(sys.argv)\n"
                                   + "cache = Path(sys.argv[sys.argv.index('--project-cache-dir') + 1])\n"
                                   + "assert cache == Path(os.environ['ANDROID_PROJECT_CACHE']) and cache.stat().st_mode & 0o777 == 0o700\n"
                                   + "(cache / 'execution-history-fixture').write_text('SYNTHETIC private history; cleanup must not read it')\n"
                                   + "sys.exit(int(os.environ['SYNTHETIC_EXIT']))\n")
                wrapper.chmod(0o700)
                command_env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": directory,
                               "GITHUB_ENV": str(root / "environment"), "GITHUB_OUTPUT": str(root / "output")}
                result = subprocess.run(["bash", "-x", "-c", decode], cwd=root,
                                        env=dict(command_env, ANDROID_SIGNING_KEYSTORE=base64.b64encode(b"synthetic-key").decode()),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(base64.b64encode(b"synthetic-key").decode(), result.stdout + result.stderr)
                created = Path(dict(line.split("=", 1) for line in (root / "output").read_text().splitlines())["path"])
                result = subprocess.run(["bash", "-c", self.steps["Prepare private Android project cache"]["run"]], cwd=root,
                                        env=dict(command_env, GITHUB_OUTPUT=str(root / "cache-output")), capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                cache = Path(dict(line.split("=", 1) for line in (root / "cache-output").read_text().splitlines())["path"])
                result = subprocess.run(["bash", "-x", "-c", build], cwd=root,
                                        env=dict(command_env, RELEASE_STORE_FILE=str(created), ANDROID_PROJECT_CACHE=str(cache), SYNTHETIC_EXIT=str(exit_code), **private),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                self.assertFalse((root / "injected").exists())
                self.assertFalse((root / "environment").exists())
                for value in private.values():
                    self.assertNotIn(value, result.stdout + result.stderr + (root / "output").read_text())
                cleanup_result = subprocess.run(["bash", "-c", cleanup], cwd=root,
                                                env=dict(command_env, KEYSTORE_PATH=str(created)), capture_output=True, text=True)
                self.assertEqual(cleanup_result.returncode, 0, cleanup_result.stderr)
                self.assertFalse(created.exists())
                cache_cleanup = subprocess.run(["bash", "-c", self.steps["Remove private Android project cache"]["run"]], cwd=root,
                                               env=dict(command_env, ANDROID_PROJECT_CACHE=str(cache)), capture_output=True, text=True)
                self.assertEqual(cache_cleanup.returncode, 0, cache_cleanup.stderr)
                self.assertFalse(cache.exists())



class NativeTelemetryRelayInputTest(unittest.TestCase):
    def test_optional_boolean_is_off_for_every_existing_native_caller(self):
        for platform in ("android", "ios", "macos", "linux", "windows"):
            path = ROOT / (".github/workflows/release-" + platform + "-template.yml")
            workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            flag = workflow["on"]["workflow_call"]["inputs"]["telemetry_api_relay_enabled"]
            self.assertEqual({"type": "boolean", "required": "false", "default": "false"},
                             {key: flag[key] for key in ("type", "required", "default")}, platform)
            jobs = workflow["jobs"]
            self.assertEqual(1, len(jobs), platform)
            job = next(iter(jobs.values()))
            self.assertEqual("${{ inputs.telemetry_api_relay_enabled }}",
                             job["env"]["TANVRIT_TELEMETRY_API_RELAY_ENABLED"], platform)
            for step in job["steps"]:
                self.assertNotIn("TANVRIT_TELEMETRY_API_RELAY_ENABLED", step.get("env", {}), platform)
                # Build configuration must not change publication, signing,
                # credentials, permission checks or consent handling.
                self.assertNotIn("inputs.telemetry_api_relay_enabled", str(step), platform)

if __name__ == "__main__":
    unittest.main()
