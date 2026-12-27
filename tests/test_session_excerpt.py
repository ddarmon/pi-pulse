"""Turn extraction, budget fitting and panel draws, on synthetic text."""

import json
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sources"))
import session_excerpt as x  # noqa: E402

DAY1, DAY2 = "2026-01-05T17:00:00+00:00", "2026-01-06T17:00:00+00:00"


def entry(i, recent=False, turns=30):
    return {"when": i, "recent": recent, "header": f"### s{i}", "answers": [("Final answer", "z" * 2000)],
            "turns": [["2026-01-05", f"turn {j} " + "y" * 600] for j in range(turns)]}


class Excerpts(unittest.TestCase):
    def test_every_turn_and_only_the_last_answer(self):
        messages = [("user", f"ask {i}", DAY1) for i in range(12)]
        messages[5:5] = [("assistant", "halfway", DAY1), ("user", "<task-notification>done", DAY1)]
        messages += [("user", "tomorrow", DAY2), ("assistant", "finished", DAY2)]
        body = x.condense(messages)
        text = x.render({"header": "h", "turns": body["turns"], "answers": [("A", body["answer"])]}, 0)
        for i in range(12):
            self.assertIn(f"ask {i}\n", text)
        self.assertEqual(text.count("[2026-01-0"), 2)
        self.assertIn("A: finished", text)
        self.assertNotIn("halfway", text)
        self.assertNotIn("task-notification", text)

    def test_question_replies_are_readable(self):
        reply = json.dumps([{"question": "Ship it?", "answer": "Not yet", "questionItemId": "q"}])
        wrap = "<send_user_message_question_reply>{}</send_user_message_question_reply>"
        self.assertEqual(x.reader_turn(wrap.format(reply)), "(asked: Ship it?) Not yet")
        self.assertIn("broken", x.reader_turn(wrap.format("broken")))

    def test_long_sessions_keep_both_ends(self):
        text = x.render(entry(0, turns=60), 0)
        self.assertIn("turn 0 ", text)
        self.assertIn("turn 59 ", text)
        self.assertIn("[20 turns omitted]", text)

    def test_budget_shortens_old_before_recent(self):
        entries = [entry(i, recent=i >= 6) for i in range(10)]
        self.assertEqual(x.fit(entries, 0), [0] * 10)
        used = lambda lv: sum(
            len(x.render(e, v).encode()) + 1 for e, v in zip(entries, lv) if v < x.OMIT)
        full = used([0] * 10)
        slight = x.fit(entries, full - 1)
        self.assertEqual(slight, [1] + [0] * 9)
        for budget in (full * 3 // 4, full // 2, full // 4, 3000, 1):
            levels = x.fit(entries, budget)
            self.assertLessEqual(used(levels), budget)
            if 0 in levels[6:]:
                self.assertNotIn(x.OMIT, levels)
        self.assertEqual(x.fit(entries, 1), [x.OMIT] * 10)

    def test_draw_is_stable_and_even(self):
        peers = ["claude", "codex", "agy"]
        answered = ["pi", *peers]
        self.assertEqual(x.draw("a:b", answered, peers), x.draw("a:b", reversed(answered), peers))
        counts = Counter(x.draw(str(i), answered, peers)[0] for i in range(6000))
        self.assertEqual(set(counts), set(peers))
        for n in counts.values():
            self.assertAlmostEqual(n / 6000, 1 / 3, delta=0.03)
        self.assertEqual(x.draw("a", ["pi", "codex"], peers), ("codex", 1.0))
        self.assertEqual(x.draw("a", ["pi"], peers), ("pi", 1.0))
        self.assertIsNone(x.draw("a", [], peers))

    def test_malformed_panels_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i, text in enumerate(("{", "[]", '{"id": "p", "rounds": [1], "sessions": {}}')):
                (Path(tmp) / f"{i}.json").write_text(text)
            self.assertEqual(x.load_panels(Path(tmp)), [])
        self.assertEqual(x.load_panels(None), [])


if __name__ == "__main__":
    unittest.main()
