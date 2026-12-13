"""Verify recipient checks without opening a terminal or contacting Claude."""

import os
import socket
import stat
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agport import PortError, claude_live
from agport.native import ClaudePeer, Native


class ClaudeLive(unittest.TestCase):
    def setUp(self):
        self.item = Native(
            "claude",
            "test",
            "/tmp",
            0,
            status="open",
            kind="interactive",
            state="idle",
            peer=ClaudePeer(123, "/tmp/test/123.sock", "trial:@0.%2"),
        )
        current = patch("agport.claude_live._current", return_value=self.item)
        self.current = current.start()
        self.addCleanup(current.stop)

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "requires peer credentials")
    def test_inbox_wrong_pid_gets_no_data(self):
        stats = [
            SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=os.geteuid()),
            SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=os.geteuid()),
        ]
        with patch("pathlib.Path.lstat", side_effect=stats), patch("socket.socket") as sock:
            peer = sock.return_value.__enter__.return_value
            peer.getsockopt.return_value = struct.pack("iII", 234, os.geteuid(), 0)
            with self.assertRaisesRegex(PortError, "different process"):
                claude_live.send(self.item, "wrong target")
            peer.sendall.assert_not_called()

    def test_invalid_tmux_input_never_reaches_terminal(self):
        with patch("agport.claude_live._tmux") as tmux:
            for prompt in ("!echo", " /quit", "line\nnext", "test\x1b", "test\t"):
                with self.assertRaises(PortError):
                    claude_live.send(self.item, prompt, tmux=True)
            tmux.assert_not_called()

    @patch("agport.claude_live.time.sleep")
    @patch("agport.claude_live._foreground", return_value=True)
    def test_tmux_enter_requires_matching_draft_and_pane(self, foreground, sleep):
        details = "trial:@0.%2\tclaude\t/dev/pts/2\t000\t5\t120"
        prompt = "a literal ; $HOME"
        for pane, before, after, accepted in [
            (details, "❯ ", "❯ " + prompt, True),
            (details, "❯ draft", "", False),
            (details, "❯ ", "❯ changed", False),
            (details, "❯ ", "Allow?", False),
            (details.replace("000", "010"), "❯ ", "", False),
            (details.replace("trial", "other"), "❯ ", "", False),
            (details.replace("claude", "bash"), "❯ ", "", False),
        ]:
            with (
                self.subTest(pane=pane, before=before, after=after),
                patch("agport.claude_live._tmux") as tmux,
            ):
                tmux.side_effect = [pane, before, "", "", pane, after, ""]
                if accepted:
                    result = claude_live.send(self.item, prompt, tmux=True)
                    self.assertEqual(result["transport"], "tmux")
                    self.assertFalse(result["confirmed"])
                    self.assertEqual(tmux.call_args_list[2].kwargs["data"], prompt.encode())
                    tmux.assert_called_with("send-keys", "-t", "%2", "Enter")
                else:
                    with self.assertRaises(PortError):
                        claude_live.send(self.item, prompt, tmux=True)
                    self.assertNotIn("send-keys", [c.args[0] for c in tmux.call_args_list])
        foreground.assert_called_with(123, "/dev/pts/2")
