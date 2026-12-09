"""
commands.py - Entry points for each cfbs command.

Each cfbs command has a corresponding function named <command>_command.
Functions ending in "_command" are dynamically included in the list of commands
in main.py for -h/--help/help.

At a high level, each command should do something like this:
1. Open the cfbs.json file using CFBSConfig.get_instance().
2. Validate arguments and cfbs.json data before we start editing.
3. Perform the necessary operations using the CFBSConfig methods.
4. Validate cfbs.json again after editing.
5. Save changes and make commits.
6. Return an appropriate exit code.
   0 for success, 1 for failure.
   Raising exceptions is also an option and often preferred, see main.py for exception handling code.

Note that most of the business logic (step 2) should be implemented in CFBSConfig.

The command function (in this file) should have parameters which
map closely to the command line arguments.

For example, cfbs status does not take any arguments, so the signature should be:

def status_command():

On the other hand, cfbs search takes a list of search terms:

cfbs search <terms>

So, the appropriate signature is:

def search_command(terms: List[str]):

The return type (after any decoration) of the cfbs command functions is `CFBSCommandExitCode`.
This type is indistinguishably defined to be `int`.
The return type before decoration of functions decorated by `commit_after_command` is `CFBSCommandGitResult`.
The `commit_after_command` decorator then changes the return type to `CFBSCommandExitCode`.

Todos:
1. Some of these functions are getting too long, business logic should be moved into
   CFBSConfig in cfbs_config.py. Commands should generally not call other commands,
   instead they should call the correct CFBSConfig method(s).
2. Decorators, like the git ones, should not change the parameters nor types of
   the functions they decorate. This makes them much harder to read. It applies to both types and values of parameters and returns.
"""

import os
import re
import copy
import logging as log
import json
import shutil
import tempfile
from typing import Callable, List, Optional, Union
from collections import OrderedDict
from cfbs.analyze import analyze_policyset
from cfbs.analyze import AnalyzedFiles  # noqa: F401 (used in type comments)
from cfbs.args import get_args
from typing import Iterable

from cfbs.cfbs_json import CFBSJson
from cfbs.cfbs_types import CFBSCommandExitCode, CFBSCommandGitResult
from cfbs.download import download_single_version
from cfbs.updates import ModuleUpdates, update_module
from cfbs.utils import (
    CFBSNetworkError,
    CFBSUserError,
    CFBSValidationError,
    cfbs_dir,
    cfbs_filename,
    cp_dry_overwrites,
    display_diff,
    file_diff_text,
    is_cfbs_repo,
    mkdir,
    most_relevant_version,
    read_json,
    CFBSExitError,
    remove_empty_folders,
    save_file,
    strip_right,
    pad_right,
    CFBSProgrammerError,
    get_json,
    write_json,
    rm,
    cp,
    is_a_commit_hash,
)

from cfbs.pretty import (
    pretty,
    pretty_check_file,
    pretty_file,
    CFBS_DEFAULT_SORTING_RULES,
)
from cfbs.augments import generate_augment
from cfbs.build import (
    init_out_folder,
    perform_build,
)
from cfbs.cfbs_config import CFBSConfig, CFBSReturnWithoutCommit
from cfbs.validate import (
    input_data_matches_spec,
    validate_config,
    validate_config_raise_exceptions,
    validate_module_name_content,
    validate_single_module,
)
from cfbs.internal_file_management import (
    absolute_module_copy,
    clone_and_checkout,
    clone_url_repo,
    get_path_from_url,
    is_supported_url,
    split_url_reference,
    fetch_archive,
    get_download_path,
    local_module_copy,
    SUPPORTED_ARCHIVES,
)
from cfbs.index import _VERSION_INDEX, Index
from cfbs.git import (
    git_configure_and_initialize,
    git_get_config,
    is_git_repo,
    CFBSGitError,
    head_commit_hash,
)

from cfbs.git_magic import commit_after_command, git_commit_maybe_prompt
from cfbs.prompts import prompt_user, prompt_user_yesno
from cfbs.module import Module, is_module_absolute, is_module_added_manually
from cfbs.module_input import map_file_responses

_MODULES_URL = "https://archive.build.cfengine.com/modules"

PLURAL_S = lambda args, _: "s" if len(args[0]) > 1 else ""
FIRST_ARG = lambda args, _: "'%s'" % args[0]
FIRST_ARG_SLIST = lambda args, _: ", ".join("'%s'" % module for module in args[0])

_commands = OrderedDict()


def cfbs_command(name: str):
    """
    Decorator to specify that a function is a command (verb in the CLI).
    Adds the name + function pair to the global dict of commands.
    Does not modify/wrap the function it decorates.
    Ensures cfbs command functions return a `CFBSCommandExitCode`.
    """

    def inner(function: Callable[..., CFBSCommandExitCode]):
        _commands[name] = function
        return function  # Unmodified, we've just added it to the dict

    return inner


def get_command_names():
    names = _commands.keys()
    return names


@cfbs_command("pretty")
def pretty_command(filenames: List[str], check: bool, keep_order: bool):
    if not filenames:
        raise CFBSExitError("Filenames missing for cfbs pretty command")

    sorting_rules = CFBS_DEFAULT_SORTING_RULES if keep_order else None
    num_files = 0
    for f in filenames:
        if not f or not f.endswith(".json"):
            raise CFBSExitError(
                "cfbs pretty command can only be used with .json files, not '%s'"
                % os.path.basename(f)
            )
        try:
            if check:
                if not pretty_check_file(f, sorting_rules):
                    num_files += 1
                    print("Would reformat %s" % f)
            else:
                pretty_file(f, sorting_rules)
        except FileNotFoundError:
            raise CFBSExitError("File '%s' not found" % f)
        except json.decoder.JSONDecodeError as ex:
            raise CFBSExitError("Error parsing JSON in '%s': %s" % (f, ex))
    if check:
        print("Would reformat %d file(s)" % num_files)
        return 1 if num_files > 0 else 0
    return 0


@cfbs_command("init")
def init_command(
    index=None,
    masterfiles=None,
    non_interactive=False,
    use_git: Union[bool, None] = None,
):
    if is_cfbs_repo():
        raise CFBSUserError("Already initialized - look at %s" % cfbs_filename())

    project_name = prompt_user(
        non_interactive,
        "Please enter the name of this CFEngine Build project",
        default="Example project",
    )
    description = prompt_user(
        non_interactive,
        "Please enter the description of this CFEngine Build project",
        default="Example description",
    )

    config = OrderedDict(
        {
            "name": project_name,
            "type": "policy-set",  # TODO: Prompt whether user wants to make a module
            "description": description,
            "build": [],
        }
    )  # type: OrderedDict[str, str | List | bool]
    if index:
        config["index"] = index

    if use_git is None:
        if is_git_repo():
            use_git = prompt_user_yesno(
                non_interactive,
                "This is a git repository. Do you want cfbs to make commits to it?",
            )
        else:
            use_git = prompt_user_yesno(
                non_interactive,
                "Do you want cfbs to initialize a git repository and make commits to it?",
            )

    if use_git is True:
        user_name = get_args().git_user_name
        user_email = get_args().git_user_email
        git_configure_and_initialize(
            user_name, user_email, non_interactive, description
        )

    config["git"] = use_git

    data = pretty(config, CFBS_DEFAULT_SORTING_RULES) + "\n"
    with open(cfbs_filename(), "w") as f:
        f.write(data)
    assert is_cfbs_repo()

    if use_git:
        try:
            git_commit_maybe_prompt(
                "Initialized a new CFEngine Build project",
                non_interactive,
                [cfbs_filename()],
            )
        except CFBSGitError:
            os.unlink(cfbs_filename())
            raise

    print(
        "Initialized an empty project called '{}' in '{}'".format(
            project_name, cfbs_filename()
        )
    )

    """
    The CFBSConfig instance was initally created in main(). Back then
    cfbs.json did not exist, thus the instance is empty. Ensure it is reloaded
    now that the JSON exists.
    """
    CFBSConfig.reload()

    to_add = []
    if masterfiles is None:
        if prompt_user_yesno(
            non_interactive,
            "Do you wish to build on top of the default policy set, masterfiles? (Recommended)",
        ):
            to_add = ["masterfiles"]
        else:
            answer = prompt_user(
                non_interactive,
                "Specify policy set to use instead (empty to skip)",
                default="",
            )
            if answer:
                to_add = [answer]
    elif re.match(r"[0-9]+(\.[0-9]+){2}(\-[0-9]+)?", masterfiles):
        log.debug("--masterfiles=%s appears to be a version number" % masterfiles)
        to_add = ["masterfiles@%s" % masterfiles]
    elif masterfiles != "no":
        log.debug(
            "--masterfiles=%s appears to be a branch or a commit hash" % masterfiles
        )
        # add masterfiles from URL, instead of index by name
        MPF_REPO_URL = "https://github.com/cfengine/masterfiles"
        to_add = ["%s@%s" % (MPF_REPO_URL, masterfiles), "masterfiles"]
    if to_add:
        result = add_command(to_add, added_by="cfbs init")
        if result != 0:
            return result
        # TODO: Do we need to make commits here?

    return 0


