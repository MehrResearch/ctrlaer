"""Run ctrlaer.py's compiler on desktop Python, for previews and tests.

    import desktop  # first: stands in for the MicroPython modules ctrlaer.py imports
    import ctrlaer

Viper and native functions run as plain Python; a table's "address" is an index into a list, and
`ptr32` turns it back into the table. `asm_pio_encode` covers the PIO instructions that
CtrlAer uses, encoded as MicroPython's `rp2.asm_pio_encode` encodes them.
"""
import builtins
import re
import sys
import types

_arrays, _ids = [], {}


def addressof(a):
    if id(a) not in _ids:
        _ids[id(a)] = len(_arrays)
        _arrays.append(a)
    return _ids[id(a)]


def ptr32(x):
    return _arrays[x] if type(x) is int else x


_FORMS = {r'out\(pins, (\d+)\)': lambda n: 0x6000 | int(n) & 31,  # OUT, destination PINS
          r'wait\(([01]), gpio, (\d+)\)': lambda p, n: 0x2000 | int(p) << 7 | int(n),  # WAIT, source GPIO
          r'mov\(pins, null\)': lambda: 0xA003}  # MOV, destination PINS, source NULL


def asm_pio_encode(instr, sideset_count, sideset_opt=False):
    for form, enc in _FORMS.items():
        m = re.fullmatch(form, instr)
        if m:
            return enc(*m.groups())
    raise ValueError('not a CtrlAer instruction: ' + instr)


def _module(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules.setdefault(name, m)


_module('micropython', viper=lambda f: f, native=lambda f: f, const=lambda x: x)
_module('uctypes', addressof=addressof)
_module('rp2', asm_pio_encode=asm_pio_encode)
builtins.ptr32 = ptr32
