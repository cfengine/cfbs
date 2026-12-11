"""Business logic related to downloading, copying, extracting files

The functions here use git clone, tar, etc. to make the necessary
file system changes for cfbs add / cfbs download / cfbs build to work.

The functions here are quite "contained", they don't rely on the
global config (read and writen to cfbs.json), just their parameters
and what is on the file system (in ~/.cache/cfengine and ./out).
"""

import os
import posixpath
import re
import shutil
import sys
import tempfile
from typing import Optional

from cfbs.git import find_ref, ls_remote_refs, treeish_exists
from cfbs.utils import (
    cfbs_dir,
    cp,
    fetch_url,
    CFBSNetworkError,
    is_a_commit_hash,
    long_path,
    mkdir,
    pad_right,
    rm,
    run_program,
    strip_right,
    CFBSExitError,
    CFBSUserError,
    GIT_CLONE_OPTIONS,
)

from cfbs.git import git_clean_reset

_SUPPORTED_TAR_TYPES = (".tar.gz", ".tgz")
SUPPORTED_ARCHIVES = (".zip",) + _SUPPORTED_TAR_TYPES
SUPPORTED_URI_SCHEMES = ("https://", "ssh://", "git://")

# In both URL regexes below, group 1 is the part identifying the server (the location).

# The "scp-like" SSH syntax understood by git, e.g. `git@github.com:org/repo.git`.
# The `user@` part is required, so that this can't be confused with module names
# (`NAME@VERSION` never contains a `:`).
_SCP_LIKE_URL_RE = re.compile(
    r"""
    (                               # location, e.g. `git@github.com:`
        (?!-)                       # not starting with `-`, which git takes for an option
        [^@/\\:\s]+ @                # user
        (?: \[ [^\]/\s]+ \]          # host: bracketed IPv6 address,
          | [^@/\\:\s\[\]]+ )        #       or name / IPv4 address
        :
    )
    \S+ \Z                          # path
    """,
    re.VERBOSE,
)
# `scheme://[user@]host[:port]`, followed by the path. The location ends where the
# program reading the URL ends it, so that the cache path has the host actually
# connected to: curl (for http(s), ftp(s)) also ends it at `?` or `#`, git (for ssh)
# only at `/`.
_SCHEME_URL_RE = re.compile(
    r"((?:(?:https?|ftps?)://[^/?#]*|[A-Za-z][\w+.-]*://[^/]*))", re.I
)
# Characters which can appear in URLs but not in file names on Windows:
_INVALID_PATH_CHARS_RE = re.compile(r'[<>:"|?*\\]')


def is_scp_like_url(url: str) -> bool:
    """Returns whether `url` has the scp-like SSH syntax `user@host:path`."""
    return bool(_SCP_LIKE_URL_RE.match(url))


def is_supported_url(url: str) -> bool:
    """Returns whether `url` is a Git repository / archive URL cfbs can add modules from."""
    return url.startswith(SUPPORTED_URI_SCHEMES) or is_scp_like_url(url)


def _split_url_location(url: str):
    """Splits a URL into the part identifying the server and the path on it, e.g.
    `ssh://git@github.com/org/repo` -> (`ssh://git@github.com`, `/org/repo`) and
    `git@github.com:org/repo` -> (`git@github.com:`, `org/repo`)."""
    match = _SCHEME_URL_RE.match(url) or _SCP_LIKE_URL_RE.match(url)
    if not match:
        raise CFBSExitError("Unsupported URL '%s'" % url)
    return url[: match.end(1)], url[match.end(1) :]


