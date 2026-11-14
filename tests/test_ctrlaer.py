"""Desktop tests: compiled output against an independent analytic model."""
import math
import os
import random
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'tools')]

import desktop  # noqa: E402,F401  (MicroPython stand-ins, before ctrlaer)
import ctrlaer as c  # noqa: E402
from expand import edges, channel, packets, kind, asm_pio_encode  # noqa: E402

CLKS = (125_000_000, 150_000_000)


def compile_edges(prog, n_pins=1, clk=125_000_000, freq=c.FREQ, use_ms=True):
    items, ticks = c._compile(prog, n_pins=n_pins, freq=freq, clk=clk, use_ms=use_ms)
    for a, b in packets(items):
        assert b + 6 >= 6
    e, end = edges(items)
    return e, end, ticks, items


def ideal(cmds, clk, freq=c.FREQ):
    """Ideal (time in ticks as float, level) changes of one channel, from first principles."""
    out, level, t = [], 0, 0.0

    def change(at, v):
        nonlocal level
        if v != level:
            out.append((at, v))
            level = v

    for cmd, ms in cmds:
        d = ms * clk / 1000
        if isinstance(cmd, int):
            if cmd in (0, 3):
                change(t, cmd & 1)
                t += d
                continue
            f, duty, phase, f2 = freq, .5, .5 if cmd == c.ON else 0, None
        else:
            f, duty, phase, f2, sweep_ms = cmd.key
        if f2 is None:
            p = clk / f
            k = -3
            # level at the command start
            x = (0 - phase) % 1
            change(t, 1 if x < duty else 0)
            while True:
                k += 1
                for off, v in ((phase, 1), (phase + duty, 0)):
                    at = t + (k + off) * p
                    if t < at < t + d:
                        change(at, v)
                if t + (k + phase) * p > t + d:
                    break
        else:
            n = max(1, round((f + f2) * sweep_ms / 1000))
            ts = n / (f + f2)

            def phase_at(x):  # cycles after x seconds, triangular sweep
                x %= 2 * ts
                a = (f2 - f) / ts
                if x <= ts:
                    return f * x + a * x * x / 2
                u = x - ts
                return (f + f2) * ts / 2 + f2 * u - a * u * u / 2

            change(t, 1)
            total = n
            cyc = 0
            while True:
                for target, v in ((cyc, 1), (cyc + duty, 0)):
                    k, frac = divmod(target, total)
                    lo, hi = 0.0, 2 * ts
                    for _ in range(80):
                        mid = (lo + hi) / 2
                        if phase_at(mid) < frac:
                            lo = mid
                        else:
                            hi = mid
                    at = t + (k * 2 * ts + hi) * clk
                    if t < at < t + d:
                        change(at, v)
                    elif at >= t + d:
                        break
                else:
                    cyc += 1
                    continue
                break
        t += d
    return out, t


