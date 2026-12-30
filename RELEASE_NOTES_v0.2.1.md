**Upgrade from v0.2.0.** This release fixes two problems and changes nothing else.

**1. The Git hook could commit to your real repository.** In a linked Git worktree, the hook passed Git's own variables on
to your tests. Tests that run `git commit` in a repository of their own then committed to your real repository, and each
commit started the hook again. If you used the hook there, look for commits in `git log` that your tests made
before you push.

**2. A Git setting could hide cheats.** With `diff.mnemonicPrefix = true` in your Git configuration, the checks that read
changed lines found nothing, for example a new `sys.exit(0)` in a test. Deleted test files were still found, and your tests
still ran. `diff.noprefix = true` did the same for files in folders called `a` or `b`. `git config --get-regexp '^diff\.'` shows your settings. If you had one of these on, check your recent changes again.

**Upgrade** the `proof-of-work` that Git finds on `PATH`, with `pip install --upgrade proof-of-work-agent` or
`uv tool upgrade proof-of-work-agent`. The hook file itself stays the same.

The detection rules are those of v0.2.0. The stricter detection on `main` is not in this release: v0.3.0 is
[on hold](https://github.com/Rajveerx11/proof-of-work/blob/main/docs/production-hardening-status.md#why-v030-is-on-hold).
