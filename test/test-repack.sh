#!/usr/bin/env bash
# Repack tests for tools/make-variant-iso.py.
#
#   test/test-repack.sh
#
# Runs the tool against a fixture ISO (test/make-fixture-iso.sh) and then AGAINST
# A REAL ISO if one is given in $REAL_ISO — the fixture proves the assertions
# fire on a layout we built, the real ISO proves the layout we built matches what
# bootc-image-builder actually emits.

set -euo pipefail
cd "$(dirname "$0")/.."

work=$(mktemp -d -t hurunagus-test.XXXXXXXX)
pass=0; fail=0
ok()   { echo "  ok   - $*"; pass=$((pass+1)); }
bad()  { echo "  FAIL - $*"; fail=$((fail+1)); }
check(){ if eval "$2"; then ok "$1"; else bad "$1"; fi; }

echo "== fixture =="
test/make-fixture-iso.sh "$work/fixture.iso" Fedora-S-dvd-x86_64-45

# variants.conf as shipped points at hurunagus-hyprland as the offline variant,
# which is exactly what the fixture embeds.
echo "== repack (fixture, offline = hurunagus-hyprland) =="
python3 tools/make-variant-iso.py --variants variants.conf \
    --input "$work/fixture.iso" --output "$work/out.iso" --workdir "$work/wd" --no-md5

xorriso -indev "$work/out.iso" -ls / >"$work/ls.txt" 2>&1 || true
check "picker kickstart on the ISO"         "grep -q \"'hurunagus.ks'\" '$work/ls.txt'"
check "no per-variant kickstarts on the ISO" \
    "! grep -qE \"'hurunagus-(hyprland|silverblue|ublue|arch-bootc-omarchy).ks'\" '$work/ls.txt'"
check "still two El Torito boot images"     "xorriso -indev '$work/out.iso' -report_el_torito plain 2>&1 | grep -c 'El Torito boot img :' | grep -qx 2"
check "volume id unchanged"                 "xorriso -indev '$work/out.iso' -report_el_torito plain 2>&1 | grep -q \"Volume id    : 'Fedora-S-dvd-x86_64-45'\""

check "BIOS menu points at the picker ks"   "grep -q '/hurunagus.ks' '$work/wd/bios.cfg'"
check "BIOS menu no longer uses BIB's ks"   "! grep -q '/osbuild.ks' '$work/wd/bios.cfg'"
check "no per-variant entries in BIOS menu" \
    "! grep -qE 'hurunagus-(hyprland|silverblue|ublue|arch-bootc-omarchy).ks' '$work/wd/bios.cfg'"
check "every entry re-pointed at the picker" "grep -c '/hurunagus.ks' '$work/wd/bios.cfg' | grep -qx 4"
# GRUB boots the first entry after its timeout; that entry must boot the
# picker (which defaults to the offline variant), not a baked-in choice.
check "first entry is the picker entry" \
    "awk '/^menuentry /{n++} n==1 && /inst.ks/{print; exit}' '$work/wd/bios.cfg' | grep -q '/hurunagus.ks'"
check "the first entry is labelled Install Hurunagus" \
    "grep -qm1 \"menuentry 'Install Hurunagus'\" '$work/wd/bios.cfg'"
check "no doubled Install label"            "! grep -q 'Install Install' '$work/wd/bios.cfg' '$work/wd/efi.cfg'"

# the copy inside the FAT image is what firmware reads
MTOOLS_SKIP_CHECK=1 mcopy -i "$work/wd/efiboot.img" ::/EFI/BOOT/grub.cfg "$work/wd/fat.cfg"
check "EFI FAT image carries the picker menu" \
    "grep -q '/hurunagus.ks' '$work/wd/fat.cfg' && ! grep -q '/osbuild.ks' '$work/wd/fat.cfg'"

