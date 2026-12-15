# extron-virtualized-control

Scripts and docs for running a portable Extron VCA-100 Virtual Control Appliance image on QEMU/KVM, Proxmox, VMware, UTM, TrueNAS or Hyper-V. The VCA-100 hosts Virtual Control Processors (VCPs); each runs in its own container with its own serial and MAC, and the image starts five of them.

[![Release](https://img.shields.io/github/v/release/rob-paprocki/extron-virtualized-control)](https://github.com/rob-paprocki/extron-virtualized-control/releases)
[![CI](https://github.com/rob-paprocki/extron-virtualized-control/actions/workflows/ci.yml/badge.svg)](https://github.com/rob-paprocki/extron-virtualized-control/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/github/license/rob-paprocki/extron-virtualized-control)](LICENSE)
[![Last commit](https://img.shields.io/github/last-commit/rob-paprocki/extron-virtualized-control)](https://github.com/rob-paprocki/extron-virtualized-control/commits/main)

> [!NOTE]
> For appliances you own. Extron's firmware and software remain Extron's property and aren't distributed here. The disk image is hosted separately and fetched with `curl`.

## Why

- One image covers every platform. Fetch it once, then convert it to `vmdk`, `raw` or `vhdx` if your platform needs that.
- Each clone makes its own host serial, VCP serials and VCP MACs on first boot, and takes its host MAC from the VM's NIC. Give each VM its own NIC MAC and the same file deploys many times without collisions.
- A Proxmox installer script builds the VM, and a QEMU launcher boots the image bridged onto your LAN.
- The image carries no builder key and no root, admin or user password. Each clone sets its own on first boot.

**Scope:** this repo is tooling and docs. It holds no Extron firmware or source code, and the qcow2 is hosted elsewhere.

## Requirements

| Item | Needed |
|---|---|
| Host | Linux with QEMU/KVM, or Proxmox VE, VMware, UTM, TrueNAS or Hyper-V |
| Firmware | UEFI/OVMF |
| Network | A bridge or vSwitch that allows multiple MACs (promiscuous mode, MAC changes and forged transmits accepted) |
| Tools | `bash`, `curl`, `qemu-img` for format conversion |
| QEMU first boot | `qemu-system-x86_64` and OVMF for `run-vca-lan.sh`; `guestfish` and `python3` to pin an identity or read the serial (Debian: `apt install qemu-system-x86 ovmf libguestfs-tools`) |
| Memory | 10 GB for the default launcher settings |

Hardware virtualization is strongly recommended. Pure software emulation (TCG) runs about ten times slower.

## Install

```bash
git clone https://github.com/rob-paprocki/extron-virtualized-control.git && cd extron-virtualized-control
./vm/fetch-vca-image.sh      # downloads vca-bookworm-20261214-587e5a1.qcow2 (the 2.0.0 image) and verifies its checksum
```

The fetch script needs no configuration. It stops with `CHECKSUM MISMATCH` if the download doesn't match the published checksum. It never replaces a file: run it again and it keeps an image that still matches, and stops at one that has changed (`--force` replaces it).

Coming from the 1.0.0 image (`vca-portable-1.02.qcow2`), deploy the 2.0.0 image as a new VM. Moving a unit off the 1.0.0 image hasn't been tested. See [docs/DEPLOY.md](docs/DEPLOY.md).

## Quick start

Each unit boots its own copy of the download, so the download stays fresh for the next one. The copy line never copies over a disk that's already there. Do the first boot on QEMU's NAT, where nobody else sees the unit's serials. The unit takes `VCA_MAC` as its own MAC, so give each VM its own:

```bash
[ -e vca1.qcow2 ] || cp vca-bookworm-20261214-587e5a1.qcow2 vca1.qcow2
VCA_NETDEV="user,id=n0,hostfwd=tcp:127.0.0.1:8443-:443" VCA_MEM=10G VCA_MAC=00:00:5E:00:53:20 ./vm/run-vca-lan.sh vca1.qcow2
```

The terminal stays blank: the console goes to `vm/vca1-serial.log`. The first boot is done once `https://127.0.0.1:8443/www/index.html` shows the sign-in page. Use the full path, because the unit redirects `/` to port 443 and only 8443 is forwarded. Sign in there as `admin` with the host serial, then change the host's passwords. Discovery can't reach the unit through NAT, so get the serial another way. One way is to pin an identity before this first boot. [Pinning an identity](docs/FIRSTBOOT_IDENTITY.md#pinning-an-identity) pins this same `vca1.qcow2` while it's still a fresh copy, prints the serial and boots the unit, so follow it instead of the block above. The other is to power the VM off after the first boot, read the serial from its disk ([Credentials](docs/FIRSTBOOT_IDENTITY.md#credentials)) and run the block again, which keeps the disk and boots it.

Power the VM off from another terminal, through its QEMU monitor, so the guest shuts down cleanly. Ctrl-C stops QEMU without a shutdown.

```bash
echo system_powerdown > /dev/tcp/127.0.0.1/4445   # bash; 4445 is VCA_MONITOR_PORT
```

Then boot it bridged onto your LAN (needs a bridge `br0` and a `tap0` on it):

```bash
VCA_MEM=10G VCA_MAC=00:00:5E:00:53:20 ./vm/run-vca-lan.sh vca1.qcow2
```

For another unit, put a new name (`vca2.qcow2`) in each line. Give it its own `VCA_MAC`, `VCA_MONITOR_PORT` and forwarded port, and on the LAN its own tap: a `tap1` on `br0`, with `VCA_NETDEV=tap,id=n0,ifname=tap1,script=no,downscript=no`. Its log, UEFI variables and pid file are named after its disk.

Other platforms:

```bash
./vm/fetch-vca-image.sh --convert vmdk   # VMware
./vm/fetch-vca-image.sh --convert raw    # TrueNAS, bhyve
./vm/fetch-vca-image.sh --convert vhdx   # Hyper-V
bash scripts/vca-proxmox.sh              # Proxmox VE: creates the VM for you
```

The full walkthrough for each hypervisor is in [docs/DEPLOY.md](docs/DEPLOY.md).

## Tools

| Tool | What it does |
|---|---|
| `vm/fetch-vca-image.sh` | Pulls the image with a plain `curl`; `--convert` makes a vmdk, raw or vhdx copy |
| `vm/run-vca-lan.sh` | Boots the image bridged under QEMU; fetches it first if it's missing |
| `scripts/vca-proxmox.sh` | Proxmox installer in the community-scripts style; fetches, verifies and builds the VM |
| `scripts/vca-gen-identity.sh` | The 1.0.0 image's identity generator: serials and locally administered `02:` MACs, written into a mounted image. To pin an identity on the 2.0.0 image, see [docs/FIRSTBOOT_IDENTITY.md](docs/FIRSTBOOT_IDENTITY.md#pinning-an-identity) |
| `scripts/r2-publish-image.sh` | Uploads an image to a private Cloudflare R2 bucket and prints a presigned URL and sha256 |
| `firstboot/` | The first-boot identity hook and generator of the 1.0.0 image. The 2.0.0 image's first boot is described in [docs/FIRSTBOOT_IDENTITY.md](docs/FIRSTBOOT_IDENTITY.md) |

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `VCA_MEM` | `10G` | Guest memory for `run-vca-lan.sh` |
| `VCA_MAC` | `00:00:5E:00:53:20` | Guest MAC for `run-vca-lan.sh`, which the unit uses as its own; set your own for a real LAN |
| `VCA_DIR` | the script's folder | Where `run-vca-lan.sh` keeps logs and UEFI variables, and the image when the command names none |
| `VCA_NETDEV` | `tap0` | The QEMU `-netdev` for `run-vca-lan.sh`'s NIC (id `n0`), such as `user,id=n0,...` for QEMU's NAT |
| `VCA_ACCEL` | `auto` | `kvm`, `tcg` or `auto` (KVM when `/dev/kvm` is usable) for `run-vca-lan.sh` |
| `VCA_MONITOR_PORT` | `4445` | Local TCP port of `run-vca-lan.sh`'s QEMU monitor |
| `VCA_IMAGE_URL` | the published image | Fetch from a different URL |
| `VCA_IMAGE_SHA256` | checksum of the published image | Checksum to verify a different image; without it or `~/.vca_image_url.sha256`, a custom URL isn't verified |

<details>
<summary>Notes</summary>

- Each deployment generates a host serial and a pool of VCP serials and MACs on first boot. VCP MACs are on Extron's OUI (`00:05:A6`), derived from each serial. See [docs/FIRSTBOOT_IDENTITY.md](docs/FIRSTBOOT_IDENTITY.md).
- Sign in to the admin web UI as `admin` with the unit's serial. Extron device discovery, as Toolbelt runs it, shows every serial to anyone on the LAN. Sign in from a network nobody else is on, then change the host's admin and user passwords (Settings > Passwords) before the unit joins a shared one. The serial console doesn't show the serials.
- Each VCP's web UI takes `admin` and `extron`, Extron's factory default, as on a stock VCA 100. As on stock, its web UI has no Passwords page. The VCP's web API changes the password, and Reset to Factory Settings on the host sets it back to `extron` (see [docs/DEPLOY.md](docs/DEPLOY.md#after-it-boots)). Anyone who knows the default can sign in to a VCP that still has it, so keep the unit on a trusted network.
- `root` logs in on the VM's console with the host serial, which the web UI doesn't change. On Proxmox, VMware and the other hypervisors, limit console access, or run `passwd` there once. `run-vca-lan.sh` gives the VM no display and writes its serial console to a log file, so there's no console to log in at; the QEMU monitor on 127.0.0.1 can still type at it, so limit who has a shell on the host. There's no network shell: SSH on port 22 accepts keys only, and no key is installed for it.
- Each VCP presents its own MAC through macvlan, so the bridge or vSwitch must allow several MACs.
- To serve an image from your own private R2 bucket, see [docs/DEPLOY.md](docs/DEPLOY.md).

- `vm/fetch-vca-image.sh` and the Proxmox script also read `~/.vca_image_url` when `VCA_IMAGE_URL` is unset, and `~/.vca_image_url.sha256` when `VCA_IMAGE_SHA256` is unset. The published image is always checked against its own checksum, even with a `~/.vca_image_url.sha256` left over. R2 credentials (only needed to host your own image) go in `~/.r2_creds`, copied from `scripts/r2-creds.example`; set `R2_CREDS` to use another path.
- `scripts/vca-proxmox.sh` prompts for VM ID, name, cores, RAM, storage, bridge, a second NIC, pinning an identity (it prints the host serial), the VTLP fix and the image path or URL.

</details>

## Help

Questions and bug reports go in [Issues](https://github.com/rob-paprocki/extron-virtualized-control/issues).

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## License

[Apache-2.0](LICENSE) (c) 2026 Rob Paprocki.
