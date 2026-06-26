#!/usr/bin/env python3
# vbt_unlock.py - Intel i915 VBT HDMI cap-lift tool
# Target: Intel i915 laptops (e.g. Alder Lake) on Fedora whose VBT caps the external HDMI port to 165 MHz.
#
# Lifts the artificial 165 MHz TMDS cap on the external HDMI port by overriding the VBT
# via the i915.vbt_firmware kernel parameter. OS-level driver override only: never touches
# BIOS flash, BootGuard-safe, fully reversible.
#
# Safety model (Fedora BLS, separate entry + grubenv next_entry):
#   - A separate, non-default BLS entry adds the kernel arg, booted ONCE via grubenv
#     next_entry (consumed at the GRUB menu, before the kernel loads). A power-cycle
#     returns to the STOCK default entry automatically.
#   - The stock default entry is NEVER modified.
#
# Run privileged subcommands with sudo. `setmode` must run as your normal user (GNOME session).

import argparse
import datetime
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

# Constants

DEFAULT_WORKDIR = "/var/lib/vbt-unlock"

FW_DIR = "/lib/firmware/i915"
FW_NAME = "vbt_patched.bin"
FW_REL = "i915/vbt_patched.bin"                 # name passed to request_firmware()
FW_DEST = os.path.join(FW_DIR, FW_NAME)
KERNEL_ARG = f"i915.vbt_firmware={FW_REL}"
DRACUT_CONF = "/etc/dracut.conf.d/99-vbt-unlock.conf"
BLS_DIR = "/boot/loader/entries"
BLS_SUFFIX = "vbtpatched"
ENTRY_TITLE_TAG = "VBT HDMI Unlock TEST"

# Target external-HDMI child device in the VBT general-definitions block.
TARGET_HANDLE = 0x0004                            # EFP1
TARGET_DEVTYPE = 0x60D2                           # DEVICE_TYPE_HDMI (some decoders label it "DVI-D")
TARGET_DVO_PORT = 7                               # DVO_PORT_DPB (cross-check only)
HDMI_BYTE_CHILD_OFF = 7                           # hdmi_level_shifter(5) + hdmi_max_data_rate(3)
CAP_RATES = {1, 2, 3, 4, 5}                       # any explicit non-platform rate is a cap we can lift (0 = platform max = uncapped)
RATE_CHOICES = {"platform": 0, "594": 3, "340": 4, "300": 5, "297": 1, "165": 2}  # --target-rate name -> rate field value

RATE_TXT = {0: "platform max (0x00)", 1: "297 MHz", 2: "165 MHz", 3: "594 MHz", 4: "340 MHz", 5: "300 MHz"}

# TMDS clocks (kHz) tracked for verify/setmode reporting.
CLOCK_TARGETS = {
    241500: "1440p60 (~241.5 MHz, CVT-RB)",
    297000: "1080p120 (297 MHz)",
    337500: "1080p144 (337.5 MHz)",
}
CAP_CLOCK = 165000

RESET = "\033[0m"; BOLD = "\033[1m"; RED = "\033[31m"; GRN = "\033[32m"; YEL = "\033[33m"; CYN = "\033[36m"


# Small utilities

def c(s, color):
    return f"{color}{s}{RESET}" if sys.stdout.isatty() else str(s)

def info(msg):  print(f"{c('•', CYN)} {msg}")
def good(msg):  print(f"{c('✓', GRN)} {msg}")
def warn(msg):  print(f"{c('!', YEL)} {msg}")
def err(msg):   print(f"{c('✗', RED)} {msg}", file=sys.stderr)

def die(msg, code=1):
    err(msg)
    sys.exit(code)

def now_stamp():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def require_root():
    if os.geteuid() != 0:
        die("This subcommand needs root. Re-run with: sudo " + " ".join(sys.argv))

def refuse_root():
    if os.geteuid() == 0:
        die("Run `setmode` as your NORMAL user (inside your GNOME session), NOT with sudo.\n"
            "  gdctl talks to your user session over D-Bus; root has no session.")

def which_first(names):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None

def run(cmd, dry_run=False, check=True, capture=False, log=None):
    """Run a command. Honors --dry-run for mutating steps."""
    printable = " ".join(cmd)
    if dry_run:
        print(f"  {c('[dry-run]', YEL)} {printable}")
        if log:
            log.write(f"[dry-run] {printable}\n")
        return None
    if log:
        log.write(f"$ {printable}\n")
    res = subprocess.run(cmd, text=True,
                         stdout=subprocess.PIPE if capture else None,
                         stderr=subprocess.STDOUT if capture else None)
    if log and capture and res.stdout:
        log.write(res.stdout + "\n")
    if check and res.returncode != 0:
        out = (res.stdout or "") if capture else ""
        die(f"command failed ({res.returncode}): {printable}\n{out}")
    return res

def read_text(path):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return None

def sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# VBT discovery + parsing (no hardcoded offsets, everything located by structure)

def find_vbt_debugfs():
    """Return path to i915_vbt under debugfs (PCI address varies across machines)."""
    cands = sorted(glob.glob("/sys/kernel/debug/dri/*/i915_vbt"))
    if not cands:
        die("Could not find i915_vbt under /sys/kernel/debug/dri/*/.\n"
            "  - Is debugfs mounted? (mount -t debugfs none /sys/kernel/debug)\n"
            "  - Is the i915 driver bound? (lspci -k | grep -A3 VGA)")
    # Prefer a node next to an i915 marker; otherwise take the first.
    for p in cands:
        d = os.path.dirname(p)
        if os.path.exists(os.path.join(d, "i915_display_info")):
            return p
    return cands[0]


