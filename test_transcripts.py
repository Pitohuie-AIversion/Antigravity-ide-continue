import contextlib
import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.brain = Path(home.name) / ".gemini" / "antigravity-ide" / "brain"
        # Import without starting background automation or scanning real sessions.
        with patch("threading.Thread.start"), patch("os.path.expanduser", return_value=home.name):
            import web_server
        self.server = web_server
        self.daemon = web_server.daemon
        self.daemon.cached_convs.clear()
        self.daemon.last_convs_time.clear()
        self.daemon.cached_limits.clear()
        brain_patch = patch.object(web_server, "BRAIN_DIR", str(self.brain))
        brain_patch.start()
        self.addCleanup(brain_patch.stop)

    def transcript(self, name, data):
        path = self.brain / name / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(data.encode())
        return path

    def test_scan_only_reads_requested_transcripts_and_cache_honors_limit(self):
        for i in range(6):
            path = self.transcript(str(i), '{"type":"USER_INPUT","content":"hello"}\n')
            os.utime(path, (1700000000 + i,) * 2)
        with patch.object(self.daemon, "_count_steps", wraps=self.daemon._count_steps) as count:
            self.assertEqual(self.daemon.scan_conversations("local", 1)[0]["id"], "5")
            self.assertEqual(count.call_count, 1)
            larger = self.daemon.scan_conversations("local", 4)
            self.assertEqual([item["id"] for item in larger], ["5", "4", "3", "2"])
            self.assertEqual(self.daemon.scan_conversations("local", 2), larger[:2])
            self.assertEqual(count.call_count, 5)

    def test_slow_local_scan_cannot_overwrite_a_newer_refresh(self):
        path = self.transcript("test", '{"step_index":1}\n')
        count_steps = self.daemon._count_steps

        def slow_count(filename):
            # Finish a second request while the first still holds the old count.
            old_count = count_steps(filename)
            with path.open("ab") as stream:
                stream.write(b'{"step_index":2}\n')
            with patch.object(self.daemon, "_count_steps", count_steps):
                refreshed = self.daemon.scan_conversations("local", 1, force=True)
            self.assertEqual(refreshed[0]["step_count"], 2)
            return old_count

        with patch.object(self.server.time, "monotonic", side_effect=[100, 101, 102]):
            with patch.object(self.daemon, "_count_steps", side_effect=slow_count):
                self.daemon.scan_conversations("local", 1)
            cached = self.daemon.scan_conversations("local", 1)
        self.assertEqual(cached[0]["step_count"], 2)

    def test_remote_cache_keeps_newer_refresh(self):
        from subprocess import CompletedProcess

        node = "ssh:mock"
        fresh = CompletedProcess([], 0, '[{"id":"new"}]')
        stale = CompletedProcess([], 0, '[{"id":"old"}]')

        def slow_scan(*args, **kwargs):
            with patch.object(self.server, "run_ssh", return_value=fresh):
                self.daemon.scan_conversations(node, 1, force=True)
            return stale

        with patch.object(self.server.time, "monotonic", side_effect=[100, 101, 102]):
            with patch.object(self.server, "run_ssh", side_effect=slow_scan) as remote:
                self.daemon.scan_conversations(node, 1)
                cached = self.daemon.scan_conversations(node, 1)
        remote.assert_called_once()
        self.assertEqual(cached, [{"id": "new"}])

    def test_tail_uses_same_newlines_as_scan_and_status(self):
        rows = ['{"step_index":1}', '{"step_index":2}', '{"step_index":3}']
        path = self.transcript("mixed", rows[0] + "\r\n" + rows[1] + "\r" + rows[2])
        self.assertEqual(self.daemon.scan_conversations("local", 1)[0]["step_count"], 3)
        self.assertEqual(self.server._transcript_tail(path, 2), rows[-2:])
        self.assertEqual(self.daemon._get_step_info("local", "mixed")[0], 3)
        steps = self.daemon.get_session_transcript("mixed", limit=2)
        self.assertEqual([step["step_index"] for step in steps], [2, 3])

    def test_tail_reads_utf8_across_blocks_and_skips_blank_lines(self):
        data = "first\n \r\n" + "中" * 60000 + "\r\nlast"
        path = self.transcript("test", data)
        for limit in (0, 1, 2, 3, 8):
            expected = ["first", "中" * 60000, "last"][-limit:] if limit else []
            self.assertEqual(self.server._transcript_tail(path, limit), expected)
        with patch("builtins.open", return_value=io.BytesIO(data.encode())) as opened:
            with patch.object(opened.return_value, "read", wraps=opened.return_value.read) as read:
                self.assertEqual(self.server._transcript_tail(path, 1), ["last"])
                read.assert_called_once_with(65536)

    def test_status_recovers_previous_record_after_partial_append(self):
        rows = [json.dumps({"step_index": i, "content": "hello"}) for i in range(10)]
        self.transcript("test", "\n\n".join(rows) + "\n{")
        self.assertEqual(self.daemon._get_step_info("local", "test")[0], 9)
        self.assertEqual([r["step_index"] for r in self.daemon.get_session_transcript("test", limit=3)], [8, 9])
        for args in (["test"], ["--transcript", "test", "3"]):
            output = io.StringIO()
            with patch("os.path.expanduser", return_value=str(self.brain)), patch.object(
                sys, "argv", ["remote_status.py", *args]
            ), contextlib.redirect_stdout(output):
                try:
                    runpy.run_path(str(Path(__file__).with_name("remote_status.py")))
                except SystemExit as exc:
                    self.assertEqual(exc.code, 0)
            data = json.loads(output.getvalue())
            if args[0] == "--transcript":
                self.assertEqual([r["step_index"] for r in data["steps"]], [8, 9])
            else:
                self.assertEqual(data["total_steps"], 11)
                self.assertEqual(data["step_index"], 9)

    def test_remote_scan_counts_nonblank_records_and_keeps_preview(self):
        self.transcript("test", '\n{"type":"USER_INPUT","content":"first"}\n\n{}\n')
        output = io.StringIO()
        with patch("os.path.expanduser", return_value=str(self.brain)), patch.object(
            sys, "argv", ["remote_scan.py"]
        ), contextlib.redirect_stdout(output):
            runpy.run_path(str(Path(__file__).with_name("remote_scan.py")))
        result = json.loads(output.getvalue())[0]
        self.assertEqual(result["step_count"], 2)
        self.assertEqual(result["preview"], "first")
