"""CtrlAer: precisely timed, synchronised digital signals from Python generators.

An experiment is a generator that yields `(command, duration)` pairs. The RP2040 or
RP2350 PIO hardware plays them with system-clock precision while Python carries on.
The compiler also runs on desktop Python (see tools/desktop.py), for previews and tests.
"""
import micropython
from array import array
from micropython import const
from rp2 import asm_pio_encode
from uctypes import addressof
try:
    from machine import Pin, mem32, freq as _sysclk
except ImportError:  # desktop Python (tools/desktop.py): compile and preview only
    Pin = None
if Pin:
    import gc
    from rp2 import PIO, StateMachine, DMA, asm_pio
    from time import ticks_ms, ticks_us, ticks_diff, ticks_add
    from rp2hw import dma as dreq
    from rp2hw.util import mask, offset, pack
    from rp2hw.dma import dma, DMA_FIELDS as _DMA, DMA_CHANNEL_FIELDS as DMA_CH, \
        DMA_CHANNEL_ALIAS1_FIELDS as DMA_CH_AL1, DMA_CTRL_FIELDS as _CT_F, DMA_SIZE_WORD as _WORD
    from rp2hw.pio import pios, PIO_REGS as _PIO, PIO_CTRL_FIELDS as PIO_CTRL, PIO_FDEBUG_FIELDS as PIO_FDEBUG
    from rp2hw.addressmap import SRAM_BASE, SRAM_END, REG_ALIAS_SET_BITS as _SET, REG_ALIAS_CLR_BITS as _CLR
    # A DMA descriptor is an image of a channel's registers up to CTRL_TRIG, written last.
    _RA, _WA, _TC, _CT = (offset(DMA_CH[k]) >> 2 for k in ('READ_ADDR', 'WRITE_ADDR', 'TRANS_COUNT', 'CTRL_TRIG'))
    _DW = _CT + 1
    _DB, _DRING = 4 * _DW, len(bin(4 * _DW)) - 3  # its bytes, and their log2 for a DMA ring
    _tc = DMA_CH['TRANS_COUNT']
    _MAXW = mask(_tc[1]['COUNT'] if type(_tc) is tuple else _tc) & -2  # longest transfer, in whole packets

__all__ = ('CtrlAer', 'UnderrunError', 'mux', 'square_wave', 'sweep', 'wait_for', 'always_on', 'inactive',
           'HIGH', 'LOW', 'ON', 'OFF', 'PULSE00', 'PULSE01', 'PULSE10', 'PULSE11', 'FREQ')

PULSE00 = const(0b00)
PULSE01 = const(0b01)
PULSE10 = const(0b10)
PULSE11 = const(0b11)
HIGH = PULSE11
LOW = PULSE00
ON = PULSE10
OFF = PULSE00
FREQ = const(108_050)
_MIN = const(6)           # PIO ticks per packet: the shortest interval between changes
_RING = const(512)        # largest table, in packets, that DMA repeats on its own


class _Wave:
    def __init__(self, *key):
        f, duty, phase, f2, ms = self.key = key
        if not (0 < f and 0 <= duty <= 1 and 0 <= phase < 1 and (f2 is None or 0 < f2 and 0 < ms)):
            raise ValueError("invalid square wave or sweep")


def square_wave(freq, duty=0.5, phase=0):
    """A square wave command: `yield square_wave(40_000, duty=.4), 2` plays 2 ms of it.

    `freq` is in hertz. `duty` is the HIGH fraction of each cycle. `phase` delays the
    first rising edge by that fraction of a cycle (0 <= phase < 1), so `phase=.5`
    starts LOW. A square wave keeps its phase when `mux()` splits it. For a
    complementary partner use `duty=1 - d, phase=d`; for dead time, shorten both
    duties and delay each phase by the dead time.
    """
    return _Wave(freq, duty, phase, None, None)


def sweep(start_freq, stop_freq, sweep_ms, duty=0.5):
    """A square wave whose frequency moves linearly from `start_freq` to `stop_freq`
    in `sweep_ms` milliseconds and back again, repeating for the command's duration.

    `sweep_ms` is adjusted by less than one cycle so that each up-and-down sweep holds
    a whole number of cycles and repeats without a phase jump.
    """
    return _Wave(start_freq, duty, 0, stop_freq, sweep_ms)


class wait_for:
    """`yield wait_for(pin)` pauses the outputs until an input changes.

    `edge` is `"rising"` (LOW then HIGH) or `"falling"`. With `level=0` or `level=1`
    the program continues as soon as the input has that level. The PIO hardware does
    the waiting: output resumes 9 system-clock ticks after the input changes. In
    `mux()`, a wait in any channel pauses every channel.
    """
    def __init__(self, pin, edge="rising", level=None):
        if not 0 <= pin < 32 or level not in (None, 0, 1) or edge not in ("rising", "falling"):
            raise ValueError("invalid wait_for")
        lo, hi = (_enc("wait(%d, gpio, %d)" % (v, pin)) for v in (0, 1))
        self.code = (hi if level else lo,) if level is not None else (lo, hi) if edge == "rising" else (hi, lo)


_encs = {}


def _enc(instr):  # a PIO instruction word, from MicroPython's assembler (slow: kept)
    w = _encs.get(instr)
    if w is None:
        w = _encs[instr] = asm_pio_encode(instr, 0)
    return w


def _mu(d):
    # A duration in integer millionths of its unit.
    if not 0 <= d < 1e15:
        raise ValueError("duration must be finite and non-negative")
    i = int(d)
    return i * 1_000_000 + round((d - i) * 1_000_000)


def _always_on():
    while True:
        yield ON, 1000


always_on, inactive = _always_on(), iter(())


