import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from st2_herdr.cli import (
    Adapter,
    BridgeError,
    default_boot_prompt,
    load_config,
    pane_label,
    render_view,
    terminal_agent_kind,
    workspace_label,
)


class HelpersTest(unittest.TestCase):
    def test_default_boot_prompt_archives_handled_messages(self):
        prompt = default_boot_prompt("Worker", "reviewer")
        self.assertIn("You are Worker, an ST2-managed reviewer agent.", prompt)
        self.assertIn("After fully handling an ST2 inbox message", prompt)
        self.assertIn("archive it so it is not handled again", prompt)

    def test_workspace_labels_are_stable_and_disambiguate_equal_basenames(self):
        first = workspace_label("/srv/one/project")
        second = workspace_label("/srv/two/project")
        self.assertEqual(first, workspace_label("/srv/one/project"))
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("st2 · project ["))

    def test_agent_kind_is_best_effort(self):
        self.assertEqual(terminal_agent_kind("/nix/store/x/bin/codex --model x"), "codex")
        self.assertEqual(terminal_agent_kind(["claude", "--resume"]), "claude")
        self.assertIsNone(terminal_agent_kind("bash worker.sh"))

    def test_config_requires_an_explicit_absolute_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"catalog":"relative"}')
            with self.assertRaises(BridgeError):
                load_config(path)


class ViewTest(unittest.TestCase):
    def test_render_keeps_declared_runtime_presence_and_attachment_separate(self):
        declaration = {
            "identity": "h.root",
            "shortIdentity": "root",
            "name": "Root",
            "role": "root",
            "desiredState": "running",
            "supervisor": {"declared": None, "resolved": None},
        }
        view = {
            "complete": True,
            "errors": [],
            "sources": {
                "graph": {
                    "catalog": "/catalog",
                    "catalogGeneration": 4,
                    "valid": True,
                    "issues": [],
                }
            },
            "agents": [
                {
                    "identity": "h.root",
                    "declaration": declaration,
                    "presence": {"status": "dnd"},
                    "tasks": [{"runtime": {"state": "running"}}],
                    "pty": {"status": "running"},
                    "attachment": None,
                }
            ],
        }
        rendered = render_view(view)
        self.assertIn("desired=running runtime=running pty=running presence=dnd attached=-", rendered)


class SyncTest(unittest.TestCase):
    def test_sync_creates_a_non_owning_attachment_and_publishes_metadata(self):
        adapter = Adapter({"catalog": "/catalog", "st2Bin": "st2", "herdrBin": "herdr"})
        declaration = {
            "identity": "h.worker",
            "shortIdentity": "worker",
            "name": "Worker",
            "role": "worker",
            "workspace": "/work/project",
            "effectiveWorkspace": "/work/project",
            "canonicalWorkspace": "/work/project",
            "desiredState": "running",
            "supervisor": {"declared": "root", "resolved": "h.root"},
        }
        adapter.graph = Mock(
            return_value={
                "catalog": "/catalog",
                "complete": True,
                "valid": True,
                "agents": [declaration],
            }
        )
        adapter.roster = Mock(return_value=[{"identity": "h.worker", "status": "available"}])
        adapter.sessions = Mock(
            return_value=[
                {
                    "name": "h.worker",
                    "status": "running",
                    "cwd": "/work/project",
                    "command": "codex --model x",
                    "tags": {"role": "agent"},
                }
            ]
        )
        adapter.panes = Mock(return_value=[])
        adapter.workspaces = Mock(return_value=[])
        adapter._pane_has_pty = Mock(return_value=False)
        calls = []
        adapter._herdr = Mock(side_effect=lambda *args: calls.append(args))
        adapter._herdr_json = Mock(
            return_value={
                "result": {
                    "workspace": {
                        "workspace_id": "w1",
                        "label": workspace_label("/work/project", "/catalog"),
                    },
                    "root_pane": {"pane_id": "w1:p1", "workspace_id": "w1"},
                }
            }
        )

        result = adapter.sync()
        self.assertEqual(result["attached"], [{"identity": "h.worker", "paneId": "w1:p1"}])
        run = next(call for call in calls if call[:2] == ("pane", "run"))
        self.assertIn("pty attach --no-restart h.worker", run[3])
        metadata = next(call for call in calls if call[:2] == ("pane", "report-metadata"))
        self.assertIn("st2_id=h.worker", metadata)
        self.assertIn("st2_parent=h.root", metadata)
        self.assertIn(pane_label("h.worker", "Worker"), [call[-1] for call in calls if call[:2] == ("pane", "rename")])


if __name__ == "__main__":
    unittest.main()
