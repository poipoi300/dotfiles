# phone-nx809j

Device-specific module for the **REDMAGIC 11 Pro (`NX809J`, Snapdragon 8 Elite Gen 5 / `kaanapali`)**
running mainline Linux + Arch Linux ARM alongside Android via `gbl_root_canoe` Superfastboot BDS.

## Hardware bring-up details

- **Kernel tree**: Xlie-Electronic-Customs `linux` `7.3-rc4` with the 4 NX809J review patches
  (`nx809j.dtb`) and `EFI_STUB` + `DRM_SIMPLEDRM` + `FB_EFI` + `USB_CONFIGFS` enabled.
- **Boot artifact**: ARM64 UEFI Unified Kernel Image (`.efi`) built via `ukify` with
  `linuxaa64.efi.stub`, wrapped in an Android boot v4 header (`header_version=4`, kernel offset
  `0x1000`) for `gbl_root_canoe` `fastboot boot`, or launched directly from `ENTRIES.CFG` on
  `persist`.
- **USB gadget**: `nx809j-usb-gadget.service` binds ConfigFS CDC-ECM (`172.16.42.1/24`) and
  CDC-ACM (`/dev/ttyGS0`) so SSH/serial recovery stays available over USB-C during bring-up.
