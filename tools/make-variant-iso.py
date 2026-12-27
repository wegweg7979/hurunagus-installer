#!/usr/bin/env python3
"""Give a bootc-image-builder `anaconda-iso` an in-installer Hurunagus variant picker.

    tools/make-variant-iso.py --variants variants.conf \\
        --input output/bootiso/install.iso --output output/install-variants.iso

WHY A REPACK IS NEEDED
Anaconda cannot choose a bootc image from its own UI — the image comes from the
kickstart (Red Hat documents this as a limitation of image-mode installs).
BIB emits exactly one kickstart and one working boot entry, so this script
re-points every BIB boot entry at our one kickstart, `/hurunagus.ks`, in BOTH
GRUB configs — the BIOS one on the ISO9660 (`/boot/grub2/grub.cfg`) and the EFI
one inside the FAT image (`/EFI/BOOT/grub.cfg` in `images/efiboot.img`),
because firmware reads the copy inside the FAT image, not the ISO9660 one.

HOW THE PICKER WORKS
The variant used to be chosen by a GRUB menuentry per variant.  Now the choice
happens inside Anaconda, before its UI starts, via kickstart `%pre`:

  * Anaconda runs `%pre` scripts in a separate first pass, explicitly so a
    script can generate an included file "that has commands for later"
    (pyanaconda `preScriptPass`); that first pass tolerates the include target
    not existing yet.
  * Our `%pre` script asks which variant to install on the console (number,
    variant name, Enter for the default, or a timeout to the default;
    `hurunagus.variant=<name>` on the kernel command line presets/skips the
    prompt, rescue mode never prompts), then writes that variant's payload
    lines to /tmp/hurunagus-variant.ks, which the kickstart `%include`s.
  * The script always writes that file and exits 0 (an EXIT trap writes the
    default if anything above it failed), so it can never brick the install.

At %pre time there is no display yet (Anaconda sets the display up after
parsing the kickstart), and `%pre` stdout goes to a log file while stdin is
the tmux pane Anaconda runs in — so the picker talks to the tty directly.

The `offline` variant is installed from the payload BIB embedded (no network at
all) and switches its update origin to the registry; if that switch cannot reach
the registry, a oneshot unit retries it at first boot instead of leaving the box
tracking the payload reference forever.  The `pull` variants install straight
from the registry with Anaconda's `bootc` kickstart command.

Requires: xorriso, mtools (mcopy), optionally isomd5sum (implantisomd5).
Needs no root — the FAT image is edited with mcopy rather than by mounting it.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BIOS_CFG = "/boot/grub2/grub.cfg"
EFI_CFG = "/EFI/BOOT/grub.cfg"
EFI_IMG = "/images/efiboot.img"
BASE_KS = "/osbuild-base.ks"
ESP_GUID = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"

# The line BIB writes into its own base kickstart to install the embedded
# payload.  We reproduce it verbatim in the offline kickstart and refuse to run
# if the input ISO does not carry it — otherwise a change in BIB's payload
# layout would silently produce an ISO that installs nothing.
PAYLOAD_REF = "ostreecontainer --url=/run/install/repo/container --transport=oci"

# The one kickstart this repo owns, at the ISO root.  Every boot entry points
# at it; its %pre script writes the chosen variant's payload lines to
# INCLUDE_PATH (absolute, in the installer environment) for its %include.
PICKER_KS = "hurunagus.ks"
INCLUDE_PATH = "/tmp/hurunagus-variant.ks"
INSTALL_LABEL = "Install Hurunagus"

UNIT_NAME = "hurunagus-origin-fix.service"
UNIT_PATH = "/etc/systemd/system/" + UNIT_NAME
MARKER = "/var/lib/hurunagus-origin-fix-attempted"

REF_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*(?::\d+)?/[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9._-]+)?$")


def die(msg: str) -> "None":
    print(f"make-variant-iso: error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def note(msg: str) -> None:
    print(f"make-variant-iso: {msg}", flush=True)


def run(cmd: list[str], check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    note("$ " + " ".join(str(c) for c in cmd))
    proc = subprocess.run(cmd, text=True, capture_output=True, env=env)
    if check and proc.returncode != 0:
        sys.stdout.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
        die(f"command failed ({proc.returncode}): {' '.join(str(c) for c in cmd)}")
    return proc


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def text_of(proc: subprocess.CompletedProcess) -> str:
    """xorriso reports most of what we parse on stderr, so read both streams."""
    return (proc.stdout or "") + (proc.stderr or "")


# ----------------------------------------------------------------- variants


class Variant:
    def __init__(self, address: str, label: str, desktop: str, mode: str, lineno: int):
        self.address = address
        self.label = label
        self.desktop = desktop
        self.mode = mode
        self.lineno = lineno
        self.name = address.split("/")[-1].split(":")[0]

    @property
    def ks_name(self) -> str:
        return f"{self.name}.ks"


def read_variants(path: Path) -> list[Variant]:
    variants: list[Variant] = []
    for lineno, raw in enumerate(path.read_text().splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        fields = raw.split("\t")
        if len(fields) != 4:
            die(f"{path}:{lineno}: expected 4 tab-separated fields (address<TAB>label<TAB>desktop<TAB>mode), got {len(fields)}")
        address, label, desktop, mode = (f.strip() for f in fields)
        if not REF_RE.match(address):
            die(f"{path}:{lineno}: '{address}' is not an image address (registry/owner/name[:tag])")
        if mode not in ("offline", "pull"):
            die(f"{path}:{lineno}: mode must be 'offline' or 'pull', got '{mode}'")
        if "nvidia" in address:
            die(f"{path}:{lineno}: '{address}' — this project does not ship vendor-flavoured images")
        variants.append(Variant(address, label, desktop, mode, lineno))
    if not variants:
        die(f"{path}: no variants")
    offline = [v for v in variants if v.mode == "offline"]
    if len(offline) != 1:
        die(f"{path}: exactly one variant must be mode=offline (the image the ISO is built from), found {len(offline)}")
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        die(f"{path}: two variants map to the same picker name: {names}")
    if "osbuild" in " ".join(names):
        die(f"{path}: a variant name would collide with BIB's own kickstart files")
    return variants


# ---------------------------------------------------------------- kickstarts


def retry_unit(address: str) -> str:
    return f"""[Unit]