@cfbs_command("status")
def status_command():
    config = CFBSConfig.get_instance()
    validate_config_raise_exceptions(config, empty_build_list_ok=True)
    print("Name:        %s" % config["name"])
    print("Description: %s" % config["description"])
    print("File:        %s" % cfbs_filename())
    if "index" in config:
        assert config.raw_data is not None
        index = config.raw_data["index"]

        if type(index) is str:
            print("Index:       %s" % index)
        else:
            print("Index:       %s" % "inline index in cfbs.json")

    modules = config.get("build")
    if not modules:
        return 0
    print("\nModules:")
    max_name_length = config.longest_module_key_length("name")
    max_version_length = config.longest_module_key_length("version")
    counter = 1
    for m in modules:
        if m["name"].startswith("./"):
            status = "Copied"
            version = "local"
            commit = pad_right("", 40)
        else:
            path = get_download_path(m)
            status = "Downloaded" if os.path.exists(path) else "Not downloaded"
            version = m.get("version", "")
            commit = m["commit"]
        name = pad_right(m["name"], max_name_length)
        version = pad_right(version, max_version_length)
        version_with_commit = version + " "
        if m["name"].startswith("./"):
            version_with_commit += " "
        else:
            version_with_commit += "/"
        version_with_commit += " " + commit
        print("%03d %s @ %s (%s)" % (counter, name, version_with_commit, status))
        counter += 1

    return 0


@cfbs_command("search")
def search_command(terms: List[str]):
    index = CFBSConfig.get_instance().index
    results = {}

    # in order to gather all aliases, we must iterate over everything first
    for name, data in index.items():
        if "alias" in data:
            realname = data["alias"]
            if realname not in results:
                results[realname] = {}
            if "aliases" in results[realname]:
                results[realname]["aliases"].append(name)
            else:
                results[realname]["aliases"] = [name]
            continue
        if name in results:
            results[name]["description"] = data["description"]
        else:
            results[name] = {"description": data["description"], "aliases": []}

    filtered = {}
    if terms:
        for name in (
            name
            for name, data in results.items()
            if any((t for t in terms if t in name))
            or any((t for t in terms if any((s for s in data["aliases"] if t in s))))
        ):
            filtered[name] = results[name]
    else:
        filtered = results

    results = filtered
    for k, v in results.items():
        print("{}".format(k), end="")
        if any(v["aliases"]):
            print(" ({})".format(", ".join(v["aliases"])), end="")
        print(" - {}".format(v["description"]))

    return 0 if any(results) else 1


@cfbs_command("add")
@commit_after_command("Added module%s %s", [PLURAL_S, FIRST_ARG_SLIST])
def add_command(
    to_add: List[str],
    added_by="cfbs add",
    checksum=None,
    explicit_build_steps: Optional[List[str]] = None,
):
    config = CFBSConfig.get_instance()
    validate_config_raise_exceptions(config, empty_build_list_ok=True)
    r = config.add_command(to_add, added_by, checksum, explicit_build_steps)
    config.save()
    return r


@cfbs_command("remove")
@commit_after_command("Removed module%s %s", [PLURAL_S, FIRST_ARG_SLIST])
def remove_command(to_remove: List[str]):
    config = CFBSConfig.get_instance()
    validate_config_raise_exceptions(config, empty_build_list_ok=True)
    if "build" not in config:
        raise CFBSExitError(
            'Cannot remove any modules because the "build" key is missing from cfbs.json'
        )
    modules = config["build"]

    def _get_dependents(dependency) -> list:
        """Get all modules that depend on the given module"""
        if len(modules) < 2:
            return []
        dependents = []
        for module in modules:
            if dependency in module.get("dependencies", []):
                dependents.append(module["name"])
        return dependents

    def _get_all_dependents_recursive(module_name, visited=None) -> set:
        """Recursively get all modules that depend on this module"""
        if visited is None:
            visited = set()
        if module_name in visited:
            return visited
        visited.add(module_name)

        direct_dependents = _get_dependents(module_name)
        for dependent in direct_dependents:
            _get_all_dependents_recursive(dependent, visited)
        return visited

    def _get_module_by_name(name) -> Union[dict, None]:
        if not name.startswith("./") and name.endswith(".cf") and os.path.exists(name):
            name = "./" + name
        for module in modules:
            if module["name"] == name:
                return module
        return None

    def _repo_path(url):
        try:
            return get_path_from_url(url)
        except CFBSExitError:
            return None

    def _get_modules_by_url(url) -> list:
        # Match the same repository regardless of scheme, user and `.git`, e.g.
        # `git@github.com:org/repo.git` matches `https://github.com/org/repo`,
        # and if `@<commit or branch>` is given, only the module(s) using it:
        reference = None
        if not url.endswith(SUPPORTED_ARCHIVES):
            url, reference = split_url_reference(url)
        repo = _repo_path(url)
        return [
            m
            for m in modules
            if "url" in m
            and (m["url"] == url or (repo and _repo_path(m["url"]) == repo))
            and reference in (None, m.get("branch"), m.get("commit"))
        ]

    modules_to_remove = set()

    removal_msg = lambda module, all_affected: (
        (
            "Module '%s' is a dependency of the following module%s: %s.\n"
            "Removing '%s' will also remove %s.\n"
            "Do you wish to continue?"
        )
        % (
            module["name"],
            "s" if len(all_affected) > 1 else "",
            ", ".join(sorted(all_affected)),
            module["name"],
            "these modules" if len(all_affected) > 1 else "this module",
        )
        if all_affected
        else "Do you wish to remove '%s'?" % module["name"]
    )

    for name in to_remove:
        if is_supported_url(name):
            matches = _get_modules_by_url(name)
            if not matches:
                raise CFBSExitError("Could not find module with URL '%s'" % name)
            for module in matches:
                all_affected = _get_all_dependents_recursive(module["name"])
                all_affected.discard(module["name"])
                prompt_msg = removal_msg(module, all_affected)

                if prompt_user_yesno(
                    config.non_interactive,
                    prompt_msg,
                ):
                    modules_to_remove.add(module["name"])
                    modules_to_remove.update(all_affected)
                else:
                    print("Skipping removal of '%s'" % module["name"])
        else:
            module = _get_module_by_name(name)
            if not module:
                print("Module '%s' not found" % name)
                continue

            all_affected = _get_all_dependents_recursive(module["name"])
            all_affected.discard(module["name"])
            prompt_msg = removal_msg(module, all_affected)

            if prompt_user_yesno(
                config.non_interactive,
                prompt_msg,
            ):
                modules_to_remove.add(module["name"])
                modules_to_remove.update(all_affected)
            else:
                print("Skipping removal of '%s'" % module["name"])

    removed_modules = []
    msg = ""
    files = []

    while modules_to_remove:
        for module_name in list(modules_to_remove):
            module = _get_module_by_name(module_name)
            if module:
                print("Removing module '%s'" % module_name)
                modules.remove(module)
                removed_modules.append(module)
                msg += "\n - Removed module '%s'" % module_name
            modules_to_remove.remove(module_name)

            input_path = os.path.join(".", module_name, "input.json")
            if os.path.isfile(input_path) and prompt_user_yesno(
                config.non_interactive,
                "Module '%s' has input data '%s'. Do you want to remove it?"
                % (module_name, input_path),
                default="no",
            ):
                files.append(input_path)
                msg += "\n - Removed input data for module '%s'" % module_name
                log.debug("Deleted module data '%s'" % input_path)

    # Remove orphans
    deps = get_unused_dependancies(config)
    if deps:
        print(
            "The following modules were added as dependencies but are no longer needed:"
        )
        for module in deps:
            name = module.get("name", "")
            description = module.get("description", "")
            added_by = module.get("added_by", "")
            print("%s - %s - added by: %s" % (name, description, added_by))

        if prompt_user_yesno(
            config.non_interactive,
            "Do you wish to remove these modules?",
        ):
            for dep in sorted(deps, key=lambda x: x["name"]):
                msg += "\n - Removed module '%s'" % dep["name"]
                modules.remove(dep)
                removed_modules.append(dep)

    num_removed = len(removed_modules)
    num_lines = len(msg.strip().splitlines())
    changes_made = num_lines > 0

    if num_lines > 1:
        msg = "Removed %d modules\n" % num_removed + msg
    else:
        msg = msg[4:]  # Remove the '\n - ' part of the message

    config.save()
    for input_path in files:
        rm(input_path)
    return CFBSCommandGitResult(0, changes_made, msg, files)


