# MicroFreak firmware update protocol (as implemented by MIDI Control Center 1.23.0.134)

Reverse-engineered from the macOS MCC binary (`mcc::MFreakFWUpdater`, `Arturia::DFUUpdater`,
`Arturia::USB::LibusbDevice`, `Arturia::USB::LibusbDeviceManager`) and confirmed on a real
MicroFreak with both `mf_dfu.py` and the WebUSB page (see the note at the end of the Linux section).

## Package format (`.mff`)

A ZIP archive (method = store) containing `info.json` and raw image files:

```json
{ "version_number": "5.0.0.2084", "date": "2023_05_30",
  "images": [ {"image_num":4, "file_name":"userwavetable_factory_v1_3__20211015.bin"},
              {"image_num":2, "file_name":"nanowave_iochip_matrix__fw1_0_0_1857__2023_05_29.bin"},
              {"image_num":3, "file_name":"nanowave_iochip_kbd__fw1_0_1_1857__2023_05_29.bin"},
              {"image_num":0, "file_name":"nanowave_main__fw5_0_0_2084__2023_05_30.bin"},
              {"image_num":1, "file_name":"nanowave_iochip_oled__fw1_0_0_1905__2023_05_29.bin"} ] }
```

Images are unencrypted Cortex-M binaries with a 64-byte header (first byte = image id, then a
byte that is probably a checksum/version, then zeros).  MCC sends each file verbatim, header
included.  MCC flashes the images in `info.json` order (it stores them in a vector and iterates
it; no sorting).  5.0.0.2084 is the latest firmware Arturia publishes.

## Transport: USB DFU 1.1 with three Arturia class requests

The MicroFreak keeps VID `0x1C75` / PID `0x0601` in both normal and DFU mode.  MCC never uses
MIDI SysEx for the MicroFreak update (its `MFreakDevManager::sendFirmwareUpdateMsg` is empty);
everything goes through libusb.

| Step | Request (bmRequestType / bRequest) | wValue | wIndex | Data |
|------|------------------------------------|--------|--------|------|
| Enter DFU | `0x21 / 0xF2` | 0 | DFU interface number (runtime, class 0xFE sub 0x01) | none |
| (wait for re-enumeration; MCC polls for PID 0x0601 every 180 ms) | | | | |
| Select image | `0x21 / 0xF4` | `image_num` | 0 | none |
| Download block | `0x21 / 0x01` (DFU_DNLOAD) | block index from 0 | 0 | `wTransferSize` bytes |
| Poll | `0xA1 / 0x03` (DFU_GETSTATUS) | 0 | 0 | 6 bytes in; repeat while bState == dfuDNBUSY; dfuERROR = fail |
| End of image | `0x21 / 0x01` with zero length, then GETSTATUS | | | |
| Repeat select/download for every image | | | | |
| Leave DFU | `0x21 / 0xF3` | 0 | 0 | none; then GETSTATUS; device reboots |

`wTransferSize` is read from the DFU functional descriptor (type 0x21) that follows the DFU
interface descriptor, exactly as dfu-util does.  MCC claims interface 0 in DFU mode and uses
wIndex 0 for all DFU-mode requests.  MCC maps DFU states to: dfuDNBUSY = retry, dfuERROR = fail,
dfuMANIFEST* = done, everything else = continue.

Vendor requests 0xF2/0xF3/0xF4 are why plain `dfu-util` cannot do this on its own, although
`dfu-util -l` is still handy to confirm the device shows a DFU interface.

## Linux usage

```sh
# one-time: allow user access to the synth (then replug)
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="1c75", ATTR{idProduct}=="0601", MODE="0660", GROUP="plugdev", TAG+="uaccess"' \
  | sudo tee /etc/udev/rules.d/70-arturia-microfreak.rules
sudo udevadm control --reload && sudo udevadm trigger

./venv/bin/python -I mf_dfu.py info                      # check interfaces, mode, descriptor
./venv/bin/python -I mf_dfu.py plan microfreak_Firmware_Update_5.0.0.2084.mff
./venv/bin/python -I mf_dfu.py flash microfreak_Firmware_Update_5.0.0.2084.mff
```

Verified on hardware 2026-11-07: full 5.0.0.2084 flash succeeded (each image ends in dfuIDLE, LEAVE-DFU answers dfuMANIFEST-WAIT-RESET, synth reboots on its own after a few seconds; runtime-mode GETSTATUS stalls, bInterfaceProtocol is 2 in both modes).

Recovery: if an update is interrupted the device should still be in DFU mode (same PID);
rerun `flash`.  `leave-dfu` reboots it; `enter-dfu` and `status` are for diagnostics.

## Browser (WebUSB) feasibility

All of the above is control transfers on a class 0xFE interface, which WebUSB permits
(the blocklist covers audio/HID/mass-storage/etc., not application-specific class 0xFE).
A page would call `device.controlTransferOut({requestType:'class', recipient:'interface',
request:0xF2, value:0, index:ifnum})` and so on.  On Linux the same udev permission is needed,
and the MIDI interface must not be claimed (the kernel owns it).  `mf_dfu.py` is the reference.
