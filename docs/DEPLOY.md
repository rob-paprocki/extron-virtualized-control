# Deploying the VCA image

These are the steps for running the virtual VCA-100 on each hypervisor. The disk image isn't in git
because it's large, but it's published for download. Every deploy is the same two moves: get the
image with a plain `curl`, then import and boot it on your platform.

The image gives itself a unique serial and unique VCP serials and MACs on first boot, and takes its
own MAC from the VM's NIC. Give each VM its own NIC MAC and you can deploy the same file as many
times as you like without collisions. See [FIRSTBOOT_IDENTITY.md](FIRSTBOOT_IDENTITY.md).

---

## Get the image

The 2.0.1 image is published at:

    https://vca-images.rpaprocki.com/vca-bookworm-20261228-93acf5e.qcow2
    sha256  c655d878ea3ed17b7c840ad7b88e03c2ec8b2f49e3050439086fda17d2f2487b

`vm/fetch-vca-image.sh` downloads it and checks that checksum, with no configuration:

```bash
./vm/fetch-vca-image.sh                     # downloads vca-bookworm-20261228-93acf5e.qcow2
./vm/fetch-vca-image.sh --convert vmdk      # also makes a .vmdk (VMware)
./vm/fetch-vca-image.sh --convert raw       # also makes a .raw (TrueNAS, bhyve)
./vm/fetch-vca-image.sh --convert vhdx      # also makes a .vhdx (Hyper-V)
```

The fetch script never replaces a file. Run it again and it keeps an image that still matches the
checksum, stops at one that doesn't (a disk that has booted, say), and replaces that only with
`--force`. A converted disk already there is kept if its contents match the image, and refused
otherwise.

`run-vca-lan.sh` calls the fetch script itself when the image is missing, and `vca-proxmox.sh`
downloads the image on its own, so on those two you can skip this step. You can also fetch the file
directly, but `curl -o` replaces whatever has that name, so use a path that holds no unit's disk:

```bash
curl -fL https://vca-images.rpaprocki.com/vca-bookworm-20261228-93acf5e.qcow2 -o vca-bookworm-20261228-93acf5e.qcow2
```

### Hosting your own image (optional)

The tooling downloads the default image above unless you point it elsewhere. To serve a different image
from your own private Cloudflare R2 bucket, set `VCA_IMAGE_URL` or write a URL to `~/.vca_image_url`.

1. Copy the example credentials file, fill in the account ID, keys and bucket, and lock it down:
   `cp scripts/r2-creds.example ~/.r2_creds && chmod 600 ~/.r2_creds`.
2. Install `python3-boto3`, then upload with `./scripts/r2-publish-image.sh <image.qcow2>`. It writes a
   presigned URL to `~/.vca_image_url` (and the checksum to `~/.vca_image_url.sha256`), which the
   fetch tooling uses in preference to the default. The script only uploads a sealed image, one
   with a seal record (`<image.qcow2>.seal.json`) that matches the file and marks a release seal.
   `fetch-vca-image.sh` downloads the qcow2 alone, with no seal record, so re-hosting a downloaded
   image of any version needs `--force`. Add `--dry-run` to run the checks without uploading.
3. Presigned URLs expire after 7 days. To mint a new one, run
   `python3 scripts/r2.py presign <key> 604800 > ~/.vca_image_url`. Set `VCA_IMAGE_URL` to override the
   URL for a single command. The tools check the published image against its own checksum, so a
   leftover `~/.vca_image_url.sha256` doesn't affect it.

---

## Per platform

Every platform needs UEFI/OVMF firmware and a NIC or switch that allows multiple MACs, because each
VCP presents its own MAC through macvlan. Use hardware virtualization (KVM and friends) where you
can. Pure software emulation (TCG) is about ten times slower.

