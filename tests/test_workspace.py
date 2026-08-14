import unittest

from st2_herdr.workspace import binding_id, build_bindings, workspace_label


class WorkspaceBindingTest(unittest.TestCase):
    def graph(self, catalog="/catalog-a"):
        return {
            "catalog": catalog,
            "agents": [
                {
                    "identity": "host.root",
                    "canonicalWorkspace": "/work/project",
                    "effectiveWorkspace": "/work/project",
                }
            ],
        }

    def test_binding_identity_is_catalog_and_workspace_scoped(self):
        self.assertNotEqual(
            binding_id("/catalog-a", "/work/project"),
            binding_id("/catalog-b", "/work/project"),
        )
        self.assertNotEqual(
            workspace_label("/catalog-a", "/work/project"),
            workspace_label("/catalog-b", "/work/project"),
        )

    def test_ordinary_herdr_workspace_is_not_implicitly_bound(self):
        bindings = build_bindings(
            self.graph(),
            [{"workspace_id": "ordinary", "label": "project", "tokens": {}}],
            [],
        )
        self.assertEqual(bindings[0]["state"], "dormant")
        self.assertIsNone(bindings[0]["herdrWorkspaceId"])

    def test_metadata_binds_workspace_and_foreign_agent_marks_it_mixed(self):
        identifier = binding_id("/catalog-a", "/work/project")
        workspaces = [
            {
                "workspace_id": "w1",
                "label": "renamed by operator",
                "tokens": {"st2_binding": identifier},
            }
        ]
        panes = [
            {
                "pane_id": "w1:p1",
                "workspace_id": "w1",
                "agent": "codex",
                "tokens": {},
            }
        ]
        binding = build_bindings(self.graph(), workspaces, panes)[0]
        self.assertEqual(binding["state"], "mixed")
        self.assertEqual(binding["issues"][0]["code"], "foreign-agent-in-st2-workspace")


if __name__ == "__main__":
    unittest.main()
