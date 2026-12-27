"""A stand-in `docker` command for offline tests: it records each call and plays back a scripted container."""

import json
import os
import sys
import tempfile
from pathlib import Path

SCRIPT = '''#!{python} -IS
import json, os, sys, time
here = {here!r}
plan = json.load(open(here + "/plan.json"))
verb = sys.argv[1]
record = {{"argv": sys.argv[1:], "secrets": {{n: os.environ.get(n) for n in plan["watch"]}}}}
with open(here + "/calls.jsonl", "a") as log:
    log.write(json.dumps(record) + "\\n")
if verb == "create":
    print("container-id")
elif verb == "start":
    sys.stdout.buffer.write(open(here + "/stream", "rb").read())
    sys.stdout.flush()
    time.sleep(plan["sleep"])
elif verb == "image":
    print(json.dumps([{{"Id": "sha256:img", "Config": {{"Labels": plan["labels"]}}}}]))
elif verb == "inspect":
    print(json.dumps([{{"State": plan["state"]}}]))
sys.exit(plan["exit"].get(verb, 0))
'''


class FakeDocker:
    """Put a scripted `docker` first on PATH until the test ends."""

    def __init__(self, test, version: str):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.version = version
        script = self.path / "docker"
        script.write_text(SCRIPT.format(python=sys.executable, here=str(self.path)))
        script.chmod(0o755)
        path = os.environ["PATH"]
        test.addCleanup(os.environ.__setitem__, "PATH", path)
        os.environ["PATH"] = f"{self.path}{os.pathsep}{path}"
        self.play()

    def play(self, stream: bytes = b"", sleep: float = 0, state: dict = None, labels: dict = None, **exits):
        """Script the next container; `exits` maps a docker verb to its exit code."""
        state = {"Running": False, "Status": "exited", "ExitCode": 0, "OOMKilled": False, "Error": "", **(state or {})}
        if labels is None:
            labels = {"org.nl2repobench.harness-revision": self.version}
        plan = {"sleep": sleep, "state": state, "labels": labels, "exit": exits,
                "watch": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"]}
        (self.path / "plan.json").write_text(json.dumps(plan))
        (self.path / "stream").write_bytes(stream)
        (self.path / "calls.jsonl").write_text("")

    def calls(self) -> list:
        return [json.loads(line) for line in (self.path / "calls.jsonl").read_text().splitlines()]

    def verbs(self) -> list:
        return [call["argv"][0] for call in self.calls()]