Description=Point this Hurunagus system at its registry image
Documentation=https://github.com/wegweg7979/hurunagus-installer
After=network-online.target
Wants=network-online.target
ConditionPathExists=!{MARKER}

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/sh -c 'bootc switch --mutate-in-place --transport registry {address} && touch {MARKER}'
ExecStartPost=/usr/bin/systemctl disable {UNIT_NAME}

[Install]
WantedBy=multi-user.target
"""


def ks_offline(v: Variant) -> str:
    return f"""# Hurunagus installer — {v.label} ({v.address})
# Installs the payload embedded in this ISO, so it needs no network.  The
# update origin is switched to the registry; when that cannot be reached (a
# genuinely offline install) a oneshot unit retries it at first boot, so the
# system ends up tracking the registry image instead of the ISO payload.
{PAYLOAD_REF}
%post
if ! bootc switch --mutate-in-place --transport registry {v.address}; then
  cat >{UNIT_PATH} <<'HURUNAGUS_UNIT'
{retry_unit(v.address)}HURUNAGUS_UNIT
  systemctl enable {UNIT_NAME}
fi
touch {MARKER}
%end
"""


def ks_pull_line(v: Variant) -> str:
    # Arch is composefs-native and ships systemd-boot with no bootupd payload,
    # so Anaconda's grub/bootupd default fails there; it needs
    # --bootloader=systemd.  Fedora variants keep the working grub/bootupd
    # default and get no flag.
    bootloader = " --bootloader=systemd" if v.name == "arch-bootc-omarchy" else ""
    return f"bootc --source-imgref=registry:{v.address} --target-imgref={v.address}{bootloader}"


def ks_pull(v: Variant) -> str:
    return f"""# Hurunagus installer — {v.label} ({v.address})
