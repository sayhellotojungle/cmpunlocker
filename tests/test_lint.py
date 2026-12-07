import shutil
import subprocess

import pytest

import repo

SCRIPTS = repo.sh_files()
IDS = [repo.rel(p) for p in SCRIPTS]
assert SCRIPTS


def run(*cmd):
    return subprocess.run(cmd, cwd=repo.ROOT, capture_output=True, text=True)


@pytest.mark.parametrize("script", SCRIPTS, ids=IDS)
def test_bash_syntax(script):
    # repo.bash(), not "bash": on Windows the name on PATH can be the WSL launcher, which
    # never starts a Linux process, so every script in the tree would "fail" the same way.
    if repo.bash() is None:
        pytest.skip("no bash that runs a script here: there is no syntax to check")
    r = run(repo.bash(), "-n", str(script))
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("script", SCRIPTS, ids=IDS)
def test_shellcheck(script):
    # Skipped rather than failed where shellcheck is absent, so that the suite says
    # something useful on a machine without it instead of burying real failures under one
    # per script.  The gate this project is judged on is the Linux box, which has it: a
    # run that reports no skips there is the run that counts.
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck is not installed here")
    r = run("shellcheck", str(script))
    assert r.returncode == 0, r.stdout
