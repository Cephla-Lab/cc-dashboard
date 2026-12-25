"""Tests for session_cost.py and the dashboard's cost columns. Run from the repo root: python3 -m unittest discover -s tests -t ."""
import json
import os
import tempfile
import time
import unittest

import cc_dashboard as cw
import session_cost as sc

FABLE = "claude-fable-5-2"


def assistant(msg_id, model=FABLE, when="2026-12-25T07:00:00.000Z", out=100, inp=10, read=1000, w5=0, w1h=0, searches=0):
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": w5 + w1h,
             "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1h},
             "server_tool_use": {"web_search_requests": searches}}
    return {"type": "assistant", "timestamp": when, "message": {"id": msg_id, "model": model, "usage": usage}}


def write_lines(path, entries, mode="w"):
    with open(path, mode) as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


class UsageCost(unittest.TestCase):
    def test_fable_prices_each_token_kind(self):
        u = assistant("m", inp=1_000_000, out=1_000_000, read=1_000_000, w5=1_000_000, w1h=1_000_000)["message"]["usage"]
        self.assertAlmostEqual(sc.usage_cost(FABLE, u), 8 + 40 + 0.2 + 10 + 16)

    def test_web_searches_cost_a_cent_each(self):
        u = assistant("m", inp=0, out=0, read=0, searches=3)["message"]["usage"]
        self.assertAlmostEqual(sc.usage_cost(FABLE, u), 0.03)

    def test_entry_without_the_split_counts_cache_writes_as_5_minute(self):
        u = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1_000_000}
        self.assertAlmostEqual(sc.usage_cost(FABLE, u), 10.0)

    def test_unknown_model_has_no_price(self):
        self.assertIsNone(sc.usage_cost("claude-future-9", {"output_tokens": 5}))


class FileReading(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "s.jsonl")

    def test_one_request_written_as_several_entries_counts_once(self):
        write_lines(self.path, [assistant("m1", out=5), assistant("m1", out=100), assistant("m2", out=100)])
        f = sc.FileUsage(self.path)
        f.refresh()
        self.assertEqual(len(f.by_id), 2)
        self.assertEqual(f.by_id["m1"][2], 10 + 100 + 1000)  # the fullest copy's tokens

    def test_lines_added_later_are_read_on_the_next_refresh(self):
        write_lines(self.path, [assistant("m1")])
        f = sc.FileUsage(self.path)
        f.refresh()
        write_lines(self.path, [assistant("m2")], mode="a")
        f.refresh()
        self.assertEqual(set(f.by_id), {"m1", "m2"})

    def test_half_written_last_line_waits_until_complete(self):
        line = json.dumps(assistant("m2"))
        write_lines(self.path, [assistant("m1")])
        with open(self.path, "a") as fh:
            fh.write(line[:20])
        f = sc.FileUsage(self.path)
        f.refresh()
        self.assertEqual(set(f.by_id), {"m1"})
        with open(self.path, "a") as fh:
            fh.write(line[20:] + "\n")
        f.refresh()
        self.assertEqual(set(f.by_id), {"m1", "m2"})

    def test_other_entries_and_torn_lines_are_skipped(self):
        with open(self.path, "w") as fh:
            fh.write('{"type":"user","message":{"content":"hi"}}\n{"type":"assistant", "usage" broken\n')
        write_lines(self.path, [assistant("m1")], mode="a")
        f = sc.FileUsage(self.path)
        f.refresh()
        self.assertEqual(set(f.by_id), {"m1"})


class SessionTotals(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "abc.jsonl")
        os.makedirs(os.path.join(self.dir, "abc", "subagents"))
        self.now = sc.parse_time("2026-12-25T08:00:00Z")

    def test_subagents_count_and_old_requests_stay_out_of_the_window(self):
        write_lines(self.path, [assistant("old", when="2026-12-25T07:00:00Z", out=1_000_000, read=0, inp=0),
                                assistant("new", when="2026-12-25T07:45:00Z", out=1_000_000, read=0, inp=0)])
        write_lines(os.path.join(self.dir, "abc", "subagents", "agent-1.jsonl"),
                    [assistant("sub", when="2026-12-25T07:50:00Z", out=1_000_000, read=0, inp=0)])
        s = sc.SessionUsage(self.path)
        s.refresh()
        summary = s.summary(self.now)
        self.assertAlmostEqual(summary["usd"], 120.0)
        self.assertAlmostEqual(summary["usd_30m"], 80.0)
        self.assertEqual(summary["tokens_30m"], 2_000_000)

    def test_unknown_models_are_listed_and_cost_nothing(self):
        write_lines(self.path, [assistant("m", model="claude-future-9")])
        s = sc.SessionUsage(self.path)
        s.refresh()
        summary = s.summary(self.now)
        self.assertEqual(summary["usd"], 0.0)
        self.assertEqual(summary["unknown_models"], ["claude-future-9"])


