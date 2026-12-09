import difflib
import shutil
import os
import posixpath
import re
import sys
import json
import copy
import subprocess
import hashlib
import stat
import urllib
import urllib.request  # needed on some platforms
import urllib.error
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from shutil import rmtree
from typing import IO, Iterable, Iterator, List, Optional, Tuple, Union
import filecmp

from cfbs.pretty import pretty

SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class CFBSProgrammerError(RuntimeError):
    """Exception to use for cases where we as developers made a mistake.

    Situations which should never happen - similar to assertions.
    """

    pass


class CFBSExitError(Exception):
    """Generic errors which make the program exit.

    Most of these should be converted to more specific exception types."""

    pass


class CFBSUserError(Exception):
    """Exception for when the user did something wrong, such as specifying a file which does not exist."""

    pass


class CFBSNetworkError(Exception):
    """Errors which generally can be attributed to a server or router being offline.

    Usually we'll advise the user to check their Wifi / network settings and/or try again later.
    """

    pass


class CFBSValidationError(Exception):
    """Exception for when validation fails.

    Commonly this means some fields / values are wrong in cfbs.json, or that the referenced
    files / modules don't exist.

    Mostly used by validate.py / cfbs validate command, but can be used in other places for
    the same purpose.

    For example: If you inside the cfbs build logic want to check that "steps" exists,
    you can raise a validation error if it doesn't. However, if you believe other
    validation logic should have already checked this and it's not possible,
    an assertion or programmer error is more appropriate."""

    def __init__(self, name_or_message, message=None) -> None:
        assert name_or_message
        if message:
            name = name_or_message
        else:
            name = None
            message = name_or_message
        if name is None:
            super().__init__("Error in cfbs.json: " + message)
        elif type(name) is int:
            super().__init__(
                "Error in cfbs.json for module at index %d: " % name + message
            )
        else:
            super().__init__("Error in cfbs.json for module '%s': " % name + message)


def _windows_posix_shell():
    """Git for Windows' sh.exe (bin\\sh.exe puts its Unix tools first on PATH), else any sh on PATH."""
    git = shutil.which("git")
    if git:
        directory = os.path.dirname(os.path.realpath(git))
        for _ in range(3):  # git.exe is in cmd\, bin\ or mingw64\bin\ of the Git folder
            for candidate in ("bin", "usr\\bin"):
                sh_exe = os.path.join(directory, candidate, "sh.exe")
                if os.path.isfile(sh_exe):
                    return sh_exe
            directory = os.path.dirname(directory)
    return shutil.which("sh")


