# microfreak-dfu

Update an Arturia MicroFreak's firmware from Linux without Arturia's MIDI Control Center,
which does not run under Wine or Bottles. Two front ends, one protocol:

- **a web page** (`web/index.html`, WebUSB, Chromium-family browsers) at
  <https://tarathestar.github.io/microfreak-dfu/>
- **a Python CLI** (`mf_dfu.py`, pyusb) for scripting and recovery without a browser

MCC flashes the MicroFreak over plain USB DFU 1.1 plus three Arturia class requests.
That protocol was reverse-engineered from the MCC 1.23.0.134 binary and is documented in
[docs/protocol.md](docs/protocol.md). `mf_dfu.py` reproduces it step by step.

**Status:** verified on hardware. Both the web page and the CLI have flashed a full 5.0.0.2084
update successfully (see docs/protocol.md for the observed device behaviour).

**Risk:** this writes the synth's flash. The bootloader stays in DFU mode if an update is
interrupted (same USB ID), so `flash` can be rerun, but use it at your own risk.

## Web page

Open the page in Chromium, Chrome, Edge or Brave (Firefox and Safari have no WebUSB),
download the `.mff` with the link on the page, drop it on the page, connect the synth, flash.
The page cannot fetch the firmware itself because Arturia's file server sends no CORS
headers, so the link is a plain download; the page then checks the file's SHA-256 against
the release it knows and says so. Everything runs in the tab; the firmware file is
read locally and written straight to the synth. On Linux the udev rule below is required so
the browser may open the device. Windows is out of scope: the synth's DFU interface has no
WinUSB binding there, and MIDI Control Center exists for Windows.

To run it locally instead of from GitHub Pages: `python3 -m http.server -d web` and open
`http://localhost:8000/`.

## Python CLI

### Requirements

- Python 3 and [pyusb](https://pypi.org/project/pyusb/) (`pip install pyusb` or `apt install python3-usb`)
- libusb-1.0
- A MicroFreak firmware package (`.mff`). Download it from
  [Arturia's MicroFreak downloads page](https://www.arturia.com/support/downloads-manuals/product/microfreak),
  or pull it out of the macOS MCC installer:

  ```sh
  7z x MIDI_Control_Center__*.pkg -o pkg && cd pkg
  7z x "MIDI Control Center-*-Darwin-resources.pkg/Payload" && 7z x Payload~
  ls Library/Arturia/MIDI\ Control\ Center/Firmware/microfreak_*.mff
  ```

  The firmware is Arturia's and is not included in this repository.

### Setup

```sh
python3 -m venv venv && ./venv/bin/pip install pyusb

# allow non-root access to the synth (Linux), then replug it
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="1c75", ATTR{idProduct}=="0601", MODE="0660", GROUP="plugdev", TAG+="uaccess"' \
  | sudo tee /etc/udev/rules.d/70-arturia-microfreak.rules
sudo udevadm control --reload && sudo udevadm trigger
```

### Usage

```sh
./venv/bin/python -I mf_dfu.py info                          # descriptors, mode, DFU status
./venv/bin/python -I mf_dfu.py plan  microfreak_Firmware_Update_5.0.0.2084.mff
./venv/bin/python -I mf_dfu.py flash microfreak_Firmware_Update_5.0.0.2084.mff
```

`flash` switches the synth into DFU mode, writes every image in the package in MCC's order,
sends the leave-DFU request and waits for the synth to reboot. A complete update takes about
two and a half minutes. `enter-dfu`, `status` and `leave-dfu` are available for diagnostics.

## Repository layout

- `web/index.html` - the WebUSB updater, published by `.github/workflows/pages.yml`
- `mf_dfu.py` - the command-line updater
- `docs/protocol.md` - the protocol as implemented by MCC, plus notes for a WebUSB port

## License

AGPL-3.0, like the rest of the suite. The MicroFreak firmware itself is Arturia's.
