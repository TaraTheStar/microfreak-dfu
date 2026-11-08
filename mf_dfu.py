#!/usr/bin/env python3
"""
mf_dfu.py - Arturia MicroFreak firmware updater for Linux (no MIDI Control Center needed).

Protocol reverse-engineered from MIDI Control Center 1.23.0.134 (Arturia::DFUUpdater /
Arturia::USB::LibusbDevice).  The update is plain USB DFU 1.1 plus three vendor class
requests that Arturia's bootloader understands.  See docs/protocol.md next to this file.

    USB device ......... VID 0x1C75 PID 0x0601 (same PID in normal and DFU mode)
    DFU interface ...... bInterfaceClass 0xFE, bInterfaceSubClass 0x01
    0x21 / 0xF2 ........ ENTER DFU   (sent to the runtime DFU interface, device re-enumerates)
    0x21 / 0xF4 ........ SELECT IMAGE (wValue = image_num from info.json)
    0x21 / 0x01 ........ DFU_DNLOAD  (wValue = block number, wTransferSize bytes per block)
    0xA1 / 0x03 ........ DFU_GETSTATUS (6 bytes; poll while state == dfuDNBUSY)
    0x21 / 0x01 len 0 .. end of image
    0x21 / 0xF3 ........ LEAVE DFU   (device reboots into the application)

Firmware package (.mff) is a stored ZIP containing info.json + raw image files.  Images are
flashed in the order they appear in info.json, exactly like MCC does.

Usage:
    mf_dfu.py info                     show device / DFU descriptors / status
    mf_dfu.py plan  FILE.mff           show what would be flashed, no USB access
    mf_dfu.py enter-dfu                switch the synth into DFU mode
    mf_dfu.py status                   DFU_GETSTATUS
    mf_dfu.py flash FILE.mff [--yes]   enter DFU if needed, flash all images, reboot
    mf_dfu.py leave-dfu                reboot back into the application

Run with a udev rule granting access to 1c75:0601, or with sudo.
"""
import argparse
import io
import json
import struct
import sys
import time
import zipfile

try:
    import usb.core
    import usb.util
except ImportError:
    sys.exit("pyusb is required:  pip install pyusb   (or apt install python3-usb)")

VID, PID = 0x1C75, 0x0601

# bmRequestType
OUT_CLASS_IF = 0x21
IN_CLASS_IF = 0xA1
# standard DFU requests
DFU_DETACH, DFU_DNLOAD, DFU_UPLOAD, DFU_GETSTATUS, DFU_CLRSTATUS, DFU_GETSTATE, DFU_ABORT = range(7)
# Arturia vendor class requests
ART_ENTER_DFU = 0xF2
ART_LEAVE_DFU = 0xF3
ART_SELECT_IMAGE = 0xF4

DFU_STATES = [
    "appIDLE", "appDETACH", "dfuIDLE", "dfuDNLOAD-SYNC", "dfuDNBUSY", "dfuDNLOAD-IDLE",
    "dfuMANIFEST-SYNC", "dfuMANIFEST", "dfuMANIFEST-WAIT-RESET", "dfuUPLOAD-IDLE", "dfuERROR",
]
DFU_STATUS = [
    "OK", "errTARGET", "errFILE", "errWRITE", "errERASE", "errCHECK_ERASED", "errPROG",
    "errVERIFY", "errADDRESS", "errNOTDONE", "errFIRMWARE", "errVENDOR", "errUSBR", "errPOR",
    "errUNKNOWN", "errSTALLEDPKT",
]
ST_DNBUSY, ST_ERROR = 4, 10

CTRL_TIMEOUT_MS = 5000
DNLOAD_TIMEOUT_MS = 10000


class DfuError(Exception):
    pass


# --------------------------------------------------------------------------- firmware package
def load_package(path):
    """Return (version, [(image_num, name, bytes), ...]) in info.json order.  Nothing is
    written to disk; the archive is untrusted input and is only read into memory."""
    with open(path, "rb") as f:
        blob = f.read()
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = set(zf.namelist())
    if "info.json" not in names:
        raise DfuError("not a MicroFreak firmware package: info.json missing")
    info = json.loads(zf.read("info.json").decode("utf-8"))
    images = []
    for entry in info.get("images", []):
        num = int(entry["image_num"])
        name = str(entry["file_name"])
        if name not in names or "/" in name or name.startswith("."):
            raise DfuError(f"info.json references missing/odd member {name!r}")
        data = zf.read(name)
        if not data:
            raise DfuError(f"image {name!r} is empty")
        images.append((num, name, data))
    if not images:
        raise DfuError("info.json lists no images")
    return str(info.get("version_number", "?")), images


