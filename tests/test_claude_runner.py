"""Fake-Docker checks of _run_task and start_claude. Run: python3 -m unittest tests.test_claude_runner"""

import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from claude import runner
from tests.fake_docker import FakeDocker

KEY = "dummy-secret-value"
INIT = {"type": "system", "subtype": "init", "claude_code_version": runner.CLAUDE_CODE_VERSION}


def stream(subtype="success", is_error=False, **extra) -> bytes:
    events = (INIT, {"type": "result", "subtype": subtype, "is_error": is_error, **extra})
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


GOOD = stream()
LEFTOVER_FOLDERS = {".claude/agents", ".claude/commands", ".claude/.cc-writes", ".claude", "node_modules/.bin", "node_modules"}


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)  # _run_task and run_batch write below the working directory.
        self.directory = Path(directory.name).resolve()
        (self.directory / "spec.md").write_bytes(b"Build it.\r\n")
        self.task = SimpleNamespace(proName="demo", md="spec.md", testCaseCount=10)
        self.docker = FakeDocker(self, runner.CLAUDE_CODE_VERSION)
        environment = mock.patch.dict(os.environ, {"CLAUDE_TEST_KEY": KEY})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
            os.environ.pop(name, None)

    counter = itertools.count()

    def run_task(self, timeout=30, evaluate=False, **options) -> dict:
        options = {"prompt": "do it", "gateway_env": [], "task_timeout_seconds": timeout, **options}
        return runner._run_task(f"run-{next(self.counter)}", self.task, {"model": "m"},
                                {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_BASE_URL": "http://h:4000"},
                                options, {"tag": "t", "id": "sha256:img", "harness_revision": "r"}, evaluate)

    def saved_text(self) -> str:
        """Everything written below the working directory."""
        return "\n".join(p.read_text(errors="replace") for p in self.directory.rglob("*") if p.is_file())


class RunTaskTest(RunnerTestCase):
    def test_layout_and_result(self):
        self.docker.play(GOOD)
        result = self.run_task()
        run_dir = self.directory / "workspaces" / result["task_uuid"]
        self.assertEqual((run_dir / "workspace" / "start.md").read_bytes(), b"Build it.\r\n")
        self.assertEqual((run_dir / "prompt.txt").read_text(), "do it\n")
        self.assertEqual((run_dir / "stdout.jsonl").read_bytes(), GOOD)
        self.assertTrue((run_dir / "claude-home" / "config").is_dir())
        self.assertTrue((run_dir / "claude-home" / "user").is_dir())
        self.assertEqual(result["workspace_path"], str(run_dir / "workspace"))
        self.assertEqual(result["session_logs_path"], str(run_dir / "claude-home" / "config" / "projects"))
        self.assertEqual(result["container_name"], f"claude-{result['task_uuid']}")
        self.assertEqual(result["image"], {"tag": "t", "id": "sha256:img", "harness_revision": "r"})
        self.assertEqual((result["status"], result["claude"]["status"]), ("completed", "completed"))
        self.assertEqual((result["evaluation_status"], result["score"]), ("skipped", None))
        self.assertEqual(self.docker.verbs(), ["create", "start", "inspect", "rm"])
        create = self.docker.calls()[0]["argv"]
        self.assertIn(f"{run_dir / 'workspace'}:/workspace:rw", create)
        self.assertIn(f"{run_dir / 'claude-home'}:/claude-home:rw", create)

    def test_prompt_is_saved_as_utf8(self):
        self.docker.play(GOOD)
        with mock.patch.object(Path, "write_text", autospec=True) as write_text:
            self.run_task()
        self.assertEqual(write_text.call_args.kwargs["encoding"].lower(), "utf-8")

    def test_secret_goes_only_into_the_environment_of_docker_create(self):
        self.docker.play(GOOD)
        result = self.run_task()
        calls = self.docker.calls()
        self.assertEqual(calls[0]["secrets"], {"ANTHROPIC_API_KEY": KEY, "ANTHROPIC_AUTH_TOKEN": None,
                                               "ANTHROPIC_BASE_URL": "http://h:4000"})
        self.assertNotIn("ANTHROPIC_API_KEY", os.environ)
        for call in calls:
            self.assertNotIn(KEY, " ".join(call["argv"]))
        self.assertNotIn(KEY, json.dumps(result) + self.saved_text())

    def test_docker_failures_give_a_failed_result(self):
        failures = {
            "create fails": dict(create=1), "attach fails": dict(start=1), "inspect fails": dict(inspect=1),
            "cleanup fails": dict(rm=1), "nonzero exit": dict(state={"ExitCode": 1}),
            "out of memory": dict(state={"OOMKilled": True}), "daemon error": dict(state={"Error": "boom"}),
            "still running": dict(state={"Running": True, "Status": "running"}),
        }
        for name, plan in failures.items():
            with self.subTest(name):
                self.docker.play(GOOD, **plan)
                result = self.run_task(evaluate=True)
                # "skipped": a failed run must not reach the evaluator, which could fail it for another reason.
                self.assertEqual((result["status"], result["evaluation_status"], result["score"]),
                                 ("failed", "skipped", None))
                self.assertEqual(self.docker.verbs()[-1], "rm")

    def test_timeout_stops_the_container_and_fails(self):
        self.docker.play(GOOD, sleep=20)
        result = self.run_task(timeout=1)
        self.assertEqual((result["generation_status"], result["status"]), ("timeout", "failed"))
        self.assertEqual(result["claude"]["status"], "completed")  # Even a finished stream does not rescue it.
        self.assertEqual(self.docker.verbs(), ["create", "start", "stop", "inspect", "rm"])

    def test_bad_streams_fail_after_a_clean_exit(self):
        for data in (b"", GOOD[:-20], stream("error_max_turns", True), stream("success", True), b"\xff\xfe\n",
                     GOOD.replace(b'"init"', b'"other"'), stream(permission_denials=5)):
            with self.subTest(data[-60:]):
                self.docker.play(data)
                result = self.run_task(evaluate=True)
                self.assertEqual((result["generation_status"], result["status"]), ("completed", "failed"))
                self.assertEqual((result["evaluation_status"], result["score"]), ("skipped", None))

    def test_only_completed_runs_are_evaluated(self):
        with mock.patch.object(runner, "evaluate_result", side_effect=lambda result, task, enabled: result) as evaluate:
            for enabled in (True, False):
                self.docker.play(GOOD)
                result = self.run_task(evaluate=enabled)
                evaluate.assert_called_with(result, self.task, enabled)


class LeftoversTest(RunnerTestCase):
    """The sandbox's empty placeholders go before grading; nothing else does."""

    def play(self, fill, **options) -> tuple:
        """Run a task whose container calls fill(workspace); return the result and the paths the grader would see."""
        container, seen = runner.run_batch_container, []

        def run(arguments, name, run_dir, timeout, env):
            fill(run_dir / "workspace")
            return container(arguments, name, run_dir, timeout, env=env)

        def grade(result, task, enabled):
            root = Path(result["workspace_path"])
            seen.extend(sorted(str(path.relative_to(root)) for path in root.rglob("*")))
            return result

        with mock.patch.object(runner, "run_batch_container", run), mock.patch.object(runner, "evaluate_result", grade):
            return self.run_task(**options), seen

    @staticmethod
    def leave_placeholders(workspace):
        for name in runner.SANDBOX_LEFTOVERS:
            path = workspace / name
            if name in LEFTOVER_FOLDERS:
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.touch()

    def test_all_placeholders_are_removed_and_recorded_before_grading(self):
        self.docker.play(GOOD)
        result, seen = self.play(self.leave_placeholders)
        self.assertEqual(seen, ["start.md"])
        self.assertEqual(result["claude"]["removed_leftovers"], list(runner.SANDBOX_LEFTOVERS))
        self.assertEqual(result["status"], "completed")

    def test_a_clean_workspace_records_nothing(self):
        self.docker.play(GOOD)
        result, seen = self.play(lambda workspace: None)
        self.assertEqual((seen, result["claude"]["removed_leftovers"]), (["start.md"], []))

    def test_files_with_content_and_unlisted_names_stay(self):
        def fill(workspace):
            self.leave_placeholders(workspace)
            (workspace / "package.json").write_text("{}")
            (workspace / "node_modules" / "left-pad").mkdir()
            (workspace / ".claude" / "agents" / "a.md").touch()
            (workspace / "scripts").mkdir()
            (workspace / "pkg").mkdir()
            (workspace / "pkg" / "__init__.py").touch()
            (workspace / "pkg" / ".env").touch()

        self.docker.play(GOOD)
        result, seen = self.play(fill)
        self.assertEqual(seen, [".claude", ".claude/agents", ".claude/agents/a.md", "node_modules", "node_modules/left-pad",
                                "package.json", "pkg", "pkg/.env", "pkg/__init__.py", "scripts", "start.md"])
        kept = {".claude", ".claude/agents", "node_modules", "package.json"}
        self.assertEqual(result["claude"]["removed_leftovers"], [n for n in runner.SANDBOX_LEFTOVERS if n not in kept])

    def test_symlinks_are_neither_followed_nor_removed(self):
        outside = self.directory / "outside"
        (outside / ".bin").mkdir(parents=True)
        (outside / "agents").mkdir()
        (outside / "empty").touch()

        def fill(workspace):
            (workspace / ".env").symlink_to(outside / "empty")
            (workspace / ".npmrc").symlink_to("missing")
            (workspace / "node_modules").symlink_to(outside)
            (workspace / ".claude").symlink_to(outside)

        self.docker.play(GOOD)
        result, _ = self.play(fill)
        workspace = Path(result["workspace_path"])
        self.assertEqual(result["claude"]["removed_leftovers"], [])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), [".bin", "agents", "empty"])
        for name in (".env", ".npmrc", "node_modules", ".claude"):
            self.assertTrue((workspace / name).is_symlink(), name)

    def test_leftovers_after_a_symlinked_folder_are_still_removed(self):
        def fill(workspace):
            (workspace / ".claude").symlink_to(self.directory)
            (workspace / "node_modules" / ".bin").mkdir(parents=True)

        self.docker.play(GOOD)
        result, seen = self.play(fill)
        self.assertEqual(result["claude"]["removed_leftovers"], ["node_modules/.bin", "node_modules"])
        self.assertEqual(seen, [".claude", "start.md"])

    def test_failed_and_stopped_runs_are_cleaned_too(self):
        for plan, options in ((dict(start=1), {}), (dict(sleep=20), {"timeout": 1})):
            with self.subTest(plan):
                self.docker.play(GOOD, **plan)
                result, seen = self.play(self.leave_placeholders, **options)
                self.assertEqual((result["status"], seen), ("failed", ["start.md"]))
                self.assertEqual(result["claude"]["removed_leftovers"], list(runner.SANDBOX_LEFTOVERS))

    def test_a_leftover_that_cannot_be_removed_does_not_fail_the_run(self):
        self.docker.play(GOOD)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            result, seen = self.play(self.leave_placeholders)
        self.assertEqual(result["status"], "completed")
        self.assertIn("package.json", seen)
        self.assertEqual(result["claude"]["removed_leftovers"], [n for n in runner.SANDBOX_LEFTOVERS if n in LEFTOVER_FOLDERS])