# Installed straight from the registry with Anaconda's `bootc` kickstart
# command (Fedora 43+/RHEL 10): no payload is copied, and the system tracks this
# image from its first boot.  Network is REQUIRED — a failure fails the install
# rather than leaving the wrong distribution on the disk.
{ks_pull_line(v)}
"""


def kickstart(v: Variant, strip_payload: bool) -> str:
    """The payload lines for one variant, written to INCLUDE_PATH at install time.

    With --strip-payload (the network ISO) even the variant marked `offline` is
    installed from the registry: its job there is to be the picker default, not to
    supply the payload, because the payload is gone.
    """
    if strip_payload or v.mode != "offline":
        return ks_pull(v)
    return ks_offline(v)


# The %pre picker script.  Placeholders (__NAMES__ etc.) are replaced from
# variants.conf by picker_kickstart().  Deliberate properties, all load-bearing:
#
#   * It must never exit without INCLUDE_FILE written: an EXIT trap writes the
#     default variant's lines if anything above failed, and every exit path
#     is `exit 0`.  A missing include would be fatal in Anaconda's main parse.
#   * %pre stdout is Anaconda's script log, not the screen, so the prompt
#     goes to fd 3 and the answer is read from fd 4 — two opens of the tty.
#     (Append mode for fd 3: a tty ignores it, and it keeps a regular file
#     used as $HURUNAGUS_CONSOLE in tests from being truncated.)
#   * No line may start with a pykickstart section token (`%post`, `%end`,
#     `%include`, ...): inside a section pykickstart treats those as a new
#     section and dies with "section does not end with %end" — indentation
#     does not help, it lstrips first.  The offline variant's %post/%end
#     lines are therefore re-emitted with echo between heredocs instead of
#     appearing literally (see _embed_case), and picker_kickstart() asserts
#     the generated file contains none of them bare.
#   * Rescues, a preset `hurunagus.variant=` used by automation, EOF and the
#     read timeout all land on the default without prompting.
PICKER_SCRIPT = r'''#!/bin/bash
# Hurunagus variant picker — generated by tools/make-variant-iso.py from
# variants.conf.  Runs as a kickstart pre-install script: writes the chosen
# variant's payload lines to the include file the main kickstart reads next.

set -u

CMDLINE_FILE="${HURUNAGUS_CMDLINE_FILE:-/proc/cmdline}"
INCLUDE_FILE="${HURUNAGUS_VARIANT_KICKSTART:-/tmp/hurunagus-variant.ks}"
CONSOLE="${HURUNAGUS_CONSOLE:-/dev/tty}"
PICK_TIMEOUT="${HURUNAGUS_PICK_TIMEOUT:-30}"

DEFAULT_VARIANT=__DEFAULT_NAME__
DEFAULT_INDEX=__DEFAULT_INDEX__
VARIANT_NAMES=(__NAMES__)
VARIANT_LABELS=(__LABELS__)
VARIANT_DESKTOPS=(__DESKTOPS__)
VARIANT_ADDRESSES=(__ADDRESSES__)
VARIANT_NOTES=(__NOTES__)

write_include() {
    case "$1" in
__WRITE_CASES__
        *)
            return 1
            ;;
    esac
}

ensure_include() {
    if [ ! -s "$INCLUDE_FILE" ]; then
        write_include "$DEFAULT_VARIANT" 2>/dev/null || true
    fi
}
trap ensure_include EXIT

is_variant() {
    local n
    for n in "${VARIANT_NAMES[@]}"; do
        [ "$n" = "$1" ] && return 0
    done
    return 1
}

label_for() {
    local i
    for i in "${!VARIANT_NAMES[@]}"; do
        if [ "${VARIANT_NAMES[$i]}" = "$1" ]; then
            printf '%s' "${VARIANT_LABELS[$i]}"
            return 0
        fi
    done
    return 1
}

# ---- kernel command line: preset, timeout override, rescue mode
cmdline=""
if [ -r "$CMDLINE_FILE" ]; then
    cmdline=$(cat "$CMDLINE_FILE" 2>/dev/null || true)
fi

preset=""
rescue=0
for tok in $cmdline; do
    case "$tok" in
        hurunagus.variant=*)
            preset="${tok#hurunagus.variant=}"
            ;;
        hurunagus.pick_timeout=*)
            case "${tok#hurunagus.pick_timeout=}" in
                ''|*[!0-9]*)
                    ;;
                *)
                    if [ -z "${HURUNAGUS_PICK_TIMEOUT:-}" ]; then
                        PICK_TIMEOUT="${tok#hurunagus.pick_timeout=}"
                    fi
                    ;;
            esac
            ;;
        inst.rescue|inst.rescue=*)
            rescue=1
            ;;
    esac
done
case "$PICK_TIMEOUT" in
    ''|*[!0-9]*) PICK_TIMEOUT=30 ;;
esac

if [ "$rescue" -eq 1 ]; then
    echo "Hurunagus installer: rescue mode - using default variant $DEFAULT_VARIANT, no prompt."
    write_include "$DEFAULT_VARIANT" || true
    exit 0
fi

if [ -n "$preset" ]; then
    if is_variant "$preset" && write_include "$preset"; then
        echo "Hurunagus installer: variant '$preset' preset by hurunagus.variant= on the kernel command line."
        exit 0
    fi
    echo "Hurunagus installer: WARNING hurunagus.variant='$preset' is not a known variant; prompting instead."
fi

# ---- console (fd 3 = prompt out, fd 4 = answer in; stdout stays the log)
if [ ! -r "$CONSOLE" ] || [ ! -w "$CONSOLE" ]; then
    echo "Hurunagus installer: no usable console ($CONSOLE) - using default variant $DEFAULT_VARIANT."
    write_include "$DEFAULT_VARIANT" || true
    exit 0
fi
if ! ( exec 3>>"$CONSOLE" 4<"$CONSOLE" ) 2>/dev/null; then
    echo "Hurunagus installer: cannot open console ($CONSOLE) - using default variant $DEFAULT_VARIANT."
    write_include "$DEFAULT_VARIANT" || true
    exit 0
fi
exec 3>>"$CONSOLE" 4<"$CONSOLE"

command -v plymouth >/dev/null 2>&1 && plymouth quit >/dev/null 2>&1 || true

chosen=""
while :; do
    {
        echo ""
        echo "Hurunagus installer — choose which Hurunagus to install:"
        echo ""
        i=0
        while [ "$i" -lt "${#VARIANT_NAMES[@]}" ]; do
            mark=" "
            [ "$i" -eq "$DEFAULT_INDEX" ] && mark="*"
            printf ' %s %d) %s\n' "$mark" "$((i + 1))" "${VARIANT_LABELS[$i]}"
            printf '      %s\n' "${VARIANT_DESKTOPS[$i]}"
            printf '      %s  (%s)\n' "${VARIANT_ADDRESSES[$i]}" "${VARIANT_NOTES[$i]}"
            i=$((i + 1))
        done
        echo ""
        printf 'Enter a number, a variant name, or just Enter for the default (%s)' "${VARIANT_LABELS[$DEFAULT_INDEX]}"
        if [ "$PICK_TIMEOUT" -gt 0 ]; then
            printf ' — installing the default in %ss if there is no answer:\n' "$PICK_TIMEOUT"
        else
            printf ':\n'
        fi
    } >&3

    choice=""
    rc=0
    if [ "$PICK_TIMEOUT" -gt 0 ]; then
        IFS= read -r -t "$PICK_TIMEOUT" -u 4 choice || rc=$?
    else
        IFS= read -r -u 4 choice || rc=$?
    fi

    if [ "$rc" -gt 128 ]; then
        echo "Hurunagus installer: no answer in ${PICK_TIMEOUT}s - using default variant $DEFAULT_VARIANT."
        chosen="$DEFAULT_VARIANT"
        break
    fi
    if [ "$rc" -ne 0 ] && [ -z "$choice" ]; then
        echo "Hurunagus installer: console input ended - using default variant $DEFAULT_VARIANT."
        chosen="$DEFAULT_VARIANT"
        break
    fi

    choice=$(printf '%s' "$choice" | tr -d '\r\t ')
    if [ -z "$choice" ]; then
        chosen="$DEFAULT_VARIANT"
        break
    fi
    case "$choice" in
        *[!0-9]*)
            if is_variant "$choice"; then
                chosen="$choice"
                break
            fi
            ;;
        *)
            idx=$((10#$choice))
            if [ "$idx" -ge 1 ] && [ "$idx" -le "${#VARIANT_NAMES[@]}" ]; then
                chosen="${VARIANT_NAMES[$((idx - 1))]}"
                break
            fi
            ;;
    esac
    echo "Invalid choice '$choice' — enter a number from the list, a variant name, or just Enter." >&3
done

if ! write_include "$chosen"; then
    echo "Hurunagus installer: WARNING could not write choice '$chosen'; using default."
    chosen="$DEFAULT_VARIANT"
    write_include "$chosen" || true
fi
{
    echo ""
    echo "Selected: $(label_for "$chosen") ($chosen)"
    echo ""
} >&3
echo "Hurunagus installer: selected variant $chosen"
exit 0
'''


# Section tokens pykickstart would act on inside the %pre script body (see
# the PICKER_SCRIPT notes): a line starting with one of these ends/errors the
# %pre section however deeply it is nested in a bash heredoc.
_SECTION_TOKENS = {
    "%pre", "%post", "%pre-install", "%packages", "%addon", "%onerror",
    "%traceback", "%certificate", "%end", "%include", "%ksappend",
}


def _section_token(line: str) -> str:
    stripped = line.lstrip()
    if not stripped.startswith("%"):
        return ""
    parts = stripped.split()
    return parts[0] if parts else "%"


def _embed_case(v: Variant, strip_payload: bool) -> str:
    """One `write_include` case arm embedding a variant's payload lines.

    The offline lines contain a `%post` section (closed by a trailing
    `%end`); neither line may appear literally inside the %pre script, so
    the payload lines are split at `%post` and the section lines are
    re-emitted with echo between heredocs.  The include file written at
    install time is byte-identical either way.
    """
    lines = kickstart(v, strip_payload).splitlines()
    append_end = False
    if lines and lines[-1] == "%end":
        lines = lines[:-1]
        append_end = True

    if "%post" in lines:
        at = lines.index("%post")
        head, post = lines[:at], lines[at + 1:]
    else:
        head, post = lines, None

    for line in head + (post or []):
        if _section_token(line) in _SECTION_TOKENS:
            die(f"internal: {v.name} include body has a bare {_section_token(line)} line "
                f"that cannot be embedded in the %pre script: {line!r}")

    def heredoc(segment: list[str], append: bool) -> str:
        op = ">>" if append else ">"
        body = "".join(line + "\n" for line in segment)
        return (f"            cat {op}\"$INCLUDE_FILE\" <<'HURUNAGUS_VARIANT_KS'\n"
                f"{body}"
                "HURUNAGUS_VARIANT_KS\n")

    case = f"        {shlex.quote(v.name)})\n"
    case += heredoc(head, append=False)
    if post is not None:
        case += "            echo '%post' >>\"$INCLUDE_FILE\"\n"
        case += heredoc(post, append=True)
    if append_end:
        case += "            echo '%end' >>\"$INCLUDE_FILE\"\n"
    case += "            ;;\n"
    return case


def picker_kickstart(variants: list[Variant], offline: Variant, strip_payload: bool) -> str:
    """The single /hurunagus.ks: %include the picker's output, then the %pre picker."""

    def arr(values: list[str]) -> str:
        return " ".join(shlex.quote(x) for x in values)

    notes = [
        "from the network — network required"
        if (strip_payload or v.mode != "offline")
        else "embedded in this ISO — no network needed"
        for v in variants
    ]
    script = (
        PICKER_SCRIPT.replace("__DEFAULT_NAME__", shlex.quote(offline.name))
        .replace("__DEFAULT_INDEX__", str(variants.index(offline)))
        .replace("__NAMES__", arr([v.name for v in variants]))
        .replace("__LABELS__", arr([v.label for v in variants]))
        .replace("__DESKTOPS__", arr([v.desktop for v in variants]))
        .replace("__ADDRESSES__", arr([v.address for v in variants]))
        .replace("__NOTES__", arr(notes))
        .replace(
            "__WRITE_CASES__",
            "\n".join(_embed_case(v, strip_payload) for v in variants).rstrip("\n"),
        )
    )
    ks = (
        "# Hurunagus installer — generated by tools/make-variant-iso.py from variants.conf.\n"
        "# The %pre picker asks which variant to install and writes its payload lines\n"
        f"# to {INCLUDE_PATH}; the %include below then installs exactly that variant.\n"
        f"%include {INCLUDE_PATH}\n"
        "\n"
        "%pre --interpreter=/bin/bash\n"
        f"{script}"
        "%end\n"
    )
    # The invariant _embed_case exists to keep: the only bare %end in the whole
    # file is the %pre terminator, and there is no bare %post at all — every
    # other such line belongs to the %post the picker writes into
    # INCLUDE_PATH at install time.
    stripped = [line.strip() for line in ks.splitlines()]
    if stripped.count("%end") != 1 or stripped.count("%post") != 0:
        die("internal: generated picker kickstart has a bare %end/%post line besides the %pre terminator")
    return ks


