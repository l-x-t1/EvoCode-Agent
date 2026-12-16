"""Apply exactly the UTF-8 patches exported by Workspace to a second, clean directory."""
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from app.services.harness import _emit_diff_event
from app.tools.base import ToolContext
from app.tools.workspace_tools import _delete_file, _write_file


@pytest.mark.skipif(not shutil.which("git"), reason="git apply executable required")
@pytest.mark.parametrize(("original", "updates"), [
    (None, ["hello"]),
    ("first line\nlast line", ["first line\nlast line\n"]),
    ("first\r\nsecond\r\n", ["first\r\nnew\r\n"]),
    ("abc\n", ["你好\n世界\n", "hello\nworld"]),
    ("remove", [None]),
    (None, [""]),
    ("", [None]),
])
async def test_workspace_patch_roundtrip(tmp_path, original, updates):
    path = "sample file.py"
    workspace, clean = tmp_path/"source", tmp_path/"clean"
    for root in (workspace, clean):
        root.mkdir()
        if original is not None:
            (root/path).write_bytes(original.encode("utf-8"))
    ctx = ToolContext("run", "task", workspace, 5, 2048)
    patches = []

    async def capture(run, event, payload):
        assert event == "code.diff.created"
        change = payload["diff"]["files"][0]
        assert not change["truncated"]
        patches.append(change["patch"] + "\n")

    for index, new in enumerate(updates):
        result = (await _delete_file(ctx, {"path": path}) if new is None else
                  await _write_file(ctx, {"path": path, "content": new}))
        assert result.ok
        await _emit_diff_event(capture, "run", SimpleNamespace(id=str(index), created_at=None), result)

    # Prevent Git from discovering the outer repository in the acceptance data directory.
    for options in (["--check"], []):
        subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", *options, "-"],
                       cwd=clean, env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(tmp_path)),
                       input="".join(patches).encode(), check=True)
    if updates[-1] is None:
        assert not (clean/path).exists()
    else:
        assert (clean/path).read_bytes() == (workspace/path).read_bytes()
