import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class PluginLauncherTest(unittest.TestCase):
    def launch(self, action):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as config:
            environment = {
                **os.environ,
                "HERDR_BIN_PATH": shutil.which("echo") or "/bin/echo",
                "HERDR_PLUGIN_CONFIG_DIR": config,
                "HERDR_WORKSPACE_ID": "w-active",
            }
            return subprocess.run(
                [shutil.which("sh") or "/bin/sh", root / "plugin/run", action],
                text=True,
                capture_output=True,
                check=False,
                env=environment,
            )

    def test_popup_launchers_target_the_active_pane_not_a_workspace_argument(self):
        for action, entrypoint in (
            ("open-graph", "graph"),
            ("open-new-agent", "new-agent"),
        ):
            with self.subTest(action=action):
                process = self.launch(action)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertIn(f"--entrypoint {entrypoint}", process.stdout)
                self.assertNotIn("--workspace", process.stdout)


if __name__ == "__main__":
    unittest.main()