class VbtLocation:
    """Result of locating the HDMI cap byte inside a VBT blob."""
    def __init__(self):
        self.file_offset = None        # absolute offset of the HDMI byte in the file
        self.current = None
        self.child_start = None        # absolute offset of the target child device struct
        self.child_dev_size = None
        self.num_children = None
        self.handle = None
        self.devtype = None
        self.dvo_port = None
        self.vbt_version = None
        self.bdb_version = None

    def decode(self, byte):
        rate = (byte >> 5) & 0x07
        ls = byte & 0x1F
        return rate, ls

    def describe(self, byte):
        rate, ls = self.decode(byte)
        return f"0x{byte:02x}  ->  HDMI max data rate = {RATE_TXT.get(rate, hex(rate))}, level shifter = 0x{ls:02x}"


def make_patched_byte(current, target_rate=0):
    """Set the rate field (top 3 bits) to target_rate, keep the level shifter (low 5 bits)."""
    return ((target_rate & 0x07) << 5) | (current & 0x1F)


def locate_hdmi_byte(data, handle=TARGET_HANDLE, devtype=TARGET_DEVTYPE):
    """Parse the VBT, find the HDMI child device, return the location of the cap byte.

    Uses two independent methods and requires them to agree: a structural parse of the
    BDB_GENERAL_DEFINITIONS child-device array, and a unique signature search for the
    child header (handle+device_type). handle/devtype default to the external HDMI child
    (EFP1 / DEVICE_TYPE_HDMI) but can be overridden for non-standard VBT layouts.
    Robust to a re-dump with different absolute offsets; refuses on any ambiguity.
    """
    sig = struct.pack("<HH", handle, devtype)
    if len(data) < 48 or data[:4] != b"$VBT":
        die("Not a valid VBT: missing '$VBT' signature.")

    # vbt_header
    vbt_version = struct.unpack_from("<H", data, 20)[0]
    bdb_offset = struct.unpack_from("<I", data, 28)[0]
    if bdb_offset + 22 > len(data):
        die("VBT bdb_offset out of range.")

    # bdb_header
    if data[bdb_offset:bdb_offset + 15] != b"BIOS_DATA_BLOCK":
        die("BDB signature 'BIOS_DATA_BLOCK' not found at bdb_offset.")
    bdb_version = struct.unpack_from("<H", data, bdb_offset + 16)[0]
    bdb_header_size = struct.unpack_from("<H", data, bdb_offset + 18)[0]
    bdb_size = struct.unpack_from("<H", data, bdb_offset + 20)[0]
    bdb_end = bdb_offset + bdb_size

    # walk BDB blocks, find id==2 (BDB_GENERAL_DEFINITIONS)
    pos = bdb_offset + bdb_header_size
    gd_data_start = gd_size = None
    while pos + 3 <= min(bdb_end, len(data)):
        block_id = data[pos]
        block_size = struct.unpack_from("<H", data, pos + 1)[0]
        block_data = pos + 3
        if block_id == 2:
            if block_size == 0:
                die("BDB_GENERAL_DEFINITIONS block has zero size (corrupted VBT).")
            gd_data_start, gd_size = block_data, block_size
            break
        if block_size == 0:
            die(f"BDB block {block_id} has zero size (corrupted VBT).")
        pos = block_data + block_size
    if gd_data_start is None:
        die("BDB_GENERAL_DEFINITIONS (block id 2) not found.")

    gd_end = gd_data_start + gd_size
    if gd_end > len(data):
        die("General-definitions block extends past end of VBT.")

    # bdb_general_definitions header is 5 bytes; offsetof(devices)==5 in the __packed struct:
    #   crt_ddc_gmbus_pin(1) | dpms bitfield(1) | boot_display[2] | child_dev_size(1) | devices[]
    child_dev_size = data[gd_data_start + 4]
    if not (16 <= child_dev_size <= 64):
        die(f"Implausible child_dev_size={child_dev_size}; VBT layout assumption may be wrong. Aborting.")
    devices_start = gd_data_start + 5
    avail = gd_end - devices_start
    num_children = avail // child_dev_size

    # structural scan for the matching child
    struct_child = None
    for i in range(num_children):
        cs = devices_start + i * child_dev_size
        h = struct.unpack_from("<H", data, cs)[0]
        dt = struct.unpack_from("<H", data, cs + 2)[0]
        if h == handle and dt == devtype:
            if struct_child is not None:
                die("Multiple child devices match the target handle/devtype - ambiguous, refusing.")
            struct_child = cs

    # signature search within the general-definitions block only
    sig_hits = []
    start = gd_data_start
    while True:
        idx = data.find(sig, start, gd_end)
        if idx == -1:
            break
        sig_hits.append(idx)
        start = idx + 1
    # keep only child-aligned hits
    aligned = [h for h in sig_hits if (h - devices_start) % child_dev_size == 0]

    if struct_child is None and not aligned:
        die("Could not find the HDMI child device (target handle/devtype).\n"
            "  Decode the dump with intel_vbt_decode and inspect the HDMI child manually.")
    if len(aligned) > 1:
        die(f"Signature found at multiple child-aligned offsets {aligned} - ambiguous, refusing.")
    sig_child = aligned[0] if aligned else None

    # reconcile the two methods
    if struct_child is not None and sig_child is not None and struct_child != sig_child:
        die(f"Structural parse (child@{struct_child:#x}) disagrees with signature search "
            f"(child@{sig_child:#x}). Refusing to guess.")
    child_start = struct_child if struct_child is not None else sig_child

    # Matched child must fit wholly inside the block and the +7 cap byte must be in-bounds.
    if child_start + child_dev_size > gd_end:
        die("Matched child device is truncated within the general-definitions block - refusing.")
    if child_start + HDMI_BYTE_CHILD_OFF >= len(data):
        die("Cap byte would be past the end of the VBT - refusing.")

    loc = VbtLocation()
    loc.child_start = child_start
    loc.child_dev_size = child_dev_size
    loc.num_children = num_children
    loc.handle = struct.unpack_from("<H", data, child_start)[0]
    loc.devtype = struct.unpack_from("<H", data, child_start + 2)[0]
    # dvo_port (child offset 16) confirms this is the DP-B port; only valid when the child is
    # larger than 16 bytes. Callers gate on it (baseline warns, patch refuses).
    if child_dev_size > 16 and child_start + 16 < gd_end:
        loc.dvo_port = data[child_start + 16]
    loc.file_offset = child_start + HDMI_BYTE_CHILD_OFF
    loc.current = data[loc.file_offset]
    loc.vbt_version = vbt_version
    loc.bdb_version = bdb_version
    return loc