def get_unused_dependancies(config):
    modules = config.get("build", [])

    def _someone_needs_me(this) -> bool:
        if ("added_by" not in this) or is_module_added_manually(this["added_by"]):
            return True
        for other in modules:
            if "dependencies" not in other:
                continue
            if this["name"] in other["dependencies"]:
                return _someone_needs_me(other)
        return False

    to_remove = list()
    for module in modules:
        if not _someone_needs_me(module):
            to_remove.append(module)
    return to_remove


@cfbs_command("clean")
@commit_after_command("Cleaned unused modules")
def clean_command(config=None):
    r = _clean_unused_modules(config)
    return CFBSCommandGitResult(r)


def _clean_unused_modules(config=None):
    if not config:
        config = CFBSConfig.get_instance()
    config.warn_about_unknown_keys()
    if "build" not in config:
        log.warning('No "build" key with modules - nothing to clean')
        return 0
    modules = config["build"]
    if len(modules) == 0:
        return 0

    to_remove = get_unused_dependancies(config)

    if not to_remove:
        raise CFBSReturnWithoutCommit(0)

    print("The following modules were added as dependencies but are no longer needed:")
    for module in to_remove:
        name = module["name"] if "name" in module else ""
        description = module["description"] if "description" in module else ""
        added_by = module["added_by"] if "added_by" in module else ""
        print("%s - %s - added by: %s" % (name, description, added_by))

    if prompt_user_yesno(
        config.non_interactive,
        "Do you wish to remove these modules?",
    ):
        for module in to_remove:
            modules.remove(module)
        config.save()

    return 0


@cfbs_command("update")
@commit_after_command("Updated module%s", [PLURAL_S])
def update_command(to_update):
    config = CFBSConfig.get_instance()
    r = validate_config(config, empty_build_list_ok=True)
    valid_before = r == 0
    if not valid_before:
        log.warning(
            "Your cfbs.json fails validation before update "
            + "(see messages above) - "
            + "We will attempt update anyway, hoping newer "
            + "versions of modules might fix the issues"
        )
    build = config["build"]

    # Update all modules in build if none specified
    to_update = (
        [Module(m) for m in to_update]
        if to_update
        else [Module(m["name"]) for m in build]
    )

    updated = []
    module_updates = ModuleUpdates(config)
    index = None

    old_modules = []
    new_modules = []
    update_objects = []
    for update in to_update:
        old_module = config.get_module_from_build(update.name)

        if old_module is not None and "index" in old_module:
            index = Index(old_module["index"])
        else:
            index = config.index

        if not old_module:
            index.translate_alias(update)
            old_module = config.get_module_from_build(update.name)

        if not old_module:
            log.warning(
                "old_Module '%s' not in build. Skipping its update." % update.name
            )
            continue

        index = Index(old_module["index"]) if "index" in old_module else config.index

        if not old_module:
            index.translate_alias(update)
            old_module = config.get_module_from_build(update.name)

        if not old_module:
            log.warning("Module '%s' not in build. Skipping its update." % update.name)
            continue
        if "url" in old_module:
            if old_module["url"].endswith(SUPPORTED_ARCHIVES):
                log.warning(
                    "Module '%s' was added from an archive URL, which can't be updated. "
                    % old_module["name"]
                    + "Skipping its update."
                )
                continue
            branch = old_module.get("branch")
            path, commit = clone_url_repo(old_module["url"], branch)
            remote_config = CFBSJson(
                path=path, url=old_module["url"], url_commit=commit, url_branch=branch
            )

            module_name = old_module["name"]
            provides = remote_config.get_provides(old_module.get("added_by"))

            if not module_name or module_name not in provides:
                continue

            new_module = provides[module_name]
        elif is_module_absolute(old_module["name"]):
            new_module = index.get_module_object(update.name)
            # Module objects for absolute modules are generated, not looked up
            # in the index, so this is never None:
            assert new_module is not None
            new_module["commit"] = head_commit_hash(old_module["name"])
        else:

            if "version" not in old_module:
                log.warning(
                    "Module '%s' not updatable. Skipping its update."
                    % old_module["name"]
                )
                log.debug("Module '%s' has no version attribute." % old_module["name"])
                continue

            if update.version and not index.exists(update):
                log.warning(
                    "Module '%s' version '%s' is not present in the index,"
                    " cannot update it." % (old_module["name"], update.version)
                )
                continue

            index_info = index.get_module_object(update)
            if not index_info:
                log.warning(
                    "Module '%s' not present in the index, cannot update it."
                    % old_module["name"]
                )
                continue

            local_ver = [
                int(version_number)
                for version_number in re.split(r"[-\.]", old_module["version"])
            ]
            index_ver = [
                int(version_number)
                for version_number in re.split(r"[-\.]", index_info["version"])
            ]
            if local_ver == index_ver:
                print("Module '%s' already up to date" % old_module["name"])
                continue
            elif local_ver > index_ver:
                log.warning(
                    "Downgrading module '%s' from %s to %s."
                    % (old_module["name"], old_module["version"], index_info["version"])
                )

            new_module = index_info
        update_objects.append(update)
        old_modules.append(old_module)
        new_modules.append(new_module)

    assert len(old_modules) == len(update_objects)
    assert len(old_modules) == len(new_modules)

    # We don't validate old modules here because we want to allow
    # cfbs update to fix invalid modules with a newer valid version.

    # Validate new modules, we don't want to add them unless they are valid:
    for update, module in zip(update_objects, new_modules):
        validate_single_module(
            context="build",
            name=update.name,
            module=module,
            config=None,
            local_check=True,
        )

    for old_module, new_module, update in zip(old_modules, new_modules, update_objects):
        update_module(old_module, new_module, module_updates, update)
        updated.append(update)

    if module_updates.new_deps:
        assert index is not None
        objects = [
            index.get_module_object(d, module_updates.new_deps_added_by[d])
            for d in module_updates.new_deps
        ]
        config.add_with_dependencies(objects)
    r = validate_config(config, empty_build_list_ok=False)
    valid_after = r == 0
    if not valid_after:
        if valid_before:
            raise CFBSValidationError(
                "The cfbs.json was valid before update, "
                + "but is invalid after adding new versions "
                + "of modules - aborting update "
                + "(see validation error messages above)"
            )
        raise CFBSValidationError(
            "The cfbs.json was invalid before update, "
            + "but updating modules did not fix it - aborting update "
            + "(see validation error messages above)"
        )
    config.save()

    if module_updates.changes_made:
        if len(updated) > 1:
            module_updates.msg = (
                "Updated %d modules\n" % len(updated) + module_updates.msg
            )
        else:
            # Remove the '\n - ' part of the message
            module_updates.msg = module_updates.msg[len("\n - ") :]
        print("%s\n" % module_updates.msg)
    else:
        print("Modules are already up to date")

    return CFBSCommandGitResult(
        0, module_updates.changes_made, module_updates.msg, module_updates.files
    )