# ----------------------------------------------------------------------- iso


def iso_volid(iso: Path) -> str:
    out = text_of(run(["xorriso", "-indev", str(iso), "-pvd_info"], check=False))
    m = re.search(r"Volume id\s*:\s*'([^']+)'", out)
    if not m:
        m = re.search(r"Volume Id\s*:\s*(\S+)", text_of(run(["xorriso", "-indev", str(iso), "-pvd_info"], check=False)))
    if not m:
        die(f"cannot read the volume id of {iso}")
    return m.group(1)


def extract(iso: Path, pairs: list[tuple[str, Path]]) -> None:
    cmd = ["xorriso", "-osirrox", "on", "-indev", str(iso)]
    for iso_path, dest in pairs:
        cmd += ["-extract", iso_path, str(dest)]
    run(cmd)


def patch_grub(cfg: str, volid: str) -> tuple[str, int]:
    """Re-point every BIB entry at the picker kickstart; add no variant entries.

    GRUB defaults to the first entry after its timeout, and that entry must
    not silently pick a variant any more: it boots Anaconda with
    /hurunagus.ks, whose %pre picker makes the choice inside the installer
    (defaulting to the offline variant).  The first entry is re-labelled to
    say so; the test-media and troubleshooting entries keep BIB's labels but
    run the same picker kickstart (rescue mode makes the picker skip its
    prompt — see PICKER_SCRIPT).
    """
    retargeted = cfg.count(f"inst.ks=hd:LABEL={volid}:/osbuild.ks")
    if retargeted == 0:
        die(f"{BIOS_CFG}/{EFI_CFG}: no 'inst.ks=hd:LABEL={volid}:/osbuild.ks' to re-point — unexpected BIB layout")
    cfg = cfg.replace(f"inst.ks=hd:LABEL={volid}:/osbuild.ks", f"inst.ks=hd:LABEL={volid}:/{PICKER_KS}")

    lines = cfg.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.startswith("menuentry ")), None)
    if start is None:
        die("no menuentry in the GRUB config — unexpected layout")
    lines[start] = re.sub(r"^menuentry '[^']*'", f"menuentry '{INSTALL_LABEL}'", lines[start])
    return "".join(lines), retargeted


