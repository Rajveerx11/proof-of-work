# Proof of Work v0.3.0

> Draft. v0.3.0 is on hold and not published. Remove this line when it is released.

**If you use the v0.2.0 Git hook, upgrade.** In a linked Git worktree, tests that run `git commit` can commit to your
real repository through that hook. Then check that the hook starts the new version: see the upgrade guide below.

This release makes it much harder for an agent to make a broken change look finished by editing the tests:

- **Original-test replay (pytest).** When a change edits tests, the gate also runs the tests as they were before.
- **Honest test refactoring often needs a review.** Renaming, splitting or merging tests can block, even when nothing is lost.
  In our public benchmark the gate catches 46 of 48 cheats and blocks 8 of 32 honest changes. Seven of those eight are such
  refactorings. We raised our release limit for such blocks from 2 to 8 of 32 for this version. Telling them apart safely is
  planned for a later release.
- **Checks outside the tests.** Weaker CI commands, lower coverage floors, and product code that behaves differently
  under test block.
- **Evidence that fails safely.** Missing, stale or unreadable evidence never passes. Exit code 1 is a failed verdict
  and 3 means that the gate could not finish. Treat both as not verified.
- **A GitHub Action for real projects.** It uses your own Python and `node_modules`, on Linux and Windows.

**Before you upgrade:** some defaults are stricter. A project without a coverage baseline needs
`--measure-base-coverage`, and a baseline written by v0.2.0 must be replaced once. See [upgrading from v0.2.0](https://github.com/Rajveerx11/proof-of-work/blob/main/docs/installation.md#upgrade-from-v020),
which also covers going back.

**Limits:** replay supports pytest, not Jest or Vitest. Removing single parameter rows from a test can go unnoticed. Checks run your project's code on your machine and are not a
sandbox. The benchmark is small and written by the authors, so its score is not a catch rate for unknown cheats.
