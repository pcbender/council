# Git performance settings

> **Archived (2026-12-18):** Local Windows Git performance notes. See [docs/README.md](../README.md) for current active documentation.

Settings that speed up Git in this checkout, especially on Windows, where Council and its tests start many Git subprocesses.

| Setting | Effect |
| --- | --- |
| `git config core.fsmonitor true` | Uses the OS file system monitor instead of scanning the whole working tree. |
| `git config feature.manyFiles true` | Enables index version 4 (compressed paths) and the untracked-file cache. |
| `git config core.fscache true` | Caches file system data in bulk on Windows, which speeds up subprocesses noticeably. |
| `git maintenance start` | Schedules background maintenance: commit-graph, prefetch, and loose-object packing. |

```powershell
git config core.fsmonitor true
git config feature.manyFiles true
git config core.fscache true
git maintenance start
```

These commands set repo-local configuration. The test suite creates its fixture repositories in fresh temporary folders, which don't inherit it (see "Speed up the test suite" in [backlog.md](../backlog.md)).

## Global versions

The three `git config` settings also work with `--global`, for every repository on the machine, including the suite's temporary fixture repositories:

```powershell
git config --global core.fsmonitor true
git config --global feature.manyFiles true
git config --global core.fscache true
```

`git maintenance` has no global switch: `git maintenance start` registers the current repository with the user-wide schedule. Run it once in each repository you want maintained, or use `git maintenance register` to add a repository without changing the schedule.

`core.fsmonitor` starts a background daemon for each repository it is used in. Set globally, the suite starts one for every temporary repository it creates. On Windows a running daemon can keep its folder open and stop that folder from being deleted, which is the failure in the "Make cleanup tolerate a half-removed worktree" backlog item. So set `core.fsmonitor` globally only after checking that a full test run leaves no temp folders or daemons behind (`git fsmonitor--daemon status`). The other two settings have no such side effect.