class Basics(unittest.TestCase):
    def test_square_waves_match_ideal(self):
        rnd = random.Random(1)
        for clk in CLKS:
            for _ in range(60):
                f = rnd.choice([40_000, 108_050, 41_234.5, rnd.uniform(1_000, 2_000_000)])
                duty = rnd.choice([.5, .4, rnd.uniform(.05, .95)])
                phase = rnd.choice([0, .25, .5, rnd.random() * .99])
                ms = rnd.uniform(.05, 5)
                if clk / f * min(duty, 1 - duty) < 7:
                    continue
                cmds = [(c.square_wave(f, duty, phase), ms), (c.OFF, .01)]
                got, end, ticks, _ = compile_edges(cmds, clk=clk)
                exp, total = ideal(cmds, clk)
                self.assertLessEqual(abs(end - total), 1, (f, duty, phase, ms))  # durations resolve to 1 ns
                exp = [x for x in exp if round(x[0]) < end]
                tol = 1.01 + end * f / clk / 256  # frequency resolved to 1/2 tick per 128 cycles
                # pulses under 6 ticks at a command boundary are absorbed; all else must match
                self.assertLessEqual(len(exp) - len(got), 2, (f, duty, phase, ms, clk))
                crowded = [i and exp[i][0] - exp[i - 1][0] < 7 or i + 1 < len(exp) and exp[i + 1][0] - exp[i][0] < 7
                           for i in range(len(exp))]
                cut = ms * clk / 1000
                for tg, vg in got:  # a boundary edge may move by up to 5 ticks when a sliver is absorbed
                    if abs(tg - cut) <= tol + 6:
                        continue  # frequency rounding can move an edge across the command's end
                    self.assertTrue(any(abs(tg - te) <= tol + 5 * crowded[i] and vg == ve
                                        for i, (te, ve) in enumerate(exp) if abs(tg - te) < 50), (tg, f, duty, phase))
                gt = dict(got)
                for i, (te, ve) in enumerate(exp):
                    if not crowded[i] and 7 <= te <= end - 7:
                        self.assertTrue(any(gt.get(round(te) + d) == ve for d in range(-int(tol) - 1, int(tol) + 2)),
                                        (te, f, duty, phase))

    def test_legacy_on_starts_low_and_integer_states(self):
        got, end, _, _ = compile_edges([(c.ON, 1)], freq=40_000)
        self.assertEqual(got[0], (1563, 1))  # LOW for the first half-period, as on main
        got, _, _, _ = compile_edges([(c.PULSE01, 1)], freq=40_000)
        self.assertEqual(got[:2], [(0, 1), (1563, 0)])
        # two pins: pin 0 HIGH, pin 1 ON (bits: phase-1 levels low, phase-2 levels high)
        got, _, _, _ = compile_edges([(0b1101, 1)], n_pins=2, freq=40_000)
        self.assertEqual(channel(got, 0)[0], (0, 1))
        self.assertEqual(channel(got, 1)[0], (1563, 1))
        got, end, _, _ = compile_edges([(c.ON, 20000)], use_ms=False, freq=40_000)
        self.assertEqual(end, 20000 * 3125)  # periods of freq
        self.assertEqual(sum(1 for x in got if x[1]), 20000)

    def test_float_durations_do_not_drift(self):
        def pulses():
            for _ in range(2000):
                yield c.HIGH, .5
                yield c.LOW, .5
        _, end, _, _ = compile_edges(pulses())
        self.assertEqual(end, 2000 * 125_000)

        def a():
            for _ in range(3):
                yield c.HIGH, .1

        def b():
            yield c.HIGH, .3
        got, end, _, items = compile_edges(c.mux([a(), b()]), n_pins=2)
        self.assertEqual((got, end), ([(0, 3)], 37_500))

    def test_long_carriers(self):
        got, end, _, items = compile_edges([(c.square_wave(40_000), 20_000)])
        self.assertEqual(end, 2_500_000_000)
        self.assertEqual(sum(1 for x in got if x[1]), 800_000)
        self.assertLess(len(items), 5)

    def test_long_holds(self):
        got, end, _, _ = compile_edges([(c.HIGH, 60_000), (c.LOW, 1)])
        self.assertEqual(end, 60_001 * 125_000)
        self.assertEqual(got, [(0, 1), (60_000 * 125_000, 0)])

    def test_waits(self):
        got, end, _, items = compile_edges([(c.HIGH, .1), c.wait_for(6), (c.LOW, .1),
                                            c.wait_for(7, edge="falling"), c.wait_for(8, level=1)])
        codes = [a & 0xFFFF for a, b in packets(items) if kind(a) == 'wait']
        want = [(0, 6), (1, 6), (1, 7), (0, 7), (1, 8)]  # rising: LOW then HIGH; falling; level 1
        self.assertEqual(codes, [asm_pio_encode('wait(%d, gpio, %d)' % w, 0) for w in want])
        self.assertEqual(got, [(0, 1), (12_500 + 12, 0)])

    def test_tiny_commands_never_make_short_packets(self):
        rnd = random.Random(2)
        prog = [(rnd.choice([c.HIGH, c.LOW, c.square_wave(1e6)]), rnd.uniform(0, .0002)) for _ in range(2000)]
        _, end, ticks, items = compile_edges(prog)
        self.assertLessEqual(abs(end - ticks), 6)
        for a, b in packets(items):
            self.assertGreaterEqual(b + 6, 6)


