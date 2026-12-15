# First-boot identity

A disk image is a byte-for-byte clone. Deploy it several times as-is and every instance reports
the same host serial and the same VCP MAC and serial pool. On a shared LAN the clones collide with
each other. To avoid that, each deployment generates its own identity on first boot, uses it, and
then disarms itself. You don't edit anything by hand.

This page describes the 2.0.0 image (`vca-bookworm-20261214-587e5a1.qcow2`). The 1.0.0 image
worked differently; see [The 1.0.0 image](#the-100-image) at the end.

## What an identity is

The appliance reads its identity from two files under `/opt/extron_config`:

- `vca_config.json` is the host: `{"unitassy":"60-1963-01","ethaddr":<MAC>,"unitser":<serial>}`
- `mac_pool.json` is the VCP pool: `{"unitassy":"60-1838-01","container_array":[{ethaddr,unitser}×50]}`

The `unitassy` prefixes are model and license identifiers, so they are kept. Only the serials and
MACs are regenerated. Both files are readable by root only, because the host serial in
`vca_config.json` is also the host's `root`, `admin` and `user` password (see
[Credentials](#credentials)).

## What first boot does

The image ships armed, with `/opt/extron_config/.randomize-on-boot` set and a placeholder serial
(`0000000`). On the first boot, a one-shot service runs before the network, the Extron services,
the web server and SSH start. It:

1. Generates a host serial and 50 VCP serials, 7 characters each from Extron's unambiguous charset
   `23456789ACDEFHJKLMNPQRTUVWXY` (no `0 1 B G I O S Z`), no two alike.
2. Takes the host MAC from the VM's NIC, the way a stock unit reads its MAC from its hardware.
   Whatever MAC the hypervisor gives the VM becomes the unit's MAC.
3. Gives each VCP a MAC on Extron's OUI, `00:05:A6`. The last three octets are the first six hex
   digits of the MD5 hash of that VCP's serial.
4. Sets the hostname from the host MAC (`VCA-100-` and the MAC's last three octets), and sets the
   `root`, `admin` and `user` passwords to the host serial.
5. Makes a new TLS certificate and new SSH host keys for the host, and lets each VCP make new TLS
   keys, SSH host keys and IPv6 address keys. It empties the credential stores, so each clone
   builds its own, and turns SNMP off.
6. Removes the flag and creates `/opt/extron_config/.personalized`. Later boots skip all of this.

If generating the identity fails, the flag stays set and the next boot tries again. A later step
that fails is logged, and the rest still run.

Every later boot checks the NIC's MAC again. If the VM's MAC has changed, the unit takes the new
one and its hostname follows. Its serials and passwords stay.

## Pinning an identity

`scripts/vca-proxmox.sh` can write the identity before the first boot: answer yes to its identity
prompt. It writes the two files and adds `/opt/extron_config/.keep-identity` next to the flag.
First boot then keeps those serials and VCP MACs, takes the host MAC from the NIC as usual, and
still makes new keys and passwords. The script makes VCP MACs the same way the image does and
prints the host serial, so you know the admin password before the VM starts.

On other platforms, pin the identity with `guestfish` on the downloaded qcow2, before its first
boot and before any conversion. `guestfish` can't write the streamOptimized vmdk that
`--convert vmdk` makes, so fetch without `--convert` and convert once the identity is in.

First boot keeps the pinned serials and VCP MACs exactly as written, so give each VCP the MAC first
boot would: Extron's OUI `00:05:a6`, then the first six hex digits of the MD5 hash of that VCP's
serial. The host's `ethaddr` only has to be there, because first boot replaces it with the NIC's
MAC.

The two files hold every serial, the host's default password among them, so write them outside
the checkout. Pinning only works before the first boot, so pin a fresh copy of the image. This
block fetches the image in the checkout and copies it to the unit's disk, `vca1.qcow2` as in the
README; use a new name for each unit. It never copies over a disk that's already there, and it
goes on only while that disk is still identical to the download, so a disk that has booted or
been pinned is refused. Then it moves to a new folder that only you can read, writes both files with new
serials, and prints the folder's path and the host serial, which is the admin password:

```bash
./vm/fetch-vca-image.sh              # from the checkout
U=vca1.qcow2                         # the unit's disk: a new name for each unit
unset IMG
[ -e "$U" ] || cp vca-bookworm-20261214-587e5a1.qcow2 "$U"
cmp -s vca-bookworm-20261214-587e5a1.qcow2 "$U" && IMG=$PWD/$U || echo "$U has booted or is pinned already: pick a new name"
T=$(mktemp -d); echo "identity folder: $T"
cd "$T"
python3 - <<'PY'
import hashlib, json, os, secrets
CHARS = "23456789ACDEFHJKLMNPQRTUVWXY"
serials, macs = set(), set()
def serial():
    while True:
        s = "".join(secrets.choice(CHARS) for _ in range(7))
        if s not in serials:
            serials.add(s)
            return s
def vcp():
    while True:
        s = serial()
        h = hashlib.md5(s.encode()).hexdigest()
        mac = "00:05:a6:%s:%s:%s" % (h[0:2], h[2:4], h[4:6])
        if mac not in macs:
            macs.add(mac)
            return {"ethaddr": mac, "unitser": s}
host = serial()
os.umask(0o077)
with open("vca_config.json", "w") as f:
    json.dump({"unitassy": "60-1963-01", "ethaddr": "00:00:5e:00:53:01", "unitser": host}, f)
with open("mac_pool.json", "w") as f:
    json.dump({"unitassy": "60-1838-01", "container_array": [vcp() for _ in range(50)]}, f)
print("host serial (the admin password):", host)
PY
```

Then write them into the image, make them root-only and add `.keep-identity` next to the flag. The
image's root filesystem is its first partition. `guestfish` runs without root with
`LIBGUESTFS_BACKEND=direct`, so if your libguestfs uses another backend, run
`export LIBGUESTFS_BACKEND=direct` first. Run this in the same shell, still in that folder. If the
first block refused the disk, `IMG` is empty and this stops with `no fresh disk to pin`:

```bash
guestfish --rw -a "${IMG:?no fresh disk to pin}" <<'EOF'
run
mount /dev/sda1 /
upload vca_config.json /opt/extron_config/vca_config.json
upload mac_pool.json /opt/extron_config/mac_pool.json
chmod 0600 /opt/extron_config/vca_config.json
chmod 0600 /opt/extron_config/mac_pool.json
touch /opt/extron_config/.keep-identity
EOF
```

For VMware, convert it now with
`qemu-img convert -O vmdk -o subformat=streamOptimized "$IMG" "${IMG%.qcow2}.vmdk"`. For TrueNAS or
Hyper-V, convert with `-O raw` or `-O vhdx` instead, as the fetch script does.

On plain QEMU, don't convert. Go back to the checkout and boot the pinned file by its path, on
QEMU's NAT for the first sign-in (see [DEPLOY.md](DEPLOY.md#plain-qemu--kvm-linux)). With no
path, `run-vca-lan.sh` boots `vm/vca-bookworm-20261214-587e5a1.qcow2` instead, and fetches a
fresh, unpinned copy if it isn't there.

```bash
cd -
VCA_NETDEV="user,id=n0,hostfwd=tcp:127.0.0.1:8443-:443" VCA_MEM=10G VCA_MAC=00:00:5E:00:53:20 ./vm/run-vca-lan.sh "${IMG:?no pinned disk}"
```

That's the README's `vca1.qcow2`, with its example MAC and ports. A unit that runs next to another
needs its own name, `VCA_MAC`, `VCA_MONITOR_PORT` and forwarded port, and on the LAN its own tap,
as the README shows.

Once the unit is up, move the two files somewhere private or delete the folder: `rm -r "$T"` in
the same shell after QEMU exits, or delete the path the first block printed.

If the pinned files don't parse, first boot logs that and generates a new identity.

`scripts/vca-gen-identity.sh` is the 1.0.0 image's generator. It gives the VCPs locally
administered `02:` MACs, which match no Extron device, so don't pin its output on the 2.0.0 image.

There's no SSH shell to re-arm a running unit from. For a new identity, deploy a fresh copy of the
image.

## Credentials

The image carries no builder key and no root, admin or user password. First boot sets those three
passwords to the host serial and makes the host's SSH keys and TLS certificate.

Sign in to the admin web UI as `admin` with the host serial. The factory default `extron`, the
placeholder `0000000` and an empty password are refused there. Each VCP's web UI takes `admin`
and `extron`, Extron's factory default, as on a stock VCA 100. First boot doesn't set VCP
passwords.

The unit and each VCP answer Extron's device discovery (the query Toolbelt broadcasts on UDP port
4502) with their serial, so anyone on the LAN can read every serial, and with it the host's default
password. Do the first sign-in on a network nobody else is on, such as QEMU's NAT or a separate
VLAN with its own DHCP server, and change the host's passwords before the unit joins a shared LAN.
On the host, Settings > Passwords has Admin Password and User Password. `admin` signs in to the
web UI and to SFTP on port 22022, and so does `user`. Each change applies to both.

As on stock, a VCP's `admin` password can't be changed in the web UI: the VCP's web UI has no
Passwords page, and the host's Virtual Controllers pages have no password field. The VCP's web
API changes it, and the host's Reset to Factory Settings for that VCP puts it back to `extron`
(see [DEPLOY.md](DEPLOY.md#after-it-boots)). Keep the unit on a trusted or isolated network.

`root` logs in on the VM's console with the host serial (tested). The Passwords page doesn't
change root's password, and SSH doesn't take it. Limit who can open the console in your
hypervisor, or log in there once as root and run `passwd`; the new password lasts across reboots.
`vm/run-vca-lan.sh` gives the VM no console to log in at, only its QEMU monitor on 127.0.0.1 (see
[DEPLOY.md](DEPLOY.md#after-it-boots)).

The serial console doesn't print the serial. `vca-proxmox.sh` prints the host serial when it pins
the identity. Without Toolbelt, power the VM off after its first boot (under `run-vca-lan.sh`,
with `system_powerdown` on its monitor) and read the serials from its disk:

```bash
guestfish --ro -a <disk> run : mount-ro /dev/sda1 / : cat /opt/extron_config/vca_config.json
```

If your libguestfs uses another backend, run `export LIBGUESTFS_BACKEND=direct` first, as for
pinning. `unitser` is the host serial. `mac_pool.json`, in the same folder, pairs each VCP's serial
with its MAC in `container_array`. The IDs on the host's Virtual Controllers page follow a
different order, so match a VCP by the serial or MAC that discovery reports for it, or by its MAC
in your DHCP server's leases.

Nothing listens on port 2222, and SSH on port 22 accepts keys only. No key is installed for it.

## Checking that it worked

After the first boot of a clone:

- Device discovery shows a 7-character host serial that isn't `0000000`, and a different serial
  for each VCP.
- `admin` with that host serial signs in to the host's web UI.
- On the LAN, in your DHCP server's leases for example, the VCP MACs start with `00:05:A6` and the
  host's MAC is the VM's NIC MAC.
- A second clone shows different serials and VCP MACs.

## The 1.0.0 image

The 1.0.0 image (`vca-portable-1.02.qcow2`) used the SysV hook and generator in `firstboot/`. It gave
the host and every VCP a locally administered `02:` MAC, which can't match any Extron device's. It
set root's password to the serial for a root shell on port 2222, and it left the admin web UI
factory-fresh, with no password set.