class CostTrackerTests(unittest.TestCase):
    def test_reads_each_watched_session_and_forgets_closed_ones(self):
        d = tempfile.mkdtemp()
        a, b = os.path.join(d, "a.jsonl"), os.path.join(d, "b.jsonl")
        write_lines(a, [assistant("m1", out=1_000_000, read=0, inp=0)])
        write_lines(b, [assistant("m2", out=2_000_000, read=0, inp=0)])
        t = sc.CostTracker()
        t.watch({"A": a, "B": b})
        self.assertIsNone(t.get("A"))  # nothing read yet
        t.update(now=sc.parse_time("2026-12-25T09:00:00Z"))
        self.assertAlmostEqual(t.get("A")["usd"], 40.0)
        self.assertAlmostEqual(t.get("B")["usd"], 80.0)
        t.watch({"A": a})
        t.update(now=sc.parse_time("2026-12-25T09:00:00Z"))
        self.assertIsNone(t.get("B"))


class CostColumns(unittest.TestCase):
    def row(self, n, cost=None, group="waiting"):
        return cw.Row(session_id=f"s{n}", group=group, title=f"Task {n}", project="proj", label="finished",
                      urgent=False, age=60, tty=None, number=n, account="alex", cost=cost)

    def test_format_cost(self):
        self.assertEqual(cw.format_cost(None), "…")
        self.assertEqual(cw.format_cost(0), "")
        self.assertEqual(cw.format_cost(0.004), "")
        self.assertEqual(cw.format_cost(0.43), "$0.43")
        self.assertEqual(cw.format_cost(23.144), "$23.14")
        self.assertEqual(cw.format_cost(492.03), "$492")
        self.assertEqual(cw.format_cost(2911.09), "$2,911")
        self.assertEqual(cw.format_cost(123456), "$123k")

    def test_cost_cells_line_up_under_their_headings(self):
        rows = [self.row(1, {"usd_30m": 23.14, "usd": 492.03}), self.row(2, {"usd_30m": 0.0, "usd": 2911.09}),
                self.row(3, None)]
        lines = cw.render(rows, 160, show_cost=True)
        heading = lines[0]
        self.assertIn("30 min", heading)
        self.assertIn("total", heading)
        end_30 = heading.index("30 min") + len("30 min")
        end_total = heading.index("total") + len("total")
        self.assertEqual(lines[1][:end_30].rstrip()[-6:], "$23.14")
        self.assertEqual(lines[1][:end_total].rstrip()[-4:], "$492")
        self.assertEqual(lines[2][:end_total].rstrip()[-6:], "$2,911")
        self.assertEqual(lines[3][:end_30].rstrip()[-1:], "…")

    def test_no_cost_columns_unless_asked(self):
        lines = cw.render([self.row(1, {"usd_30m": 1.0, "usd": 2.0})], 160)
        self.assertNotIn("$", "".join(lines))
        self.assertNotIn("30 min", lines[0])

    def test_lines_never_exceed_the_width(self):
        rows = [self.row(1, {"usd_30m": 23.14, "usd": 492.03})]
        rows[0].needs = "a long question " * 10
        for width in (60, 80, 120):
            self.assertTrue(all(len(l) <= width for l in cw.render(rows, width, show_cost=True)), width)

    def test_footer_sums_the_known_costs(self):
        rows = [self.row(1, {"usd_30m": 20.0, "usd": 400.0}), self.row(2, {"usd_30m": 3.5, "usd": 2000.0}),
                self.row(3, None)]
        self.assertEqual(cw.cost_footer(rows), "API-price cost: $23.50 last 30 min, $2,400 total (1 still reading)")
        self.assertEqual(cw.cost_footer([self.row(1, None)]), "API-price cost: reading transcripts…")


if __name__ == "__main__":
    unittest.main()