echo "== kickstart contents =="
check "picker kickstart includes the generated file" \
    "grep -q '%include /tmp/hurunagus-variant.ks' '$work/wd/hurunagus.ks'"
check "exactly one bare %end (the %pre terminator)" \
    "grep -cx '%end' '$work/wd/hurunagus.ks' | grep -qx 1"
check "no bare %post line inside the %pre script (pykickstart trap)" \
    "! grep -qx '%post' '$work/wd/hurunagus.ks'"
check "exactly one %pre opener"             "grep -c '^%pre' '$work/wd/hurunagus.ks' | grep -qx 1"
check "offline payload embedded for the flagship" \
    "grep -q 'ostreecontainer --url=/run/install/repo/container --transport=oci' '$work/wd/hurunagus.ks'"
check "offline origin-fix retry embedded"   "grep -q 'hurunagus-origin-fix.service' '$work/wd/hurunagus.ks'"
check "pull payload embedded (silverblue)"  "grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-silverblue:latest --target-imgref=ghcr.io/wegweg7979/hurunagus-silverblue:latest' '$work/wd/hurunagus.ks'"
check "pull payload embedded (ublue)"       "grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-ublue:latest --target-imgref=ghcr.io/wegweg7979/hurunagus-ublue:latest' '$work/wd/hurunagus.ks'"
check "pull payload embedded (arch-bootc-omarchy)" "grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/arch-bootc-omarchy:latest --target-imgref=ghcr.io/wegweg7979/arch-bootc-omarchy:latest --bootloader=systemd' '$work/wd/hurunagus.ks'"
check "silverblue pull line does not request a bootloader" \
    "! grep 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-silverblue:latest' '$work/wd/hurunagus.ks' | grep -q -- '--bootloader=systemd'"
check "ublue pull line does not request a bootloader" \
    "! grep 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-ublue:latest' '$work/wd/hurunagus.ks' | grep -q -- '--bootloader=systemd'"
check "picker keeps the bootc/ostreecontainer payloads distinct" \
    "! grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-hyprland:latest' '$work/wd/hurunagus.ks'"
check "picker documents the cmdline preset" "grep -q 'hurunagus.variant=' '$work/wd/hurunagus.ks'"
check "picker prompt timeout defaults to 30s" "grep -q 'HURUNAGUS_PICK_TIMEOUT:-30' '$work/wd/hurunagus.ks'"
check "picker lists every variant"          "grep -q 'Hurunagus Silverblue' '$work/wd/hurunagus.ks' && grep -q 'Hurunagus uBlue' '$work/wd/hurunagus.ks' && grep -q 'Hurunagus Arch Omarchy' '$work/wd/hurunagus.ks'"

echo "== picker behaviour (the extracted %pre script) =="
awk '/^%pre/{f=1;next} /^%end$/{f=0} f' "$work/wd/hurunagus.ks" >"$work/picker.sh"
check "picker script is syntactically valid bash" "bash -n '$work/picker.sh'"

picker_rc=0
picker_run() { # $1=name $2=cmdline $3=console path; writes $work/$1.ks, sets picker_rc
    printf '%s\n' "$2" >"$work/$1.cmdline"
    rm -f "$work/$1.ks"
    picker_rc=0
    timeout 15 env HURUNAGUS_CMDLINE_FILE="$work/$1.cmdline" HURUNAGUS_CONSOLE="$3" \
        HURUNAGUS_VARIANT_KICKSTART="$work/$1.ks" \
        bash "$work/picker.sh" >"$work/$1.log" 2>&1 || picker_rc=$?
}
printf '2\n' >"$work/console-num2"
printf '4\n' >"$work/console-num4"
printf '9\n3\n' >"$work/console-invalid"
printf 'hurunagus-silverblue\n' >"$work/console-name"
: >"$work/console-empty"

picker_run preset 'quiet hurunagus.variant=hurunagus-ublue' /nonexistent-hurunagus-console
check "cmdline preset skips prompt and pulls ublue" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-ublue:latest' '$work/preset.ks'"