def maybe_intel_vbt_decode(vbt_path, workdir, log=None):
    """Run intel_vbt_decode if available; save output. Returns path or None."""
    tool = which_first(["intel_vbt_decode"])
    if not tool:
        warn("intel_vbt_decode not found (igt-gpu-tools). Using built-in decoder only.\n"
             "  To install:  sudo dnf install igt-gpu-tools")
        return None
    out_path = os.path.join(workdir, os.path.basename(vbt_path) + ".decode.txt")
    res = subprocess.run([tool, "--file", vbt_path], text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    with open(out_path, "w") as f:
        f.write(res.stdout)
    if log:
        log.write(f"$ {tool} --file {vbt_path}  -> {out_path}\n")
    return out_path


# Display-info parsing

def display_info_path():
    vbt = find_vbt_debugfs()
    p = os.path.join(os.path.dirname(vbt), "i915_display_info")
    return p if os.path.exists(p) else None

def connector_clocks_from_display_info(text, connector="HDMI-A-1"):
    """Extract pixel/TMDS clocks (kHz) associated with the HDMI connector block."""
    if not text:
        return []
    clocks = set()
    blocks = re.split(r"(?=^connector \d+:)", text, flags=re.M)
    # word-boundary match so "HDMI-A-1" doesn't also select "HDMI-A-12"
    cpat = re.compile(rf"{re.escape(connector)}\b")
    section = "\n".join(b for b in blocks if cpat.search(b)) or text
    for m in re.finditer(r"(?:clock|crtc clock|pixel rate)[^\d]*(\d{4,7})", section):
        clocks.add(int(m.group(1)))
    # also pick up "WxH ... 297000" style mode dumps
    for m in re.finditer(r"\b(\d{5,7})\b", section):
        v = int(m.group(1))
        if 25000 <= v <= 600000:
            clocks.add(v)
    return sorted(clocks)

def sysfs_connector_modes(connector="HDMI-A-1"):
    for d in glob.glob(f"/sys/class/drm/card*-{connector}"):
        m = read_text(os.path.join(d, "modes"))
        if m:
            return d, [l for l in m.splitlines() if l.strip()]
    return None, []


# Workdir / state

def ensure_workdir(path):
    os.makedirs(path, exist_ok=True)
    return path

def state_path(workdir):
    return os.path.join(workdir, "state.json")

def load_state(workdir):
    p = state_path(workdir)
    if os.path.exists(p):
        try:
            with open(p) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_state(workdir, state):
    state["updated"] = now_stamp()
    with open(state_path(workdir), "w") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())

def open_log(workdir):
    return open(os.path.join(workdir, "vbt-unlock.log"), "a")


# Subcommand: baseline

def cmd_baseline(args):
    require_root()
    wd = ensure_workdir(args.workdir)
    log = open_log(wd)
    log.write(f"\n===== baseline @ {now_stamp()} =====\n")
    state = load_state(wd)

    vbt_src = find_vbt_debugfs()
    orig = os.path.join(wd, "vbt_orig.bin")
    with open(vbt_src, "rb") as f:
        data = f.read()
    with open(orig, "wb") as f:
        f.write(data)
    good(f"Dumped VBT: {vbt_src} -> {orig}  ({len(data)} bytes, sha256 {sha256(orig)[:16]}…)")

    loc = locate_hdmi_byte(data, args.handle, args.devtype)
    info(f"VBT version {loc.vbt_version}, BDB version {loc.bdb_version}, "
         f"child_dev_size={loc.child_dev_size}, {loc.num_children} child devices")
    info(f"Target child (HDMI): handle=0x{loc.handle:04x}, devtype=0x{loc.devtype:04x}, "
         f"dvo_port={loc.dvo_port} (expect {args.dvo_port})")
    if args.dvo_port >= 0 and loc.dvo_port is not None and loc.dvo_port != args.dvo_port:
        warn(f"dvo_port is {loc.dvo_port}, not {args.dvo_port}. `patch` will refuse unless you pass "
             "a matching --dvo-port - inspect the decode to confirm the right child device.")
    print(f"    HDMI cap byte at file offset 0x{loc.file_offset:x}: {loc.describe(loc.current)}")
    rate, _ls = loc.decode(loc.current)
    if rate in CAP_RATES:
        good(f"Cap byte reads {RATE_TXT[rate]} (an artificial cap). Ready to patch (lift to platform max).")
    elif rate == 0:
        warn("Rate field already reads 'platform max' (0) - not capped, or already patched. Nothing to lift.")
    else:
        warn(f"Unexpected rate value {rate}. Inspect the decode before patching.")

    dec = maybe_intel_vbt_decode(orig, wd, log)
    if dec:
        good(f"intel_vbt_decode output saved: {dec}")

    # snapshot validated modes for HDMI-A-1
    di = display_info_path()
    di_text = read_text(di) if di else None
    if di_text:
        snap = os.path.join(wd, "display_info_baseline.txt")
        with open(snap, "w") as f:
            f.write(di_text)
        clocks = connector_clocks_from_display_info(di_text)
        good(f"Saved i915_display_info -> {snap}")
        hi = [k for k in clocks if k > CAP_CLOCK]
        info(f"Clocks seen on/around HDMI-A-1: {clocks if clocks else 'none parsed'}")
        info(f"Clocks above the {CAP_CLOCK} kHz cap currently present: {hi if hi else 'NONE (as expected)'}")
    else:
        warn("i915_display_info not available; skipping mode snapshot.")

    cdir, modes = sysfs_connector_modes()
    if modes:
        with open(os.path.join(wd, "sysfs_modes_baseline.txt"), "w") as f:
            f.write("\n".join(modes))
        info(f"Sysfs-advertised modes ({cdir}): {', '.join(modes[:8])}{' …' if len(modes) > 8 else ''}")

    dm = run(["dmesg"], capture=True, check=False, log=log)
    if dm and dm.stdout:
        cap_lines = [l for l in dm.stdout.splitlines()
                     if re.search(r"165000|max.?tmds|VBT|vbt", l, re.I)]
        with open(os.path.join(wd, "dmesg_baseline.txt"), "w") as f:
            f.write("\n".join(cap_lines))
        if cap_lines:
            info("dmesg VBT/cap-related lines saved to dmesg_baseline.txt:")
            for l in cap_lines[-6:]:
                print(f"      {l}")
        else:
            warn("No '165000'/VBT lines in dmesg (the cap shows up as pruned modes, not always a log line).")

    state.update({
        "vbt_orig": orig,
        "vbt_orig_sha256": sha256(orig),
        "vbt_size": len(data),
        "hdmi_byte_offset": loc.file_offset,
        "hdmi_byte_orig": loc.current,
        "target_handle": args.handle,
        "target_devtype": args.devtype,
        "child_start": loc.child_start,
        "child_dev_size": loc.child_dev_size,
        "vbt_version": loc.vbt_version,
        "bdb_version": loc.bdb_version,
        "baseline_done": True,
    })
    save_state(wd, state)
    log.close()
    print()
    good(f"Baseline complete. Artifacts in {wd}. Next:  sudo {sys.argv[0]} patch")


