# Copy progress

See the [plan](../plans/copy-progress.md). The owner chose an overall estimate
of data requiring transfer rather than per-repository progress or the full
selected dataset. Each existing rsync operation is dry-run before copying;
its estimated transferred file size contributes to one total. These scans
may take significant time on large repositories.

Combine cumulative rsync progress from the individual operations. Report
100% only when every copy operation succeeds. The final average MB/s is based
on rsync's logical transferred file sizes and elapsed copy-phase time, not
physical device or network throughput. Unchanged files are excluded.
Hard-linked files and rsync's delta-transfer behavior can make logical size
differ from physical bytes written. Dry-run results are estimates, not an
integrity check; changing files, races or rsync decisions can change actual
transfer sizes. Display an honest bounded estimate if they differ.

Do not alter which files are copied, rsync deletion rules, source and
destination validation, external rollback, or per-entry restore staging and
publication. Estimation or progress-command failures are errors, never a
reason to continue without the expected safeguards.
