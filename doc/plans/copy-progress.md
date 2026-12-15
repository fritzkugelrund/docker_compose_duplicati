# Copy progress

## Goal and feasibility

Show one estimated, byte-based copy percentage and a final average MB/s for
manual rotation and inspection restore. Rsync can dry-run each existing copy
to estimate transferred file sizes and report cumulative transfer progress.
The [design](../design/copy-progress.md) specifies the limitations.

## Work and validation

1. Estimate all copy operations without modifying the destination; stream
   progress from the real rsync operations into one console indicator.
2. Keep rotation rollback, selection and restore staging and verification
   boundaries intact; surface estimation and transfer failures.
3. Document estimated logical-byte progress and test actual rsync behavior,
   unchanged files, multiple copies, errors and existing safety behavior.
   Do not run a real rotation or change host mounts.
