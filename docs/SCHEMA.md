# JSON formats

Every document an agent parses carries `schema` and `version`. A reader should check both: the version goes up only when a field changes meaning or goes away. New fields can appear in any version.

## check (`aurora-diag check --json`)

    {
      "schema": "aurora-diag/check", "version": 1,
      "generated": "2026-10-30T11:44:00Z", "host": "mbp", "kernel": "7.3.0-aurora-fleet10",
      "baseline": "/path/good.json" | null,
      "result": "pass" | "warn" | "fail", "exit": 0 | 1 | 2,
      "counts": {"pass": 65, "warn": 2, "fail": 0, "skip": 10},
      "checks": [
        {"group": "subsys" | "service" | "kernel" | "sensors" | "gpu" | "ane",
         "name": "SEP (Secure Enclave, Touch ID) sep@406600000",
         "level": "pass" | "warn" | "fail" | "skip",
         "reason": "bound to apple_sep",
         "node": "sep@406600000",          (subsys only: DT path, stable across boots)
         "infra": false,                   (subsys only: DARTs, mailboxes, buses)
         "new": [...], "missing": [...]}   (kernel and sensors rows with a baseline)
      ],
      "elapsed_s": 0.5
    }

## snapshot (`aurora-diag snapshot`)

    {
      "schema": "aurora-diag/snapshot", "version": 1, "tool_version": "0.2.0",
      "generated", "host",
      "machine": {"model", "compatible": [...]},
      "kernel": {"release", "version", "cmdline"},
      "firmware": {"aurora,system-fw-version": "27.0", "u-boot,version": ..., ...},
      "ane": {"<platform device>": {"driver", "generation", "firmware_version", "compatible": [...]}},
      "subsystems": {"<DT path>": {"title", "kind": "block" | "infra", "driver", "level": "ok" | "warn" | "fail" | "off",
                                   "why", "dt_status", "dt_firmware", "class_devices": [...]}},
                     (PCI functions use "pci/<bdf>" as the key)
      "services": {"unit": "active" | "inactive" | "failed" | ...},
      "user_services": {"user/unit": "active" | ...},
      "clocks": {"cpu": {"policyN": {"ladder_MHz": [...], "hw_min_MHz", "hw_max_MHz", "governor", "driver"}},
                 "dt_ladders": {"opp-table-gpu": [MHz, ...]},
                 "memory": {"size_bytes", "speed"}},
      "sensors": ["hwmon/<name>/<label>", "iio/<name>/<channel>", "thermal/<type>", ...],
      "dmesg_errors": ["normalised -p 3 lines (numbers -> N, hex -> 0x?)"],
      "dmesg_readable": true,
      "gpu": {"devices": {"aurora": {"driver", "nodes", "kernel_driver"}},
              "vulkan": {"instance", "devices": {"<name>": {"apiVersion", "driverVersion", "driverID", "driverName",
                         "driverInfo", "conformanceVersion", "extension_count", "features_enabled",
                         "features_total", "format_count"}}},
              "gl": {"gl_core" | "gl_compat" | "gles": {"renderer", "version", "glsl_version", "profile",
                     "extension_count", "path": "native" | "zink" | "llvmpipe"}},
              "compliance": {"vulkan:<name>" | "gl:<api>": {"missing": [...], ...}}},
      "probe_errors": {"probe": "timed out after 10s"},
      "elapsed_s": 0.8
    }

Values that move by themselves (temperatures, power, frequencies right now) are not in a snapshot, so two snapshots of an unchanged machine diff clean.

Snapshots also carry optional identity and activation metadata (schema version 1):

    "subsystems": {"<DT path>": {"class_device_ids": {
        "<class>/<kernel name>": {"path": "<normalised path relative to this device>", "name": "<name attribute or null>"}
    }, ...}},
    "service_details": {"<unit>": {"load", "enabled", "result", "type", "bus_name",
                                     "bus_activatable", "active_sockets": [...], ...}},
    "user_service_details": {"<user>/<unit>": {...}}

