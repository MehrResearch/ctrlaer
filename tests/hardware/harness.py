"""Board-side test helpers: capture output pads at one sample per clock tick and
compare them with what the compiler says the engine will produce.

Runs on MicroPython. Capture state machines share the controller's PIO block and are
enabled in the same register write, so the offset between them is constant. Edges are
kept as array('I') entries `tick | level << 31` to fit an RP2040's memory.
"""
import array
import machine
import micropython
from machine import mem32, Pin
from rp2 import PIO, StateMachine, DMA, asm_pio
from uctypes import addressof
from rp2hw import dma as dreq
from rp2hw.util import pack
from rp2hw.pio import pios, PIO_REGS, PIO_CTRL_FIELDS as PIO_CTRL
from rp2hw.dma import DMA_SIZE_WORD as WORD
from rp2hw.addressmap import REG_ALIAS_SET_BITS
import ctrlaer

CLK = machine.freq()
NSM = PIO_REGS['SM'][1]  # state machines per PIO block


@asm_pio(in_shiftdir=PIO.SHIFT_LEFT, autopush=True, push_thresh=32, fifo_join=PIO.JOIN_RX)
def _sample():
    wrap_target()
    in_(pins, 1)
    wrap()


@micropython.viper
def _scan(buf, n: int, out, maxout: int, div: int) -> int:
    b = ptr32(buf)
    o = ptr32(out)
    prev = 0
    k = 0
    for w in range(n):
        v = b[w]
        if (v == 0 and prev == 0) or (v == -1 and prev == 1):
            continue
        for j in range(32):
            bit = (v >> (31 - j)) & 1
            if bit != prev:
                if k < maxout:
                    o[k] = ((w * 32 + j) * div) | (bit << 31)
                k += 1
                prev = bit
    return k


class Capture:
    """Sample `pin` every `div` clock ticks into `words` 32-bit words."""
    def __init__(self, sm, pin, words, div=1):
        self.buf = ctrlaer._words(words)  # SRAM, so the capture never stalls
        self.sm_id, self.div, self.words = sm, div, words
        self.sm = StateMachine(sm, _sample, freq=CLK // div, in_base=Pin(pin))
        self.dma = DMA()
        blk, i = divmod(sm, NSM)
        self.dma.config(read=addressof(pios[blk].RXF) + 4 * i, write=self.buf, count=words,
                        ctrl=self.dma.pack_ctrl(size=WORD, inc_read=False, inc_write=True,
                                                treq_sel=getattr(dreq, 'DREQ_PIO%d_RX%d' % (blk, i)),
                                                irq_quiet=True, high_pri=True), trigger=True)

    def wait(self):
        while self.dma.active():
            pass
        self.sm.active(0)

    def edges(self, maxn):
        out = array.array('I', bytes(4 * maxn))
        k = _scan(self.buf, self.words, out, maxn, self.div)
        return out, min(k, maxn), k

    def close(self):
        self.sm.active(0)
        self.dma.close()


def enable(*sms):
    """Enable state machines of one PIO block in one write, restarting their clock dividers."""
    blocks, m = {s // NSM for s in sms}, 0
    assert len(blocks) == 1
    for s in sms:
        m |= 1 << s % NSM
    mem32[addressof(pios[blocks.pop()].CTRL) | REG_ALIAS_SET_BITS] = pack(PIO_CTRL, SM_ENABLE=m, CLKDIV_RESTART=m)


def start_together(ctl, caps, *more):
    """Enable the controller (after run(..., start=False)), captures and `more` state machines at once."""
    enable(ctl._id, *[c.sm_id for c in caps], *more)


def expected(prog, n_pins=1, freq=ctrlaer.FREQ, use_ms=True):
    """Per-channel edges (array of tick | level << 31) the compiler predicts, and the end."""
    items, ticks = ctrlaer._compile(prog, n_pins, freq, CLK, use_ms)
    out = ctrlaer._enc("out(pins, %d)" % n_pins)
    chans = [array.array('I') for _ in range(n_pins)]
    t, level = 0, 0
    for words, base, start, count, ring in items:
        size = (1 << ring) // 4 if ring else 0
        for i in range(0, count, 2):
            a = words[base + (start + i) % size] if size else words[base + start + i]
            b = words[base + (start + i + 1) % size] if size else words[base + start + i + 1]
            if a & 0xFFFF == out and a >> 16 != level:
                x = level ^ a >> 16
                level = a >> 16
                for c in range(n_pins):
                    if x >> c & 1:
                        chans[c].append(t | (level >> c & 1) << 31)
            t += b + 6  # ctrlaer._MIN: each packet takes 6 PIO ticks besides its delay
    return chans, t


def compare(got, n, exp, tol=0, off=None):
    """Edges must match level-for-level with one constant offset (within tol ticks)."""
    if not n or not len(exp):
        return n == len(exp), "edges got %d expected %d" % (n, len(exp)), off
    if off is None:
        off = (got[0] & 0x7fffffff) - (exp[0] & 0x7fffffff)
    bad, first = 0, None
    for i in range(min(n, len(exp))):
        g, e = got[i], exp[i]
        if g >> 31 != e >> 31 or abs((g & 0x7fffffff) - (e & 0x7fffffff) - off) > tol:
            bad += 1
            if first is None:
                first = (i, e & 0x7fffffff, g & 0x7fffffff)
    ok = n == len(exp) and not bad
    return ok, "edges %d/%d offset %d mismatches %d%s" % (n, len(exp), off, bad,
                                                          (" first %s" % (first,)) if first else ""), off
