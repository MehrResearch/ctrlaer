"""Tick-exact playback checks on the board: run with `mpremote run` after copying
harness.py and ctrlaer.py to the board. Output pads GP2.. are sampled by sibling
state machines; nothing needs to be wired."""
import gc
import sys
import ctrlaer as C
from harness import Capture, start_together, expected, compare, CLK

OUT = 2
MAXW = 3000 if CLK < 150_000_000 else 12000  # capture words per pin
results = []


def check(name, factory, n_pins=1, freq=C.FREQ, div=1, prepared=True):
    gc.collect()
    exp, end = expected(factory(), n_pins, freq)
    end += 0 if prepared else CLK // 8  # a stream starts once enough is queued
    while end // (32 * div) > MAXW:  # keep capture buffers within the board's memory
        div *= 2
    words = end // (32 * div) + 64
    ctl = C.CtrlAer(0, OUT, n_pins, freq)
    caps = [Capture(1 + i, OUT + i, words, div) for i in range(n_pins)]
    try:
        if prepared:
            ctl.run(ctl.prepare(factory()), start=False)
            start_together(ctl, caps)
        else:  # stream (strict: exact or an error): captures first, then the program starts itself
            start_together(ctl, caps)
            ctl.run(factory(), strict=True)
        for c in caps:
            c.wait()
        ctl.block(timeout_ms=2000)
        off, msgs, ok = None, [], prepared or not ctl.gaps
        for i, c in enumerate(caps):
            got, n, k = c.edges(len(exp[i]) + 8)
            good, msg, o = compare(got, n, exp[i], div - 1, off if prepared else None)
            off = o if off is None else off
            ok &= good
            msgs.append(msg)
    finally:
        for c in caps:
            c.close()
        ctl.close()
    if not prepared:
        msgs.append("pauses %d" % ctl.gaps)
    print("%s %-34s %s" % ("PASS" if ok else "FAIL", name, " | ".join(msgs)))
    results.append(ok)


def square(f, ms, duty=.5, phase=0):
    return lambda: [(C.square_wave(f, duty, phase), ms), (C.OFF, .05)]


def mux2(a, b):
    return lambda: C.mux([iter(a), iter(b)])


print(sys.implementation._machine, CLK)
check("40 kHz 2 ms", square(40_000, 2))
check("108.05 kHz duty .4 3 ms", square(108_050, 3, .4))
check("ON at 108.05 kHz 3 ms (legacy)", lambda: [(C.ON, 3), (C.OFF, .1)])
check("1 MHz 0.5 ms", square(1_000_000, .5))
check("CLK/24 0.2 ms", square(CLK / 24, .2))
check("holds 300 x 13-25 ticks", lambda: [(C.HIGH if i % 2 else C.LOW, (13 + i % 13) / CLK * 1000) for i in range(300)])
check("mux 40 kHz + 41 kHz", mux2([(C.square_wave(40_000), 2), (C.OFF, .05)],
                                  [(C.square_wave(41_000), 2), (C.OFF, .05)]), 2)
check("mux 108.05 kHz + 37.3 kHz duty .3", mux2([(C.square_wave(108_050), 2)],
                                                [(C.square_wave(37_300, .3, .2), 2)]), 2)
check("mux ON + staggered HIGH", mux2([(C.ON, 2), (C.OFF, 1)],
                                      [(C.LOW, .3), (C.HIGH, .7), (C.LOW, .2), (C.HIGH, 1.3)]), 2, 40_000)
check("complementary pair, 200 ns dead time", mux2([(C.square_wave(40_000, .4 - .008, .008), 1)],
                                                   [(C.square_wave(40_000, .6 - .008, .408), 1)]), 2)
check("sweep 90-120 kHz 2 ms legs 8 ms", lambda: [(C.sweep(90_000, 120_000, 2), 8), (C.OFF, .05)], div=4)
check("streamed: 12 x (ON 2, OFF 3)", lambda: [x for i in range(12) for x in ((C.ON, 2), (C.OFF, 3))],
      freq=40_000, prepared=False)
S = 1 if CLK >= 150_000_000 else 3  # segments long enough for this chip to stream
B = 8 // S
check("streamed: mux 40 kHz + 41 kHz bursts", mux2([x for i in range(B) for x in ((C.square_wave(40_000), 2 * S), (C.OFF, 3 * S))],
                                                [x for i in range(B) for x in ((C.square_wave(41_000), 3 * S), (C.OFF, 2 * S))]),
      2, prepared=False)
print("ALL PASS" if all(results) else "FAILURES: %d" % results.count(False))