Keep the first boot off your LAN until you've changed the host's passwords (see
[After it boots](#after-it-boots)). On platforms other than plain QEMU, which uses its NAT, put
the NIC on an isolated bridge or VLAN with its own DHCP server for the first sign-in, then move
it to the LAN and keep the same MAC.

### Plain QEMU / KVM (Linux)

Boot a copy of the download, one per unit, so the download stays fresh for the next one. Do the
first boot on QEMU's NAT, where nobody else can see the unit (see
[After it boots](#after-it-boots)), with the web UI forwarded to your machine:

```bash
# One copy per unit. This line never copies over a disk that's already there.
[ -e vca1.qcow2 ] || cp vca-bookworm-20261228-93acf5e.qcow2 vca1.qcow2
# First boot on QEMU's NAT.
# The unit uses VCA_MAC as its own MAC: give each VM its own (this one is a documentation example).
VCA_NETDEV="user,id=n0,hostfwd=tcp:127.0.0.1:8443-:443" VCA_MEM=10G VCA_MAC=00:00:5E:00:53:20 ./vm/run-vca-lan.sh vca1.qcow2
```

The launcher's terminal stays blank, because the console goes to `vm/vca1-serial.log`. The first
boot is done once `https://127.0.0.1:8443/www/index.html` shows the sign-in page. Use the full
path, because the unit redirects `/` to port 443 and only 8443 is forwarded.
Sign in there as `admin` with the host serial, then change the host's
passwords. Discovery can't reach the unit through NAT, so get the serial another way. You can
pin an identity before this first boot: run the recipe in
[FIRSTBOOT_IDENTITY.md](FIRSTBOOT_IDENTITY.md#pinning-an-identity) instead of the block above. It
pins this `vca1.qcow2` while it's still a fresh copy, prints the serial and boots the unit. Or
power off after the first boot, read the serial from the disk (see
[Credentials](FIRSTBOOT_IDENTITY.md#credentials)) and run the block again: it keeps the disk and
boots it on NAT.

Power the VM off from another terminal, through the QEMU monitor (`VCA_MONITOR_PORT`, default
4445). The guest shuts down and QEMU exits. Ctrl-C in the launcher's terminal stops QEMU without
a shutdown, which can lose the change you just made and leave a disk that carry-over refuses.

```bash
echo system_powerdown > /dev/tcp/127.0.0.1/4445     # bash
```

Then boot it bridged on br0, so the VCPs get real DHCP leases:

```bash
VCA_MEM=10G VCA_MAC=00:00:5E:00:53:20 ./vm/run-vca-lan.sh vca1.qcow2
```

You need a bridge `br0` with your uplink enslaved and a `tap0` on it. Without `/dev/kvm` it still
runs under TCG, just slowly. Name the unit's disk as above: with no name, `run-vca-lan.sh` boots the
image in its own folder (`VCA_DIR`, default `vm/`) and fetches a fresh one there if it's missing.
The log, UEFI variables and pid file are named after the disk, so a second unit on its own copy
(`vca2.qcow2` in each line) keeps them apart. Give it its own `VCA_MAC`, `VCA_MONITOR_PORT` and
forwarded port, and on br0 its own tap: a `tap1`, with
`VCA_NETDEV=tap,id=n0,ifname=tap1,script=no,downscript=no`. On the LAN the unit first asks for
the NAT address it saved, and your DHCP server decides what it gets (see
[Upgrading a deployed unit](#upgrading-a-deployed-unit)).

### Proxmox VE

Run the script as root on the Proxmox host. It offers the default public image URL as the answer to
its image prompt. To use a different image, put its URL in `~/.vca_image_url` and its checksum in
`~/.vca_image_url.sha256` first, or pass a path or URL as the first argument.

```bash
bash scripts/vca-proxmox.sh
```

It downloads the image, checks its sha256 (the published image's own, or the one you supplied), and
builds a Q35/OVMF VM. Leave the NIC firewall off so the VCP MACs pass. For the first sign-in,
answer its LAN bridge prompt with an isolated bridge, as above. Afterwards, move the NIC to your
LAN bridge (Hardware > Network Device) and leave its MAC as it is. The dual-NIC prompt adds a
second NIC to the VM. The VCPs are set up for one NIC, and a VM with a second one hasn't been
tested. Answer yes to
the identity prompt and the script writes the unit's identity before the first boot and prints the
host serial, which is the admin password. Answer no and the image makes its own identity on first
boot; to read its serial with `guestfish` afterwards, `pvesm path <volume ID>` gives the disk's path.

### VMware (Workstation, Fusion, ESXi)

```bash
./vm/fetch-vca-image.sh --convert vmdk     # makes vca-bookworm-20261228-93acf5e.vmdk
```

Create a VM with "I'll install the OS later", pick Linux / Debian 12 64-bit, and set the firmware to
UEFI. Remove the default disk and add the `.vmdk` as an existing disk (SCSI). On the portgroup or
vSwitch, set Promiscuous mode, MAC address changes and Forged transmits to Accept.

### UTM (macOS)

```bash
./vm/fetch-vca-image.sh                     # run on the Mac; needs curl
```

Create a new VM, choose Emulate on Apple Silicon (x86-64 emulation, slow) or Virtualize on Intel
(fast), pick Other, skip the ISO and boot with UEFI. Import `vca-bookworm-20261228-93acf5e.qcow2`
directly, since UTM reads qcow2. Use Bridged networking so the VM shows up on your LAN.

### TrueNAS

```bash
./vm/fetch-vca-image.sh --convert raw       # makes vca-bookworm-20261228-93acf5e.raw
```

- SCALE (KVM): add a UEFI VM and create a zvol at least as large as the image. Write the `.raw` to
  the zvol device with `qemu-img` or `dd`, or import the qcow2 through the VM wizard. Bridge to your
  LAN and don't filter MACs.
- CORE (bhyve): create a VM with a UEFI bootrom and attach the `.raw` as a disk device.

### Hyper-V (Windows)

```bash
./vm/fetch-vca-image.sh --convert vhdx      # makes vca-bookworm-20261228-93acf5e.vhdx
```

Create a Generation 2 VM, turn off Secure Boot, attach the `.vhdx` and boot. On the VM's NIC, enable
MAC address spoofing so the VCP MACs pass.

---

## After it boots

- Network: the unit boots with DHCP on. A stock VCA 100 ships on Extron's factory static address
  with DHCP off. With no DHCP server the unit has only a link-local address, so give its first
  boot a network with one. Settings > Network sets a static address.
- Admin web UI: `https://<ip>/`. Sign in as `admin` with the unit's serial. The host's web UI
  refuses the factory default `extron`, the placeholder `0000000` and an empty password.
- Passwords: first boot sets the host's `admin` and `user` passwords to the unit's serial. Anyone
  on the LAN can read every serial through discovery, so do the first sign-in on a network nobody
  else is on (QEMU's NAT, as above, or a separate VLAN with its own DHCP server) and change them
  before the unit joins a shared LAN:
  - On the host, open Settings > Passwords. Admin Password sets `admin`, for the web UI and SFTP on
    port 22022. User Password sets `user`, which also signs in to the web UI and to SFTP on port
    22022. The page signs you out after an admin change.
  - Each VCP's `admin` password is `extron`, Extron's factory default, as on a stock VCA 100. First
    boot leaves it at that default. As on stock, the web UI can't change it: the VCP's web UI has no
    Passwords page, and the host's Virtual Controllers pages have no password field. The VCP's
    WebSocket API (`/api/wipc`) changes it with the same password call the host's Passwords page
    sends for the host, and a password set that way lasts across reboots. Extron's Toolbelt and
    Global Configurator haven't been tried for this. On the host, Virtual Controllers > Configure >
    Advanced has Reset to Factory Settings in the menu on each VCP's row. It resets that VCP and
    puts its password back to `extron`, which stays after a reboot. Anyone who knows the default can
    sign in to a VCP that still has it, so keep the unit on a trusted or isolated network.
  - `root` logs in on the VM's console with the host serial; we tested this. The Passwords page
    doesn't change root's password, and SSH doesn't take it. On Proxmox (its noVNC console and
    `qm terminal`), VMware and the other hypervisors, limit who can open the console, or log in
    there once as root and run `passwd`. The new password lasts across reboots. `run-vca-lan.sh`
    runs QEMU with no display and writes the serial console to a log file, so there's no console
    to log in at. The QEMU monitor on 127.0.0.1 can still type at it (`sendkey`), so limit who has
    a shell on the host. To run `passwd` on plain QEMU, start the VM once with a display of your
    own instead of `run-vca-lan.sh`.
- VCPs: five come up, as on a stock VCA 100, each with its own serial, its own LAN MAC on Extron's
  OUI (`00:05:A6`) and its own web UI, where you sign in as `admin` with `extron`. Give
  the VM at least 8 GB of RAM. More RAM doesn't add VCPs.
- Serials: the unit and each VCP answer Extron's device discovery (the query Toolbelt broadcasts on
  UDP port 4502) with their serial. The serial console doesn't show it. `vca-proxmox.sh` prints the
  host serial when you answer yes to its identity prompt. Without Toolbelt, power the VM off after
  its first boot and read the serials from its disk with `guestfish` (see
  [FIRSTBOOT_IDENTITY.md](FIRSTBOOT_IDENTITY.md#credentials)).
- Firmware: the host reports `1.02.0000-b019-deb12-1.0.0` in discovery and Settings > Firmware.
  That's stock's 1.02 version plus a suffix for the Debian 12 build; the suffix's `1.0.0` isn't
  the image's version.
- Redundant pair: pair two units from Settings > Redundancy on the main. VRRP between them is
  multicast, so the network between them has to pass it. When the whole main drops off, the
  backup takes the virtual IP (in 20 to 31 seconds in testing) and starts its VCPs; one VCP
  stopping doesn't fail the pair over. The backup's VCPs keep the backup's own serials and
  licenses.
- Repair: rebuilding a VCP with Repair can hit VCP0 instead of the VCP you picked, as on a stock
  VCA, and more often while other admin UI sessions, Toolbelt or scripts poll the unit. Close them
  first, keep a copy of VCP0's project, and check afterwards that VCP0 still runs its program.
- No network shell: nothing listens on port 2222, and SSH on port 22 accepts keys only, with no
  key installed for it.

For how identity and credentials work, see [FIRSTBOOT_IDENTITY.md](FIRSTBOOT_IDENTITY.md).

### Coming from 1.0.0

The 1.0.0 image (`vca-portable-1.02.qcow2`) had a root shell on port 2222, an admin web UI with no
password set, and `02:` MACs. Carrying a unit off it onto the 2.0.1 image hasn't been tested, so
deploy the 2.0.1 image as a new VM and set the unit up again. Keep the old VM, powered off, until
the new one works.

---

## Upgrading a deployed unit

A hardware VCA keeps its settings when you upgrade its firmware. Here an upgrade means moving the
unit to a new image, and the deploy tools can carry the unit across: serial and MACs, accounts and
passwords, hostname, licenses, settings, the SSH host keys and TLS certificate, root's `.ssh`, the
last DHCP address, a redundant pair's data, and every VCP's program, settings, licenses, logs and
accounts.

The new image has to support carry-over. The 2.0.1 image above does, as did 2.0.0. The 1.0.0
image doesn't, and carrying a unit off it hasn't been tested.

Every tool below runs from a checkout of this repository, because it uses
`scripts/vca-firstboot/vca-carryover.py`.

On plain QEMU and on Proxmox VE, the new image reads the old disk itself, so the host needs nothing
installed beyond `python3`, which Proxmox VE already has. The deploy tool does this:

1. Boots the new image with a carry-over request in its SMBIOS SKU. Only these tools set one, and
   only a fresh image (never booted) acts on it.
2. The new image's first boot prints `vca-carryover: attach the old disk` on the serial console.
   The tool then attaches the old VM's disk read-only, with the request as the disk's serial
   number.
3. The new unit checks the disk. It has to be read-only, its root filesystem has to have been shut
   down cleanly, and it has to hold a VCA of the same supported model that has run before. The
   unit mounts the disk read-only, saves the old unit from it into a root-only (mode 0600) copy,
   unmounts it and prints `vca-carryover: detach the old disk`. The tool detaches it.
4. The unit is restored before its network, VCPs, web server and SSH start. The copy is deleted,
   and the console shows `vca-carryover: result ok` or `FAILED`.

Before step 4 writes anything, the unit checks that every item can go back. If the carry-over can't
go ahead, nothing is restored and the new VM is still a fresh image. A restore that fails partway
leaves a VM that never comes up as a unit, because it holds part of the old unit and part of a fresh
one. In both cases the unit writes the kept bundle and any marker to disk before it prints `FAILED`.
The tool then stops the new VM and detaches the old disk. The old disk is never written to.

Keep the old VM, powered off, until the new one is up and you've checked it. To go back, delete the
new VM and start the old one. Give the new VM the old one's NIC MAC address too. The unit keeps
its serial and VCP MACs either way, but its own MAC is the NIC's.

Boot the new VM on the old one's network as well. Like a stock unit after an upgrade, the new
unit's first DHCP request asks for the address the old unit had last, so on the same network with
the same MAC it normally gets that address back. The DHCP server has the last word: if it has
given the address to another device since, it offers a different one. The VCPs ask for no
particular address at first, as after a stock upgrade, which rebuilds them. A unit with DHCP off
keeps its static address either way.

If the first boot runs on another network, such as QEMU's NAT, the unit gets that network's
address and saves it, as a stock unit moved to another network does. Its next boot on the LAN
then asks for that address instead. To get the old address back, carry the unit over again from
the old disk, which wasn't changed, onto a fresh copy of the new image, this time on the unit's
own network.

On other platforms, `vm/fetch-vca-image.sh --carry-from` saves the unit on the host and writes it
into the new disk before the first boot. That needs `qemu-img` and `guestfish` on the machine that
holds the disks (`apt install qemu-utils libguestfs-tools`); guestfish runs without root
(`LIBGUESTFS_BACKEND=direct`). Run `scripts/vca-carryover.sh` with no arguments to see its steps
(`preflight`, `save`, `inject`, `wait`, `result`, `scrub`) if you'd rather do them by hand.

### Plain QEMU / KVM

Power off the old VM (under `run-vca-lan.sh`, with `system_powerdown` on its monitor, as in
[Plain QEMU / KVM (Linux)](#plain-qemu--kvm-linux)), then point `--carry-from` at its disk:

```bash
VCA_MAC=<old VM's MAC> ./vm/run-vca-lan.sh --carry-from old.qcow2 new.qcow2
```

The script boots `new.qcow2` (fetching it first if it's missing) with an empty SCSI controller for
the old disk and a QMP socket in a private temporary folder. When the new unit asks, it attaches
`old.qcow2` read-only through QMP. QEMU's image lock refuses the disk while the old VM still runs.
The new VM joins the LAN on `tap0`, the script's default. If you set `VCA_NETDEV` to QEMU's NAT
(`user,...`), the script prints a note that the unit will save the NAT address. The script watches
the serial console. When the result is `ok` and the login prompt shows, it
tells you and stays attached to the VM. If the carry fails, or no result comes within
`VCA_CARRY_TIMEOUT` seconds (default 1800), it stops the new VM and deletes `new.qcow2`; set
`VCA_CARRY_KEEP=1` to keep it, stopped, for a look. If `new.qcow2` never asks for the old disk (it
was booted before, or it's an image without carry-over support, such as the 1.0.0 image), the
script shuts it down and keeps it, unless it fetched the image for this run.

### Proxmox VE

```bash
bash scripts/vca-proxmox.sh --upgrade <old-vmid> [image path or URL]
```

Run it as root from a checkout of this repo. It installs nothing and changes no host settings. The
old VM's disk can be on any storage the node reaches, because the script attaches it by volume ID.
The script shuts the old VM down and turns its start-at-boot off. Then it creates the new VM with
the old one's name, CPU, RAM and NICs (same MACs), a serial console, and the carry-over request in
its SMBIOS settings. When the new VM's first boot asks for the old disk, the script attaches it as
`scsi1` with `ro=1`. It detaches the disk once the unit is saved, checks that no reference to it is
left in the new VM's settings, and takes the request out of them again.

When the carry-over works, the script asks whether to delete the old VM; the default is to keep
it. When the carry fails or is interrupted, the script stops the new VM, detaches the old disk,
and asks whether to keep the new VM, stopped, for a look. The default is to delete it. If the old
disk is still listed in the new VM's settings, the script doesn't ask and deletes the new VM.
Then it gives the old VM its start-at-boot setting back and starts it again. The script only
stops or deletes a VM it created. If another guest takes the new VM ID while the image downloads,
`qm create` fails and the script leaves that guest alone. Its work folder in `/var/tmp` holds a
3.4 GB copy of the image, and the script removes it whenever it exits.

We tested this on Proxmox VE 9.3 with the old disk on `local-lvm`. The old VM was a 2.0.0
candidate unit with its own hostname, passwords and settings, a VCP license and a program running
on VCP0. Every item on the keep-list matched on the new VM. VCP0's own TLS key and cstore
passphrase were new, as after a stock upgrade, which regenerates them. The old disk's checksum
matched before and after, and so did the node's packages, settings, storage and temp folders. A
second run with an image without carry-over support took the failure path: the new VM was deleted
and the old one started again.

### Other platforms

Shut the old VM down and get its disk file. Then fetch the new image and carry the unit into it:

```bash
./vm/fetch-vca-image.sh --out new.qcow2 --carry-from old.qcow2                  # QEMU, UTM
./vm/fetch-vca-image.sh --out new.qcow2 --carry-from old.vmdk --convert vmdk    # VMware
```

`--out` must not exist yet. With `--convert`, the unit goes into the qcow2 before it's converted,
and the qcow2 is deleted afterwards. Attach the new disk to a new VM with the old VM's NIC MAC, on
the old VM's network, and boot it. During that first boot the serial console prints
`vca-carryover: result ok` or `FAILED`.
If you can't see the console, shut the new VM down and run
`scripts/vca-carryover.sh result <new disk>`, which prints the same result. On `FAILED`, delete the
new VM and its disk: the disk still holds the unit's data in `carryover.tgz.failed`. If you need
to keep the disk, `scripts/vca-carryover.sh scrub <new disk>` deletes that file. Then start the old
VM again; its disk wasn't changed.

### Redundant pairs

Upgrade one unit at a time, and wait until a unit is back and paired before you start the other.
The pair settings (in the host's settings database) and the sync data (`/var/nortxe/redundancy`)
are carried. In a test, a carried backup rejoined its pair as the backup without being paired
again. While a unit is away, its peer treats it as a unit that lost power. A backup that goes
away leaves the main as it is. A main that goes away hands the virtual IP to the backup, which
starts its VCPs, and when the main comes back the pair recovers as it does after a power loss.
