import tempfile
import unittest
from pathlib import Path

from st2_herdr.proposals import ProposalError, ProposalStore, build_agent, render_agent_kdl


class ProposalTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.graph = {
            "catalog": str(self.root / "catalog"),
            "catalogGeneration": 3,
            "complete": True,
            "valid": True,
            "agents": [
                {
                    "identity": "host.root",
                    "resolvedHost": "host",
                    "desiredState": "running",
                    "canonicalWorkspace": str(self.workspace),
                    "supervisor": {"resolved": None},
                }
            ],
        }

    def tearDown(self):
        self.temporary.cleanup()

    def build(self, **overrides):
        values = {
            "identity": "worker",
            "supervisor": "host.root",
            "workspace": str(self.workspace),
            "role": "worker",
            "name": "Worker",
            "description": "Carries one bounded task.",
            "harness": "codex",
            "boot_prompt": "Wait for an operator task.",
            "harness_commands": {"codex": ["codex", "{prompt}"]},
            "allowed_workspace_roots": [str(self.root)],
            "max_children": 5,
            "max_depth": 6,
        }
        values.update(overrides)
        return build_agent(self.graph, **values)

    def test_builds_explicit_agent_and_exact_kdl(self):
        agent = self.build()
        self.assertEqual(agent["busId"], "host.worker")
        self.assertEqual(agent["workspaceStrategy"], "shared")
        rendered = render_agent_kdl(agent)
        self.assertIn('agent "worker" {', rendered)
        self.assertIn('supervisor "host.root"', rendered)
        self.assertIn('argv "codex" "Wait for an operator task."', rendered)
        self.assertIn("\n  ding\n", rendered)

    def test_rejects_workspace_outside_operator_policy(self):
        with self.assertRaisesRegex(ProposalError, "outside configured"):
            self.build(allowed_workspace_roots=[str(self.root / "elsewhere")])

    def test_store_preserves_reviewed_kdl_and_receipt(self):
        store = ProposalStore(self.root / "state")
        proposal = store.create(
            catalog=str(self.root / "catalog"), generation=3, agent=self.build()
        )
        loaded = store.load(proposal["proposalId"])
        self.assertEqual(loaded["status"], "pending")
        self.assertEqual(
            Path(loaded["bundle"]).joinpath("agent.kdl").read_text(),
            loaded["renderedKdl"],
        )


if __name__ == "__main__":
    unittest.main()
