# vbt-hdmi-unlock

Lots of budget Intel laptops cap their HDMI port at 1080p60 in firmware, even though the silicon does far more. On the one I tested, the cap was a single byte in the VBT (the table the BIOS hands the i915 driver) rather than a hardware limit. Clear that byte and the same port runs 1080p144.

`vbt_unlock.py` finds the HDMI rate field, lifts the cap to platform-max, and loads the patched table back through the kernel's `i915.vbt_firmware` override: no BIOS flash, fully reversible, and it boots behind a one-shot entry so a black screen self-heals on a power-cycle.

<p align="center">
  <img src="docs/144hz-testufo.png" alt="144 Hz on the external monitor" width="640">
  <br>
  <sub>A 165 MHz spec'd HDMI port running at 337.5 MHz after the VBT cap is lifted.</sub>
</p>

## What's in here

| File | What it is |
|------|------------|
| [vbt_unlock.py](vbt_unlock.py) | The tool: dump, patch, install (one-shot boot entry), verify, revert, setmode. |
| [vbt_soak.py](vbt_soak.py) | Read-only stability soak test, run before you make a mode permanent. |
| [LICENSE](LICENSE) | MIT, no warranty. |

## Quickstart

```bash
grep GRUB_DEFAULT /etc/default/grub        # should say: saved

sudo ./vbt_unlock.py baseline              # dump the VBT, find the byte (read this output)
sudo ./vbt_unlock.py patch                 # patch the byte, re-decode to confirm
sudo ./vbt_unlock.py install --dry-run     # preview the changes it would make
sudo ./vbt_unlock.py install               # patched VBT + non-default boot entry, armed once
sudo reboot

sudo ./vbt_unlock.py verify                # did it load, which clocks came back
./vbt_unlock.py setmode --list             # grab the exact mode string, then set it
./vbt_unlock.py setmode --mode 1920x1080@144
```

If the screen goes black anywhere, power-cycle: the patched entry is one-shot, so you land back on stock. `revert` cleans up the install; `status` shows current state.

## The byte

The HDMI child device has one byte: max data rate in the top 3 bits, level shifter in the bottom 5.

```
0x45  ->  rate 010 = 165 MHz   |  ls 0x05      stock, capped
0x05  ->  rate 000 = platform  |  ls 0x05      patched, uncapped
```

The edit zeroes the rate field and leaves the level shifter unchanged. The driver never checksums the VBT (it checks the `$VBT` signature and some bounds), so there is nothing to recompute; the byte is written in place and the file keeps its size.

The tool keys off the **rate field** rather than the exact byte: it finds the HDMI child structurally, refuses unless the field reads an actual cap, then lifts whatever cap it finds (165, 297, …) to platform max while preserving that machine's own level-shifter bits. So `0x45` is only the value from my dump; laptops with a different level shifter still work. `--target-rate` sets a specific ceiling instead of platform max; `--handle`/`--devtype` retarget a non-standard port. Format details in the deep dive.

## Why this won't brick anything

- **The internal screen is unaffected.** The byte belongs to the HDMI child; the laptop panel is a separate eDP device, already at platform-max. The worst case is an external monitor that stays black while the internal one works normally.
- **Stock boot is never modified.** The patch is a new, non-default BLS entry booted once via GRUB `next_entry` (consumed at the menu before the kernel loads). If the patched boot fails, a power-cycle returns you to the stock entry; no rescue media is needed.
- **The hardware can't be over-volted.** Too high a clock simply fails to train (black screen or sparkles); there is no path to over-volt anything.

## Making it permanent (and the kernel-update trap)

`install` is one-shot: every reboot lands you back on stock until you say otherwise. Stress-test first with [vbt_soak.py](vbt_soak.py) (suspend/resume, replug, DPMS, sustained motion, then a PASS/MARGINAL/FAIL verdict). To make it stick, two things must hold on every boot:

1. **Firmware embedded in the initramfs.** `install` writes a dracut conf (`install_items+=" /lib/firmware/i915/vbt_patched.bin "`) and verifies it with `lsinitrd`, because i915 loads early from the initramfs on Fedora; a file just sitting on disk isn't seen.
2. **The kernel arg on every entry.** A kernel update creates a fresh BLS entry *without* `i915.vbt_firmware`, so the cap quietly returns. Durable fix: add the arg to `GRUB_CMDLINE_LINUX` in `/etc/default/grub`, then `sudo grub2-mkconfig -o /boot/grub2/grub.cfg`.

`revert` removes the entry, firmware, and dracut conf and rebuilds the initramfs (pull the `GRUB_CMDLINE_LINUX` arg too if you added it).

