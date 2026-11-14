# Performance

Measured on 14 November 2026 with MicroPython 1.29.0, on an RP2040 at 125 MHz
(Pimoroni Tiny 2040) and an RP2350 at 150 MHz (Pimoroni Pico Plus 2). The scripts are
in `tests/hardware/` and run on any RP2040 or RP2350 board without extra wiring: the
board samples its own output pads at one sample per clock tick.

## Output timing

| | RP2040 | RP2350 |
|---|---|---|
| Timing resolution | 8 ns | 6.7 ns |
| Shortest interval between output changes | 6 ticks (48 ns) | 6 ticks (40 ns) |
| Fastest square wave, exact edge for edge | clock / 12 (10.4 MHz) | clock / 12 (12.5 MHz) |
| `wait_for()` input edge to output | 9 ticks (72 ns), no jitter | 9 ticks (60 ns), no jitter |
| `start()` skew, same PIO block | 0 | 0 |
| `start()` skew, different PIO blocks | ≤ 4 ticks | 0 |

Every waveform check compares the captured pads with the compiled program edge for
edge: square waves at 40 kHz, 108 kHz (40% duty), 1 MHz and clock/24 to clock/12, mixed-frequency
`mux()` programs, dead-time pairs, sweeps, and runs of 6–25-tick pulses. All pass
with zero mismatches on both chips.

Square-wave frequencies are exact when a whole number of cycles fits a whole number of
clock ticks within 128 cycles; otherwise the average frequency is within half a tick per
128 cycles (about 6 ppm at 100 kHz, 30 ppm at 1 MHz on an RP2040).

## Streaming with `run()`

Python compiles each command as the program runs. The shortest commands that streamed
for a second without any pause, each pair alternating:

| Commands | RP2040 | RP2350 |
|---|---|---|
| `HIGH`/`LOW` holds | 0.3–0.35 ms (about 3000 per second) | 0.15–0.18 ms (about 6000 per second) |
| `ON`/`OFF` or `square_wave()`/`OFF` | 0.7 ms | 0.4–0.5 ms |

The basic `yield ON, 1; yield OFF, 1` loop leaves Python free for 0.6 ms of every 2 ms
on an RP2040 and 1 ms on an RP2350: a generator can do that much other work per pair
without pausing the output.

These are command rates, not output frequencies: alternating 0.3 ms holds are a 1.7 kHz
square wave built one edge at a time in Python, while a single `square_wave()` command
plays up to clock / 12. A command's length does not matter: a 20-second square wave
costs the same as a 2 ms one.
For denser programs use `prepare()`, which plays any program exactly, down to 6-tick
intervals. A 30-second stream of 20 ms bursts, with the generator creating garbage for
the collector, ran with no pauses on both chips, with and without `strict=True`.

For comparison, CtrlAer 0.5 spent 60 µs (RP2040) or 36 µs (RP2350) per command, but
its only queue was the PIO's 8-word FIFO, 4 commands deep, so any Python delay longer
than those 4 commands silently stretched the output. CtrlAer now queues up to about 900
commands and counts any pause in `gaps`.

## Preparing programs

| Program | RP2040 | RP2350 |
|---|---|---|
| 108.05 kHz for 20 s | 73 ms, 6.8 KB | 40 ms, 6.8 KB |
| 10 × (sweep 90–120 kHz with 2 ms legs for 20 ms, OFF 100 ms) | 206 ms, 17.6 KB | 109 ms, 17.6 KB |
| 40 kHz and 41 kHz in a `mux()`, 50 ms | 83 ms, 7.2 KB | 69 ms, 7.9 KB |
| 2000 alternating 0.5 ms holds | 0.4 s, 16.7 KB | 0.2 s, 16.7 KB |
| Sweep with 20 ms legs, 10 s | needs ~160 KB | 1.3 s, 157 KB |

Sweeps store one up-and-down cycle, so their memory grows with `sweep_ms` × frequency.

## Resources

| | RP2040 | RP2350 |
|---|---|---|
| `import ctrlaer`, with the `rp2hw` modules it uses, compiled from source on the board | 1.6 s, 38 KB | 1.1 s, 46 KB |
| Each controller | 11.5 KB, 1 state machine, 2 DMA channels | 11.4 KB, same |

On RP2350 boards with PSRAM, CtrlAer keeps everything that DMA reads in SRAM: tables
in PSRAM cannot be read fast enough for megahertz output.
