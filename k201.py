#!/usr/bin/env python3
"""
k201.py - tool for the Instant K201 IST83025B keyboard (30fa:2350).

Talks to the vendor control interface via /dev/hidrawN feature reports
(report ID 0x07).

Usage:
    sudo python3 k201.py keys                     # show current 12-key mapping
    sudo python3 k201.py remap <pos 0-11> <key>   # e.g. remap 0 A   (key name or 0xNN)
    sudo python3 k201.py macro <pos 0-7> <tok...> # e.g. macro 0 ctrl+c  |  macro 1 a b c
    sudo python3 k201.py mode  <0xNN>             # backlight pattern (0x05 rainbow, 0x06 snake..)
    sudo python3 k201.py level <0xNN>             # backlight brightness/speed (per-mode)
    sudo python3 k201.py read  [len]              # one status dump (default len 64)
    sudo python3 k201.py watch [len]              # poll & print which bytes change
    sudo python3 k201.py dump <bytes> [out] [bank]# non-destructive EEPROM read over USB
    sudo python3 k201.py write <addr> <byte>...   # raw EEPROM write (PROGRAMS chip)
    sudo python3 k201.py apply                     # live-apply: reload config from EEPROM
    sudo python3 k201.py reset                     # on-exit reset to normal (cmd 0x20)
  remap/color/mode now auto-apply (no replug). After a raw `write`, run `apply`.
  Restore: minipro + eeprom_backup.bin.
  (do an EXTERNAL chip backup before writing -- already have eeprom_backup.bin)

Workflow for mapping fields (backlight etc.):
    1. run `watch`
    2. change ONE thing on the keyboard with its Fn-combos
       (Fn+Scr = backlight mode, Fn+Ins = color, Fn+Up/Down = brightness,
        Fn+Left/Right = speed, Fn+M = game/normal mode, knob = volume)
    3. note which offset(s) changed and to what -> that's the field
"""
import os, glob, struct, fcntl, sys, time

VID, PID = 0x30FA, 0x2350
REPORT_ID = 0x07

# --- EEPROM layout (24C64), decoded ---
KEYMAP_A = 0x20    # keypad layer, stride 8, 12 keys (byte0 = HID usage)
KEYMAP_B = 0x128   # number-row layer, same format
NKEYS    = 12
BL_PARAM = 0xF8    # per-mode brightness/speed (packed)
BL_MODE  = 0xF9    # backlight pattern/mode index (e.g. 0x05 rainbow, 0x06 snake)
# printed label per position index (matches default keycodes):
KEY_LABELS = ["1", "2", "3", "4", "5", "Enter", "9", "8", "7", "6", "0", "."]
# physical arrangement (rows, left->right) by position index — knob press = 12:
PHYSICAL_LAYOUT = [
    [0, 1, 2, 3, 4],     # row 1: 1 2 3 4 5
    [9, 8, 7, 6, 5],     # row 2: 6 7 8 9  + tall Enter (pos 5)
    [12, 10, 11],        # row 3: knob(press), long 0, dot
]

# --- HID usage-id <-> name tables (keyboard/keypad page 0x07) ---
NAME2HID, HID2NAME = {}, {}
def _reg(code, *names):
    HID2NAME[code] = names[0]
    for n in names:
        NAME2HID[n.lower()] = code
for i in range(26):
    _reg(0x04 + i, chr(ord('A') + i))
for i, c in enumerate("123456789"):
    _reg(0x1E + i, c)
_reg(0x27, "0")
for code, names in {
    0x28: ("Enter", "Return"), 0x29: ("Esc",), 0x2A: ("Backspace", "BkSp"),
    0x2B: ("Tab",), 0x2C: ("Space", "Spc"), 0x2D: ("Minus", "-"), 0x2E: ("Equal", "="),
    0x2F: ("LBracket", "["), 0x30: ("RBracket", "]"), 0x31: ("Backslash", "\\"),
    0x33: ("Semicolon", ";"), 0x34: ("Quote", "'"), 0x35: ("Grave", "`"),
    0x36: ("Comma", ","), 0x37: ("Period", "."), 0x38: ("Slash", "/"),
    0x39: ("CapsLock",), 0x4C: ("Delete", "Del"),
    0x4F: ("Right",), 0x50: ("Left",), 0x51: ("Down",), 0x52: ("Up",),
    0x53: ("NumLock",), 0x54: ("KP_Slash",), 0x55: ("KP_Star",), 0x56: ("KP_Minus",),
    0x57: ("KP_Plus",), 0x58: ("KP_Enter",), 0x62: ("KP0",), 0x63: ("KP_Dot",),
}.items():
    _reg(code, *names)
