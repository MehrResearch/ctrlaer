"""Functional checks on the board: waits, synchronised start, slow generators, strict
mode, block() in a generator, replay, interruption and the original API.
Copy ctrlaer.py and harness.py to the board, then `mpremote run suite.py`.
GP2-GP5 are driven and sampled by the board itself; nothing needs to be wired. On a
board with GP0 jumpered to GP6, set JUMPER = True for a cross-pad trigger check."""
import gc
import io
import sys
import time
from machine import Pin
from rp2 import PIO, StateMachine, asm_pio
import ctrlaer as C
from harness import Capture, start_together, enable, compare, CLK

JUMPER = 'Tiny 2040' in sys.implementation._machine
RP2350 = 'RP2350' in sys.implementation._machine
results = []


def report(name, ok, msg=""):
    print("%s %-44s %s" % ("PASS" if ok else "FAIL", name, msg))
    results.append(ok)


@asm_pio(set_init=PIO.OUT_LOW, fifo_join=PIO.JOIN_TX)
def _pulse():  # alternately HIGH and LOW after each delay taken from the FIFO
    wrap_target()
    pull()
    mov(x, osr)
    label("a")
    jmp(x_dec, "a")
    set(pins, 1)
    pull()
    mov(x, osr)
    label("b")
    jmp(x_dec, "b")
    set(pins, 0)
    wrap()


def first(cap, level=1, before=None):
    got, n, _ = cap.edges(64)
    hits = [got[i] & 0x7fffffff for i in range(n) if got[i] >> 31 == level]
    if before is not None:
        hits = [t for t in hits if t < before]
        return hits[-1] if hits else None
    return hits[0] if hits else None


