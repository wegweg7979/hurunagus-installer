# Hurunagus installer

One ISO that installs **any** Hurunagus variant. The variant is chosen **inside
the installer**: the first thing Anaconda does is show a picker on the console
(number + Enter, a variant name, or just Enter for the default — after 30s with
no answer it installs the default). Boot entries no longer pick a variant.

- `variants.conf` is the single source of truth — one tab-separated line per
  variant (address, label, desktop, offline/pull). Adding a variant is one line.
- `tools/make-variant-iso.py` repacks the BIB anaconda-iso: it writes the one
  picker kickstart (`/hurunagus.ks`, whose `%pre` script generates the chosen
  variant's payload lines) and re-points every GRUB entry at it, in both the
  BIOS and EFI (FAT) menus.
- `hurunagus.variant=<name>` on the kernel command line presets the choice and
  skips the prompt (automation, VM smoke tests); rescue mode never prompts.
- The full ISO embeds the `offline` variant and installs it with no network;
  the network ISO (`--strip-payload`) carries no payload and pulls whatever
  the picker chose.

Build/test/boot-test recipes are in the `Justfile` (`just variant-iso`,
`just net-iso`, `just test`, `just run-vm`). Boot-test both firmware paths and
check `bootc status` on the installed system before shipping an ISO.
