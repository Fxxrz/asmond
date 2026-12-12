# Generated direct-stream v1 contract examples

Every file is one independent complete JSONL envelope; these are synthetic
protocol fixtures, not a live feed or private device capture. All use mock=true.
Use receiver time 2026-12-10T12:00:01.000Z for healthy/partial/terminal/stopped/
waiting/error, 2026-12-10T12:00:06.000Z for stale, and 12:05:00Z for clock-gap. The sample UTC timestamp
is 12:00:00Z and monotonic_s100. No source-session/replay reset is implied.

- healthy: a real numeric zero CPU value, generated RAM occupancy.
- partial: fresh observation with unavailable pressure; occupancy remains valid.
- stale: retained last sample, unavailable despite preserved numeric values.
- clock-gap: cached observation after a clock discontinuity, unknown age and unavailable.
- terminal: normal finite completion, ended/completed.
- stopped: handled signal, stopped/signal.
- error: sanitized failure, no retained sample.
- waiting: explicit mock provenance before a usable observation.

Consumers must check both envelope and per-source status. These fixtures do not
establish hardware, sudo, stream backpressure or MQTT/HA acceptance.
