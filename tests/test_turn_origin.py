"""Agent-sent prompts, on synthetic sessions."""

import json
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sources"))
import session_excerpt as x  # noqa: E402
from turn_origin import agent_sent  # noqa: E402

NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
PROMPT = "Please pause the overnight benchmark now, keep it resumable, and report the last finished item to me."


def ago(**kw):
    return NOW - timedelta(**kw)


def send(text):
    return json.dumps({"command": f'rex send -b block:x "{text}" enter'})


class Origin(unittest.TestCase):
    def sent(self, text, *calls):
        return agent_sent([("t", "b", NOW, text)], calls)

    def test_ways_of_sending(self):
        for command in ('rex send -b block:x "{}" enter', "rex -S host send -b x '{}'",
                        "cd /x\ntmux -L s send-keys -t p -l '{}'", 'cd /x && claude --model m -p "{}"',
                        "codex exec -m x '{}'", "cat <<'E' | claude -p > out.txt\n{}\nE", 'subprocess.run(["agy", "-p", "{}"])',
                        'subprocess.run(["rex", "send", "{}"])'):
            with self.subTest(command):
                call = ("a", ago(seconds=20), "Bash", json.dumps({"command": command.replace("{}", PROMPT)}))
                self.assertEqual(self.sent(PROMPT, call), {"t": "a"})

    def test_quoting_and_punctuation(self):
        text = PROMPT.replace(", ", " \u2014 ")
        self.assertEqual(self.sent(text, ("a", ago(seconds=20), "Bash", send(text.replace(" \u2014 ", " \u2014\n")))),
                         {"t": "a"})

    def test_words_without_a_send_stay_the_readers(self):
        for tool, call in {
            "Write": send(PROMPT),
            "TodoWrite": PROMPT,
            "Agent": json.dumps({"prompt": PROMPT}),
            "Bash": f"cat > handoff.md <<'EOF'\n{PROMPT}\nEOF",
            "shell": f"cd pi-pulse; mkdir -p x; grep -rn '{PROMPT}' .",
            None: send(PROMPT),
            "exec_command": f"cat > handoff.md <<'EOF'\nRun claude -p later. To start, paste:\n{PROMPT}\nEOF\ngit status",
            "local_shell": f"tmux send-keys -t w C-c; tee q.txt <<E\n{PROMPT}\nE",
            "exec": f'text(ALL.find(t => t.name == "automations_update")); store("q", `{PROMPT}`)',
        }.items():
            with self.subTest(tool):
                self.assertEqual(self.sent(PROMPT, ("a", ago(seconds=20), tool, call)), {})

    def test_the_send_must_fit_the_turn(self):
        words = PROMPT.split()
        cases = {
            "same session": ("b", ago(seconds=20), send(PROMPT)),
            "afterwards": ("a", NOW + timedelta(seconds=30), send(PROMPT)),
            "too early": ("a", ago(minutes=11), send(PROMPT)),
            "partial": ("a", ago(seconds=20), send(" ".join(words[:-4]))),
            "no time": ("a", None, send(PROMPT)),
        }
        for name, (session, when, text) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.sent(PROMPT, (session, when, "Bash", text)), {})
        for when in (ago(minutes=9), NOW + timedelta(seconds=4)):
            self.assertEqual(self.sent(PROMPT, ("a", when, "Bash", send(PROMPT))), {"t": "a"})

    def test_two_sends_do_not_add_up(self):
        half = len(PROMPT.split()) // 2
        parts = [" ".join(PROMPT.split()[:half + 5]), " ".join(PROMPT.split()[half - 5:])]
        self.assertEqual(self.sent(PROMPT, *[("a", ago(seconds=9), "Bash", send(p)) for p in parts]), {})

    def test_latest_sender_is_reported(self):
        calls = [("a", ago(minutes=1), "Bash", send(PROMPT)), ("c", ago(minutes=5), "Bash", send(PROMPT))]
        self.assertEqual(self.sent(PROMPT, *calls), {"t": "a"})
        self.assertEqual(self.sent(PROMPT, *reversed(calls)), {"t": "a"})

    def test_a_path_alone_is_no_match(self):
        for text in ("Open /Users/reader/reports/2026/model-review/figures/loss-by-epoch-final-version.html",
                     "Read https://example.org/blog/2026/01/05/why-small-models-lose-track-of-long-contexts"):
            self.assertEqual(self.sent(text, ("a", ago(seconds=5), "Bash", send(text))), {})

    def test_scheduled_prompts(self):
        prompt = f"{PROMPT} Then wait for a reply before you start on any of the remaining items in the queue."
        rest = prompt[len(PROMPT):]
        whole = ("a", ago(days=6), "CronCreate", json.dumps({"prompt": prompt}))
        self.assertEqual(self.sent(prompt, whole), {"t": "a"})
        store = ("a", ago(days=6, minutes=1), "exec", f'store("prompt", `{rest}`)')
        update = ("a", ago(days=6), "exec", f'let p=`{PROMPT}`+load("prompt"); tools.x__automations_update({{p}})')
        self.assertEqual(self.sent(prompt, store, update), {"t": "a"})
        self.assertEqual(self.sent(prompt, update), {})
        self.assertEqual(self.sent(prompt, ("c", *store[1:]), update), {})
        # Earlier calls count only when the scheduling call loads stored text.
        plain = (*update[:3], update[3].replace('load("prompt")', '" Be brief."'))
        self.assertEqual(self.sent(prompt, store, plain), {})
        # Without its opening in the scheduling call, it was not what ran.
        drafts = ("a", ago(days=6, minutes=1), "exec", f"cat > plan.md <<E\n{prompt}\nE")
        other = ("a", ago(days=6), "exec", "tools.x__automations_update({prompt: 'Check the mail.' + load('x')})")
        self.assertEqual(self.sent(prompt, drafts, other), {})

    def test_short_prompts_must_match_in_full(self):
        text = "Gate one packet is ready"
        self.assertEqual(self.sent(text, ("a", ago(seconds=5), "Bash", send(text))), {"t": "a"})
        self.assertEqual(self.sent(text, ("a", ago(seconds=5), "Bash", send("Gate one packet is late"))), {})
        for call in (send(f"Fix the parser. {text}"), send(f"{text}. Report back."), f"rex send x hi; echo {text}"):
            self.assertEqual(self.sent(text, ("a", ago(seconds=5), "Bash", call)), {})
        self.assertEqual(self.sent("Yes, do it", ("a", ago(seconds=5), "Bash", send("yes, do it"))), {})

    def test_repetitive_text_is_cheap(self):
        start = time.perf_counter()
        table = "0 " * 20000
        agent_sent([(i, "b", NOW, "0 " * 900) for i in range(5)], [("a", ago(seconds=1), "Bash", send(table))])
        for text in ("a." * 50000, "ab-" * 30000):
            agent_sent([("t", "b", NOW, text)], [("a", ago(seconds=1), "Bash", send(text))])
        self.assertLess(time.perf_counter() - start, 2)