# Subcommand: patch

def cmd_patch(args):
    require_root()
    wd = args.workdir
    state = load_state(wd)
    orig = state.get("vbt_orig")
    if not orig or not os.path.exists(orig):
        die("No baseline VBT (state.json missing or vbt_orig.bin absent). Run `baseline` first.")
    log = open_log(wd); log.write(f"\n===== patch @ {now_stamp()} =====\n")

    # Hash guard: the driver validates nothing, so this is the only check against a
    # silently-swapped/corrupted dump being patched and shipped to firmware.
    stored_hash = state.get("vbt_orig_sha256")
    if stored_hash and sha256(orig) != stored_hash:
        die("vbt_orig.bin changed since baseline (sha256 mismatch). Re-run `baseline`. Aborting.")

    with open(orig, "rb") as f:
        data = bytearray(f.read())

    loc = locate_hdmi_byte(bytes(data), args.handle, args.devtype)
    info(f"Located cap byte at offset 0x{loc.file_offset:x}: {loc.describe(loc.current)}")

    # Hard gate: located child must be on the expected DVO port (handle+devtype alone could match
    # another HDMI child). Pass --dvo-port to match a different port, or -1 to skip the check.
    if args.dvo_port >= 0 and loc.dvo_port is not None and loc.dvo_port != args.dvo_port:
        die(f"Refusing to patch: target child dvo_port={loc.dvo_port}, expected {args.dvo_port}. "
            "Re-dump and inspect with intel_vbt_decode, or pass --dvo-port.")

    # Hard gate: refuse unless the rate field is an explicit cap (any non-platform value) we can lift.
    rate, _ls = loc.decode(loc.current)
    if rate not in CAP_RATES:
        die(f"Refusing to patch: rate field is {RATE_TXT.get(rate, rate)} (byte 0x{loc.current:02x}); "
            "expected an explicit cap. Nothing to lift, or already at platform max / already patched.")
    target_rate = RATE_CHOICES[args.target_rate]
    if target_rate == rate:
        die(f"Target rate ({args.target_rate}) equals the current rate; nothing to do.")
    patched_byte = make_patched_byte(loc.current, target_rate)

    patched = os.path.join(wd, "vbt_patched.bin")
    data[loc.file_offset] = patched_byte
    with open(patched, "wb") as f:
        f.write(bytes(data))
        f.flush()
        os.fsync(f.fileno())

    # Verify by reading back FROM DISK (not the in-memory buffer): this is the artifact
    # copied to /lib/firmware, so a truncated/failed write must be caught here.
    with open(patched, "rb") as f:
        disk_data = f.read()
    stored_size = state.get("vbt_size")
    if stored_size is None:
        die("state.json missing vbt_size - run `baseline` first.")
    if len(disk_data) != stored_size:
        die(f"Patched file size {len(disk_data)} != baseline {stored_size} - aborting "
            "(must be an in-place single-byte edit).")
    loc2 = locate_hdmi_byte(disk_data)
    if loc2.file_offset != loc.file_offset:
        die("Cap-byte offset moved after patch - structural mismatch, aborting.")
    if loc2.current != patched_byte:
        die(f"Post-patch readback is 0x{loc2.current:02x}, expected 0x{patched_byte:02x}.")
    rate2, ls2 = loc2.decode(loc2.current)
    if rate2 != target_rate:
        die(f"Post-patch rate field is {rate2}, expected {target_rate}. Aborting.")
    if ls2 != (loc.current & 0x1F):
        die(f"Level-shifter changed (0x{ls2:02x} != 0x{loc.current & 0x1F:02x}). Aborting.")

    good(f"Patched byte: {loc.describe(loc.current)}")
    good(f"        ->    {loc2.describe(patched_byte)}")
    good(f"File size unchanged ({os.path.getsize(patched)} bytes). '$VBT' signature intact.")

    dec = maybe_intel_vbt_decode(patched, wd, log)
    if dec and target_rate == 0:
        txt = read_text(dec) or ""
        # Confirm the decode now reports platform max for the HDMI child.
        if re.search(r"HDMI max data rate:\s*<?platform max>?", txt, re.I) or "platform max" in txt.lower():
            good("intel_vbt_decode confirms 'HDMI max data rate: <platform max> (0x00)'.")
        else:
            warn("Could not auto-confirm 'platform max' in intel_vbt_decode output - "
                 f"please eyeball {dec} (search for the HDMI child).")
    elif dec:
        good(f"intel_vbt_decode output saved: {dec} (verify the HDMI child reads the target rate).")

    state.update({
        "vbt_patched": patched,
        "vbt_patched_sha256": sha256(patched),
        "hdmi_byte_patched": patched_byte,
        "hdmi_target_rate": target_rate,
        "patch_done": True,
    })
    save_state(wd, state)
    log.close()
    print()
    good(f"Patch complete: {patched}")
    info(f"Next:  sudo {sys.argv[0]} install        (creates the non-default boot entry, one-shot)")


