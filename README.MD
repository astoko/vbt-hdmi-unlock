# vbt-hdmi-unlock

Lots of budget Intel laptops ship with their HDMI port capped at 1080p60 in firmware. The spec sheet says "1080p60, no 4K/2K output" and the driver enforces it to the letter, even though the chip can do far more. On the one I tested, that cap turned out to be a single byte in a firmware table, not a hardware limit. The same port is running 1080p144 as I write this.

Here's how to find that byte and flip it.

<p align="center">
  <img src="docs/144hz-testufo.png" alt="144 Hz on the external monitor" width="640">
  <br>
  <sub>A 165 MHz spec'd port doing 337.5 MHz. The silicon never cared about the cap; the vendor just didn't bother certifying past 60.</sub>
</p>

---

I bought a 144Hz monitor, plugged it into the laptop, and GNOME would only give me 60. Figured it was a cable or a Wayland thing. It wasn't. The Intel chip in it does HDMI 2.0 natively, up to 600 MHz TMDS. So 60Hz over HDMI made no sense, and the more I dug the more it looked like somebody had just *decided* the port would do 60 and wrote it down.

They had. It's in the VBT, the table the BIOS hands the i915 driver that says what each port is allowed to do. I dumped it and decoded it, and there it was in black and white: the internal panel set to "platform max," do-whatever-the-silicon-can. The HDMI port? Pinned to 165 MHz. Same table, right next to each other, one of them throttled on purpose. You don't set one port to max and type 165 into the other by accident.

So I changed the byte. `vbt_unlock.py` dumps the VBT, finds the HDMI rate field, clears the cap to platform-max, and loads the patched table back through the kernel's `i915.vbt_firmware` override. No BIOS flash, no permanent change to anything, and it boots behind a one-shot entry so if it ever black-screens you just power-cycle and you're back on stock. First mode I tried held clean. So did 144. The board carries more than twice the clock it was certified for, and it always could.

## What's in here

| File | What it is |
|------|------------|
| [vbt_unlock.py](vbt_unlock.py) | The tool. Dumps/patches the VBT, installs it behind a one-shot boot entry, verifies, reverts, sets the mode. |
| [vbt_soak.py](vbt_soak.py) | Stability soak test: run it *after* the unlock to decide whether the high mode is durable enough to make permanent. Read-only on `/boot`, firmware, and grubenv; it only drives display modes and reads logs. |
| [LICENSE](LICENSE) | MIT, no warranty. |

## Quickstart

```bash
grep GRUB_DEFAULT /etc/default/grub        # should say: saved

sudo ./vbt_unlock.py baseline              # dump the VBT, find the byte (actually read this output)
sudo ./vbt_unlock.py patch                 # patch the byte, re-decode to confirm
sudo ./vbt_unlock.py install --dry-run     # preview the changes it would make
sudo ./vbt_unlock.py install               # patched VBT + a non-default boot entry, armed once
sudo reboot

sudo ./vbt_unlock.py verify                # did it load, which clocks came back
./vbt_unlock.py setmode --list             # grab the exact mode string, then set it
./vbt_unlock.py setmode --mode 1920x1080@144
```

If the screen goes black anywhere in here, power-cycle. The patched entry is one-shot, so you land back on stock without doing anything. `sudo ./vbt_unlock.py revert` undoes the install (firmware, boot entry, dracut conf, initramfs). `sudo ./vbt_unlock.py status` shows the current install/boot state at any point.

## The byte

The HDMI child device has one byte holding two things, the max data rate in the top 3 bits, the level shifter in the bottom 5:

```
0x45  ->  rate 010 = 165 MHz   |  ls 0x05      stock, capped
0x05  ->  rate 000 = platform  |  ls 0x05      patched, uncapped
```

That's the entire edit. One byte, the rate field zeroed to "let the chip decide," level shifter left alone. The driver never checksums the VBT (it only checks the `$VBT` signature and some bounds), so you don't recompute anything, you just keep the file the same size and write the byte.

