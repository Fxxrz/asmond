# Optional local recording

This optional feature provides a manually started, headless monitoring mode. It reuses Asmond's macOS readers and leaves the curses interface and keyboard controls unchanged. No daemon, automatic restart/resume, database, network service, external notification service, process termination or additional runtime dependency is introduced. You can run the regular TUI separately; that creates a second set of readers, not a shared background service.

```sh
python3 asmond.py record
python3 asmond.py record --interval 2 --duration 3600 --max-size-mib 256
python3 asmond.py record --groups cpu,memory,processes,io --output-dir "$HOME/Desktop/Asmond-recordings"
```

Installed commands use `asmond record ...` and `asmond export ...`; source checkouts use `python3 asmond.py` as above. Recording and export are available starting with **0.9.0**. Use options after `record`; its default interval is 10 seconds, independently of saved TUI settings. Valid intervals are 1–3600 seconds. Stop with Ctrl+C; SIGTERM also requests a clean stop. A closed terminal may stop the foreground process; use an existing terminal/session arrangement if you want to disconnect. No launchd service or login hook is created.

## Selection and privileges

`--groups` accepts distinct comma-separated names. The existing default is `cpu,power,temperatures,memory,processes,io,battery`. Asmond 1.5.0 adds four opt-in groups for both recording and streaming. Select `memory_bandwidth` for supported Apple Silicon bandwidth counters, `ssd` for internal NVMe SMART, `ports` for mapped ports or `process_count` for an aggregate count without process identities. Disabled groups are not polled. Use the memory/process/CPU/I/O example above when power telemetry is unnecessary: it does not request sudo. `temperatures` without `power` uses only the existing unprivileged SMC/HID path; Intel temperature sources available only through powermetrics may be missing.

Selecting `power` starts the existing continuous powermetrics reader and asks for its sudo authorization once; the recorder/UI remain unprivileged. If ordinary termination is denied, cached noninteractive sudo may signal only its exact, unreaped sampler child so long recording intervals do not delay shutdown. The existing sudo keepalive runs during recording. Failures, credential expiry, stream exits and stale streams produce explicit missing data/source transitions, with bounded retries, not fake zero power. Permission is not silently escalated again. macOS must allow a fresh authorization before the next manual session after a reboot.

`cpu` records the measured Mach host-average utilization, plus existing per-core/GPU readings when the power stream supplies them. No utilization is inferred from power. Temperatures use only existing verified groups and named fallback provenance; unassigned raw comparison keys are not promoted or included as physical temperatures. The original group provenance remains, and the extended headless capture reports per-field acquisition provenance where a timed source is established.

## Files and storage limits

Power-only recording does not start the supplementary SMC/HID temperature/fan
readers. CPU/thermal fields already present in the same powermetrics payload do
not require an extra probe. Selected headless temperatures are read independently
at capture time using the existing SMC/HID readers and timed source metadata.
Their maximum age is `max(5 seconds, 3 × requested interval)`; a new power frame
cannot renew a native temperature observation. The optional internal SMART cache
has its own 30-second age limit.

The default parent is `~/Library/Logs/Asmond`. Every invocation creates a new private `asmond-record-...` session directory. Session directories are created with mode 0700 and JSONL/CSV files with mode 0600. On macOS, Asmond also checks the new output items for ACL grants before writing data. If an inherited grant is present or permissions cannot be verified, choose a private destination. The existing parent permissions are left intact. The output parent must be owned by the current user, not group/world-writable, and not a symlink. Existing recordings are never appended to, overwritten, automatically removed or resumed.

One JSONL file per **UTC day** contains schema-versioned `session_start`, `sample`, state-transition `event` and `session_end` records. Additional numbered files prevent overwriting if the clock moves back to an earlier day. Each complete row is flushed; forced termination/power loss can still leave an unfinished last row or no end marker. There is no claim of crash-proof storage or automatic repair. Use `follow` to read a growing session; stop it before copying or CSV export.

