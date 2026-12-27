"""Offline checks for the claude backend. Run: python3 -m unittest tests.test_claude_backend"""

import json
import os
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

from claude import config
from claude.config import model_environment, resolve_model
from claude.runner import ALLOWED_TOOLS, DISALLOWED_TOOLS, SECCOMP_PROFILE, _claude_arguments, _docker_arguments, _gateway_env, _options
from claude.session_summary import summarize_run

INIT = {"type": "system", "subtype": "init", "model": "m", "tools": ["Bash", "Read"], "claude_code_version": "2.1.325"}
HOOK = {"type": "system", "subtype": "hook_started", "hook_name": "SessionStart"}
TOOL_USE = {"type": "assistant", "parent_tool_use_id": None,
            "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}


def _result(subtype, is_error, **extra):
    return {"type": "result", "subtype": subtype, "is_error": is_error, "num_turns": 3,
            "session_id": "s", "total_cost_usd": 0, "usage": {}, "modelUsage": {"m": {}},
            "permission_denials": [], **extra}


class StreamTestCase(unittest.TestCase):
    def _write(self, lines):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        handle.write("\n".join(lines) + "\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return Path(handle.name)


class SummarizeRunTest(StreamTestCase):
    def test_success_stream_completes(self):
        path = self._write([json.dumps(e) for e in (INIT, TOOL_USE, _result("success", False))])
        summary = summarize_run(path)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["delegations"], 0)
        self.assertEqual(summary["claude_code_version"], "2.1.325")

    def test_max_turns_is_incomplete(self):
        path = self._write([json.dumps(e) for e in (INIT, _result("error_max_turns", True, errors=["max turns"]))])
        summary = summarize_run(path)
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(summary["result_subtype"], "error_max_turns")

    def test_truncated_file_is_incomplete_without_raising(self):
        path = self._write([json.dumps(INIT), json.dumps(TOOL_USE), '{"type": "assistant", "mess'])
        summary = summarize_run(path)
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(summary["unparsable_lines"], 1)

    def test_init_found_by_type_not_position(self):
        path = self._write([json.dumps(e) for e in (HOOK, INIT, _result("success", False))])
        self.assertEqual(summarize_run(path)["model"], "m")

    def test_delegation_counted(self):
        sub = {"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": []}}
        agent = {"type": "assistant", "parent_tool_use_id": None,
                 "message": {"content": [{"type": "tool_use", "name": "Agent", "input": {}}]}}
        path = self._write([json.dumps(e) for e in (INIT, sub, agent, _result("success", False))])
        self.assertEqual(summarize_run(path)["delegations"], 2)

    def test_unicode_line_separators_do_not_split_an_event(self):
        for separator in "\u2028\u2029\u0085":
            with self.subTest(separator=hex(ord(separator))):
                result = _result("success", False, result=f"a{separator}b")
                path = self._write([json.dumps(INIT), json.dumps(result, ensure_ascii=False)])
                summary = summarize_run(path)
                self.assertEqual((summary["status"], summary["unparsable_lines"]), ("completed", 0))

    def test_missing_file(self):
        self.assertEqual(summarize_run(Path("/nonexistent/stdout.jsonl"))["status"], "incomplete")


