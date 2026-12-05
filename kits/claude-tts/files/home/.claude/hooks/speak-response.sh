#!/bin/bash
export PATH="$HOME/.local/bin:$PATH"  # where uv tool install puts claude-tts; a hook may start with a PATH without it
exec claude-tts speak --from-hook --hook-type stop
