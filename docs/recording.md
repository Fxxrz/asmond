# Optional local recording

This optional feature provides a manually started, headless monitoring mode. It reuses Asmond's macOS readers and leaves the curses interface and keyboard controls unchanged. No daemon, automatic restart/resume, database, network service, external notification service, process termination or additional runtime dependency is introduced. You can run the regular TUI separately; that creates a second set of readers, not a shared background service.

```sh
python3 asmond.py record
python3 asmond.py record --interval 2 --duration 3600 --max-size-mib 256
python3 asmond.py record --groups cpu,memory,processes,io --output-dir "$HOME/Desktop/Asmond-recordings"
```

Installed commands use `asmond record ...` and `asmond export ...`; source checkouts use `python3 asmond.py` as above. Recording and export are available starting with **0.9.0**. Use options after `record`; its default interval is 10 seconds, independently of saved TUI settings. Valid intervals are 1–3600 seconds. Stop with Ctrl+C; SIGTERM also requests a clean stop. A closed terminal may stop the foreground process; use an existing terminal/session arrangement if you want to disconnect. No launchd service or login hook is created.

## Selection and privileges

`--groups` accepts distinct comma-separated names: `cpu,power,temperatures,memory,processes,io,battery`. All are selected by default. Disabled groups are not polled. Use the memory/process/CPU/I/O example above when power telemetry is unnecessary: it does not request sudo. `temperatures` without `power` uses only the existing unprivileged SMC/HID path; Intel temperature sources available only through powermetrics may be missing.

Selecting `power` starts the existing continuous powermetrics reader and asks for its sudo authorization once; the recorder/UI remain unprivileged. If ordinary termination is denied, cached noninteractive sudo may signal only its exact, unreaped sampler child so long recording intervals do not delay shutdown. The existing sudo keepalive runs during recording. Failures, credential expiry, stream exits and stale streams produce explicit missing data/source transitions, with bounded retries, not fake zero power. Permission is not silently escalated again. macOS must allow a fresh authorization before the next manual session after a reboot.

`cpu` records the measured Mach host-average utilization, plus existing per-core/GPU readings when the power stream supplies them. No utilization is inferred from power. Temperatures use only existing verified groups and named fallback provenance; unassigned raw comparison keys are not promoted or included as physical temperatures. Temperature-reader provenance remains group-level, not invented per-value metadata.

## Files and storage limits

Power-only recording does not start the supplementary SMC/HID temperature/fan
readers. CPU/thermal fields already present in the same powermetrics payload do
not require an extra probe. Cached supplementary readings expire if a refresh
stalls, rather than being relabelled as current by a new power sample.

The supplementary cache's maximum age follows the consumer interval:
`max(5 seconds, 3 × requested interval)`. This allows the normal asynchronous
refresh at longer intervals while still expiring a blocked reader. The ordinary
supplementary refresh cadence is unchanged; age starts when acquisition begins.

The default parent is `~/Library/Logs/Asmond`. Every invocation creates a new private `asmond-record-...` session directory. Session directories are created with mode 0700 and JSONL/CSV files with mode 0600. On macOS, Asmond also checks the new output items for ACL grants before writing data. If an inherited grant is present or permissions cannot be verified, choose a private destination. The existing parent permissions are left intact. The output parent must be owned by the current user, not group/world-writable, and not a symlink. Existing recordings are never appended to, overwritten, automatically removed or resumed.

One JSONL file per **UTC day** contains schema-versioned `session_start`, `sample`, state-transition `event` and `session_end` records. Additional numbered files prevent overwriting if the clock moves back to an earlier day. Each complete row is flushed; forced termination/power loss can still leave an unfinished last row or no end marker. There is no claim of crash-proof storage or automatic repair. Use `follow` to read a growing session; stop it before copying or CSV export.

The default total JSONL limit is **256 MiB**, including metadata/events, not a retention timer. A small portion is reserved for the final stop record. `--max-size-mib` sets the limit; reaching it stops recording without deleting older files. Available duration depends on selected groups, interval, core count and process names. The first day of output provides a useful estimate for your server. Disk/permission errors stop writing with an error; an end marker cannot be guaranteed after a disk failure. Keep recordings out of Git and review them before sharing: process names, PIDs and operating patterns are sensitive even without arguments or user names.

## Process and memory measurements