def edit_fat_image(img: Path, cfg_text: str, workdir: Path) -> None:
    """Replace ::/EFI/BOOT/grub.cfg inside the EFI FAT image (no root needed)."""
    if not have("mcopy"):
        die("mcopy (mtools) is required to edit the EFI boot image")
    new_cfg = workdir / "grub-efi-new.cfg"
    new_cfg.write_text(cfg_text)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    run(["mcopy", "-o", "-i", str(img), str(new_cfg), "::/EFI/BOOT/grub.cfg"], env=env)
    listing = run(["mdir", "-i", str(img), "::/EFI/BOOT/grub.cfg"], env=env, check=False)
    if listing.returncode != 0:
        die("mcopy wrote the EFI grub.cfg but mdir cannot read it back")


def repack(iso_in: Path, iso_out: Path, volid: str, ks_files: dict[str, Path],
           bios_cfg: Path, efi_cfg: Path, efi_img: Path, strip_payload: bool = False) -> None:
    cmd = ["xorriso", "-indev", str(iso_in), "-outdev", str(iso_out),
           "-boot_image", "any", "replay", "-overwrite", "on"]
    if strip_payload:
        # The network ISO carries no payload: delete the container image BIB
        # exported (5.8 GiB here) and BIB's own kickstarts, which would otherwise
        # install that image bare from the ISO.  Every menu entry already points
        # at a kickstart we wrote, so nothing references them.
        cmd += ["-rm_r", "/container", "--", "-rm", "/osbuild.ks", "/osbuild-base.ks", "--"]
    for iso_path, src in ((BIOS_CFG, bios_cfg), (EFI_CFG, efi_cfg), (EFI_IMG, efi_img)):
        cmd += ["-update", str(src), iso_path]
    for name, src in ks_files.items():
        cmd += ["-map", str(src), "/" + name]
    # The EFI boot image also lives in appended partition 2; replacing it there is
    # what makes the new config take effect for firmware (same as mkksiso does).
    cmd += ["-append_partition", "2", ESP_GUID, str(efi_img)]
    run(cmd)


