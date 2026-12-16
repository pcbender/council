# Council verification

Do not run the regression suite for documentation-only changes. This overrides
the blanket full-suite instruction in older Council skills for this repository.

Check the complete final diff. For prose-only edits, run `git diff --cached --check`
on staged changes (or `git diff --check` on unstaged changes), verify affected
links and anchors, and check examples against current behavior. Report the
suite as skipped for documentation only. Keep required reviews and gates.

Reassess after every revision. Changes to code, tests, configuration, workflows
or executable inputs retain normal testing requirements, even in Markdown.
