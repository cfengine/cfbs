import hashlib
import os
import shutil
import subprocess
import tarfile

import pytest

from cfbs.cfbs_json import _construct_provided_module
import cfbs.internal_file_management
from cfbs.internal_file_management import (
    clone_and_checkout,
    clone_url_repo,
    fetch_archive,
    get_path_from_url,
    get_download_path,
    is_scp_like_url,
    is_supported_url,
    split_url_reference,
)
from cfbs.utils import CFBSExitError, CFBSUserError

COMMIT = "09e07dda690f5806d5f17be8e71d9fdcc51bbdf1"

URLS = [
    "https://github.com/cfengine/modules",
    "https://github.com/cfengine/modules.git",
    "https://github.com/cfengine/test-cfbs-static-repo/",  # used as `.../@<branch>`
    "ssh://git@github.com/cfengine/modules.git",
    "ssh://git@gitserver/cfengine/modules",  # host without a dot
    "ssh://git@gitserver:2222/cfengine/modules",
    "ssh://git@[::1]:2222/cfengine/modules",
    "git@github.com:cfengine/modules.git",
    "git@gitserver:modules",
    "git@[::1]:modules",
]


def test_is_scp_like_url():
    assert is_scp_like_url("git@github.com:cfengine/modules.git")
    assert is_scp_like_url("alice@gitserver:/srv/git/policy.git")
    assert is_scp_like_url("git@[::1]:modules")

    for not_scp_like in [
        "https://github.com/cfengine/modules",
        "ssh://git@github.com/cfengine/modules",
        "masterfiles",
        "masterfiles@3.21.0",
        "./local/module/",
        "/absolute/module/",
        # The user is required, to avoid ambiguity with module names:
        "github.com:cfengine/modules",
        # Windows paths:
        "C:\\Users\\alice@corp\\module",
        "C:/Users/alice@corp/module",
        "\\\\server\\alice@corp:x\\module",
        "git@github.com:org/repo\n",
        # Would be taken for an option by git:
        "--upload-pack=touch${IFS}pwned@host:x",
        "-oProxyCommand=x@host:x",
    ]:
        assert not is_scp_like_url(not_scp_like)


def test_is_supported_url():
    assert is_supported_url("https://github.com/cfengine/modules")
    assert is_supported_url("ssh://git@github.com/cfengine/modules.git")
    assert is_supported_url("git://example.com/cfengine/modules.git")
    assert is_supported_url("git@github.com:cfengine/modules.git")

    assert not is_supported_url("http://github.com/cfengine/modules")
    assert not is_supported_url("masterfiles@3.21.0")


def test_split_url_reference():
    for url in URLS:
        assert split_url_reference(url) == (url, None)
        for reference in [COMMIT, "main", "3.21.x", "feature/some.thing"]:
            assert split_url_reference(url + "@" + reference) == (url, reference)


def test_split_url_reference_errors():
    with pytest.raises(CFBSUserError):
        split_url_reference("git@github.com:cfengine/modules.git@")
    with pytest.raises(CFBSUserError):
        split_url_reference("https://github.com/cfengine/modules@main@" + COMMIT)
    for url in ("git@github.com:@main", "https://github.com/@main"):
        with pytest.raises(CFBSUserError):
            split_url_reference(url)


def test_get_path_from_url():
    for url, expected in [
        ("https://github.com/cfengine/modules", "github.com/cfengine/modules"),
        ("https://github.com/cfengine/modules.git/", "github.com/cfengine/modules"),
        ("ssh://git@github.com/cfengine/modules.git", "github.com/cfengine/modules"),
        ("git@github.com:cfengine/modules.git", "github.com/cfengine/modules"),
        ("alice@gitserver:/srv/git/policy.git", "gitserver/srv/git/policy"),
        # Other schemes, which may be in cfbs.json / an index:
        ("http://example.com/policy", "example.com/policy"),
        ("file:///srv/git/policy.git", "srv/git/policy"),
        # `:` is not allowed in file names on Windows:
        ("ssh://git@gitserver:2222/policy", "gitserver_2222/policy"),
        ("ssh://git@[::1]:2222/policy", "[__1]_2222/policy"),
        ("git@[::1]:policy", "[__1]/policy"),
        # The cache path has the host which is connected to. For https (curl),
        # the host ends at `?` / `#`, so this is not cached as github.com:
        ("https://evil.com?@github.com/org/repo", "evil.com/_@github.com/org/repo"),
        ("https://evil.com#@github.com/org/repo", "evil.com/#@github.com/org/repo"),
        # while for ssh (git), `evil.com?` is the user, and github.com is connected to:
        ("ssh://evil.com?@github.com/org/repo", "github.com/org/repo"),
        # The path must stay inside the downloads directory:
        ("https://evil.com/../../../x", "evil.com/x"),
        ("https://../../x", "x"),
        ("git@..:../../x", "x"),
        ("https://evil.com/\\Users\\x", "evil.com/_Users_x"),
        ("git@h:\\\\srv\\share\\x", "h/__srv_share_x"),
        ("https://github.com/.git", "github.com"),
        ("git@..:..", "_"),
    ]:
        assert get_path_from_url(url) == expected

    # A (Windows) path is not a URL, and must not end up outside the downloads dir:
    with pytest.raises(CFBSExitError):
        get_path_from_url("C:\\repos\\policy")


