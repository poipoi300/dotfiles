"""Unit tests for home/.local/bin/revelator-io24.

Exercises the XMOS GetP/SetP protocol encoding/decoding, USB sequence resync
and timeout escalation, atomic state persistence, bidirectional front-knob <->
Channel 1 gain synchronization (including mid-turn races, settle window, and
simultaneous hardware toggles), daemon IPC/debounce/reconnect, CLI error paths,
and public dotfiles privacy hygiene using in-memory emulators.

Run from the repo root:
    python3 -I -B -m unittest discover -s modules/audio/test
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

MODULE_DIR = Path(__file__).resolve().parent.parent
SCRIPT = MODULE_DIR / "home/.local/bin/revelator-io24"


def _load_module():
    loader = importlib.machinery.SourceFileLoader("revelator_io24", str(SCRIPT))
    spec = importlib.util.spec_from_loader("revelator_io24", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["revelator_io24"] = mod
    loader.exec_module(mod)
    return mod


rev = _load_module()


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class FakeRevelatorTransport:
    """In-memory emulator of Revelator IO 24 Interface 5 GetP/SetP registers."""

    def __init__(self) -> None:
        self.connected = True
        # Cold boot state: Ch1 and Ch2 Fat Channel bypass bits (bits 5 and 6) both clear.
        self.flags = 0x0181
        self.monitor_blend = 1.0
        self.phones_vol = 1.0
        self.main_vol = 0.0
        self.ch1_gain_db = 0.0
        self.ch2_gain_db = 0.0
        self.phantom_mask = 0x0000
        self.sent_bodies: list[bytes] = []
        self.on_set_gain: object = None
        self.fail_open: Exception | None = None
        self.fail_transact: Exception | None = None

    def open(self) -> None:
        if self.fail_open is not None:
            raise self.fail_open
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def _build_jast_reply(self, seq: int = 1) -> bytes:
        hdr = struct.pack("<HBBI", 240, 0x01, 0x81, seq) + b"ylpRlppA" + struct.pack("<I", 0) + b"tSaJ" + struct.pack("<I", 0xDC)
        slots = [b"\x00\x00\x00\x00"] * 53
        slots[44] = struct.pack("<I", self.flags)
        slots[45] = struct.pack("<f", self.monitor_blend)
        slots[46] = struct.pack("<f", self.phones_vol)
        slots[47] = struct.pack("<f", self.main_vol)
        slots[48] = struct.pack("<f", self.ch1_gain_db)
        slots[49] = struct.pack("<f", self.ch2_gain_db)
        slots[52] = struct.pack("<I", self.phantom_mask)
        return hdr + b"".join(slots)

    def transact(self, body: bytes) -> bytes:
        if self.fail_transact is not None:
            raise self.fail_transact
        if not self.connected:
            raise rev.TransportError("disconnected")
        self.sent_bodies.append(body)
        op = body[0:4]
        if op == b"PteG" and body[12:16] == b"tSaJ":
            return self._build_jast_reply()
        if op == b"PteS":
            target = body[4:8]
            tag = body[12:16]
            if target == b"lppA" and tag == b"araP":
                _plen, ch, pid, fval = struct.unpack_from("<IIIf", body, 16)
                if pid == 1:
                    self.monitor_blend = fval
                elif pid == 2:
                    self.phones_vol = fval
                elif pid == 10:
                    self.main_vol = fval
                elif pid == 3:
                    if ch == 0:
                        self.ch1_gain_db = fval
                        if callable(self.on_set_gain):
                            self.on_set_gain(fval)
                    elif ch == 1:
                        self.ch2_gain_db = fval
                elif pid == 4:
                    bit = rev.FLAG_CH1_FAT_BYPASS if ch == 0 else rev.FLAG_CH2_FAT_BYPASS
                    if fval == 0.0:
                        self.flags |= bit
                    else:
                        self.flags &= ~bit
            elif target == b"lppA" and tag == b"iraP":
                _plen, ch, pid, ival = struct.unpack_from("<IIII", body, 16)
                if pid == 0:
                    mask = rev.PHANTOM_CH1_MASK if ch == 0 else rev.PHANTOM_CH2_MASK
                    if ival:
                        self.phantom_mask |= mask
                    else:
                        self.phantom_mask &= ~mask
            return struct.pack("<HBBI", 8, 0x01, 0x81, 1)
        raise AssertionError(f"unexpected body: {body[:24]!r}")


class ProtocolTests(unittest.TestCase):
    def test_frame_and_jast_roundtrip(self) -> None:
        query = rev.build_jast_query()
        pkt = rev.frame_packet(7, query)
        length, b2, b3, seq = struct.unpack_from("<HBBI", pkt, 0)
        self.assertEqual(length, len(pkt))
        self.assertEqual((b2, b3, seq), (0x01, 0x01, 7))
        self.assertEqual(length, 240)

        fake = FakeRevelatorTransport()
        fake.flags = 0x01E1
        fake.monitor_blend = 0.75
        fake.phones_vol = 0.5
        fake.main_vol = 0.6
        fake.ch1_gain_db = 36.0
        fake.ch2_gain_db = 0.0
        fake.phantom_mask = 0x0001
        snap = rev.parse_jast_reply(fake.transact(query))
        self.assertAlmostEqual(snap.ch1_gain_db, 36.0, places=4)
        self.assertAlmostEqual(snap.main_vol, 0.6, places=4)
        self.assertAlmostEqual(snap.phones_vol, 0.5, places=4)
        self.assertTrue(snap.ch1_phantom)
        self.assertFalse(snap.ch2_phantom)
        self.assertTrue(snap.ch1_fat_bypass)
        self.assertTrue(snap.ch2_fat_bypass)

    def test_parse_jast_rejects_bad_and_non_finite_replies(self) -> None:
        with self.assertRaises(rev.ProtocolError):
            rev.parse_jast_reply(b"\x00" * 40)
        bad_tag = bytearray(240)
        bad_tag[20:24] = b"NOPE"
        with self.assertRaises(rev.ProtocolError):
            rev.parse_jast_reply(bytes(bad_tag))

        fake = FakeRevelatorTransport()
        fake.phones_vol = float("nan")
        with self.assertRaises(rev.ProtocolError):
            rev.parse_jast_reply(fake._build_jast_reply())

        fake.phones_vol = float("inf")
        with self.assertRaises(rev.ProtocolError):
            rev.parse_jast_reply(fake._build_jast_reply())

    def test_validation_and_conversions(self) -> None:
        self.assertEqual(rev.gain_to_knob(0.0), 0.0)
        self.assertEqual(rev.gain_to_knob(36.0), 0.6)
        self.assertEqual(rev.gain_to_knob(60.0), 1.0)
        self.assertEqual(rev.knob_to_gain(0.5), 30.0)
        self.assertEqual(rev.knob_to_gain(1.5), 60.0)
        self.assertEqual(rev.knob_to_gain(-0.2), 0.0)
        with self.assertRaises(ValueError):
            rev.clamp(float("nan"), 0.0, 60.0)
        with self.assertRaises(ValueError):
            rev.build_set_mic_gain(2, 10.0)


class UsbTransportTests(unittest.TestCase):
    def test_seq_wrap_resync_and_timeout_escalation(self) -> None:
        class FakeUSBError(Exception):
            pass

        class FakeUSBTimeoutError(FakeUSBError):
            pass

        class FakeUsbCore:
            USBError = FakeUSBError
            USBTimeoutError = FakeUSBTimeoutError

        class FakeUsbUtil:
            @staticmethod
            def release_interface(_dev, _intf) -> None:
                pass

            @staticmethod
            def dispose_resources(_dev) -> None:
                pass

        class FakeRawDev:
            def __init__(self) -> None:
                self.written: list[bytes] = []
                self.read_queue: list[bytes | Exception] = []

            def write(self, _ep: int, data: bytes, timeout: int = 0) -> int:
                self.written.append(bytes(data))
                return len(data)

            def read(self, _ep: int, _size: int, timeout: int = 0) -> bytes:
                if timeout <= 10:
                    raise FakeUSBTimeoutError("drain")
                item = self.read_queue.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

            def set_interface_altsetting(self, **_kwargs) -> None:
                pass

        transport = rev.UsbRevelatorTransport()
        raw_dev = FakeRawDev()
        transport._dev = raw_dev

        with mock.patch.object(rev, "_import_pyusb", return_value=(FakeUsbCore, FakeUsbUtil)):
            # 8-bit sequence wrap 255 -> 1 and stale-packet resync.
            transport._seq = 0xFF
            raw_dev.read_queue = [
                struct.pack("<HBBI", 8, 0x01, 0x81, 42),  # stale reply
                struct.pack("<HBBI", 8, 0x01, 0x81, 0xFF),  # matching 8-bit reply
            ]
            r1 = transport.transact(b"TEST")
            self.assertEqual(r1[4], 0xFF)
            self.assertEqual(transport._seq, 1)

            # Matching reply on wrapped seq=1.
            raw_dev.read_queue = [struct.pack("<HBBI", 8, 0x01, 0x81, 1)]
            r2 = transport.transact(b"TEST")
            self.assertEqual(r2[4], 1)

            # Two transient timeouts raise ProtocolError while staying connected; 3rd closes transport.
            raw_dev.read_queue = [
                FakeUSBTimeoutError("t1"),
                FakeUSBTimeoutError("t2"),
                FakeUSBTimeoutError("t3"),
            ]
            with self.assertRaises(rev.ProtocolError):
                transport.transact(b"TEST")
            self.assertTrue(transport.connected)
            with self.assertRaises(rev.ProtocolError):
                transport.transact(b"TEST")
            self.assertTrue(transport.connected)
            with self.assertRaises(rev.TransportError):
                transport.transact(b"TEST")
            self.assertFalse(transport.connected)

    def test_lagging_reply_escalates_and_closes_transport(self) -> None:
        class FakeUSBError(Exception):
            pass

        class FakeUSBTimeoutError(FakeUSBError):
            pass

        class FakeUsbCore:
            USBError = FakeUSBError
            USBTimeoutError = FakeUSBTimeoutError

        class FakeUsbUtil:
            @staticmethod
            def release_interface(_dev, _intf) -> None:
                pass

            @staticmethod
            def dispose_resources(_dev) -> None:
                pass

        class LaggingDev:
            """Emulates a device whose replies lag one request behind (H1 regression)."""

            def __init__(self) -> None:
                self.pending_seq: int | None = None
                self.served_lag_for_call = False

            def write(self, _ep: int, data: bytes, timeout: int = 0) -> int:
                self.served_lag_for_call = False
                self.last_written = data[4]
                return len(data)

            def read(self, _ep: int, _size: int, timeout: int = 0) -> bytes:
                # Ignore short drain reads (timeout <= 10ms) so the lag persists across calls.
                if timeout <= 10:
                    raise FakeUSBTimeoutError("drain")
                if not self.served_lag_for_call:
                    self.served_lag_for_call = True
                    prev = 99 if self.pending_seq is None else self.pending_seq
                    self.pending_seq = self.last_written
                    return struct.pack("<HBBI", 8, 0x01, 0x81, prev)
                raise FakeUSBTimeoutError("lag timeout")

            def set_interface_altsetting(self, **_kwargs) -> None:
                pass

        transport = rev.UsbRevelatorTransport()
        transport._dev = LaggingDev()
        with mock.patch.object(rev, "_import_pyusb", return_value=(FakeUsbCore, FakeUsbUtil)):
            # Must escalate to TransportError + close by the 3rd consecutive lagging call.
            for _ in range(rev.MAX_CONSECUTIVE_FAILURES - 1):
                with self.assertRaises(rev.ProtocolError):
                    transport.transact(b"TEST")
                self.assertTrue(transport.connected)
            with self.assertRaises(rev.TransportError):
                transport.transact(b"TEST")
            self.assertFalse(transport.connected)


class StatePersistenceTests(unittest.TestCase):
    def test_atomic_save_load_and_corrupt_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            st = rev.DeviceState(ch1_gain_db=42.5, ch1_phantom=True, ch1_fat_bypass=True)
            rev.save_state_atomic(p, st)
            loaded = rev.load_saved_state(p)
            self.assertEqual(loaded, st)
            self.assertEqual(list(Path(td).iterdir()), [p])

            p.write_text("{not json", encoding="utf-8")
            self.assertIsNone(rev.load_saved_state(p))

            with self.assertRaises(ValueError):
                rev.DeviceState.from_dict({"ch1_gain_db": True})


class ControllerSyncTests(unittest.TestCase):
    def test_apply_restores_after_power_loss_and_supports_fat_unbypass(self) -> None:
        fake = FakeRevelatorTransport()
        saved = rev.DeviceState(ch1_gain_db=36.0, ch1_phantom=True, ch1_fat_bypass=True, ch2_gain_db=0.0, ch2_phantom=False, ch2_fat_bypass=True)
        ctrl = rev.RevelatorController(fake, saved)
        snap = ctrl.apply_full_state()

        self.assertAlmostEqual(snap.ch1_gain_db, 36.0, places=3)
        self.assertTrue(snap.ch1_phantom)
        self.assertFalse(snap.ch2_phantom)
        self.assertTrue(snap.ch1_fat_bypass)
        self.assertTrue(snap.ch2_fat_bypass)
        self.assertAlmostEqual(snap.main_vol, 0.6, places=3)
        self.assertAlmostEqual(snap.phones_vol, 0.6, places=3)

        # Un-bypassing Fat Channel via parameter 4 cleanly clears the bypass flag.
        snap_on = ctrl.apply_full_state(rev.DeviceState(ch1_gain_db=36.0, ch1_phantom=True, ch1_fat_bypass=False))
        self.assertFalse(snap_on.ch1_fat_bypass)

        # Repeated polls with no user input produce zero writes and no oscillation.
        fake.sent_bodies.clear()
        for _ in range(5):
            _, changed = ctrl.poll_and_sync()
            self.assertFalse(changed)
        self.assertTrue(all(b.startswith(b"PteG") for b in fake.sent_bodies))

    def test_main_knob_turn_updates_gain_without_rewriting_main(self) -> None:
        fake = FakeRevelatorTransport()
        ctrl = rev.RevelatorController(fake, rev.DeviceState(ch1_gain_db=36.0))
        ctrl.apply_full_state()
        fake.sent_bodies.clear()

        fake.main_vol = 0.75
        snap, changed = ctrl.poll_and_sync()
        self.assertTrue(changed)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 45.0, places=1)
        self.assertAlmostEqual(snap.ch1_gain_db, 45.0, places=1)
        self.assertAlmostEqual(snap.phones_vol, 0.75, places=3)

        main_writes = [
            b for b in fake.sent_bodies
            if b.startswith(b"PteSlppA") and b[12:16] == b"araP" and struct.unpack_from("<I", b, 24)[0] == 10
        ]
        self.assertEqual(main_writes, [])

        _, changed2 = ctrl.poll_and_sync()
        self.assertFalse(changed2)

        # Hardware mute/below-zero sentinel (-1.0) clamps cleanly to 0.0 dB without oscillating.
        fake.main_vol = -1.0
        snap_mute, changed_mute = ctrl.poll_and_sync()
        self.assertTrue(changed_mute)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 0.0, places=1)
        self.assertAlmostEqual(snap_mute.phones_vol, 0.0, places=3)
        _, changed_mute2 = ctrl.poll_and_sync()
        self.assertFalse(changed_mute2)

        # Turning back up restores gain normally.
        fake.main_vol = 0.60
        _, changed_up = ctrl.poll_and_sync()
        self.assertTrue(changed_up)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 36.0, places=1)

    def test_phones_knob_turn_updates_gain_and_mirrors_main(self) -> None:
        fake = FakeRevelatorTransport()
        ctrl = rev.RevelatorController(fake, rev.DeviceState(ch1_gain_db=36.0))
        ctrl.apply_full_state()

        fake.phones_vol = 0.50
        snap, changed = ctrl.poll_and_sync()
        self.assertTrue(changed)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 30.0, places=1)
        self.assertAlmostEqual(snap.main_vol, 0.50, places=3)

        _, changed2 = ctrl.poll_and_sync()
        self.assertFalse(changed2)

    def test_mid_turn_knob_movement_is_not_dropped(self) -> None:
        fake = FakeRevelatorTransport()
        ctrl = rev.RevelatorController(fake, rev.DeviceState(ch1_gain_db=30.0))
        ctrl.apply_full_state()

        moved = [False]

        def bump_knob(_g: float) -> None:
            if not moved[0]:
                moved[0] = True
                fake.main_vol = 0.65

        fake.on_set_gain = bump_knob
        fake.main_vol = 0.55
        _, changed1 = ctrl.poll_and_sync()
        self.assertTrue(changed1)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 33.0, places=1)

        _, changed2 = ctrl.poll_and_sync()
        self.assertTrue(changed2)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 39.0, places=1)

        _, changed3 = ctrl.poll_and_sync()
        self.assertFalse(changed3)

    def test_firmware_gain_ramping_does_not_oscillate_back_to_knob(self) -> None:
        clock = FakeClock(100.0)
        fake = FakeRevelatorTransport()
        ctrl = rev.RevelatorController(fake, rev.DeviceState(ch1_gain_db=30.0), clock=clock)
        ctrl.apply_full_state()

        # Simulate firmware ramping partway (30 -> 39) on write, then finishing (39 -> 45) on next poll.
        def slow_ramp(target: float) -> None:
            fake.ch1_gain_db = 39.0 if target == 45.0 else target

        fake.on_set_gain = slow_ramp
        fake.main_vol = 0.75
        ctrl.poll_and_sync()
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 45.0, places=1)

        fake.sent_bodies.clear()
        clock.advance(0.1)
        fake.ch1_gain_db = 45.0  # finishes ramping to written value
        _, changed = ctrl.poll_and_sync()
        self.assertFalse(changed)
        # Must NOT write main_vol back as if this were a native gain turn.
        self.assertTrue(all(b.startswith(b"PteG") for b in fake.sent_bodies))

    def test_native_ch1_gain_turn_mirrors_both_knobs(self) -> None:
        clock = FakeClock(100.0)
        fake = FakeRevelatorTransport()
        ctrl = rev.RevelatorController(fake, rev.DeviceState(ch1_gain_db=36.0), clock=clock)
        ctrl.apply_full_state()
        clock.advance(1.0)

        fake.ch1_gain_db = 24.0
        snap, changed = ctrl.poll_and_sync()
        self.assertTrue(changed)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 24.0, places=1)
        self.assertAlmostEqual(snap.main_vol, 0.40, places=3)
        self.assertAlmostEqual(snap.phones_vol, 0.40, places=3)

        _, changed2 = ctrl.poll_and_sync()
        self.assertFalse(changed2)

    def test_simultaneous_knob_and_phantom_toggle_both_preserved(self) -> None:
        fake = FakeRevelatorTransport()
        ctrl = rev.RevelatorController(fake, rev.DeviceState(ch1_gain_db=36.0, ch1_phantom=True, ch1_fat_bypass=True))
        ctrl.apply_full_state()

        # Both main_vol and +48V change within the same poll interval.
        fake.main_vol = 0.50
        fake.phantom_mask &= ~rev.PHANTOM_CH1_MASK
        _, changed = ctrl.poll_and_sync()
        self.assertTrue(changed)
        self.assertAlmostEqual(ctrl.state.ch1_gain_db, 30.0, places=1)
        self.assertFalse(ctrl.state.ch1_phantom)


class DaemonAndCliTests(unittest.TestCase):
    def test_daemon_debounce_disconnect_reconnect_and_apply_flush(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "state.json"
            clock = FakeClock(10.0)
            fake = FakeRevelatorTransport()
            fake.connected = False
            daemon = rev.RevelatorDaemon(fake, st_path, clock=clock)

            self.assertTrue(daemon.try_connect())
            self.assertTrue(st_path.exists())
            self.assertEqual(rev.load_saved_state(st_path).ch1_gain_db, rev.DEFAULT_CH1_GAIN_DB)

            # Knob turn marks dirty but does not write before debounce window.
            fake.main_vol = 0.70
            daemon.step()
            self.assertAlmostEqual(daemon.controller.state.ch1_gain_db, 42.0, places=1)
            self.assertIsNotNone(daemon.dirty_since)
            self.assertEqual(rev.load_saved_state(st_path).ch1_gain_db, rev.DEFAULT_CH1_GAIN_DB)

            # IPC `apply` before debounce elapses must flush dirty knob change first (not discard it).
            resp = daemon.handle_ipc_request({"cmd": "apply"})
            self.assertTrue(resp["ok"])
            self.assertAlmostEqual(rev.load_saved_state(st_path).ch1_gain_db, 42.0, places=1)
            self.assertIsNone(daemon.dirty_since)

            # Another knob turn followed by debounce expiry saves cleanly.
            clock.advance(0.1)
            fake.main_vol = 0.50
            daemon.step()
            clock.advance(0.6)
            daemon.step()
            self.assertAlmostEqual(rev.load_saved_state(st_path).ch1_gain_db, 30.0, places=1)

            # Knob turn then sudden USB disconnect flushes pending state and reconnects cleanly.
            clock.advance(0.1)
            fake.main_vol = 0.65
            daemon.step()
            self.assertIsNotNone(daemon.dirty_since)

            fake.fail_transact = rev.TransportError("unplugged")
            daemon.step()
            self.assertFalse(fake.connected)
            self.assertAlmostEqual(rev.load_saved_state(st_path).ch1_gain_db, 39.0, places=1)

            # Simulate device returning after power cycle (all registers reset to 0).
            fake.fail_transact = None
            fake.ch1_gain_db = 0.0
            fake.phantom_mask = 0
            fake.flags = 0x0181
            clock.advance(rev.RECONNECT_INTERVAL_S + 0.1)
            daemon.step()
            self.assertTrue(fake.connected)
            self.assertAlmostEqual(fake.ch1_gain_db, 39.0, places=1)
            self.assertEqual(fake.phantom_mask, rev.PHANTOM_CH1_MASK)

    def test_daemon_survives_save_oserror_and_deduplicates_connect_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "state.json"
            clock = FakeClock(10.0)
            fake = FakeRevelatorTransport()
            fake.connected = False
            fake.fail_open = rev.TransportError("Access denied")
            daemon = rev.RevelatorDaemon(fake, st_path, clock=clock)

            with self.assertLogs("revelator-io24", level="WARNING") as cm:
                self.assertFalse(daemon.try_connect())
                self.assertFalse(daemon.try_connect())
            self.assertEqual(len(cm.output), 1)

            # Recover connection, then fail save_state_atomic once without crashing daemon.
            fake.fail_open = None
            self.assertTrue(daemon.try_connect())
            fake.main_vol = 0.75
            daemon.step()
            clock.advance(rev.SAVE_DEBOUNCE_S + 0.1)
            with mock.patch.object(rev, "save_state_atomic", side_effect=OSError("disk full")):
                daemon.step()
            self.assertIsNotNone(daemon.dirty_since)
            clock.advance(rev.SAVE_RETRY_INTERVAL_S + 0.1)
            daemon.step()
            self.assertIsNone(daemon.dirty_since)
            self.assertAlmostEqual(rev.load_saved_state(st_path).ch1_gain_db, 45.0, places=1)

    def test_daemon_reconnects_after_repeated_protocol_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "state.json"
            clock = FakeClock(10.0)
            fake = FakeRevelatorTransport()
            fake.connected = False
            daemon = rev.RevelatorDaemon(fake, st_path, clock=clock)
            self.assertTrue(daemon.try_connect())

            fake.fail_transact = rev.ProtocolError("bad reply")
            with self.assertLogs("revelator-io24", level="WARNING") as cm:
                for _ in range(rev.MAX_PROTOCOL_ERRORS - 1):
                    daemon.step()
                    self.assertTrue(fake.connected)
                daemon.step()
                self.assertFalse(fake.connected)
            # Transient warning rate-limited to 1, plus 1 reconnect-close warning.
            self.assertEqual(len(cm.output), 2)

            # Reconnects cleanly after backoff.
            fake.fail_transact = None
            clock.advance(rev.RECONNECT_INTERVAL_S + 0.1)
            daemon.step()
            self.assertTrue(fake.connected)

    def test_ipc_socket_lock_permissions_and_daemon_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "state.json"
            sock_p = Path(td) / "revelator.sock"
            fake = FakeRevelatorTransport()
            daemon = rev.RevelatorDaemon(fake, st_path)
            daemon.try_connect()

            srv, lock_fh = rev._bind_ipc_socket(sock_p)
            try:
                self.assertEqual(stat.S_IMODE(sock_p.stat().st_mode), 0o600)
                with self.assertRaises(rev.AlreadyRunningError):
                    rev._bind_ipc_socket(sock_p)

                def serve(count: int) -> None:
                    srv.setblocking(True)
                    for _ in range(count):
                        conn, _ = srv.accept()
                        daemon.handle_ipc_connection(conn)

                t = threading.Thread(target=serve, args=(4,), daemon=True)
                t.start()

                # Empty client disconnect must not break subsequent IPC requests.
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.connect(str(sock_p))
                probe.close()

                r_status = rev._ipc_request(sock_p, {"cmd": "status"})
                self.assertTrue(r_status["ok"])
                self.assertTrue(r_status["connected"])

                r_set = rev._ipc_request(sock_p, {"cmd": "set", "updates": {"ch1_gain_db": 42.0}})
                self.assertTrue(r_set["ok"])
                self.assertEqual(r_set["live"]["ch1_gain_db"], 42.0)

                r_bad = rev._ipc_request(sock_p, {"cmd": "bogus"})
                self.assertFalse(r_bad["ok"])
                t.join(timeout=2)
            finally:
                srv.close()
                lock_fh.close()

            # After lock release, stale socket is cleaned up cleanly.
            srv2, lock_fh2 = rev._bind_ipc_socket(sock_p)
            srv2.close()
            lock_fh2.close()

    def test_cli_validation_and_json_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {
                **os.environ,
                "XDG_STATE_HOME": td,
                "XDG_RUNTIME_DIR": td,
            }
            with mock.patch.dict(os.environ, env, clear=True):
                # Reject empty set, NaN, and out-of-range gain in argparse.
                for bad_argv in (["set"], ["set", "--gain-db", "nan"], ["set", "--gain-db", "100"], ["set", "--gain-db", "-5"]):
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx:
                            rev.main(bad_argv)
                        self.assertEqual(ctx.exception.code, 2)

                # Direct fallback on stale socket + clean JSON error on TransportError.
                stale = Path(td) / "revelator-io24.sock"
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.bind(str(stale))
                s.close()

                buf = io.StringIO()
                with mock.patch.object(rev.UsbRevelatorTransport, "open", side_effect=rev.TransportError("Access denied")):
                    with contextlib.redirect_stdout(buf):
                        rc = rev.main(["status"])
                self.assertEqual(rc, 1)
                payload = json.loads(buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertIn("Access denied", payload["error"])

                # Second daemon invocation with held lock exits with EXIT_CONFIG_ERROR (78).
                with mock.patch.object(rev, "_import_pyusb", return_value=(object(), object())):
                    srv, lock_fh = rev._bind_ipc_socket(stale)
                    try:
                        with self.assertLogs("revelator-io24", level="ERROR"):
                            rc_dup = rev.main(["daemon"])
                        self.assertEqual(rc_dup, rev.EXIT_CONFIG_ERROR)
                    finally:
                        srv.close()
                        lock_fh.close()

    def test_no_private_identifiers_in_public_audio_files(self) -> None:
        files = [
            SCRIPT,
            Path(__file__).resolve(),
            MODULE_DIR / "home/.config/systemd/user/revelator-io24.service",
            MODULE_DIR / "system/etc/udev/rules.d/60-presonus-revelator-io24.rules",
            MODULE_DIR / "module.toml",
            MODULE_DIR / "README.md",
        ]
        patterns = (
            re.compile(r"/home/[A-Za-z0-9_.-]+"),
            re.compile(r"Revelator_IO_24_[A-Za-z0-9]{6,}"),
        )
        for f in files:
            text = f.read_text(encoding="utf-8")
            for pat in patterns:
                self.assertIsNone(pat.search(text), f"Matched {pat.pattern!r} in {f}")


if __name__ == "__main__":
    unittest.main()