The tool doesn't hardcode where the byte is, or what's in it. It parses the VBT structure to find the HDMI child, reads the rate byte at offset 7, and keys off the **rate field** rather than the exact byte: it refuses unless that field currently reads an actual cap, then lifts whatever cap it finds (165, 297, …) to platform max while leaving that machine's own level-shifter bits in the low 5 untouched. So `0x45` above is just my dump; a different laptop with a different level shifter still works. (`--target-rate` sets a specific ceiling instead of full platform max; `--handle`/`--devtype` retarget a non-standard port.) The full format breakdown is folded into the deep dive below.

## Why this won't brick anything

This was the part I cared about before running it on my only laptop, so:

The byte belongs to the **HDMI** device. The internal screen is a separate eDP device the patch doesn't go near, and it's already at platform-max anyway. There is no edit here that can touch the laptop panel. Worst case is the external monitor goes black and the internal one is completely fine.

The stock boot entry is never modified. The patch is a **new** entry that gets booted exactly once, via GRUB's `next_entry`, which is consumed at the menu before the kernel even loads. Patched boot dies, power-cycle, stock, every time, no rescue USB.

And nothing here can physically hurt the hardware. Push the clock too high and the link just fails to train: black screen or sparkles. It can't over-volt anything; there's no path for it.

## Making it permanent (and the kernel-update trap)

`install` is deliberately **one-shot**. Every reboot after the first lands you back on stock unless you tell it otherwise. That's the safety net, and you should leave it that way until you've actually stress-tested the mode. That's what [vbt_soak.py](vbt_soak.py) is for: run it through suspend/resume, replug, DPMS, and a sustained-motion soak, and let it give you a PASS/MARGINAL/FAIL before you trust it.

Once you trust it, two things have to be true on *every* boot:

1. **The firmware is in the initramfs.** `install` already writes `/etc/dracut.conf.d/99-vbt-unlock.conf` (`install_items+=" .../vbt_patched.bin "`), so dracut embeds the blob into every initramfs it builds, including ones for future kernels. On Fedora `i915` probes early from the initramfs, so the file *has* to be in there; a copy sitting on disk isn't enough. The tool verifies this with `lsinitrd` before it'll arm the boot.
2. **The kernel arg is on the entry you boot.** This is the trap. Promoting the one-shot to default just points GRUB's saved default at the patched BLS entry, but **a kernel update creates a brand-new BLS entry that won't have `i915.vbt_firmware` on it**, so the cap quietly comes back on the new kernel. The durable fix is to put the arg where every entry inherits it:

   ```bash
   # add i915.vbt_firmware=i915/vbt_patched.bin to GRUB_CMDLINE_LINUX in /etc/default/grub,
   # then regenerate so existing + future entries pick it up:
   sudo grub2-mkconfig -o /boot/grub2/grub.cfg
   ```

   With the arg in `GRUB_CMDLINE_LINUX` and the firmware embedded by the dracut conf, new kernels come up unlocked on their own. Without that, every kernel update silently reverts you and you'll be confused for a week.

`revert` removes the entry, firmware, and dracut conf and rebuilds the initramfs back to stock. If you went the `GRUB_CMDLINE_LINUX` route, pull that arg out by hand too.

## Deep dive

The short claim: the HDMI port was capped to 1080p60 by one byte in the firmware, that cap was a deliberate choice and not a hardware limit, and lifting it gets 1080p144 clean. Everything below is the evidence for each of those. Expand what you want.

<details>
<summary><b>Where the cap lives</b></summary>

<br>

When an Intel laptop boots, the BIOS hands the `i915` driver a blob called the **VBT** (Video BIOS Table). It's a binary structure that describes every display output on the machine: which ports physically exist, what type each one is (eDP, HDMI, DisplayPort…), and a pile of per-port parameters including, for HDMI ports, the maximum TMDS clock the driver is allowed to drive.

