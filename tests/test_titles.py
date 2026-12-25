"""Tests for finding a session's title without reading its whole transcript into memory.
Run from the repo root: python3 -m unittest discover -s tests -t ."""
import json
import os
import tempfile
import unittest
from unittest import mock

import cc_dashboard as cw
import notify_needs_input as nn


def title_line(title):
    return json.dumps({"type": "ai-title", "aiTitle": title}) + "\n"


def filler(n, size=200):
    return "".join(json.dumps({"type": "user", "message": {"content": "x" * size, "n": i}}) + "\n" for i in range(n))


class TranscriptTitle(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "s.jsonl")

    def write(self, text, mode="w"):
        with open(self.path, mode) as f:
            f.write(text)

    def test_latest_title_wins(self):
        self.write(title_line("Old task") + filler(3) + title_line("New task") + filler(2))
        self.assertEqual(nn.transcript_title(self.path), "New task")

    def test_no_title_is_none(self):
        self.write(filler(5))
        self.assertIsNone(nn.transcript_title(self.path))

    def test_missing_file_is_none(self):
        self.assertIsNone(nn.transcript_title(self.path + ".gone"))

    def test_titles_before_start_are_not_looked_at(self):
        self.write(title_line("Old task") + filler(3))
        start = os.path.getsize(self.path)
        self.write(filler(3), mode="a")
        self.assertIsNone(nn.transcript_title(self.path, start=start))
        self.write(title_line("New task"), mode="a")
        self.assertEqual(nn.transcript_title(self.path, start=start), "New task")


class TitleFarBack(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "s.jsonl")

    def test_found_across_many_small_blocks_with_lines_cut_at_block_edges(self):
        with open(self.path, "w") as f:
            f.write(filler(2) + title_line("Far back") + filler(60, size=37))
        for block in (64, 100, 333, 4096):
            with mock.patch.object(nn, "TITLE_BLOCK", block):
                self.assertEqual(nn.transcript_title(self.path), "Far back", block)

    def test_reads_blocks_not_the_whole_file(self):
        with open(self.path, "w") as f:
            f.write(title_line("Far back") + filler(400))
        reads = []
        real_open = open

        class Spy:
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.fh.close()

            def seek(self, *a):
                return self.fh.seek(*a)

            def read(self, n=-1):
                reads.append(n)
                return self.fh.read(n)

        with mock.patch.object(nn, "TITLE_BLOCK", 1024), \
                mock.patch("builtins.open", lambda p, m="r", *a, **k: Spy(real_open(p, m, *a, **k))):
            self.assertEqual(nn.transcript_title(self.path), "Far back")
        self.assertTrue(reads and all(0 <= n <= 1024 for n in reads), reads[:5])


class DashboardTitleCache(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "s.jsonl")
        cw._titles.clear()

    def append(self, text):
        with open(self.path, "a") as f:
            f.write(text)

    def test_keeps_the_title_when_new_lines_have_none_and_takes_a_newer_one(self):
        self.append(title_line("First") + filler(3))
        self.assertEqual(cw.title_for(self.path), "First")
        self.append(filler(3))
        with mock.patch.object(cw, "transcript_title", wraps=cw.transcript_title) as spy:
            self.assertEqual(cw.title_for(self.path), "First")
            self.assertGreater(spy.call_args.kwargs["start"], 0)  # only the added bytes were searched
        self.append(title_line("Second"))
        self.assertEqual(cw.title_for(self.path), "Second")

    def test_a_rewritten_shorter_file_is_read_again(self):
        self.append(title_line("First") + filler(5))
        cw.title_for(self.path)
        with open(self.path, "w") as f:
            f.write(title_line("Fresh"))
        self.assertEqual(cw.title_for(self.path), "Fresh")


if __name__ == "__main__":
    unittest.main()
