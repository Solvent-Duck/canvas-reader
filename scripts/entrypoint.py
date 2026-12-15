"""Initialize a Railway volume if started as root, then permanently drop privileges."""

import os
from pathlib import Path

if os.getuid() == 0:
    directory = Path(os.environ.get("OAUTH_STORAGE_PATH", "/data/oauth"))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for root, directories, files in os.walk(directory, followlinks=False):
        for name in [root, *(os.path.join(root, item) for item in directories + files)]:
            os.chown(name, 10001, 10001, follow_symlinks=False)
    os.setgroups([])
    os.setgid(10001)
    os.setuid(10001)

os.execvp("canvas-reader", ["canvas-reader"])
