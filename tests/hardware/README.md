# Hardware tests

These scripts run on any RP2040 or RP2350 board with MicroPython. They drive GP2–GP5
and sample those pads from sibling PIO state machines at one sample per clock tick, so
no wiring is needed. Copy the library and the helper, then run a script:

```sh
mpremote cp ctrlaer.py :/lib/ctrlaer.py + cp tests/hardware/harness.py :/lib/harness.py
mpremote cp -r path/to/rp2hw :/lib/     # the rp2hw package folder, if the board lacks it
mpremote run tests/hardware/smoke.py   # waveforms, edge for edge against the compiler
mpremote run tests/hardware/suite.py   # waits, start(), pauses, strict, block(), replay, stop, 0.5 API
mpremote run tests/hardware/perf.py    # timings and memory (a few minutes)
```

`suite.py` also checks a trigger across a GP0–GP6 jumper when it runs on the Tiny 2040
test board; set `JUMPER = True` to enable that check on another board with the jumper.

Results on 14 November 2026 (MicroPython 1.29.0; RP2040 at 125 MHz on a Pimoroni
Tiny 2040, RP2350 at 150 MHz on a Pimoroni Pico Plus 2):

| Script | RP2040 | RP2350 |
|---|---|---|
| `smoke.py` (14 checks) | all pass | all pass |
| `suite.py` (16 / 15 checks) | all pass | all pass |
| `perf.py` | see [performance](../../docs/performance.md) | see [performance](../../docs/performance.md) |

Desktop tests compare the compiler with an independent analytic model:
`python -m unittest discover -s tests`.