def split_url_reference(url: str):
    """Splits `<url>@<commit or branch>` into (`<url>`, `<commit or branch>`), with
    `None` if not specified. `user@` is not mistaken for a reference, and branch
    names may contain `.` and `/` (e.g. `@3.21.x`)."""
    location, path = _split_url_location(url)
    if "@" not in path:
        return url, None
    path, reference = path.split("@", 1)
    if not path.strip("/"):
        raise CFBSUserError("Missing repository path before '@' in '%s'" % url)
    if not reference:
        raise CFBSUserError("Missing commit or branch after '@' in '%s'" % url)
    if "@" in reference:
        raise CFBSUserError(
            "Cannot specify more than one commit or branch in URL '%s'" % url
        )
    return location + path, reference


def local_module_name(module_path: str):
    assert os.path.exists(module_path)
    module = module_path

    if module.endswith((".cf", ".json", "/")) and not module.startswith("./"):
        module = "./" + module
    if not module.startswith("./"):
        raise CFBSExitError(
            "Please prepend local files or folders with './' to avoid ambiguity"
        )

    for illegal in ["//", "..", " ", "\n", "\t", " "]:
        if illegal in module:
            raise CFBSExitError("Module path cannot contain %s" % repr(illegal))

    if os.path.isdir(module) and not module.endswith("/"):
        module = module + "/"
    while "/./" in module:
        module = module.replace("/./", "/")

    assert os.path.exists(module)
    if os.path.isfile(module):
        if not module.endswith((".cf", ".json")):
            raise CFBSExitError("Only .cf and .json files supported currently")
    else:
        if not os.path.isdir(module):
            raise CFBSExitError("'%s' must be either a directory or a file" % module)

    return module


def absolute_module_name(module_path: str):
    assert os.path.exists(module_path)
    module = module_path
    assert module.startswith("/")

    for illegal in ["//", "..", " ", "\n", "\t", " "]:
        if illegal in module:
            raise CFBSExitError("Module path cannot contain %s" % repr(illegal))

    if not module.endswith("/"):
        module = module + "/"
    while "/./" in module:
        module = module.replace("/./", "/")

    assert os.path.exists(module)
    if not os.path.isdir(module):
        raise CFBSExitError("'%s' must be a directory" % module)

    return module


def get_download_path(module) -> str:
    commit = module["commit"]
    if not is_a_commit_hash(commit):
        raise CFBSExitError("'%s' is not a commit reference" % commit)

    url = module.get("url") or module["repo"]
    if url.endswith(SUPPORTED_ARCHIVES):
        # Must be the same directory as in `fetch_archive()`
        url = os.path.dirname(url)
    repo_dir = _cache_dir(url)
    mkdir(repo_dir)
    return os.path.join(repo_dir, commit)


def _prettify_name(name):
    if "/" not in name:
        return name
    while name.endswith("/"):
        name = name[:-1]
    if "/" in name:
        name = name.split("/")[-1]
    assert name
    return name


def local_module_copy(module, counter, max_length):
    name = module["name"]
    if not name.startswith("./"):
        raise CFBSExitError("module %s must start with ./" % name)
    if not os.path.isfile(name) and not os.path.isdir(name):
        raise CFBSExitError("module %s does not exist" % name)
    pretty_name = _prettify_name(name)
    target = "out/steps/%03d_%s_local/" % (counter, pretty_name)
    module["_directory"] = target
    module["_counter"] = counter
    if name.endswith(("/", "/.")):
        # If this is a local folder, the target should be a copy of the folder
        # (Don't create an extra unnecessary subfolder)
        cp(name, target)
    else:
        # If this is not a folder it is a file
        # create a copy of that file in the target folder
        cp(name, target + name)
    print(
        "%03d %s @ local                                    (Copied)"
        % (counter, pad_right(name, max_length))
    )


def absolute_module_copy(module, counter, max_length):
    assert "commit" in module
    name = module["name"]
    pretty_name = _prettify_name(name)
    target = "out/steps/%03d_%s_local/" % (counter, pretty_name)
    module["_directory"] = target
    module["_counter"] = counter

    cp(name, target)
    git_clean_reset(target, module["commit"])

    print(
        "%03d %s @ %s                                  (Copied)"
        % (counter, pad_right(name, max_length), module["commit"][:7])
    )


