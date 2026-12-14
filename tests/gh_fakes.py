import subprocess

OPTIONS = {"input": None, "capture_output": True, "text": True}  # how `gh.runner` calls gh


class FakeGh:
    """`subprocess.run` as the gh transport calls it. `outputs` is one reply for every call, or
    each command's reply by the start of its arguments; `fail` is what gh writes when it fails."""

    def __init__(self, outputs="", fail=None):
        self.outputs, self.fail = outputs, fail
        self.calls = []
        self.envs = []
        self.options = []  # every keyword but env, for each call

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        self.envs.append(kwargs.get("env"))
        self.options.append({k: v for k, v in kwargs.items() if k != "env"})
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        if isinstance(self.outputs, str):
            return subprocess.CompletedProcess(args, 0, self.outputs, "")
        key = next(k for k in self.outputs if " ".join(args[1:]).startswith(k))
        return subprocess.CompletedProcess(args, 0, self.outputs[key], "")