@cfbs_command("validate")
def validate_command(paths=None, index_arg=None):
    if paths:
        ret_value = 0

        for path in paths:
            # Exit out early if we find anything wrong like missing files:
            if not os.path.exists(path):
                raise CFBSUserError("Specified path '{}' does not exist".format(path))
            if path.endswith(".json") and not os.path.isfile(path):
                raise CFBSUserError(
                    "'{}' is not a file - Please specify a path to a cfbs project file, ending in .json, or a folder containing a cfbs.json".format(
                        path
                    )
                )
            if not path.endswith(".json") and not os.path.isfile(
                os.path.join(path, "cfbs.json")
            ):
                raise CFBSUserError(
                    "No CFBS project file found at '{}'".format(
                        os.path.join(path, "cfbs.json")
                    )
                )

            # Convert folder to folder/cfbs.json if appropriate:
            if not path.endswith(".json"):
                assert os.path.isdir(path)
                path = os.path.join(path, "cfbs.json")
            assert os.path.isfile(path)

            # Actually open the file and perform validation:
            config = CFBSJson(path=path, index_argument=index_arg)

            r = validate_config(config)
            if r != 0:
                log.warning("Validation of project at path %s failed" % path)
                ret_value = 1
            else:
                print("Successfully validated the project at path", path)

        return ret_value

    if not is_cfbs_repo():
        # TODO change CFBSExitError to CFBSUserError here
        raise CFBSExitError(
            "Cannot validate: this is not a CFBS project. "
            + "Use `cfbs init` to start a new project in this directory, or provide a path to a CFBS project to validate."
        )

    config = CFBSConfig.get_instance()
    return validate_config(config)


def _download_dependencies(config: CFBSConfig, redownload=False, ignore_versions=False):
    # TODO: This function should be split in 2:
    #       1. Code for downloading things into ~/.cache/cfengine
    #       2. Code for copying things into ./out
    print("\nModules:")
    counter = 1
    max_length = config.longest_module_key_length("name")
    build = config.get("build")
    if build is None:
        return
    for module in build:
        name = module["name"]
        if name.startswith("./"):
            local_module_copy(module, counter, max_length)
            counter += 1
            continue
        if name.startswith("/"):
            absolute_module_copy(module, counter, max_length)
            counter += 1
            continue
        if "commit" not in module:
            raise CFBSExitError("module %s must have a commit property" % name)
        commit = module["commit"]
        if not is_a_commit_hash(commit):
            raise CFBSExitError("'%s' is not a commit reference" % commit)

        url = module.get("url") or module["repo"]
        url = strip_right(url, ".git")
        commit_dir = get_download_path(module)
        if redownload:
            rm(commit_dir, missing_ok=True)
        if "subdirectory" in module:
            module_dir = os.path.join(commit_dir, module["subdirectory"])
        else:
            module_dir = commit_dir
        if not os.path.exists(module_dir):
            if url.endswith(SUPPORTED_ARCHIVES):
                if os.path.exists(commit_dir) and "subdirectory" in module:
                    raise CFBSExitError(
                        "Subdirectory '%s' for module '%s' was not found in fetched archive '%s': "
                        % (module["subdirectory"], name, url)
                        + "Please check cfbs.json for possible typos."
                    )
                fetch_archive(url, commit)
            # a couple of cases where there will not be an archive available:
            # - using an alternate index (index property in module data)
            # - added by URL instead of name (no version property in module data)
            elif "index" in module or "url" in module or ignore_versions:
                if os.path.exists(commit_dir) and "subdirectory" in module:
                    raise CFBSExitError(
                        "Subdirectory '%s' for module '%s' was not found in cloned repository '%s': "
                        % (module["subdirectory"], name, url)
                        + "Please check cfbs.json for possible typos."
                    )
                clone_and_checkout(url, commit_dir, commit)
            else:
                try:
                    versions = get_json(_VERSION_INDEX)
                except CFBSNetworkError:
                    raise CFBSExitError(
                        "Downloading CFEngine Build Module Index failed - check your Wi-Fi / network settings."
                    )
                try:
                    checksum = versions[name][module["version"]]["archive_sha256"]
                except KeyError:
                    raise CFBSExitError(
                        "Cannot verify checksum of the '%s' module" % name
                    )
                # A URL, so "/" on every OS (os.path.join gives "\" on Windows)
                module_archive_url = "%s/%s/%s.tar.gz" % (_MODULES_URL, name, commit)
                fetch_archive(
                    module_archive_url, checksum, directory=commit_dir, with_index=False
                )
        target = "out/steps/%03d_%s_%s/" % (counter, module["name"], commit)
        module["_directory"] = target
        module["_counter"] = counter
        subdirectory = module.get("subdirectory", None)
        if not subdirectory:
            cp(commit_dir, target)
        else:
            cp(os.path.join(commit_dir, subdirectory), target)
        print(
            "%03d %s @ %s (Downloaded)" % (counter, pad_right(name, max_length), commit)
        )
        counter += 1


@cfbs_command("download")
def download_command(force, ignore_versions=False):
    config = CFBSConfig.get_instance()
    r = validate_config(config)
    if r != 0:
        log.warning(
            "At least one error encountered while validating your cfbs.json file."
            + "\nPlease see the error messages above and apply fixes accordingly."
            + "\nIf not fixed, these errors will cause your project to not build in future cfbs versions."
        )
    _download_dependencies(config, redownload=force, ignore_versions=ignore_versions)
    return 0


@cfbs_command("build")
def build_command(ignore_versions=False, diffs_filename=None):
    config = CFBSConfig.get_instance()
    r = validate_config(config)
    if r != 0:
        log.warning(
            "At least one error encountered while validating your cfbs.json file."
            + "\nPlease see the error messages above and apply fixes accordingly."
            + "\nIf not fixed, these errors will cause your project to not build in future cfbs versions."
        )
        # We want the cfbs build command to be as backwards compatible as possible,
        # so we try building anyway and don't return error(s)
    init_out_folder()
    _download_dependencies(config, ignore_versions=ignore_versions)
    r = perform_build(config, diffs_filename)
    return r


@cfbs_command("install")
def install_command(args):
    if len(args) > 1:
        raise CFBSExitError(
            "Only one destination is allowed for command: cfbs install [destination]"
        )
    if not os.path.exists("out/masterfiles"):
        r = build_command()
        if r != 0:
            return r

    if os.getuid() == 0:
        destination = "/var/cfengine/masterfiles"
    if len(args) > 0:
        destination = args[0]
    elif os.getuid() == 0:
        destination = "/var/cfengine/masterfiles"
    else:
        destination = os.path.join(os.environ["HOME"], ".cfagent/inputs")
    if not destination.startswith("/") and not destination.startswith("./"):
        destination = "./" + destination
    rm(destination, missing_ok=True)
    cp("out/masterfiles", destination)
    print("Installed to %s" % destination)
    return 0


