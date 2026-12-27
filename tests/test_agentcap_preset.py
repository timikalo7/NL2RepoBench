"""Offline checks for scripts/agentcap_claude.py. Run: python3 -m unittest tests.test_agentcap_preset"""

import contextlib
import io
import shlex
import unittest

from claude.runner import ALLOWED_TOOLS, CLAUDE_CODE_VERSION, DISALLOWED_TOOLS
from scripts.agentcap_claude import main

BASE = ["job", "--model", "qwen", "--base-url", "http://172.17.0.1:4000", "--api-key-name", "LITELLM_MASTER_KEY",
        "--context-window", "262144"]


def _run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(argv)
    return shlex.split(out.getvalue())


def _values(words, flag):
    return dict(words[i + 1].split("=", 1) for i, word in enumerate(words) if word == flag)


class PresetTest(unittest.TestCase):
    def test_options_match_the_backend(self):
        options = _values(_run(BASE), "--ak")
        self.assertEqual(options, {"version": CLAUDE_CODE_VERSION, "allowed_tools": ",".join(ALLOWED_TOOLS),
                                   "disallowed_tools": ",".join(DISALLOWED_TOOLS)})

    def test_environment(self):
        self.assertEqual(_values(_run(BASE + ["--max-tokens", "32000"]), "--ae"), {
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "262144", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "262144",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "32000", "DISABLE_AUTOUPDATER": "1"})

    def test_scrub_is_left_out(self):
        # Claude Code refuses to start with the scrub on when the image has no bubblewrap, and AgentCAP's has none.
        self.assertNotIn("SCRUB", " ".join(_run(BASE)))

    def test_optional_and_passed_through_flags(self):
        words = _run(BASE + ["--max-turns", "2", "--effort", "high", "--task-names", "jsonlines"])
        self.assertEqual(_values(words, "--ak")["max_turns"], "2")
        self.assertEqual(words[words.index("--effort") + 1], "high")
        self.assertEqual(words[-2:], ["--task-names", "jsonlines"])

    def test_bad_input_is_refused_and_a_pasted_key_is_not_shown(self):
        pasted = [word if word != "LITELLM_MASTER_KEY" else "sk-secret-value" for word in BASE]
        for argv in (pasted, BASE[:-1] + ["0"], BASE + ["--max-turns", "-1"]):
            err = io.StringIO()
            with self.subTest(argv=argv), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                main(argv)
            self.assertNotIn("sk-secret-value", err.getvalue())


if __name__ == "__main__":
    unittest.main()