picker_run preset-arch 'quiet hurunagus.variant=arch-bootc-omarchy' /nonexistent-hurunagus-console
check "cmdline preset skips prompt and pulls arch-bootc-omarchy" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/arch-bootc-omarchy:latest --target-imgref=ghcr.io/wegweg7979/arch-bootc-omarchy:latest --bootloader=systemd' '$work/preset-arch.ks'"

picker_run rescue 'quiet inst.rescue' /nonexistent-hurunagus-console
check "rescue mode uses the default payload without prompting" \
    "[ $picker_rc -eq 0 ] && grep -q '^ostreecontainer --url=/run/install/repo/container' '$work/rescue.ks'"

picker_run number 'quiet' "$work/console-num2"
check "answering 2 selects silverblue from the registry" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-silverblue:latest' '$work/number.ks'"

picker_run invalid 'quiet' "$work/console-invalid"
check "an invalid answer reprompts, then 3 selects ublue" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-ublue:latest' '$work/invalid.ks'"

picker_run num4 'quiet' "$work/console-num4"
check "answering 4 selects arch-bootc-omarchy from the registry" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/arch-bootc-omarchy:latest --target-imgref=ghcr.io/wegweg7979/arch-bootc-omarchy:latest --bootloader=systemd' '$work/num4.ks'"

picker_run byname 'quiet' "$work/console-name"
check "answering a variant name selects it" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-silverblue:latest' '$work/byname.ks'"

picker_run eof 'quiet' "$work/console-empty"
check "EOF on the console falls back to the default payload" \
    "[ $picker_rc -eq 0 ] && grep -q '^ostreecontainer --url=/run/install/repo/container' '$work/eof.ks'"

picker_run bogus 'quiet hurunagus.variant=bogus' "$work/console-num2"
check "a bogus cmdline preset falls through to the prompt" \
    "[ $picker_rc -eq 0 ] && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-silverblue:latest' '$work/bogus.ks'"

echo "== network ISO (--strip-payload) =="
python3 tools/make-variant-iso.py --variants variants.conf --input "$work/fixture.iso" \
    --output "$work/net.iso" --workdir "$work/netwd" --strip-payload --no-md5 >/dev/null
xorriso -indev "$work/net.iso" -ls / >"$work/net-ls.txt" 2>&1 || true
check "payload deleted from the network ISO"  "! grep -q \"'container'\" '$work/net-ls.txt'"
check "BIB's own kickstarts deleted"          "! grep -qE \"'osbuild-base?.ks'\" '$work/net-ls.txt'"
check "picker kickstart present on the network ISO" "grep -q \"'hurunagus.ks'\" '$work/net-ls.txt'"
check "no per-variant kickstarts on the network ISO" \
    "! grep -qE \"'hurunagus-(hyprland|silverblue|ublue|arch-bootc-omarchy).ks'\" '$work/net-ls.txt'"
check "first entry points at the picker on the network ISO" \
    "awk '/^menuentry /{n++} n==1 && /inst.ks/{print; exit}' '$work/netwd/bios.cfg' | grep -q '/hurunagus.ks'"
check "even the default variant now pulls from the registry" \
    "grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-hyprland:latest' '$work/netwd/hurunagus.ks'"
check "every variant is embedded as a pull on the network ISO" \
    "grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-silverblue:latest' '$work/netwd/hurunagus.ks' && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/hurunagus-ublue:latest' '$work/netwd/hurunagus.ks' && grep -q 'bootc --source-imgref=registry:ghcr.io/wegweg7979/arch-bootc-omarchy:latest --target-imgref=ghcr.io/wegweg7979/arch-bootc-omarchy:latest --bootloader=systemd' '$work/netwd/hurunagus.ks'"