class Mux(unittest.TestCase):
    def test_phase_continuity_across_splits(self):
        def a():
            yield c.square_wave(40_000, .3, .1), 7.37

        def b():
            for i in range(20):
                yield c.HIGH, .123 + .01 * i
                yield c.LOW, .2
        alone, _, _, _ = compile_edges([(c.square_wave(40_000, .3, .1), 7.37)])
        both, _, _, _ = compile_edges(c.mux([a(), b()]), n_pins=2)
        self.assertEqual(channel(both, 0), channel(alone, 0))

    def test_different_frequencies_stay_exact(self):
        rnd = random.Random(3)
        for clk in CLKS:
            for _ in range(10):
                fs = [rnd.uniform(20_000, 200_000) for _ in range(3)]
                progs = [[(c.square_wave(f), 3), (c.OFF, .5)] for f in fs]
                got, end, _, _ = compile_edges(c.mux([iter(p) for p in progs]), n_pins=3, clk=clk)
                for i, p in enumerate(progs):
                    exp, _ = ideal(p, clk)
                    ch = channel(got, i)
                    self.assertLessEqual(abs(len(ch) - len(exp)), 1)
                    for (tg, vg), (te, ve) in zip(ch, exp):
                        self.assertEqual(vg, ve)
                        # coinciding edges of different channels may be combined (< 6 ticks)
                        self.assertLess(abs(tg - te), 7 + te * 4e-6, (fs, i))

    def test_complementary_pair_with_dead_time(self):
        f, d, dead = 40_000, .4, 200e-9
        dt = dead * f

        def a():
            yield c.square_wave(f, d - dt, dt), 1

        def b():
            yield c.square_wave(f, 1 - d - dt, d + dt), 1
        got, _, _, _ = compile_edges(c.mux([a(), b()]), n_pins=2)
        self.assertNotIn(3, [lv for _, lv in got])  # never both HIGH
        lows = [t2 - t1 for (t1, l1), (t2, l2) in zip(got, got[1:]) if l1 == 0]
        self.assertTrue(all(x >= 24 for x in lows))  # 200 ns = 25 ticks, both LOW

    def test_wait_in_one_channel_pauses_all(self):
        def a():
            yield c.HIGH, 1
            yield c.wait_for(6)
            yield c.LOW, 1

        def b():
            yield c.square_wave(10_000), 2
        _, _, _, items = compile_edges(c.mux([a(), b()]), n_pins=2)
        codes = [kind(a) for a, b in packets(items)]
        self.assertEqual(codes.count('wait'), 2)

    def test_ended_channels_go_low_and_mux_ends_with_last(self):
        def a():
            yield c.HIGH, 1

        def b():
            yield c.HIGH, 3
        got, end, _, _ = compile_edges(c.mux([a(), b()]), n_pins=2)
        self.assertEqual(got, [(0, 3), (125_000, 2)])
        self.assertEqual(end, 375_000)


class Sweep(unittest.TestCase):
    def test_sweep_matches_ideal(self):
        for clk in CLKS:
            for f0, f1, sw, ms in ((90_000, 120_000, 2, 20), (120_000, 90_000, 2, 9.3),
                                   (90_001, 120_000, .7, 5), (50_000, 50_000, 1, 2)):
                cmds = [(c.sweep(f0, f1, sw), ms), (c.OFF, .01)]
                got, end, _, _ = compile_edges(cmds, clk=clk)
                exp, total = ideal(cmds, clk)
                exp = [x for x in exp if round(x[0]) < end]
                self.assertLessEqual(abs(len(got) - len(exp)), 1, (f0, f1, sw))
                worst = max(abs(tg - te) for (tg, _), (te, _) in zip(got, exp))
                self.assertLess(worst, 2.01, (f0, f1, sw, clk))

    def test_default_sweep_repeats_in_bounded_memory(self):
        _, end, _, items = compile_edges([(c.sweep(90_000, 120_000, 20), 2_000)])
        self.assertEqual(end, 250_000_000)
        self.assertLess(sum(len(i[0]) for i in {id(i[0]): i for i in items}.values()), 50_000)


class Fuzz(unittest.TestCase):
    def test_random_programs(self):
        rnd = random.Random(4)
        for trial in range(40):
            n = rnd.randint(1, 4)
            clk = rnd.choice(CLKS)
            progs = []
            for _ in range(n):
                p = []
                for _ in range(rnd.randint(1, 8)):
                    kind = rnd.random()
                    if kind < .3:
                        cmd = rnd.choice([c.HIGH, c.LOW])
                    elif kind < .5:
                        cmd = c.ON
                    else:
                        cmd = c.square_wave(rnd.choice([40_000, 100_000, rnd.uniform(5e3, 3e5)]),
                                            rnd.uniform(.2, .8), rnd.random() * .99)
                    p.append((cmd, rnd.choice([rnd.uniform(.01, 3), round(rnd.uniform(0, 3), 1)])))
                progs.append(p)
            got, end, ticks, _ = compile_edges(c.mux([iter(p) for p in progs]), n_pins=n, clk=clk)
            longest = max(sum(ms for _, ms in p) for p in progs)
            self.assertLessEqual(abs(end - round(longest * clk / 1000)), 6)
            for i, p in enumerate(progs):
                exp, _ = ideal(p, clk)
                exp = [x for x in exp if x[0] < end - 6]
                ch = [x for x in channel(got, i) if x[0] < end - 6]
                # edges within 6 ticks of another change may be combined or dropped
                matched = 0
                for te, ve in exp:
                    if any(abs(tg - te) < 7 + te * 4e-6 and vg == ve for tg, vg in ch):
                        matched += 1
                self.assertGreaterEqual(matched, len(exp) - sum(1 for _ in range(0)) - max(2, len(exp) // 200),
                                        (trial, i))


if __name__ == '__main__':
    unittest.main()
