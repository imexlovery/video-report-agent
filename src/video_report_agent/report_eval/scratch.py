"""Short-lived media for one evaluation. Never sweep an existing experiment."""

import argparse
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def scratch_env(parent):
    with TemporaryDirectory(prefix=".media-", dir=parent) as directory:
        scratch = str(Path(directory).resolve())
        yield dict(os.environ, VREPORT_EVAL_TMP=scratch, TMPDIR=scratch, TEMP=scratch, TMP=scratch)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("provide a foreground command after --")
    root = Path.cwd() / ".local/evals"
    if root.resolve() != root:
        parser.error("refusing a linked evaluation root")
    root.mkdir(parents=True, exist_ok=True)
    with scratch_env(root) as env:
        return subprocess.run(command, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