class Rendering(unittest.TestCase):
    def entry(self, turns, sent):
        return {"header": "h", "answers": [], "turns": [["", t, ""] for t in turns], "sent": set(sent),
                "when": 1, "recent": True}

    def test_label_and_length(self):
        text = x.render(self.entry(["mine " * 60, "theirs " * 60], [1]), 0)
        self.assertIn("- mine", text)
        line = next(l for l in text.splitlines() if "from another agent" in l)
        self.assertLess(len(line), 220)

    def test_agent_turns_give_way_to_the_readers(self):
        turns = [f"sent {i}." for i in range(60)] + [f"said {i}." for i in range(30)]
        text = x.render(self.entry(turns, range(60)), 0)
        for i in range(30):
            self.assertIn(f"- said {i}.", text)
        self.assertEqual(text.count("(from another agent)"), 10)
        self.assertIn("[50 prompts from other agents omitted]", text)

    def test_unattended_sessions_shrink_first(self):
        mine, theirs = self.entry(["w " * 300], []), self.entry(["w " * 300], [0])
        for e in (mine, theirs):
            e["answers"] = [("Final answer", "z" * 2000)]
        mine["when"] = 0  # older, and still kept in full
        full = sum(len(x.render(e, 0).encode()) + 1 for e in (mine, theirs))
        self.assertEqual(x.fit([mine, theirs], full - 1), [0, 1])

    def test_unattended_sessions_are_left_out_first(self):
        mine, theirs = self.entry(["w " * 300], []), self.entry(["w " * 300], [0])
        mine["when"], mine["recent"] = 0, False
        brief = sum(len(x.render(e, 2).encode()) + 1 for e in (mine, theirs))
        self.assertEqual(x.fit([mine, theirs], brief - 1), [2, x.OMIT])

    def test_a_session_without_turns_is_not_an_agents(self):
        empty, mine = self.entry([], []), self.entry(["w " * 300], [])
        empty["answers"] = [("Final answer", "z" * 2000)]
        mine["when"] = 0
        full = sum(len(x.render(e, 0).encode()) + 1 for e in (empty, mine))
        self.assertEqual(x.fit([empty, mine], full - 1)[0], 0)

    def test_skill_text_is_not_the_reader(self):
        text = '<skill name="log" location="/x">\nEnd with </skill>.\nLong instructions.\n</skill>\n\nfor yesterday'
        self.assertEqual(x.reader_turn(text), "/log for yesterday")


if __name__ == "__main__":
    unittest.main()
