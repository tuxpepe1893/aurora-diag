# SPDX-License-Identifier: MIT
"""Anonymous totals for a PipeWire graph, computed from supplied pw-top batch bytes.

Pass the lines of each batch to snapshot(). Compare consecutive snapshots
at the expected ten-second cadence using compare(). Changing row counts or
gaps make adjacent totals unsuitable for inferring a persistent rise.
"""

COUNTS = ("rows", "running", "with_error_counter", "sum_running_errors", "running_bq_ge_one",
          "running_starting", "running_transport", "error_state_rows", "running_positive_counters",
          "max_running_counter", "running_bq_known", "running_bq_pending")
UNAVAILABLE = (-1,) * len(COUNTS)
HEADER = b"S ID QUANT RATE WAIT BUSY W/Q B/Q ERR".split()


def snapshot(lines):
    """Count only the final batch frame. Never retain a row identifier or label."""
    have_frame = False
    for line in lines:
        parts = line.split(None, 9)
        if parts[:9] == HEADER:
            have_frame = True
            rows = running = known = total = high = starting = transport = erred = 0
            positive = largest = measured = pending = 0
            continue
        if not have_frame or not parts or (len(parts) == 1 and len(parts[0]) > 1):
            continue
        if len(parts) < 9 or parts[0] not in (b'R', b't', b'T', b'I', b'S', b'E', b'C') or not parts[1].isdigit():
            have_frame = False
            continue
        state, bq, counter = parts[0], parts[7], parts[8]
        rows += 1
        erred += state == b'E'
        if state not in (b'R', b't', b'T'):
            continue
        running += 1
        starting += state == b't'
        transport += state == b'T'
        if len(counter) <= 10 and counter.isdigit() and int(counter) <= 0xffffffff:
            value = int(counter)
            total += value
            known += 1
            positive += value > 0
            largest = max(largest, value)
        if len(bq) <= 32 and bq.replace(b'.', b'', 1).isdigit():
            measured += 1
            high += float(bq) >= 1.0
        pending += bq == b'+++'
    if not have_frame:
        return UNAVAILABLE
    return (rows, running, known, total, high, starting, transport, erred,
            positive, largest, measured, pending)


def aggregate(lines):
    return snapshot(lines)[:5]


def compare(previous, current, elapsed, streak):
    """Compare totals, never infer stable node identities or individual glitch counts."""
    if current[0] < 0:
        return "unavailable", 0
    if not current[0]:
        return "empty_frame", 0
    if not current[1]:
        return "no_running", 0
    if current[2] != current[1]:
        return "partial_counter", 0
    if previous is None or previous[0] <= 0 or previous[1] != previous[2]:
        return "no_baseline", 0
    if not 5 <= elapsed <= 15:
        return "sample_gap", 0
    if not previous[1]:
        return "activity_start", 0
    if previous[:2] != current[:2] or previous[5:8] != current[5:8]:
        return "counts_changed", 0
    if current[3] == previous[3]:
        return "same_total", 0
    if current[3] < previous[3]:
        return "lower_total", 0
    return ("repeated_rise" if streak else "single_rise"), streak + 1
