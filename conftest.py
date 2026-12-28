"""Settings for every test in tests/ and integration/."""
import os

# Git starts maintenance in the background after a commit. Its lock file would appear and
# disappear while a test compares or walks the repository it just made.
_index = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
os.environ.update({"GIT_CONFIG_COUNT": str(_index + 1), f"GIT_CONFIG_KEY_{_index}": "maintenance.auto",
                   f"GIT_CONFIG_VALUE_{_index}": "false"})