def mux(progs):
    """Combine one program per output pin into a single synchronised program.

    The first program drives `base_pin`, the next `base_pin + 1`, and so on. The
    channels share one time origin; each keeps its own square-wave phase and may use
    its own frequency. A channel whose program has ended stays LOW until all end.
    """
    n = len(progs)
    if not 1 <= n <= 16:
        raise ValueError("mux needs 1 to 16 programs")
    its, cmd, start, end, live, t = [iter(p) for p in progs], [OFF] * n, [0] * n, [0] * n, [True] * n, 0
    while True:
        for i in range(n):
            while live[i] and end[i] == t:
                try:
                    c = next(its[i])
                except StopIteration:
                    live[i], cmd[i] = False, OFF
                    break
                if isinstance(c, wait_for):
                    yield c
                else:
                    cmd[i], start[i], end[i] = c[0], t, t + _mu(c[1])
        if True not in live:
            return
        t2 = min(end[i] for i in range(n) if live[i])
        yield cmd[:], [t - s for s in start], t2 - t
        t = t2


@micropython.viper
def _merge(st, out, end: int, flush: int) -> int:
    # Merge the edges of periodic channels in [0, end) into PIO packets.
    # st: channels, levels, pending start, packets, max packets, instruction; then
    # per channel: table address, edges, period, index, next edge time, pin bit.
    s = ptr32(st)
    o = ptr32(out)
    lv = s[1]
    ps = s[2]
    k = s[3]
    done = 0
    while k < s[4]:
        nt = end
        for c in range(s[0]):
            if s[10 + 6 * c] < nt:
                nt = s[10 + 6 * c]
        if nt >= end:
            done = 1
            break
        nl = lv
        for c in range(s[0]):
            b = 6 + 6 * c
            if s[b + 4] == nt:
                j = s[b + 3]
                t = ptr32(s[b])
                e = t[j]
                nl = (nl | s[b + 5]) ^ (s[b + 5] * (1 - (e & 1)))
                j += 1
                if j == s[b + 1]:
                    j = 0
                    s[b + 4] = nt + s[b + 2] - (e >> 1) + (t[0] >> 1)
                else:
                    s[b + 4] = nt + (t[j] >> 1) - (e >> 1)
                s[b + 3] = j
        if nl != lv:
            if nt - ps >= 6:
                o[2 * k] = (lv << 16) | s[5]
                o[2 * k + 1] = nt - ps - 6
                k += 1
                ps = nt
            lv = nl  # changes closer than 6 ticks are combined
    if done and flush:
        if end - ps >= 6:
            o[2 * k] = (lv << 16) | s[5]
            o[2 * k + 1] = end - ps - 6
            k += 1
            ps = end
        elif k > 0:
            o[2 * k - 1] = o[2 * k - 1] + end - ps
            ps = end
    s[1] = lv
    s[2] = ps
    s[3] = k
    return done


def _words(n):
    # DMA reads these words; on RP2350 boards with PSRAM keep them in fast SRAM.
    b = array('I', bytes(4 * n))
    if Pin and not SRAM_BASE <= addressof(b) < SRAM_END:
        gc.collect()
        b = array('I', bytes(4 * n))
    return b


def _count(a, base, n, x):
    # How many of the sorted a[base:base + n] are <= x.
    lo, hi = 0, n
    while lo < hi:
        m = (lo + hi) >> 1
        if a[base + m] > x:
            hi = m
        else:
            lo = m + 1
    return lo