def verify(iso_out: Path, volid: str, variants: list[Variant], workdir: Path, md5: bool,
           strip_payload: bool = False) -> None:
    out = text_of(run(["xorriso", "-indev", str(iso_out), "-report_el_torito", "plain"]))
    if f"Volume id    : '{volid}'" not in out:
        die(f"output ISO volume id changed (expected '{volid}')")
    if out.count("El Torito boot img :") < 2:
        die("output ISO lost a boot image (BIOS or EFI)")

    listing = text_of(run(["xorriso", "-indev", str(iso_out), "-ls", "/"]))
    if f"'{PICKER_KS}'" not in listing:
        die(f"{PICKER_KS} is not on the output ISO")
    for v in variants:
        if f"'{v.ks_name}'" in listing:
            die(f"{v.ks_name} is on the output ISO — variants are picked inside the installer now, "
                f"only {PICKER_KS} belongs there")

    check = workdir / "verify"
    check.mkdir(parents=True, exist_ok=True)

    # The picker kickstart must carry every variant's payload lines, in the
    # form this ISO flavour needs: payload-embedded offline on the full ISO,
    # registry for everything on the network ISO.
    extract(iso_out, [(f"/{PICKER_KS}", check / "hurunagus.ks.fromiso")])
    ks_body = (check / "hurunagus.ks.fromiso").read_text()
    if f"%include {INCLUDE_PATH}" not in ks_body:
        die(f"{PICKER_KS} does not %include {INCLUDE_PATH}")
    if [line.strip() for line in ks_body.splitlines()].count("%end") != 1:
        die(f"{PICKER_KS} does not have exactly one bare %end line — the %pre section would end early")
    if "%post" in [line.strip() for line in ks_body.splitlines()]:
        die(f"{PICKER_KS} has a bare %post line inside its %pre script — pykickstart would reject the section")
    for v in variants:
        if v.address not in ks_body:
            die(f"{PICKER_KS} does not mention {v.address}")
    offline = next(v for v in variants if v.mode == "offline")
    if strip_payload:
        if PAYLOAD_REF in ks_body:
            die(f"{PICKER_KS} on the network ISO still installs the embedded payload")
        for v in variants:
            if ks_pull_line(v) not in ks_body.splitlines():
                die(f"{PICKER_KS} on the network ISO does not install {v.address} from the registry")
    else:
        if PAYLOAD_REF not in ks_body:
            die(f"{PICKER_KS} does not install the embedded payload for the offline variant")
        if f"bootc --source-imgref=registry:{offline.address}" in ks_body:
            die(f"{PICKER_KS} installs the offline variant from the registry instead of the embedded payload")
        for v in variants:
            if v.mode != "offline" and ks_pull_line(v) not in ks_body.splitlines():
                die(f"{PICKER_KS} does not install {v.address} from the registry")
    if strip_payload:
        # A network ISO must not carry the payload, and no kickstart on it may
        # install from the payload: every variant has to name the registry.
        if "'container'" in listing:
            die("the container payload is still on the network ISO — it should have been deleted")
        if "'osbuild.ks'" in listing or "'osbuild-base.ks'" in listing:
            die("BIB's own kickstarts are still on the network ISO (they install the payload)")
        note(f"network ISO: no payload on the ISO, picker installs any of the {len(variants)} variants from the registry")

    extract(iso_out, [(BIOS_CFG, check / "bios.cfg"), (EFI_CFG, check / "efi.cfg"), (EFI_IMG, check / "efiboot.img")])
    for name, cfg in (("BIOS", check / "bios.cfg"), ("EFI (ISO9660)", check / "efi.cfg")):
        text = cfg.read_text()
        if f"/{PICKER_KS}" not in text:
            die(f"{name} grub.cfg does not point at {PICKER_KS}")
        if "/osbuild.ks" in text:
            die(f"{name} grub.cfg still points at BIB's own kickstart")
        for v in variants:
            if f"/{v.ks_name}" in text:
                die(f"{name} grub.cfg still has a per-variant entry for {v.name} — the picker replaced those")
        note(f"{name} grub.cfg: {text.count('menuentry ')} entries, all pointing at the picker kickstart")

    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    inside = run(["mcopy", "-i", str(check / "efiboot.img"), "::/EFI/BOOT/grub.cfg", str(check / "efi-fat.cfg")], env=env, check=False)
    if inside.returncode != 0:
        die("cannot read the EFI grub.cfg back out of the FAT image")
    fat = (check / "efi-fat.cfg").read_text()
    if f"/{PICKER_KS}" not in fat or "/osbuild.ks" in fat:
        die("the EFI FAT image still carries the OLD grub.cfg — firmware would ignore the picker entry")
    note("EFI FAT image grub.cfg: updated (this is the copy firmware actually reads)")

    if md5 and have("checkisomd5"):
        proc = run(["checkisomd5", str(iso_out)], check=False)
        if proc.returncode != 0:
            die("checkisomd5 rejects the output ISO")


