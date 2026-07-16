# k201 — Linux config tool for Instant IST83025B/K201 macro pads

Configure an **Instant Microelectronics IST83025B** USB macro keypad (USB ID
`30fa:2350`, "INSTANT USB Keyboard") on Linux — key remapping, RGB backlight,
and macros/combos — without the Windows-only vendor tool. The protocol and the
on-chip 24C64 EEPROM layout were reverse-engineered from `Gaming Keyboard.exe`
and verified on hardware.

`k201.py` is a single dependency-free Python 3 script talking to the device's
`/dev/hidraw*` vendor interface via HID feature reports (report ID `0x07`).

## Install

No dependencies. For passwordless use, install the udev rule (otherwise prefix
commands with `sudo`):

```sh
sudo cp 99-k201.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
# replug the pad
```

## Usage

```sh
python3 k201.py keys                  # show current mapping + physical layout
python3 k201.py remap <pos> <key>     # remap a key (pos 0-11, knob press = 12)
python3 k201.py macro <pos> <tok...>  # define a macro/combo (pos 0-7)
python3 k201.py mode  <0xNN>          # backlight pattern (e.g. 0x05 rainbow, 0x06 snake)
python3 k201.py level <0xNN>          # backlight brightness/speed
python3 k201.py apply                 # reload config live (remap/macro/etc auto-apply)
python3 k201.py read [len]            # dump the live status report
python3 k201.py dump <bytes> [file]   # non-destructive EEPROM read over USB
python3 k201.py write <addr> <b>...   # raw EEPROM write (advanced)
```

`<key>` accepts names (`A`, `Enter`, `Up`, `KP5`, `Ctrl`, …) or raw codes (`0x04`).

### Examples

```sh
python3 k201.py remap 0 A             # top-left key types 'a'
python3 k201.py remap 12 Mute         # knob press = mute
python3 k201.py macro 0 ctrl+c        # key 0 = Ctrl+C
python3 k201.py macro 1 a b c         # key 1 types "abc"
python3 k201.py macro 2 g g g g       # key 2 = turbo 'g'
python3 k201.py mode 0x06             # snake lighting
```

Macros support combos (`ctrl+shift+t`) and sequences; modifiers are sent as
HID keycodes `0xe0`–`0xe7`. Macro keys are limited to positions **0–7**
(trigger range `0xA5`–`0xAC`).

## Physical layout (position indices)

```
row1:  1(0)  2(1)  3(2)  4(3)  5(4)
row2:  6(9)  7(8)  8(7)  9(6)  Enter(5, tall)
row3:  knob(12 = press)   0(10)   .(11)
```
Knob **twist** = volume (a separate encoder config not exposed by this tool).

## Backup & restore (recommended)

The config (incl. **VID/PID at EEPROM offset 3**) lives on a soldered **24C64**.
Back it up externally before experimenting, e.g. with a TL866/minipro + SOIC-8 clip:

```sh
minipro -p AT24C64 -r eeprom_backup.bin     # backup
minipro -p AT24C64 -w eeprom_backup.bin     # restore
```

`k201.py dump` reads the chip over USB (non-destructive) but a `write` mistake in
the first 32 bytes can break USB enumeration — keep the external backup.

## How it works (summary)

- **Transport:** HID feature reports, report ID `0x07`, on the vendor interface
  (`0xFF01`). Control frames are 8 bytes.
- **EEPROM access:** cmd `0x18`, sub-ops `0x03` write / `0x05` read / `0x09`
  commit / `0x01` end / `0x00` set-addr. **Apply live:** `0x18/0x11` then `0x18/0x00`.
- **Keymap:** two layers (`0x20` keypad, `0x128` number), 8 bytes/key, byte0 = HID
  code. A macro key's byte0 = `0xA5 + macro_index`.
- **Macros:** 20-entry descriptor table @ `0x1d8` (`07 len addr_lo addr_hi 00`);
  event data = `[repeat:2B]` + `[flag, keycode]` pairs, `flag = (down?0x80:0)|delay`.
- **Backlight:** `0xf9` = mode, `0xf8` = brightness/speed.

## Notes / limitations

- The encoder **rotation** reassignment and **custom RGB hue** are not implemented
  (separate regions not yet located).
- A marginal USB connector can cause intermittent enumeration ("dead keys");
  reseat the plug / try another port if the pad doesn't appear.

Manufacturer product page: https://instant-sys.com/product/82/detail/41
