# Runtime responsibilities and platform parsing

The source entry point `asmond.py` delegates to the standard-library runtime in
`asmond_app/`. Module basenames retain their `asmond_` prefix; imports within the
package are relative. Tests and their generated fixtures live under `tests/`.
The archive builder and installer check an explicit runtime/documentation allowlist.

| Responsibility | Current owner |
| --- | --- |
| Command entry point | asmond.py |
| CLI, reports and application composition of native readers/services | asmond_app/asmond_cli.py |
| Terminal rendering, graphs, panels, themes and overlays | asmond_app/asmond_rendering.py |
| Mouse/text input and interactive dashboard state | asmond_app/asmond_input.py |
| Shared observations, process identity, freshness and bounded graph history | asmond_app/asmond_models.py |
| Powermetrics schemas/units, explicit Intel/Apple selection and sample normalization | asmond_app/asmond_powermetrics.py |
| AppleSMC/IOHID temperature transports, verified key maps and fan reads | asmond_app/asmond_smc.py |
| Shared macOS Mach host CPU deltas | asmond_app/asmond_cpu.py |
| VM/RAM, disk/network counters, qualified bandwidth reader | asmond_app/asmond_metrics_memory.py |
| Process identity, CPU/RSS/footprint/energy readers | asmond_app/asmond_process.py |
| System commands, deferred clients, native caches, bounded queues and dashboard lifecycle | asmond_app/asmond_system.py |
| Pure battery, charging, USB-C/PD/cable and diagnostic normalization | asmond_app/asmond_ports.py |
| Group capture, recording, direct stdout stream, file following and export | asmond_app/asmond_record.py |
| Layout geometry, formatting and settings | asmond_app/asmond_layout.py, asmond_app/asmond_formatting.py, asmond_app/asmond_settings.py |

## Intel and Apple Silicon

The platform paths are explicit but not separate programs or completely separate
files. Powermetrics parsing lives together: verified Intel helpers such as
apply_intel_powermetrics/intel_core_metrics_from_package handle the Intel schema;
structured Apple cluster/GPU parsing stays on its own guarded branches. Platform
selection also affects the trusted sampler command. AppleSMC uses one protocol
reader with distinct verified model/topology key maps. Unknown mappings remain
unavailable. Shared metric models, freshness, Mach CPU/RAM/I/O, process identity
and TUI rendering avoid duplicate platform implementations.

DashboardSampler, SideMetricsState and DashboardSession now live outside the
application/UI module. A small explicit DashboardServices value supplies stream
and keepalive factories, side workers, storage invalidation and sudo revocation.
The runtime owns generations, bounded queues, stale observations and cleanup;
it imports neither the entry point nor curses and starts no readers on import.
The application selects native/mock implementations at composition. Native
platform identity is supplied explicitly to sample normalization, not detected
again inside the pure parser.

History owns its time-bounded observations in the models module. Raw battery,
PD and port decoders live together in the ports module, with no registry I/O.
AppleSMC and IOHID transports live in the sensor module. Existing application
re-exports preserve callers while implementation globals remain owned by each
domain module. Tests patch the owning module or inject explicit services.

Rendering receives observations and an explicit `RenderContext` with application,
version and platform labels. It does not acquire measurements or perform process
actions. `DashboardUI` owns menu/focus/filter/selection state. Its `UIActions`
callbacks explicitly provide settings persistence, process identity checks,
TERM dispatch and inspector rows; `UIViews` supplies bound render entry points.
The CLI composes these dependencies. Neither views nor input import the CLI.
Worker ownership, freshness and cleanup remain with `DashboardSession` and its
sampler/state objects. Pure thermal selection stays in the powermetrics/model
layers and is shared by acquisition and presentation.

The installer accepts exactly two complete layouts: the previous flat payload
and the packaged payload. It rejects missing, duplicate, mixed and extra members,
links and unsafe paths. Retained releases keep their exact file hashes, so an
updated installer can verify and roll back to the old layout. Previously installed
installers cannot consume the new layout; upgrading a pre-1.4.0 direct installation across this boundary requires starting
the updated pinned installer once. See [direct-install.md](direct-install.md#package-layout-transition).
No permissive module discovery or automatic source execution is added.
Duplicating all modules per architecture would duplicate shared counters, UI
and bug fixes; shared models and explicit platform parsers remain the boundary.

## Direct stream boundary

The stream reuses Capture/StreamFeed and the recording_snapshot-v1 envelope. A
CapturePump owns its worker and optional existing sampler helpers; stdout owns
one encoded frame in flight, plus capture's latest observation. FollowState
owns envelope age/state; StreamState checks same-process capture monotonic time
and invalidates every pre-boundary capture across local clock/sleep discontinuities,
including a revision received late. SnapshotOutput shares bounded framing and
partial-write cancellation between follow and stream. StreamFeed retains an
unconfirmed sampler owner for cleanup retry in both record and stream; it cannot
start a replacement over that owner. Every poll/wait that can reap powermetrics
shares its process-owner lock with privileged cleanup.
The bridge owns network protocols and consumer/source
supervision; it does not import these private implementation classes.

Native SMC/HID clients initialize on first actual use through DeferredReader;
importing the CLI or checking stream capabilities starts no sensor client. A
power stream that excludes temperatures does not construct an auxiliary thermal
cache. Common platform identification can still occur at startup. Exact stdout,
permission, shutdown and failure semantics are in [recording.md](recording.md).

The extended producer keeps existing v1 sample semantics and defaults. Capture owns
optional bandwidth and SMART readers and shares the selected charging/port and
process snapshots within one observation. Native headless temperatures carry
per-field acquisition provenance rather than inheriting the powermetrics frame
receive clock. New physical identities and exact wide counters use bounded maps
and canonical decimal strings. The display and external bridge remain separate.
