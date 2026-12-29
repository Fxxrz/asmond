# Extended recording_snapshot-v1 examples

Generated-only fixtures for the additive field contract revision 2. The
`example_rows()` and `jsonl()` functions in `tests/test_asmond_telemetry.py`
construct these frames through the real Capture serializer and the direct and
follow state machines under explicit synthetic native-reader replacements.
The committed fixture regression checks byte equality. Every envelope is marked
`mock: true`; neither architecture label indicates a real hardware capture.

- `apple-direct.jsonl`, `intel-direct.jsonl`: startup, valid observations,
  partial/null/zero/false, unknown normalized state, counter reset, clock gap,
  stale internal SMART, and stopped terminal state. The original stream-v1
  waiting/error/completed cases remain valid for the unchanged envelope.
  The Apple series uses the real bandwidth sampler with synthetic DCS byte
  counters. The first interval is a baseline. Both directions advance before
  a later zero write rate is published. Intel remains unsupported.
- `apple-follow.jsonl`, `intel-follow.jsonl`: the corresponding recorded
  observations, timeout and ended terminal state.
- `maximum-direct.jsonl`, `maximum-follow.jsonl`: one representative maximum
  geometry observation with 256 cores, 16 fans, 17 physical ports, 33 diagnostic
  sources and large exact counters. Other rows are omitted to avoid duplicating
  the large map. The actual conservative line-size bound is unchanged.

No real device, process, serial, raw trace or hardware identity is included.
Refer to `docs/recording.md` for field meanings and source expiry.