class MalformedEventTest(StreamTestCase):
    """Malformed events must give `incomplete` with an error, never an exception."""

    def _summary(self, *lines):
        return summarize_run(self._write([json.dumps(INIT), *lines]))

    def _assert_malformed(self, summary):
        self.assertEqual(summary["status"], "incomplete")
        self.assertTrue(any("Malformed" in error for error in summary["errors"]), summary["errors"])

    def test_wrong_types_are_reported(self):
        success = json.dumps(_result("success", False))
        for name in ([], {}, 5, None):
            block = {"type": "tool_use", "name": name}
            with self.subTest(name=name):
                self._assert_malformed(self._summary(json.dumps({"type": "assistant", "message": {"content": [block]}}),
                                                     success))
        for kind in ([], {}, 5):
            with self.subTest(type=kind):
                self._assert_malformed(self._summary(json.dumps({"type": kind}), success))
        for field in ("permission_denials", "errors"):
            for value in (5, "abc", {"a": 1}, True):
                with self.subTest(field=field, value=value):
                    self._assert_malformed(self._summary(json.dumps(_result("success", False, **{field: value}))))

    def test_deep_nesting_is_reported(self):
        for depth in (3000, 200_000):
            deep = "[" * depth + "]" * depth
            for line in (deep, '{"type": "result", "subtype": "success", "is_error": false, "usage": %s}' % deep):
                with self.subTest(depth=depth, line=line[:20]):
                    self._assert_malformed(self._summary(line, json.dumps(_result("success", False))))

    def test_summary_can_always_be_saved(self):
        path = self._write([json.dumps(INIT), json.dumps(_result("success", False, session_id="a\ud800b"))[:-1]
                            + ', "total_cost_usd": 1e999}'])
        summary = summarize_run(path)
        self.assertEqual((summary["session_id"], summary["total_cost_usd"]), ("a?b", None))
        json.dumps(summary, ensure_ascii=False, allow_nan=False).encode("utf-8")

    def test_missing_optional_fields_are_not_malformed(self):
        self.assertEqual(self._summary('{"type": "result", "subtype": "success", "is_error": false}')["errors"], [])
        self.assertEqual(self._summary("{}", "[]", json.dumps(_result("success", False, errors=None)))["errors"], [])


class LaunchArgumentsTest(unittest.TestCase):
    def test_prompt_follows_p_and_disallowed_tools_last(self):
        args = _claude_arguments({"model": "m"}, {"prompt": "do it", "max_turns": 2})
        self.assertEqual(args[:2], ["-p", "do it"])
        self.assertEqual(args[-len(DISALLOWED_TOOLS) - 1:], ["--disallowedTools", *DISALLOWED_TOOLS])
        self.assertIn("Bash(claude *)", args)
        start = args.index("--allowedTools")
        self.assertEqual(args[start:start + len(ALLOWED_TOOLS) + 1], ["--allowedTools", *ALLOWED_TOOLS])

    def test_gateway_env_rejects_reserved_and_secret_names(self):
        self.assertEqual(_gateway_env({"API_TIMEOUT_MS": "600000"}), ["API_TIMEOUT_MS=600000"])
        for bad in ({"ANTHROPIC_BASE_URL": "x"}, {"MY_API_KEY": "x"}, {"lower": "x"}, {"A": 1}):
            with self.assertRaises(ValueError):
                _gateway_env(bad)


    def test_budget_must_be_positive_and_finite(self):
        for good in (1, 0.5, 10 ** 400):
            self.assertEqual(_options({"max_budget_usd": good})["max_budget_usd"], good)
        # json.load accepts NaN, Infinity and 1e999, so a config file can hold them.
        for bad in ("NaN", "Infinity", "-Infinity", "1e999", "0", "-1", "true", '"5"', "null"):
            with self.subTest(budget=bad), self.assertRaisesRegex(ValueError, "max_budget_usd"):
                _options({"max_budget_usd": json.loads(bad)})


class DockerArgumentsTest(unittest.TestCase):
    def setUp(self):
        self.args = _docker_arguments(Path("/w"), Path("/h"), {"model": "m", "context_window": 262144},
                                      {"ANTHROPIC_AUTH_TOKEN": "dummy-value", "ANTHROPIC_BASE_URL": "http://h:4000"},
                                      {"prompt": "p", "gateway_env": ["API_TIMEOUT_MS=1"]}, {"id": "sha256:img"})

    def test_security_options_and_no_privilege(self):
        self.assertIn(f"seccomp={SECCOMP_PROFILE}", self.args)
        self.assertIn("systempaths=unconfined", self.args)
        self.assertTrue(SECCOMP_PROFILE.is_file())
        for forbidden in ("--privileged", "--cap-add", "seccomp=unconfined"):
            self.assertNotIn(forbidden, self.args)
        self.assertEqual(self.args[:2], ["--init", "--user"])

    def test_secrets_passed_by_name_only(self):
        self.assertNotIn("dummy-value", " ".join(self.args))
        self.assertIn("ANTHROPIC_AUTH_TOKEN", self.args)
        self.assertIn("ANTHROPIC_BASE_URL", self.args)

    def test_image_precedes_claude_arguments(self):
        position = self.args.index("sha256:img")
        self.assertEqual(self.args[position + 1:position + 3], ["-p", "p"])
        self.assertIn("API_TIMEOUT_MS=1", self.args[:position])
        self.assertEqual(self.args[position - 2:position], ["--add-host", "host.docker.internal:host-gateway"])

    def test_seccomp_profile_extends_default(self):
        profile = json.loads(SECCOMP_PROFILE.read_text())
        self.assertEqual(profile["defaultAction"], "SCMP_ACT_ERRNO")
        added = profile["syscalls"][-1]
        self.assertEqual(sorted(added["names"]),
                         ["clone", "mount", "pivot_root", "sethostname", "umount2", "unshare"])
        self.assertNotIn("includes", added)


