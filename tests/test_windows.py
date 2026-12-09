"""Windows support (and the helpers it shares with other OSes), tested on any OS.

Where a test needs Windows, it fakes sys.platform, or Windows' path rules: os.path is
ntpath on Windows and posixpath elsewhere, so ntpath, imported directly, has them on any OS.
"""

import io
import json
import ntpath
import os
import shutil
import subprocess
import sys
import tarfile
import types
import zipfile

import pytest

import cfbs.internal_file_management as internal_file_management
import cfbs.utils
from cfbs.build import _localize_file_inputs, _perform_append_step
from cfbs.internal_file_management import _clone_and_checkout, _extract, fetch_archive
from cfbs.utils import (
    CFBSExitError,
    _windows_posix_shell,
    cli_tool_present,
    file_sha256,
    long_path,
    run_program,
    sh,
    touch,
)


def _write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _tar(path, files):
    with tarfile.open(path, "w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def _serve(monkeypatch, tmp_path, archive):
    """fetch_archive downloads `archive` (a local file) whatever the URL."""

    def fake_fetch_url(url, target, checksum=None):
        shutil.copyfile(archive, target)
        return file_sha256(target)

    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path / "global"))
    monkeypatch.setattr(internal_file_management, "fetch_url", fake_fetch_url)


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


