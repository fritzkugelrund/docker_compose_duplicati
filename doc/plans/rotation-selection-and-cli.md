# Rotation selection and CLI

## Goal and feasibility

Add disk listing, consistent command help, and explicit source selectors to
the experimental manual rotation runner. Python regular expressions can
select top-level snapshot directories; separate rsync invocations can mirror
each selected directory while preserving other external top-level entries.
The [design](../design/rotation-selection-and-cli.md) records the safeguards.

## Work and validation

1. Reuse the inspection helper's block-device listing and make the complete
   help available when the runner is called without arguments.
2. Replace the root selector `/` with `*`; add `regex:` followed by a Python
   full-match expression. Keep ordinary single-directory names literal.
3. Require explicit root-mirror confirmation for both selectors, validate
   selected snapshot directories and preserve other destination entries.
   Keep transaction rollback and source consistency checks.
4. Report source path failures accurately, document the API client's separate
   interactive login, and test CLI, selection, deletion boundaries and
   rollback. Do not change host configuration or run a real rotation.