@cfbs_command("help")
def help_command():
    raise CFBSProgrammerError("help_command should not be called, as we use argparse")


def _print_module_info(data):
    def human_readable(key: str):
        if key == "repo":
            return "Repository"
        if key == "url":
            return "URL"
        return key.title().replace("_", " ")

    ordered_keys = [
        "module",
        "description",
        "tags",
        "dependencies",
        "index",
        "subdirectory",
        "url",
        "repo",
        "version",
        "branch",
        "commit",
        "by",
        "status",
    ]
    for key in ordered_keys:
        if key in data:
            if key in ["tags", "dependencies"]:
                value = ", ".join(data[key])
            else:
                value = data[key]
            print("{}: {}".format(human_readable(key), value))


@cfbs_command("show")
@cfbs_command("info")
def info_command(modules: List[str]):
    if not modules:
        raise CFBSExitError(
            "info/show command requires one or more module names as arguments"
        )
    config = CFBSConfig.get_instance()
    config.warn_about_unknown_keys()
    index = config.index

    build = config.get("build", [])
    assert isinstance(build, list)

    alias = None

    for module in modules:
        print()  # whitespace for readability
        in_build = any(m for m in build if m["name"] == module)
        if not index.exists(module) and not in_build:
            print("Module '{}' does not exist".format(module))
            continue
        if in_build:
            # prefer information from the local source
            data = next(m for m in build if m["name"] == module)
            status_text = "Added"
        elif module in index:
            data = index[module]
            if "alias" in data:
                alias = module
                module = data["alias"]
                data = index[module]
            status_text = "Added" if in_build else "Not added"
        else:
            if not module.startswith("./"):
                module = "./" + module
            data = next((m for m in build if m["name"] == module), None)
            if data is None:
                print("Path {} exists but is not yet added as a module.".format(module))
                continue
            status_text = "Added"

        if status_text == "Added":
            if "added_by" in data:
                if data["added_by"] == "cfbs convert":
                    status_text = "Added during 'cfbs convert'"
                elif data["added_by"] == "cfbs init":
                    if "url" in data:
                        status_text = "Added from URL (not from default index)"
                    else:
                        status_text = "Added from name"
                    status_text += " during 'cfbs init'"
                elif data["added_by"].startswith("cfbs "):
                    # normally "cfbs add" - written more generally as a safer fallback
                    if "url" in data:
                        status_text = (
                            "Added by 'cfbs add <url>', not from default index"
                        )
                    else:
                        status_text = "Added by 'cfbs add <module-name>'"
                else:
                    status_text = "Added by %s as a dependency" % data["added_by"]

            if "input" in data:
                input_path = os.path.join(data["name"], "input.json")
                if not input_path.startswith("./"):
                    input_path = "./" + input_path
                if os.path.isfile(input_path):
                    status_text += ", has input in %s" % input_path
                else:
                    status_text += ", supports input (but has no input yet)"
        data["status"] = status_text
        data["module"] = (module + "({})".format(alias)) if alias else module
        _print_module_info(data)
    print()  # extra line for ease of reading
    return 0


@cfbs_command("analyze")
@cfbs_command("analyse")
def analyze_command(
    policyset_paths,
    json_filename=None,
    reference_version=None,
    masterfiles_dir=None,
    user_ignored_path_components=None,
    offline=False,
    verbose=False,
):
    if len(policyset_paths) == 0:
        # no policyset path is a shorthand for using the current directory as the policyset path
        log.info(
            "No path was provided. Using the current directory as the policy set path."
        )
        path = "."
    else:
        # currently, only support analyzing only one path
        path = policyset_paths[0]

        if len(policyset_paths) > 1:
            log.warning(
                "More than one path to analyze provided. Analyzing the first one and ignoring the others."
            )

    if not os.path.isdir(path):
        raise CFBSExitError("the provided policy set path is not a directory")

    if masterfiles_dir is None:
        masterfiles_dir = "masterfiles"
    # override masterfiles directory name (e.g. "inputs")
    # strip trailing path separators
    masterfiles_dir = masterfiles_dir.rstrip(os.sep)
    # we assume the modules directory is always called "modules"
    # thus `masterfiles_dir` can't be set to "modules"
    if masterfiles_dir == "modules":
        log.warning(
            'The masterfiles directory cannot be named "modules". Using the name "masterfiles" instead.'
        )
        masterfiles_dir = "masterfiles"

    # the policyset path can either contain only masterfiles (masterfiles-path), or contain folders containing modules and masterfiles (parent-path)
    # try to automatically determine which one it is (by checking whether `path` contains `masterfiles_dir`)
    is_parentpath = os.path.isdir(os.path.join(path, masterfiles_dir))

    print("Policy set path:", path, "\n")

    analyzed_files, versions_data = analyze_policyset(
        path,
        is_parentpath,
        reference_version,
        masterfiles_dir,
        user_ignored_path_components,
        offline,
    )

    versions_data.display(verbose)
    analyzed_files.display()

    if json_filename is not None:
        json_dict = OrderedDict()

        json_dict["policy_set_path"] = path
        json_dict["versions_data"] = versions_data.to_json_dict()
        json_dict["analyzed_files"] = analyzed_files.to_json_dict()

        write_json(json_filename + ".json", json_dict)

    return 0


class _ConvertState:
    """Shared state for a single `cfbs convert` run.

    Bundles the fields `_cfbs_convert_*` helpers use instead of having to pass them
    at each call-site.
    """

    def __init__(self, dir_name, path_string, non_interactive, offline):
        self.dir_name = dir_name
        self.path_string = path_string  # path to the to-be-converted dir
        self.non_interactive = non_interactive
        self.offline = offline
        self.backup_dir = (
            None
        )  # type: Optional[str]  # temp copy taken before messing with the project
        self.retain_git = False  # did we move a pre-existing `.git` to the root?
        self.is_functional = False  # once True, cleanup() is a no-op

        # both set by _cfbs_convert_analyze_policyset()
        self.analyzed_files = None  # type: Optional[AnalyzedFiles]
        self.masterfiles_version = None  # type: Optional[str]

    def cleanup(self):
        if self.is_functional:
            return
        rm(cfbs_filename(), missing_ok=True)
        if self.backup_dir is not None:
            # a pre-existing `.git`-directory was moved or removed, so
            # restore the original directory (including its `.git`) from
            # the backup we took before touching anything
            print("Restoring '%s' to its original state..." % self.path_string)
            rm(self.path_string, missing_ok=True)
            rm(".git", missing_ok=True)
            cp(self.backup_dir, self.path_string)
            if hasattr(os, "sync"):
                # make sure the backup is restored before removing it
                os.sync()
            rm(self.backup_dir, missing_ok=True)
            self.backup_dir = None
        elif not self.retain_git:
            rm(".git", missing_ok=True)

    def mark_functional(self):
        """Call once the project is valid/buildable - later failures should
        no longer roll back everything that came before."""
        self.is_functional = True
        if self.backup_dir is not None:
            rm(self.backup_dir, missing_ok=True)
            self.backup_dir = None


def _cfbs_convert_git_commit(
    state: _ConvertState,
    commit_message: str,
    add_scope: Union[str, Iterable[str]] = "all",
):
    print("Creating Git commit...")
    try:
        git_commit_maybe_prompt(commit_message, state.non_interactive, scope=add_scope)
    except CFBSGitError:
        if state.is_functional:
            log.warning("Git commit failed, continuing without committing...")
            return
        state.cleanup()
        raise CFBSExitError("Failed to create git commit, aborting conversion.")


