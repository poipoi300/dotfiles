# phone-base

Portable Arch Linux ARM base module for phones (`profiles/phone.toml`).

## What it provides

- **Networking & DNS without static-IP workarounds**: NetworkManager + `iwd` +
  `systemd-resolved` (`Cache=yes`, `DNSOverTLS=opportunistic`). Set custom DNS
  on any DHCP Wi-Fi network with:
  ```sh
  nmcli connection modify "<ssid>" ipv4.dns "1.1.1.1 9.9.9.9" ipv4.ignore-auto-dns yes
  ```
- **Bluetooth audio without OS volume-limiting**: PipeWire + WirePlumber with
  `bluez5.enable-hw-volume = false` so the handset sends unattenuated audio and
  the Bluetooth device owns volume control.
- **Sync & VPN**: `wireguard-tools` and `syncthing` (`syncthing.service` user
  unit). Private WireGuard configs and Syncthing keys stay out of git.
- **SSH access**: `sshd` hardened to key-only authentication.

## Pairing with a handset

Enable the portable profile plus the device-specific hardware module:

```sh
arcus on phone
arcus on phone-nx809j
```