def test_long_path_is_unchanged_elsewhere(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert long_path("some/dir/") == "some/dir/"


def test_long_path_on_windows(monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        m.setattr(os.path, "abspath", ntpath.abspath)
        results = [
            long_path(path)
            for path in (
                "C:\\a\\b",
                "C:\\a\\b/",
                "C:/a/./b",
                "\\\\server\\share\\x",
                "\\\\?\\C:\\done",
            )
        ]
    assert results == [
        "\\\\?\\C:\\a\\b",
        "\\\\?\\C:\\a\\b\\",  # a trailing separator ("into this directory") is kept
        "\\\\?\\C:\\a\\b",
        "\\\\?\\UNC\\server\\share\\x",
        "\\\\?\\C:\\done",
    ]


def test_windows_posix_shell_is_found_next_to_git(tmp_path, monkeypatch):
    git = str(tmp_path / "Git" / "cmd" / "git.exe")
    _write(git)
    _write(str(tmp_path / "Git" / "bin" / "sh.exe"))
    monkeypatch.setattr(
        shutil, "which", lambda name: git if name == "git" else "/elsewhere/sh"
    )
    expected = os.path.join(os.path.realpath(str(tmp_path)), "Git", "bin", "sh.exe")
    assert _windows_posix_shell() == expected


def test_windows_posix_shell_falls_back_to_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "git" else "sh")
    assert _windows_posix_shell() == "sh"


def test_sh_on_windows_runs_a_posix_shell(monkeypatch):
    posix_shell = shutil.which("sh")
    monkeypatch.setattr(cfbs.utils, "_windows_posix_shell", lambda: posix_shell)
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        result = sh("A='a b' && echo \"$A\"")
    assert result.stdout.strip() == b"a b"


def test_sh_on_windows_without_a_posix_shell(monkeypatch):
    monkeypatch.setattr(cfbs.utils, "_windows_posix_shell", lambda: None)
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        with pytest.raises(CFBSExitError, match="POSIX shell"):
            sh("echo hi")


def test_sh_failure_with_undecodable_output():
    with pytest.raises(CFBSExitError, match="Command failed"):
        sh("printf '\\377'; exit 3")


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


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_clone_and_checkout_keeps_line_endings(tmp_path, monkeypatch):
    source = str(tmp_path / "source")
    files = {".gitattributes": "* text=auto\n", "policy.cf": "a\nb\n"}
    commit = _git_repo(source, files)
    # As on Windows: autocrlf=true by Git for Windows' config, and eol's default (native)
    _write(str(tmp_path / "gitconfig"), "[core]\n\tautocrlf = true\n\teol = crlf\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    _clone_and_checkout(source, str(tmp_path / "clone"), commit)
    with open(str(tmp_path / "clone" / "policy.cf"), "rb") as f:
        assert f.read() == b"a\nb\n"


def test_touch_creates_missing_directories(tmp_path):
    path = str(tmp_path / "a" / "b" / "c.txt")
    touch(path)
    assert os.path.isfile(path)


@pytest.mark.skipif(sys.version_info < (3, 7), reason="needs TextIOWrapper.reconfigure")
@pytest.mark.skipif(not shutil.which("tar"), reason="needs tar")
def test_build_with_a_stdout_that_cant_encode_emoji(tmp_path):
    _write(str(tmp_path / "policy.cf"), "bundle agent x {}\n")
    module = {
        "name": "./policy.cf",
        "description": "Local policy",
        "added_by": "cfbs add",
        "steps": ["copy ./policy.cf services/cfbs/policy.cf"],
    }
    project = {"name": "x", "type": "policy-set", "description": "x", "build": [module]}
    _write(str(tmp_path / "cfbs.json"), json.dumps(project))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # cp1252, as Windows encodes redirected output, has no 🐿 for "ready to deploy 🐿"
    env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONPATH=root)
    result = subprocess.run(
        [sys.executable, "-m", "cfbs", "build"],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert b"ready to deploy \\U0001f43f" in result.stdout


def test_append_step(tmp_path):
    _write(str(tmp_path / "src" / "enable.cf"), "appended\n")
    _write(str(tmp_path / "dst" / "services" / "init.cf"), "original\n")
    _perform_append_step(
        ["enable.cf", "services/init.cf"],
        str(tmp_path / "src"),
        str(tmp_path / "dst"),
        "",
    )
    with open(str(tmp_path / "dst" / "services" / "init.cf")) as f:
        assert f.read() == "original\nappended\n"


def test_append_step_missing_source(tmp_path):
    with pytest.raises(CFBSExitError, match="is not a file"):
        _perform_append_step(
            ["missing.cf", "services/init.cf"], str(tmp_path), str(tmp_path), ""
        )


def test_extract_on_windows(tmp_path, monkeypatch):
    archive = str(tmp_path / "plain.tar.gz")
    _tar(archive, {"x.txt": "x", "sub/y.txt": "y"})
    destination = tmp_path / "dest"
    destination.mkdir()
    windows = types.SimpleNamespace(platform="win32")  # for _extract only
    monkeypatch.setattr(internal_file_management, "sys", windows)
    _extract(["tar", "-xzf", archive, "-C"], str(destination))
    assert sorted(os.listdir(str(destination))) == ["sub", "x.txt"]


def test_fetch_archive_moves_a_top_folder_up(tmp_path, monkeypatch):
    archive = str(tmp_path / "module.tar.gz")
    _tar(
        archive,
        {
            "top/cfbs.json": "{}",
            "top/a.txt": "a",
            "top/sub/b.txt": "b",
            "top/.hidden": "h",
        },
    )
    _serve(monkeypatch, tmp_path, archive)
    index_path, _ = fetch_archive("https://example.com/modules/module.tar.gz")
    content = os.path.dirname(index_path)
    # as `mv top/* .` did: hidden files are not moved, and the top folder is removed
    assert sorted(os.listdir(content)) == ["a.txt", "cfbs.json", "sub"]
    assert os.path.isfile(os.path.join(content, "sub", "b.txt"))


def test_fetch_archive_into_a_new_directory(tmp_path, monkeypatch):
    archive = str(tmp_path / "plain.tar.gz")
    _tar(archive, {"x.txt": "x", "sub/y.txt": "y"})
    _serve(monkeypatch, tmp_path, archive)
    directory, _ = fetch_archive(
        "https://example.com/modules/plain.tar.gz",
        directory=str(tmp_path / "new"),
        with_index=False,
    )
    assert sorted(os.listdir(directory)) == ["sub", "x.txt"]


def test_fetch_archive_merges_into_an_existing_directory(tmp_path, monkeypatch):
    archive = str(tmp_path / "plain.tar.gz")
    _tar(archive, {"x.txt": "x", "sub/y.txt": "y"})
    _serve(monkeypatch, tmp_path, archive)
    _write(str(tmp_path / "existing" / "kept.txt"))
    directory, _ = fetch_archive(
        "https://example.com/modules/plain.tar.gz",
        directory=str(tmp_path / "existing"),
        with_index=False,
    )
    assert sorted(os.listdir(directory)) == ["kept.txt", "sub", "x.txt"]


@pytest.mark.skipif(not shutil.which("unzip"), reason="needs unzip")
def test_fetch_archive_zip(tmp_path, monkeypatch):
    archive = str(tmp_path / "plain.zip")
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("x.txt", "x")
    _serve(monkeypatch, tmp_path, archive)
    directory, _ = fetch_archive(
        "https://example.com/modules/plain.zip",
        directory=str(tmp_path / "new"),
        with_index=False,
    )
    assert os.listdir(directory) == ["x.txt"]