def _cfbs_convert_check_directory(non_interactive, offline):
    """Ensure we're in a directory holding exactly one `masterfiles-*` subdir.

    Returns a fresh `_ConvertState` for the rest of the command to use.
    """
    dir_content = [f.name for f in os.scandir(".")]
    if not (len(dir_content) == 1 and dir_content[0].startswith("masterfiles-")):
        raise CFBSUserError(
            "cfbs convert must be run in a directory containing only one item, a subdirectory named masterfiles-<some-name>"
        )
    dir_name = dir_content[0]
    path_string = "./" + dir_name + "/"
    return _ConvertState(dir_name, path_string, non_interactive, offline)


def _cfbs_convert_handle_git(state: _ConvertState):
    """Deal with a pre-existing `.git` in the policy set: retain, remove, or abort.

    Sets `state.retain_git` and `state.backup_dir` (a temp copy of the policy
    set taken before anything destructive happens, left `None` when there
    was no `.git` to deal with).
    """
    path_string = state.path_string
    non_interactive = state.non_interactive
    if not os.path.isdir(os.path.join(path_string, ".git")):
        return

    print(
        "A `.git`-directory already exists inside %s and it will not be possible to initialize a cfbs-project"
        % path_string
    )
    # back up the directory before doing anything destructive to it, so
    # a failure can restore it to its original state instead of leaving it half-converted
    state.backup_dir = tempfile.mkdtemp(prefix="cfbs-convert-backup-")
    cp(path_string, state.backup_dir)

    if prompt_user_yesno(
        non_interactive,
        "Would you like to retain the git history of this repository? "
        "(the existing `.git`-directory will be moved to the root of "
        "the new CFBS project and become its git history)",
    ):
        print(
            "Moving the `.git`-directory from '%s' to the root of the new project..."
            % path_string
        )
        shutil.move(os.path.join(path_string, ".git"), ".git")
        state.retain_git = True
        # the retained repo may not have a committer identity configured
        if git_get_config("user.name") is None or git_get_config("user.email") is None:
            try:
                git_configure_and_initialize(
                    get_args().git_user_name,
                    get_args().git_user_email,
                    non_interactive,
                )
            except:
                state.cleanup()
                raise
        _cfbs_convert_git_commit(
            state,
            "Moved CFEngine policy related files to subdirectory to convert this repository into a CFEngine Build project",
        )
    elif prompt_user_yesno(
        non_interactive, "Do you want to remove the `.git`-directory instead?"
    ):
        rm(os.path.join(path_string, ".git"))
    else:
        rm(state.backup_dir, missing_ok=True)
        state.backup_dir = None
        raise CFBSExitError("`.git`-directory was not removed, exiting.")


def _cfbs_convert_validate_policyset(state: _ConvertState):
    """Validate the local module and confirm it looks like a masterfiles policy set."""
    dir_name, path_string = state.dir_name, state.path_string
    try:
        validate_module_name_content(path_string)
    except:
        state.cleanup()
        raise

    promises_cf_path = os.path.join(dir_name, "promises.cf")
    if not os.path.isfile(promises_cf_path):
        state.cleanup()
        raise CFBSUserError(
            "The file '"
            + promises_cf_path
            + "' does not exist - make sure '"
            + path_string
            + "' is a policy set based on masterfiles."
        )

    print(
        "Found policy set in '%s' with 'promises.cf' in the expected location."
        % path_string
    )


def _cfbs_convert_analyze_policyset(state: _ConvertState):
    """Analyze the policy set and determine which masterfiles version to target.

    Sets `state.analyzed_files` and `state.masterfiles_version`.
    """
    dir_name, path_string = state.dir_name, state.path_string
    print("Analyzing '" + path_string + "'...")
    try:
        analyzed_files, _ = analyze_policyset(
            path=dir_name,
            is_parentpath=False,
            reference_version=None,
            masterfiles_dir=dir_name,
            ignored_path_components=None,
            offline=state.offline,
        )
    except:
        print("Analyzing the policy set failed, aborting conversion.")
        state.cleanup()
        raise

    current_index = CFBSConfig.get_instance().index
    masterfiles = current_index.get_module_object("masterfiles")
    if masterfiles is None:
        state.cleanup()
        raise CFBSExitError("Could not find the 'masterfiles' module in the index")
    default_version = masterfiles["version"]

    reference_version = analyzed_files.reference_version
    if reference_version is None:
        print(
            "Did not detect any version of masterfiles, proceeding using the default version (%s)."
            % default_version
        )
        masterfiles_version = default_version
    else:
        print("Detected version %s of masterfiles." % reference_version)
        masterfiles_version = reference_version

    state.analyzed_files = analyzed_files
    state.masterfiles_version = masterfiles_version


def _cfbs_convert_init_project(state: _ConvertState):
    """Initialize the new CFBS project. Returns the init_command return code."""
    print("Initializing a new CFBS project...")
    assert not is_git_repo(state.path_string)
    # if git history was retained, its .git directory was already moved to
    # the root, otherwise there shouldn't be a .git directory yet
    if state.retain_git:
        assert is_git_repo()
    else:
        assert not is_git_repo()

    try:
        r = init_command(
            masterfiles="no", non_interactive=state.non_interactive, use_git=True
        )
    except CFBSGitError:
        state.cleanup()
        print(
            "A Git operation failed during initialization of a new CFBS project, aborting conversion."
        )
        raise
    except:
        print("Initializing a new CFBS project failed, aborting conversion.")
        state.cleanup()
        raise

    # cfbs-init should've created a Git repository, or reused the retained one
    assert is_git_repo()
    if r != 0:
        print("Initializing a new CFBS project failed, aborting conversion.")
        state.cleanup()
    return r


def _cfbs_convert_add_modules(state: _ConvertState):
    """Add the masterfiles module and the local policy files. Returns a code."""
    print("Adding masterfiles %s to the project..." % state.masterfiles_version)
    try:
        r = add_command(
            ["masterfiles@%s" % state.masterfiles_version], added_by="cfbs convert"
        )
    except:
        print(
            "Adding the masterfiles module to the project failed, aborting conversion."
        )
        state.cleanup()
        raise
    if r != 0:
        print(
            "Adding the masterfiles module to the project failed, aborting conversion."
        )
        state.cleanup()
        return r

    print("Adding the policy files...")
    try:
        r = add_command(
            [state.path_string],
            added_by="cfbs convert",
            explicit_build_steps=["copy ./ ./"],
        )
    except:
        print("Adding the policy files module failed, aborting conversion.")
        state.cleanup()
        raise
    if r != 0:
        print("Adding the policy files module failed, aborting conversion.")
        state.cleanup()
        return r

    return 0


def _cfbs_convert_delete_unmodified(state: _ConvertState):
    """Delete files identical (same filepath + checksum) to the target masterfiles."""
    assert state.analyzed_files is not None
    analyzed_files = state.analyzed_files
    # here, matching files are files that have identical (filepath, checksum)
    if len(analyzed_files.unmodified) == 0:
        return

    print(
        "Deleting matching files between masterfiles %s and '%s'..."
        % (state.masterfiles_version, state.path_string)
    )
    for unmodified_mpf_file in analyzed_files.unmodified:
        rm(os.path.join(state.dir_name, unmodified_mpf_file))

    _cfbs_convert_git_commit(state, "Deleted unmodified policy files")