That last bit is the whole game. The driver doesn't probe the port and discover its limit; it reads the limit out of a table the OEM wrote. If the OEM writes a low number, the driver enforces a low number, no matter what the silicon could actually do.

The field is called `hdmi_max_data_rate`. It's three bits, and the kernel decodes it like this (from `drivers/gpu/drm/i915/display/intel_vbt_defs.h`):

| value | TMDS cap | rough refresh ceiling |
|------:|---------|-------------------------------|
| `0` | platform max (no artificial cap, let the chip decide) | whatever the PHY can do |
| `1` | 297 MHz | 1080p120 |
| `2` | 165 MHz | 1080p60 |
| `3` | 594 MHz | 4K60 |
| `4` | 340 MHz | 4K30 / 1080p120 |
| `5` | 300 MHz | ~1440p100 |

(Values `3`-`5` were added in VBT version 249+. Any non-zero value is an explicit cap; the tool lifts whichever one it finds.)

165 MHz is the old HDMI 1.x single-link ceiling: enough for 1080p60, nothing past it. So a port set to `2` is being told "you do 1080p60 and nothing more," in software, regardless of the hardware underneath it.

And the hardware underneath it is an Intel combo PHY (Alder Lake, on the machine I tested), which supports **HDMI 2.0, up to 600 MHz TMDS** (so a 4K60 pixel clock of ~594 MHz), natively. The chip can do nearly 4× what the port was set to. That gap is the first sign something's off: the limit clearly isn't coming from the silicon.

</details>

<details>
<summary><b>Reading the VBT</b></summary>

<br>

You can pull the live VBT straight out of debugfs:

```bash
sudo cat /sys/kernel/debug/dri/0000:00:02.0/i915_vbt > vbt.bin
```

(The DRI device path may differ; the tool globs for it.) Then decode it with `intel_vbt_decode` from igt-gpu-tools, which prints every child device in human-readable form. The thing you're looking for is the child device for the external HDMI port. On mine that's:

- **device type `0x60D2`**: `DEVICE_TYPE_HDMI`
- **handle `0x0004`**: EFP1, the first external port
- **DVO port `DVO_PORT_DPB` (7)**: the logical port it maps to (DisplayPort B internally)

and in its decode, the line that mattered:

```
HDMI max data rate: 165 MHz
```

There it was. Not "platform max," not blank: an explicit 165.

</details>

<details>
<summary><b>The byte, in full</b></summary>

<br>

In the raw binary, that field shares a single byte with the HDMI level-shifter value. The byte packs two bitfields, and because of how the kernel declares them on little-endian x86, the layout is:

```
bit   7   6   5   4   3   2   1   0
    [ rate field  ] [ level shifter      ]
       3 bits            5 bits
```

- `hdmi_max_data_rate` = bits 7-5 → `(byte >> 5) & 0x7`
- `hdmi_level_shifter_value` = bits 4-0 → `byte & 0x1F`

On my dump the byte was **`0x45`**:

```
0x45 = 0100 0101
       010      = 2  -> 165 MHz
          0 0101 = 0x05 -> level shifter
```

The patch sets it to **`0x05`**:

```
0x05 = 0000 0101
       000      = 0  -> platform max
          0 0101 = 0x05 -> level shifter, unchanged
```

One byte. The rate field goes from `010` (165) to `000` (let the chip decide). The level shifter (signal-conditioning for the port, nothing to do with the clock cap) is left exactly as it was. That's the entire modification. Nothing else in the 8704-byte table changes, the file stays the same size, and because the driver never validates the VBT checksum (it checks the `$VBT` signature and some size/offset bounds, and that's it), there's nothing to recompute. You write the byte and you're done.

</details>

<details>
<summary><b>Why I'm sure it was on purpose</b></summary>

<br>

The same VBT has a child device for the **internal laptop panel**, the eDP display. I decoded that one too. Its max-data-rate field reads **platform max**. The internal panel is allowed to run as fast as the silicon supports.