for i in range(12):
    _reg(0x3A + i, f"F{i+1}")
for i in range(9):
    _reg(0x59 + i, f"KP{i+1}")
# modifiers are normal keycodes in the macro event stream
_reg(0xE0, "LCtrl", "Ctrl", "Control"); _reg(0xE1, "LShift", "Shift")
_reg(0xE2, "LAlt", "Alt"); _reg(0xE3, "LGui", "Gui", "Win", "Super", "Cmd")
_reg(0xE4, "RCtrl"); _reg(0xE5, "RShift"); _reg(0xE6, "RAlt", "AltGr"); _reg(0xE7, "RGui")

# --- macro/combo system (cracked from a Windows capture diff) ---
DESC_TABLE    = 0x1D8   # 20 descriptors x 5 bytes
MACRO_DATA    = 0x240   # event-data region
MACRO_SLOT    = 0x40    # bytes reserved per macro here (<=31 events)
MACRO_TRIGGER = 0xA5    # keymap-B byte0 = MACRO_TRIGGER + macro_index (normal mode)
MAX_MACROS    = 8       # triggers 0xA5..0xAC

def describe_slot(code):
    """Human label for a keymap byte0 value (key / macro / special / empty)."""
    if code == 0xFF:
        return "-"
    if 0xA5 <= code <= 0xAC:
        return f"macro{code - 0xA5}"
    return HID2NAME.get(code, f"0x{code:02x}")

def name_to_hid(s):
    if s.lower() in NAME2HID:
        return NAME2HID[s.lower()]
    return int(s, 0) & 0xFF          # allow raw 0x.. codes too
def hid_to_name(c):
    return HID2NAME.get(c, f"0x{c:02x}")

# ---- ioctl numbers (asm-generic/ioctl.h) ----
def _IOC(d, t, nr, size):
    return (d << 30) | (ord(t) << 8) | (nr << 0) | (size << 16)
HIDIOCGRDESCSIZE = _IOC(2, 'H', 0x01, 4)
HIDIOCGRDESC     = _IOC(2, 'H', 0x02, 4 + 4096)
HIDIOCGRAWINFO   = _IOC(2, 'H', 0x03, 8)
def HIDIOCGFEATURE(n): return _IOC(2 | 1, 'H', 0x07, n)
def HIDIOCSFEATURE(n): return _IOC(2 | 1, 'H', 0x06, n)

def rawinfo(fd):
    buf = bytearray(8)
    fcntl.ioctl(fd, HIDIOCGRAWINFO, buf, True)
    bustype, vid, pid = struct.unpack("ihh", buf)
    return vid & 0xFFFF, pid & 0xFFFF

def rdesc_size(fd):
    sz = bytearray(4)
    fcntl.ioctl(fd, HIDIOCGRDESCSIZE, sz, True)
    return struct.unpack("i", sz)[0]

def get_feature(fd, length):
    buf = bytearray(length)
    buf[0] = REPORT_ID
    n = fcntl.ioctl(fd, HIDIOCGFEATURE(length), buf, True)
    return bytes(buf[:n])

def set_feature(fd, frame8):
    buf = bytearray(frame8)
    fcntl.ioctl(fd, HIDIOCSFEATURE(len(buf)), buf, True)