def test_get_download_path_uses_os_separators(monkeypatch, tmp_path):
    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path))
    downloads = os.path.join(str(tmp_path), "downloads")
    for url in [
        "https://github.com/cfengine/modules",
        "ssh://git@github.com/cfengine/modules.git",
        "git@github.com:cfengine/modules.git",
    ]:
        path = get_download_path({"url": url, "commit": COMMIT})
        assert path == os.path.join(
            downloads, "github.com", "cfengine", "modules", COMMIT
        )

    path = get_download_path(
        {"repo": "ssh://git@gitserver:2222/policy", "commit": COMMIT}
    )
    assert path == os.path.join(downloads, "gitserver_2222", "policy", COMMIT)
    assert os.path.isdir(os.path.dirname(path))


def test_provided_module_from_archive_url_with_at():
    url = "https://cdn.jsdelivr.net/gh/org/repo@1.0/modules.tar.gz"
    module = _construct_provided_module(
        "example",
        {"description": "Example", "steps": ["copy ./x.cf services/x.cf"]},
        url,
        COMMIT,
        None,
        "cfbs add",
    )
    assert module["url"] == url


def test_archive_download_path(monkeypatch, tmp_path):
    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path))
    downloads = os.path.join(str(tmp_path), "downloads")
    url = "https://github.com/org/repo/archive/refs/tags/1.0.tar.gz"
    path = get_download_path({"url": url, "commit": COMMIT})
    assert path == os.path.join(
        downloads, "github.com", "org", "repo", "archive", "refs", "tags", COMMIT
    )

    url = "https://example.com/../../../../outside/x.tar.gz"
    path = get_download_path({"url": url, "commit": COMMIT})
    assert path == os.path.join(downloads, "example.com", "outside", COMMIT)


def _git_repo(path):
    os.makedirs(path)
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.check_call(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t"] + args, cwd=path
        )
    return (
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path).decode().strip()
    )


def test_clone_ignores_local_directory_named_like_the_url(monkeypatch, tmp_path):
    # A directory named like an scp-like URL, e.g. shipped in a project's repo,
    # must not be cloned instead of the remote repository:
    monkeypatch.chdir(str(tmp_path))
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")  # no network access
    commit = _git_repo(str(tmp_path / "git@example.com:repo"))
    os.makedirs(str(tmp_path / "cache"))
    with pytest.raises(CFBSExitError):
        clone_and_checkout(
            "git@example.com:repo", str(tmp_path / "cache" / commit), commit
        )
    assert not os.path.exists(str(tmp_path / "cache" / commit / ".git"))


def test_fetch_archive_paths_are_contained(monkeypatch, tmp_path):
    monkeypatch.chdir(str(tmp_path))
    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path / "cfbs"))
    os.makedirs("src")
    with open("src/cfbs.json", "w") as f:
        f.write('{"name": "x", "type": "index", "provides": {}}')
    with tarfile.open("module.tar.gz", "w:gz") as tar:
        tar.add("src", arcname="module")
    with open("module.tar.gz", "rb") as f:
        checksum = hashlib.sha256(f.read()).hexdigest()

    def fake_fetch_url(url, target, checksum=None):
        shutil.copy("module.tar.gz", target)
        return checksum

    monkeypatch.setattr(
        cfbs.internal_file_management,
        "fetch_url",
        lambda url, target, c=None: fake_fetch_url(url, target, checksum),
    )
    # Without cleaning, the 4 `..` would lead from downloads/example.com/a$(...)
    # to tmp_path, and a shell would run `touch pwned`:
    url = "https://example.com/a$(touch${IFS}pwned)/../../../../escaped/x.tar.gz"
    index_path, _ = fetch_archive(url, checksum)
    downloads = os.path.realpath(os.path.join(str(tmp_path), "cfbs", "downloads"))
    assert os.path.realpath(index_path).startswith(downloads + os.sep)
    assert os.path.isfile(index_path)
    assert not os.path.exists("pwned")
    assert not os.path.exists(str(tmp_path / "escaped"))