def _sh(cmd: str):
    # print(cmd)
    args = cmd  # type: Union[str, List[str]]
    shell = True
    if sys.platform == "win32":
        # Commands and build steps are POSIX shell, which cmd.exe can't run
        posix_shell = _windows_posix_shell()
        if not posix_shell:
            raise CFBSExitError(
                "Command '%s' needs a POSIX shell - on Windows, install Git for Windows (https://gitforwindows.org)"
                % cmd
            )
        args, shell = [posix_shell, "-c", cmd], False
    try:
        return subprocess.run(
            args,
            shell=shell,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except subprocess.CalledProcessError as e:
        raise CFBSExitError(
            "Command failed - %s\n%s" % (cmd, e.stdout.decode("utf-8", "replace"))
        )


def sh(cmd: str, directory=None):
    if directory:
        return _sh("cd %s && %s" % (directory, cmd))
    return _sh(cmd)


def run_program(args: List[str], directory=None):
    """Runs a program without a shell, so it works the same on every OS (Windows included)."""
    if not shutil.which(args[0]):
        raise CFBSExitError("Command not found - %s" % args[0])
    try:
        return subprocess.run(
            args,
            cwd=directory,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except subprocess.CalledProcessError as e:
        raise CFBSExitError(
            "Command failed - %s\n%s"
            % (" ".join(args), e.stdout.decode("utf-8", "replace"))
        )
    except OSError as e:
        raise CFBSExitError("Command failed - %s\n%s" % (" ".join(args), e))


# Clones are module sources: keep their LF line endings (Git for Windows checks text files out with CRLF)
GIT_CLONE_OPTIONS = ["--config", "core.autocrlf=false", "--config", "core.eol=lf"]


def cli_tool_present(name: str):
    """Returns whether the CLI tool `name` exists on the system."""
    return shutil.which(name) is not None


def display_diff(path_A, path_B):
    """Also displays `stderr`."""
    cmd = "diff -u " + path_A + " " + path_B
    # `diff`'s exit code is 1 for success when there's a difference, so don't use `check=True`
    cp = subprocess.run(cmd, shell=True)
    if cp.returncode not in (0, 1):
        raise


def file_diff(filepath_A, filepath_B, target_A=None, target_B=None):
    with open(filepath_A) as f:
        lines_A = f.readlines()
    with open(filepath_B) as f:
        lines_B = f.readlines()

    if target_A is None:
        target_A = filepath_A
    if target_B is None:
        target_B = filepath_B

    u_diff = difflib.unified_diff(lines_A, lines_B, target_A, target_B)

    return u_diff


def file_diff_text(filepath_A, filepath_B, target_A=None, target_B=None):
    u_diff = file_diff(filepath_A, filepath_B, target_A, target_B)
    diff_text = "".join(u_diff)

    return diff_text


def mkdir(path: str, exist_ok=True):
    os.makedirs(path, exist_ok=exist_ok)


def touch(path: str):
    if "/" in path:
        above = os.path.dirname(path)
        if not os.path.exists(above):
            mkdir(above)
    Path(path).touch()


def long_path(path: str) -> str:
    """On Windows, `path` as an "extended-length path", which lifts the 260-character
    limit (MAX_PATH) on file paths. See
    https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation
    """
    if sys.platform != "win32" or path.startswith("\\\\?\\"):
        return path
    # abspath drops a trailing separator, which means "into this directory" for cp
    trailing = "\\" if path.endswith(("/", "\\")) else ""
    path = os.path.abspath(path).rstrip("\\") + trailing
    if path.startswith("\\\\"):  # \\server\share\...
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def rm(path: str, missing_ok=False):
    path = long_path(path)
    if not missing_ok:
        assert os.path.exists(path)
    if missing_ok and not os.path.exists(path):
        return False
    if os.path.isdir(path):
        if sys.platform == "win32":
            # Windows refuses to delete read-only files, like git's objects
            for root, _, files in os.walk(path):
                for name in files:
                    os.chmod(os.path.join(root, name), stat.S_IWRITE)
        rmtree(path)
    else:  # Assume path is a file
        os.remove(path)  # Will raise exception if missing
    return True


def cp(src, dst):
    src, dst = long_path(src), long_path(dst)
    if os.path.isfile(src):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    else:
        copytree_merge(src, dst)


def cp_dry_overwrites(src: str, dst: str) -> Tuple[List[str], List[str]]:
    """Returns paths of files that would be overwritten by `cfbs.utils.cp`, grouping identical and non-identical file overwrites separately."""
    noop_overwrites_relpaths = []
    modifying_overwrites_relpaths = []

    if os.path.isfile(src):
        dst_file = (
            os.path.join(dst, os.path.basename(src)) if os.path.isdir(dst) else dst
        )
        if os.path.isfile(dst_file):
            target = os.path.basename(dst_file)
            if filecmp.cmp(src, dst_file, shallow=False):
                noop_overwrites_relpaths.append(target)
            else:
                modifying_overwrites_relpaths.append(target)
        return noop_overwrites_relpaths, modifying_overwrites_relpaths

    for dirpath, _, filenames in os.walk(src):
        rel_dir = os.path.relpath(dirpath, src)  # "." at top level
        for filename in filenames:
            src_file = os.path.join(dirpath, filename)
            rel_path = filename if rel_dir == "." else os.path.join(rel_dir, filename)
            dst_file = os.path.join(dst, rel_path)

            if not os.path.isfile(dst_file):
                continue  # new file, not an overwrite

            if filecmp.cmp(src_file, dst_file, shallow=False):
                noop_overwrites_relpaths.append(rel_path)
            else:
                modifying_overwrites_relpaths.append(rel_path)

    return noop_overwrites_relpaths, modifying_overwrites_relpaths


def pad_left(s, n):
    return s.rjust(n)


def pad_right(s, n):
    return s.ljust(n)


def get_json(url: str) -> OrderedDict:
    try:
        with urllib.request.urlopen(url) as r:
            assert r.status >= 200 and r.status < 300
            return json.loads(r.read().decode(), object_pairs_hook=OrderedDict)
    except urllib.error.URLError as e:
        raise CFBSNetworkError("Failed to get JSON from '%s'" % url) from e


def get_or_read_json(path: str) -> Union[OrderedDict, None]:
    if path.startswith("https://"):
        return get_json(path)
    return read_json(path)


def item_index(iterable, item, extra_at_end=True):
    try:
        return iterable.index(item)
    except ValueError:
        if extra_at_end:
            return len(iterable)
        else:
            return -1


def strip_right(string: str, ending) -> str:
    # can be replaced with str.removesuffix from Python 3.9 onwards
    if not string.endswith(ending):
        return string
    return string[0 : -len(ending)]


def strip_left(string: str, beginning) -> str:
    # can be replaced with str.removeprefix from Python 3.9 onwards
    if not string.startswith(beginning):
        return string
    return string[len(beginning) :]


def posix_path(path: str) -> str:
    """`path` with "/" separators, as policy and def.json use whatever OS cfbs runs on."""
    return posixpath.sep.join(path.split(os.sep))


def strip_right_any(string: str, suffixes: Iterable[str]) -> str:
    for suffix in suffixes:
        if string.endswith(suffix):
            return string[0 : -len(suffix)]

    return string


def strip_left_any(string: str, prefixes: Iterable[str]) -> str:
    for prefix in prefixes:
        if string.startswith(prefix):
            return string[len(prefix) :]

    return string


def read_file(path):
    try:
        with open(path, "r") as f:
            return f.read()
    except FileNotFoundError:
        return None


def save_file(path, data):
    if "/" in path:
        mkdir("/".join(path.split("/")[0:-1]))
    with open(path, "w") as f:
        f.write(data)


@contextmanager
def open_file_arg(filename, mode) -> Iterator[IO]:
    """Open a filename given as a command line argument.

    A filename of "-" means stdin or stdout, depending on the mode. stdin and
    stdout are not closed on exit, since we should not close those.

    :param filename: filename from the command line, or "-"
    :param mode: "r" to read the file, "w" to write it
    """
    assert mode in ("r", "w")
    if filename == "-":
        yield sys.stdin if mode == "r" else sys.stdout
        return
    with open(filename, mode) as f:
        yield f


def read_json(path) -> Union[OrderedDict, None]:
    try:
        with open(path, "r") as f:
            return json.loads(f.read(), object_pairs_hook=OrderedDict)
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        return None
    except NotADirectoryError:
        return None
    except json.decoder.JSONDecodeError as ex:
        print("Error reading json file '{}': {}".format(path, ex))
        sys.exit(1)


def write_json(path, data):
    data = pretty(data) + "\n"
    return save_file(path, data)


def merge_json(a, b, overwrite_callback=None, stack=None):
    if not stack:
        stack = []
    a, b = copy.deepcopy(a), copy.deepcopy(b)
    for k, v in b.items():
        if k not in a:
            a[k] = v
        elif isinstance(a[k], dict) and isinstance(v, dict):
            a[k] = merge_json(a[k], v, overwrite_callback, [*stack, k])
        elif type(a[k]) is not type(v):
            if overwrite_callback:
                overwrite_callback(k, stack, "type mismatch")
            a[k] = v
        elif type(v) is list:
            a[k].extend(v)
        else:
            if overwrite_callback:
                overwrite_callback(k, stack, "primitive overwrite")
            a[k] = v

    return a


def deduplicate_def_json(d):
    if "inputs" in d:
        d["inputs"] = deduplicate_list(d["inputs"])
    if "augments" in d:
        d["augments"] = deduplicate_list(d["augments"])

    for variable in d.get("variables", {}).values():
        if type(variable) is not dict:
            continue
        if "tags" in variable:
            variable["tags"] = deduplicate_list(variable["tags"])

    for class_name, class_v in d.get("classes", {}).items():
        if type(class_v) is dict:
            if "class_expressions" in class_v:
                class_v["class_expressions"] = deduplicate_list(
                    class_v["class_expressions"]
                )
            if "tags" in class_v:
                class_v["tags"] = deduplicate_list(class_v["tags"])
        elif type(class_v) is list:
            d["classes"][class_name] = deduplicate_list(class_v)

    # TODO: "vars" can have "augments_inputs", perhaps it could be deduplicated too

    return d


def deduplicate_list(original):
    return list(OrderedDict.fromkeys(original))


def dict_sorted_by_key(the_dict):
    sorted_dict = OrderedDict(sorted(the_dict.items()))

    return sorted_dict


def dict_diff(A, B):
    """Returns three sorted lists:
    * first: list of keys only in `A`
    * second: list of keys only in `B`
    * third: list of tuples `(k, A[k], B[k])` for keys `k` in both with differing values
    """
    keys_A = set(A.keys())
    keys_B = set(B.keys())
    keys_in_both = keys_A & keys_B
    keys_only_A = keys_A - keys_in_both
    keys_only_B = keys_B - keys_in_both

    values_different = set((k, A[k], B[k]) for k in keys_in_both if A[k] != B[k])

    keys_only_A = sorted(keys_only_A)
    keys_only_B = sorted(keys_only_B)
    values_different = sorted(values_different)

    return keys_only_A, keys_only_B, values_different


def cfbs_filename() -> str:
    return "cfbs.json"


def is_cfbs_repo() -> bool:
    return os.path.isfile(cfbs_filename())


def immediate_subdirectories(path):
    foldernames = [f.name for f in os.scandir(path) if f.is_dir()]

    # `os.scandir` returns the entries in arbitrary order, so sort for determinism
    return sorted(foldernames)


def immediate_files(path):
    filenames = [f.name for f in os.scandir(path) if not f.is_dir()]

    # `os.scandir` returns the entries in arbitrary order, so sort for determinism
    return sorted(filenames)


def path_append(dir, subdir):
    return dir if not subdir else os.path.join(dir, subdir)


def canonical_path(path):
    return os.path.normcase(os.path.realpath(path))


def are_paths_equal(path_a, path_b) -> bool:
    canon_path_a = canonical_path(path_a)
    canon_path_b = canonical_path(path_b)

    return canon_path_a == canon_path_b


def cfengine_dir(subdir=None):
    CFENGINE_DIR = "~/.cache/cfengine/"
    cfengine_dir_abspath = os.path.abspath(os.path.expanduser(CFENGINE_DIR))

    return path_append(cfengine_dir_abspath, subdir)


def cfbs_dir(append=None) -> str:
    directory = os.getenv("CFBS_GLOBAL_DIR")
    if directory:
        # Env var was set, make it absolute,
        # same as in cfengine_dir() / path_append() above.
        directory = os.path.abspath(os.path.expanduser(directory))
    else:
        # Env var not set, use default.
        directory = cfengine_dir("cfbs")  # Already absolute
    if not append:
        return directory
    return os.path.join(directory, append)


def string_sha256(input):
    return hashlib.sha256(input.encode("utf-8")).hexdigest()


def file_sha256(file):
    h = hashlib.sha256()

    with open(file, "rb") as f:
        h.update(f.read())

    return h.hexdigest()


def fetch_url(url, target, checksum=None):
    if checksum is not None:
        if SHA1_RE.match(checksum):
            sha = hashlib.sha1()
        elif SHA256_RE.match(checksum):
            sha = hashlib.sha256()
        else:
            raise CFBSNetworkError(
                "Invalid checksum or unsupported checksum algorithm: '%s'" % checksum
            )
    else:
        sha = hashlib.sha1()

    headers = dict()
    user_agent = os.environ.get("CFBS_USER_AGENT")
    if user_agent is not None:
        headers["User-Agent"] = user_agent
    request = urllib.request.Request(url, headers=headers)
    try:
        with open(target, "wb") as f:
            with urllib.request.urlopen(request) as u:
                if not (200 <= u.status <= 300):
                    raise CFBSNetworkError("Failed to fetch '%s': %s" % (url, u.reason))
                done = False
                while not done:
                    chunk = u.read(512 * 1024)  # 512 KiB
                    if len(chunk) == 0:
                        done = True
                    else:
                        f.write(chunk)
                        sha.update(chunk)
        digest = sha.digest().hex()
        if checksum is not None:
            if checksum == digest:
                return digest
            else:
                if os.path.exists(target):
                    os.unlink(target)
                raise CFBSNetworkError(
                    "Checksum mismatch in fetched '%s': %s != %s"
                    % (url, digest, checksum)
                )
        else:
            return digest
    except urllib.error.URLError as e:
        if os.path.exists(target):
            os.unlink(target)
        raise CFBSNetworkError("Failed to fetch '%s': %s" % (url, e)) from e
    except OSError as e:
        if os.path.exists(target):
            os.unlink(target)
        raise CFBSNetworkError(
            "Failed to fetch '%s' to '%s': %s" % (url, target, e)
        ) from e


def is_a_commit_hash(commit: Optional[str]):
    if commit is None:
        return False
    return bool(SHA1_RE.match(commit) or SHA256_RE.match(commit))


def find(name, recursive=True, directories=False, files=True, extension=None):
    assert files or directories
    assert os.path.isdir(name)
    for root, subdirs, subfiles in os.walk(name):
        if directories:
            for dir in subdirs:
                if not extension or (extension and dir.endswith(extension)):
                    yield os.path.join(root, dir) + "/"
        if files:
            for file in subfiles:
                if not extension or (extension and file.endswith(extension)):
                    yield os.path.join(root, file)
        if not recursive:
            return  # End iteration after looking through first (top) level


def cache(func):
    """Memoization decorator similar to functools.cache (Python 3.9+)"""
    memo = {}

    def wrapper(*args, **kwargs):
        kwargs = OrderedDict(sorted(kwargs.items()))
        key = str({"args": args, "kwargs": kwargs})
        if key not in memo:
            memo[key] = func(*args, **kwargs)
        return memo[key]

    return wrapper


def canonify(s: str):
    s = "".join([c if c.isalnum() else "_" for c in s])
    return s


def load_bundlenames(file: str):
    with open(file, "r") as f:
        policy = f.read()
    return loads_bundlenames(policy)


def loads_bundlenames(policy: str):
    # The lookbehind only supports fixed length strings
    policy = re.sub(r"[ \t]+", " ", policy)

    regex = r"(?<=^bundle agent )[a-zA-Z0-9_\200-\377]+"
    return re.findall(regex, policy, re.MULTILINE)


Version = str


def version_as_comparable_list(version: str):
    """Also supports versions containing exactly one of `b` or `-`.

    Example of the version ordering: `3.24.0b1 < 3.24.0 < 3.24.0-1`.

    Examples:
    * `version_as_comparable_list("3.24.0b1")` is `[[3, 24, 0], [-1, 1]]`
    * `version_as_comparable_list("3.24.0-2")` is `[[3, 24, 0], [1, 2]]`
    * `version_as_comparable_list("3.24.x")` is `[[3, 24, 99999], [0, 0]]`"""
    if version == "master":
        version = "x"

    if "b" not in version:
        if "-" not in version:
            version += "|0.0"
    version = version.replace("x", "99999").replace("-", "|1.").replace("b", "|-1.")
    versionpair = version.split("|")
    versions_str = [versionpair[0].split("."), versionpair[1].split(".")]

    versions_int = [
        [int(s) for s in versions_str[0]],
        [int(s) for s in versions_str[1]],
    ]

    return versions_int


def version_as_comparable_list_negated(version):
    vcl = version_as_comparable_list(version)

    vcl[0] = [-x for x in vcl[0]]
    vcl[1] = [-x for x in vcl[1]]

    return vcl


def version_is_at_least(version, min_version):
    return min_version is None or (
        version_as_comparable_list(version) >= version_as_comparable_list(min_version)
    )


def sort_versions(versions: list, reverse: bool = True):
    """Sorts a list of versions, in descending order by default."""
    versions.sort(
        key=version_as_comparable_list,
        reverse=reverse,
    )


def highest_version(versions: Iterable[Version]):
    return max(versions, key=version_as_comparable_list, default=None)


def lowest_version(versions: Iterable[Version]):
    return min(versions, key=version_as_comparable_list, default=None)


def is_lower_version(version_a: Version, version_b: Version):
    """Returns `True` if and only if `version_a` is lower than `version_b`."""

    return version_as_comparable_list(version_a) < version_as_comparable_list(version_b)


def most_relevant_version(
    other_versions: List[Version], reference_version: Version
) -> Version:
    """
    The most relevant version is the highest version among older other versions,
    or if there are no older other versions, the lowest version among other versions.

    `other_versions` is assumed to be non-empty and not contain `reference_version`."""
    assert len(other_versions) > 0
    assert reference_version not in other_versions

    highest_other_version = highest_version(other_versions)
    lowest_other_version = lowest_version(other_versions)
    # Unfortunately, Pyright can not infer that these can't be `None` when `other_versions` is non-empty.
    assert highest_other_version is not None
    assert lowest_other_version is not None

    if is_lower_version(highest_other_version, reference_version):
        # all other versions are older
        return highest_other_version
    if is_lower_version(reference_version, lowest_other_version):
        # all other versions are newer
        return lowest_other_version
    # there are both older and newer versions
    lower_other_versions = [
        o_v for o_v in other_versions if is_lower_version(o_v, reference_version)
    ]
    highest_lower = highest_version(lower_other_versions)
    assert highest_lower is not None
    return highest_lower


def migrate_config_paths():
    old_dir = os.path.expanduser("~/.cfengine/cfbs/")
    new_dir = os.path.expanduser("~/.cache/cfengine/cfbs/")
    if not os.path.exists(os.path.dirname(old_dir)):
        return  # nothing to migrate
    if os.path.exists(new_dir):
        pass  # Migration has already occured
    else:
        shutil.copytree(
            old_dir,
            new_dir,
        )
        print("CFBS related files have been moved to '%s'" % new_dir)

    shutil.rmtree(old_dir)
    print("REMOVED: %s, use %s" % (old_dir, new_dir))


def remove_empty_folders(target_path):
    root_path = Path(target_path).expanduser()
    assert root_path.exists()

    all_empty_dirs = set(
        p
        for p in root_path.glob("**/")
        if p.is_dir()
        and not any(part.startswith(".") for part in p.relative_to(root_path).parts)
        and not any(files for _, _, files in os.walk(p))
    )

    for p in all_empty_dirs:
        if p.parent not in all_empty_dirs:
            print(
                "Deleted folder hierarchy which is now empty at '%s/'"
                % p.relative_to(Path.cwd())
            )

    for path in sorted(all_empty_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            path.rmdir()
        except OSError:
            pass


def copytree_merge(src, dst, ignore=None):
    """Backwards-compatible replacement for shutil.copytree(src, dst, dirs_exist_ok=True)"""
    os.makedirs(dst, exist_ok=True)
    names = os.listdir(src)
    ignored_names = ignore(src, names) if ignore else set()
    for name in names:
        if name in ignored_names:
            continue
        src_path = os.path.join(src, name)
        dst_path = os.path.join(dst, name)
        if os.path.isdir(src_path):
            copytree_merge(src_path, dst_path, ignore=ignore)
        else:
            shutil.copy2(src_path, dst_path)
