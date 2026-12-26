# SPDX-License-Identifier: MIT
"""Synthetic inputs for the anonymous PipeWire batch parser."""

import unittest

from aurora_diag import audio_graph as mod

head = b"S   ID  QUANT  RATE   WAIT BUSY W/Q   B/Q  ERR FORMAT NAME"


def row(counter, state=b"R", busy=b"0.02", suffix=b"omit"):
    return b" ".join([state, b"123456", b"256 48000 2us 8us 0.01", busy,
                      str(counter).encode(), b"opaque", suffix])


def frame(*rows):
    return mod.snapshot([head, *rows])


class AudioGraphTests(unittest.TestCase):
    def test_aggregate(self):
        header = b'S ID QUANT RATE WAIT BUSY W/Q B/Q ERR'
        row = b'R 42 256 48000 10us 5us 0.01 0.5 3 ignore'
        self.assertEqual(mod.aggregate([header, row, header]), (0, 0, 0, 0, 0))
        self.assertEqual(mod.aggregate([header, row, header, row]), (1, 1, 1, 3, 0))
        self.assertEqual(
            mod.aggregate([header, row.replace(b'0.5', b'1.1'), b'R 7 256 48000 10us 5us --- +++ ---']),
            (2, 2, 1, 3, 1),
        )
        self.assertEqual(mod.aggregate([header, row.replace(b'R ', b'S '), b'garbage']), (1, 0, 0, 0, 0))

    def test_snapshot(self):
        complete = frame(row(8, b"t"), row(30, b"T", b"1.0"), row(0, busy=b"+++"),
                         row(0, b"E"), row(300, b"S"), row(400, b"I"))
        self.assertEqual(complete, (6, 3, 3, 38, 1, 1, 1, 1, 2, 30, 2, 1))
        self.assertEqual(len(complete), len(mod.COUNTS))
        self.assertTrue(all(isinstance(n, int) for n in complete))
        self.assertEqual(frame(row(4, suffix=b'space string')), frame(row(4).replace(b'123456', b'1')))
        self.assertEqual(mod.snapshot([head, row(200), head, row(5)]), frame(row(5)))
        self.assertEqual(mod.snapshot([row(2)]), mod.UNAVAILABLE)
        self.assertEqual(mod.snapshot([head, b'R 1 256']), mod.UNAVAILABLE)
        self.assertEqual(mod.snapshot([head, b'broken', head, row(4)]), frame(row(4)))
        self.assertEqual(frame(row('---', busy=b'???'))[2:5], (0, 0, 0))
        self.assertTrue(frame(row(2**32))[2] == 0 and frame(row(2**32 - 1))[2] == 1)
        self.assertEqual(frame(row(0, busy=b'---'))[10:], (0, 0))

    def test_compare(self):
        idle, base, up, up2 = frame(row(3, b"I")), frame(row(0)), frame(row(32)), frame(row(400))
        cases = [
            (None, up, 10, 0, "no_baseline", 0),
            (idle, up, 10, 0, "activity_start", 0),
            (up, idle, 10, 2, "no_running", 0),
            (base, up, 10, 0, "single_rise", 1),
            (up, up2, 10, 1, "repeated_rise", 2),
            (up, up, 10, 1, "same_total", 0),
            (up, base, 10, 1, "lower_total", 0),
            (up, up2, 35, 1, "sample_gap", 0),
            (up, up2, -1, 1, "sample_gap", 0),
            (up, frame(row(400), row(4, b"I")), 10, 1, "counts_changed", 0),
            (up, frame(row(400, b"T")), 10, 1, "counts_changed", 0),
            (up, frame(row("---")), 10, 1, "partial_counter", 0),
            (frame(row("---")), up, 10, 1, "no_baseline", 0),
            (up, mod.UNAVAILABLE, 10, 1, "unavailable", 0),
            (mod.UNAVAILABLE, up, 10, 1, "no_baseline", 0),
            (up, frame(), 10, 1, "empty_frame", 0),
        ]
        for a, b, interval, streak, expected, new in cases:
            self.assertEqual(mod.compare(a, b, interval, streak), (expected, new), expected)
