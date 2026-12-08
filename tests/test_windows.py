"""Windows support (and the helpers it shares with other OSes), tested on any OS.

Where a test needs Windows, it fakes sys.platform, or Windows' path rules: os.path is
ntpath on Windows and posixpath elsewhere, so ntpath, imported directly, has them on any OS.
"""

import ntpath
import os

from cfbs.build import _localize_file_inputs


def _write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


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