def _cfbs_convert_delete_other_version_files(state: _ConvertState):
    """Offer to delete files that came from *other* masterfiles versions."""
    assert state.analyzed_files is not None and state.masterfiles_version is not None
    non_interactive = state.non_interactive
    masterfiles_version = state.masterfiles_version
    print(
        "The next conversion step is to handle files from other versions of masterfiles."
    )
    if not prompt_user_yesno(non_interactive, "Do you want to continue?"):
        raise CFBSExitError("User did not proceed, exiting.")

    other_versions_files = state.analyzed_files.different
    if len(other_versions_files) == 0:
        print("There are no files from other versions of masterfiles.")
        return

    print(
        "The following files are taken from other versions of masterfiles (not %s):"
        % masterfiles_version
    )
    other_versions_files = sorted(other_versions_files)
    files_to_delete = []
    for other_version_file, other_versions in other_versions_files:
        relevant_version_text = most_relevant_version(
            other_versions, masterfiles_version
        )
        if len(other_versions) > 1:
            relevant_version_text += ", ..."
        print("-", other_version_file, "(%s)" % relevant_version_text)
        files_to_delete.append(other_version_file)
    print(
        "This usually indicates that someone made mistakes during past upgrades and it's recommended to delete these."
    )
    print(
        "Your policy set will include the versions from %s instead (if they exist)."
        % masterfiles_version
    )
    print(
        "(Deletions will be visible in Git history so you can review or revert later)."
    )
    if prompt_user_yesno(
        non_interactive, "Delete files from other versions? (Recommended)"
    ):
        print("Deleting %s files..." % len(files_to_delete))
        for file_d in files_to_delete:
            rm(os.path.join(state.dir_name, file_d))

        _cfbs_convert_git_commit(state, "Deleted policy files from other versions")
        print("Done.", end=" ")


def _cfbs_convert_show_diff(
    state: _ConvertState,
    mpf_dir_path,
    mpf_version_dir_path,
    mpf_filepath,
    modified_file_path,
):
    """Show a diff between the user's file and the original.

    Returns whether the diff was actually displayed.
    """
    display_diffs = True
    if not os.path.exists(mpf_version_dir_path):
        try:
            download_single_version(mpf_dir_path, state.masterfiles_version)
        except Exception as e:
            print(
                "Downloading original masterfiles failed (%s), continuing conversion without displaying file diffs."
                % str(e)
            )
            display_diffs = False
    if display_diffs:
        try:
            display_diff(mpf_filepath, modified_file_path)
        except:
            log.warning(
                "Displaying a diff between your file and the default file failed, continuing without displaying a diff..."
            )
    return display_diffs


def _cfbs_convert_convert_to_patch(
    state: _ConvertState,
    mpf_filepath,
    modified_file,
    modified_file_path,
    first_patch_conversion,
):
    """Convert one modified file into a `.patch` under the patches module.

    Returns the (possibly updated) `first_patch_conversion` flag.
    """
    print("Converting './%s' into a patch file..." % modified_file)
    patches_dir = "custom-masterfiles-patches"
    patches_module = "./" + patches_dir + "/"

    file_diff_data = file_diff_text(
        mpf_filepath, modified_file_path, modified_file, modified_file
    )

    patch_filename = modified_file.replace("/", "_") + ".patch"
    patch_path = os.path.join(patches_dir, patch_filename)
    # append a number if there are multiple files with the same filename
    suffix = 1
    while os.path.exists(patch_path):
        patch_filename = modified_file.replace("/", "_") + "-" + str(suffix) + ".patch"
        patch_path = os.path.join(patches_dir, patch_filename)
        suffix += 1

    # saving the .patch file should be done before creating the patches module
    try:
        save_file(patch_path, file_diff_data)
    except:
        log.warning(
            "Saving the patch file failed - keeping the modified file as is instead and continuing..."
        )
        return first_patch_conversion  # unchanged: this file is effectively skipped

    # make the patches local module on first use
    if first_patch_conversion:
        print("Adding patches local module...")
        mkdir(patches_dir)

        config = CFBSConfig.get_instance()
        config.add_command(
            [patches_module],
            added_by="cfbs convert",
            explicit_build_steps=["patch " + patch_filename],
        )
        config.save()
    else:
        config = CFBSConfig.get_instance()
        config.add_patch_step(patches_module, patch_filename)

    print("Deleting './%s'..." % modified_file)
    rm(modified_file_path)

    if first_patch_conversion:
        _cfbs_convert_git_commit(
            state,
            "Added patches local module, converted './%s' into a .patch file"
            % modified_file,
        )
    else:
        _cfbs_convert_git_commit(
            state, "Converted './%s' into a .patch file" % modified_file
        )

    return False


def _cfbs_convert_handle_modified_files(state: _ConvertState):
    """Walk each custom-modified file and let the user drop / keep / patch it."""
    assert state.analyzed_files is not None and state.masterfiles_version is not None
    dir_name = state.dir_name
    non_interactive = state.non_interactive
    masterfiles_version = state.masterfiles_version
    print(
        "The next conversion step is to handle files which have custom modifications."
    )
    if not prompt_user_yesno(non_interactive, "Do you want to continue?"):
        raise CFBSExitError("User did not proceed, exiting.")

    modified_files = state.analyzed_files.modified
    print("The following files have custom modifications:")
    for modified_file in modified_files:
        print("-", modified_file)

    first_patch_conversion = True
    for i, modified_file in enumerate(modified_files, start=1):
        print("\nFile", i, "diff -", modified_file + ":")
        mpf_dir_path = os.path.join(cfbs_dir(), "masterfiles")
        mpf_version_dir_path = os.path.join(
            mpf_dir_path, masterfiles_version, "tarball", "masterfiles"
        )
        mpf_filepath = os.path.join(mpf_version_dir_path, modified_file)
        modified_file_path = os.path.join(dir_name, modified_file)

        display_diffs = _cfbs_convert_show_diff(
            state,
            mpf_dir_path,
            mpf_version_dir_path,
            mpf_filepath,
            modified_file_path,
        )

        if i == 1:
            if display_diffs:
                print(
                    "Above you can see the differences between your file and the default file."
                )
            print(
                "As much as possible, we recommend getting rid of these custom modifications."
            )
            print(
                "Usually, the same thing can be achieved by adding a variable to def.json, or through adding your own policy file (inside 'services/')."
            )

        prompt_str = "\nChoose an option:\n"
        prompt_str += "1) Drop modifications - They are not important, or can be achieved in another way.\n"
        prompt_str += "2) Keep modified file - File is kept as is, and can be handled later. Can make future upgrades more complicated.\n"
        prompt_str += "3) Keep patch file - File is converted into a patch file (diff) that hopefully will apply to future versions as well.\n"
        response = prompt_user(non_interactive, prompt_str, ["1", "2", "3"], "1")

        if response == "1":
            print("Deleting './%s'..." % modified_file)
            rm(modified_file_path)
            _cfbs_convert_git_commit(state, "Deleted './%s'" % modified_file)
        elif response == "2":
            print("Keeping file as is, nothing to do.")
        elif response == "3":
            first_patch_conversion = _cfbs_convert_convert_to_patch(
                state,
                mpf_filepath,
                modified_file,
                modified_file_path,
                first_patch_conversion,
            )


@cfbs_command("convert")
def convert_command(non_interactive=False, offline=False):
    state = _cfbs_convert_check_directory(non_interactive, offline)

    _cfbs_convert_handle_git(state)

    _cfbs_convert_validate_policyset(state)

    _cfbs_convert_analyze_policyset(state)

    if not prompt_user_yesno(
        non_interactive,
        "Do you want to continue making a new CFEngine Build project based on masterfiles %s?"
        % state.masterfiles_version,
    ):
        state.cleanup()
        raise CFBSExitError("User did not proceed, exiting.")

    r = _cfbs_convert_init_project(state)
    if r != 0:
        return r

    r = _cfbs_convert_add_modules(state)
    if r != 0:
        return r

    _cfbs_convert_delete_unmodified(state)

    print(
        "Your project is now functional, can be built, and will produce a version of masterfiles %s with your modifications."
        % state.masterfiles_version
    )
    # From here on the project is valid, so failures below should NOT run
    # cleanup - see _ConvertState.mark_functional().
    state.mark_functional()

    _cfbs_convert_delete_other_version_files(state)

    _cfbs_convert_handle_modified_files(state)

    print("\n")
    remove_empty_folders(os.getcwd())
    print("Conversion finished successfully.")

    return 0