check "no payload install line on the network ISO" \
    "! grep -q '^ostreecontainer --url=/run/install/repo/container' '$work/netwd/hurunagus.ks'"
check "network ISO still bootable (2 el torito images)" \
    "xorriso -indev '$work/net.iso' -report_el_torito plain 2>&1 | grep -c 'El Torito boot img :' | grep -qx 2"
# Sizes are printed, not asserted: on the fixture the payload is ~4 KB, so the
# repack's own overhead dominates and the network ISO comes out slightly larger.
# The real claim (5.81 GiB payload gone → ~1.1 GiB ISO) is gated in CI.
printf '  info - sizes: input %s, full %s, network %s bytes\n' \
    "$(stat -c%s "$work/fixture.iso")" "$(stat -c%s "$work/out.iso")" "$(stat -c%s "$work/net.iso")"

echo "== refusals =="
sed 's/^\(ghcr.io[^\t]*\)\t\(.*\)\toffline$/\1\t\2\tpull/' variants.conf >"$work/no-offline.conf"
check "refuses a variants file with no offline entry" \
    "! python3 tools/make-variant-iso.py --variants '$work/no-offline.conf' --input '$work/fixture.iso' --output '$work/x.iso' 2>/dev/null"
sed 's|ghcr.io/wegweg7979/hurunagus-silverblue:latest|ghcr.io/wegweg7979/hurunagus-silverblue-nvidia:latest|' variants.conf >"$work/nvidia.conf"
check "refuses an nvidia ref" \
    "! python3 tools/make-variant-iso.py --variants '$work/nvidia.conf' --input '$work/fixture.iso' --output '$work/x.iso' 2>/dev/null"
PRODUCT=hurunagus-silverblue BASE_REF=ghcr.io/wegweg7979/hurunagus-silverblue:latest \
    test/make-fixture-iso.sh "$work/other.iso" Fedora-S-dvd-x86_64-45 >/dev/null 2>&1
check "refuses an ISO whose base image is not the offline variant" \
    "! python3 tools/make-variant-iso.py --variants variants.conf --input '$work/other.iso' --output '$work/x.iso' 2>/dev/null"

if [[ -n ${REAL_ISO:-} ]]; then
    echo "== real ISO: $REAL_ISO =="
    xorriso -osirrox on -indev "$REAL_ISO" -extract /osbuild-base.ks "$work/base.ks" >/dev/null 2>&1
    base=$(grep -oE 'bootc switch --mutate-in-place --transport registry \S+' "$work/base.ks" | awk '{print $NF}')
    echo "  base image in the ISO: $base"
    # the variant the ISO was built from becomes the offline entry, the rest pull
    awk -v base="$base" -F'\t' 'BEGIN{OFS="\t"} !/^[[:space:]]*#/ && NF==4 { if ($1==base) $4="offline"; else $4="pull"; print }' \
        variants.conf >"$work/real.conf"
    grep -q offline "$work/real.conf" || bad "could not derive a variants file for the real ISO"
    python3 tools/make-variant-iso.py --variants "$work/real.conf" \
        --input "$REAL_ISO" --output "$work/real-variants.iso" --workdir "$work/realwd" --no-md5
    check "real ISO repacked with the picker menu" \
        "xorriso -indev '$work/real-variants.iso' -report_el_torito plain 2>&1 | grep -c 'El Torito boot img :' | grep -qx 2"
    check "real ISO: picker entry in the BIOS menu" "grep -q '/hurunagus.ks' '$work/realwd/bios.cfg'"
    check "real ISO: picker entry inside the EFI FAT image" \
        "MTOOLS_SKIP_CHECK=1 mcopy -i '$work/realwd/efiboot.img' ::/EFI/BOOT/grub.cfg '$work/realwd/fat.cfg' && grep -q '/hurunagus.ks' '$work/realwd/fat.cfg'"
fi

echo
echo "passed $pass, failed $fail"
[[ $fail -eq 0 ]]
