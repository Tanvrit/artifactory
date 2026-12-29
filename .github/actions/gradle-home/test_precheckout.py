"""Exercise the action's low-space block only against disposable cache trees."""

import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


class GradleHomeTest(unittest.TestCase):
    def check_cache(self, wrapper, low_space=True):
        action = Path(__file__).with_name("action.yml").read_text()
        block = action[action.index("        min_free_mb="):action.index('        echo "GRADLE_USER_HOME=')]
        with tempfile.TemporaryDirectory(prefix="Gradle fixture ") as tmp:
            root = Path(tmp)
            home = root / ".gradle-ci/main/fixture"
            sibling = root / ".gradle-ci/pr/fixture/caches/9.8.1"
            current = home / "caches/9.8.1"
            older = home / "caches/8.8"
            other = root / ".gradle-ci/main/another/caches/8.8"
            for path in (current, older, sibling, other):
                (path / "transforms").mkdir(parents=True)
            if wrapper is not None:
                file = root / "gradle/wrapper/gradle-wrapper.properties"
                file.parent.mkdir(parents=True)
                file.write_text(wrapper)
            script = """
set -euo pipefail
key=fixture
home="$HOME/.gradle-ci/main/$key"
free_mb() { echo 17121; }
""" + textwrap.dedent(block)
            subprocess.run(["bash", "-c", script], cwd=root, check=True, env={
                "HOME": tmp, "PATH": os.defpath,
                "TANVRIT_CI_MIN_FREE_MB": "20480" if low_space else "10000",
            })
            self.assertTrue(current.is_dir())
            self.assertTrue(sibling.is_dir())
            self.assertEqual((sibling / "transforms").exists(), not low_space)
            self.assertEqual(older.is_dir(), not low_space or not wrapper)
            self.assertEqual((current / "transforms").exists(), not low_space)
            self.assertTrue((other / "transforms").is_dir())

    def test_before_checkout(self):
        self.check_cache(None)

    def test_empty_wrapper(self):
        self.check_cache("")

    def test_checked_out(self):
        self.check_cache("distributionUrl=https://services.gradle.org/distributions/gradle-9.8.1-bin.zip\n")

    def test_sufficient_space(self):
        self.check_cache(None, low_space=False)


if __name__ == "__main__":
    unittest.main()