The default total JSONL limit is **256 MiB**, including metadata/events, not a retention timer. A small portion is reserved for the final stop record. `--max-size-mib` sets the limit; reaching it stops recording without deleting older files. Available duration depends on selected groups, interval, core count and process names. The first day of output provides a useful estimate for your server. Disk/permission errors stop writing with an error; an end marker cannot be guaranteed after a disk failure. Keep recordings out of Git and review them before sharing: process names, PIDs and operating patterns are sensitive even without arguments or user names.

## Process and memory measurements

- Two independent lists contain up to ten processes each: `top_cpu` and `top_memory`. The same process can appear in both. Memory ranks use resident bytes (RSS), not Activity Monitor's memory footprint. The TUI's MEM/RAM% columns use the separate kernel footprint; recordings keep their RSS definition and do not reinterpret older sessions. Shared resident pages can be counted in more than one process and must not be summed into total host RAM.
- Process records contain PID, reported start time, executable basename, RSS, RAM percentage, accumulated CPU seconds and CPU percentage over the actual measured interval. No user name, full path, environment, arguments or full command line is written. Recording uses `ps comm=` and does not fall back to `command=`.
- Interval CPU% comes from accumulated CPU-time differences, not `ps`'s decaying average. 100% means one logical CPU; multithreaded processes may exceed 100%. Source precision is limited by `ps`'s CPU-time resolution. The first reading, newly observed/reused identities, decreasing counters and long gaps have no interval CPU value. The first CPU ranking is empty rather than fabricated; memory ranks are immediately available. Exited processes between polls cannot be reconstructed, and short-lived activity can be missed.
- New RAM `used_bytes` values use the dashboard's installed RAM minus `vm_stat` free and file-backed pages, with the formula in `used_source`. This includes compressed and other non-file-backed memory. Older recordings can contain the former active+wired definition; inspect `used_source`. Stored values are exported unchanged, not recalculated. Raw active, wired and compressor fields remain separate. Pressure percent is `100 - memory_pressure`'s reported system-free percent, not Apple's native normal/warning/critical state or memory bandwidth. The independently read native pressure level/state is also exposed by the extended producer; it does not reinterpret the existing percentage fields. Missing source fields are null, without a different used-memory fallback.
- The dashboard's Reclaim view combines free pages excluding speculative pages with file-backed and purgeable pages. Speculative pages are already included in file-backed pages and are counted once. This is potential reclaimability, not an immediate allocation guarantee; the extended producer exposes `reclaimable_bytes` separately. Historical recordings are not rewritten.
- Compressor occupancy and the uncompressed content held in the compressor are distinct fields. Swap occupancy is independent of current swap activity.
- `Swapins`, `Swapouts`, `Compressions` and `Decompressions` are accumulated **page counters**. The recorder stores totals, deltas, actual interval duration, pages/s and MiB-equivalent/s using the reported page size, never a fixed 4 KiB assumption. Swap activity reflects the OS's compressed-swap page accounting, including maintenance, not exact physical SSD traffic or a process-specific swap quantity. Compression/decompression rates represent uncompressed-page equivalents, not compressed output bytes. Pageins/Pageouts are not substituted for Swapins/Swapouts.
- First observations, missing reads, resets, page-size changes and gaps greater than `max(5 s, 2.5 × requested interval)` reset the applicable rate baseline. A genuine zero delta remains zero. Disk and network rates each need a comparable set of counter sources. Adding or removing a disk or interface starts a new baseline for that group. A counter reset invalidates the affected direction. A failed disk or network read resets only its own baseline. The other source keeps its rates; the recorded I/O status marks partial availability. Failed acquisition never becomes a fabricated zero or an invisible reuse of an old baseline.

