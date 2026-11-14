"""CtrlAer 0.6 features in one place. GP0-GP3 are outputs; GP6 is a trigger input."""
from ctrlaer import CtrlAer, HIGH, OFF, ON, mux, square_wave, sweep, wait_for
from machine import Pin

Pin(6, Pin.IN, Pin.PULL_DOWN)  # on RP2350 boards prefer an external pull-down (erratum E9)


def drive():  # GP0: wait for a trigger, then a 108 kHz burst at 40% duty and a sweep
    for _ in range(5):
        yield wait_for(6)
        yield square_wave(108_050, duty=.4), 20
        yield sweep(90_000, 120_000, sweep_ms=2), 20
        yield OFF, 100


def camera():  # GP1: a 1 ms trigger 5 ms into every cycle (the wait in drive() pauses it too)
    for _ in range(5):
        yield OFF, 5
        yield HIGH, 1
        yield OFF, 134


a = CtrlAer(sm_number=0, base_pin=0, n_pins=2)
try:
    a.run(mux([drive(), camera()]))
    a.block()
finally:
    a.close()

# Two square waves of different frequencies, synchronised, on one controller
d = 200e-9 * 40_000  # 200 ns dead time, as a fraction of a 40 kHz period


def high_side():
    yield square_wave(40_000, duty=.4 - d, phase=d), 100


def low_side():
    yield square_wave(40_000, duty=.6 - d, phase=.4 + d), 100


def other():
    yield square_wave(41_000), 100


b = CtrlAer(sm_number=1, base_pin=0, n_pins=3)
try:
    p = b.prepare(mux([high_side(), low_side(), other()]))  # compile once ...
    for _ in range(3):
        b.run(p)  # ... and replay exactly
        b.block()
finally:
    b.close()

# Start two controllers on the same clock cycle
c1, c2 = CtrlAer(0, 0, 1), CtrlAer(1, 1, 1, freq=40_000)
try:
    c1.run([(square_wave(41_000), 2), (OFF, 1)], start=False)
    c2.run([(ON, 2), (OFF, 1)], start=False)
    c1.start(c2)
    c1.block()
    c2.block()
finally:
    c1.close()
    c2.close()