## Deep dive

Short version: the port was capped to 1080p60 by one VBT byte, that cap was deliberate, and lifting it gives 1080p144 clean. Evidence below.

<details>
<summary><b>Where the cap lives</b></summary>

<br>

The BIOS hands i915 the **VBT** (Video BIOS Table): a binary description of every display output and its per-port limits, including each HDMI port's max TMDS clock. The driver doesn't probe that limit, it reads it from the table the OEM wrote. The field is `hdmi_max_data_rate`, 3 bits (from `drivers/gpu/drm/i915/display/intel_vbt_defs.h`):

| value | TMDS cap | rough refresh ceiling |
|------:|---------|-------------------------------|
| `0` | platform max (no cap, let the chip decide) | whatever the PHY can do |
| `1` | 297 MHz | 1080p120 |
| `2` | 165 MHz | 1080p60 |
| `3` | 594 MHz | 4K60 |
| `4` | 340 MHz | 4K30 / 1080p120 |
| `5` | 300 MHz | ~1440p100 |

(Values `3`-`5` were added in VBT 249+. Any non-zero value is an explicit cap; the tool lifts whichever it finds.)

165 MHz is the old HDMI 1.x single-link ceiling, so rate `2` limits the port to 1080p60 in software. The PHY underneath (an Intel combo PHY, Alder Lake on my machine) does HDMI 2.0 up to 600 MHz TMDS natively, roughly 3.6× the 165 MHz cap, so the cap is set by the VBT rather than the silicon.

</details>

<details>
<summary><b>Reading the VBT</b></summary>

<br>

Pull the live VBT from debugfs and decode it with `intel_vbt_decode` (igt-gpu-tools):

```bash
sudo cat /sys/kernel/debug/dri/0000:00:02.0/i915_vbt > vbt.bin
```

(The DRI path may differ; the tool globs for it.) The external HDMI child on mine: device type `0x60D2` (`DEVICE_TYPE_HDMI`), handle `0x0004` (EFP1), DVO port `DVO_PORT_DPB` (7, DisplayPort B internally). Its decode line read `HDMI max data rate: 165 MHz`, explicit, not "platform max".

</details>

<details>
<summary><b>The byte, in full</b></summary>

<br>

The rate field shares a byte with the level-shifter value (little-endian x86 layout):

```
bit   7   6   5   4   3   2   1   0
    [ rate field  ] [ level shifter      ]
       3 bits            5 bits
```

`hdmi_max_data_rate = (byte >> 5) & 0x7`, `hdmi_level_shifter_value = byte & 0x1F`. My capped byte was `0x45` (`010` = 165 MHz | ls `0x05`); patched is `0x05` (`000` = platform | ls unchanged). Nothing else in the table changes, the size stays the same, and since the driver never checksums the VBT there's nothing to recompute.

</details>

<details>
<summary><b>Why I'm sure it was on purpose</b></summary>

<br>

The same VBT's internal eDP panel reads **platform max** (uncapped), while the external HDMI child reads an explicit 165 MHz. Two outputs in one table, one left at the platform maximum and the other set to a specific lower value, points to a deliberate per-port choice at board bring-up rather than a default that was left in place. The level-shifter value next to it is likewise a non-default, deliberately set number. The VBT does not record *why* the port was capped; on this board it runs 144 Hz once the cap is lifted.

</details>

<details>
<summary><b>Finding the byte without hardcoding an offset</b></summary>

<br>

My byte sat at file offset `0x1de`, but writing to the wrong offset of a firmware blob can be unrecoverable, so the tool never hardcodes it. It locates the child two ways and cross-checks:

1. **Structural parse:** VBT header → BDB offset → walk BDB blocks to id 2 (General Definitions), which has a **5-byte header** (`crt_ddc_gmbus_pin`, a DPMS bitfield, `boot_display[2]`, `child_dev_size`) before the child array at offset 5; walk children by `child_dev_size`, matching handle `0x0004` / devtype `0x60D2`.
2. **Signature search:** scan the block for the child header (`04 00 d2 60`) on a child-aligned offset.

If both find a child and disagree, it aborts; if only one does, it proceeds (refusing on multiple matches). The rate byte is at child offset +7, and it patches only if the field reads an actual cap, refusing on any ambiguity rather than guessing. Porting note: the 5-byte General Definitions header (`offsetof(struct bdb_general_definitions, devices) == 5`) is the assumption to get right, getting it wrong slices every child off by one with no obvious symptom.

</details>

<details>
<summary><b>The override mechanism</b></summary>

<br>

