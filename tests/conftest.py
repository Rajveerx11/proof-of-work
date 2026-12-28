"""Settings for every test."""
import os

# Git starts maintenance in the background after a commit. Its lock file would appear and
# disappear while a test compares or walks the repository it just made.
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false")
