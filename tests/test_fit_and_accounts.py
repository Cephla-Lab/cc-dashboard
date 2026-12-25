"""Tests for fitting the list to the window height and for the account column.
Run from the repo root: python3 -m unittest discover -s tests -t ."""
import unittest

import cc_dashboard as cw


def row(n, group="waiting", urgent=False, age=60, account=""):
    return cw.Row(session_id=f"s{n}", group=group, title=f"Task {n}", project="proj",
                  label="needs you" if urgent else "working" if group == "working" else "finished",
                  urgent=urgent, age=age, tty=None, number=n, account=account)


class FitRows(unittest.TestCase):
    def test_everything_fits_when_there_is_room(self):
        rows = [row(1), row(2), row(3, group="working")]
        kept, hidden = cw.fit_rows(rows, 20)
        self.assertEqual(([r.session_id for r in kept], hidden), (["s1", "s2", "s3"], 0))

    def test_longest_idle_finished_go_first_and_blocked_and_working_stay(self):
        rows = [row(1, urgent=True, age=9000), row(2, age=30), row(3, age=600), row(4, age=7200),
                row(5, group="working")]
        # 5 rows + 2 headings + 1 blank line = 8; at 7 lines two finished rows must go (plus the "not shown" line)
        kept, hidden = cw.fit_rows(rows, 7)
        self.assertEqual([r.session_id for r in kept], ["s1", "s2", "s5"])
        self.assertEqual(hidden, 2)
        self.assertEqual([r.number for r in kept], [1, 2, 3])  # keys go to the rows on screen only

    def test_hidden_rows_get_one_line_saying_so(self):
        lines = cw.render([row(1)], 120, hidden=3)
        self.assertIn("3 finished sessions idle longest not shown", lines[-1])


class AccountColumn(unittest.TestCase):
    def test_shown_when_sessions_have_an_account(self):
        lines = cw.render([row(1, account="alex"), row(2, account="sam")], 120)
        self.assertIn("alex", lines[1])
        self.assertIn("sam", lines[2])

    def test_absent_when_no_session_has_one(self):
        with_account = cw.render([row(1, account="alex")], 120)[1]
        without = cw.render([row(1)], 120)[1]
        self.assertLess(len(without), len(with_account))


if __name__ == "__main__":
    unittest.main()