class DecisionTableTest(unittest.TestCase):
    """status is `completed` in exactly one row: clean container, successful stream, clean removal."""

    def test_run_status(self):
        rows = itertools.product(("completed", "failed", "timeout", "error"), ("completed", "incomplete"),
                                 (None, "Container removal failed; see container.log"))
        for generation, summary, cleanup in rows:
            with self.subTest(generation=generation, summary=summary, cleanup=cleanup):
                only_row = (generation, summary, cleanup) == ("completed", "completed", None)
                self.assertEqual(runner._run_status(generation, summary, cleanup),
                                 "completed" if only_row else "failed")

    def test_stream_status(self):
        malformed = {"type": []}
        rows = itertools.product((True, False), (None, "success", "error_max_turns", "error_during_execution"),
                                 (False, True, None, 0, "false"), (True, False))
        for has_init, subtype, is_error, has_malformed in rows:
            events = [INIT] * has_init + [malformed] * has_malformed
            if subtype:
                events.append({"type": "result", "subtype": subtype, "is_error": is_error})
            with self.subTest(events=events), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "stdout.jsonl"
                path.write_text("\n".join(map(json.dumps, events)))
                summary = runner.summarize_run(path)
                only_row = has_init and subtype == "success" and is_error is False and not has_malformed
                self.assertEqual(summary["status"], "completed" if only_row else "incomplete")
                self.assertEqual(summary["errors"] == [], only_row)