# --------------------------------------------------------------------------- USB helpers
def find_device():
    return usb.core.find(idVendor=VID, idProduct=PID)


def find_all_devices():
    return list(usb.core.find(find_all=True, idVendor=VID, idProduct=PID))


def dfu_interface(dev):
    """Return (interface, functional_descriptor_bytes or None) for the DFU interface."""
    cfg = dev.get_active_configuration()
    for intf in cfg:
        if intf.bInterfaceClass == 0xFE and intf.bInterfaceSubClass == 0x01:
            func = None
            extra = bytes(intf.extra_descriptors or b"")
            i = 0
            while i + 2 <= len(extra):
                ln, typ = extra[i], extra[i + 1]
                if ln == 0:
                    break
                if typ == 0x21 and ln >= 7:
                    func = extra[i:i + ln]
                i += ln
            return intf, func
    return None, None


def has_midi_interface(dev):
    cfg = dev.get_active_configuration()
    return any(i.bInterfaceClass == 0x01 for i in cfg)


def in_dfu_mode(dev):
    """The MicroFreak reports bInterfaceProtocol 2 on its DFU interface even during normal
    operation, so the protocol byte is useless.  In normal mode the configuration also carries
    the USB-MIDI interfaces (class 0x01); in DFU mode it does not."""
    intf, _ = dfu_interface(dev)
    if intf is None:
        return False
    return not has_midi_interface(dev)


def parse_functional(func):
    if func is None or len(func) < 7:
        return None
    bm = func[2]
    detach, xfer = struct.unpack_from("<HH", func, 3)
    ver = struct.unpack_from("<H", func, 7)[0] if len(func) >= 9 else None
    return {
        "bmAttributes": bm,
        "canDownload": bool(bm & 1),
        "canUpload": bool(bm & 2),
        "manifestationTolerant": bool(bm & 4),
        "willDetach": bool(bm & 8),
        "wDetachTimeout": detach,
        "wTransferSize": xfer,
        "bcdDFUVersion": ver,
    }


def claim(dev, ifnum):
    try:
        if dev.is_kernel_driver_active(ifnum):
            dev.detach_kernel_driver(ifnum)
    except (usb.core.USBError, NotImplementedError):
        pass
    usb.util.claim_interface(dev, ifnum)


def release(dev, ifnum):
    try:
        usb.util.release_interface(dev, ifnum)
    except usb.core.USBError:
        pass


def get_status(dev, ifnum):
    """Returns dict(status, state, poll_ms)."""
    raw = dev.ctrl_transfer(IN_CLASS_IF, DFU_GETSTATUS, 0, ifnum, 6, CTRL_TIMEOUT_MS)
    if len(raw) != 6:
        raise DfuError(f"DFU_GETSTATUS returned {len(raw)} bytes")
    status = raw[0]
    poll = raw[1] | (raw[2] << 8) | (raw[3] << 16)
    state = raw[4]
    return {"status": status, "state": state, "poll_ms": poll}


def fmt_status(s):
    st = DFU_STATUS[s["status"]] if s["status"] < len(DFU_STATUS) else hex(s["status"])
    sta = DFU_STATES[s["state"]] if s["state"] < len(DFU_STATES) else hex(s["state"])
    return f"status={st} state={sta} poll={s['poll_ms']}ms"


def wait_for(predicate, timeout_s, what):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        try:
            r = predicate()
            if r:
                return r
        except usb.core.USBError:
            pass
        time.sleep(0.5)
    raise DfuError(f"timed out waiting for {what}")


# --------------------------------------------------------------------------- DFU operations
def enter_dfu(dev):
    intf, _ = dfu_interface(dev)
    if intf is None:
        raise DfuError("no DFU interface (class 0xFE/0x01) found on the device")
    ifnum = intf.bInterfaceNumber
    print(f"Sending ENTER-DFU (0xF2) to interface {ifnum} ...")
    claim(dev, ifnum)
    try:
        dev.ctrl_transfer(OUT_CLASS_IF, ART_ENTER_DFU, 0, ifnum, None, CTRL_TIMEOUT_MS)
    finally:
        release(dev, ifnum)
        usb.util.dispose_resources(dev)
    print("Waiting for the device to re-enumerate in DFU mode ...")
    time.sleep(1.0)

    def _ready():
        d = find_device()
        return d if (d is not None and in_dfu_mode(d)) else None

    d = wait_for(_ready, 30, "DFU-mode device")
    print("Device is in DFU mode.")
    return d