`i915.vbt_firmware` points the driver at a VBT under `/lib/firmware/` and loads it instead of the BIOS one (full replacement; falls back to BIOS if the load fails). Install: drop the patched VBT at `/lib/firmware/i915/vbt_patched.bin`, add `i915.vbt_firmware=i915/vbt_patched.bin` to the kernel cmdline, and **embed it in the initramfs**. On Fedora i915 loads early, so `request_firmware()` runs before root is mounted; an un-embedded file is silently a no-op (dmesg warning, then fallback to the BIOS VBT). The tool writes the dracut conf, rebuilds, and verifies with `lsinitrd` before it arms the boot.

</details>

<details>
<summary><b>The fail-safe boot path</b></summary>

<br>

Fedora's Boot Loader Spec plus a GRUB one-shot:

- The patch is a **brand-new, non-default** BLS entry (a clone of the running entry plus the one arg). The default entry is never touched.
- It's booted **once** via grubenv `next_entry`, which GRUB consumes at the menu before the kernel loads, then clears.
- A bad boot, power-cycle, and GRUB falls back to `GRUB_DEFAULT=saved` (Fedora's default; the tool checks) → stock. No rescue USB, no editing GRUB by hand.

With the eDP immunity, the worst realistic outcome is a black external monitor and a fine internal one; boot always completes, then run `revert`.

</details>

<details>
<summary><b>Constants verified before touching hardware</b></summary>

<br>

| Thing | Value | Verified against |
|-------|-------|------------------|
| `bdb_offset` location | u32 at byte 28 of the VBT header | kernel `intel_vbt_defs.h` |
| General Definitions header | **5 bytes** (`child_dev_size` at offset 4, array at 5) | kernel `intel_vbt_defs.h` + igt |
| HDMI rate byte | child offset +7 | kernel + igt struct layout |
| rate / level-shifter split | rate = bits 7-5, ls = bits 4-0 | kernel struct, little-endian x86 |
| rate encoding | 0=platform, 1=297, 2=165, 3=594, 4=340, 5=300 (3-5 in VBT 249+) | `intel_vbt_defs.h` enum + `intel_bios.c` |
| `DEVICE_TYPE_HDMI` / `DVO_PORT_DPB` | `0x60D2` / `7` | kernel + igt |
| `dvo_port` field | child offset 16 | kernel + igt struct layout |
| checksum validation | **none** (only `$VBT` sig + bounds) | `intel_bios.c` (`intel_bios_is_valid_vbt`) |
| `vbt_firmware` behaviour | full replacement at probe, needs initramfs embed on Fedora | `intel_display_params.c`, `intel_bios.c`, dracut docs |
| BLS one-shot | `next_entry` consumed at menu, cleared, power-cycle → `GRUB_DEFAULT=saved` | GRUB `00_header.in`, blscfg |

Re-check these against your kernel's tree before porting; the VBT format evolves across BDB versions.

</details>

<details>
<summary><b>Why the cap exists at all</b></summary>

<br>

The VBT shows the cap was deliberate but not why. The most likely explanation is validation cost rather than part cost. Intel's platform supports HDMI 2.0, but the OEM has to certify its specific board (trace routing, level shifter, connector) for signal integrity and EMI at whatever clock it advertises. Certifying 1080p60 is cheap; certifying 120 or 144 Hz across temperature and manufacturing tolerance takes more lab time, with little advertised-spec benefit on a budget model. Product segmentation may also play a part: the higher-tier SKU with a USB-C DisplayPort output is the marketed video path. Either way, the VBT alone can't say whether the traces carry more; only testing the hardware can, and on this board they run 337.5 MHz (2.27× the certified clock) cleanly.

</details>

<details>
<summary><b>Sources</b></summary>

<br>

- `drivers/gpu/drm/i915/display/intel_vbt_defs.h`: struct layouts, `DEVICE_TYPE_HDMI`, `DVO_PORT_DPB`, rate encoding, the 5-byte General Definitions header
- `drivers/gpu/drm/i915/display/intel_bios.c`: `intel_bios_is_valid_vbt` (no checksum), `vbt_firmware` load + fallback order
- `drivers/gpu/drm/i915/display/intel_display_params.c`: the `vbt_firmware` module param
- igt-gpu-tools `tools/intel_vbt_decode.c`: independent decoder, an optional second opinion
- GNU GRUB `util/grub.d/00_header.in` + blscfg: `next_entry` one-shot, entry id = BLS filename minus `.conf`

Credit to the i915 maintainers who built `vbt_firmware` and documented the bitfields, igt-gpu-tools, and the people who uncapped this class of port under Windows years back, whose posts are why I figured the cap was software and worth lifting.

</details>

## Which laptops this applies to

The cap is a per-board firmware choice, so there's no official list, but the silicon side is public, which is enough to tell a candidate from a lost cause.

**Eligible by silicon:** every Intel iGPU from **Ice Lake (Gen11) onward** has a combo PHY that natively does at least HDMI 2.0 (600 MHz TMDS, 4K60). So a laptop on one of these advertised as "HDMI 1.4 / 1080p60" is limited by the board's VBT rather than the chip:

| Intel iGPU generation | Native HDMI | Candidate? |
|---|---|---|
| Skylake / Kaby / Coffee / Comet Lake (Gen9 / 9.5) | HDMI 1.4 (4K30) | No, genuinely HDMI 1.4 silicon |
| Ice Lake (Gen11); Tiger / Rocket / Alder / Raptor Lake (Xe) | HDMI 2.0 (4K60) | Yes |
| Meteor Lake, Lunar Lake (Xe / Xe2) | HDMI 2.1 (FRL) | Yes, cap can sit far below the silicon |

Sources: kernel [`intel_vbt_defs.h`](https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/i915/display/intel_vbt_defs.h); Intel ARK "Max Resolution (HDMI)" per generation; [Intel Graphics](https://en.wikipedia.org/wiki/Intel_Graphics_Technology) / [HDMI](https://en.wikipedia.org/wiki/HDMI).

**Confirmed by this method:** just the row below so far. I could not find a public writeup of anyone editing `hdmi_max_data_rate` specifically to raise an HDMI limit, so this particular approach may be uncommon; most community HDMI uncapping uses CRU on Windows or `edid_override` on Linux. The cap is software rather than silicon, though: the same Intel laptop shows up capped on one OS and uncapped on the other (e.g. Iris Xe at [1440p144 on Linux but 1440p60 on Windows](https://learn.microsoft.com/en-us/answers/questions/3887273/windows-limiting-hdmi-2-0-to-hdmi-1-4-on-lenovo-id), and [the reverse](https://bbs.archlinux.org/viewtopic.php?id=279354)).

**Where it won't help:** most Intel iGPUs top out around a **~593 MHz pixel clock** regardless of the VBT (so 1080p144 / 1440p100-ish, not 4K144); some thin-and-lights wire HDMI through a **retimer/LSPCon** that is a real limit; and a **vendor BIOS update** can re-lock a cap, sometimes unrecoverably.

## Did it work on yours?

| Laptop | iGPU | BDB | Byte | Result |
|--------|------|----:|------|--------|
| Dell Inspiron 15 3520 (P112F) | Iris Xe / i7-1255U | 249 | `0x45`→`0x05` | 1080p144 @ 337.5 MHz, clean |

Add a row if you run it, **even if it failed** ("cap was software but mine only does 120, 144 sparkles" is genuinely useful). Open a PR or issue with: laptop model, iGPU, BDB version (`baseline` prints it), stock→patched byte, and the highest mode that held clean plus anything that sparkled or black-screened.

## What you need

An Intel laptop on the **i915** driver; Fedora (the install scripting assumes Fedora's BLS + GRUB + dracut; the method works anywhere, the scripting doesn't); `python3` / `dracut` / `grub2-editenv`; and a **High Speed HDMI cable rated for 340 MHz+** (a bad cable fails the high modes on its own). `igt-gpu-tools` (`intel_vbt_decode`) is optional but handy for a second opinion.

## What this isn't

This changes the i915 VBT `hdmi_max_data_rate` field only. It does not apply to AMD, and it cannot exceed a genuine hardware limit; it only reveals whether a given port's cap is set in firmware or in silicon. On the board I tested it was set in firmware; other boards may differ, which is why the table exists.

## Disclaimer

Not affiliated with any laptop vendor or Intel. This pokes firmware data and bootloader config; run it at your own risk (it might void your warranty). It is hardware-dependent: on some boards the higher modes simply won't display because the traces can't carry them, which is a legitimate outcome rather than a bug. As far as anyone knows nothing here can over-volt or damage hardware (a too-high clock fails to link rather than damaging silicon), but treat that as a reason to expect safety rather than a guarantee. I take no responsibility for what happens to your machine. If you can't read the code and recover the laptop by hand, don't run it.

Also adding the note that this was mostly done with help of LLM so.. Although i have done the best i can to test out and verify the claims and figure out any bugs i cant be sure thus you can do PR request if any issues you find and fixed or issue tab for something more specific. :3 - Astoko

MIT, no warranty. See [LICENSE](LICENSE).