class StartClaudeTest(RunnerTestCase):
    def setUp(self):
        super().setUp()
        self.docker.play(GOOD)
        self.uid = self.start(mock.patch("os.getuid", return_value=1234))
        self.start(mock.patch("runner.test_data_list", [self.task]))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def config(self, **changes) -> dict:
        entry = {"moduleName": "m", "baseUrl": "http://h:4000/v1", "apiKeyEnv": "CLAUDE_TEST_KEY",
                 "proNameList": ["demo"], **changes.pop("entry", {})}
        return {"evaluate": False, "startPro": [entry], **changes}

    def test_batch_runs_and_saves_each_result(self):
        config = self.config(max_pool_size=2, entry={"proNameList": ["demo", "demo"], "contextWindow": 262144})
        results = runner.start_claude(config)
        self.assertEqual([r["status"] for r in results], ["completed", "completed"])
        self.assertEqual(len({r["task_uuid"] for r in results}), 2)
        saved = [json.loads(p.read_text()) for p in (self.directory / "result").glob("*.json")]
        self.assertEqual(len(saved), 2)
        for result in saved:
            self.assertEqual((result["backend"], result["module_name"], result["pro_name"]), ("claude", "m", "demo"))
            self.assertEqual(result["image"], {"tag": runner.DEFAULT_IMAGE, "id": "sha256:img",
                                               "harness_revision": runner.CLAUDE_CODE_VERSION})
        create = next(call for call in self.docker.calls() if call["argv"][0] == "create")
        self.assertEqual(create["secrets"]["ANTHROPIC_BASE_URL"], "http://h:4000")
        self.assertIn("CLAUDE_CODE_MAX_CONTEXT_TOKENS=262144", create["argv"])
        self.assertIn(f"1234:{os.getgid()}", create["argv"])
        self.assertNotIn(KEY, self.saved_text())

    def test_invalid_configuration_starts_no_container(self):
        bad = [
            self.config(max_pool_size=0), self.config(evaluate="yes"), self.config(startPro=[]),
            self.config(claude=[]), self.config(claude={"unknown": 1}), self.config(claude={"image": ""}),
            self.config(claude={"image": 5}), self.config(claude={"max_turns": 0}),
            self.config(claude={"task_timeout_seconds": 0}), self.config(claude={"max_budget_usd": 0}),
            self.config(claude={"prompt_file": "missing.txt"}), self.config(claude={"prompt_file": "empty.txt"}),
            self.config(claude={"prompt_file": 5}), self.config(claude={"gateway_env": []}),
            self.config(entry={"sk": "x"}), self.config(entry={"protocol": "openai-completions"}),
            self.config(entry={"authHeader": "basic"}), self.config(entry={"authHeader": []}),
            self.config(entry={"reasoningEffort": "extreme"}), self.config(entry={"reasoningEffort": []}),
            self.config(entry={"apiKeyEnv": "CLAUDE_UNSET_KEY"}), self.config(entry={"apiKeyEnv": "NOT-A-NAME"}),
            self.config(entry={"maxTokens": 0}), self.config(entry={"contextWindow": 1.5}),
        ]
        # One bad entry stops the whole batch, even after a good one.
        bad.append({**self.config(), "startPro": self.config()["startPro"] + self.config(entry={"sk": "x"})["startPro"]})
        Path("empty.txt").write_text(" \n")
        for config in bad:
            with self.subTest(config), self.assertRaises(ValueError):
                runner.start_claude(config)
        self.assertEqual(self.docker.verbs(), [])
        self.assertFalse(Path("workspaces").exists())

    def test_options_reach_the_command(self):
        Path("prompt.txt").write_text("  custom prompt \n")
        runner.start_claude(self.config(
            claude={"image": "custom:1", "prompt_file": "prompt.txt", "max_turns": 7, "max_budget_usd": 1.5,
                    "gateway_env": {"API_TIMEOUT_MS": "1000"}},
            entry={"authHeader": "bearer", "reasoningEffort": "high", "maxTokens": 100}))
        image, create = self.docker.calls()[:2]
        self.assertEqual(image["argv"], ["image", "inspect", "custom:1"])
        self.assertEqual(create["secrets"]["ANTHROPIC_AUTH_TOKEN"], KEY)
        text = "\0".join(create["argv"])
        for pair in (["-p", "custom prompt"], ["--max-turns", "7"], ["--max-budget-usd", "1.5"], ["--effort", "high"],
                     ["--env", "API_TIMEOUT_MS=1000"], ["--env", "CLAUDE_CODE_MAX_OUTPUT_TOKENS=100"]):
            self.assertIn("\0".join(pair), text)

    def test_defaults_and_job_arguments(self):
        for config, pool_size, evaluate in ((self.config(), 1, False), (self.config(max_pool_size=3, evaluate=True), 3, True)):
            with mock.patch.object(runner, "run_batch") as run_batch, mock.patch.object(runner, "_run_task") as run_task:
                runner.start_claude(config)
                jobs, workers = run_batch.call_args.args
                self.assertEqual(workers, pool_size)
                self.assertRegex(jobs[0].task_uuid, r"\Ademo-m-[0-9a-f]{32}\Z")
                jobs[0].run()
                self.assertIs(run_task.call_args.args[-1], evaluate)

    def test_root_is_refused(self):
        self.uid.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "root"):
            runner.start_claude(self.config())
        self.assertEqual(self.docker.verbs(), [])

    def test_missing_seccomp_profile_is_refused(self):
        with mock.patch.object(runner, "SECCOMP_PROFILE", Path("missing.json")), self.assertRaises(RuntimeError):
            runner.start_claude(self.config())
        self.assertEqual(self.docker.verbs(), [])

    def test_image_problems_start_no_container(self):
        for plan, error in ((dict(image=1), RuntimeError), (dict(labels={}), ValueError),
                            (dict(labels={"org.nl2repobench.harness-revision": "2.0.0"}), ValueError)):
            with self.subTest(plan):
                self.docker.play(GOOD, **plan)
                with self.assertRaises(error):
                    runner.start_claude(self.config())
                self.assertEqual(self.docker.verbs(), ["image"])
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}), self.assertRaisesRegex(RuntimeError, "build_claude"):
            runner.start_claude(self.config())


if __name__ == "__main__":
    unittest.main()