# ----------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variants", type=Path, default=Path("variants.conf"))
    ap.add_argument("--input", type=Path, required=True, help="the anaconda-iso bootc-image-builder produced")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--workdir", type=Path, default=None, help="keep intermediates here instead of a temp dir")
    ap.add_argument("--no-md5", action="store_true", help="skip implantisomd5 (needed for 'Test this media')")
    ap.add_argument("--strip-payload", action="store_true",
                    help="build the NETWORK installer: delete the embedded payload and BIB's own "
                         "kickstarts so every variant installs from the registry (~1.1 GiB instead of ~7)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be written and stop")
    args = ap.parse_args()

    if not have("xorriso"):
        die("xorriso is required")
    if not args.input.is_file():
        die(f"no such input ISO: {args.input}")

    variants = read_variants(args.variants)
    offline = next(v for v in variants if v.mode == "offline")

    volid = iso_volid(args.input)
    note(f"input  {args.input} (volume id '{volid}')")
    if args.strip_payload:
        note(f"NETWORK installer: payload deleted, the picker installs any variant from the registry")
        note(f"picker default: {offline.address} (the variant marked offline)")
    else:
        note(f"picker installs {offline.address} from the embedded payload by default")
    for v in variants:
        if v.mode != "offline":
            note(f"picker offers {v.address} from the registry")

    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="hurunagus-iso-"))
    workdir.mkdir(parents=True, exist_ok=True)
    extract(args.input, [(BIOS_CFG, workdir / "bios.cfg"), (EFI_CFG, workdir / "efi.cfg"),
                         (EFI_IMG, workdir / "efiboot.img"), (BASE_KS, workdir / "osbuild-base.ks")])

    base_ks = (workdir / "osbuild-base.ks").read_text()
    if PAYLOAD_REF not in base_ks:
        die(f"{BASE_KS} does not carry '{PAYLOAD_REF}' — this ISO was not built by the expected BIB version")
    m = re.search(r"bootc switch --mutate-in-place --transport registry (\S+)", base_ks)
    if not m:
        die(f"cannot tell which image {BASE_KS} switches to")
    built_from = m.group(1)
    if built_from != offline.address:
        die(f"this ISO was built from {built_from}, but variants.conf marks {offline.address} as the offline variant — "
            f"build the ISO from the offline variant, or fix variants.conf")

    picker_text = picker_kickstart(variants, offline, args.strip_payload)
    ks_files: dict[str, Path] = {}
    if args.dry_run:
        print(f"\n--- {PICKER_KS} ---\n{picker_text}")
    else:
        path = workdir / PICKER_KS
        path.write_text(picker_text)
        ks_files[PICKER_KS] = path

    for cfg_path, label in ((workdir / "bios.cfg", BIOS_CFG), (workdir / "efi.cfg", EFI_CFG)):
        patched, retargeted = patch_grub(cfg_path.read_text(), volid)
        note(f"{label}: {retargeted} entr{'y' if retargeted == 1 else 'ies'} re-pointed at {PICKER_KS}")
        if not args.dry_run:
            cfg_path.write_text(patched)

    if args.dry_run:
        note("dry run: nothing written")
        return 0

    edit_fat_image(workdir / "efiboot.img", (workdir / "efi.cfg").read_text(), workdir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    repack(args.input, args.output, volid, ks_files, workdir / "bios.cfg", workdir / "efi.cfg",
           workdir / "efiboot.img", strip_payload=args.strip_payload)

    md5 = not args.no_md5
    if md5 and not have("implantisomd5"):
        note("implantisomd5 is missing — the 'Test this media' entry will fail its check; pass --no-md5 to silence this")
        md5 = False
    if md5:
        run(["implantisomd5", str(args.output)])

    verify(args.output, volid, variants, workdir, md5, strip_payload=args.strip_payload)
    note(f"wrote {args.output} ({args.output.stat().st_size / 2**30:.2f} GiB)")
    note("boot-test it in a VM: BIOS and EFI, and check the installed system with `bootc status`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