def leave_dfu(dev):
    intf, _ = dfu_interface(dev)
    ifnum = intf.bInterfaceNumber if intf is not None else 0
    print(f"Sending LEAVE-DFU (0xF3) to interface {ifnum} ... the synth should reboot.")
    claim(dev, ifnum)
    try:
        dev.ctrl_transfer(OUT_CLASS_IF, ART_LEAVE_DFU, 0, ifnum, None, CTRL_TIMEOUT_MS)
        try:
            print("  " + fmt_status(get_status(dev, ifnum)))
        except usb.core.USBError:
            pass  # device typically disconnects right away
    finally:
        release(dev, ifnum)
        usb.util.dispose_resources(dev)
    # The synth answers dfuMANIFEST-WAIT-RESET and reboots by itself a few seconds later.
    # If it is still in DFU mode after that, fall back to a USB bus reset like MCC does.
    print("Waiting for the synth to reboot into normal mode ...")
    t0 = time.time()
    while time.time() - t0 < 20:
        time.sleep(1.0)
        d = find_device()
        if d is not None and not in_dfu_mode(d):
            print("Synth is back in normal mode.")
            return
    d = find_device()
    if d is not None and in_dfu_mode(d):
        print("Still in DFU mode; issuing a USB bus reset ...")
        try:
            d.reset()
        except usb.core.USBError:
            pass
        usb.util.dispose_resources(d)
        wait_for(lambda: (lambda x: x if x is not None and not in_dfu_mode(x) else None)(find_device()),
                 20, "synth to re-enumerate in normal mode")
        print("Synth is back in normal mode.")


def download_image(dev, ifnum, xfer, image_num, name, data):
    total = len(data)
    print(f"Image {image_num}: {name} ({total} bytes), block size {xfer}")
    # SELECT IMAGE
    dev.ctrl_transfer(OUT_CLASS_IF, ART_SELECT_IMAGE, image_num, ifnum, None, CTRL_TIMEOUT_MS)

    def settle():
        s = get_status(dev, ifnum)
        while s["state"] == ST_DNBUSY:
            time.sleep(min(s["poll_ms"], 2000) / 1000.0 if s["poll_ms"] else 0.005)
            s = get_status(dev, ifnum)
        if s["state"] == ST_ERROR or s["status"] != 0:
            raise DfuError(f"device reported an error: {fmt_status(s)}")
        return s

    block = 0
    sent = 0
    t0 = time.time()
    while sent < total:
        chunk = data[sent:sent + xfer]
        n = dev.ctrl_transfer(OUT_CLASS_IF, DFU_DNLOAD, block, ifnum, chunk, DNLOAD_TIMEOUT_MS)
        if n != len(chunk):
            raise DfuError(f"short DNLOAD: sent {n} of {len(chunk)} bytes at block {block}")
        settle()
        sent += len(chunk)
        block += 1
        pct = 100.0 * sent / total
        print(f"\r  {sent}/{total} bytes ({pct:5.1f}%)", end="", flush=True)
    # zero-length DNLOAD = end of image
    dev.ctrl_transfer(OUT_CLASS_IF, DFU_DNLOAD, block, ifnum, b"", DNLOAD_TIMEOUT_MS)
    s = get_status(dev, ifnum)
    print(f"\n  done in {time.time() - t0:.1f}s, {fmt_status(s)}")
    if s["state"] == ST_ERROR or s["status"] != 0:
        raise DfuError(f"device reported an error after image end: {fmt_status(s)}")


# --------------------------------------------------------------------------- commands
def cmd_info(_args):
    devs = find_all_devices()
    if not devs:
        print(f"No device {VID:04x}:{PID:04x} found. Is the MicroFreak connected over USB?")
        return 1
    for dev in devs:
        print(f"Found {VID:04x}:{PID:04x} bus {dev.bus} addr {dev.address} bcdDevice {dev.bcdDevice:#06x}")
        try:
            print(f"  manufacturer: {usb.util.get_string(dev, dev.iManufacturer)!r}")
            print(f"  product:      {usb.util.get_string(dev, dev.iProduct)!r}")
            if dev.iSerialNumber:
                print(f"  serial:       {usb.util.get_string(dev, dev.iSerialNumber)!r}")
        except (usb.core.USBError, ValueError) as e:
            print(f"  (could not read string descriptors: {e}; check udev permissions / try sudo)")
        cfg = dev.get_active_configuration()
        for intf in cfg:
            print(f"  interface {intf.bInterfaceNumber} alt {intf.bAlternateSetting}: "
                  f"class {intf.bInterfaceClass:#04x} sub {intf.bInterfaceSubClass:#04x} "
                  f"proto {intf.bInterfaceProtocol:#04x}")
        intf, func = dfu_interface(dev)
        if intf is None:
            print("  no DFU interface found")
            continue
        fd = parse_functional(func)
        mode = "DFU mode" if in_dfu_mode(dev) else "runtime (normal operation)"
        print(f"  DFU interface: {intf.bInterfaceNumber}  mode: {mode}")
        if fd:
            print(f"  DFU functional descriptor: {fd}")
        else:
            print("  DFU functional descriptor: not present in interface extra descriptors")
        if in_dfu_mode(dev):
            try:
                claim(dev, intf.bInterfaceNumber)
                print("  " + fmt_status(get_status(dev, intf.bInterfaceNumber)))
            except usb.core.USBError as e:
                print(f"  GETSTATUS failed: {e}")
            finally:
                release(dev, intf.bInterfaceNumber)
    return 0