class _Compiler:
    # Turns commands into packet batches and repeated table reads for a sink.
    def __init__(self, n, freq, clk, use_ms, sink, cache):
        self.n, self.freq, self.clk, self.sink, self.cache, self.ms = n, freq, clk, sink, cache, use_ms
        self.ins, self.mask, self.st = _enc("out(pins, %d)" % n), (1 << n) - 1, array('i', [0] * (6 + 6 * n))
        kd = 10 ** 9 if use_ms else round(freq * 1000) * 1000  # ticks per duration millionth: clk / kd
        g, r = clk, kd
        while r:
            g, r = r, g % r
        # Program time: e whole ticks plus f / k2 of a tick, rounded half up.
        self.kn2, self.k2, self.dur, self.memo = 2 * clk // g, 2 * kd // g, {}, {}
        self.e, self.f, self.carry = 0, kd // g, 0

    def step(self, q, r):
        # Advance program time by q + r / k2 ticks; return the next segment's first and last tick.
        s, e, f = self.e - self.carry, self.e + q, self.f + r
        if f >= self.k2:
            e, f = e + 1, f - self.k2
        self.e, self.f = e, f
        return s, e

    def ticks(self, d):  # a duration as (whole ticks, k2-ths of a tick)
        r = self.dur.get(d)
        if r is None:
            if len(self.dur) > 200:
                self.dur.clear()
            r = self.dur[d] = divmod(_mu(d) * self.kn2, self.k2)
        return r

    @micropython.native
    def feed(self, c):
        # The hot paths, with step() inline: constant levels (HIGH, LOW, a pin pattern) that
        # fit the open batch, and replays of a command compiled before with the same
        # duration and phase. Everything else goes to command().
        if type(c) is tuple and len(c) == 2:
            x, d = c
            q, r = self.dur.get(d) or self.ticks(d)
            s, e, f = self.e - self.carry, self.e + q, self.f + r
            if f >= self.k2:
                e, f = e + 1, f - self.k2
            if type(x) is int and x & self.mask == x >> self.n:
                sk = self.sink
                k = sk.k
                if 6 <= e - s < 1 << 31 and k < sk.cap:
                    self.e, self.f, self.carry = e, f, 0
                    i = sk.o + 2 * k
                    sk.v[i] = (x & self.mask) << 16 | self.ins
                    sk.v[i + 1] = e - s - 6
                    sk.k = k + 1
                    return
            elif type(x) is int or type(x) is _Wave:
                m = self.memo.get((x if type(x) is int else x.key, self.freq, self.carry, e - s))
                if m:
                    self.e, self.f = e, f
                    return self.play(m[0], m[1])
        self.command(c)

    def command(self, c):
        if type(c) is not tuple:  # wait_for
            self.flush()
            for w in c.code:
                self.sink.pk(w, 0)
            return
        if len(c) == 3:  # a mux() segment: channel commands, their ages, duration
            self.trim()
            if len(c[0]) > self.n:
                raise ValueError("more mux channels than pins")
            e, f, kn2, k2 = self.e, self.f, self.kn2, self.k2  # channels started a[i] millionths ago
            chs = [self.chan(x, e + (f - a * kn2) // k2) for x, a in zip(c[0], c[1])]
            return self.segment(chs, *self.step(*divmod(c[2] * kn2, k2)))
        x, d = c
        q, r = self.dur.get(d) or self.ticks(d)
        o, carry = self.e, self.carry
        s, e = self.step(q, r)
        if type(x) is int and x & self.mask == x >> self.n:  # constant levels
            return self.hold(x & self.mask, s, e)
        key = (x if type(x) is int else getattr(x, 'key', x), self.freq, carry, e - s)  # see feed()
        self.trim()
        if type(x) is int and 0 <= x < 1 << 2 * self.n:
            x = [x >> i & 1 | (x >> self.n + i & 1) << 1 for i in range(self.n)]
        elif type(x) is _Wave and self.n == 1:
            x = (x,)
        else:
            raise ValueError("command does not fit the controller's pins; use mux()")
        r = self.segment([self.chan(y, o) for y in x], s, e)
        if r:
            if len(self.memo) > 100:
                self.memo.clear()
            self.memo[key] = r

    def trim(self):
        if len(self.cache) > 100:
            self.cache.clear()

    def chan(self, c, origin):
        if type(c) is int and 0 <= c <= 3:
            if c == LOW or c == HIGH:
                return c & 1
            key = (self.freq, .5, .5 if c == ON else 0, None, None)
        elif type(c) is _Wave:
            key = c.key
        else:
            raise ValueError("not a CtrlAer command")
        r = self.cache.get(key)
        if r is None:
            r = self.cache[key] = self.table(*key)
        return r if type(r) is int else (r, origin)

    def table(self, f, duty, phase, f2, ms, T=0):
        # One channel's edges over a whole number of cycles (or over period T): pos << 1 | level.
        if duty in (0, 1):
            return int(duty)
        clk, e = self.clk, []
        if f2 is None:
            num, den, m, q = clk * 1000, round(f * 1000), 1, 1 << 16
            while not T and m < 128 and min(m * num % den, den - m * num % den) * 10 ** 6 > m * num:
                m *= 2
            m, T = (den * T // num, T) if T else (m, (2 * m * num + den) // (2 * den))
            for k in range(m):
                for x, v in ((phase, 1), (phase + duty, 0)):
                    e.append(((2 * (k * q + round(x * q)) * T + m * q) // (2 * m * q) % T) << 1 | v)
        else:
            f, f2 = float(f), float(f2)
            n = max(1, round((f + f2) * ms / 1000))
            T = round(2 * n / (f + f2) * clk)
            ts = T / 2 / clk
            a, h, ff, gg = (f2 - f) / ts, (f + f2) * ts / 2, f * f, f2 * f2
            for k in range(n):
                for p, v in ((k, 1), (k + duty, 0)):
                    u = p - h
                    x = 2 * p / (f + (ff + 2 * a * p) ** .5) if u <= 0 else ts + 2 * u / (
                        f2 + max(0, gg - 2 * a * u) ** .5)
                    e.append(round(x * clk) % T << 1 | v)
        i = 1  # edges come out in order, but wrapped around T at most once
        while i < len(e) and e[i - 1] < e[i]:
            i += 1
        e = e[i:] + e[:i]  # (MicroPython's sort is quadratic on sorted lists)
        gaps = [(e[i] >> 1) - (e[i - 1] >> 1) for i in range(1, len(e))] + [T - (e[-1] >> 1) + (e[0] >> 1)]
        if T >= 1 << 30 or min(gaps) < _MIN:
            raise ValueError("square wave too fast or too slow for this clock")
        return array('i', e), len(e), T, e[0] >> 1, (f, duty, phase, f2, ms)

    def hold(self, lv, s, e):
        self.carry = 0
        while e - s > 1 << 31:
            self.sink.pk(lv << 16 | self.ins, (1 << 31) - _MIN)
            s += 1 << 31
        if e - s < _MIN:
            self.carry = e - s
        else:
            self.sink.pk(lv << 16 | self.ins, e - s - _MIN)

    def segment(self, chs, s, e):
        lv, car = 0, []
        for i, c in enumerate(chs):
            if type(c) is int:
                lv |= c << i
            else:
                car.append((i, c[0], c[1]))
        if not car:
            return self.hold(lv, s, e)
        self.carry = 0
        if any(c[1][2] != car[0][1][2] for c in car):
            car = self.common(car)
        T, b = car[0][1][2], car[0][2] + car[0][1][3]
        if all(c[1][2] == T for c in car):  # one period: play a repeating merged table
            key = (T, lv, tuple((id(c[1][0]), (c[2] - b) % T, c[0]) for c in car))
            m = self.cache.get(key, 0)
            if m == 0:
                m = self.cache[key] = self.merged(car, lv, b, T)
            if m:
                k = (key, (s - b) % T, e - s)
                ops = self.cache.get(k) or self.cache.setdefault(k, self.periodic(m, (s - b) % T, e - s))
                self.play(m, ops)
                return m, ops
        if sum((e - s) // c[1][2] * c[1][1] + c[1][1] for c in car) < _RING:  # short: keep the packets
            k = (lv, e - s, tuple((id(c[1][0]), (s - c[2]) % c[1][2], c[0]) for c in car))
            m = self.cache.get(k)
            if m is None:
                sink, self.sink = self.sink, _List(_RING + 1)
                self.span(car, lv, s, e)
                w, self.sink = self.sink.v[:2 * self.sink.k], sink
                m = self.cache[k] = (_words(len(w)), 0, len(w), 0, self.carry)
                m[0][:] = w
            if m[2]:
                self.sink.table(m, (0, m[2], addressof(m[0])))
            self.carry = m[4]
            return
        self.span(car, lv, s, e)

    def play(self, m, ops):
        for op in ops[0]:
            if len(op) == 2:
                self.sink.pk(op[0], op[1])
            else:
                self.sink.table(m, op)
        self.carry = ops[1]

    def common(self, car):
        # Square waves of different frequencies realign every clk / gcd(frequencies). When
        # that is short, build their tables over it so that DMA repeats them as one table.
        g = 0
        for c in car:
            if c[1][4][3] is not None:
                return car
            b = round(c[1][4][0] * 1000)
            while b:
                g, b = b, g % b
        T = self.clk * 1000 // g
        if T * g != self.clk * 1000 or sum(round(c[1][4][0] * 1000) for c in car) // g > _RING // 2:
            return car
        out = []
        for i, r, o in car:
            k = r[4] + (T,)
            t = self.cache.get(k) or self.cache.setdefault(k, self.table(*k))
            out.append((i, t, o))
        return out

    def periodic(self, rec, s, n):
        # How to play [s, s + n) of a table whose entry 0 starts at 0 (mod T): a partial
        # first packet, a run of whole entries (DMA wraps the table), a partial last one.
        w, base, L, ring, starts, T = rec
        E, e, ops = L // 2, s + n, []

        def at(g):
            return g // E * T + starts[g % E]

        def word(g):
            return w[base + 2 * (g % E)]
        i = s // T * E + _count(starts, 0, E, s % T - 1)
        j = e // T * E + _count(starts, 0, E, e % T) - 1
        if 0 < at(i) - s < _MIN:
            i += 1
        if j < i:
            return ([(word(i - 1), n - _MIN)], 0) if n >= _MIN else ([], n)
        if e - at(j) < _MIN and j > i:
            j -= 1
        if at(i) > s:
            ops.append((word(i - 1), at(i) - s - _MIN))
        a, k = 2 * (i % E), 2 * (j - i)
        while k:
            c = k if ring else min(k, L - a)
            ops.append((a, c, addressof(w) + 4 * (base + a)))  # (word, words, its address)
            a, k = (a + c) % L, k - c
        if e - at(j) < _MIN:
            return ops, e - at(j)
        ops.append((word(j), e - at(j) - _MIN))
        return ops, 0

    def span(self, car, lv, a, b):
        # Merge channels of different periods edge by edge into packets.
        st = self.st
        st[0], st[2], st[5] = len(car), 0, self.ins
        for c, (i, (tb, n, T, z, _), o) in enumerate(car):
            p = (a - o) % T
            j = _count(tb, 0, n, p << 1 | 1)
            lv = lv & ~(1 << i) | (tb[j - 1 if j else n - 1] & 1) << i
            for x, v in enumerate((addressof(tb), n, T, j % n, (tb[j] >> 1) - p if j < n else T - p + z, 1 << i)):
                st[6 + 6 * c + x] = v
        st[1] = lv
        while True:
            w = min(b - a, 1 << 30)
            while True:
                buf, st[3], cap = self.sink.buf()
                st[4] = cap - 1
                done = _merge(st, buf, w, w == b - a)
                self.sink.k = st[3]
                if done:
                    break
                self.sink.commit()
            if w == b - a:
                self.carry = w - st[2]
                return
            a += w
            for x in [2] + [10 + 6 * c for c in range(st[0])]:
                st[x] -= w

    def merged(self, car, lv, b, T):
        # Packets for one period of these channels; small tables are padded to a power of
        # two and aligned so that DMA repeats them by itself.
        sink, self.sink = self.sink, _List(2 + sum(c[1][1] for c in car))
        self.span(car, lv, b, b + T)
        w, e, self.sink = self.sink.v, self.sink.k, sink
        if self.carry:
            return None
        n, r, off, j = 2, 3, 0, 0
        while n < e:
            n *= 2
        if n <= _RING:
            buf = _words(4 * n)
            off = j = (-addressof(buf) % (8 * n)) // 4 if Pin else 0
            for i in range(e):  # split long packets until there are n
                x, d = w[2 * i], w[2 * i + 1] + _MIN
                if (j - off) // 2 + e - i < n and d >= 2 * _MIN:
                    buf[j], buf[j + 1], j, d = x, d // 2 - _MIN, j + 2, d - d // 2
                buf[j], buf[j + 1], j = x, d - _MIN, j + 2
            while 1 << r < 8 * n:
                r += 1
        if j - off != 2 * n:
            buf, off, n, r = w, 0, e, 0
        starts, t = array('i', bytes(4 * n)), 0
        for i in range(n):
            starts[i], t = t, t + buf[off + 2 * i + 1] + _MIN
        return buf, off, 2 * n, r, starts, T

    def flush(self):
        if self.carry:
            self.sink.extend(self.carry)
            self.carry = 0


class _Sink:
    # Packets go to self.v from word self.o, up to self.cap of them.
    def pk(self, a, b):
        k = self.k
        if k == self.cap:
            self.commit()
            k = 0
        i = self.o + 2 * k
        self.v[i] = a
        self.v[i + 1] = b
        self.k = k + 1

    def extend(self, d):
        if self.k:
            self.v[self.o + 2 * self.k - 1] += d


class _List(_Sink):
    # A whole program in memory: packet batches and table reads.
    def __init__(self, cap=256):
        self.items, self.cap, self.k, self.o, self.v = [], cap, 0, 0, _words(2 * cap)

    def buf(self):
        return self.v, self.k, self.cap

    def commit(self):
        if self.k:
            b = _words(2 * self.k)
            b[:] = self.v[:2 * self.k]
            self.items.append((b, 0, 0, 2 * self.k, 0))
            self.k = 0

    def table(self, rec, op):  # op: (first word, words, address)
        self.commit()
        self.items.append((rec[0], rec[1], op[0], op[1], rec[3]))


def _compile(prog, n_pins=1, freq=FREQ, clk=125_000_000, use_ms=True, cache=None):
    # Compile a finite program on any Python: ([(words, base, start, count, ring)], ticks).
    c = _Compiler(n_pins, freq, clk, use_ms, _List(), {} if cache is None else cache)
    for x in prog:
        c.feed(x)
    c.flush()
    c.sink.commit()
    return c.sink.items, c.e - c.carry


class UnderrunError(RuntimeError):
    """With `run(..., strict=True)`, Python fell behind; the hardware set the outputs LOW."""


@micropython.viper
def _put(d, i: int, a: int, w: int, n: int, c: int, h: int, strict: int) -> int:
    # Write descriptor slot i. h is CtrlAer._h: the word positions of READ_ADDR, WRITE_ADDR,
    # TRANS_COUNT and CTRL_TRIG; the control channel's READ_ADDR register, the data
    # channel's CTRL_TRIG and TRANS_COUNT registers, and the EN bit; the control channel's
    # CTRL_TRIG register and the BUSY bit; the ring's address, slots and log2 slot bytes.
    # A stop slot read half-written only stops the DMA (zero count or null trigger), except a strict
    # fail-safe: refuse while the control channel points at the slot and the data channel
    # has under 16 words left.
    p, q = ptr32(d), ptr32(h)
    if strict and ptr32(q[4])[0] == int(p) + 4 * i and ptr32(q[5])[0] & q[7] and ptr32(q[6])[0] < 16:
        return 0
    t = i + q[3]
    p[t] = 0
    p[i + q[0]] = a
    p[i + q[1]] = w
    p[i + q[2]] = n
    p[t] = c
    return 1


@micropython.viper
def _dma(h, w: int) -> int:
    # The DMA chain's progress through the ring, whose newest slot is w - 1: the slots the
    # control channel has read (w + 1 once it has read the stop slot), times two, plus one
    # if both channels have stopped (and the control pointer did not move meanwhile).
    q = ptr32(h)
    c = ptr32(q[4])
    d = ptr32(q[5])
    b = q[9]
    n = q[11]
    a = c[0]
    idle = 0 if d[0] & b or ptr32(q[8])[0] & b or c[0] != a or d[0] & b else 1
    s = (a - q[10]) >> q[12]  # the slot it reads next; slot n jumps back to 0
    if s >= n:
        s = 0
    lag = (w - s + n) % n
    return (w + 1 if lag == n - 1 else w - lag) << 1 | idle


class _Ring(_Sink):
    # Streaming queue: N descriptor slots, each with an S-word packet area, then a
    # slot that loops the control channel back. The slot after the newest always
    # stops the output: where it is, or (strict) after driving the pins LOW.
    def __init__(self, ctl, N=32, S=64):
        self.c, self.N, self.S, self.k, self.strict = ctl, N, S, 0, False
        self.d, self.p, self.h = _words(_DW * N + _DW), _words(N * S), addressof(ctl._h)
        self.v = self.p
        self.mv, self.cap = [memoryview(self.p)[i * S:i * S + S] for i in range(N)], S // 2
        self.ref, self.safe = [None] * N, array('I', [_enc("mov(pins, null)"), 0])
        self.da, self.back, self.sa = addressof(self.d), array('I', [addressof(self.d)]), addressof(self.safe)
        self.sw = ((0, 0, 0), (self.sa, 2, ctl._safe))  # a stop slot's address, count, control (strict: LOW)
        ctl._h[10], ctl._h[11] = self.da, N
        _put(self.d, _DW * N, addressof(self.back), ctl._cregs, 1, ctl._jump, self.h, 0)
        self.reset()

    def reset(self):
        self.w = self.rd = self.rk = self.k = self.o = self.p0 = 0
        self.live = self.held = False
        self.end = [0] * self.N  # the tick at which each slot's output ends
        self.stop(0)

    def slot(self, w, a, n, ctrl):
        while not _put(self.d, _DW * (w % self.N), a, self.c._txf, n, ctrl, self.h, self.strict):
            pass  # the DMA is about to read this fail-safe: let it act first

    def stop(self, w):
        self.slot(w, *self.sw[self.strict])

    def r(self):  # slots the control channel has read
        self.rk = _dma(self.h, self.w) >> 1 if self.live else self.rd
        return self.rk

    def buf(self):
        return self.mv[self.w % self.N], self.k, self.cap

    def due(self):  # when the committed output runs out, in ticks_us() time (at most ~4 s ahead)
        q = self.end[(self.w - 1) % self.N] - self.p0
        self.ue = ticks_add(self.u0, (q if q < 1 << 29 else 1 << 29) // self.c._tpu)

    def packets(self):  # the read of the open batch: (address, words, ring size, reference)
        return addressof(self.p) + 4 * self.o, 2 * self.k, 0, None

    def commit(self):
        if self.k:
            self.put(self.packets())

    def table(self, rec, op):  # op: (first word, words, address)
        rs = [self.packets()] if self.k else []
        a, n, x = op
        while n > _MAXW:  # one read per descriptor, split at the DMA's longest transfer
            rs.append((x, _MAXW, rec[3], rec))
            a, n = (a + _MAXW) % rec[2], n - _MAXW
            x = addressof(rec[0]) + 4 * (rec[1] + a)
        rs.append((x, n, rec[3], rec))
        self.put(*rs)

    def resume(self):
        # The DMA stopped short of the newest command (Python was behind, or a stop slot
        # was read while being replaced): restart the control channel at that slot.
        c = self.c
        if not self.live or c._prog is not None:
            return
        r = _dma(self.h, self.w)
        if r & 1 and r >> 1 <= self.w:
            r >>= 1
            c.gaps += not self.held and mem32[c._fdebug] & c._stall > 0  # the output had stalled
            mem32[c._fdebug], self.rd = c._stall, r - 1
            self.u0, self.p0 = ticks_us(), self.end[(r - 2) % self.N]
            mem32[c._cregs] = self.da + _DB * ((r - 1) % self.N)
            mem32[c._multi] = 1 << c._C.channel
            self.due()

    def wait(self, m=1):  # until there is room for m more slots
        c = self.c
        while self.w + m - 1 - self.r() > self.N - 3:
            self.resume()
            if not self.live:
                if not c._auto:
                    raise ValueError("program too long to queue before start(); use prepare()")
                c._go()
            c._check()
            if ticks_diff(ticks_ms(), c._gct) > 100 and self.end[(self.w - 1) % self.N] - self.end[
                    (self.r() - 1) % self.N] > c._gcq:  # collect garbage while plenty is queued
                t = ticks_ms()
                gc.collect()
                c._gct = ticks_ms()
                c._gcq = max(c._gcq, 3 * ticks_diff(c._gct, t) * (c.clk // 1000))

    def put(self, *rs):
        # Queue DMA reads (address, words, ring size, reference) and hand them over at once:
        # first the stop slot after them, then the reads from last to first.
        c, w, N = self.c, self.w, self.N
        m = len(rs)
        if self.strict:
            c._check()
        if w + m - 1 - self.rk > N - 3 and w + m - 1 - self.r() > N - 3:  # (rk: r() when last read)
            self.wait(m)
        tick = c._comp.e
        if tick >> 29:  # move the time origin back: small integers are much faster
            c._comp.e, self.p0, self.end, tick = 0, self.p0 - tick, [x - tick for x in self.end], 0
        d, h, s = self.d, self.h, self.strict
        txf, x = c._txf, self.sw[s]
        while not _put(d, _DW * ((w + m) % N), x[0], txf, x[1], x[2], h, s):
            pass  # (strict) the DMA is about to read this fail-safe: let it act first
        for i in range(m - 1, -1, -1):
            a, n, ring, ref = rs[i]
            j = (w + i) % N
            while not _put(d, _DW * j, a, txf, n, c._dc[ring], h, s):
                pass
            self.ref[j], self.end[j] = ref, tick
        self.w, self.k, self.o = w + m, 0, (w + m) % N * self.S
        if self.live:
            self.due()
        self.resume()
        self.held = False
        if not self.live and c._auto and self.strict and (self.w - self.rd > N - 4 or tick - self.end[
                self.rd % N] > c._lead):  # strict: start once ~20 ms is queued
            c._go()

    def hold(self):
        self.commit()
        self.wait()
        self.slot(self.w, 0, 0, 0)  # null trigger: stop, leaving the outputs as they are
        self.held = True


class Program:
    """A program compiled in advance by `CtrlAer.prepare()`; play it with `run()`.

    Playing it again repeats exactly the same output. `duration_ms` excludes waits.
    """
    def __init__(self, ctl, items, ticks):
        self.items, self.ctl, self.duration_ms, reads = items, ctl, ticks * 1000 / ctl.clk, []
        for words, base, a, n, ring in items:
            while n:  # split at the DMA's longest transfer
                c = min(n, _MAXW)
                reads.append((addressof(words) + 4 * (base + a), c, ctl._dc[ring]))
                a, n = (a + c) % (1 << ring >> 2) if ring else a + c, n - c
        self.desc = d = _words(_DW * len(reads) + _DW)  # ends with a null descriptor: stop
        for i, (a, n, c) in enumerate(reads):
            _put(d, _DW * i, a, ctl._txf, n, c, addressof(ctl._h), 0)


_engines, _users = {}, {}


class CtrlAer:
    """Drive `n_pins` neighbouring GPIOs from `base_pin` with PIO state machine `sm_number`.

    `freq` is the square-wave frequency of `ON`, `PULSE01` and `PULSE10` commands.
    Each controller uses one state machine (0-7 on RP2040, 0-11 on RP2350) and two
    DMA channels. The outputs start LOW.
    """
    def __init__(self, sm_number, base_pin, n_pins, freq=FREQ):
        if Pin is None:
            raise RuntimeError("CtrlAer needs MicroPython on an RP2040 or RP2350")
        if not 1 <= n_pins <= 16 or not 0 <= base_pin <= 30 - n_pins or sm_number in _users:
            raise ValueError("invalid pins, or state machine already in use")
        if n_pins not in _engines:
            @asm_pio(out_init=(PIO.OUT_LOW,) * n_pins, out_shiftdir=PIO.SHIFT_RIGHT, fifo_join=PIO.JOIN_TX)
            def packets():
                wrap_target()
                pull()
                out(exec, 16)  # set the pins, or wait for an input
                pull()
                mov(x, osr)
                label("delay")
                jmp(x_dec, "delay")
                wrap()
            _engines[n_pins] = packets
        self.n_pins, self._freq, self.base_pin, self.clk = n_pins, freq, base_pin, _sysclk()
        self.sm = StateMachine(sm_number, _engines[n_pins], freq=self.clk, out_base=Pin(base_pin))
        _users[sm_number], self._id = self, sm_number
        self._blk, i = divmod(sm_number, _PIO['SM'][1])  # PIO block, and state machine within it
        pio, self._smr, self._smb = pios[self._blk], pios[self._blk].SM[i], 1 << i
        self._ctrl, self._fdebug, self._txf = addressof(pio.CTRL), addressof(pio.FDEBUG), addressof(pio.TXF) + 4 * i
        self._en = pack(PIO_CTRL, SM_ENABLE=1 << i, CLKDIV_RESTART=1 << i)  # enable, restarting the divider
        self._smoff = pack(PIO_CTRL, SM_ENABLE=1 << i)
        stall = mask(PIO_FDEBUG['TXSTALL'])
        self._stall = (stall & -stall) << i
        self._flags = pack(PIO_FDEBUG, TXSTALL=1 << i, TXOVER=1 << i, RXUNDER=1 << i, RXSTALL=1 << i)
        self._pc0, self._D, self._C = self._smr.ADDR, DMA(), DMA()
        D, C = self._D, self._C
        cr, dr = dma.CH[C.channel], dma.CH[D.channel]
        reg = lambda ch, k: addressof(ch) + offset(DMA_CH[k])  # noqa: E731
        al1 = lambda ch: addressof(ch.ALIAS1) + offset(DMA_CH_AL1['CTRL'])  # noqa: E731
        self._cregs, self._dregs, self._dbase = reg(cr, 'READ_ADDR'), reg(dr, 'READ_ADDR'), addressof(dr)
        self._cwr, self._ccnt, self._cal1 = reg(cr, 'WRITE_ADDR'), reg(cr, 'TRANS_COUNT'), al1(cr)
        self._multi = addressof(dma) + offset(_DMA['MULTI_CHAN_TRIGGER'])
        self._busy, self._eb = mask(_CT_F['BUSY']), mask(_CT_F['EN'])
        self._cctl, self._dctl, self._dal1 = reg(cr, 'CTRL_TRIG'), reg(dr, 'CTRL_TRIG'), al1(dr)
        self._abort = addressof(dma) + offset(_DMA['CHAN_ABORT'])
        self._h = array('I', [_RA, _WA, _TC, _CT, self._cregs, self._dctl, reg(dr, 'TRANS_COUNT'), self._eb,
                              self._cctl, self._busy, 0, 0, _DRING])  # see _put
        q, rs = getattr(dreq, 'DREQ_PIO%d_TX%d' % (self._blk, i)), mask(_CT_F['RING_SIZE'])  # this SM's DMA request
        self._dc = [D.pack_ctrl(size=_WORD, inc_write=False, ring_size=r, treq_sel=q, chain_to=C.channel,
                                irq_quiet=True, high_pri=True) for r in range(rs // (rs & -rs) + 1)]  # per ring size
        self._safe = D.pack_ctrl(size=_WORD, inc_write=False, treq_sel=q, chain_to=D.channel, irq_quiet=True)
        self._jump = D.pack_ctrl(size=_WORD, inc_read=False, inc_write=False, chain_to=C.channel, irq_quiet=True)
        self._cctrl = C.pack_ctrl(size=_WORD, ring_sel=True, ring_size=_DRING, chain_to=C.channel, irq_quiet=True)
        C.config(read=0, write=self._dbase, count=_DW, ctrl=self._cctrl & ~self._eb)
        self._lead, self._gcq, self._gct, self._auto, self.gaps = self.clk // 50, self.clk // 20, 0, True, 0
        self._tpu = self.clk // 1_000_000
        self._cache, self._comp, self._prog, self._ring = {}, None, None, _Ring(self)

    def _go(self, enable=True):
        R = self._ring
        if not enable:
            mem32[self._ctrl | _CLR] = self._smoff  # hold the state machine until start()
        if self._prog is None:
            mem32[self._cregs] = R.da + _DB * (R.rd % R.N)
        mem32[self._cwr], mem32[self._ccnt] = self._dbase, _DW  # the write ring may be mid-way after an abort
        mem32[self._cal1] = self._cctrl
        mem32[self._multi] = 1 << self._C.channel
        t = ticks_ms()
        while self.sm.tx_fifo() < 8 and (self._C.active() or self._D.active()) and ticks_diff(ticks_ms(), t) < 5:
            pass
        mem32[self._fdebug] = self._stall  # clear the stall flag once data is waiting
        if enable:
            mem32[self._ctrl | _SET] = self._en
        R.live, R.u0, R.p0 = True, ticks_us(), R.end[(R.rd - 1) % R.N]
        R.due()

    def _idle(self):  # the DMA chain has stopped
        return _dma(self._h, 0) & 1

    def _check(self):
        R = self._ring
        if R.strict and R.live and mem32[self._dregs] == R.sa + 8 and not self._D.active():
            self._stop(True)
            raise UnderrunError("commands did not arrive in time; outputs set LOW")

    def _stop(self, low):
        # The state machine, then both DMA channels: clear EN without a trigger, then abort.
        mem32[self._ctrl | _CLR] = self._smoff
        mem32[self._cal1], mem32[self._dal1] = mem32[self._cctl] & ~self._eb, mem32[self._dctl] & ~self._eb
        mem32[self._abort] = 1 << self._C.channel | 1 << self._D.channel
        while mem32[self._abort]:
            pass
        if low:  # empty the FIFO, back to the program start, outputs LOW
            self.sm.init(_engines[self.n_pins], freq=self.clk, out_base=Pin(self.base_pin))
        mem32[self._fdebug] = self._flags
        self._ring.reset()
        self._comp = self._prog = None

    def run(self, prog, block=True, use_ms=True, start=True, strict=False):
        """Play a generator of `(command, duration)` pairs, a `mux()`, or a prepared `Program`.

        Durations are milliseconds, or periods of `freq` with `use_ms=False`. Python
        compiles ahead of the output until the queue is full (up to about 900 commands);
        call `controller.block()` inside the generator to let the output catch up first.
        `run()` returns once every command is queued. With `block=False` it returns the
        unfinished iterator as soon as the queue is nearly full; pass it to `run()` again
        to continue. With `start=False` nothing plays until `start()`. When the program
        ends the outputs keep their last levels; Ctrl-C or an error stops them LOW.

        If Python falls behind, the output pauses at its last level and continues with
        the next command, as on earlier CtrlAer versions; `controller.gaps` counts these
        pauses. With `strict=True` the hardware instead sets the outputs LOW the moment
        it runs out, and `run()` raises `UnderrunError`. Prepared programs never pause.
        """
        if self._prog is not None or isinstance(prog, Program):
            self.block()
        if isinstance(prog, Program):
            if prog.ctl is not self:
                raise ValueError("program was prepared for another controller")
            self._prog = prog
            mem32[self._cregs] = addressof(prog.desc)
            return self._go(start)
        R, self._auto, it = self._ring, start, iter(prog)
        if R.strict != strict:
            R.strict = strict
            if not R.held:
                R.stop(R.w)
        if self._comp is None or self._comp.ms != use_ms:
            self._comp = _Compiler(self.n_pins, self._freq, self.clk, use_ms, R, self._cache)
        c, lead = self._comp, self._lead // self._tpu
        feed = c.feed
        try:
            t = ticks_us()
            for x in it:
                u = ticks_us()
                slow = ticks_diff(u, t) > 1000  # the generator is slow: hold nothing back
                feed(x)
                if R.live:  # commit in batches, topping up to ~20 ms; at once if under 1 ms is left
                    if R.k and (slow or ticks_diff(R.ue, u) < (lead if R.k >= 16 else 1000)):
                        R.commit()
                elif start and not strict and (slow or c.e - R.end[(R.rd - 1) % R.N] >= self._lead):
                    R.commit()  # start once ~20 ms is queued, or at once for a slow generator
                    if R.w > R.rd:
                        self._go()
                t = ticks_us()
                if not block and R.w - R.r() > R.N - 6:
                    R.commit()
                    if not R.live:
                        self._go(start)
                    return it
            self._comp.flush()
            R.hold()
            if not R.live and R.w > R.rd:
                self._go(start)
        except BaseException:
            self._stop(True)
            raise

    def prepare(self, prog, use_ms=True):
        """Compile a finite program in advance and return a replayable `Program`."""
        return Program(self, *_compile(prog, self.n_pins, self._freq, self.clk, use_ms, self._cache))

    def start(self, *others):
        """Start this controller, and any `others`, after `run(..., start=False)`.

        Controllers in one PIO block (state machines 0-3, 4-7 or 8-11), or in any
        blocks on an RP2350, start on the same clock cycle. Across RP2040 blocks the
        second block starts a few cycles later.
        """
        m = {}
        for c in (self,) + others:
            m[c._blk] = m.get(c._blk, 0) | c._smb
        b = sorted(m)
        on = [pack(PIO_CTRL, SM_ENABLE=m[k], CLKDIV_RESTART=m[k]) for k in b]
        if len(b) == 1:
            mem32[addressof(pios[b[0]].CTRL) | _SET] = on[0]
        elif 'NEXTPREV_SM_ENABLE' in PIO_CTRL:  # RP2350: one write reaches the neighbouring blocks
            i, n, ctrl = b[0], len(pios), pios[b[0]].CTRL
            mem32[addressof(ctrl)] = on[0] | pack(PIO_CTRL, SM_ENABLE=ctrl.SM_ENABLE,
                                                  NEXT_PIO_MASK=m.get((i + 1) % n, 0),
                                                  PREV_PIO_MASK=m.get((i - 1) % n, 0), NEXTPREV_SM_ENABLE=1,
                                                  NEXTPREV_CLKDIV_RESTART=1)
        else:
            _enable(addressof(pios[b[0]].CTRL) | _SET, on[0], addressof(pios[b[1]].CTRL) | _SET, on[1])

    def block(self, timeout_ms=None):
        """Wait until all queued output has finished; the outputs keep their levels.

        Inside a generator given to `run()`, this pauses the program until the output
        has caught up. A timeout or Ctrl-C stops the outputs LOW and raises.
        """
        R = self._ring
        try:
            if self._prog is None and (R.k or R.w > R.rd):
                self._comp.flush()
                R.hold()
                if not R.live:
                    self._go()
            t = ticks_ms()
            mem32[self._fdebug] = self._stall
            while R.live and (not self._idle() or self._smr.ADDR != self._pc0 or not mem32[self._fdebug] & self._stall):
                R.resume()
                if not R.live:
                    self._go()
                self._check()
                if timeout_ms is not None and ticks_diff(ticks_ms(), t) > timeout_ms:
                    raise OSError("output did not finish in time")
        except BaseException:
            self._stop(True)
            raise
        R.live, R.rd, self._prog = False, R.w, None

    def set_freq(self, freq):
        """Set the frequency of `ON`, `PULSE01` and `PULSE10` commands compiled from now on."""
        self._freq = freq
        if self._comp:
            self._comp.freq = freq

    def ticks(self, time):
        """Whole periods of `freq` in `time` milliseconds."""
        return int(time * self._freq) // 1000

    def is_full(self):
        """Whether `run()` would have to wait for queue space."""
        return self._ring.w - self._ring.r() > self._ring.N - 3

    def is_empty(self):
        """Whether all queued output has been played."""
        return not self._ring.live or self._idle() and not (self.sm.tx_fifo() or self._smr.ADDR != self._pc0)

    def listen(self, io):
        """Play `state,duration` lines read from the stream `io` until `END` or EOF."""
        def lines():
            while True:
                line = io.readline()
                line = line.decode() if isinstance(line, bytes) else line
                if not line or line.strip() == 'END':
                    return
                if line.strip():
                    cmd, duration = (int(v) for v in line.split(','))
                    yield cmd, duration
                    print(f'{cmd},{duration}')
        self.run(lines())

    def close(self):
        """Stop the output and release the state machine and DMA channels.

        Output that is still playing stops LOW; finished output keeps its levels.
        """
        if self.sm:
            self._stop(not self.is_empty())
            self._C.close()
            self._D.close()
            self.sm.active(0)
            del _users[self._id]
            self.sm = None


@micropython.viper
def _enable(a: int, ma: int, b: int, mb: int):
    ptr32(a)[0] = ma
    ptr32(b)[0] = mb