- Two independent lists contain up to ten processes each: `top_cpu` and `top_memory`. The same process can appear in both. Memory ranks use resident bytes (RSS), not Activity Monitor's memory footprint. The TUI's MEM/RAM% columns use the separate kernel footprint; recordings keep their RSS definition and do not reinterpret older sessions. Shared resident pages can be counted in more than one process and must not be summed into total host RAM.
- Process records contain PID, reported start time, executable basename, RSS, RAM percentage, accumulated CPU seconds and CPU percentage over the actual measured interval. No user name, full path, environment, arguments or full command line is written. Recording uses `ps comm=` and does not fall back to `command=`.
- Interval CPU% comes from accumulated CPU-time differences, not `ps`'s decaying average. 100% means one logical CPU; multithreaded processes may exceed 100%. Source precision is limited by `ps`'s CPU-time resolution. The first reading, newly observed/reused identities, decreasing counters and long gaps have no interval CPU value. The first CPU ranking is empty rather than fabricated; memory ranks are immediately available. Exited processes between polls cannot be reconstructed, and short-lived activity can be missed.
- New RAM `used_bytes` values use the dashboard's installed RAM minus `vm_stat` free and file-backed pages, with the formula in `used_source`. This includes compressed and other non-file-backed memory. Older recordings can contain the former active+wired definition; inspect `used_source`. Stored values are exported unchanged, not recalculated. Raw active, wired and compressor fields remain separate. Pressure percent is `100 - memory_pressure`'s reported system-free percent, not Apple's native normal/warning/critical state or memory bandwidth. The TUI additionally displays the independently read native state; this does not reinterpret the recorder's existing percentage fields. Missing source fields are null, without a different used-memory fallback.
- The dashboard's Reclaim view combines free pages excluding speculative pages with file-backed and purgeable pages. Speculative pages are already included in file-backed pages and are counted once. This is potential reclaimability, not an immediate allocation guarantee; it is not an additional recorded `reclaimable_bytes` field. Historical recordings are not rewritten.
- Compressor occupancy and the uncompressed content held in the compressor are distinct fields. Swap occupancy is independent of current swap activity.
- `Swapins`, `Swapouts`, `Compressions` and `Decompressions` are accumulated **page counters**. The recorder stores totals, deltas, actual interval duration, pages/s and MiB-equivalent/s using the reported page size, never a fixed 4 KiB assumption. Swap activity reflects the OS's compressed-swap page accounting, including maintenance, not exact physical SSD traffic or a process-specific swap quantity. Compression/decompression rates represent uncompressed-page equivalents, not compressed output bytes. Pageins/Pageouts are not substituted for Swapins/Swapouts.
- First observations, missing reads, resets, page-size changes and gaps greater than `max(5 s, 2.5 × requested interval)` reset the applicable rate baseline. A genuine zero delta remains zero. Disk and network rates each need a comparable set of counter sources. Adding or removing a disk or interface starts a new baseline for that group. A counter reset invalidates the affected direction. A failed disk or network read resets only its own baseline. The other source keeps its rates; the recorded I/O status marks partial availability. Failed acquisition never becomes a fabricated zero or an invisible reuse of an old baseline.

Requested intervals do not make the readers simultaneous. Samples contain monotonic acquisition bounds, actual collection duration and power-stream receive age. Source latency or suspend/resume can reduce frequency; there is no burst of synthetic catch-up samples. Prefer a short trial to measure collector overhead before choosing a 1-second interval for days of monitoring. Mock mode is explicitly marked generated and must not mix real side metrics into its samples.

Long sampling pauses or divergence between wall-clock and monotonic elapsed time are recorded as an observed clock discontinuity, not guessed to be sleep or a hardware fault. Rate baselines and received power are invalidated before the next measurement; fresh stream data is requested through the existing reader. Late samples from the invalidated stream cannot become fresh again. An observed gap also interrupts a pending retry delay so the reader can restart promptly. The SSD-temperature cache is also cleared; an in-flight read from before the gap cannot repopulate it, and a blocked native call does not spawn extra workers. This also handles systems whose monotonic clock does not advance during suspension. Recorded process start times have the resolution reported by `ps`, not an invented higher-precision identity.

## Events

Events record **observed** state transitions, not exact hardware occurrence times: data-source availability, explicitly reported throttling and crossings of Asmond's existing temperature, swap-occupancy and battery-drain thresholds. Initial states are logged once; an unchanged warning is not repeated on every sample. Missing measurements become an unavailable state, not a false recovery. Existing thresholds are read from settings without saving or changing them. Swap occupancy alone is not evidence of ongoing swap activity, and co-occurring process growth is not a proven cause of system-wide swap I/O.