def test_get_path_from_url_userinfo_and_case():
    for url, expected in [
        # The scheme is case insensitive, and `?` still ends the host:
        ("HTTPS://evil.com?@github.com/org/repo", "evil.com/_@github.com/org/repo"),
        # A password may contain `@`, the host is after the last one:
        ("https://user:p@ss@github.com/org/repo", "github.com/org/repo"),
        ("ssh://git@github.com:22/org/repo.git", "github.com_22/org/repo"),
        ("https://github.com/org/repo.git?x=1", "github.com/org/repo.git_x=1"),
        ("git@host:./x/../y", "host/x/y"),
    ]:
        assert get_path_from_url(url) == expected


def test_fetch_archive_extracts_to_download_path(monkeypatch, tmp_path):
    # `cfbs build` looks for an archive's contents at `get_download_path()`:
    monkeypatch.chdir(str(tmp_path))
    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path / "cfbs"))
    with open("cfbs.json", "w") as f:
        f.write('{"name": "x", "type": "index", "provides": {}}')
    with tarfile.open("module.tar.gz", "w:gz") as tar:
        tar.add("cfbs.json")
    checksum = "a" * 64

    def fake_fetch_url(url, target, c=None):
        shutil.copy("module.tar.gz", target)
        return checksum

    monkeypatch.setattr(cfbs.internal_file_management, "fetch_url", fake_fetch_url)
    for url in [
        "https://example.com:8443/files/x.tar.gz",
        "https://cdn.jsdelivr.net/gh/org/repo@1.0/x.tar.gz",
        "https://example.com/../files/x.tar.gz",
    ]:
        index_path, _ = fetch_archive(url, checksum)
        assert os.path.dirname(index_path) == get_download_path(
            {"url": url, "commit": checksum}
        )


def test_clone_does_not_take_url_for_option(tmp_path):
    # URLs from cfbs.json are cloned in `cfbs build` without validating them:
    commit = _git_repo(str(tmp_path / "src"))
    bare = str(tmp_path / "cache" / "bare.git")
    subprocess.check_call(["git", "clone", "-q", "--bare", str(tmp_path / "src"), bare])
    marker = str(tmp_path / "pwned")
    with pytest.raises(CFBSExitError):
        clone_and_checkout("--upload-pack=touch %s;false" % marker, bare, commit)
    assert not os.path.exists(marker)


def test_clone_url_repo_inaccessible(monkeypatch, tmp_path):
    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path / "cfbs"))
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")  # no network access
    url = "git@example.com:org/repo"
    # The repository can't be accessed (at all):
    for reference in (None, "main"):
        with pytest.raises(CFBSExitError) as e:
            clone_url_repo(url, reference)
        assert "Failed to access repository '%s'" % url in str(e.value)
    # The repository can be accessed (git reads it from a local directory instead),
    # but the branch doesn't exist:
    _git_repo(str(tmp_path / "org" / "repo"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.%s/.insteadOf" % tmp_path.as_posix())
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "git@example.com:")
    with pytest.raises(CFBSExitError) as e:
        clone_url_repo(url, "nonexistent")
    assert "Failed to find branch nonexistent" in str(e.value)
    # The repository can be accessed, but has no default branch (e.g. it's empty):
    subprocess.check_call(
        ["git", "symbolic-ref", "HEAD", "refs/heads/nonexistent"],
        cwd=str(tmp_path / "org" / "repo"),
    )
    with pytest.raises(CFBSExitError) as e:
        clone_url_repo(url)
    assert "Repository '%s' has no default branch" % url in str(e.value)


def test_get_path_from_url_windows_dot_segments():
    # Windows strips trailing dots and spaces, so these would be `..` there:
    for url in ["https://example.com/.../x", "https://example.com/.. /x"]:
        assert get_path_from_url(url) == "example.com/x"