def eeprom_read_block(fd, addr, length, bankflag=0):
    """Read `length` bytes (<=255) starting at EEPROM `addr`. Faithful to the
    app's read routine (FUN_00406fd0): sub-ops 0x03 (page setup, no commit),
    0x00 (set addr), 0x05 (read) + GetFeature, 0x01 (end). NEVER sends 0x09
    (the only sub-op that programs the chip), so this is non-destructive."""
    lo, hi = addr & 0xFF, (addr >> 8) & 0xFF
    cnt = (length - 1) & 0xFF
    cnt_b = cnt | (0x60 if bankflag else 0)
    for i in range(length):                       # phase 1: page setup
        set_feature(fd, [0x07, 0x18, 0x03, i & 0xFF, lo, hi, 0x00, cnt])
    time.sleep(0.002)
    set_feature(fd, [0x07, 0x18, 0x00, 0x00, lo, hi, 0x00, 0x00])  # set addr
    time.sleep(0.002)
    out = bytearray()
    for i in range(length):                       # phase 3: read back
        set_feature(fd, [0x07, 0x18, 0x05, i & 0xFF, lo, hi, 0x00, cnt_b])
        time.sleep(0.001)
        out.append(get_feature(fd, 8)[1])
    set_feature(fd, [0x07, 0x18, 0x01, 0x00, lo, hi, 0x00, 0x00])  # end
    return bytes(out)

def eeprom_dump(fd, total, bankflag=0, block=8):  # firmware advances 8 bytes/txn
    out = bytearray()
    while len(out) < total:
        n = min(block, total - len(out))
        out += eeprom_read_block(fd, len(out), n, bankflag)
        print(f"  read {len(out)}/{total} bytes", end="\r", flush=True)
    print()
    return bytes(out)

def eeprom_write_block(fd, addr, data, bankflag=0):
    """Write up to 8 bytes to EEPROM at `addr` (data[i] -> addr+i), then COMMIT.
    THIS PROGRAMS THE CHIP (sends sub-op 0x09). Mirrors app's FUN_004071d0."""
    if not 1 <= len(data) <= 8:
        raise ValueError("write 1..8 bytes per call (firmware 8-byte txn)")
    lo, hi = addr & 0xFF, (addr >> 8) & 0xFF
    cnt = ((len(data) - 1) & 0xFF) | (0x60 if bankflag else 0)
    for i, b in enumerate(data):                              # load page buffer
        set_feature(fd, [0x07, 0x18, 0x03, i & 0xFF, lo, hi, b & 0xFF, cnt])
    time.sleep(0.003)
    set_feature(fd, [0x07, 0x18, 0x09, 0x00, lo, hi, 0x00, cnt])   # COMMIT -> EEPROM
    time.sleep(0.012)
    set_feature(fd, [0x07, 0x18, 0x01, 0x00, lo, hi, 0x00, 0x00])  # end

def apply_config(fd, bank=0):
    """Make the keyboard reload its working config from EEPROM live (no replug).
    This is what the app sends at the end of a save: cmd 0x18 sub-op 0x11, then 0x00."""
    set_feature(fd, [0x07, 0x18, 0x11, 0x00, 0x00, 0x00, 0x00, 0x60 if bank else 0x00])
    time.sleep(0.01)
    set_feature(fd, [0x07, 0x18, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])

def eeprom_write(fd, addr, data):
    """Write arbitrary-length data to EEPROM in <=8-byte committed chunks."""
    for off in range(0, len(data), 8):
        eeprom_write_block(fd, addr + off, data[off:off + 8])

def build_macro(tokens):
    """Tokens -> (events list, encoded event bytes). A token is a tap ('a',
    'Enter', '0x04') or a combo ('ctrl+c', 'ctrl+shift+t'): hold all but the
    last, tap the last, release in reverse. Event = [flag,keycode],
    flag = (0x80 if down else 0)|delay."""
    DELAY = 0x02
    events = []  # (down, keycode)
    for tok in tokens:
        parts = tok.split("+")
        codes = [name_to_hid(p) for p in parts]
        if len(codes) == 1:
            events += [(1, codes[0]), (0, codes[0])]
        else:
            for c in codes[:-1]:
                events.append((1, c))
            events += [(1, codes[-1]), (0, codes[-1])]
            for c in reversed(codes[:-1]):
                events.append((0, c))
    blob = bytes([0x01, 0x00])  # repeat count = 1
    for down, code in events:
        blob += bytes([(0x80 if down else 0) | DELAY, code])
    return events, blob