Battery-drain events use the dashboard's strictly-above rule: exactly the configured drain is clear; a 0 W threshold activates on any discharge. Temperature and enabled swap thresholds include equality; a 0-byte swap threshold disables that event. Missing measurements remain unavailable for enabled thresholds.

The session header records the effective numeric thresholds and non-identifying OS/Python/architecture metadata. Clock discontinuities also create observation events. Only the recorder's own sampler subprocess is stopped during shutdown/retry; observed processes are never signalled.

An unconfirmed sampler stop is a cleanup failure, even after the requested
duration or size limit. Recording exits 1 and writes `cleanup_error` when a
terminal row can still be written. The owned sampler remains available for a
cleanup retry; recording does not silently replace it or claim a clean stop.

## Live JSONL reader

```sh
asmond follow "/path/to/asmond-record-session"
asmond follow "/path/to/asmond-record-session" --once
asmond follow "/path/to/asmond-record-session" --poll-interval 1 --stale-after 30
```

The input is one existing session directory, including all its numbered daily
files. The reader streams the existing files once, retaining the latest full
sample, then follows appended rows and new files. It does not replay historical
samples to stdout at startup. File sequence numbers determine acquisition order,
including after a UTC clock rollback. It never switches to a different session
or restarts the recorder. An empty directory produces a waiting state.

Each output line is a complete JSON object with the following contract:

| Field | Meaning |
| --- | --- |
| `schema` | Live-reader envelope version, currently `1` |
| `type` | `recording_snapshot` |
| `recording_schema` | Supported source recording schema, currently `1` |
| `timestamp` | UTC time when this envelope was emitted |
| `mock` | Recorded generated-data flag; `null` if absent from an older header |
| `state` | `waiting`, `fresh`, `stale`, `ended`, `stopped` or `error` |
| `available` | True only for a fresh recorded observation |
| `reason` | End/error/staleness reason when applicable, otherwise `null` |
| `interval_s` | Recorded acquisition interval, or `null` without a header |
| `stale_after_s` | Effective freshness limit |
| `sample_age_s` | Age of the last sample, or `null` if unknown/clock-ahead |
| `sample` | Original full sample object, or `null` before any sample/on error |

**A fresh record does not make every contained metric available.** Consumers
must check `available`, the original `sample.sources` and individual nullable
values. Last-known samples remain included in stale/ended/stopped output for
inspection, with `available: false`. They must not be used as current values.
No missing value is converted to zero. Categories, units, process-RSS semantics
and existing record fields are preserved; no numerical or change-only delta
format is introduced. Every new sample remains a full observation, even if its
values equal the preceding observation. Idle file polls do not repeat it.

By default, the freshness limit is `max(5 seconds, 2.5 × recorded interval)`;
without a session header it is 30 seconds. `--stale-after` overrides it with a
positive finite number of seconds. Initial age uses the recorded UTC timestamp;
subsequent waiting advances age with the reader's monotonic clock. A timestamp
in the future is marked stale/clock-ahead until another valid sample arrives.
Clocks should be synchronized when reading files from another machine.
The output reports record age, not sensor acquisition accuracy; source-specific
ages/status remain authoritative. Wall-clock gaps/rate resets already recorded
by Asmond remain in the original sample.

Output is flushed after startup catch-up, each newly received sample, a relevant
reader-state transition and recording end. A recorded end marker produces an
`ended` snapshot and exit code 0. `--once` prints the latest snapshot/status and
exits 0, including for stale or waiting sessions; this code indicates a successful
read, not fresh measurements. Without an end marker, the follower waits for more
data and eventually reports stale. It cannot infer whether a recorder crashed,
paused or lost power. Ctrl+C stops only the reader (130); SIGTERM stops it cleanly
(0). A closed output pipe is handled without a traceback.

Only newline-terminated rows are parsed. A partial last row is retained until
completed. Malformed complete rows, unsupported schemas, oversized rows,
ambiguous file sequences, replaced/truncated active files, or a partial row
before rotation fail clearly: stdout receives an unavailable `error` envelope,
a diagnostic goes to stderr, and exit code is 1. Input is never repaired or
modified. Files are expected to remain append-only; in-place historical edits
are not continuously integrity-audited. JSONL limits crash damage but does not
make storage crash-proof. An abruptly abandoned partial last row can remain
pending until the reader is stopped.

