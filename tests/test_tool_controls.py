"""Distinguish provider tool selection from approval on every launch surface."""

import json
import os

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, run
from agport.mcp import catalog, invoke


class ToolControls(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        os.environ.update(
            AGP_FIXTURE_TRACE=str(self.trace),
            AGP_AGY_TRACE=str(self.trace),
            AGP_FIXTURE_NO_AGP_TOOLS="1",
        )

    def last_launch(self):
        return next(
            row
            for line in reversed(self.trace.read_text().splitlines())
            if "argv" in (row := json.loads(line))
        )

    def test_select_and_approve_independently(self):
        cli("run", "claude", "-p", "one", "--builtin-tools", "Read,Bash", "--approve-tool", "Read")
        argv = self.last_launch()["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Bash")
        self.assertEqual(argv[argv.index("--allowedTools") + 1 :], ["Read"])

        for selected in ([], ["Read"]):
            result = run("claude", "two", builtin_tools=selected)
            self.assertFalse(result["is_error"], result)
            argv = self.last_launch()["argv"]
            self.assertEqual(argv[argv.index("--tools") + 1], ",".join(selected))
            self.assertNotIn("--allowedTools", argv)

        result = run("claude", "three", approved_tools=["Read"])
        self.assertFalse(result["is_error"], result)
        argv = self.last_launch()["argv"]
        self.assertNotIn("--tools", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read")

    def test_agy_approval_rule(self):
        cli("run", "agy", "-p", "one", "--approve-tool", "read_file(*)")
        settings = self.last_launch()["settings"]
        self.assertEqual(settings["permissions"]["allow"], ["read_file(*)"])

    def test_reject_unsupported_or_conflicting_grants_before_launch(self):
        for provider, options in [
            ("agy", {"builtin_tools": []}),
            ("codex", {"builtin_tools": ["Read"]}),
            ("codex", {"approved_tools": ["Read"]}),
            ("claude", {"builtin_tools": ["Read"], "approved_tools": ["Bash"]}),
            ("claude", {"builtin_tools": [], "approved_tools": ["Read"]}),
            ("claude", {"approved_tools": ["--help"]}),
            ("claude", {"allowed_tools": ["Bash"], "builtin_tools": ["Bash"]}),
            ("claude", {"approved_tools": ["Read"], "disallowed_tools": ["Read"]}),
            ("agy", {"allowed_tools": [], "approved_tools": []}),
            ("agy", {"approved_tools": "all"}),
        ]:
            with self.subTest(provider=provider, options=options):
                result = run(provider, "never", **options)
                self.assertTrue(result["is_error"], result)
        self.assertFalse(self.trace.exists())

    def test_managed_permissions_and_capabilities(self):
        matrix = self.client.providers()
        for provider, workspace, effect in (
            ("claude", "accept-edits", "select_and_approve"),
            ("agy", "accept-edits", "approve"),
            ("codex", "workspace-write", None),
            ("echo", None, None),
        ):
            for caps in matrix[provider]["backends"].values():
                self.assertEqual(caps["workspace_policy"], workspace)
                self.assertEqual(caps["allowed_tools_effect"], effect)
                self.assertEqual("builtin_tools" in caps["session_options"], provider == "claude")
                self.assertEqual("approved_tools" in caps["session_options"], effect is not None)
        row = invoke(self.client, "new", {"provider": "claude", "builtin_tools": ["Read"]})
        parent = Session(row["id"])
        child = parent.spawn("claude")
        self.assertEqual(child.info()["builtin_tools"], ["Read"])
        self.assertEqual(child.info()["approved_tools"], [])
        for options in ({"approved_tools": ["Read"]}, {"allowed_tools": ["Read"]}):
            with self.assertRaises(PortError):
                parent.spawn("claude", **options)
        scoped = Client(parent=row["id"])
        fields = next(t for t in catalog(scoped) if t["name"] == "new")["inputSchema"]["properties"]
        self.assertTrue({"builtin_tools", "approved_tools"}.isdisjoint(fields))
        agy = Session.create("agy", approved_tools=["read_file(*)"])
        self.assertEqual(agy.spawn("agy").info()["approved_tools"], ["read_file(*)"])
        with self.assertRaises(PortError):
            agy.spawn("agy", approved_tools=["all"])