Requested intervals do not make the readers simultaneous. Samples contain monotonic acquisition bounds, actual collection duration and power-stream receive age. Source latency or suspend/resume can reduce frequency; there is no burst of synthetic catch-up samples. Prefer a short trial to measure collector overhead before choosing a 1-second interval for days of monitoring. Mock mode is explicitly marked generated and must not mix real side metrics into its samples.

Long sampling pauses or divergence between wall-clock and monotonic elapsed time are recorded as an observed clock discontinuity, not guessed to be sleep or a hardware fault. Rate baselines and received power are invalidated before the next measurement; fresh stream data is requested through the existing reader. Late samples from the invalidated stream cannot become fresh again. An observed gap also interrupts a pending retry delay so the reader can restart promptly. The SSD-temperature cache is also cleared; an in-flight read from before the gap cannot repopulate it, and a blocked native call does not spawn extra workers. This also handles systems whose monotonic clock does not advance during suspension. Recorded process start times have the resolution reported by `ps`, not an invented higher-precision identity.

## Events

Events record **observed** state transitions, not exact hardware occurrence times: data-source availability, explicitly reported throttling and crossings of Asmond's existing temperature, swap-occupancy and battery-drain thresholds. Initial states are logged once; an unchanged warning is not repeated on every sample. Missing measurements become an unavailable state, not a false recovery. Existing thresholds are read from settings without saving or changing them. Swap occupancy alone is not evidence of ongoing swap activity, and co-occurring process growth is not a proven cause of system-wide swap I/O.

Battery-drain events use the dashboard's strictly-above rule: exactly the configured drain is clear; a 0 W threshold activates on any discharge. Temperature and enabled swap thresholds include equality; a 0-byte swap threshold disables that event. Missing measurements remain unavailable for enabled thresholds.

The session header records the effective numeric thresholds and non-identifying OS/Python/architecture metadata. Clock discontinuities also create observation events. Only the recorder's own sampler subprocess is stopped during shutdown/retry; observed processes are never signalled.

Failed final writes or closes return exit 1 and report `finalization_error`.
A session stops at the 10,000-file ceiling and can place the final marker in
the last file across midnight. A supplied end count must match the samples in
all three file readers.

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

Output is flushed after startup catch-up, a batch containing new samples, a
relevant reader-state transition and recording end. Each read batch publishes
its latest sample. Several complete samples can arrive between polls. An end
marker in the same batch produces the terminal snapshot with the last sample.
Use the offline reader when every individual sample matters. A validated end marker produces an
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

With Asmond 1.5.0 installed:

```sh
asmond stream --groups cpu,memory --interval 2
asmond stream --groups cpu,memory,ssd,ports,process_count --interval 10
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
`record --groups` can be explicitly selected; process lists are never implicit in direct mode. The four additional families require explicit selection in both modes.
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

## Extended producer field contract

Available in Asmond 1.5.0.

`stream --capabilities` advertises `field_contract_revision: 2` in addition to
the existing envelope and recording schema (`1` and `recording_snapshot-v1`).
The capability revision describes additive fields and optional groups, not a
new envelope version. Check the advertised groups before requesting them.
The current reader accepts older recordings, including their original memory
formula, labels and source metadata. Existing consumers can continue reading
the same v1 envelope and their previous metric paths. The 1.4.0 offline reader
predates the new groups and structured fields and must be upgraded to read
extended recordings. The default record groups and direct-stream defaults have
not changed. There is no migration or rewrite of saved recordings.

Each path below is relative to `sample.groups`. Scalars are JSON numbers,
integers, strict booleans or nullable strings for documented enums. `null`
means no qualified reading. A missing field is allowed in old recordings and
must not be treated as zero. A numeric zero, boolean false or exact counter
string `"0"` is valid. Consumers must also check the source status. Unknown enum
values must be handled as unknown, without translating them to an established
state. The older `thermal_pressure`, `*_source` and label fields remain
compatible descriptive data; use the bounded normalized states for entities.

### Paths and units

| Group and paths | Meaning and validity |
| --- | --- |
| `cpu.host_usage_pct` | Mach host-wide busy percentage, 0–100; requires consecutive comparable host ticks. `source` describes the host reader. |
| `cpu.gpu_usage_pct`, `p_usage_pct`, `e_usage_pct`, `ane_usage_pct`, `media_usage_pct` | Native utilization percentages, 0–100. GPU/cluster/ANE/media values require selected `power` and a compatible powermetrics source; null for an unavailable counter. `gpu_source` and `sources.cpu.powermetrics` describe that stream. Generated samples are explicitly mock. |
| `cpu.p_freq_mhz`, `e_freq_mhz`, `gpu_freq_mhz` | Reported MHz, nonnegative, with the same power-stream dependency; individual core clocks may be absent. |
| `cpu.cores.<P/E/C number>.usage_pct/freq_mhz` | Existing native performance/efficiency or Intel logical CPU labels. Percent 0–100, MHz >=0. Up to 256 unique entries with indices 0–255; ambiguous identities are excluded. The host average remains a distinct metric. In the dashboard, a fallback using only the two cluster averages is labelled `P/E mean`. A single cluster does not supply a CPU average. |
| `power.cpu_power_mw`, `gpu_power_mw`, `ane_power_mw`, `ram_power_mw`, `media_power_mw`, `soc_power_mw` | Existing Apple-reported subsystem/total mW. `total_label` is `SoC` or `Package` according to the reader; keep the two total identities distinct. These are native attribution/counter values, not whole-Mac input power. `telemetry_source` and `sources.power` identify the stream. |
| `memory.total_bytes`, `used_bytes`, `used_pct` | Installed physical bytes, currently installed minus free and file-backed pages (see `used_source`), percentage 0–100. Require `total` and `vm_stat` as applicable. Old recordings retain their original definitions. |
| `memory.free_bytes`, `file_backed_bytes`, `speculative_bytes`, `active_bytes`, `wired_bytes`, `compressed_bytes`, `uncompressed_bytes_in_compressor` | `vm_stat` page counts times reported page size. Free excludes speculative pages; file-backed includes them. Compressor occupancy and uncompressed content are distinct. Missing counters yield null even when `vm_stat` ran successfully. |
| `memory.cached_bytes`, `reclaimable_bytes` | Dashboard cache = file-backed plus purgeable bytes; reclaimable = free plus cache (capped by installed physical memory when known). Both require the constituent page counters. Overlapping accounting views; do not sum them as disjoint categories or interpret reclaimability as guaranteed free capacity. |
| `memory.physical_used_bytes`, `physical_used_pct` | Dashboard physical occupancy = installed minus free and speculative pages, using the existing bounded calculation; requires installed, free and speculative counters. Different from `used_bytes`. |
| `memory.swap_total_bytes`, `swap_used_bytes`, `swap_free_bytes` | Existing sysctl swap accounting in bytes, independent of `vm_stat` health. |
| `memory.pressure_pct` | Existing inverse system-free percentage from `memory_pressure`, 0–100. |
| `memory.pressure_level`, `pressure_state` | Independently read native memorystatus level: integer 1/2/4, `Normal`/`Warn`/`Critical`. Unknown values are null. Check `sources.memory.pressure_level`; failure of the percentage reader does not invalidate this separately read level. |
| `memory.activity.<swapins/swapouts/compressions/decompressions>.pages_total/pages_delta/pages_per_s/mib_equivalent_per_s` | Reported cumulative page counters and valid interval deltas/rates; check each counter's `status` (`ok`, `baseline`, `gap`, `reset`, `unavailable`). `page_size_bytes`, `sampled_at_monotonic_s`, `interval_s` describe the VM observation/rate. These are OS page equivalents, not physical storage throughput. |
| `memory_bandwidth.read_bps`, `write_bps` | Optional native DRAM read/write **bytes/s** (IOReport AMC Stats / Perf Counters, DCS RD/WR). Pair must qualify using advancing counters and comparable identities. `sources.memory_bandwidth` distinguishes `unsupported`, `unavailable`, `baseline`, `unverified`, `gap`, `reset`, `ok` and `stale`. Read + write can be calculated downstream only if both are known. |
| `temperatures.cpu_temp_avg_c`, `cpu_temp_max_c`, `gpu_temp_avg_c`, `gpu_temp_max_c`, `gpu_die_temp_c`, `cpu_peci_temp_c`, `cpu_proximity_temp_c`, `memory_proximity_temp_c`, `pch_die_temp_c`, `pmu_temp_avg_c`, `pmu_temp_max_c`, `airport_temp_c`, `power_supply_temp_c`, `trackpad_temp_c`, `trackpad_actuator_temp_c`, `ssd_temp_c` | Existing verified temperature groups in °C with nullable fields. Use per-field `sources.temperatures.<field>` when present, preserving the existing group provenance, `pmu_source`, and `ssd_source`. `cpu_max_label` identifies a known core only. |
| `temperatures.temp_max_c`, `hotspot_source` | Existing hottest qualified thermal observation, derived from the contributing sensors; no fabricated SoC average. The producer uses the oldest potential contributing observation for its freshness limit. |
| `temperatures.fan_rpm`, `fan_rpms.<F0Ac…FFAc>` | Reported scalar fan RPM if supplied by powermetrics; per-fan actual SMC RPM, including stationary zero. At most 16 fixed identifiers. `sources.temperatures.fan_rpms` is the acquisition clock for the bank. |
| `temperatures.throttled`, `thermal_pressure`, `thermal_pressure_state`, `throttle_reason_reported`, `performance_limit_reason_reported` | Existing nullable throttling boolean and reported pressure text; the normalized pressure enum is `nominal`, `fair`, `moderate`, `heavy`, `serious`, `critical` or null. The two reason-presence flags are true only when the corresponding native parser actually reports reasons; otherwise null. Performance-limit reasons can represent latched or ordinary Intel turbo clipping, and do not establish active throttling. Raw free-form reason strings stay local. |
| `ssd.temperature_c`, `critical_warning`, `available_spare_pct`, `spare_threshold_pct`, `percentage_used` | Optional single explicitly internal NVMe SMART device. °C, unsigned byte warning bitmask, percentages 0–100 for spare/threshold; wear percentage is a reported byte (0–255, may exceed 100). A valid zero warning mask means no reported critical-warning bit. |
| `ssd.data_units_read`, `data_units_written`, `power_on_hours`, `unsafe_shutdowns`, `media_errors`, `power_cycles`, `error_log_entries` | SMART cumulative unsigned 128-bit counters, all emitted as canonical decimal strings (including `"0"`). Data units are 512,000 bytes per NVMe-reported unit; the unit count has the drive's granularity, not exact host bytes. Hours are reported power-on hours; the remaining values are counts. These cumulative values may reset or change with device/controller replacement; never infer a delta across an unknown device change. |
| `battery.charge_pct`, `health_pct`, `cycle_count`, `charging`, `external_connected`, `power_mw`, `temperature_c` | Existing observed battery fields. Charge 0–100%, health from reported full/design capacity (can exceed 100), cycles nonnegative integers, nullable booleans, signed battery mW (negative discharging), °C. |
| `battery.time_remaining_min`, `design_capacity_mah`, `max_capacity_mah`, `raw_max_capacity_mah` | Reported remaining minutes or null for unknown/65535 sentinel; physical battery capacities in mAh, using the established legacy/modern capacity selection (normalized percentages are excluded). Raw max is Apple's raw reported maximum. |
| `battery.measured_input_v`, `measured_input_a`, `measured_input_w` | Positive voltage or known nonnegative current/power from `AppleSmartBattery.PowerTelemetryData.SystemVoltageIn/SystemCurrentIn/SystemPowerIn`, scaled to V/A/W. Disconnected/unknown measurements do not use adapter fallback. `input_source` retains the established measured-power definition. `battery.input_kind` is `magsafe`, `usb-c`, `ac` (adapter evidence with connector unknown), or null. |
| `battery.adapter_voltage_v`, `adapter_current_a`, `adapter_contract_power_w`, `adapter_rated_power_w` | Separately named adapter-reported V/A, their contract-power product and the reported rated power in W. Do not equate any of these to measured input, system consumption or battery power. |
| `ports.active_port_id`, `ports.ports.<id>.connected/role` | Optional, verified physical IDs `usb_c_1`…`usb_c_16`, `magsafe`. `active_port_id` is the uniquely identified current sink or null. Connection is strict nullable evidence, including Intel XHCI's positive direct-attachment result; absence of a USB3 child alone does not establish disconnection. `role` is `sink`, `connected_other` (connected without a proven sink), `disconnected`, or null; no actual source/host power-role claim for `connected_other`. |
| `ports.ports.<id>.voltage_v/current_a/power_w/max_power_w` | The active PD contract supplies V/A/W for fixed and PPS requests, W only for battery requests and A only for variable requests. Unsupported or unreferenced objects leave these values null. The advertised maximum is the largest decoded fixed, battery, variable or PPS power, using the upper voltage for variable and PPS ranges. These are contract and capability values. Measured input is separate. |
| `ports.ports.<id>.charge_query_supported/cable_query_supported/data_link_query_supported` | Whether the known reader exposes the corresponding query path. Null link flag means no qualified positive query evidence. A true flag does not imply a value is available. |
| `ports.ports.<id>.data_link_speed_bps` | Verified direct USB data-link speed in **bits/s** (unlike I/O and memory bandwidth); link capability alone cannot substitute for measured negotiated speed. |
| `ports.ports.<id>.usb2_active/usb3_active/usb4_active/thunderbolt_active/dp_alt_mode_active` | Actual HPM `TransportsActive` indications (`USB2`, `USB3`, `USB4`, `CIO`, `DisplayPort`) if known. A verified Intel USB3 attachment can supply a positive USB3 flag; all unsupported other protocol states and MagSafe data-protocol flags remain null. DP is a reported active mode, not a cable-capability test. |
| `ports.ports.<id>.cable_max_voltage_v/cable_max_power_w/cable_current_a/cable_type/cable_pd_revision/cable_speed_rating` | Qualified E-marker capabilities: V/W/A, type `active`/`passive`, PD `PD 2.0`/`PD 3.0`, speed enum `USB 2.0 / 480 Mb/s`, `USB 3.2 / 5 Gb/s`, `USB 3.2 / 10 Gb/s`, `USB4 Gen 3`, `USB4 Gen 4`. These are ratings, not measured link/current values. USB default current remains null. |
| `ports.diagnostics.<hpm_<id>/xhci_<id>>.connected/liquid_detected/overcurrent_active` | Independent identifiers for positively mapped physical port sources; unmapped controller snapshots remain local. Nullable booleans only. XHCI uses the verified USBHost port-status bit and has no HPM liquid telemetry. |
| `ports.diagnostics.<source>.counters.<provider>_<counter>` | Fixed allowlisted unsigned 64-bit counts, canonical decimal strings. Providers `hpm`, `controller`, `xhci` retain distinct reset scopes. Counter IDs are the fixed normalized names listed below. No index, IORegistry location, event text or raw trace is emitted; the consumer must allow for reset/reappearance, never assume a monotonic lifetime counter. |
| `io.disk_read_bps`, `disk_write_bps`, `net_in_bps`, `net_out_bps` | Existing byte/s rates, with independently comparable device/interface identities and rate baselines. `sources.io.disk` and `.network` describe partial read/reset state and available native observation clocks. Cumulative disk/network totals are deliberately absent because identity changes do not define a continuous host total. |
| `process_count.process_count` | Optional exact count of readable rows with a valid PID, start time and accumulated CPU-time field from the existing `ps` snapshot. No identity/name/top-list output. If `processes` is also selected, both use one snapshot. |
| `processes.process_count`, `top_cpu`, `top_memory`, `interval_s` | Existing explicit process rankings; count definition matches the aggregate group. Local RSS/memory semantics remain unchanged; names, PIDs and start times are sensitive and should not be automatically published as sensors. |

Diagnostic counter identifiers after the provider prefix are `attach`, `detach`,
`hard_reset`, `short_detect`, `i2c_error`, `data_swap`, `data_swap_fail`,
`power_swap`, `power_swap_fail`, `vdo_fail`, `input_fet_fail`, `hv_recovery`,
`sleep_cmd_fail`, `stuck_cmd`, `surprise_ack`, `surprise_nack`, `wake_cmd_fail`,
`wake_fail`, `wake_timeout`, `overcurrent`, `plug_event` (HPM/controller) and
`connect`, `enumeration_fail`, `overcurrent`, `remote_wake`, `eof2_violation`,
`link_error` (XHCI). Field absence indicates no reported counter; it must not
be treated as zero. At most 17 physical port entries and 33 mapped diagnostic
source entries are possible (16 USB-C ports plus MagSafe, and up to 16 USB3
XHCI sources). Core/fan/port IDs are defined by the verified reader identity,
never attachment order. The new exact numeric integer fields use 0…2^53−1;
for the explicitly wider SSD/port counters parse strings as exact unsigned
integers or leave them unavailable if a downstream representation cannot
preserve them. Existing VM and process counters retain their existing types.
The capability's `max_line_bytes` remains 2 MiB + 8192 for direct output.

### Acquisition and freshness

A fresh envelope establishes only the age of the **capture**. Check the whole
envelope, each group/source status, and each individual value before forwarding.
The new asynchronous/independent observations carry `sources.<path>` with
`status`, `source`, `sampled_at_monotonic_s`, `age_s`, and `max_age_s`. For a
source acquired before the capture, `age_s` is the original source age at
`sample.monotonic_s`; otherwise it is zero (a conservative age when added to
the envelope's age). The producer clears expired new readings before completing
the capture. During transport and downstream waiting, expire a value when the
source's `age_s` plus the current envelope/sample age reaches its `max_age_s`.
Include transit/time since emission and handle clock gaps; receipt time alone
must never rejuvenate retained values. Absolute monotonic times from different
hosts cannot be subtracted. The original source age and maximum lifetime are
portable. A missing or invalid source timestamp for a new asynchronous value
cannot authorize it. For old recordings without the new metadata use the
original documented source policy.

For example, read `sources["temperatures.cpu_temp_avg_c"]` as one literal key.
If its age at capture start was 2 s, the envelope age at emission was 1 s and
transit plus local waiting took 3 s, the conservative age is 6 s. With a 6 s
lifetime the reading has expired. Check the parent group, field status and
value as well. If the receiver already computed a current sample age of 4 s,
add only the original 2 s. A valid zero remains usable while fresh.

- Power and dependent CPU fields use existing `received_age_s` and the
  latest complete powermetrics frame receipt monotonic clock. The frame reports
  an interval observation; it does not provide an independent hardware clock
  for each sensor. Native SMC/HID temperatures are independently timed at
  acquisition start in headless mode, without extending their age to a new
  powermetrics frame. The derived hotspot uses conservative contributing age.
  The limit is `max(5 s, 3 × interval)` for these observations.
- Synchronous CPU, memory, process, I/O and battery reads retain their
  `start_monotonic_s`/`end_monotonic_s` group bounds. Memory subreader source
  status is separate (with conservative capture-start age); VM activity and
  I/O rate readers retain their native counter-snapshot clocks. The detailed
  port observation uses the beginning of the combined registry read as a
  conservative timestamp and `max(5 s, 3 × interval)` lifetime. It is not a
  realtime physical connection event timestamp.
- Internal SMART is refreshed only on request, no faster than 10 seconds, with
  a 30-second maximum age. At intervals of 20 seconds or longer, the capture
  worker can start one refresh five seconds before the next observation. This
  allows a slow read to finish without reusing an expired value. Its cache tracks the
  original native-read start, including when a repeated reading is still
  qualified. Expiry/failure/observed clock gap never restamps an old health
  observation. The existing SSD temperature can share this observation when
  available. Headless owner cleanup invalidates the cache and waits for its
  worker with a finite budget; unconfirmed cleanup is an error. A native call
  that blocks inside the OS cannot be forcibly cancelled by Python.
- Bandwidth is opt-in and uses the existing counter sampler owned by the
  capture worker. It resets on discontinuity or reader identity/counter reset,
  and closes its native references on stop. Both directions must independently
  qualify before a pair is emitted; the first observation and unverified
  all-zero counters remain null. Expiry uses `max(5 s, 3 × interval)`.

### Platform, privacy and privilege matrix

| Group | Apple Silicon | Intel |
| --- | --- | --- |
| `cpu,memory,io,process_count,processes` | Existing unprivileged readers; powermetrics-derived CPU fields additionally need `power` | Same policy; native host/core/GPU coverage differs by model |
| `power` | Existing powermetrics authorization, only explicit selection | Same, with original Package labeling and model-dependent available counters |
| `temperatures` | Verified SMC/HID sensors, eligible powermetrics fields when selected | Existing verified SMC/Intel mappings, eligible powermetrics fields when selected; missing fans/sensors stay null |
| `battery` | Only if the registry exposes battery/input measurements; desktops may have no battery | Same |
| `memory_bandwidth` | Existing verified IOReport AMC reader; channel availability and advancing-counter validation are required | No qualified reader in Asmond, `unsupported`; no estimate |
| `ssd` | Only a verified single internal NVMe SMART reader | Same eligibility; no external USB SMART or speculative controller mapping |
| `ports` | Only verified HPM physical identities, optional E-marker and direct-link data | HPM data where available and verified XHCI USB3 path/diagnostics; Intel XHCI does not imply PD/E-marker/liquid data |

All new group families are unprivileged and explicitly selected. The old
record/stream defaults stay in place, and the dashboard does not gain a new
collector. `ports` shares the battery/charging read when both are selected;
descendant device metadata discovery is skipped for this headless path.
No device/cable vendor or product IDs, serials, model/adapter names, paths,
IORegistry locations, raw SMC dumps, arbitrary port events or per-process
identities are added to the optional scalar families. The existing local
`processes` group retains its documented sensitive list behavior. Separate
process energy/footprint, raw thermal keys, per-client bandwidth aggregates
with differing provenance, UI history/averages/peaks and unspecified SoC
aggregate temperature remain local; they either duplicate other representations,
need their own identity/units contract, or lack a separately verified meaning.
The legacy `MetricSample.soc_temp_c` may alias CPU average or HID fallback and
is intentionally not advertised as a distinct whole-SoC temperature. DP cable
capability, external SMART, unavailable sensor mappings, inferred RAM energy,
and Intel bandwidth are not invented. Existing hardware qualification and
privilege limitations apply. A separate bridge owns network/HA transport.

Generated extended contract examples live in
`tests/fixtures/stream-v1-extended/` alongside the unchanged previous
`tests/fixtures/stream-v1/` examples. All are synthetic, generated from the
actual capture serializer and direct/follow state machines. The older terminal
error/waiting fixtures still apply to the unchanged v1 envelope. The extended
examples exercise Apple Silicon and Intel source shapes, bounded maximum
maps, exact counters, partial/null/zero/false values, an unknown normalized
state, baseline/reset, stale cache, observed clock gap and terminal frames.
They do not constitute a native hardware acceptance run.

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
