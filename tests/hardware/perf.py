"""Performance measurements on the board. Copy ctrlaer.py (and harness.py) first.
Prints one line per measurement; nothing needs to be wired."""
import gc
import sys
import time
gc.collect()
_f0 = gc.mem_free()
_t0 = time.ticks_ms()
import ctrlaer as C  # noqa: E402
_t1 = time.ticks_ms()
gc.collect()
_f1 = gc.mem_free()
from harness import Capture, start_together, expected, compare, CLK  # noqa: E402

print(sys.implementation._machine, CLK)
print("import: %d ms, %d bytes" % (time.ticks_diff(_t1, _t0), _f0 - _f1))
gc.collect()
f = gc.mem_free()
ctl = C.CtrlAer(0, 2, 1, 40_000)
gc.collect()
print("controller: %d bytes" % (f - gc.mem_free()))


def stream_rate(name, make, freq=40_000):
    # Shortest command duration that streams for ~1 s without a pause.
    ctl.set_freq(freq)
    best = None
    for d in (2, 1, .7, .5, .4, .35, .3, .25, .2, .18, .15, .12, .1):
        gc.collect()
        n = int(1000 / d)
        ctl.run(make(d, 20))  # warm up: tables are built on first use
        ctl.block(5000)
        ctl.gaps = 0
        t = time.ticks_ms()
        ctl.run(make(d, n))
        ctl.block(5000)
        dt = time.ticks_diff(time.ticks_ms(), t)
        if ctl.gaps:
            break
        best = (d, dt)
    print("stream %-28s shortest command without pauses: %s ms (%d commands/s)" % (
        name, best and best[0], 1000 / best[0] if best else 0))


stream_rate("HIGH/LOW holds", lambda d, n: ((C.HIGH if i % 2 else C.LOW, d) for i in range(n)))
stream_rate("ON/OFF at 40 kHz", lambda d, n: ((C.ON if i % 2 else C.OFF, d) for i in range(n)))
stream_rate("ON/OFF at 108.05 kHz", lambda d, n: ((C.ON if i % 2 else C.OFF, d) for i in range(n)), C.FREQ)


def spare(us):  # the basic demo, with `us` of other Python work after every ON/OFF pair
    for i in range(500):
        yield C.ON, 1
        yield C.OFF, 1
        t = time.ticks_us()
        while time.ticks_diff(time.ticks_us(), t) < us:
            pass


ctl.set_freq(C.FREQ)
most = None
for us in (0, 200, 400, 600, 800, 1000, 1200, 1400):
    gc.collect()
    ctl.gaps = 0
    ctl.run(spare(us))
    ctl.block(5000)
    if ctl.gaps:
        break
    most = us
print("stream yield ON, 1; yield OFF, 1    no pauses with up to %s us of other work per pair (of 2000)" % most)
sq = C.square_wave(108_050, .4)
stream_rate("square_wave(108 kHz)/OFF", lambda d, n: ((sq if i % 2 else C.OFF, d) for i in range(n)))
ctl.close()


def prep(name, n_pins, make):
    gc.collect()
    f = gc.mem_free()
    c = C.CtrlAer(0, 2, n_pins)
    gc.collect()
    f = gc.mem_free()
    t = time.ticks_ms()
    p = c.prepare(make())
    dt = time.ticks_diff(time.ticks_ms(), t)
    gc.collect()
    print("prepare %-36s %5d ms, %6d bytes, %.0f ms of output" % (name, dt, f - gc.mem_free(), p.duration_ms))
    c.close()


prep("adiabatic: 10 x (sweep 2 ms legs 20 ms, OFF 100)", 1,
     lambda: [x for i in range(10) for x in ((C.sweep(90_000, 120_000, 2), 20), (C.OFF, 100))])
if gc.mem_free() > 300_000:  # needs ~140 KB: too much for an RP2040
    prep("20 ms-leg sweep for 10 s", 1, lambda: [(C.sweep(90_000, 120_000, 20), 10_000)])
prep("108.05 kHz for 20 s", 1, lambda: [(C.square_wave(108_050), 20_000)])
prep("1000 x (HIGH .5, LOW .5) stepper", 1, lambda: [(C.HIGH if i % 2 else C.LOW, .5) for i in range(2000)])
prep("mux 40 kHz + 41 kHz for 50 ms", 2,
     lambda: C.mux([iter([(C.square_wave(40_000), 50)]), iter([(C.square_wave(41_000), 50)])]))

# fastest sustained output from memory: short packets and fast carriers, checked tick by tick
for name, make in (("packets of 8-11 ticks", lambda: [(C.HIGH if i % 2 else C.LOW, (8 + i % 4) / CLK * 1000)
                                                     for i in range(400)]),
                   ("packets of 6-7 ticks", lambda: [(C.HIGH if i % 2 else C.LOW, (6 + i % 2) / CLK * 1000)
                                                    for i in range(400)]),
                   ("carrier at CLK/14", lambda: [(C.square_wave(CLK / 14), .1), (C.LOW, .01)]),
                   ("carrier at CLK/12", lambda: [(C.square_wave(CLK / 12), .1), (C.LOW, .01)])):
    gc.collect()
    exp, end = expected(make())
    c = C.CtrlAer(0, 2, 1)
    cap = Capture(1, 2, end // 32 + 64)
    c.run(c.prepare(make()), start=False)
    start_together(c, [cap])
    cap.wait()
    c.block(1000)
    got, n, _ = cap.edges(len(exp[0]) + 8)
    ok, msg, _ = compare(got, n, exp[0])
    print("max rate %-24s %s %s" % (name, "exact" if ok else "NOT exact", msg))
    cap.close()
    c.close()

# streaming soak: 30 s of bursts while the generator allocates, default and strict
for strict in (False, True):
    gc.collect()
    c = C.CtrlAer(0, 2, 1)
    junk = []

    def bursts():
        for i in range(750):
            junk.append(bytearray(64))  # make garbage for the collector
            if len(junk) > 200:
                junk.clear()
            yield C.square_wave(108_050), 20
            yield C.OFF, 20
    t = time.ticks_ms()
    try:
        c.run(bursts(), strict=strict)
        c.block(5000)
        res = "no pauses" if not c.gaps else "%d pauses" % c.gaps
    except C.UnderrunError:
        res = "UnderrunError"
    print("soak 30 s bursts with allocation, strict=%s: %s, %.1f s" % (strict, res, time.ticks_diff(time.ticks_ms(), t) / 1000))
    c.close()