Memory use does not grow with sample history. Parsing uses bounded chunks and
the existing 2 MiB row limit, plus an index capped at 10,000 session files. File
polling defaults to 0.5 seconds (`--poll-interval` accepts 0.1–60); this affects
reader latency, not acquisition frequency. No live reader or extra file polling
starts in the normal TUI/record/summary/export paths.

The output is sensitive local data: selected process groups can include names
and PIDs. Keep access restricted and review fields before forwarding externally.
`follow` starts no acquisition worker, sensor polling, sudo session, network
service or bridge, and writes no output file or settings. Common startup can identify the host platform; native sensor clients are now
initialized on first actual use. The follow loop only reads recording files. HA and web-server adapters belong to separate
projects. They may consume this JSONL stream, but transport, HA entity setup and
remote configuration are outside this command.

## Direct JSONL stream

With Asmond 1.4.0 installed:

```sh
asmond stream --groups cpu,memory --interval 2
asmond stream --mock --duration 10
asmond stream --capabilities
```

From a source checkout, use `python3 asmond.py stream` with the same options.

The direct command performs group-selected acquisition, without a session
folder, recording files, directory polling, UI or network service. It reuses
`Capture`/`StreamFeed`, units, provenance, clock-gap handling and per-source
statuses from recording; it does not duplicate native readers. Existing
`record`, `follow`, summary and CSV export remain supported. Default groups
are `cpu,memory`, default interval is 2 seconds, range 1–3600. Every group in
`record --groups` can be explicitly selected; processes are never implicit.
Without power, CPU uses Mach host deltas; GPU/core clocks requiring
powermetrics remain null/not_requested, not inferred from host CPU load.

The fixed format is `--format recording_snapshot-v1` (also the default).
The envelope is exactly the live-reader contract above: schema1,
recording_schema1, original full sample, emitted timestamp, age, interval,
stale threshold, availability/state/reason and explicit boolean mock. Zero
remains a real value, while missing/subsource failures remain nullable and
unavailable. The first CPU delta can be null pending a baseline. Each new
observation is emitted even when its values are unchanged. Stream diagnostics
are sanitized and written to stderr, not mixed into stdout. Native collection
requires a normal macOS user; mock can run without native acquisition.

`--capabilities` emits one JSON object (`schema:1`,
`type:asmond_stream_capabilities`) and exits0, without capture, worker/helper
startup, sudo validation or native sensor-client initialization. It lists
formats, groups/defaults, interval bounds, mock/native-platform support,
maximum output line size, privilege policy and the lack of a SIGKILL cleanup
guarantee. Common import-time platform identification may still run. Clients
must inspect this response and contract support, not guess from a version
number or cycle diagnostic report commands as collectors.

`--duration` is optional positive finite seconds. Without it, stream runs until
stopped; a recorder's file-size limit does not apply. Duration uses monotonic
time and includes waiting on stdout. Cleanup may take longer than the duration:
native readers have their own bounded calls and capture joins have a 10-second
budget, in addition to sampler/keepalive cleanup. A cleanup timeout/failure is
reported as error/exit1, never as a successful complete cleanup.

Normal finite completion emits `ended/completed` and exits0. SIGINT normally
emits `stopped/signal` and exits130; SIGTERM exits0. A closed consumer pipe stops
capture/helpers and exits0 without traceback or a final write to that pipe.
Missing power authorization, root/native unsupported configuration emits an
unavailable error with null sample and exits2. Runtime or cleanup failure
exits1 with an error envelope when output is usable. Argparse usage errors
exit2 on stderr. No final frame is guaranteed if stdout is blocked or broken.

The producer keeps one in-flight encoded frame and one latest full capture,
not an unbounded queue. Output is capped at 2 MiB + 8192 bytes per JSONL line
(including the newline). The writer uses nonblocking, cancellable pipe writes;
new observations can coalesce before their frame starts. It never replaces a
partially written row with another JSON object. If a duration/signal interrupts
a blocked partial write, an incomplete final row can remain; consumers must
invalidate on EOF/truncation rather than treat it as a valid terminal frame.
This is the same crash-damage limitation of JSONL, not a crash-proof guarantee.
Terminal output is best-effort with a 0.2-second budget and is omitted after a
partial write. File redirects are caller-owned, and their storage faults are
not equivalent to an interruptible pipe-consumer stall.
The same frame writer protects `follow`: a cancelled partial row is never
followed by a terminal object. Follow permits an output line up to three times
the 2 MiB input limit plus 8192 bytes to accommodate JSON ASCII escaping and the
envelope. A caller-supplied TextIO without a file descriptor uses a compatible
write/flush fallback; arbitrary blocking calls in that object cannot be made
interruptible by Asmond.

