"""Expand compiled CtrlAer items into the edges the PIO engine will produce (desktop)."""
import desktop  # noqa: F401  (before ctrlaer)
from desktop import asm_pio_encode


def kind(a):
    """'out', 'stop' or 'wait' for a packet's first word."""
    ins = a & 0xFFFF
    if ins == asm_pio_encode('mov(pins, null)', 0):
        return 'stop'
    return 'wait' if ins & 0xFF60 == asm_pio_encode('wait(0, gpio, 0)', 0) else 'out' if ins & 0xFFE0 == asm_pio_encode(
        'out(pins, 0)', 0) else '?'


def packets(items):
    for words, base, start, count, ring in items:
        size = (1 << ring) // 4 if ring else None
        for i in range(0, count, 2):
            if size:
                a, b = words[base + (start + i) % size], words[base + (start + i + 1) % size]
            else:
                a, b = words[base + start + i], words[base + start + i + 1]
            yield a, b


def edges(items, waits=None):
    """Return [(tick, levels)] at every level change, and the end tick.

    Waits are assumed to be satisfied immediately (each takes 6 ticks) unless
    `waits` maps wait index -> extra ticks.
    """
    t, level, out, nw = 0, 0, [], 0
    for a, b in packets(items):
        k = kind(a)
        if k == 'out':
            lv = a >> 16
            if lv != level:
                out.append((t, lv))
                level = lv
        elif k == 'stop':
            if level:
                out.append((t, 0))
                level = 0
        elif k == 'wait':
            t += (waits or {}).get(nw, 0)
            nw += 1
        t += b + 6
    return out, t


def channel(edge_list, bit):
    """Times at which channel `bit` changes, with its new level."""
    out, prev = [], 0
    for t, lv in edge_list:
        v = lv >> bit & 1
        if v != prev:
            out.append((t, v))
            prev = v
    return out
