#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["mpremote>=1.22", "pyserial>=3.3"]
# ///
"""Copy ctrlaer.py and the rp2hw package to /lib on a MicroPython board.

    uv run https://github.com/MehrResearch/ctrlaer/raw/main/tools/install.py
    uv run tools/install.py                   # from a checkout: installs its files
    uv run tools/install.py --device COM5     # or a port such as /dev/cu.usbmodem101

Run outside a checkout, it downloads ctrlaer.py (from main, or --ref) and the rp2hw commit that it
pins. Run it again to upgrade. Stop any running experiment first.
"""
import argparse
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

CHECKOUT = Path(__file__).resolve().parent.parent
PREPARE = """import os
def rm(p):
    try: d = os.stat(p)[0] & 0x4000
    except OSError: return
    if d:
        for n in os.listdir(p): rm(p + '/' + n)
        os.rmdir(p)
    else: os.remove(p)
rm('/lib/rp2hw'); rm('/lib/ctrlaer.mpy')
for d in %r:
    try: os.mkdir(d)
    except OSError: pass"""


def choose_device():
    from serial.tools.list_ports import comports  # listing doesn't reset the boards
    ports = sorted((p for p in comports() if p.vid is not None), key=lambda p: p.device)
    if not ports:
        sys.exit('No USB serial devices found: connect the board and try again.')
    for i, p in enumerate(ports, 1):
        print('%d. %s  %s  %s' % (i, p.device, p.description, p.serial_number or ''))
    while True:
        try:
            choice = input('Install on which device (number)? ').strip()
        except (EOFError, KeyboardInterrupt):
            sys.exit('\nNothing installed.')
        if choice.isdigit() and 1 <= int(choice) <= len(ports):
            return ports[int(choice) - 1].device


def download(ref, root):
    """ctrlaer.py at ref and the rp2hw commit it pins, laid out like a checkout in root."""
    get = lambda url: urlopen(url, timeout=30).read()  # noqa: E731
    raw = 'https://raw.githubusercontent.com/MehrResearch/ctrlaer/%s/ctrlaer.py' % quote(ref)
    (root / 'ctrlaer.py').write_bytes(get(raw))
    pin = json.loads(get('https://api.github.com/repos/MehrResearch/ctrlaer/contents/rp2hw?ref=' + quote(ref)))['sha']
    with tarfile.open(fileobj=io.BytesIO(get('https://codeload.github.com/MehrResearch/rp2hw/tar.gz/' + pin))) as t:
        for m in t.getmembers():
            path = m.name.split('/')[1:]  # drop the archive's top folder
            if m.isfile() and path and '..' not in path:
                out = root.joinpath('rp2hw', *path)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(t.extractfile(m).read())
    print('Downloaded ctrlaer.py (%s) and rp2hw %s' % (ref, pin[:7]))


def install(root, device):
    rp2hw = root / 'rp2hw'
    files = [p.relative_to(rp2hw) for p in sorted(rp2hw.rglob('*')) if p.is_file()]
    files = [f for f in files if not any(s.startswith('.') or s == '__pycache__' for s in f.parts)]
    if not files:
        sys.exit('rp2hw/ is empty: run `git submodule update --init` first.')
    dirs = ['/lib', '/lib/rp2hw'] + sorted({'/lib/rp2hw/' + f.parent.as_posix() for f in files if f.parent.parts})
    steps = [['exec', PREPARE % dirs], ['cp', str(root / 'ctrlaer.py'), ':/lib/ctrlaer.py']]
    steps += [['cp', str(rp2hw / f), ':/lib/rp2hw/' + f.as_posix()] for f in files]
    mpremote = [sys.executable, '-m', 'mpremote', 'connect', device]
    for command in (sum((s + ['+'] for s in steps), [])[:-1],
                    ['exec', "import ctrlaer; print('CtrlAer installed')"]):  # a fresh session checks the import
        if subprocess.run(mpremote + command).returncode:
            sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--device', help='serial port (default: list the connected boards and ask)')
    parser.add_argument('--ref', help='download this CtrlAer branch, tag or commit (outside a checkout: main)')
    args = parser.parse_args()
    device = args.device or choose_device()
    if (CHECKOUT / 'ctrlaer.py').exists() and not args.ref:
        return install(CHECKOUT, device)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            download(args.ref or 'main', Path(tmp))
        except OSError as e:  # includes HTTP errors, such as an unknown --ref
            sys.exit('Could not download CtrlAer %s: %s' % (args.ref or 'main', e))
        install(Path(tmp), device)


if __name__ == '__main__':
    main()