Samples keep original UTC and monotonic observation times. Age is computed
before emission and advances in transit/while output waits; serialization does
not refresh a cached observation. Consumers must independently expire the last
value if no frames arrive. The shared capture resets CPU/I/O/swap baselines and
power-cache generation on observed clock discontinuities or long sampling gaps.
The output state also detects clock/sleep discontinuities and emits
stale/clock_gap with unknown age for every capture begun before the observed
boundary, including an unseen revision that arrives late. Recovery requires a
capture begun at or after that boundary. Direct-stream age uses the original
same-process monotonic capture time, so publication never rejuvenates a sample.
A native acquisition failure may yield a fresh observation
containing unavailable metrics. Overall envelope freshness never overrides source status.

Power is opt-in. The stream never calls interactive `sudo -v`; it checks the
existing credential with `sudo -n -v`. Failure is explicit
`error/power_authorization_required`, exit2, without exposing raw sudo output.
The dashboard-only revoke-sudo-on-exit option does not apply to stream. A
terminal's sudo cache is not guaranteed to apply to a background service;
policy controls its scope. An authorized selected sampler uses Asmond's existing
owned powermetrics and keepalive lifecycle. The UI/stream process stays
unprivileged; pipej must not run sudo, feed passwords or assume ownership of
privileged/reparented helpers. A strict direct feed does not start replacements
over a known unreaped sampler. SIGKILL, interpreter crash, power loss and arbitrary
native-library stalls cannot guarantee Python cleanup. Automatic native Power
acceptance and privileged parent-loss behavior require separate live checks;
do not infer them from CPU/RAM or mock tests.

Shared generated fixtures are in `tests/fixtures/stream-v1/`: healthy, partial,
stale, terminal and error frames. They contain generated data with original
observation times and should be tested at a controlled receiver time; they are
not current real device measurements. A paused-source fixture is stale even
when its reader/client remains connected. These are protocol examples, not HA
configuration or permission to expose process data.

## Session summary

Read an existing recording after it stops:

```sh
asmond summary "/path/to/asmond-record-session"
```

From a source checkout, use `python3 asmond.py summary` instead.

The summary reads the JSONL files once and prints to the terminal. It shows UTC
timestamps, monotonic elapsed time, the recorded stop reason, sample count,
sampling gaps and the longest sample spacing. Gaps count the recorder's marked
clock changes and monotonic sample intervals longer than the recorder's gap
threshold. A session without an end marker shows its last recorded timestamp
and an unknown stop reason.

The summary shows available peaks for host CPU, memory pressure, occupied swap
and swap activity. At positive swap-in and swap-out peaks it includes the first
available CPU and RSS leaders from the same sample. Those rankings are
observations alongside system-wide swap counters. The report may contain
process names and PIDs, so review its contents before sharing.

## CSV export

The exporter validates timestamps, finite numbers and nested measurement/process
types. It compares streamed input hashes across both passes and reports an error
if the recording changes during export. Stop the recorder before retrying.

After stopping the recorder:

```sh
python3 asmond.py export "/path/to/asmond-record-session" --output-dir "$HOME/Desktop/Asmond-CSV"
```

The output directory must be new. It receives `metrics.csv` (one row per sample, including source/status/age fields), `processes.csv` (one row per ranked process) and `events.csv`. Missing data becomes empty CSV cells. Formula-like text is escaped for spreadsheet use; numeric negative measurements remain numbers. Input remains unchanged. Oversized, malformed, incomplete or unsupported-schema rows are rejected. If a failed or interrupted export created its output directory, the error names the path where incomplete CSV files may remain. Inspect those files separately and choose a new `--output-dir` to retry. The exporter streams records in two passes instead of loading days of samples into RAM.

Summary and both CSV passes use the same bounded numeric rotation index as
follow (at most 10,000 files). Duplicate/nonpositive sequence numbers, repeated
session headers, rows after the end and a supplied mismatching end sample count
are rejected. An absent end remains valid for an interrupted session. CSV keeps
support for older headerless input without inventing metadata; summary requires
a header. File identity/content checks and the two-pass fingerprint still apply.