def trigger_case(name, prog, *delays, drive=3, sense=3, expect="rise"):
    gc.collect()
    ctl = C.CtrlAer(0, 2, 1)
    tp = Pin(drive, Pin.OUT, value=0)
    pulse = StateMachine(3, _pulse, freq=CLK, set_base=tp)
    for d in delays:
        pulse.put(d)
    caps = [Capture(1, 2, 4000), Capture(2, sense, 4000)]
    try:
        ctl.run(ctl.prepare(prog), start=False)
        start_together(ctl, caps, 3)  # with the trigger pulse generator
        for c in caps:
            c.wait()
        ctl.block(timeout_ms=1000)
        out = first(caps[0])
        trig = first(caps[1], 1 if expect == "rise" else 0, out)
        lat = None if out is None or trig is None else out - trig
        report(name, lat is not None and 8 <= lat <= 12, "output %s ticks after the trigger edge (%s ns)" % (
            lat, lat and lat * 1_000_000_000 // CLK))
        return lat
    finally:
        pulse.active(0)
        for c in caps:
            c.close()
        ctl.close()
        tp.init(Pin.IN)


print(sys.implementation._machine, CLK)

# --- hardware waits ---------------------------------------------------------------
trigger_case("wait_for rising edge", [(C.LOW, .01), C.wait_for(3), (C.HIGH, .05), (C.LOW, .01)], 5000, 4000)
trigger_case("wait_for falling edge", [(C.LOW, .01), C.wait_for(3, edge="falling"), (C.HIGH, .05), (C.LOW, .01)],
             3000, 6000, expect="fall")
trigger_case("wait_for level=1", [(C.LOW, .01), C.wait_for(3, level=1), (C.HIGH, .05), (C.LOW, .01)], 4000, 5000)
lat = trigger_case("rising edge needs LOW first: input HIGH at the wait",
                   [(C.LOW, .08), C.wait_for(3), (C.HIGH, .05), (C.LOW, .01)], 1000, 19000, 10000, 10 ** 8)
if JUMPER:
    trigger_case("wait_for across the GP0-GP6 jumper", [(C.LOW, .01), C.wait_for(6), (C.HIGH, .05), (C.LOW, .01)],
                 5000, 4000, drive=0, sense=6)

# --- synchronised start -----------------------------------------------------------
for name, smb in (("start() in one PIO block", 1), ("start() across PIO blocks", 4)):
    gc.collect()
    a, b = C.CtrlAer(0, 2, 1), C.CtrlAer(smb, 4, 1)
    caps = [Capture(2, 2, 2000, 4), Capture(3, 4, 2000, 4)]
    try:
        a.run([(C.square_wave(100_000), .2), (C.LOW, .01)], start=False)
        b.run([(C.square_wave(100_000), .2), (C.LOW, .01)], start=False)
        enable(caps[0].sm_id, caps[1].sm_id)  # captures free-run first
        a.start(b)
        for c in caps:
            c.wait()
        a.block(1000)
        b.block(1000)
        ea, eb = first(caps[0]), first(caps[1])
        skew = None if ea is None or eb is None else eb - ea
        report(name, skew is not None and abs(skew) <= (0 if smb < 4 or RP2350 else 8) + 3,
               "skew %s ticks (sampled every 4)" % skew)
    finally:
        for c in caps:
            c.close()
        a.close()
        b.close()

# --- run(start=False) waits for start(), however much is queued ---------------------
gc.collect()
ctl = C.CtrlAer(0, 2, 1)
try:
    ctl.run([(C.HIGH, 50), (C.LOW, 1)], start=False)
    time.sleep_ms(5)
    before = Pin(2).value()
    ctl.start()
    time.sleep_ms(5)
    after = Pin(2).value()
    ctl.block(1000)
    report("run(start=False) waits for start() (50 ms program)", before == 0 and after == 1,
           "pin %d before start(), %d after" % (before, after))
finally:
    ctl.close()

# --- slow generators --------------------------------------------------------------
gc.collect()
ctl = C.CtrlAer(0, 2, 1)
try:
    def slow():
        for i in range(5):
            yield C.HIGH, .5
            yield C.LOW, .5
            time.sleep_ms(20)  # far longer than the queued output
    ctl.run(slow())
    ctl.block(1000)
    report("slow generator pauses, then continues (default)", ctl.gaps >= 1, "pauses %d" % ctl.gaps)

    def slow2():
        for i in range(60):
            yield C.HIGH, .5
            yield C.LOW, .5
        time.sleep_ms(200)  # the queued output runs out while this sleeps
        yield C.LOW, 1
    try:
        ctl.run(slow2(), strict=True)
        ctl.block(1000)
        report("strict=True raises UnderrunError", False, "no error")
    except C.UnderrunError:
        report("strict=True raises UnderrunError and drives LOW", Pin(2).value() == 0)
finally:
    ctl.close()

# --- block() inside a generator ---------------------------------------------------
gc.collect()
ctl = C.CtrlAer(0, 2, 1)
cap = Capture(1, 2, 1500, 128)
try:
    enable(cap.sm_id)
    seen = []

    def measured():
        yield C.HIGH, 5
        ctl.block()  # output has finished the 5 ms HIGH when this returns
        seen.append(Pin(2).value())
        time.sleep_ms(3)
        yield C.LOW, 2
    t = time.ticks_us()
    ctl.run(measured())
    ctl.block(1000)
    dt = time.ticks_diff(time.ticks_us(), t)
    cap.wait()
    got, n, _ = cap.edges(16)
    high = (got[1] & 0x7fffffff) - (got[0] & 0x7fffffff) if n >= 2 else 0
    report("block() in a generator holds the level, then continues", seen == [1] and dt > 8000 and high > 5 * CLK // 1000,
           "pin during Python %s, HIGH lasted %.2f ms" % (seen, high / (CLK / 1000)))
finally:
    cap.close()
    ctl.close()

# --- replay -------------------------------------------------------------------------
gc.collect()
ctl = C.CtrlAer(0, 2, 1)
p = ctl.prepare([(C.sweep(90_000, 120_000, .5), 1), (C.LOW, .05)])
runs = []
for i in range(3):
    gc.collect()
    cap = Capture(1, 2, 1600, 4)
    ctl.run(p, start=False)
    start_together(ctl, [cap])
    cap.wait()
    ctl.block(1000)
    got, n, _ = cap.edges(500)
    runs.append(got[:n])
    cap.close()
ctl.close()
same = all(list(r) == list(runs[0]) for r in runs)
report("prepared program replays identically (3 runs)", same and len(runs[0]) > 200,
       "%d edges each; first edges %s" % (len(runs[0]), [r[0] & 0x7fffffff for r in runs]))

# --- interruption -------------------------------------------------------------------
gc.collect()
ctl = C.CtrlAer(0, 2, 1)
try:
    def failing():
        yield C.HIGH, 1
        yield C.HIGH, 1
        raise KeyError("experiment error")
    try:
        ctl.run(failing())
    except KeyError:
        pass
    report("an exception in the program stops the outputs LOW", Pin(2).value() == 0)
    ctl.run([(C.HIGH, 50)], block=True)
    time.sleep_ms(5)
    ctl.close()
    report("close() during output stops it LOW", Pin(2).value() == 0)
    ctl = C.CtrlAer(0, 2, 1)
    ctl.run([(C.HIGH, 1)])
    ctl.block()
    ctl.close()
    report("close() after the program keeps the last level", Pin(2).value() == 1)
finally:
    ctl.close()
    Pin(2, Pin.OUT, value=0)
    Pin(2, Pin.IN)

# --- the original API ----------------------------------------------------------------
gc.collect()
ctl = C.CtrlAer(0, 2, 1, freq=40_000)
cap = Capture(1, 2, 1250, 128)
try:
    enable(cap.sm_id)
    ctl.listen(io.StringIO("2,1\n0,1\n\n3,1\nEND\n2,5\n"))
    ctl.block(1000)
    ctl.run([(C.ON, 40)], use_ms=False)  # 40 periods of 40 kHz = 1 ms
    ctl.set_freq(20_000)
    ctl.run([(C.ON, 1), (C.LOW, .1)])
    ctl.block(1000)
    cap.wait()
    got, n, _ = cap.edges(400)
    rises = sum(1 for i in range(n) if got[i] >> 31)
    report("listen(), use_ms=False and set_freq()", rises == 40 + 1 + 40 + 20, "%d rising edges" % rises)
finally:
    cap.close()
    ctl.close()

print("ALL PASS" if all(results) else "FAILURES: %d" % results.count(False))
