import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("swiftformat.sh").resolve()


class SwiftFormatScriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.project = root / "LoopFollow"
        (self.project / "BuildTools").mkdir(parents=True)
        (self.project / "BuildTools" / "Package.swift").write_text('.exact("0.56.1")\n')
        self.bin = root / "bin"
        self.bin.mkdir()
        self.cached = root / "tools" / "0.56.1" / "swiftformat"
        self.cached.parent.mkdir(parents=True)
        self.write_executable(self.bin / "swift", 'echo "fallback:$*"\n')

    def write_executable(self, path, body):
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def run_script(self, directory=None):
        env = os.environ.copy()
        env.update({"SRCROOT": str(self.project), "PATH": f"{self.bin}:{env['PATH']}"})
        env.pop("LOOPFOLLOW_SWIFTFORMAT_DIR", None)
        if directory is not None:
            env["LOOPFOLLOW_SWIFTFORMAT_DIR"] = str(directory)
        return subprocess.run(
            ["bash", str(SCRIPT)], cwd=self.project, env=env,
            capture_output=True, text=True,
        )

    def test_matching_local_binary_receives_formatter_arguments(self):
        self.write_executable(
            self.cached,
            'if [ "$1" = "--version" ]; then echo 0.56.1; else printf "cached:%s\\n" "$@"; fi\n',
        )
        result = self.run_script(self.cached.parent.parent)
        self.assertEqual(result.returncode, 0)
        self.assertIn(f"cached:{self.project}", result.stdout)
        self.assertIn("cached:--exclude", result.stdout)
        self.assertNotIn("fallback:", result.stdout)

    def test_missing_or_mismatched_binary_falls_back(self):
        for version in (None, "0.55.0"):
            with self.subTest(version=version):
                if version:
                    self.write_executable(self.cached, f'echo "{version}"\n')
                result = self.run_script(self.cached.parent.parent)
                self.assertEqual(result.returncode, 0)
                self.assertIn("warning:", result.stdout)
                self.assertIn("fallback:run -c release --package-path BuildTools swiftformat", result.stdout)

    def test_unset_directory_preserves_hosted_runner_path(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0)
        self.assertIn("fallback:run -c release --package-path BuildTools swiftformat", result.stdout)
        self.assertNotIn("warning:", result.stdout)

    def test_local_formatter_failure_is_propagated(self):
        self.write_executable(
            self.cached,
            'if [ "$1" = "--version" ]; then echo 0.56.1; else exit 17; fi\n',
        )
        result = self.run_script(self.cached.parent.parent)
        self.assertEqual(result.returncode, 17)
        self.assertNotIn("fallback:", result.stdout)


if __name__ == "__main__":
    unittest.main()