def get_path_from_url(url: str) -> str:
    """Returns the path (with `/` separators, relative to the downloads directory)
    to cache a URL's contents in: host and path, without scheme, user and `.git`,
    e.g. `github.com/org/repo`. Characters not allowed in file names on Windows
    (e.g. in `host:port`) become `_`, and `.` / `..` are dropped, so that the path
    stays inside the downloads directory."""
    location, path = _split_url_location(url)
    # The host (and port) without scheme, user and the `:` of `user@host:`, e.g.
    # `github.com` for both `https://github.com` and `git@github.com:`. The user ends
    # at the last `@`, as a password may contain `@`:
    host = location.split("://")[-1].rsplit("@", 1)[-1].rstrip(":")
    # Characters Windows doesn't allow in file names become `_`, e.g. `gitserver:2222`
    # + `/org/repo/` -> `gitserver_2222//org/repo` (the empty segment is dropped below):
    path = _INVALID_PATH_CHARS_RE.sub("_", host + "/" + path).rstrip("/")
    path = strip_right(path, ".git")
    # Windows also strips trailing dots and spaces, so e.g. `...` would be `..` there:
    return "/".join(p for p in path.split("/") if p.rstrip(". ")) or "_"


def _cache_dir(url: str) -> str:
    """Returns the directory in the downloads cache for `url` (see `get_path_from_url()`)."""
    path = get_path_from_url(url)
    return os.path.join(cfbs_dir(), "downloads", *path.split(posixpath.sep))


def clone_and_checkout(url, path, treeish):
    """Clones the repository at `url` into `path` and checks out `treeish`.

    git is run from the (empty or cache) parent directory of `path`, not the current
    directory, so that a URL like `user@host:path` can't refer to a local directory
    of that name, which git would clone instead.
    """
    # NOTE: If any of these git commands fail, we will exit
    if not os.path.exists(os.path.join(path, ".git")):
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        run_program(
            ["git", "clone", "--no-checkout", *GIT_CLONE_OPTIONS, "--", url, path],
            directory=parent,
        )
    if not treeish_exists(treeish, path):
        raise CFBSExitError("%s not found in %s" % (treeish, url))

    run_program(["git", "checkout", treeish], directory=path)


def clone_url_repo(repo_url: str, reference: Optional[str] = None):
    """Clones a Git repository at `repo_url` URL, optionally checking out the `reference` commit or branch.
    If `reference` is `None`, the repository's default branch will be used for the checkout.

    Returns path to the `cfbs.json` located in the cloned Git repository, and the Git commit hash.
    """
    assert is_supported_url(repo_url)
    # Any `@<commit or branch>` should already have been split off into `reference`:
    assert split_url_reference(repo_url)[1] is None

    repo_dir = _cache_dir(repo_url)
    os.makedirs(repo_dir, exist_ok=True)

    if reference is None:
        reference = "HEAD"

    # always store versions of the repository in cfbs/downloads by commit hash
    # therefore for branches, first find the commit it points to
    if is_a_commit_hash(reference):
        commit = reference
    else:
        # `reference` is a branch
        refs = ls_remote_refs(repo_url, reference)
        if refs is None:
            raise CFBSExitError(
                "Failed to access repository '%s' - check the URL and your access to it"
                % repo_url
            )
        commit = find_ref(refs, reference)
        if commit is None and reference == "HEAD":
            raise CFBSExitError(
                "Repository '%s' has no default branch - "
                "specify a branch or commit as <url>@<branch or commit>" % repo_url
            )
        if commit is None:
            raise CFBSExitError(
                "Failed to find branch %s at %s" % (reference, repo_url)
            )

    commit_path = os.path.join(repo_dir, commit)
    clone_and_checkout(repo_url, commit_path, commit)

    json_path = os.path.join(commit_path, "cfbs.json")
    if os.path.exists(json_path):
        return (json_path, commit)
    else:
        raise CFBSExitError(
            "Repository '%s' doesn't contain a valid cfbs.json index file" % repo_url
        )