# GRUB / BLS helpers (Fedora)

def kernel_release():
    return os.uname().release

def bls_entries():
    return sorted(glob.glob(os.path.join(BLS_DIR, "*.conf")))

def parse_bls(path):
    fields = {}
    for line in read_text(path).splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, _, val = line.partition(" ")
        fields.setdefault(key, val.rstrip())
    return fields

def grubenv_get(name):
    tool = which_first(["grub2-editenv", "grub-editenv"])
    if not tool:
        return None
    res = subprocess.run([tool, "list"], text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for line in res.stdout.splitlines():
        k, _, v = line.partition("=")
        if k == name:
            return v
    return None

def find_default_bls(override=None):
    """Pick the BLS entry for the currently running kernel (the one we clone)."""
    if override:
        if not os.path.exists(override):
            die(f"--bls-entry-path {override} does not exist.")
        return override
    entries = bls_entries()
    if not entries:
        die(f"No BLS entries under {BLS_DIR}. This tool assumes Fedora's Boot Loader Spec layout.\n"
            "  (If GRUB_ENABLE_BLSCFG=false / monolithic grub.cfg, the separate-entry approach differs.)")
    kver = kernel_release()
    saved = grubenv_get("saved_entry")
    # prefer the grubenv saved_entry if it exists as a file
    if saved:
        for e in entries:
            if os.path.splitext(os.path.basename(e))[0] == saved:
                return e
    # match the running kernel by filename or `version`/`linux` field
    for e in entries:
        if kver in os.path.basename(e):
            return e
    for e in entries:
        f = parse_bls(e)
        if f.get("version") == kver or kver in f.get("linux", ""):
            return e
    # refuse to guess: cloning the wrong kernel's entry would defeat the self-heal guarantee.
    die(f"Could not match running kernel {kver} to any BLS entry.\n"
        f"  Entries: {[os.path.basename(e) for e in entries]}\n"
        f"  Re-run install with --bls-entry-path <path-to-the-entry-you-are-booting>.")

def patched_entry_path(default_entry):
    stem = os.path.splitext(os.path.basename(default_entry))[0]
    new_stem = f"{stem}-{BLS_SUFFIX}"
    return os.path.join(BLS_DIR, new_stem + ".conf"), new_stem


# Subcommand: install

def cmd_install(args):
    require_root()
    wd = args.workdir
    dry = args.dry_run
    state = load_state(wd)
    patched = state.get("vbt_patched") or os.path.join(wd, "vbt_patched.bin")
    if not os.path.exists(patched):
        die(f"No patched VBT at {patched}. Run `patch` first.")
    log = None if dry else open_log(wd)
    if log:
        log.write(f"\n===== install @ {now_stamp()} =====\n")

    # Re-validate the patched file before deploying it (re-locate with the child targeted at patch time).
    expected = state.get("hdmi_byte_patched")
    if expected is None:
        die("state.json missing hdmi_byte_patched - run `patch` first.")
    with open(patched, "rb") as f:
        pdata = f.read()
    ploc = locate_hdmi_byte(pdata, state.get("target_handle", TARGET_HANDLE),
                            state.get("target_devtype", TARGET_DEVTYPE))
    if ploc.current != expected:
        die(f"Patched file no longer reads 0x{expected:02x} at the cap byte. Aborting.")
    good(f"Patched VBT validated ({ploc.describe(ploc.current)}).")

    kver = kernel_release()
    default_entry = find_default_bls(getattr(args, "bls_entry_path", None))
    new_path, new_stem = patched_entry_path(default_entry)
    info(f"Default/running BLS entry : {default_entry}")
    info(f"New non-default entry     : {new_path}  (id: {new_stem})")

    changes = []  # for the undo summary

    info(f"[1/5] Install firmware -> {FW_DEST}")
    if not dry:
        os.makedirs(FW_DIR, exist_ok=True)
        shutil.copy2(patched, FW_DEST)
    else:
        print(f"  {c('[dry-run]', YEL)} cp {patched} {FW_DEST}")
    changes.append(f"rm -f {FW_DEST}")

    # dracut conf so the firmware is embedded in the initramfs (i915 loads VBT early)
    info(f"[2/5] Write {DRACUT_CONF} (embeds firmware in initramfs)")
    conf_body = f'install_items+=" {FW_DEST} "\n'
    if not dry:
        with open(DRACUT_CONF, "w") as f:
            f.write("# Added by vbt_unlock.py - embeds patched VBT so i915 sees it in early boot.\n")
            f.write(conf_body)
    else:
        print(f"  {c('[dry-run]', YEL)} write {DRACUT_CONF}: {conf_body.strip()}")
    changes.append(f"rm -f {DRACUT_CONF}")

    info(f"[3/5] Rebuild initramfs (dracut --force, kernel {kver})")
    dracut = which_first(["dracut"])
    if not dracut:
        die("dracut not found. Install it or rebuild the initramfs manually before booting the patched entry.")
    run([dracut, "--force", "--kver", kver], dry_run=dry, log=log)
    # Confirm the firmware is in the initramfs. i915 probes early (from the initramfs), so an
    # unembedded blob means i915.vbt_firmware resolves to nothing at probe: a silent no-op boot.
    lsinitrd = which_first(["lsinitrd"])
    initramfs = f"/boot/initramfs-{kver}.img"
    if not dry:
        if not os.path.exists(initramfs):
            die(f"dracut did not produce {initramfs}; refusing to arm the one-shot.")
        if lsinitrd:
            res = subprocess.run([lsinitrd, initramfs], text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if FW_NAME in res.stdout:
                good(f"Confirmed {FW_NAME} is embedded in {initramfs}.")
            else:
                die(f"{FW_NAME} not embedded in {initramfs} after dracut - refusing to arm the "
                    "one-shot (the patched boot would silently ignore the override).")
        else:
            warn("lsinitrd not found - cannot confirm the firmware is in the initramfs. "
                 "Proceeding, but verify with `lsinitrd | grep vbt_patched` after reboot.")

    info(f"[4/5] Create non-default BLS entry")
    src_lines = read_text(default_entry).splitlines()
    out_lines = []
    saw_options = False
    for line in src_lines:
        if line.startswith("title "):
            out_lines.append(line.rstrip() + f"  [{ENTRY_TITLE_TAG}]")
        elif line.startswith("options "):
            saw_options = True
            opts = line[len("options "):].strip()
            # Drop any pre-existing vbt_firmware arg, append ours, rejoin single-spaced.
            opt_list = [o for o in opts.split() if not o.startswith("i915.vbt_firmware")]
            out_lines.append("options " + " ".join(opt_list + [KERNEL_ARG]))
        else:
            out_lines.append(line.rstrip())
    if not saw_options:
        out_lines.append(f"options {KERNEL_ARG}")
    new_conf = "\n".join(out_lines) + "\n"
    if not dry:
        if os.path.exists(new_path):
            warn(f"{new_path} already exists - overwriting.")
        # atomic write so a half-written entry isn't a boot hazard
        fd, tmppath = tempfile.mkstemp(dir=BLS_DIR, suffix=".conf.tmp")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(new_conf)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmppath, new_path)
        finally:
            if os.path.exists(tmppath):
                os.remove(tmppath)
    else:
        print(f"  {c('[dry-run]', YEL)} write {new_path}:")
        for l in out_lines:
            print(f"      {l}")
    changes.append(f"rm -f {new_path}")

    # arm the one-shot: next_entry is consumed at the GRUB menu before the kernel loads
    info(f"[5/5] Arm one-shot boot (grubenv next_entry={new_stem})")
    editenv = which_first(["grub2-editenv", "grub-editenv"])
    if not editenv:
        die("grub2-editenv not found - cannot arm the one-shot safely. Aborting.")
    grub_default = ""
    gd = read_text("/etc/default/grub") or ""
    m = re.search(r"^GRUB_DEFAULT=(.+)$", gd, re.M)
    if m:
        grub_default = m.group(1).strip().strip('"')
    if grub_default and grub_default != "saved":
        warn(f"GRUB_DEFAULT={grub_default} (expected 'saved'). next_entry one-shot may not be honored.\n"
             "  If the patched entry doesn't boot, select it manually from the GRUB menu instead.")
    run([editenv, "-", "set", f"next_entry={new_stem}"], dry_run=dry, log=log)

    if not dry:
        save_state(wd, {**state,
                        "installed": True,
                        "fw_dest": FW_DEST,
                        "dracut_conf": DRACUT_CONF,
                        "bls_entry": new_path,
                        "bls_stem": new_stem,
                        "default_entry": default_entry,
                        "kver": kver})
    if log:
        log.close()

    print()
    good("Install complete. Summary of changes:")
    print(f"    + {FW_DEST}")
    print(f"    + {DRACUT_CONF}")
    print(f"    + {new_path}   (non-default; title tagged [{ENTRY_TITLE_TAG}])")
    print(f"    + grubenv next_entry={new_stem}  (ONE-SHOT)")
    print(f"    ~ initramfs-{kver}.img rebuilt")
    print()
    print(c("  ┌─ SAFETY ──────────────────────────────────────────────────────────────┐", BOLD))
    print("  │ The stock default entry was NOT modified. next_entry is consumed at the │")
    print("  │ GRUB menu BEFORE the kernel loads, so if the patched boot black-screens, │")
    print("  │ just POWER-CYCLE - you'll land back on the stock kernel automatically.   │")
    print(c("  └────────────────────────────────────────────────────────────────────────┘", BOLD))
    print()
    info("To test now:   sudo reboot      (boots the patched entry ONCE)")
    info(f"After reboot:  sudo {sys.argv[0]} verify")
    print()
    print("  To undo everything manually:")
    for ch in ["grub2-editenv - unset next_entry"] + changes + [f"dracut --force --kver {kver}"]:
        print(f"    {ch}")
    info(f"  …or just:  sudo {sys.argv[0]} revert")


# Subcommand: verify (run after the one-shot reboot)

def cmd_verify(args):
    require_root()
    wd = args.workdir
    state = load_state(wd)
    log = open_log(wd); log.write(f"\n===== verify @ {now_stamp()} =====\n")

    # Did the firmware VBT actually load?
    dm = run(["dmesg"], capture=True, check=False, log=log)
    dtext = dm.stdout if dm else ""
    loaded = re.search(r"Found valid VBT firmware|VBT loaded from|Loaded VBT firmware|vbt_patched", dtext, re.I)
    if loaded:
        good(f"i915 loaded the firmware VBT:  “{loaded.group(0)}”")
    else:
        warn("No 'Found valid VBT firmware' line in dmesg. Either you booted the STOCK entry, "
             "or the firmware wasn't in the initramfs. Check `cat /proc/cmdline` for the kernel arg.")
    cmdline = read_text("/proc/cmdline") or ""
    if "i915.vbt_firmware" in cmdline:
        good("Kernel arg present:  i915.vbt_firmware=… (you are on the patched entry).")
    else:
        warn("i915.vbt_firmware NOT in /proc/cmdline - you are on the STOCK entry. "
             "Re-arm with `install` (or grub2-editenv) and reboot.")

    # Is the 165 MHz cap gone?
    cap_lines = [l for l in dtext.splitlines() if re.search(r"\b165000\b", l)]
    if cap_lines:
        warn("dmesg still mentions 165000 kHz:")
        for l in cap_lines[-4:]:
            print(f"      {l}")
    else:
        good("No '165000 kHz' cap line in dmesg.")

    # Which high clocks are now validated on HDMI-A-1?
    di = display_info_path()
    ditext = read_text(di) if di else ""
    if di:
        with open(os.path.join(wd, "display_info_after.txt"), "w") as f:
            f.write(ditext)
    clocks = connector_clocks_from_display_info(ditext)
    hi = sorted(k for k in clocks if k > CAP_CLOCK)
    print()
    info(f"Clocks above {CAP_CLOCK} kHz now present for HDMI-A-1: {hi if hi else 'NONE'}")
    for target, label in CLOCK_TARGETS.items():
        present = any(abs(k - target) <= 500 for k in clocks)
        mark = c("PRESENT", GRN) if present else c("absent", YEL)
        print(f"      {label:<28} {mark}")

    # Distinguish "present & clean" vs "present but link not training"
    fail = [l for l in dtext.splitlines()
            if re.search(r"link training failed|failed to train|hdmi.*error|sink.*not|flip_done timed out", l, re.I)]
    print()
    if fail:
        warn("Possible link-training / signal problems in dmesg (a high mode may be PRESENT but NOT clean):")
        for l in fail[-6:]:
            print(f"      {l}")
        info("If the picture is black/sparkly at a high refresh: that mode failed to train. "
             "Drop to the next-lower mode, or revert.")
    else:
        good("No link-training failures in dmesg.")

    print()
    cdir, modes = sysfs_connector_modes()
    if modes:
        info(f"Modes the sink+driver now advertise: {', '.join(modes[:10])}{' …' if len(modes) > 10 else ''}")
    info("Now set the refresh and CONFIRM VISUALLY (static pattern + motion) before declaring success:")
    print(f"      (as your user)  {sys.argv[0]} setmode --mode 1920x1080@144")
    info("If anything is black/sparkly or times out:  sudo " + sys.argv[0] + " revert")
    save_state(wd, {**state, "verify_clocks": clocks, "verify_done": True})
    log.close()


# Subcommand: revert

def cmd_revert(args):
    require_root()
    wd = args.workdir
    dry = args.dry_run
    state = load_state(wd)
    log = None if dry else open_log(wd)
    if log:
        log.write(f"\n===== revert @ {now_stamp()} =====\n")
    kver = state.get("kver", kernel_release())

    info("Reverting to stock VBT. (The stock default entry was never modified, so a normal "
         "reboot already recovers; this just cleans up the artifacts.)")

    editenv = which_first(["grub2-editenv", "grub-editenv"])
    if editenv:
        run([editenv, "-", "unset", "next_entry"], dry_run=dry, check=False, log=log)
        good("Cleared grubenv next_entry (if it was set).")

    # remove the patched BLS entry
    bls = state.get("bls_entry")
    if not bls:
        # discover by suffix even if state.json is missing
        cand = glob.glob(os.path.join(BLS_DIR, f"*-{BLS_SUFFIX}.conf"))
        bls = cand[0] if cand else None
    for path in ([bls] if bls else glob.glob(os.path.join(BLS_DIR, f"*-{BLS_SUFFIX}.conf"))):
        if path and os.path.exists(path):
            if dry:
                print(f"  {c('[dry-run]', YEL)} rm {path}")
            else:
                os.remove(path); good(f"Removed BLS entry {path}")

    for path in (FW_DEST, DRACUT_CONF):
        if os.path.exists(path):
            if dry:
                print(f"  {c('[dry-run]', YEL)} rm {path}")
            else:
                os.remove(path); good(f"Removed {path}")

    dracut = which_first(["dracut"])
    if dracut:
        run([dracut, "--force", "--kver", kver], dry_run=dry, log=log)
        good(f"Rebuilt initramfs-{kver}.img without the patched VBT.")
    else:
        warn("dracut not found; rebuild your initramfs manually to fully clean up.")

    if not dry:
        save_state(wd, {**state, "installed": False, "reverted_at": now_stamp()})
    if log:
        log.close()
    print()
    good("Revert complete - stock VBT will be used on next boot.")
    if args.reboot:
        info("Rebooting now…")
        run(["systemctl", "reboot"], dry_run=dry, check=False, log=log)
    else:
        info("Reboot when convenient to return to the stock VBT:  sudo reboot")


# Subcommand: status

def cmd_status(args):
    wd = args.workdir
    state = load_state(wd)
    print(c("VBT Unlock status", BOLD))
    print(f"  workdir            : {wd}")
    print(f"  baseline done      : {state.get('baseline_done', False)}")
    print(f"  patch done         : {state.get('patch_done', False)}")
    print(f"  installed          : {state.get('installed', False)}")
    if os.geteuid() == 0:
        print(f"  firmware present   : {os.path.exists(FW_DEST)}  ({FW_DEST})")
        print(f"  dracut conf        : {os.path.exists(DRACUT_CONF)}  ({DRACUT_CONF})")
        bls = glob.glob(os.path.join(BLS_DIR, f"*-{BLS_SUFFIX}.conf"))
        print(f"  patched BLS entry  : {bls if bls else 'none'}")
        print(f"  grubenv next_entry : {grubenv_get('next_entry') or '(unset)'}")
        print(f"  grubenv saved_entry: {grubenv_get('saved_entry') or '(unset)'}")
    else:
        print("  (run with sudo to see firmware/GRUB state)")
    cmdline = read_text("/proc/cmdline") or ""
    on_patched = "i915.vbt_firmware" in cmdline
    print(f"  booted patched now : {on_patched}")


# Subcommand: setmode (Wayland / GNOME, run as the normal user)

def cmd_setmode(args):
    refuse_root()
    mode = args.mode                      # e.g. 1920x1080@144
    conn = args.connector                 # GNOME connector name, e.g. HDMI-1
    gdctl = which_first(["gdctl"])
    if not gdctl:
        die("gdctl not found. On GNOME 48+/50 install it (it ships with GNOME's mutter tools), or\n"
            f"  generate a monitors.xml instead:  {sys.argv[0]} setmode --mode {mode} --write-monitors-xml")

    if args.list:
        info("Current monitor/state per gdctl:")
        subprocess.run([gdctl, "show", "--modes"], check=False)
        return

    if args.write_monitors_xml:
        warn("monitors.xml generation is intentionally manual - gdctl can persist for you instead:")
        info(f"  {gdctl} set --logical-monitor --primary --monitor {conn} --mode {mode}")
        info("  (Add `--persistent`-equivalent by keeping the config; GNOME writes ~/.config/monitors.xml.)")
        return

    info(f"Applying {mode} on {conn} via gdctl (your session)…")
    info(f"(If this fails, run `{sys.argv[0]} setmode --list` for the exact connector + mode id - "
         "the refresh may be a precise decimal like 143.981, and GNOME may name the port HDMI-1.)")
    cmd = [gdctl, "set", "--logical-monitor", "--primary", "--monitor", conn, "--mode", mode]
    res = subprocess.run(cmd)
    if res.returncode != 0:
        die(f"gdctl failed. Run `{sys.argv[0]} setmode --list` and pass an exact mode id from "
            "`gdctl show --modes` (connector is often HDMI-1, not HDMI-A-1).")
    print()
    good(f"Requested {mode}. NOW LOOK AT THE SCREEN:")
    print("    • Is there a stable image (no black screen, no sparkles)?")
    print("    • Drag a window / play motion - any tearing, dropouts, or shimmer?")
    print("    • Check Settings ▸ Displays shows the new refresh rate.")
    warn("If it's black or sparkly: wait ~15s for GNOME to auto-revert the mode, or run "
         f"`{sys.argv[0]} setmode --mode 1920x1080@60` to go back, then `sudo {sys.argv[0]} revert`.")


# CLI

def build_parser():
    p = argparse.ArgumentParser(
        prog="vbt_unlock.py",
        description="Lift the 165 MHz HDMI TMDS cap on Intel i915 laptops via i915.vbt_firmware. "
                    "Fail-safe: stock boot is never touched; failed patched boots self-heal on power-cycle.")
    p.add_argument("--workdir", default=DEFAULT_WORKDIR,
                   help=f"artifact/state directory (default: {DEFAULT_WORKDIR})")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_locator_args(sp):
        sp.add_argument("--handle", type=lambda x: int(x, 0), default=TARGET_HANDLE,
                        help=f"VBT child handle of the HDMI port (default 0x{TARGET_HANDLE:04x} = EFP1)")
        sp.add_argument("--devtype", type=lambda x: int(x, 0), default=TARGET_DEVTYPE,
                        help=f"VBT child device type (default 0x{TARGET_DEVTYPE:04x} = DEVICE_TYPE_HDMI)")
        sp.add_argument("--dvo-port", dest="dvo_port", type=int, default=TARGET_DVO_PORT,
                        help=f"expected dvo_port cross-check (default {TARGET_DVO_PORT} = DP-B; pass -1 to skip)")

    pb = sub.add_parser("baseline", help="dump+decode VBT, locate the cap byte, snapshot modes/dmesg")
    add_locator_args(pb)
    pb.set_defaults(func=cmd_baseline)

    pp = sub.add_parser("patch", help="produce the patched VBT (zero the rate field, keep the level shifter) and verify it")
    add_locator_args(pp)
    pp.add_argument("--target-rate", choices=list(RATE_CHOICES.keys()), default="platform",
                    help="rate to set the HDMI port to (default: platform = uncapped)")
    pp.set_defaults(func=cmd_patch)

    pi = sub.add_parser("install", help="install firmware + non-default BLS entry + one-shot")
    pi.add_argument("--dry-run", action="store_true", help="print every change without making it")
    pi.add_argument("--bls-entry-path", help="explicit BLS entry to clone if kernel auto-match fails")
    pi.set_defaults(func=cmd_install)

    sub.add_parser("verify", help="after the one-shot reboot: confirm load + report unlocked clocks").set_defaults(func=cmd_verify)

    pr = sub.add_parser("revert", help="remove entry/firmware/conf, rebuild initramfs, back to stock")
    pr.add_argument("--dry-run", action="store_true", help="print every change without making it")
    pr.add_argument("--reboot", action="store_true", help="reboot immediately after reverting")
    pr.set_defaults(func=cmd_revert)

    sub.add_parser("status", help="show current install/boot state").set_defaults(func=cmd_status)

    ps = sub.add_parser("setmode", help="(run as your user) apply a refresh rate via gdctl and confirm")
    ps.add_argument("--mode", default="1920x1080@144", help="WxH@Refresh, e.g. 1920x1080@120")
    ps.add_argument("--connector", default="HDMI-1", help="GNOME connector name (gdctl show to find it)")
    ps.add_argument("--list", action="store_true", help="list current monitors/modes and exit")
    ps.add_argument("--write-monitors-xml", action="store_true", help="show the monitors.xml/persistent path")
    ps.set_defaults(func=cmd_setmode)

    return p


def main():
    args = build_parser().parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        die("interrupted", 130)


if __name__ == "__main__":
    main()