class ResolveModelTest(unittest.TestCase):
    def setUp(self):
        os.environ["CLAUDE_TEST_KEY"] = "dummy-value"
        self.addCleanup(os.environ.pop, "CLAUDE_TEST_KEY")

    def test_bearer_strips_v1_and_sets_window(self):
        public, secret = resolve_model({"moduleName": "q", "baseUrl": "http://h:4000/v1/", "authHeader": "bearer",
                                        "apiKeyEnv": "CLAUDE_TEST_KEY", "contextWindow": 262144})
        self.assertEqual(secret, {"ANTHROPIC_AUTH_TOKEN": "dummy-value", "ANTHROPIC_BASE_URL": "http://h:4000"})
        self.assertIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW=262144", model_environment(public))
        self.assertNotIn("dummy-value", json.dumps(public))

    def _resolve(self, url):
        return resolve_model({"moduleName": "q", "baseUrl": url, "apiKeyEnv": "CLAUDE_TEST_KEY"})

    def test_baseurl_with_credentials_is_rejected_without_printing_them(self):
        for url in ("http://user:hunter2@h:4000", "http://hunter2@h", "https://:hunter2@h/v1", "http://@h",
                    "http://h/v1?api_key=hunter2", "http://h/#hunter2",
                    "http://user:1/hunter2@h", "http://user%3Ahunter2%40h", "http://h/v1;key=hunter2",
                    "http://user:hunter2@ho\u2100st",  # urlparse's own error quotes the user and password.
                    "http://user:hunter2@[zz]", "http://user:hunter2@h:notaport", "ftp://user:hunter2@h"):
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                self._resolve(url)
            shown = "".join(traceback.format_exception(caught.exception))
            self.assertNotIn("hunter2", shown)
            self.assertIn("baseUrl", str(caught.exception))

    def test_baseurl_must_be_a_clean_url_with_a_host(self):
        for url in (None, 5, "", "h:4000", "http://", "http://:80", "http://h ", " http://h", "http://h\n", "http://h\0",
                    "http://\xa0", "http://h\u2028", "http://h\ud800"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "baseUrl"):
                self._resolve(url)
        self.assertEqual(self._resolve("http://[::1]:4000/a/v1")[0]["base_url"], "http://[::1]:4000/a")

    def test_short_window_on_a_claude_model_warns(self):
        for model, window, warns in (("claude-x", 99_999, True), ("claude-x", 100_000, False), ("q", 1, False)):
            entry = {"moduleName": model, "baseUrl": "http://h", "apiKeyEnv": "CLAUDE_TEST_KEY", "contextWindow": window}
            with self.subTest(model=model, window=window), mock.patch.object(config.logger, "warning") as warning:
                resolve_model(entry)
                self.assertEqual(warning.called, warns)

    def test_baseurl_required_without_fallback(self):
        os.environ["NL2REPO_BASE_URL"] = "http://127.0.0.1:9"
        self.addCleanup(os.environ.pop, "NL2REPO_BASE_URL")
        with self.assertRaises(ValueError):
            resolve_model({"moduleName": "q", "baseUrl": "", "apiKeyEnv": "CLAUDE_TEST_KEY"})


if __name__ == "__main__":
    unittest.main()
