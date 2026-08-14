import os
import tempfile
import unittest
from pathlib import Path

from st2_herdr.cli import Adapter


@unittest.skipUnless(os.environ.get("ST2_TEST_BIN"), "set ST2_TEST_BIN for ST2 publication E2E")
class PublicationEndToEndTest(unittest.TestCase):
    def test_reviewed_proposal_publishes_through_real_st2_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = root / "catalog"
            workspace = root / "workspace"
            declaration = catalog / "agents/host/root/agent.kdl"
            declaration.parent.mkdir(parents=True)
            workspace.mkdir()
            declaration.write_text(
                "agent \"root\" {\n"
                "  host \"host\"\n"
                f"  workspace \"{workspace}\"\n"
                "  argv \"true\"\n"
                "}\n"
            )
            adapter = Adapter(
                {
                    "catalog": str(catalog),
                    "st2Bin": os.environ["ST2_TEST_BIN"],
                    "herdrBin": "herdr-not-used",
                    "stateDir": str(root / "state"),
                    "allowedWorkspaceRoots": [str(root)],
                    "harnessCommands": {"test": ["true", "{prompt}"]},
                }
            )
            proposal = adapter.propose_agent(
                identity="worker",
                supervisor="host.root",
                workspace=str(workspace),
                role="worker",
                name="Worker",
                description="Publication integration fixture.",
                harness="test",
                boot_prompt="No runtime is started by this test.",
            )
            target = catalog / "agents/host/worker/agent.kdl"
            self.assertFalse(target.exists())
            published = adapter.publish_proposal(proposal["proposalId"])
            self.assertEqual(published["status"], "published")
            self.assertEqual(published["publication"]["schema"], "st2.agent-publish.v2")
            self.assertEqual(published["publication"]["busId"], "host.worker")
            self.assertEqual(target.read_text(), published["renderedKdl"])
            self.assertIn("\n  ding\n", target.read_text())


if __name__ == "__main__":
    unittest.main()
