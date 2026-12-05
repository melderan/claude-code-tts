#!/bin/bash
export PATH="$HOME/.local/bin:$PATH"  # where uv tool install puts claude-tts; a hook may start with a PATH without it
# UserPromptSubmit: stdout would join the prompt and exit 2 would block it, so neither leaves.
claude-tts supersede --from-hook >/dev/null 2>&1
exit 0
