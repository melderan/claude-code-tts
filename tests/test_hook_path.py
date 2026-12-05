"""Every hook that runs claude-tts finds it in ~/.local/bin, with no copy of the hook to add that (9.100.4).

12-05: a sandbox kit carried its own copy of each hook to put $HOME/.local/bin on PATH, where
`uv tool install` puts claude-tts; a hook can start with a PATH without it. With the line in the
wheel's hooks, a kit installs them from the pinned wheel and carries none.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "hooks"


@pytest.mark.parametrize(
    "hook, args",
    [
        ("speak-response.sh", "speak --from-hook --hook-type stop"),
        ("speak-intermediate.sh", "speak --from-hook --hook-type post_tool_use"),
        ("prompt-submitted.sh", "supersede --from-hook"),
        ("voice-context.sh", "handy tone-context"),
    ],
)
def test_a_hook_started_without_local_bin_on_path_finds_claude_tts_there(tmp_path, hook, args):
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    called = tmp_path / "called"
    stand_in = local_bin / "claude-tts"  # a stand-in in a temporary HOME; the real CLI is never reached
    stand_in.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" > "{called}"\n')
    stand_in.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_TTS_", "HOUSE_"))}
    env.pop("BASH_ENV", None)  # a sandbox's persistent env file would put the real ~/.local/bin back
    env.update({"HOME": str(home), "PATH": "/usr/bin:/bin"})
    r = subprocess.run(["bash", str(HOOKS / hook)], input="{}", capture_output=True, text=True, env=env, timeout=10)
    assert r.returncode == 0, r.stderr
    assert called.read_text().strip() == args, "the hook ran the claude-tts in $HOME/.local/bin"
