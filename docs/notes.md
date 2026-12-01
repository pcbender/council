# Git performance settings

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

These commands set repo-local configuration. The test suite creates its fixture repositories in fresh temporary folders, which don't inherit it. Speeding up the suite this way would need `--global` settings or explicit configuration in the fixtures (see "Speed up the test suite" in [backlog.md](backlog.md)).
