"""Windows support (and the helpers it shares with other OSes), tested on any OS.

Where a test needs Windows, it fakes sys.platform, or Windows' path rules: os.path is
ntpath on Windows and posixpath elsewhere, so ntpath, imported directly, has them on any OS.
"""

import ntpath
import os
import shutil
import subprocess
import sys

import pytest

from cfbs.build import _localize_file_inputs
from cfbs.internal_file_management import _clone_and_checkout
from cfbs.utils import CFBSExitError, cli_tool_present, run_program


def _write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _git_repo(path, files):
    """A git repository at `path` with `files` committed. Returns the commit's hash."""
    for name, text in files.items():
        _write(os.path.join(path, name), text)
    git = [
        "git",
        "-C",
        path,
        "-c",
        "user.name=cfbs",
        "-c",
        "user.email=cfbs@example.com",
    ]
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(
        git + ["-c", "commit.gpgsign=false", "commit", "-q", "-m", "x"], check=True
    )
    head = subprocess.run(
        git + ["rev-parse", "HEAD"], check=True, stdout=subprocess.PIPE
    )
    return head.stdout.decode().strip()


def test_localized_file_inputs_use_slashes_on_windows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("out/masterfiles")
    _write(str(tmp_path / "deploy.sh"), "echo hi\n")
    input_data = [{"type": "file", "variable": "script", "response": "deploy.sh"}]
    with monkeypatch.context() as m:
        m.setattr(os, "sep", "\\")
        m.setattr(os.path, "relpath", ntpath.relpath)
        localized = _localize_file_inputs("script", input_data, "out/masterfiles", [])
    assert localized == ["services/cfbs/deploy.sh"]
    assert input_data[0]["response"] == "$(sys.inputdir)/services/cfbs/deploy.sh"


def test_run_program(tmp_path):
    result = run_program(
        [sys.executable, "-c", "import os; print(os.getcwd())"],
        directory=str(tmp_path),
    )
    assert os.path.realpath(result.stdout.decode().strip()) == os.path.realpath(
        str(tmp_path)
    )


def test_run_program_failure_with_undecodable_output():
    code = "import sys; sys.stdout.buffer.write(b'oops \\xff'); sys.exit(2)"
    with pytest.raises(CFBSExitError, match="oops"):
        run_program([sys.executable, "-c", code])


def test_run_program_missing_program():
    with pytest.raises(CFBSExitError, match="Command not found"):
        run_program(["cfbs-test-no-such-program"])


def test_cli_tool_present():
    assert cli_tool_present(sys.executable)
    assert not cli_tool_present("cfbs-test-no-such-program")


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_clone_and_checkout(tmp_path):
    source = str(tmp_path / "source repo")
    commit = _git_repo(source, {"policy.cf": "bundle agent x {}\n"})
    clone = str(tmp_path / "it's a clone")  # a shell would split or choke on these
    _clone_and_checkout(source, clone, commit)
    with open(os.path.join(clone, "policy.cf")) as f:
        assert f.read() == "bundle agent x {}\n"
