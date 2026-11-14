# API reference

A program is a generator (or any iterable) of `(command, duration)` pairs, plus bare
`wait_for(...)` items. Durations are in milliseconds unless `run(..., use_ms=False)`.

## Commands

| Command | Output |
|---|---|
| `HIGH` (0b11) | Constant HIGH |
| `LOW`, `OFF` (0b00) | Constant LOW |
| `ON`, `PULSE10` (0b10) | Square wave at the controller's `freq`: LOW for half a period, then HIGH |
| `PULSE01` (0b01) | Square wave at `freq`: HIGH first, then LOW |
| `square_wave(freq, duty=0.5, phase=0)` | Square wave at `freq` Hz, HIGH for `duty` of each cycle; the first rising edge comes `phase` cycles after the start (0 ≤ phase < 1) |
| `sweep(start_freq, stop_freq, sweep_ms, duty=0.5)` | Square wave whose frequency moves linearly from `start_freq` to `stop_freq` in `sweep_ms`, back again, and repeats. `sweep_ms` is adjusted by less than one cycle so that the sweep repeats without a phase jump |
| `wait_for(pin, edge="rising", level=None)` | Yielded on its own: pause every output until the input `pin` goes LOW then HIGH (`"rising"`), HIGH then LOW (`"falling"`), or has `level` 0 or 1. Output resumes 9 system-clock ticks after the input changes |

With several pins and no `mux()`, a command is an integer with two bits per pin: bit
`i` is pin `i`'s level in the first half of each period and bit `n_pins + i` its level
in the second half (equal bits mean a constant level).

A square wave shorter than 6 system-clock ticks per half cycle, or output changes closer
than 6 ticks within one command, raise `ValueError` when the command is compiled.
Changes of different channels that fall within 6 ticks of each other are combined.

`FREQ` (108,050) is the default controller frequency. `always_on` is an endless `ON`
program and `inactive` an empty one, for use as `mux()` channels.

## mux(progs)

Combine one program per pin into a single program for neighbouring pins starting at the
controller's `base_pin`. Up to 16 channels; each may use its own commands and
frequencies, and keeps its own square-wave phase. A `wait_for` in any channel pauses
all channels. The combined program ends when the longest channel ends; channels that
end earlier stay LOW.

## CtrlAer(sm_number, base_pin, n_pins, freq=FREQ)

Controls `n_pins` neighbouring GPIOs from `base_pin` using PIO state machine
`sm_number` (0–7 on RP2040, 0–11 on RP2350; 0–3, 4–7 and 8–11 are PIO blocks 0, 1
and 2) and two DMA channels. The outputs start LOW.

### run(prog, block=True, use_ms=True, start=True, strict=False)

Play `prog`, a `mux()` or a prepared `Program`.

- Returns once every command has been compiled and queued; the output keeps playing.
  Python compiles ahead of the output until the queue is full: up to about 900
  commands, in batches of up to 32. Use `block()` to wait for the end, and inside the
  generator before anything that must happen at that point of the output, such as
  reading a sensor or switching another pin: otherwise it happens when Python reaches
  that point, which can be seconds early.
- `block=False` returns the unfinished iterator as soon as the queue is nearly full;
  pass it to `run()` again to continue. It returns `None` when the program is done.
- `use_ms=False`: durations are periods of `freq` instead of milliseconds.
- `start=False`: load the program (it must fit the queue, or be a `Program`) and wait
  for `start()`.
- When the program ends, the outputs keep their last levels. Ctrl-C or an exception
  inside the program stops them LOW and the exception propagates.
- If Python falls behind, the output pauses at its last level and continues with the
  next command; `controller.gaps` counts these pauses. With `strict=True` the hardware
  sets the outputs LOW as soon as it runs out of commands and `run()` raises
  `UnderrunError`.
- Calling `run()` again while earlier output is still playing continues seamlessly.

Fast generators start playing once about 20 ms of output is queued (or at the end of a
short program); a generator that waits between commands, such as `listen()` reading
input, is played as each command arrives. The first use of a new frequency, duty or sweep
builds its table (milliseconds; up to ~0.1 s for long sweeps), which can pause a stream
once; `prepare()` avoids this.

### prepare(prog, use_ms=True) → Program

Compile a finite program in advance. `run(program)` plays it exactly, without Python
in the timing path, as many times as needed. `program.duration_ms` is its length
excluding waits.

### start(*others)

Start this controller and `others`, all loaded with `run(..., start=False)`, on the same
clock cycle (same PIO block, or any blocks on RP2350; within a few cycles across RP2040
blocks).

### block(timeout_ms=None)

Wait until all queued output has played; the outputs keep their levels. Inside a
generator passed to `run()`, pauses the program until the output catches up. On timeout
(`OSError`) or Ctrl-C the outputs are stopped LOW.

### close()

Stop and release the state machine and DMA channels. Output still playing stops LOW;
finished output keeps its levels.

### Other methods and attributes

- `set_freq(freq)`: frequency of `ON`, `PULSE01` and `PULSE10` commands compiled from now on.
- `ticks(time)`: whole periods of `freq` in `time` milliseconds.
- `is_full()`: whether `run()` would wait for queue space. `is_empty()`: whether all
  queued output has played.
- `listen(io)`: play `state,duration` lines read from a stream such as `sys.stdin` until
  `END` or end of input, echoing each line once it is queued.
- `gaps`: number of pauses because Python fell behind. `sm`: the `StateMachine`.

## UnderrunError

Raised by `run(..., strict=True)` and `block()` when Python fell behind; the outputs
were already set LOW by the hardware.
