# What's new in CtrlAer 0.6

Programs written for CtrlAer 0.5 run unchanged. Version 0.6 adds a few commands and
methods; everything else is the same generator-based language.

## New commands

```python
from ctrlaer import CtrlAer, OFF, mux, square_wave, sweep, wait_for

def shots():
    while True:
        yield wait_for(6)                                  # hardware trigger on GP6
        yield square_wave(108_050, duty=.4), 20            # any frequency, any duty
        yield sweep(90_000, 120_000, sweep_ms=2), 20       # triangular frequency sweep
        yield OFF, 100

controller = CtrlAer(sm_number=0, base_pin=0, n_pins=1)
controller.run(shots())
```

| Command | Meaning |
|---|---|
| `square_wave(freq, duty=0.5, phase=0)` | A square wave at its own frequency. `phase=.5` starts LOW, like `ON`. |
| `sweep(start_freq, stop_freq, sweep_ms, duty=0.5)` | Frequency moves linearly from start to stop in `sweep_ms`, back again, and repeats. |
| `wait_for(pin, edge="rising", level=None)` | Pause every output until an input changes (`"rising"`, `"falling"`) or has a level. Output resumes 9 system-clock ticks (60–72 ns) after the input edge. |

All commands work in `run()`, `mux()` and `prepare()`, and keep their phase when `mux()`
splits them. Channels of a `mux()` may use **different frequencies**; they stay
synchronised to the system clock.

Complementary outputs with dead time are two square waves: for duty `d` and dead time
`t` (as a fraction of the period), use `square_wave(f, d - t, t)` and
`square_wave(f, 1 - d - t, d + t)`.

## New methods

| Method | Use |
|---|---|
| `p = controller.prepare(prog)` then `controller.run(p)` | Compile a finite program once and replay it exactly, as often as needed, without Python in the timing path. Use it for programs too dense to stream. |
| `controller.run(prog, start=False)` and `a.start(b, c)` | Load several controllers, then start them on the same clock cycle. |
| `controller.run(prog, strict=True)` | If Python cannot keep up, the hardware sets the outputs LOW and `run()` raises `UnderrunError`, instead of pausing. |
| `controller.close()` | Stop and release the state machine and DMA channels. |
| `controller.gaps` | How many times the output paused because Python fell behind. |

## How it works now

The PIO state machine is fed by DMA, which repeats small tables of output changes: a
20-second square wave is one table of a few hundred bytes and costs no CPU time while
it plays. Python runs ahead of the output until the queue is full, up to about 900
commands (0.5 queued 4, in the PIO's FIFO), so ordinary Python work between `yield`s
no longer stretches the output. Call
`controller.block()` inside a generator when the next step must wait for the output to
catch up, for example before reading a sensor.

## Behaviour changes from 0.5

- Durations are exact to the system clock (8 ns at 125 MHz), not whole periods of
  `freq`. `yield ON, 2` at 40 kHz is still exactly 80 periods.
- `ON` and `PULSE10` start LOW for half a period, then go HIGH, as the 0.5 hardware
  did (the 0.5 reference page described this the other way round).
- `set_freq()` changes the frequency of `ON`, `PULSE01` and `PULSE10` commands queued
  after the call; on 0.5 it changed the whole PIO block immediately.
- `mux()` ends when its longest channel ends; channels that finish early stay LOW.
- Ctrl-C, an exception in the program, or `close()` while output is playing set the
  outputs LOW. A program that ends normally keeps its last levels, as before.
- CtrlAer takes every register address, bit and limit from the `rp2hw` package: copy `ctrlaer.py`
  and the `rp2hw` folder to the board.
- Each controller also uses two DMA channels and about 11 KB of RAM.