So in one table, on one machine, sitting near each other:

- internal panel → platform max (uncapped)
- external HDMI → 165 MHz (explicitly capped)

Nobody sets one output to "let the hardware decide" and then types a specific lower number into the other one by accident. The asymmetry is a fingerprint. Somebody at board bring-up made a decision about the HDMI port specifically and wrote 165 into it. Add the level-shifter value next to it (also a deliberately-set, non-default number) and the picture is clear: this port was configured, signal-conditioned, and capped, on purpose. It wasn't forgotten. It was throttled.

What the VBT *can't* tell you is *why* they capped it: whether the board genuinely can't do more, or whether they just didn't bother certifying higher. That question only gets answered by lifting the cap and looking at the screen. On this board, the traces carry 144 fine. It was cheap, not honest.

</details>

<details>
<summary><b>Finding the byte without hardcoding an offset</b></summary>

<br>

In my dump the byte sat at file offset `0x1de`. The tool **does not** hardcode that, because a firmware update or a different machine can move it, and writing `0x05` to the wrong offset of a firmware blob is exactly the kind of thing you only get to do once. Instead it locates the byte structurally, two independent ways, and cross-checks them:

1. **Structural parse.** Read the VBT header to get the BDB offset. Read the BDB header. Walk the BDB blocks until you hit block id 2 (General Definitions). That block has a **5-byte header** before the child-device array starts: `crt_ddc_gmbus_pin` (1), a DPMS bitfield (1), `boot_display[2]` (2), then `child_dev_size` (1), with `devices[]` beginning at offset 5. Read `child_dev_size`, then walk the child-device array `child_dev_size` bytes at a time, looking for the child whose handle is `0x0004` and device type is `0x60D2`.
2. **Signature search.** Independently scan the General Definitions block for the 4-byte child header (`handle` + `device_type` = `04 00 d2 60`) landing on a child-aligned offset.

Then it reconciles the two: if both methods find a child but disagree about where it is, it dies rather than guess (if only one method finds it, it proceeds with that, after a uniqueness check that refuses on multiple matches). Once it has the child, the rate byte is at **child offset +7**. And before writing anything it confirms the rate field currently reads an actual cap (165/297/594/340/300); if the port is already at platform max or the byte reads something unexpected, it refuses and tells you to go look at the decode by hand. The philosophy throughout is *refuse on any ambiguity*; a firmware patcher that guesses is a firmware patcher that bricks.

If you adapt this for another laptop, the 5-byte General Definitions header is the key structural assumption to get right; it's `offsetof(struct bdb_general_definitions, devices) == 5` in both the mainline kernel and igt-gpu-tools, and getting it wrong slices every child device one byte off without any obvious symptom.

</details>

<details>
<summary><b>The override mechanism</b></summary>

<br>

The kernel gives you a clean way to replace the VBT without touching the BIOS: the `i915.vbt_firmware` module parameter. Point it at a file under `/lib/firmware/` and the driver loads *that* VBT instead of the one from the BIOS: full replacement, not a merge. The driver tries the firmware VBT first and only falls back to the BIOS/OpRegion one if the firmware load fails.

So the install is:

1. Drop the patched VBT at `/lib/firmware/i915/vbt_patched.bin`.
2. Add `i915.vbt_firmware=i915/vbt_patched.bin` to the kernel command line.
3. On Fedora, `i915` typically loads **early, from the initramfs** (dracut's hostonly mode pulls it in for early KMS / plymouth when Intel graphics are present), so `request_firmware()` runs before the real root filesystem is mounted. That means the firmware file has to be **embedded in the initramfs**, not just sitting on disk, otherwise the driver asks for it before it's reachable and the override quietly no-ops (a dmesg warning, then it falls back to the BIOS VBT and the cap is back). The tool writes a dracut conf (`install_items+=" /lib/firmware/i915/vbt_patched.bin "`), rebuilds the initramfs, and then verifies the blob is actually in there before it'll arm the boot.

That last verification is a hard gate: if the firmware didn't make it into the initramfs, the tool refuses to arm the patched boot rather than send you into a boot that loads nothing.

</details>

<details>
<summary><b>The fail-safe boot path</b></summary>

<br>

I was not going to point a one-shot kernel arg at my only laptop without a guaranteed way back. The model is Fedora's Boot Loader Spec plus a GRUB one-shot:

- The patch goes into a **brand-new, non-default** BLS entry: a clone of my running kernel's entry with the one extra kernel arg. My actual default entry is never touched, byte for byte.
- That new entry is booted exactly **once**, by setting grubenv `next_entry` to its stem. GRUB consumes `next_entry` **at the menu, before the kernel loads**: it sets the default to that entry for this one boot, clears `next_entry`, and continues.
- So if the patched boot black-screens, I power-cycle. `next_entry` is already gone, GRUB falls back to `GRUB_DEFAULT=saved` → my stock entry. No rescue USB, no editing GRUB by hand at 2am, no chance of being locked out. The recovery is "turn it off and on again."

This depends on `GRUB_DEFAULT=saved`, which is Fedora's default; the tool checks and warns if it's something else. The stem the file is written as and the value `next_entry` is set to have to be identical (blscfg uses the filename-minus-`.conf` as the entry id), so the tool asserts that too.

Combined with the eDP immunity (the patch physically can't affect the internal panel), the worst realistic outcome of the whole operation is: external monitor black at a high refresh, internal screen completely fine, boot completes normally, run `revert`. There is no path here that blocks boot.

</details>

<details>
<summary><b>Constants verified before touching hardware</b></summary>

<br>

Everything load-bearing, checked against authoritative sources rather than trusted from memory or from my own code:

| Thing | Value | Verified against |
|-------|-------|------------------|
| `bdb_offset` location | u32 at byte 28 of the VBT header | kernel `intel_vbt_defs.h` |
| General Definitions header | **5 bytes** (`child_dev_size` at offset 4, array at 5) | kernel `intel_vbt_defs.h` + igt |
| HDMI rate byte | child offset +7 | kernel + igt struct layout |
| rate field / level shifter split | rate = bits 7-5, ls = bits 4-0 | kernel struct, little-endian x86 |
| rate encoding | 0 = platform, 1 = 297, 2 = 165, 3 = 594, 4 = 340, 5 = 300 (3-5 in VBT 249+) | kernel `intel_vbt_defs.h` enum + `intel_bios.c` switch |
| `DEVICE_TYPE_HDMI` | `0x60D2` | kernel + igt |
| `DVO_PORT_DPB` | `7` | kernel + igt |
| `dvo_port` field | child offset 16 | kernel + igt struct layout |
| checksum validation | **none** (only `$VBT` sig + size/offset bounds) | `intel_bios.c` (`intel_bios_is_valid_vbt`), zero checksum reads |
| `vbt_firmware` behaviour | full replacement, loaded at probe, needs initramfs embed on Fedora | `intel_display_params.c`, `intel_bios.c`, dracut docs |
| BLS one-shot semantics | `next_entry` consumed at menu, cleared, power-cycle → `GRUB_DEFAULT=saved` | GRUB `00_header.in`, blscfg |

If you're porting this, these are the things to re-check against your kernel's tree; they were stable as of the kernel I built against, but the VBT format does evolve across BDB versions.

</details>

<details>
<summary><b>Why the cap exists at all</b></summary>

<br>

The VBT proves the cap was deliberate. It can't prove *why*. My best read, with the evidence in hand:

**It's validation cost, not part cost.** Intel ships a platform that can do HDMI 2.0. The OEM is the one who has to certify *their specific board* (the trace routing, the level shifter, the connector) passes signal-integrity and EMI compliance at whatever clock they put on the box. Certifying 1080p60 is trivial and they're doing it anyway. Certifying 120 or 144 across temperature and manufacturing tolerance costs real engineering and lab time. On a budget chassis the calculation is "we sell zero extra units by advertising 1080p120 over HDMI, so why pay to validate it?" They set the field to the clock they were willing to put in writing and stopped. The level-shifter value being deliberately tuned, then the rate capped, is the fingerprint of "validated to exactly 1080p60 and locked there."

**And there's segmentation on top.** The same chassis, in the SKU with USB-C DisplayPort, gives you a video-capable port that does 4K. So the capability is in the parts bin; they gate it behind the more expensive configuration. Capping the cheap config's HDMI keeps it from doing something the up-sell config is partly sold on.

None of that tells you whether the *traces* can carry more. That's the part only hardware answers. On the board I tested they carry 337.5 MHz, 2.27× the certified clock, completely clean. So for that board the cap was cost-saving, full stop. Yours might genuinely top out lower, and that's a real and useful thing to find out, which is the entire reason the tested-on table exists.

</details>

<details>
<summary><b>Sources</b></summary>

<br>

Check these against current trees before adapting; the format moves across BDB versions.

- `drivers/gpu/drm/i915/display/intel_vbt_defs.h`: struct layouts, `DEVICE_TYPE_HDMI`, `DVO_PORT_DPB`, rate encoding, the General Definitions header (the 5-byte one)
- `drivers/gpu/drm/i915/display/intel_bios.c`: `intel_bios_is_valid_vbt` (no checksum check), `vbt_firmware` loading and fallback order
- `drivers/gpu/drm/i915/display/intel_display_params.c`: the `vbt_firmware` module param declaration
- igt-gpu-tools `tools/intel_vbt_decode.c`: independent decoder, an optional second opinion on the patch
- GNU GRUB `util/grub.d/00_header.in`: the `next_entry` one-shot, consumed at the menu
- GRUB blscfg: entry id = BLS filename minus `.conf`, which is what `next_entry` matches against

Credit to the i915 maintainers who built `vbt_firmware` and documented the bitfields, the igt-gpu-tools project, and the people who uncapped this class of port under Windows years back and posted about it; those posts are why I figured the 60 Hz limit was software in the first place, and worth trying to lift rather than writing the port off as a hardware ceiling.

</details>

## Which laptops this applies to

The cap is a per-board firmware choice, so there's no official list. But the silicon side is public and clear, which is enough to tell a candidate from a lost cause.

**Eligible by silicon.** Every Intel iGPU from **Ice Lake (Gen11) onward** has a combo PHY that natively does at least HDMI 2.0 (600 MHz TMDS, 4K60). So if a laptop on one of these is advertised as "HDMI 1.4" or "1080p60 over HDMI," the limit is the board's VBT/connector, not the chip:

| Intel iGPU generation | Native HDMI | Candidate? |
|---|---|---|
| Skylake / Kaby / Coffee / Comet Lake (Gen9 / 9.5) | HDMI 1.4 (4K30) | No, genuinely HDMI 1.4 silicon |
| Ice Lake (Gen11); Tiger / Rocket / Alder / Raptor Lake (Xe, Gen12) | HDMI 2.0 (4K60) | Yes |
| Meteor Lake, Lunar Lake (Xe / Xe2) | HDMI 2.1 (FRL) | Yes, and the VBT cap can sit far below the silicon |

Sources: the field itself is in kernel [`intel_vbt_defs.h`](https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/i915/display/intel_vbt_defs.h); per-generation HDMI support tracks Intel ARK's "Max Resolution (HDMI)" and the [Intel Graphics](https://en.wikipedia.org/wiki/Intel_Graphics_Technology) / [HDMI](https://en.wikipedia.org/wiki/HDMI) references.

**Confirmed by this method:** so far, just the row below. Worth being straight about: I couldn't find a single public writeup of anyone editing the i915 `hdmi_max_data_rate` field *specifically* to raise an HDMI limit. The VBT-override mechanism is well documented (people use it to fix wrong port mappings, backlight, etc.), but pointing it at this looks new. Most community "HDMI uncapping" goes through CRU on Windows or `edid_override` on Linux instead.

**It is clearly software, though.** The same Intel laptop keeps showing up capped on one OS and free on the other:
- Lenovo IdeaPad Gaming 3 (Tiger Lake, Iris Xe): 1440p144 over HDMI on Linux, stuck at 1440p60 on Windows ([MS Q&A](https://learn.microsoft.com/en-us/answers/questions/3887273/windows-limiting-hdmi-2-0-to-hdmi-1-4-on-lenovo-id)).
- The reverse too: Iris Xe capped at 1440p60 on Linux, fine at 1440p144 on Windows ([Arch BBS](https://bbs.archlinux.org/viewtopic.php?id=279354)).

Same port, same silicon, a different number depending on software. That's the whole premise.

**Where it won't help:**
- Most Intel iGPUs top out around a **~593 MHz pixel clock** no matter what the VBT says, so think 1080p144 / 1440p100-ish, not 4K144.
- Some thin-and-light laptops wire HDMI through a **retimer / LSPCon**, which is a real bandwidth limit the VBT can't move.
- A **vendor BIOS update** can introduce or re-lock a cap (e.g. a port that did 1440p144 dropping to 1080p60 after an update), sometimes with no user-recoverable path.

## Did it work on yours?

| Laptop | iGPU | BDB | Byte | Result |
|--------|------|----:|------|--------|
| Dell Inspiron 15 3520 (P112F) | Iris Xe / i7-1255U | 249 | `0x45`→`0x05` | 1080p144 @ 337.5 MHz, clean |

If you run this, add a row, and put it in **even if it failed**. "Cap was software but mine only does 120, 144 sparkles" is genuinely useful, because nobody has a list anywhere of which of these laptops were capped out of laziness and which were capped honestly. That list is half the point of putting this up.

Open a PR or an issue with a row in the table above. Include: laptop model, iGPU, BDB version (`baseline` prints it), the stock→patched byte, and the result: the highest mode that held clean, plus anything that sparkled or black-screened. Paste the relevant lines from `verify` if you have them.

## What you need

An Intel laptop on the **i915** driver, Fedora (the boot/install scripting assumes Fedora's BLS + GRUB + dracut; the method works anywhere, the scripting doesn't), `python3` / `dracut` / `grub2-editenv`, and a decent **High Speed HDMI cable rated for 340 MHz+**. A bad cable will fail the high modes on its own and make you blame the board. `igt-gpu-tools` is optional but nice; `intel_vbt_decode` gives you a second opinion on the patch.

## What this isn't

It's the i915 VBT `hdmi_max_data_rate` field, specifically. Not AMD, not magic, not an "unlock 144Hz on any laptop" button. It can't beat a real hardware limit; all it does is tell you whether the limit was real or invented. On the board I tested it was invented. Yours might be different, which is exactly why the table exists.

## Credit where it's due

The i915 maintainers built the `vbt_firmware` override and documented the bitfields; none of this works without that. `intel_vbt_decode` from igt-gpu-tools is what let me read the table in the first place. GRUB and Fedora's one-shot boot is what makes the whole thing safe to try. And there were people uncapping this same class of port under Windows years ago whose forum posts are the reason I thought it was worth trying at all. Full sources are in the deep dive above.

## Disclaimer

Not affiliated with any laptop vendor or with Intel, obviously. This pokes firmware data and bootloader config on your machine and you run it at your own risk; it might void your warranty. It's hardware-dependent: on some boards the higher modes just won't display because the traces genuinely can't carry them, and that's a real result, not a bug. Nothing here can over-volt or damage hardware as far as anyone knows (too-high clock = failed link, not fried silicon) but that's a good reason to think it's safe, not a promise. I take no responsibility for anything that happens to your machine. If you can't read the code and recover the laptop by hand, don't run it.

MIT, no warranty. See [LICENSE](LICENSE).
