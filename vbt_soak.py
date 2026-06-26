#!/usr/bin/env python3
# vbt_soak.py - Stability / soak test for the VBT HDMI unlock on Intel i915 laptops.
#
# Read-only on system state: drives display MODES via gdctl and reads logs/sysfs to decide
# whether the high refresh mode is durable enough to promote from one-shot to default.
# Does NOT touch /boot, firmware, the VBT, dracut, or grubenv.
#
# Phases:
#   monitor      Phase 1 - passive logger (one JSONL timeline)
#   stress       Phase 2 - sustained high-refresh motion + heat, live anomaly tally
#   sleep-wake   Phase 3 - suspend/resume cycler
#   replug       Phase 3 - HDMI unplug/replug cycler
#   dpms         Phase 3 - screen blank/wake cycler
#   coldboot     Phase 3 - prints the cold-power-cycle checklist
#   verify-mode  one-shot check that the target mode is active + clean
#   visual       Phase 4 - human visual-soak protocol
#   verdict      aggregate the timeline -> PASS / MARGINAL / FAIL
#   status       quick snapshot
#   gdctl-raw    dump raw `gdctl show --modes`
#
# Run as your normal user (NOT sudo). Kernel-log reads may escalate to `sudo dmesg` once.

import argparse
import atexit
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

# Config / defaults (override on the CLI)

DEFAULT_WORKDIR = os.path.expanduser("~/vbt-soak")
TARGET_MODE = "1920x1080@143.986"     # mode under test
FALLBACK_MODE = "1920x1080@120.000"   # "safe high" fallback
SAFE_MODE = "1920x1080@60.000"        # never-leave-a-black-screen mode
CONNECTOR = "HDMI-1"                   # gdctl/GNOME connector name
KCONNECTOR = "HDMI-A-1"               # kernel/DRM connector name
REFRESH_TOL = 0.5                      # Hz tolerance

# dmesg lines worth recording. SERIOUS = real link/pipe failure; INFO = context.
DMESG_SERIOUS = [
    r"failed to train", r"link training failed", r"pipe.*underrun", r"\*ERROR\*",
    r"flip_done timed out", r"atomic.*fail", r"link.*lost", r"too many.*retries",
]
DMESG_INFO = [r"link training", r"hdmi", r"\bdrm\b.*\bhdmi\b"]

MODE_RE = re.compile(r"(\d{2,5}x\d{2,5}@\d+(?:\.\d+)?)")

RESET="\033[0m"; BOLD="\033[1m"; RED="\033[31m"; GRN="\033[32m"; YEL="\033[33m"; CYN="\033[36m"; DIM="\033[2m"


# Tiny utilities

def c(s, color):
    return f"{color}{s}{RESET}" if sys.stdout.isatty() else str(s)

def info(m):  print(f"{c('•', CYN)} {m}")
def good(m):  print(f"{c('✓', GRN)} {m}")
def warn(m):  print(f"{c('!', YEL)} {m}")
def err(m):   print(f"{c('✗', RED)} {m}", file=sys.stderr)

def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