def cmd_plan(args):
    version, images = load_package(args.file)
    print(f"Package version {version}; images in flash order:")
    for num, name, data in images:
        print(f"  image_num {num}: {name} ({len(data)} bytes) header {data[:8].hex()}")
    return 0


def cmd_enter(_args):
    dev = find_device()
    if dev is None:
        print("device not found")
        return 1
    if in_dfu_mode(dev):
        print("already in DFU mode")
        return 0
    enter_dfu(dev)
    return 0


def cmd_status(_args):
    dev = find_device()
    if dev is None:
        print("device not found")
        return 1
    intf, _ = dfu_interface(dev)
    if intf is None:
        print("no DFU interface")
        return 1
    if not in_dfu_mode(dev):
        print("device is in runtime mode; GETSTATUS is only meaningful in DFU mode")
    claim(dev, intf.bInterfaceNumber)
    try:
        print(fmt_status(get_status(dev, intf.bInterfaceNumber)))
    finally:
        release(dev, intf.bInterfaceNumber)
    return 0


def cmd_leave(_args):
    dev = find_device()
    if dev is None:
        print("device not found")
        return 1
    leave_dfu(dev)
    return 0


def cmd_flash(args):
    version, images = load_package(args.file)
    if args.only is not None:
        images = [im for im in images if im[0] in args.only]
        if not images:
            raise DfuError("--only selected no images")
    print(f"Firmware package version {version}")
    for num, name, data in images:
        print(f"  will flash image_num {num}: {name} ({len(data)} bytes)")
    if not args.yes:
        ans = input("Proceed? Do not unplug the synth during the update. [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("aborted")
            return 1

    dev = find_device()
    if dev is None:
        raise DfuError("device not found")
    if not in_dfu_mode(dev):
        dev = enter_dfu(dev)
    intf, func = dfu_interface(dev)
    ifnum = intf.bInterfaceNumber
    fd = parse_functional(func)
    xfer = args.block_size or (fd["wTransferSize"] if fd else 0)
    if not xfer:
        raise DfuError("could not determine wTransferSize; pass --block-size")
    if fd and not fd["canDownload"]:
        raise DfuError("DFU functional descriptor says download is not supported")

    claim(dev, ifnum)
    try:
        s = get_status(dev, ifnum)
        print("Initial " + fmt_status(s))
        if s["state"] == ST_ERROR:
            print("Clearing error state ...")
            dev.ctrl_transfer(OUT_CLASS_IF, DFU_CLRSTATUS, 0, ifnum, None, CTRL_TIMEOUT_MS)
            print("  " + fmt_status(get_status(dev, ifnum)))
        for num, name, data in images:
            download_image(dev, ifnum, xfer, num, name, data)
    finally:
        release(dev, ifnum)

    if args.no_reboot:
        print("All images written. Device left in DFU mode (--no-reboot).")
        return 0
    leave_dfu(dev)
    print("Update finished. The synth should now reboot with the new firmware.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info").set_defaults(fn=cmd_info)
    p = sub.add_parser("plan"); p.add_argument("file"); p.set_defaults(fn=cmd_plan)
    sub.add_parser("enter-dfu").set_defaults(fn=cmd_enter)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("leave-dfu").set_defaults(fn=cmd_leave)
    p = sub.add_parser("flash")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true", help="skip confirmation prompt")
    p.add_argument("--only", type=lambda s: [int(x) for x in s.split(",")],
                   help="comma-separated image_num list to flash (default: all, in info.json order)")
    p.add_argument("--block-size", type=int, help="override wTransferSize")
    p.add_argument("--no-reboot", action="store_true", help="do not send LEAVE-DFU at the end")
    p.set_defaults(fn=cmd_flash)
    args = ap.parse_args()
    try:
        return args.fn(args)
    except DfuError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except usb.core.USBError as e:
        print(f"USB error: {e}", file=sys.stderr)
        if "Access denied" in str(e) or "Permission" in str(e) or getattr(e, "errno", None) == 13:
            print("Hint: add a udev rule for 1c75:0601 (see docs/protocol.md) or run with sudo.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