`diff` and `check --expect` compare class devices by class, relative device path
and name attribute when both sides carry identities. Allocation IDs are
normalised, while DT addresses, I2C addresses, DMA channels, ALSA device numbers,
and connector type/index within a card are preserved. Matching uses counts, so
losing one of two otherwise identical devices still reports a loss. Raw
`class_devices` names remain available for display. Old snapshots, or comparisons
with one old snapshot, use class-specific name normalisation and counts; these
cannot distinguish devices whose only recorded difference is an allocation ID.

An inactive service is healthy when loaded, unmasked, successfully stopped and
still activatable: its D-Bus name has an activation registration, or one of its
triggering sockets is loaded and active. Collection reads unit properties and
D-Bus registration files; it never starts services. Active-to-idle transitions
remain informational changes. Failed, missing, masked or no longer activatable
units still regress. For old snapshots without service metadata, only
`fprintd.service` has the known D-Bus idle exception; other units remain
conservative. Live `check --expect` always requires current activation evidence.

Since 0.3.0 a snapshot also carries:

    "inventory": {"<category>": {stable facts: drivers, firmware versions, connectors and their KMS properties,
                                 the internal panel's EDID name and refresh, DCP nodes, IIO channels, ...}},
    "inventory_items": {"<category>/<item>": "ok" | "warn" | "fail" | "absent" | "off"},
    "warnings": ["<group>/<check name>", ...]     (warn rows of a check run at snapshot time)

`check --expect` fails an item that was `ok` and is now `absent` or `fail`, and passes a warning listed in `warnings`.

## category (`aurora-diag show NAME --json`)

    {"name": "cpu", "title": "CPU", "level": "ok" | "warn" | "fail" | "off",
     "headline": "two short lines", "spark": number | null,
     "items": [{"key": "accelerometer", "level": "ok" | "warn" | "fail" | "absent" | "off", "detail": "why", ...}],
     "tables": [{"title", "columns": [...], "rows": [[...], ...]}],
     "facts": {...}}

`show all --json` wraps them: `{"schema": "aurora-diag/show", "version": 1, "host", "kernel", "sections": {"<name>": {...}}}`. Names: health, thermal, cpu, gpu, memory, display, radio, storage, power, audio, engines, sensors, system (aliases such as `speaker`, `wifi`, `nvme`, `motion` work too).

## demos (`aurora-diag demo --json`, `demo NAME --json`)

    {"schema": "aurora-diag/demos", "version": 1, "host",
     "demos": [{"name", "title", "kind": "live" | "bench" | "launch", "engine", "what", "uses": ["camera" | "microphone"],
                "level": "ok" | "warn" | "absent", "detail": "why", "command": [...] | null,
                "reference": {"value", "unit", "what", "source"} | null}]}

`demo NAME --json` for a quick run prints `{"demo", "exit", "result": {"fps" | "score" | "ms", "bitexact", "label"}, "summary", "reference"}`; for `motion` it prints one JSON line per sample (accel in m/s^2, gyro in deg/s, lid_deg, lux, cct, heading_deg, tilt). Dashboard captures carry `slow.demos` and `motion_samples`.

## coverage (`aurora-diag coverage --json`)

    {"schema": "aurora-diag/coverage", "version": 1, "host", "kernel",
     "items": [{"section", "item", "level", "detail"}]}

## diff (`aurora-diag diff --json`)

    {"schema": "aurora-diag/diff", "version": 1, "old", "new", "old_kernel", "new_kernel",
     "regressions": 1,
     "changes": [{"severity": "regression" | "change" | "improvement",
                  "section": "kernel" | "firmware" | "subsystems" | "services" | "user_services" | "clocks" |
                             "sensors" | "dmesg" | "gpu" | "ane" | "vulkan" | "gl" | "compliance",
                  "key", "old", "new", "why"}]}

Exit code: 2 with regressions, 1 with other changes, 0 when nothing changed.

## report (`aurora-diag report --json`)

A superset for humans and bug trackers: machine, kernel, firmware, GPU devices and readings, per-process GPU memory, Mesa ICDs and packages, the full Vulkan and GL results, compliance, clocks, the headline sensors, fans, haptics, bound platform drivers and the last kernel errors and warnings (packets logged by a firewall are left out and counted in `dmesg.firewall_lines`). `report -o DIR` also writes `aurora-diag-report-<board>-<time>.json` and `.txt` with mode 0600.

Personal data is taken out before the report is printed or written (`privacy.py`): the host name (`host` is `"<host>"`), login and real names, home paths, MAC and IP addresses, the serial number, Wi-Fi network names (the current one and the ones NetworkManager remembers) and UUIDs such as `root=UUID=`. They become `<host>`, `<user>`, `<mac>`, `<ip>`, `<ip6>`, `<serial>`, `<ssid>` and `<uuid>`, and the document carries `"redacted": true`. `report --no-redact` keeps everything, for local use only.

## status (`aurora-diag status --json`)

What works on the machine, one document, schema `aurora-diag/status`, version 1:

    {"schema": "aurora-diag/status", "version": 1, "generated": ..., "elapsed_s": ..., "euid": ...,
     "machine": {"compatible", "model", "board", "soc", "apple"},
     "software": {"distro", "os_release": {...},
                  "kernel": {"release", "build", "package", "fleet", "tainted", "uptime_s"},
                  "boot_chain": {"aurora,aura-stage2-version": ..., "u-boot,version": ..., ...},
                  "chosen": {other /chosen firmware and version properties},
                  "mesa": {...}, "aurora_diag": "0.5.0"},
     "hardware": [{"category", "key", "block", "level", "state", "reported", "working", "firmware", "detail"}],
     "apis": {"vulkan": {"instance", "devices": [{"deviceName", "driverName", "driverInfo", "apiVersion", "conformanceVersion"}]},
              "gl_core": {"version", "renderer", ...}, "gl_compat": {...}, "gles": {...}} | null with --no-api,
     "services": [{"unit", "level", "detail"}],
     "counts": {"works": N, "partial": N, "broken": N, "off": N, "absent": N}}

`fleet` is the `fleetNN` tag in the kernel release or its package release, null for a distro kernel. Each hardware row is one category item (the same items as `show` and `coverage`) plus a Touch ID row: `reported` means the device tree and the kernel expose the block (anything but `absent`), `working` means its level is `ok` (bound, no kernel error, readings or devices present). `state` is `works`, `partial`, `broken`, `off` or `absent`. `firmware` is the DT or kernel log version for engines, the driver's firmware for Wi-Fi and Bluetooth, and the controller firmware for NVMe. Exit code: 2 when a block is broken or a service failed, 1 when one is partial, 0 otherwise.

`boot_chain` and snapshot `firmware` keys use aura's `aurora,` names. Until 2027-02-28 (LEGACY-ASAHI) an aura build from before
the rename publishes only `asahi,` names; they are reported under the new name (`asahi,X` as
`aurora,X`, `m1n1` as `aura`), and a property published under the new name wins.

## readings (`list --json`, `get --json`, `watch --json`)

JSON lines in the log format ([LOG.md](LOG.md)); each reading is an event `reading` with `id`, `cat`, `value`, `unit`, `label`, `path` and `writable`. `id` is stable (`<cat>.<device>.<attribute>`) and is what `get` and `set` take.

## ANE (`aurora-diag ane --json`)

```json
{
  "schema": "aurora-diag/ane", "version": 1,
  "devices": [{
    "name": "accel0", "node": "/dev/accel/accel0", "node_present": true,
    "path": "/sys/class/accel/accel0/device", "platform_device": "285c04000.ane",
    "driver": "ane", "compatible": ["apple,t6000-ane", "apple,ane"],
    "chips": ["t6000"], "die": 0, "generation": "H13",
    "firmware_version": null, "firmware_source": null,
    "client_count": 0, "clients_complete": true,
    "performance_level": null, "performance_source": null,
    "power_state": "suspended", "wedged": 0,
    "counters": {"jobs": 20, "busy_ns": 2000}, "error_counters": {},
    "last_benchmark": null
  }],
  "benchmark_error": null,
  "checks": [{"group": "ane", "name": "/dev/accel/accel0 health", "level": "pass",
              "reason": "wedged 0; power suspended; error counters unavailable (cumulative)", "device": "/dev/accel/accel0"}]
}
```

`checks` is added by the CLI; the dashboard's `slow.ane` contains the inventory alone. A timed-out CLI probe instead emits `schema`, `version`, `error` and exits 2. `check --only ane` uses the ordinary check schema/exit rules (0/1/2). ANE rows may omit `device` for probe/absence/invalid saved-file warnings.

Unknown/unreadable fields are null, not zero. `generation` is H13..H18 when explicitly exposed or mapped from a known compatible. `firmware_source` identifies a driver attribute (`firmware_version`/`fw_version`) or a DT property; DT firmware is not evidence that firmware is running. `performance_level` is the driver's text from `performance_level`/`perf_level`, with no implied frequency unit. `power_state` is `power/runtime_status`. `wedged` is the kernel's nonnegative integer, null if absent/malformed. Health passes on zero wedged status, warns on nonzero cumulative errors or absent health evidence, and fails when wedged is nonzero or runtime power state is `error`. Suspension is healthy.

`counters` parses integer key/value lines in `ane_stats`; `error_counters` retains keys containing error/fault/timeout/reset/crash and optional standalone `errors`, `error_count`, `timeouts`, `faults`, `resets`, `crashes`. An empty map means no counters exposed. `client_count` uses sysfs when available or unique DRM client IDs from device-matching `/proc/*/fd` and fdinfo. `clients_complete: false` makes the number a lower bound; null means no reliable number was available. Processes may exit during collection, so the count is a sample, not an atomic system snapshot.

`last_benchmark` retains only `name`, `chip`, `die`, `model`, `precision`, `generated`, `available`, `ok`, `errors`, `batch`, `min_ms`, `median_ms`, `p50_ms`, `p90_ms`, `throughput_per_s`; it adds `device`, `path`, and `saved_at` (Unix file mtime). It accepts raw saved omarchy-ane-smoke JSON (`die` is its numeric die index, determined from DT reg divided by `0x2000000000`), or an export such as:

```json
{
  "device": "/dev/accel/accel0",
  "model": "mobilenetv1-1.0-224-random", "precision": "fp16", "batch": 1,
  "ok": true, "errors": 0, "generated": "2026-10-31T00:00:00Z",
  "p50_ms": 0.4, "throughput_per_s": 2500
}
```

Numbers must be finite and nonnegative; batch must be a positive integer. Results must identify exactly one device (explicit node/name, platform device string in `die`, or matching chip plus optional numeric die). An invalid, ambiguous, oversized (>64 KiB) or wrong-device file produces `benchmark_error` and leaves the benchmark null. Missing files are normal and produce no parse error. Saved results are never described as live tests. No saved benchmark is executed by the collector.

Generic readings use category `ane` and IDs `ane.accelN.<field>`, always `writable: false`. Stable ANE identity fields are also included in `snapshot.ane`; changing clients, power, counters, performance level or benchmark results does not change that snapshot. Missing drivers/devices regress in `diff` and fail `check --expect`. Readers of older version-1 snapshots must tolerate absent `ane`.

## macOS comparison (`aurora-diag compare --json`)

```json
{
  "schema": "aurora-diag/comparison", "version": 1,
  "source": "macOS idle and ANE measurements on the J616s", "captured": "2026-10-31",
  "os": "macOS 27.0 (26A428)", "machine": "apple,j616s", "machine_matches": true,
  "rows": [{"id": "idle.phpc", "label": "CPU-side heatpipe power", "value": 2.61,
            "unit": "W", "context": "idle.phpc; idle on AC", "linux": 3.64,
            "measurement": "live", "delta_pct": 39.46, "level": "warn",
            "reason": "current reading; baseline was idle, conditions unverified"}]
}
```

`value` is macOS, `linux` is current Linux telemetry or null, `measurement` is `live`, `saved` or `unavailable`. `delta_pct` is `(linux / value - 1) * 100`, rounded to two decimals; it is null for unavailable values, a different machine or zero baseline. It expresses numeric difference, not an improvement score. Only matching advertised CPU state counts or frequency bounds produce `pass`; telemetry and saved benchmark rows remain `warn` because workload/display conditions are unverified. Missing telemetry never becomes zero. A baseline read/validation failure emits `schema`, `version`, `error`, `rows: []` and CLI exit 2. Comparison deltas do not affect `check` health.

Live metric IDs: `cpu.p.states`, `cpu.p.min`, `cpu.p.max`, `cpu.e.states`, `cpu.e.min`, `cpu.e.max`, `idle.pstr`, `idle.phpc`, `idle.pmvc`, `idle.pzc0`, `idle.non_display` (PSTR minus PDBR) and `idle.tcmz`. P/E policy types are identified by two distinct maximum clocks, with consistent ladders per type; ambiguous/single-type ladders stay unavailable. Sensors require matching labels/units. CPU requests/achieved current clocks are never substituted for ladder maxima. No workloads, display/idle checks, or system writes are performed.

Saved-only metrics: `ane.b1.rate`, `ane.b1.p50`, `ane.b8.rate`, `ane.b8.p50`. They require exactly one result with matching model, fp16 precision, batch, `ok: true`, zero errors if given, and no `available: false`. Batch-8 throughput is images/s and latency is ms per batch. Add-fixture never matches MobileNet. The result's timestamp appears in the row reason; no freshness claim is made.

The baseline export (`aurora_diag/macos_baseline.json`, installed with the module) uses `schema: "aurora-diag/macos-baseline"`, `version: 1`, a `machine` DT compatible, optional `source`/`captured`/`os`, and `metrics` containing unique `id`, `label`, `value`, `unit`, `context`. Only numeric macOS values and their measurement context are exported; historical Linux results are not used. Override with `AURORA_DIAG_MACOS_BASELINE`; override paths and the ANE benchmark path honor `AURORA_DIAG_ROOT` in tests.

## dashboard (`tui --dump FILE`)

`schema: "aurora-diag/dashboard"`, `version: 1` carries `sections` (every category, as `show --json` prints it) and `history[].values["section.<name>"]` for the tiles' sparklines. It adds `slow.ane` and `slow.comparison` with the structures above (or an `error` from a timed-out probe). Both are refreshed every 15 seconds. The Textual ANE and vs macOS panels render these captured values without probing the viewing machine. Older captures may omit both fields. Table cells and trailing rows update in place, preserving scroll offset and cursor where the remaining content permits.

### ANE DT and performance additions (version 1, additive)

`ane.dt_nodes` inventories Apple ANE nodes in `/sys/firmware/devicetree/base`
(or `/proc/device-tree`) and platform `of_node` links, deduplicated by resolved
DT path. Entries contain `path`, `compatible`, `generation`, `status`, `driver`,
`platform_device`, `driver_bound`, `accelerators` and `issues`. Disabled/unbound nodes appear
even without `/sys/class/accel`. Missing status means `okay`; denied status is
null and carries an issue. T8140, T8142 and T6050 are H17; T8152 is H18. Unknown compatibles stay unknown.
Top-level `issues` reports tree enumeration errors.

Each accelerator adds `driver_bound`, `dt_node`, `dt_status`, `memory_vote`,
`performance_error` and `issues`. `performance_level` (0 to 5, or `unsupported`),
`memory_vote` (average and peak decimal kB/s or `unsupported`) and
`performance_error` (zero or negative errno) retain the kernel text. They are
requested performance policy, not measured clocks. Absent optional ABI files
are null and do not fail health; unreadable or malformed files have an
actionable issue. Negative performance errors fail health. Busy time is
`counters.busy_ns` in nanoseconds; `counters.jobs` is cumulative completed jobs.
Missing counters remain absent, never synthesized as zero. All probes are
read-only; device access is inspected with metadata/access checks without
opening `/dev/accel/*`. No group changes, reset or firmware fetch is performed.
Denied-read diagnostics name the owning group, or its numeric GID if the group
database has no entry; the suggested reset path is guidance only and is never written.

## irq-watch (`aurora-diag irq-watch --json`)

One document, `schema: "aurora-diag/irq-watch"`, `version: 1`. No stream of log
records on stdout. The command uses the normal invocation log; it adds no events.

| field | meaning |
| --- | --- |
| tool_version, generated | tool version and UTC capture time |
| metadata | kernel_release (or null) and allowlisted Apple board/SoC/platform compatibles; null if metadata probe failed |
| metadata_status | ok or unknown; ok can still contain missing fields |
| focus | address.error-handler; no boot-specific Linux IRQ filter |
| interval_s, requested_intervals | requested delay and number of intervals after the initial baseline |
| readings_completed, elapsed_s | actual number of reads and capture duration, excluding metadata |
| notice | limits on interpretation; no hardware/driver verdict |
| readings | initial reading plus at most requested_intervals subsequent readings |

Each reading has `index`, `offset_s` (relative to capture start), `elapsed_s`
(since the preceding read, null initially), `read_duration_s`, `cpus` (ordered
CPU labels), `status`, `reason` and `rows`. Timing uses monotonic read-completion
timestamps, including read/scheduling overhead, not the requested delay. Procfs
counters are read sequentially, not atomically; read duration exposes that limit.

Input status `ok` means a complete parse with matching rows; `absent` means a
valid table with numeric IRQs but no matching handlers; `unknown` means no usable
table (missing, permission_denied, unreadable, empty_input, truncated_input,
invalid_cpu_header, malformed rows/counters/identity, duplicate IRQ, a size limit,
or read timeout/failure). A header alone is `unknown/no_irq_rows`. Unknown tables
are discarded in full. A missing final newline detects some truncations; a table
cut cleanly at a row boundary cannot be distinguished from a complete procfs read.

Each row captures `linux_irq`, `controller`, `hardware_irq`, optional `trigger`
(null if not exposed), `handler`, full tokenized `identity_suffix`, ordered `cpus`
and per-CPU `counts`. `counts` is null for a previously seen row now missing.
`state` is `ok` only when a rate can be measured, otherwise `unknown`, with a
`reason`. `baseline` says current counts are available to start the next interval.
`delta_counts`, summed `delta` and `rate_per_s` are numbers only for valid adjacent
readings; otherwise all are null. Zero is a valid measured delta/rate.

Reasons for losing continuity: `initial_baseline`, `appeared` (including
reappearance), `disappeared`, `previous_reading_unknown`, `cpu_columns_changed`,
`identity_changed`, `counter_decreased`, `invalid_elapsed`, or the current input
error. No estimation crosses those boundaries. A reset of any CPU counter
invalidates the interval even if the total grew. Every valid current row becomes
the next baseline. Disappearance rows keep the previous identity and CPU columns.
An IRQ renumbering appears as disappearance plus appearance. Row identities are
local to a capture, not portable across boots.

Bounds: 0.1–5 seconds between reads, 1–60 intervals, delay product at most 30
seconds; defaults 1 second and 3 intervals. Each read is limited to 1 MiB, 256 CPU
columns, 4096 numeric IRQs and 128 focused rows. A read timeout (1 second) stops
the capture so abandoned readers cannot accumulate. Metadata has a separate
1 second deadline. Actual wall duration can exceed requested delay due to bounded
read overhead and scheduling. Exit 0 means all inputs matched and all intervals
were measurable; exit 1 means absent/unknown input or a continuity anomaly;
argument errors exit 2. These exit codes never classify an IRQ rate as a defect.

## gate (`aurora-diag gate <shipping|platform|session|gpu-scale|video|power|display|all> --json`)

One redacted document, `schema: "aurora-diag/gate"`, `version: 1`:

```json
{
  "schema": "aurora-diag/gate",
  "version": 1,
  "gate": "shipping" | "platform" | "session" | "gpu-scale" | "video" | "power" | "display" | "all",
  "generated": "2026-12-12T22:00:00Z",
  "host": "<host>",
  "kernel": "7.3.0-aurora",
  "machine": {"compatible": [...], "model": "...", "board": "...", "soc": "...", "apple": true, "firmware": {...}},
  "result": "pass" | "warn" | "skip" | "fail",
  "exit": 0 | 1 | 2,
  "counts": {"pass": 3, "warn": 0, "skip": 0, "fail": 0},
  "checks": [{"name": "gpu.discovery", "level": "pass" | "warn" | "skip" | "fail", "reason": "..."}],
  "details": {...},
  "elapsed_s": 0.42,
  "redacted": true
}
```

Exit codes: `0` pass, `1` warn or skip, `2` fail. Every probe is bounded with
`probe.timed`, and all strings in the returned document pass through
`privacy.Redactor` (`redacted: true`).

- `shipping` combines `platform` and the four `all` gates, with subdocuments under `gates`.
- `platform` reports active KMS routes and modes, first DCP bind time, built-in
  laptop input endpoints (`apple mtp ` or `apple spi ` selected from live DT),
  radio state, thermal readings with sanity bounds (inactive/power-gated
  `<= 0 C` channels ignored; active channels must be `< 110 C` with at least
  one valid positive channel), optional
  `fans` telemetry (`present`, `count`, `fans`, `invalid`; not applicable on
  fanless Macs), DT-gated PMP and optional CLPC bindings, USB product IDs and
  addresses by port, and suspend counters with a per-boot fingerprint. Optional
  comparisons use a passing platform document or the platform member of a
  shipping document.
- `session` reports a selected desktop application's mapping flags, CPU activity
  and SME/SVE availability. See [post-install qualification](SHIPPING.md) for scope.
- `gpu-scale`: discovers DRM render devices, DT `opp-table-gpu` frequencies, and
  samples `agx_stats` (`busy_ns`) plus `/proc/*/fdinfo` (`drm-engine-*`) before,
  during, and after a bounded headless workload (ES 3.1 compute with readback on the Apple render node, or `gpubench-vk`),
  verifying activity rises under load, returns to idle, and produces 0 new
  GPU/DART errors in `dmesg`.
- `video`: discovers AVD/AVE V4L2 nodes, checks `vainfo` for `VAEntrypointVLD`,
  runs bounded stateless GStreamer decode checks (`v4l2slh264dec`,
  `v4l2slh265dec`, `v4l2slvp9dec`, `v4l2slav1dec` to `fakesink`) and ffmpeg V4L2
  M2M encode checks (`h264_v4l2m2m`, `hevc_v4l2m2m` to `null`), and verifies 0
  new V4L2/DART errors in `dmesg`. Missing GStreamer paths can use FFmpeg VA-API with five hardware frame downloads.
- `power`: samples `macsmc_hwmon` power rails (`Total System Power`/`PSTR`,
  `SMC PDBR`, `Heatpipe Power`, `SMC PMVC`, `SMC PZC0`) and battery `power_now`
  at 1 Hz (`--seconds`), reports min/median/max plus `non_display_W = PSTR - PDBR`,
  and optionally checks `--max-watts`. Only `--scenario idle` uses the matching macOS idle baseline.
- `display`: validates the internal panel (when present) and every connected
  external connector (`display.external_connectors()`, EDID parseability without
  serial numbers, active/available modes, VRR/ProMotion/link-status properties,
  `--require-external`), plus 0 new DCP/DRM errors in `dmesg`.
- `all`: runs `gpu-scale`, `video`, `power`, and `display` in sequence and
  includes per-gate documents under `"gates"`.

## suite (`aurora-diag suite [NAME ...] --json`)

One redacted document, `schema: "aurora-diag/suite"`, `version: 1`:

```json
{
  "schema": "aurora-diag/suite",
  "version": 1,
  "tool_version": "0.6.0",
  "generated": "2026-12-16T00:00:00Z",
  "board": "j616s",
  "host": "<host>",
  "kernel": "7.3.0-aurora",
  "machine": {"compatible": [...], "model": "...", "board": "apple,j616s", "soc": "apple,t6040", "apple": true, "firmware": {...}},
  "mode": "read-only",
  "result": "pass" | "warn" | "skip" | "fail",
  "exit": 0 | 1 | 2,
  "counts": {"pass": 4, "warn": 0, "skip": 0, "fail": 0},
  "suites": {
    "boot": {
      "title": "Boot health",
      "description": "...",
      "result": "pass",
      "exit": 0,
      "counts": {"pass": 4, "warn": 0, "skip": 0, "fail": 0},
      "checks": [{"name": "boot.failed_units", "level": "pass", "reason": "...", "cell": "boot"}],
      "cells": {"boot": {"status": "pass", "hv_state": "working", "summary": "...", "passive": true}},
      "details": {...},
      "elapsed_s": 0.05
    }
  },
  "cells": {
    "boot": {"status": "pass", "hv_state": "working", "suite": "boot", "summary": "...", "passive": true}
  },
  "elapsed_s": 0.06,
  "redacted": true
}
```

Exit codes: `0` pass (or all checks skipped), `1` warn, `2` fail or invalid arguments.
Every suite is read-only and safe on any Mac by default (`mode: "read-only"`),
redacted via `privacy.for_report()`, and reports `cells` keyed by
`aurora-silicon/hardware-validation` feature IDs (`hv_state`: `working`, `partial`,
`broken`, `untested`, `na`). Passing `-o DIR` writes `<board>-suite.json` and
`<board>-suite.txt` (mode `0600`).

In `suites.security.details.device_security`, `attributes` contains one row per
current fwupd check with its `id`, `result`, `success` and `missing_data`.
Events and device identifiers are omitted. `passed_count` counts the explicit
fwupd success flag, since the same result can mean different things on
different checks. Rows with missing data are counted separately, even if the
flags conflict. The three counts `passed_count`, `failed_count` and
`missing_count` add up to `attr_count`. An unavailable aggregate `hsi` is
null or an explicit invalid rating from the daemon. Individual checks
remain available on systems without a rating.

When Mtd.Locked lacks data and the Apple QSPI driver exposes its read-only
parameter, `device_security.qspi_read_only` records the software guard as a
Boolean. The hardware lock remains unknown and fwupd counts stay unchanged.

`suites.security.details.secure_boot.chain` is null when the Aurora kernel
record is unavailable. Otherwise it includes the reported state, advisory
flag, both stage flavours, UEFI mode, per-stage policies and the Booleans
`measurements_verified` and `reports_enforcement`. No digests are exported.
A passive pass requires matching SecureBoot, SetupMode, active lockdown
and consistent verified handoff records. The hardware validation state
remains partial pending separate UKI identity and boot refusal tests.

`suites.security.details.boot_attestation.sep_attest_present` records only
the existence of /dev/sep-attest. The suite collects no quote and counts
no SEP interface as a TPM.