def read_text(path):
    try:
        with open(path, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return None

def which_first(names):
    for n in names:
        import shutil
        p = shutil.which(n)
        if p:
            return p
    return None

def refuse_root():
    if os.geteuid() == 0:
        err("Run vbt_soak.py as your NORMAL user (inside your GNOME session), NOT with sudo.")
        err("  gdctl talks to your user session over D-Bus; root has no session. (dmesg escalates on its own.)")
        sys.exit(2)


# Display: gdctl read + set

def gdctl_bin():
    return which_first(["gdctl"])

def gdctl_show(modes=True):
    b = gdctl_bin()
    if not b:
        return None
    args = [b, "show"] + (["--modes"] if modes else [])
    r = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return r.stdout if r.returncode == 0 else (r.stdout or "") + (r.stderr or "")

def parse_gdctl(text, connector):
    """Tolerant parse of `gdctl show` or `gdctl show --modes`. Returns {active, modes, raw}.

    The active mode follows a 'Current mode' header; 'Preferred mode' (internal panel) is NOT
    active. We track the current connector by its 'Monitor'/'Connector:' header, attribute mode
    tokens to it, and mark the token after a 'Current mode' header (or an inline '(current)').
    """
    res = {"active": None, "modes": [], "raw": text or ""}
    if not text:
        return res
    cur = None
    pending_current = None
    active_by, modes_by = {}, {}
    conn_hdr = re.compile(r"[Cc]onnector:?\s*([A-Za-z0-9.\-]+)")
    conn_like = re.compile(r"\b((?:HDMI-A-|HDMI-|DP-|eDP-|DSI-|LVDS-|VGA-)\d+)\b")
    for line in text.splitlines():
        m = conn_hdr.search(line)
        if not m and "Monitor" in line:
            m2 = conn_like.search(line)
            if m2:
                m = m2
        if m:
            cur = m.group(1)
            modes_by.setdefault(cur, [])
            pending_current = None
            continue
        # "Current mode" header: next mode token is active. "Preferred mode" is not.
        if re.search(r"current mode", line, re.I):
            pending_current = cur
            continue
        if re.search(r"preferred mode", line, re.I):
            pending_current = None
            continue
        toks = MODE_RE.findall(line)
        if toks and cur is not None:
            modes_by.setdefault(cur, [])
            for t in toks:
                if t not in modes_by[cur]:
                    modes_by[cur].append(t)
            if re.search(r"\(current\)", line, re.I) or "*" in line:
                active_by[cur] = toks[0]            # inline marker
            elif pending_current == cur and cur not in active_by:
                active_by[cur] = toks[0]            # token after 'Current mode' header
                pending_current = None
    res["modes"] = modes_by.get(connector, [])
    res["active"] = active_by.get(connector)
    return res

def gdctl_active(connector):
    """Active mode for the connector (uses `gdctl show`, where 'Current mode' lives)."""
    return parse_gdctl(gdctl_show(modes=False), connector)["active"]

def gdctl_modes(connector):
    """Advertised mode list for the connector (uses `gdctl show --modes`)."""
    return parse_gdctl(gdctl_show(modes=True), connector)["modes"]

def set_mode(connector, mode):
    b = gdctl_bin()
    if not b:
        return False
    r = subprocess.run([b, "set", "--logical-monitor", "--primary",
                        "--monitor", connector, "--mode", mode],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    return r.returncode == 0

def parse_mode(s):
    if not s:
        return None
    m = re.match(r"(\d+)x(\d+)@(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), float(m.group(3))

def mode_matches(active, target, tol=REFRESH_TOL):
    a, t = parse_mode(active), parse_mode(target)
    if not a or not t:
        return False
    return a[0] == t[0] and a[1] == t[1] and abs(a[2] - t[2]) <= tol


# Connector status / thermal

def kconn_dir():
    for d in sorted(glob.glob(f"/sys/class/drm/card*-{KCONNECTOR}")):
        return d
    return None

def connector_status():
    d = kconn_dir()
    if not d:
        return None
    s = read_text(os.path.join(d, "status"))
    return s.strip() if s else None

def sysfs_modes():
    d = kconn_dir()
    if not d:
        return []
    m = read_text(os.path.join(d, "modes")) or ""
    return [l.strip() for l in m.splitlines() if l.strip()]

def package_temp_c():
    """Best-effort package/SoC temperature in C, for correlating glitches with heat."""
    pkg = best = None
    for tz in glob.glob("/sys/class/thermal/thermal_zone*"):
        ttype = (read_text(os.path.join(tz, "type")) or "").strip().lower()
        traw = read_text(os.path.join(tz, "temp"))
        if not traw:
            continue
        try:
            cval = int(traw.strip()) / 1000.0
        except ValueError:
            continue
        if "pkg" in ttype or "x86_pkg" in ttype:
            pkg = cval
        best = cval if best is None else max(best, cval)
    if pkg is not None:
        return round(pkg, 1)
    # hwmon coretemp package fallback
    for lbl in glob.glob("/sys/class/hwmon/hwmon*/temp*_label"):
        if "package" in (read_text(lbl) or "").lower():
            traw = read_text(lbl.replace("_label", "_input"))
            if traw:
                try:
                    return round(int(traw.strip()) / 1000.0, 1)
                except ValueError:
                    pass
    return round(best, 1) if best is not None else None


# dmesg reader with a kernel-timestamp cursor

class DmesgReader:
    def __init__(self):
        self.cmd = None
        self.last_ts = -1.0
        self.seen = set()           # lines without a parseable [ ts ]
        self._detect()

    def _detect(self):
        # plain dmesg (works when kernel.dmesg_restrict=0)
        try:
            if subprocess.run(["dmesg"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0:
                self.cmd = ["dmesg"]
                return
        except FileNotFoundError:
            warn("dmesg not found; kernel-error detection disabled.")
            self.cmd = None
            return
        # sudo dmesg: prompt once to cache creds, then use the non-interactive form
        if which_first(["sudo"]):
            warn("Kernel log needs privilege; caching sudo for `dmesg` (you may be prompted once).")
            subprocess.run(["sudo", "dmesg"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if subprocess.run(["sudo", "-n", "dmesg"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0:
                self.cmd = ["sudo", "-n", "dmesg"]
                return
        warn("Could not read dmesg (no permission). Kernel-error detection disabled - "
             "consider: sudo sysctl kernel.dmesg_restrict=0  for this session.")
        self.cmd = None

    def available(self):
        return self.cmd is not None

    def _raw(self):
        if not self.cmd:
            return []
        r = subprocess.run(self.cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return r.stdout.splitlines() if r.returncode == 0 else []

    def new_matches(self):
        """Return list of (kernel_ts_or_None, line, 'serious'|'info') for NEW matching lines."""
        out = []
        maxts = self.last_ts
        for line in self._raw():
            m = re.match(r"^\[\s*(\d+\.\d+)\]\s?(.*)$", line)
            if m:
                ts = float(m.group(1))
                text = m.group(2)
                if ts <= self.last_ts:
                    continue
                maxts = max(maxts, ts)
            else:
                ts = None
                text = line
                if line in self.seen:
                    continue
            cls = classify_dmesg(text)
            if cls:
                out.append((ts, line, cls))
            if ts is None:
                self.seen.add(line)
        if maxts > self.last_ts:
            self.last_ts = maxts
        if len(self.seen) > 4000:
            self.seen = set(list(self.seen)[-1000:])
        return out

    def snapshot_cursor(self):
        return self.last_ts


def classify_dmesg(text):
    low = text.lower()
    for pat in DMESG_SERIOUS:
        if re.search(pat, low):
            return "serious"
    for pat in DMESG_INFO:
        if re.search(pat, low):
            return "info"
    return None


# Session (one JSONL timeline shared by all phases)

class Session:
    def __init__(self, workdir, connector=CONNECTOR, target=TARGET_MODE):
        self.workdir = workdir
        os.makedirs(workdir, exist_ok=True)
        self.events = os.path.join(workdir, "events.jsonl")
        self.meta = os.path.join(workdir, "session.json")
        self.connector = connector
        self.target = target

    def start(self, start_mode, gdctl_raw=None):
        m = {}
        if os.path.exists(self.meta):
            try:
                m = json.load(open(self.meta))
            except Exception:
                m = {}
        m.setdefault("created", now_iso())
        m["connector"] = self.connector
        m["target"] = self.target
        m["start_mode"] = start_mode
        m["kernel"] = os.uname().release
        if gdctl_raw is not None:
            m["gdctl_sample"] = gdctl_raw[:4000]
        with open(self.meta, "w") as f:
            json.dump(m, f, indent=2)
        self.append({"type": "session_start", "target": self.target,
                     "start_mode": start_mode, "connector": self.connector,
                     "kernel": m["kernel"]})

    def append(self, rec):
        rec.setdefault("t", now_iso())
        rec.setdefault("mono", round(time.monotonic(), 3))
        with open(self.events, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()

    def read(self):
        if not os.path.exists(self.events):
            return []
        out = []
        with open(self.events) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
        return out


# Failsafe display guard + child-process cleanup

_CHILDREN = []

def _kill_children():
    for p in _CHILDREN:
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
    deadline = time.monotonic() + 3
    for p in _CHILDREN:
        try:
            p.wait(timeout=max(0, deadline - time.monotonic()))
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

class DisplayGuard:
    """On exit/Ctrl-C: restore the mode we started from; if that fails, drop to SAFE_MODE."""
    def __init__(self, connector, restore_mode):
        self.connector = connector
        self.restore = restore_mode
        self.armed = True

    def disarm(self):
        self.armed = False

    def cleanup(self):
        if not self.armed:
            return
        self.armed = False
        info(f"Restoring display mode {self.restore} on {self.connector}…")
        if not set_mode(self.connector, self.restore):
            warn(f"Could not restore {self.restore}; dropping to safe {SAFE_MODE}.")
            set_mode(self.connector, SAFE_MODE)
        else:
            good("Display restored. (GNOME's ~15 s auto-revert is the backstop if anything is wrong.)")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.cleanup()


def install_signal_handlers():
    def handler(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, handler)
    atexit.register(_kill_children)


# Sampling primitive (used by monitor + stress)

def sample_once(session, dm, target, connector):
    raw_active = gdctl_show(modes=False)
    active = parse_gdctl(raw_active, connector)["active"]
    modes = gdctl_modes(connector)
    has_target = any(mode_matches(m, target) for m in modes)
    has_fallback = any(mode_matches(m, FALLBACK_MODE) for m in modes)
    unknown = active is None
    drop = (not unknown) and (not mode_matches(active, target))
    temp = package_temp_c()
    status = connector_status()
    dmesg_hits = []
    if dm:
        for ts, line, cls in dm.new_matches():
            dmesg_hits.append({"kts": ts, "line": line, "cls": cls})
    rec = {
        "type": "tick", "active": active, "drop": drop, "unknown": unknown,
        "temp_c": temp, "conn": status, "has_target": has_target,
        "has_fallback": has_fallback, "dmesg": dmesg_hits,
    }
    if unknown or drop or any(h["cls"] == "serious" for h in dmesg_hits):
        rec["gdctl_raw"] = (raw_active or "")[:2000]   # evidence on anomalous ticks
    session.append(rec)
    return rec


def fmt_tick(rec, target):
    a = rec.get("active") or "-"
    t = rec.get("temp_c")
    tt = f"{t:.0f}°C" if isinstance(t, (int, float)) else "-"
    cn = rec.get("conn") or "-"
    ser = sum(1 for h in rec.get("dmesg", []) if h["cls"] == "serious")
    if rec.get("drop"):
        flag = c("MODE-DROP", RED)
    elif rec.get("unknown"):
        flag = c("mode=?", YEL)
    else:
        flag = c("ok", GRN)
    serflag = c(f" {ser} serious dmesg", RED) if ser else ""
    return f"{flag}  active={a}  conn={cn}  pkg={tt}{serflag}"


# Phase 1 - monitor

def discover_start_mode(connector, target):
    return gdctl_active(connector) or target

def cmd_monitor(args):
    refuse_root()
    install_signal_handlers()
    sess = Session(args.workdir, args.connector, args.target)
    dm = DmesgReader()
    start_mode = discover_start_mode(args.connector, args.target)
    sess.start(start_mode, gdctl_raw=gdctl_show(modes=True))
    info(f"Passive logger started. target={args.target}  connector={args.connector}  "
         f"interval={args.interval}s  dmesg={'on' if dm.available() else 'OFF'}")
    info(f"Logging to {sess.events}.  Ctrl-C to stop.  (Leave this running for the whole session.)")
    end = time.monotonic() + args.duration * 60 if args.duration else None
    ticks = 0
    try:
        while end is None or time.monotonic() < end:
            rec = sample_once(sess, dm, args.target, args.connector)
            ticks += 1
            line = fmt_tick(rec, args.target)
            if sys.stdout.isatty():
                print(f"\r{c(now_iso()[11:19], DIM)}  {line}      ", end="", flush=True)
            else:
                print(f"{now_iso()[11:19]}  {line}", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    print()
    good(f"Logger stopped after {ticks} ticks. Run `vbt_soak.py verdict` when the session is done.")


# Phase 2 - stress

def start_heat(jobs):
    """Start CPU/GPU thermal load. Prefer stress-ng, else a pure-Python busy loop."""
    sng = which_first(["stress-ng"])
    if sng:
        p = subprocess.Popen([sng, "--cpu", str(jobs), "--cpu-method", "matrixprod",
                              "--metrics-brief"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _CHILDREN.append(p)
        return f"stress-ng --cpu {jobs}"
    # fallback: python busy workers
    worker = ("import time\n"
              "while True:\n"
              "    x=0\n"
              "    for i in range(2000000): x+=i*i\n")
    for _ in range(jobs):
        p = subprocess.Popen([sys.executable, "-c", worker],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _CHILDREN.append(p)
    return f"python busy-loop x{jobs}"

def start_visual(driver, video, connector):
    """Start sustained high-motion content. Returns a description string."""
    if driver in ("auto", "mpv") and video and which_first(["mpv"]):
        p = subprocess.Popen(["mpv", "--really-quiet", "--loop=inf", "--fullscreen",
                              "--no-osc", "--no-input-default-bindings", video],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _CHILDREN.append(p)
        return f"mpv fullscreen loop: {os.path.basename(video)}"
    if driver in ("auto", "glxgears") and which_first(["glxgears"]):
        env = dict(os.environ, vblank_mode="0")
        p = subprocess.Popen(["glxgears"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _CHILDREN.append(p)
        return "glxgears (continuous frames - drag it onto the external monitor)"
    warn("No mpv video / glxgears available - using MANUAL motion driver.")
    print("  → On the EXTERNAL monitor, open https://testufo.com/framerates#count=3&busy=1 "
          "(or TestUFO 'furious') FULLSCREEN and leave it running for the soak.")
    return "manual (TestUFO furious fullscreen)"

def cmd_stress(args):
    refuse_root()
    install_signal_handlers()
    sess = Session(args.workdir, args.connector, args.target)
    dm = DmesgReader()
    duration = args.minutes * 60 if not args.soak_hours else int(args.soak_hours * 3600)

    start_mode = discover_start_mode(args.connector, args.target)
    if os.path.exists(sess.meta):
        try:
            start_mode = json.load(open(sess.meta)).get("start_mode", start_mode)
        except Exception:
            pass
    else:
        sess.start(start_mode, gdctl_raw=gdctl_show(modes=True))

    # Ensure the mode under test is active.
    active = discover_start_mode(args.connector, args.target)
    guard = DisplayGuard(args.connector, start_mode if parse_mode(start_mode) else SAFE_MODE)
    try:
        if not mode_matches(active, args.target):
            warn(f"Active mode {active} != target {args.target}; setting it for the stress run.")
            if not set_mode(args.connector, args.target):
                err("Could not set the target mode. Set it manually with gdctl, then retry.")
                guard.cleanup(); return
            time.sleep(2)

        jobs = args.jobs or (os.cpu_count() or 4)
        heat_desc = "disabled (--no-heat)" if args.no_heat else start_heat(jobs)
        vis_desc = start_visual(args.driver, args.video, args.connector)
        sess.append({"type": "stress_start", "duration_s": duration,
                     "heat": heat_desc, "visual": vis_desc, "target": args.target})

        info(f"STRESS: target={args.target}  duration={duration//60} min  heat={heat_desc}")
        info(f"        visual={vis_desc}")
        info("Live tally below. Ctrl-C stops early and restores the display.")
        print()

        drops = serious = 0
        peak_temp = None
        anomalies = []
        end = time.monotonic() + duration
        start_t = time.monotonic()
        try:
            while time.monotonic() < end:
                rec = sample_once(sess, dm, args.target, args.connector)
                if isinstance(rec.get("temp_c"), (int, float)):
                    peak_temp = rec["temp_c"] if peak_temp is None else max(peak_temp, rec["temp_c"])
                if rec.get("drop"):
                    drops += 1
                    anomalies.append(("mode-drop", rec.get("temp_c")))
                sh = [h for h in rec.get("dmesg", []) if h["cls"] == "serious"]
                if sh:
                    serious += len(sh)
                    anomalies.append((f"{len(sh)} dmesg serious", rec.get("temp_c")))
                elapsed = int(time.monotonic() - start_t)
                remain = int(end - time.monotonic())
                tally = (f"{c(str(drops)+' drops', RED if drops else GRN)}  "
                         f"{c(str(serious)+' serious', RED if serious else GRN)}  "
                         f"peak={peak_temp}°C")
                if sys.stdout.isatty():
                    print(f"\r{c(f'[{elapsed//60:02d}:{elapsed%60:02d} / {remain//60} min left]', DIM)} "
                          f"{fmt_tick(rec, args.target)}  | {tally}     ", end="", flush=True)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print()
            warn("Stress interrupted early.")
        print()
        sess.append({"type": "stress_end", "drops": drops, "serious": serious,
                     "peak_temp_c": peak_temp, "elapsed_s": int(time.monotonic() - start_t),
                     "anomalies": anomalies})
        (good if (drops == 0 and serious == 0) else warn)(
            f"Stress complete: {drops} mode-drops, {serious} serious dmesg lines, peak {peak_temp}°C.")
    finally:
        _kill_children()
        guard.cleanup()


# Phase 3 - transition cyclers

def post_transition_check(sess, dm, target, connector, kind, index, total, pre_cursor):
    """After a transition, settle, then verify the link returned to the high mode."""
    time.sleep(args_settle())
    active = discover_start_mode(connector, target)
    status = connector_status()
    new_serious = 0
    detail = []
    if dm:
        for ts, line, cls in dm.new_matches():
            if cls == "serious":
                new_serious += 1
                detail.append(line)
    ok = mode_matches(active, target) and (status == "connected") and new_serious == 0
    rec = {"type": "cycle", "kind": kind, "index": index, "total": total,
           "result": "pass" if ok else "fail", "active_after": active,
           "conn": status, "new_serious": new_serious, "detail": detail[:8]}
    sess.append(rec)
    if ok:
        good(f"[{kind} {index}/{total}] returned clean: {active}, {status}.")
    else:
        reasons = []
        if not mode_matches(active, target): reasons.append(f"active={active} (not {target})")
        if status != "connected": reasons.append(f"connector={status}")
        if new_serious: reasons.append(f"{new_serious} new dmesg errors")
        err(f"[{kind} {index}/{total}] FAILED: {'; '.join(reasons)}")
        # re-establish target for a known starting state
        if not mode_matches(active, target):
            set_mode(connector, target); time.sleep(2)
    return ok

_SETTLE = 5
def args_settle():
    return _SETTLE

def cmd_sleep_wake(args):
    refuse_root(); install_signal_handlers()
    sess = Session(args.workdir, args.connector, args.target)
    dm = DmesgReader()
    start_mode = discover_start_mode(args.connector, args.target)
    guard = DisplayGuard(args.connector, start_mode if parse_mode(start_mode) else SAFE_MODE)
    passes = 0
    try:
        for i in range(1, args.cycles + 1):
            print()
            info(f"sleep-wake cycle {i}/{args.cycles}: the machine will SUSPEND now.")
            info("  After it sleeps, WAKE it (power button / key). Then press Enter here.")
            input("  Press Enter to suspend… ")
            pre = dm.snapshot_cursor() if dm else None
            r = subprocess.run(["systemctl", "suspend"])
            if r.returncode != 0:
                warn("systemctl suspend returned non-zero (polkit?). Try: systemctl suspend manually.")
            input("  (woke the machine?) Press Enter to verify the link… ")
            if post_transition_check(sess, dm, args.target, args.connector,
                                     "sleep-wake", i, args.cycles, pre):
                passes += 1
    except KeyboardInterrupt:
        print(); warn("sleep-wake interrupted.")
    finally:
        guard.cleanup()
    print(); good(f"sleep-wake: {passes}/{args.cycles} cycles returned the high mode clean.")

def cmd_replug(args):
    refuse_root(); install_signal_handlers()
    sess = Session(args.workdir, args.connector, args.target)
    dm = DmesgReader()
    start_mode = discover_start_mode(args.connector, args.target)
    guard = DisplayGuard(args.connector, start_mode if parse_mode(start_mode) else SAFE_MODE)
    passes = 0
    try:
        for i in range(1, args.cycles + 1):
            print()
            info(f"replug cycle {i}/{args.cycles}: UNPLUG the HDMI cable now.")
            if not wait_for_status("disconnected", timeout=60):
                warn("Did not observe 'disconnected' within 60 s (continuing anyway).")
            info("  Now PLUG the HDMI cable back in.")
            pre = dm.snapshot_cursor() if dm else None
            if not wait_for_status("connected", timeout=60):
                warn("Did not observe 'connected' within 60 s.")
            if post_transition_check(sess, dm, args.target, args.connector,
                                     "replug", i, args.cycles, pre):
                passes += 1
    except KeyboardInterrupt:
        print(); warn("replug interrupted.")
    finally:
        guard.cleanup()
    print(); good(f"replug: {passes}/{args.cycles} cycles re-trained to the high mode clean.")

def wait_for_status(want, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = connector_status()
        if sys.stdout.isatty():
            print(f"\r  connector status: {s}   ", end="", flush=True)
        if s == want:
            print()
            return True
        time.sleep(1)
    print()
    return False

def cmd_dpms(args):
    refuse_root(); install_signal_handlers()
    sess = Session(args.workdir, args.connector, args.target)
    dm = DmesgReader()
    start_mode = discover_start_mode(args.connector, args.target)
    guard = DisplayGuard(args.connector, start_mode if parse_mode(start_mode) else SAFE_MODE)
    gdbus = which_first(["gdbus", "busctl"])
    passes = 0
    try:
        for i in range(1, args.cycles + 1):
            print()
            info(f"dpms cycle {i}/{args.cycles}: blanking the screen…")
            pre = dm.snapshot_cursor() if dm else None
            blanked = screensaver_set(True)
            if not blanked:
                info("  Could not blank via D-Bus. Manually let the screen sleep, then wake it.")
                input("  Press Enter once the screen has blanked and you've woken it… ")
            else:
                time.sleep(max(8, args.blank_seconds))   # let DPMS power the link down
                screensaver_set(False)
                info("  Waking… (move the mouse if it stays blank)")
                time.sleep(2)
            if post_transition_check(sess, dm, args.target, args.connector,
                                     "dpms", i, args.cycles, pre):
                passes += 1
    except KeyboardInterrupt:
        print(); warn("dpms interrupted.")
    finally:
        guard.cleanup()
    print(); good(f"dpms: {passes}/{args.cycles} cycles returned the high mode clean.")

def screensaver_set(active):
    g = which_first(["gdbus"])
    if not g:
        return False
    r = subprocess.run([g, "call", "--session", "--dest", "org.gnome.ScreenSaver",
                        "--object-path", "/org/gnome/ScreenSaver",
                        "--method", "org.gnome.ScreenSaver.SetActive",
                        "true" if active else "false"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


# Phase 3 - coldboot checklist + verify-mode

def cmd_coldboot(args):
    sess = Session(args.workdir, args.connector, args.target)
    print(c("Cold-boot test - manual checklist (cannot be automated end-to-end)", BOLD))
    print(f"""
  The patched VBT currently boots via a ONE-SHOT, so a full power cycle would otherwise
  drop the unlock. To test a genuine COLD boot:

   1. Re-arm the one-shot:        sudo ./vbt_unlock.py install
        (this re-sets grubenv next_entry so the next boot uses the patched VBT once)
   2. FULL power off - not reboot. Shut down, wait ~30 s so the SoC/PHY go cold:
                                   systemctl poweroff
   3. Power on. Let GNOME come up on the external monitor.
   4. Confirm the high mode came back on a cold start:
                                   ./vbt_soak.py verify-mode
   5. (optional) repeat a few times - a warm reboot passing does NOT prove cold boot passes.

  Why this matters: a marginal link can train fine when the silicon is warm from a reboot
  but fail (or come up at 60 Hz) from cold. The verdict should include at least one cold pass.
""")
    sess.append({"type": "coldboot_checklist_shown"})

def cmd_verify_mode(args):
    refuse_root()
    sess = Session(args.workdir, args.connector, args.target)
    dm = DmesgReader()
    active = discover_start_mode(args.connector, args.target)
    status = connector_status()
    serious = [l for ts, l, cls in (dm.new_matches() if dm else []) if cls == "serious"]
    ok = mode_matches(active, args.target) and status == "connected" and not serious
    rec = {"type": "coldboot_check", "result": "pass" if ok else "fail",
           "active": active, "conn": status, "serious": len(serious)}
    sess.append(rec)
    print()
    if ok:
        good(f"verify-mode PASS: {active} active, connector {status}, no serious dmesg errors.")
    else:
        err(f"verify-mode FAIL: active={active} (want {args.target}), connector={status}, "
            f"{len(serious)} serious dmesg lines.")
        for l in serious[:6]:
            print(f"    {l}")


# Phase 4 - human visual-soak protocol

VISUAL_ITEMS = [
    ("static", "Static high-contrast pattern (white text on black, fine gridlines): any shimmer/sparkle/pixel instability?"),
    ("drag", "Fast window drag across the screen: any tearing, dropouts, edge artifacts?"),
    ("scroll", "Scrolling dense text (PDF / long web page): any ghosting or stutter beyond normal?"),
    ("solids", "Solid color fields (full red, full blue, full white): any sparkles? (MOST sensitive test)"),
    ("feel", "A few hours of real use: does anything FEEL off that the logs didn't flag?"),
]

def cmd_visual(args):
    refuse_root()
    sess = Session(args.workdir, args.connector, args.target)
    print(c("Phase 4 - human visual-soak protocol", BOLD))
    print("Run each check on the EXTERNAL monitor at the high refresh, then answer.")
    print("Answer y = artifact SEEN (bad), n = clean (good). Add notes after a slash, e.g. 'y / faint sparkle on red'.\n")
    answers = {}
    artifacts = 0
    for key, prompt in VISUAL_ITEMS:
        print(c(f"  [{key}] ", CYN) + prompt)
        while True:
            raw = input("     artifact seen? [y/n] (+ optional ' / note'): ").strip()
            verdict, _, note = raw.partition("/")
            v = verdict.strip().lower()
            if v in ("y", "yes", "n", "no"):
                seen = v in ("y", "yes")
                answers[key] = {"artifact": seen, "note": note.strip()}
                if seen:
                    artifacts += 1
                break
            print("     please answer y or n.")
        print()
    sess.append({"type": "human", "answers": answers, "artifacts": artifacts,
                 "mode": args.target})
    (good if artifacts == 0 else warn)(
        f"Recorded visual-soak: {artifacts} of {len(VISUAL_ITEMS)} checks reported an artifact.")


# status + gdctl-raw

def cmd_status(args):
    refuse_root()
    dm = DmesgReader()
    active = gdctl_active(args.connector)
    modes = gdctl_modes(args.connector)
    print(c("VBT soak - current snapshot", BOLD))
    print(f"  connector (gdctl) : {args.connector}   (kernel: {KCONNECTOR})")
    print(f"  active mode       : {active or c('UNPARSED - run gdctl-raw', YEL)}")
    print(f"  target            : {args.target}  -> {'MATCH' if mode_matches(active, args.target) else c('NOT matched', YEL)}")
    print(f"  advertised modes  : {', '.join(modes[:8]) or '-'}")
    print(f"  connector status  : {connector_status()}")
    print(f"  package temp      : {package_temp_c()} °C")
    print(f"  dmesg access      : {'ok' if dm.available() else 'DISABLED (needs privilege)'}")
    if dm.available():
        hits = dm.new_matches()
        ser = [l for ts, l, cls in hits if cls == "serious"]
        print(f"  recent serious    : {len(ser)}")
        for l in ser[:5]:
            print(f"      {l}")

def cmd_gdctl_raw(args):
    refuse_root()
    raw_active = gdctl_show(modes=False)
    raw_modes = gdctl_show(modes=True)
    if raw_active is None and raw_modes is None:
        err("gdctl not found.")
        return
    print(c("=== gdctl show  (active mode lives here) ===", BOLD))
    print(raw_active or "(no output)")
    print(c("\n=== gdctl show --modes  (advertised list) ===", BOLD))
    print(raw_modes or "(no output)")
    print(c("\n--- parsed ---", BOLD))
    active = parse_gdctl(raw_active, args.connector)["active"]
    modes = parse_gdctl(raw_modes, args.connector)["modes"]
    print(f"active={active}")
    print(f"modes ({len(modes)})={modes}")


# Verdict

def cmd_verdict(args):
    sess = Session(args.workdir, args.connector, args.target)
    evs = sess.read()
    if not evs:
        err(f"No events at {sess.events}. Run `monitor` / `stress` / cyclers first.")
        return

    ticks = [e for e in evs if e.get("type") == "tick"]
    cycles = [e for e in evs if e.get("type") == "cycle"]
    humans = [e for e in evs if e.get("type") == "human"]
    coldchecks = [e for e in evs if e.get("type") == "coldboot_check"]

    # mode drops: count distinct episodes (consecutive drop ticks = one episode)
    drop_ticks = drop_episodes = 0
    in_drop = False
    drop_temps = []
    unknown_ticks = 0
    peak_temp = None
    temps = []
    for e in ticks:
        if isinstance(e.get("temp_c"), (int, float)):
            temps.append(e["temp_c"])
            peak_temp = e["temp_c"] if peak_temp is None else max(peak_temp, e["temp_c"])
        if e.get("unknown"):
            unknown_ticks += 1
        if e.get("drop"):
            drop_ticks += 1
            if isinstance(e.get("temp_c"), (int, float)):
                drop_temps.append(e["temp_c"])
            if not in_drop:
                drop_episodes += 1
                in_drop = True
        else:
            in_drop = False

    # dmesg serious lines, de-duplicated by (kts,line)
    serious_set, info_count = set(), 0
    serious_temps = []
    for e in ticks:
        for h in e.get("dmesg", []):
            if h.get("cls") == "serious":
                serious_set.add((h.get("kts"), h.get("line")))
                if isinstance(e.get("temp_c"), (int, float)):
                    serious_temps.append(e["temp_c"])
            elif h.get("cls") == "info":
                info_count += 1
    serious_dmesg = len(serious_set)

    # transitions
    by_kind = {}
    failed_cycles = 0
    for e in cycles:
        k = e.get("kind", "?")
        by_kind.setdefault(k, {"pass": 0, "fail": 0})
        if e.get("result") == "pass":
            by_kind[k]["pass"] += 1
        else:
            by_kind[k]["fail"] += 1
            failed_cycles += 1
    cold_pass = sum(1 for e in coldchecks if e.get("result") == "pass")
    cold_fail = sum(1 for e in coldchecks if e.get("result") == "fail")

    human_artifacts = humans[-1]["artifacts"] if humans else None

    # classification
    issues = serious_dmesg + drop_episodes + failed_cycles
    artifacts = human_artifacts or 0
    heat_only = bool(drop_temps or serious_temps) and \
        all(t >= 75 for t in (drop_temps + serious_temps)) if (drop_temps or serious_temps) else False

    catastrophic = (drop_episodes >= 3 or serious_dmesg >= 3 or failed_cycles >= 2 or artifacts >= 2)
    if issues == 0 and artifacts == 0 and (human_artifacts is not None):
        verdict, color = "PASS", GRN
    elif issues == 0 and artifacts == 0 and human_artifacts is None:
        verdict, color = "PASS (pending human soak)", GRN
    elif catastrophic:
        verdict, color = "FAIL", RED
    else:
        verdict, color = "MARGINAL", YEL

    # report
    print(c("══════════════ VBT 144 Hz SOAK VERDICT ══════════════", BOLD))
    print(f"  target mode under test : {args.target}")
    print(f"  log                    : {sess.events}")
    print()
    print(c("  Raw counts", BOLD))
    print(f"    sample ticks         : {len(ticks)}   (unknown/unparsed: {unknown_ticks})")
    print(f"    mode-drop episodes   : {drop_episodes}  (total drop ticks: {drop_ticks})")
    print(f"    serious dmesg lines  : {serious_dmesg}   (info/context: {info_count})")
    print(f"    failed transitions   : {failed_cycles}")
    for k, v in sorted(by_kind.items()):
        print(f"        {k:<12} pass {v['pass']}  fail {v['fail']}")
    print(f"    cold-boot checks     : pass {cold_pass}  fail {cold_fail}")
    print(f"    peak package temp    : {peak_temp} °C" + (f"   (median {sorted(temps)[len(temps)//2]}°C)" if temps else ""))
    if drop_temps or serious_temps:
        print(f"    temp at anomalies    : {sorted(set(drop_temps + serious_temps))}")
    print(f"    human artifacts      : {human_artifacts if human_artifacts is not None else 'not recorded (run `visual`)'}")
    print()
    print(c(f"  VERDICT: {verdict}", color))
    print()

    if verdict.startswith("PASS"):
        print("  → Zero drops, zero serious link errors, all transitions clean"
              + ("" if human_artifacts is not None else " (still run `visual` for the human soak before promoting)"))
        print("  → Safe to promote the patched entry to default (a separate manual step in vbt_unlock):")
        print("       sudo grubby --set-default /boot/loader/entries/<stem>-vbtpatched.conf")
    elif verdict == "MARGINAL":
        print("  → It holds and is usable, but there were occasional issues"
              + (" that appeared only when hot (≥75 °C)." if heat_only else "."))
        print(f"  → Recommend making {FALLBACK_MODE} (120 Hz / 297 MHz) the daily default, keep 144 opt-in.")
        print("     Confirm 120 is rock-solid the same way:")
        print(f"       ./vbt_soak.py stress --target {FALLBACK_MODE} --soak-hours 1")
        print(f"       ./vbt_soak.py sleep-wake --target {FALLBACK_MODE} ; ./vbt_soak.py verdict --target {FALLBACK_MODE}")
    else:
        print("  → Repeated mode drops / link errors / visible artifacts.")
        print(f"  → Test {FALLBACK_MODE} the same way; if 120 ALSO fails, 60 Hz is this board's honest ceiling - revert:")
        print("       sudo ./vbt_unlock.py revert")
    print()
    print(c("  Decision rule: ", DIM) + "PASS = promote 144 · MARGINAL = default 120, 144 opt-in · FAIL = revert to 60.")
    print(c("  These are raw, reproducible numbers; drop them straight into the TESTED-ON table.", DIM))


# CLI

def build_parser():
    p = argparse.ArgumentParser(
        prog="vbt_soak.py",
        description="Soak/stability test for the VBT HDMI 144 Hz unlock. Read-only on system "
                    "state; drives display modes via gdctl and reads logs. Run as your normal user.")
    p.add_argument("--workdir", default=DEFAULT_WORKDIR, help=f"timeline/log dir (default {DEFAULT_WORKDIR})")
    p.add_argument("--connector", default=CONNECTOR, help=f"gdctl connector (default {CONNECTOR})")
    p.add_argument("--target", default=TARGET_MODE, help=f"mode under test (default {TARGET_MODE})")
    sub = p.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("monitor", help="Phase 1: passive logger (run for the whole session)")
    m.add_argument("--interval", type=int, default=10, help="seconds between samples (default 10)")
    m.add_argument("--duration", type=float, default=0, help="minutes to run (0 = until Ctrl-C)")
    m.set_defaults(func=cmd_monitor)

    s = sub.add_parser("stress", help="Phase 2: sustained 144 Hz motion + heat, live tally")
    s.add_argument("--minutes", type=int, default=30, help="duration in minutes (default 30)")
    s.add_argument("--soak-hours", type=float, default=0, help="overnight run, overrides --minutes")
    s.add_argument("--no-heat", action="store_true", help="skip CPU thermal load (NOT recommended)")
    s.add_argument("--jobs", type=int, default=0, help="thermal-load workers (default = all cores)")
    s.add_argument("--driver", choices=["auto", "mpv", "glxgears", "manual"], default="auto")
    s.add_argument("--video", default="", help="path to a high-bitrate video for the mpv driver")
    s.add_argument("--interval", type=int, default=5, help="sample interval during stress (default 5)")
    s.set_defaults(func=cmd_stress)

    for name, fn, helptext in [
        ("sleep-wake", cmd_sleep_wake, "Phase 3: suspend/resume cycler"),
        ("replug", cmd_replug, "Phase 3: HDMI unplug/replug cycler"),
        ("dpms", cmd_dpms, "Phase 3: screen blank/wake cycler"),
    ]:
        cp = sub.add_parser(name, help=helptext)
        cp.add_argument("-n", "--cycles", type=int, default=5, help="number of cycles (default 5)")
        if name == "dpms":
            cp.add_argument("--blank-seconds", type=int, default=10, help="blank duration per cycle")
        cp.set_defaults(func=fn)

    cb = sub.add_parser("coldboot", help="Phase 3: print the cold-power-cycle checklist")
    cb.set_defaults(func=cmd_coldboot)

    vm = sub.add_parser("verify-mode", help="one-shot: is the target high mode active + clean? (use after coldboot)")
    vm.set_defaults(func=cmd_verify_mode)

    vis = sub.add_parser("visual", help="Phase 4: record the human visual-soak protocol")
    vis.set_defaults(func=cmd_visual)

    vd = sub.add_parser("verdict", help="aggregate the timeline -> PASS / MARGINAL / FAIL")
    vd.set_defaults(func=cmd_verdict)

    st = sub.add_parser("status", help="quick current snapshot")
    st.set_defaults(func=cmd_status)

    gr = sub.add_parser("gdctl-raw", help="dump raw `gdctl show --modes` to sanity-check parsing")
    gr.set_defaults(func=cmd_gdctl_raw)

    return p

def main():
    args = build_parser().parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        print()
        err("interrupted")
        sys.exit(130)

if __name__ == "__main__":
    main()
