import os
import subprocess

from cfbs.git import ls_remote
from cfbs.utils import is_a_commit_hash


def test_ls_remote():
    commit = ls_remote("https://github.com/cfengine/masterfiles.git", "master")
    print(commit)
    assert commit is not None
    assert is_a_commit_hash(commit)


def _git_repo(path):
    os.makedirs(path)
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.check_call(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t"] + args, cwd=path
        )
    return (
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path).decode().strip()
    )


def test_ls_remote_exact_ref(tmp_path):
    repo = str(tmp_path / "repo")
    main = _git_repo(repo)

    def git(*args):
        subprocess.check_call(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t"] + list(args), cwd=repo
        )
        return (
            subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
            .decode()
            .strip()
        )

    git("branch", "-M", "main")
    # `a/main` sorts before `main`, and would match `git ls-remote <repo> main`:
    other = git("checkout", "-q", "-b", "a/main")
    other = git("commit", "-q", "--allow-empty", "-m", "other")
    git("checkout", "-q", "main")
    git("tag", "-a", "-m", "annotated", "v1.0", main)

    assert other != main
    assert ls_remote(repo, "main") == main
    assert ls_remote(repo, "a/main") == other
    # The commit, not the annotated tag object:
    assert ls_remote(repo, "v1.0") == main
    assert ls_remote(repo, "HEAD") == main
    # Full ref names, also resolving annotated tags to the commit:
    assert ls_remote(repo, "refs/heads/a/main") == other
    assert ls_remote(repo, "refs/tags/v1.0") == main
    # A tag or branch named `HEAD` doesn't take the place of the default branch (newer
    # git refuses `git tag HEAD`, but such refs can still exist, e.g. pushed by older git):
    git("update-ref", "refs/tags/HEAD", other)
    git("update-ref", "refs/heads/HEAD", other)
    assert ls_remote(repo, "HEAD") == main
    assert ls_remote(repo, "nonexistent") is None
    assert ls_remote(str(tmp_path / "nonexistent"), "main") is None


def test_ls_remote_does_not_take_url_for_option(monkeypatch, tmp_path):
    # Without `--`, git would take this URL for an option, and list the remote of
    # the current directory's repository instead, running the injected command
    # because that remote is a local path:
    repo = str(tmp_path / "repo")
    _git_repo(repo)
    work = str(tmp_path / "work")
    _git_repo(work)
    subprocess.check_call(["git", "remote", "add", "origin", repo], cwd=work)
    monkeypatch.chdir(work)
    marker = str(tmp_path / "pwned")
    assert ls_remote("--upload-pack=touch %s;false" % marker, "HEAD") is None
    assert not os.path.exists(marker)