@cfbs_command("input")
@commit_after_command("Added input for module%s", [PLURAL_S])
def input_command(args, input_from="cfbs input"):
    config = CFBSConfig.get_instance()
    validate_config_raise_exceptions(config, empty_build_list_ok=True)
    do_commit = False
    files_to_commit = []
    for module_name in args:
        module = config.get_module_from_build(module_name)
        if not module:
            print("Skipping module '%s', module not found" % module_name)
            continue
        if "input" not in module:
            print("Skipping module '%s', no input needed" % module_name)
            continue

        input_path = os.path.join(".", module_name, "input.json")
        if os.path.isfile(input_path):
            if not prompt_user_yesno(
                config.non_interactive,
                "Input already exists for this module, do you want to overwrite it?",
                default="no",
            ):
                continue

        input_data = copy.deepcopy(module["input"])
        config.input_command(module_name, input_data)
        copied_files = _place_file_input(module_name, input_data)

        write_json(input_path, input_data)
        do_commit = True
        files_to_commit.append(input_path)
        files_to_commit.extend(copied_files)
    config.save()
    return CFBSCommandGitResult(0, do_commit, None, files_to_commit)


def _place_file_input(module_name, input_data):
    """Make sure files given as "file" type input are part of the project.

    A file already inside the project is left where it is and simply
    referred to. A file from outside the project is copied into the
    module's directory, next to its input.json, and the response is
    updated to point at that copy.

    Returns the list of paths that were copied into the project, so they
    can be committed alongside input.json.
    """
    project_root = os.path.abspath(".")
    module_dir = os.path.join(".", module_name)
    copied_files = []

    def _place(path):
        if not path or not os.path.isfile(path):
            return path

        abs_path = os.path.abspath(path)
        if os.path.commonpath([abs_path, project_root]) == project_root:
            return path  # Already part of the project, refer to it as-is

        dest = os.path.join(module_dir, os.path.basename(path))
        _, modifying_overwrites = cp_dry_overwrites(abs_path, dest)
        if modifying_overwrites:
            raise CFBSUserError(
                "File: %s would overwrite file already existsing at '%s'" % (path, dest)
            )
        cp(abs_path, dest)
        copied_files.append(dest)
        return dest

    map_file_responses(input_data, _place)

    return copied_files


@cfbs_command("remove-input")
@commit_after_command("Removed input for module%s", [PLURAL_S])
def remove_input_command(args, input_from="cfbs remove-input"):
    config = CFBSConfig.get_instance()
    validate_config_raise_exceptions(config, empty_build_list_ok=True)
    do_commit = False
    files_to_remove = []
    for module_name in args:
        module = config.get_module_from_build(module_name)
        if not module:
            print("Skipping module '%s', module not found" % module_name)
            continue
        if "input" not in module:
            print("Skipping module '%s', no input exists" % module_name)
            continue

        input_path = os.path.join(".", module_name, "input.json")
        removed_input_files = _remove_file_input(input_path)

        files_to_remove.append(input_path)
        files_to_remove.extend(removed_input_files)

    for filepath in files_to_remove:
        rm(filepath)

    do_commit = True
    config.save()
    return CFBSCommandGitResult(0, do_commit, None, files_to_remove)


def _remove_file_input(input_path):
    input_data = read_json(input_path) or []
    files_to_remove = []
    for value in input_data:
        if value["type"] == "file":
            files_to_remove.append(value["response"])
        elif value["type"] == "list":
            file_keys = [
                sub["key"]
                for sub in (value.get("subtype") or [])
                if sub.get("type") == "file" and sub.get("key")
            ]
            for row in value["response"]:
                for key in file_keys:
                    if key in row:
                        files_to_remove.append(row[key])
    return [os.path.join(".", f) for f in files_to_remove]


@cfbs_command("set-input")
@commit_after_command("Set input for module %s", [FIRST_ARG])
def set_input_command(name, infile):
    config = CFBSConfig.get_instance()
    config.warn_about_unknown_keys()
    module = config.get_module_from_build(name)
    if module is None:
        log.error("Module '%s' not found" % name)
        return CFBSCommandGitResult(1)

    spec = module.get("input")
    if spec is None:
        log.error("Module '%s' does not accept input" % name)
        return CFBSCommandGitResult(1)
    log.debug("Input spec for module '%s': %s" % (name, pretty(spec)))

    try:
        data = json.load(infile, object_pairs_hook=OrderedDict)
    except json.decoder.JSONDecodeError as e:
        log.error("Error reading json from stdin: %s" % e)
        return CFBSCommandGitResult(1)
    log.debug("Input data for module '%s': %s" % (name, pretty(data)))

    if not input_data_matches_spec(spec, data):
        log.error(
            "Input data for module '%s' does not conform with input definition" % name
        )
        return CFBSCommandGitResult(1)

    copied_files = _place_file_input(name, data)

    path = os.path.join(name, "input.json")

    log.debug("Comparing with data already in file '%s'" % path)
    old_data = read_json(path)
    # A file can be copied in without input.json itself changing, when the user
    # gives a file of the same name from somewhere else:
    changes_made = old_data != data or bool(copied_files)

    if changes_made:
        write_json(path, data)
        log.debug(
            "Input data for '%s' changed, writing json to file '%s'" % (name, path)
        )
    else:
        log.debug("Input data for '%s' unchanged, nothing to write / commit" % name)

    return CFBSCommandGitResult(0, changes_made, None, [path] + copied_files)


@cfbs_command("get-input")
def get_input_command(name, outfile):
    config = CFBSConfig.get_instance()
    config.warn_about_unknown_keys()
    module = config.get_module_from_build(name)
    if module is None:
        module = config.index.get_module_object(name)
    if module is None:
        log.error("Module '%s' not found" % name)
        return 1

    if "input" not in module:
        data = []
    else:
        path = os.path.join(name, "input.json")
        data = read_json(path)
        if data is None:
            log.debug("Loaded input from module '%s' definition" % name)
            data = module["input"]
        else:
            log.debug("Loaded input from '%s'" % path)

    data = pretty(data) + "\n"
    try:
        outfile.write(data)
    except OSError as e:
        log.error("Failed to write json: %s" % e)
        return 1
    return 0


@cfbs_command("render-input")
def render_input_command(name, infile, outfile):
    config = CFBSConfig.get_instance()
    config.warn_about_unknown_keys()
    module = config.get_module_from_build(name)
    if module is None:
        module = config.index.get_module_object(name)
    if module is None:
        log.error("Module '%s' not found" % name)
        return 1

    spec = module.get("input")
    if spec is None:
        log.error("Module '%s' does not accept input" % name)
        return 1
    log.debug("Input spec for module '%s': %s" % (name, pretty(spec)))

    try:
        data = json.load(infile, object_pairs_hook=OrderedDict)
    except json.decoder.JSONDecodeError as e:
        log.error("Error reading input data for module '%s': %s" % (name, e))
        return 1
    log.debug("Input data for module '%s': %s" % (name, pretty(data)))

    if not input_data_matches_spec(spec, data):
        log.error(
            "Input data for module '%s' does not conform with input definition" % name
        )
        return 1

    augment = generate_augment(name, data)
    log.debug("Generated augment: %s" % pretty(augment))

    try:
        outfile.write(pretty(augment) + "\n")
    except OSError as e:
        log.error("Failed to write json: %s" % e)
        return 1
    return 0