def _extract(command, content_dir):
    """Runs the extraction `command` with `content_dir` appended. On Windows, tools can't enter
    a directory deeper than 260 characters, so they extract into a temporary one, copied over.
    """
    if sys.platform != "win32":
        run_program(command + [content_dir])
        return
    temporary = tempfile.mkdtemp()
    try:
        run_program(command + [temporary])
        cp(temporary, content_dir)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def fetch_archive(
    url: str, checksum=None, directory=None, with_index=True, extract_to_directory=False
):
    assert url.endswith(SUPPORTED_ARCHIVES)

    url_path = url[url.index("://") + 3 :]
    archive_filename = os.path.basename(url_path)

    for ext in SUPPORTED_ARCHIVES:
        if archive_filename.endswith(ext):
            archive_type = ext
            break
    else:
        raise CFBSExitError("Unsupported archive type: '%s'" % url)

    downloads = os.path.join(cfbs_dir(), "downloads")

    # Must be the same directory as in `get_download_path()`
    archive_dir = long_path(_cache_dir(os.path.dirname(url)))
    if not extract_to_directory or not os.path.exists(archive_dir):
        mkdir(archive_dir)

    archive_path = os.path.join(downloads, archive_dir, archive_filename)
    try:
        archive_checksum = fetch_url(url, archive_path, checksum)
    except CFBSNetworkError as e:
        raise CFBSExitError(str(e))

    content_dir = os.path.join(downloads, archive_dir, archive_checksum)
    if extract_to_directory:
        assert directory is not None
        content_dir = long_path(directory)
    index_path = os.path.join(content_dir, "cfbs.json")
    if with_index and os.path.exists(index_path):
        # available already
        return (index_path, archive_checksum)
    else:
        if not extract_to_directory or not os.path.exists(content_dir):
            mkdir(content_dir)

    # TODO: use Python modules instead of CLI tools?
    if archive_type.startswith(_SUPPORTED_TAR_TYPES):
        if shutil.which("tar"):
            _extract(["tar", "-xzf", archive_path, "-C"], content_dir)
        else:
            raise CFBSExitError("Working with .tar archives requires the 'tar' utility")
    elif archive_type == (".zip"):
        if shutil.which("unzip"):
            _extract(["unzip", archive_path, "-d"], content_dir)
        else:
            raise CFBSExitError(
                "Working with .zip archives requires the 'unzip' utility"
            )
    else:
        raise RuntimeError(
            "Unhandled archive type: '%s'. Please report this at %s."
            % (url, "https://github.com/cfengine/cfbs/issues")
        )

    os.unlink(archive_path)

    content_root_items = [
        os.path.join(content_dir, item) for item in os.listdir(content_dir)
    ]
    if (
        with_index
        and len(content_root_items) == 1
        and os.path.isdir(content_root_items[0])
        and os.path.exists(os.path.join(content_root_items[0], "cfbs.json"))
    ):
        # the archive contains a top-level folder, let's just move things one
        # level up from inside it (skipping hidden files)
        top_folder = content_root_items[0]
        for item in os.listdir(top_folder):
            if not item.startswith("."):
                shutil.move(os.path.join(top_folder, item), content_dir)
        shutil.rmtree(top_folder)

    if with_index:
        if os.path.exists(index_path):
            return (index_path, archive_checksum)
        else:
            raise CFBSExitError(
                "Archive '%s' doesn't contain a valid cfbs.json index file" % url
            )
    else:
        if not extract_to_directory and directory is not None:
            directory = directory.rstrip("/")
            mkdir(os.path.dirname(directory))
            if os.path.exists(directory):
                cp(content_dir, directory)
                rm(content_dir)
            else:
                shutil.move(content_dir, directory)
            return (directory, archive_checksum)
        return (content_dir, archive_checksum)