def find_control_node():
    """Return path of the 30fa:2350 vendor/control interface (the one whose
    report descriptor is large -> interface 1), or any match as fallback."""
    candidates = []
    for path in sorted(glob.glob("/dev/hidraw*")):
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            if rawinfo(fd) == (VID, PID):
                candidates.append((rdesc_size(fd), path))
        except OSError:
            pass
        finally:
            os.close(fd)
    if not candidates:
        return None
    candidates.sort(reverse=True)   # largest report descriptor first
    return candidates[0][1]

def hexdump(b):
    out = []
    for i in range(0, len(b), 16):
        row = b[i:i+16]
        hx = " ".join(f"{x:02x}" for x in row)
        out.append(f"  {i:3d} (0x{i:02x}): {hx}")
    return "\n".join(out)

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "read"
    # only read/watch take a numeric length here; other cmds parse their own args
    length = int(sys.argv[2], 0) if (cmd in ("read", "watch") and len(sys.argv) > 2) else 64
    path = find_control_node()
    if not path:
        sys.exit(f"no control node for {VID:04x}:{PID:04x} "
                 f"(plugged in & configured? try sudo)")
    fd = os.open(path, os.O_RDWR)
    try:
        if cmd == "read":
            data = get_feature(fd, length)
            print(f"{path}  GetFeature(0x07, {length}) -> {len(data)} bytes")
            print(hexdump(data))
        elif cmd == "watch":
            print(f"watching {path} (GetFeature 0x07, {length} bytes). "
                  f"Ctrl-C to stop.\nchange settings via Fn-combos and watch offsets.")
            prev = get_feature(fd, length)
            print("baseline:")
            print(hexdump(prev))
            while True:
                time.sleep(0.15)
                cur = get_feature(fd, length)
                diffs = [(i, prev[i], cur[i]) for i in range(min(len(prev), len(cur)))
                         if prev[i] != cur[i]]
                if diffs:
                    ts = time.strftime("%H:%M:%S")
                    for i, a, b in diffs:
                        print(f"[{ts}] offset {i:3d} (0x{i:02x}): "
                              f"{a:02x} -> {b:02x}")
                    prev = cur
        elif cmd == "dump":
            # k201.py dump <total_bytes> [outfile] [bankflag]
            total = int(sys.argv[2]) if len(sys.argv) > 2 else 256
            outfile = sys.argv[3] if len(sys.argv) > 3 else "eeprom_usb.bin"
            bankflag = int(sys.argv[4]) if len(sys.argv) > 4 else 0
            print(f"reading {total} bytes over USB (bankflag={bankflag}) "
                  f"-- non-destructive (no 0x09 commit)")
            data = eeprom_dump(fd, total, bankflag)
            with open(outfile, "wb") as f:
                f.write(data)
            print(f"wrote {len(data)} bytes -> {outfile}")
            print(hexdump(data[:64]) + ("\n  ..." if len(data) > 64 else ""))
        elif cmd == "write":
            # k201.py write <addr> <byte> [byte...]   (addr/bytes accept 0x..)
            if len(sys.argv) < 4:
                sys.exit("usage: write <addr> <byte> [byte...]")
            addr = int(sys.argv[2], 0)
            data = bytes(int(x, 0) & 0xFF for x in sys.argv[3:])
            aligned = addr & ~7
            before = eeprom_read_block(fd, aligned, 8)
            print(f"PROGRAMMING {data.hex(' ')} -> 0x{addr:04x}")
            eeprom_write_block(fd, addr, data)
            time.sleep(0.05)
            after = eeprom_read_block(fd, aligned, 8)
            print(f"  block 0x{aligned:04x} before: {before.hex(' ')}")
            print(f"  block 0x{aligned:04x} after:  {after.hex(' ')}")
            print("OK" if after != before else "WARNING: no change detected")
        elif cmd == "keys":
            cur = {}
            print("pos  label   keypad-layer        number-layer")
            for k in range(NKEYS):
                a = eeprom_read_block(fd, KEYMAP_A + 8 * k, 8)[0]
                b = eeprom_read_block(fd, KEYMAP_B + 8 * k, 8)[0]
                cur[k] = describe_slot(b)
                print(f" {k:2d}  {KEY_LABELS[k]:<6} "
                      f"{hid_to_name(a):<12}({a:#04x})  {describe_slot(b):<10}({b:#04x})")
            cur[12] = describe_slot(eeprom_read_block(fd, KEYMAP_B + 8 * 12, 8)[0])
            print("\nphysical layout (pos:assignment):")
            for row in PHYSICAL_LAYOUT:
                print("  " + "  ".join(f"[{p:>2}:{cur.get(p,'?')}]" for p in row))
            print("  (knob twist = volume)")
        elif cmd == "remap":
            # k201.py remap <pos 0-11> <NAME|0xNN>
            if len(sys.argv) < 4:
                sys.exit("usage: remap <pos 0-11> <key>   e.g. remap 0 A")
            k = int(sys.argv[2], 0)
            if not 0 <= k < 16:          # 0-11 keys, 12-15 encoder/extra slots
                sys.exit("pos must be 0..15")
            code = name_to_hid(sys.argv[3])
            eeprom_write_block(fd, KEYMAP_A + 8 * k, bytes([code]))
            eeprom_write_block(fd, KEYMAP_B + 8 * k, bytes([code]))
            apply_config(fd)
            label = KEY_LABELS[k] if k < len(KEY_LABELS) else f"slot{k}"
            print(f"key {k} ({label}) -> {hid_to_name(code)} ({code:#04x}) "
                  f"in both layers. Applied.")
        elif cmd in ("mode", "level"):
            # k201.py mode <0xNN>  (pattern) | level <0xNN> (brightness/speed)
            if len(sys.argv) < 3:
                sys.exit(f"usage: {cmd} <value>")
            val = int(sys.argv[2], 0) & 0xFF
            addr = BL_MODE if cmd == "mode" else BL_PARAM
            eeprom_write_block(fd, addr, bytes([val]))
            apply_config(fd)
            print(f"backlight {cmd} = {val:#04x} (@{addr:#04x}). Applied.")
        elif cmd == "macro":
            # macro <pos 0-7> <token...>   e.g. macro 0 ctrl+c   |   macro 1 a b c
            if len(sys.argv) < 4:
                sys.exit("usage: macro <pos 0-7> <token...>   e.g. macro 0 ctrl+c")
            pos = int(sys.argv[2], 0)
            if not 0 <= pos < MAX_MACROS:
                sys.exit(f"macro key pos must be 0..{MAX_MACROS-1} (trigger range)")
            events, blob = build_macro(sys.argv[3:])
            if len(events) > (MACRO_SLOT - 2) // 2:
                sys.exit(f"macro too long ({len(events)} events, max {(MACRO_SLOT-2)//2})")
            addr = MACRO_DATA + pos * MACRO_SLOT
            eeprom_write(fd, addr, blob)                                  # event data
            eeprom_write(fd, DESC_TABLE + 5 * pos,
                         bytes([0x07, len(events), addr & 0xFF, (addr >> 8) & 0xFF, 0x00]))
            eeprom_write_block(fd, KEYMAP_B + 8 * pos, bytes([MACRO_TRIGGER + pos]))  # bind
            apply_config(fd)
            seq = " ".join(f"{'v' if d else '^'}{hid_to_name(c)}" for d, c in events)
            print(f"macro on key {pos}: {len(events)} events @0x{addr:04x}  [{seq}]. Applied.")
        elif cmd == "apply":
            apply_config(fd)
            print("applied (reloaded working config from EEPROM, no replug)")
        elif cmd == "reset":
            # cmd 0x20 = apply/reload config (device may re-enumerate). App FUN_004127d0.
            print("sending reset/apply (cmd 0x20); device may re-enumerate")
            set_feature(fd, [0x07, 0x20, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
        else:
            sys.exit(f"unknown command {cmd!r}; use "
                     "keys|remap|macro|mode|level|apply|read|watch|dump|write|reset")
    finally:
        os.close(fd)

if __name__ == "__main__":
    main()
