import struct
import json
import os
import unittest
from unittest.mock import patch

from m231pro.hardware.m231 import (
    M231FrameDecoder,
    decode_telemetry_frame,
    encode_command,
    legacy_panel_data_frames,
    legacy_panel_init_frame,
    motion_frames,
)
from usb_machine_emulator.driver_transport import (
    DriverStatus,
    IOCTL_M231_GET_STATUS,
    IOCTL_M231_PLUG_IN,
    IOCTL_M231_PLUG_OUT,
    IOCTL_M231_PULL_TX,
    IOCTL_M231_PUSH_RX,
    decode_driver_status,
)
from usb_machine_emulator.control import MachinePanelController
from usb_machine_emulator.audit import audit
from usb_machine_emulator.protocol import (
    CommandDecoder,
    LEGACY_PAYLOAD_SIZES,
    MachineModel,
    VIRTUAL_FORCE_ZERO_STATUS,
    VIRTUAL_POSITION_ZERO_STATUS,
    for_m223_usb,
    legacy_identify_reply,
    telemetry_frame,
    virtual_session_reset_frame,
    virtual_zero_frame,
)
from usb_machine_emulator import shared_transport
from usb_machine_emulator.shared_transport import PhysicalAndSharedTransport


class UsbMachineProtocolTests(unittest.TestCase):
    def test_specimen_contact_survives_native_session_reset_and_return(self):
        from m231pro.core.simulation import traction_pin_template, traction_spring_template
        from usb_machine_emulator.run import specimen_model

        self.assertEqual(MachineModel(), specimen_model("compressao"))
        for program in (traction_pin_template(), traction_spring_template()):
            with self.subTest(specimen=program.specimen_type):
                model = specimen_model(program.specimen_type)
                model.reset_session()
                model.set_speed(60)
                model.step(1)
                self.assertAlmostEqual(program.traction_stiffness_kn_mm, model.force_kn)
                model.set_speed(-60)
                model.step(1)
                self.assertEqual((0, 0), (model.load_counts, model.encoder_counts))

    def test_all_testpro_write_codes_fragmented_and_concatenated(self):
        sizes = {
            4: "A0X<=>?@AB", 8: "12345678YZ[\\]^_" + chr(96),
            16: ":F", 32: "GHIJ", 36: "9a", 68: "C",
        }
        expected = {char: size for size, codes in sizes.items() for char in codes}
        self.assertEqual(expected, LEGACY_PAYLOAD_SIZES)
        stream = b"".join(encode_command(ord(c), bytes(range(n))) for c, n in expected.items())
        decoder = CommandDecoder()
        frames = []
        for offset in range(0, len(stream), 11):
            frames.extend(decoder.feed_frames(stream[offset:offset + 11]))
        self.assertEqual([(c, bytes(range(n))) for c, n in expected.items()],
                         [(f.channel, f.payload) for f in frames])
        self.assertEqual((0, 0), (decoder.rejected, decoder.pending_bytes))

    def test_testpro_position_is_fourth_word_and_does_not_depend_on_fifth(self):
        raw = struct.pack("<iiiiiBBBBI", 1, 2, 3, -456, 789, 0, 0, 0, 2, 84)
        wire = encode_command(127, raw)
        decoder = M231FrameDecoder(m223_layout=True)
        self.assertEqual([], decoder.feed(wire[:18]))
        sample, = decoder.feed(wire[18:])
        self.assertEqual((-456, 789, 2), (sample.encoder_counts, sample.auxiliary_counts,
                                         sample.limit_state))
        self.assertEqual(789, decode_telemetry_frame(wire).encoder_counts)
        local = telemetry_frame(load_counts=1, position_analog_counts=2, extensometer_counts=3,
                                auxiliary_counts=789, encoder_counts=-456, limit_state=2)
        self.assertEqual(wire, for_m223_usb(local))
        self.assertEqual(-456, decode_telemetry_frame(encode_command(127, raw[:-4]),
                                                     m223_layout=True).encoder_counts)

    def test_testpro_checksum_during_manual_compression_and_standstill(self):
        model = MachineModel()
        idle = for_m223_usb(model.frame())
        self.assertEqual(encode_command(127, bytes(28)), idle)
        model.set_speed(-120)
        model.step(1.0)
        wire = for_m223_usb(model.frame())
        # 3250 contagens de carga e +200 enviados para indicar descida. Checksum 0x86.
        raw = struct.pack("<iiiiiBBBBI", 3250, 0, 0, 200, 0, 0, 0, 0, 0, 0x86)
        self.assertEqual(encode_command(127, raw), wire)
        old_wire = wire[:31] + idle[31:]
        events = [json.dumps(dict(event=event, hex=data.hex())) for event, data in (
            ("host", b"".join(motion_frames(0))), ("queued", idle),
            ("queued", wire), ("queued", old_wire),
        )]
        report = audit(events)
        self.assertEqual(2, report["telemetry"])
        self.assertEqual({"checksum": 1}, report["errors"])

    def test_machine_model_does_not_impose_a_100_mm_travel_limit(self):
        model = MachineModel()
        model.set_speed(-100)

        model.step(120)
        telemetry = decode_telemetry_frame(model.frame())

        self.assertEqual(-200, model.position_mm)
        self.assertEqual(-200, model.encoder_position_mm)
        self.assertEqual(0, telemetry.limit_state)
        self.assertEqual(20_000, telemetry.encoder_counts)

    def test_invalid_target_and_truncated_profile_cannot_trigger_motion_or_zero(self):
        decoder = CommandDecoder()
        invalid = (
            encode_command(ord("7"), struct.pack("<fi", float("nan"), 100)),
            encode_command(ord("F"), b"abcd"),
            bytes.fromhex("37808080808080808080ff0d"),
            bytes.fromhex("3000000000000d"),
            encode_command(ord("C"), bytes(64)),
        )
        self.assertEqual([("0", 0.0)], decoder.feed(b"".join(invalid) + motion_frames(0)[0]))
        self.assertEqual(len(invalid), decoder.rejected)

    def test_audit_rejects_corruption_missing_mirror_and_incomplete_tail(self):
        def row(event, data):
            return json.dumps(dict(event=event, hex=data.hex()))

        frame = telemetry_frame(load_counts=5, encoder_counts=0)
        start, mirror = motion_frames(-100)
        events = [row("queued", frame), row("host", start[:4]), row("host", start[4:] + mirror)]
        self.assertEqual({}, audit(events)["errors"])
        broken = frame[:5] + b"\xff" + frame[6:]
        report = audit(events + [row("queued", broken), row("host", start + b"G")])
        self.assertEqual({"telemetry": 1, "missing_mirror": 1, "truncated_bytes": 1},
                         report["errors"])

    def test_physical_usb_enumeration_is_enabled_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            transport = PhysicalAndSharedTransport()

        self.assertTrue(transport._physical_enabled)

    def test_physical_open_resets_stale_driver_session(self):
        class FakeChannel:
            def __init__(self):
                self.calls = []

            def open(self):
                self.calls.append("open")

            def close(self):
                self.calls.append("close")

            def plug_in(self):
                self.calls.append("plug_in")

            def plug_out(self):
                self.calls.append("plug_out")

        shared = FakeChannel()
        physical = FakeChannel()
        transport = PhysicalAndSharedTransport.__new__(PhysicalAndSharedTransport)
        transport._shared = shared
        transport._physical = physical
        transport._physical_available = False
        transport._physical_enabled = True

        transport.open()

        self.assertEqual(["open", "plug_out", "plug_in"], physical.calls)

    def test_driver_status_accepts_v1_and_v2_contracts(self):
        v1 = decode_driver_status(struct.pack("<IIII", 1, 1, 37, 0))
        v2 = decode_driver_status(struct.pack("<IIIII", 2, 1, 0, 6, 12))
        v3 = decode_driver_status(struct.pack("<IIIIII", 3, 1, 0, 6, 12, 7))

        self.assertTrue(v1.plugged_in)
        self.assertEqual(v1.host_read_count, 0)
        self.assertEqual(v2.host_read_count, 12)
        self.assertEqual(v2.host_write_count, 0)
        self.assertEqual(v3.host_write_count, 7)

    def test_virtual_telemetry_is_consumed_by_physical_backend_codec(self):
        frame = telemetry_frame(load_counts=123456, encoder_counts=-4321)
        decoded = decode_telemetry_frame(frame)
        self.assertEqual(decoded.load_counts, 123456)
        self.assertEqual(decoded.encoder_counts, -4321)
        self.assertEqual(len(frame), 37)

    def test_decoder_accepts_fragmented_physical_speed_commands(self):
        first, second = motion_frames(12.5)
        decoder = CommandDecoder()
        self.assertEqual(decoder.feed(first[:3]), [])
        commands = decoder.feed(first[3:] + second)
        self.assertEqual([name for name, _speed in commands], ["0", "X"])
        self.assertAlmostEqual(commands[0][1], 12.5)
        self.assertAlmostEqual(commands[1][1], 12.5)

    def test_decoder_accepts_virtual_zero_commands(self):
        decoder = CommandDecoder()

        commands = decoder.feed(virtual_zero_frame("position") + virtual_zero_frame("force"))

        self.assertEqual([("P", 0.0), ("F", 0.0)], commands)

    def test_decoder_accepts_virtual_session_reset_command(self):
        decoder = CommandDecoder()

        self.assertEqual([("R", 0.0)], decoder.feed(virtual_session_reset_frame()))

    def test_decoder_preserves_legacy_panel_initialization_and_bitmap_payloads(self):
        bitmap = bytes(range(256)) * 4
        frames = (legacy_panel_init_frame(3), *legacy_panel_data_frames(bitmap))
        commands = CommandDecoder().feed_frames(b"".join(frames[:3]))

        self.assertEqual(["H", "I", "J"], [command.channel for command in commands])
        self.assertEqual(3, commands[0].payload[7])
        self.assertEqual(bitmap[:32], commands[1].payload)
        self.assertEqual(bitmap[32:64], commands[2].payload)

    def test_panel_reconstructs_the_complete_legacy_display_bitmap(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver)
        controller.start(now=1.0)
        bitmap = bytes(range(256)) * 4
        frames = (legacy_panel_init_frame(3), *legacy_panel_data_frames(bitmap))
        driver.host_writes(b"".join(frames))

        snapshot = controller.tick(now=1.1)

        self.assertEqual("PRONTO", snapshot.legacy_panel_state)
        self.assertEqual(1024, snapshot.legacy_panel_bytes)
        self.assertEqual(3, snapshot.legacy_panel_meter_id)
        self.assertEqual(bitmap, controller.legacy_panel_bitmap)
        self.assertEqual(0, controller.legacy_panel_reject_count)

    def test_machine_model_moves_and_generates_load_after_contact(self):
        model = MachineModel(contact_position_mm=0.5, stiffness_kn_mm=2.0)
        model.apply_command("X", 60.0)
        model.step(1.0)
        self.assertAlmostEqual(model.position_mm, 1.0)
        self.assertAlmostEqual(model.force_kn, 1.0)
        decoded = decode_telemetry_frame(model.frame())
        self.assertEqual(decoded.encoder_counts, -100)
        self.assertEqual(decoded.load_counts, 65000)

    def test_default_machine_compression_is_reported_as_downward_encoder_motion(self):
        model = MachineModel(stiffness_kn_mm=2.0)
        model.apply_command("0", -120.0)
        model.step(1.0)

        self.assertAlmostEqual(-2.0, model.position_mm)
        self.assertAlmostEqual(2.0, model.force_kn)
        decoded = decode_telemetry_frame(model.frame())
        self.assertEqual(200, decoded.encoder_counts)
        self.assertEqual(130000, decoded.load_counts)

    def test_zero_position_rebases_display_without_erasing_preload(self):
        model = MachineModel(stiffness_kn_mm=1.0)
        model.set_speed(-120.0)
        model.step(1.0)
        force_before_zero = model.force_kn

        model.zero_position()
        frame = decode_telemetry_frame(model.frame())

        self.assertAlmostEqual(0.0, model.position_mm)
        self.assertAlmostEqual(force_before_zero, model.force_kn)
        self.assertEqual(200, frame.encoder_counts)

    def test_zero_position_stops_manual_motion_without_resetting_encoder(self):
        model = MachineModel()
        model.set_speed(60.0)
        model.step(2.0)

        model.zero_position()
        model.step(2.0)

        self.assertEqual(0.0, model.position_mm)
        self.assertEqual(0.0, model.speed_mm_min)
        self.assertEqual(-200, decode_telemetry_frame(model.frame()).encoder_counts)

    def test_reopened_emulator_discards_position_load_and_manual_speed(self):
        model = MachineModel()
        model.set_speed(60.0)
        model.step(4.0)
        model.force_kn = 2.5

        model.reset_session()

        self.assertEqual(0.0, model.position_mm)
        self.assertEqual(0.0, model.encoder_position_mm)
        self.assertEqual(0.0, model.force_kn)
        self.assertEqual(0.0, model.speed_mm_min)

    def test_panel_applies_software_virtual_zeros_to_machine_model(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver, synchronization_timeout_s=10.0)
        controller.start(now=2.0)
        controller.tick(now=2.05)
        driver.host_reads_telemetry()
        controller.tick(now=2.1)
        controller.model.position_mm = 4.0
        controller.model.force_kn = 2.0
        driver.host_writes(virtual_zero_frame("position") + virtual_zero_frame("force"))

        snapshot = controller.tick(now=2.2)

        self.assertEqual(0.0, snapshot.position_mm)
        self.assertEqual(0.0, snapshot.force_kn)

    def test_new_software_session_resets_running_virtual_machine_state(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver)
        controller.start(now=1.0)
        controller.model.position_mm = 9.71
        controller.model.encoder_position_mm = 9.71
        controller.model.force_kn = 0.435
        controller.model.set_speed(120.0)
        driver.host_writes(virtual_session_reset_frame())

        snapshot = controller.tick(now=1.1)

        self.assertEqual(0.0, snapshot.position_mm)
        self.assertEqual(0.0, snapshot.force_kn)
        self.assertEqual(0.0, snapshot.speed_mm_min)
        self.assertEqual(0.0, controller.model.encoder_position_mm)

    def test_zero_commands_publish_one_shot_telemetry_markers(self):
        model = MachineModel()
        model.position_mm = -8.2
        model.encoder_position_mm = -8.2
        model.zero_position()

        zero_frame = decode_telemetry_frame(model.frame())
        next_frame = decode_telemetry_frame(model.frame())

        self.assertEqual(VIRTUAL_POSITION_ZERO_STATUS, zero_frame.status_1)
        self.assertEqual(0, next_frame.status_1)

    def test_driver_ioctl_contract_is_stable_and_unique(self):
        values = {
            IOCTL_M231_PLUG_IN,
            IOCTL_M231_PLUG_OUT,
            IOCTL_M231_PUSH_RX,
            IOCTL_M231_PULL_TX,
            IOCTL_M231_GET_STATUS,
        }
        self.assertEqual(len(values), 5)
        self.assertEqual(IOCTL_M231_PLUG_IN, 0x22E000)
        self.assertEqual(struct.calcsize("P"), 8)


class FakePanelDriver:
    def __init__(self) -> None:
        self.opened = False
        self.plugged_in = False
        self.host_bytes = bytearray()
        self.frames: list[bytes] = []
        self.host_read_count = 0
        self.host_write_count = 0

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def plug_in(self) -> None:
        self.plugged_in = True

    def plug_out(self) -> None:
        self.plugged_in = False

    def pull_host_bytes(self, maximum: int = 4096) -> bytes:
        result = bytes(self.host_bytes[:maximum])
        del self.host_bytes[:maximum]
        return result

    def push_machine_bytes(self, payload: bytes) -> None:
        self.frames.append(payload)

    def push_machine_reply(self, payload: bytes) -> None:
        if len(self.frames) == 1 and len(self.frames[0]) == 37 and self.frames[0][0] == 0x7F:
            self.frames.clear()
        self.frames.append(payload)

    def status_info(self) -> DriverStatus:
        return DriverStatus(
            3,
            self.plugged_in,
            sum(len(frame) for frame in self.frames),
            len(self.host_bytes),
            self.host_read_count,
            self.host_write_count,
        )

    def host_reads_telemetry(self) -> bytes:
        frame = self.frames.pop(0)
        self.host_read_count += 1
        return frame

    def host_writes(self, payload: bytes) -> None:
        self.host_bytes.extend(payload)
        self.host_write_count += 1


class MachinePanelControllerTests(unittest.TestCase):
    def test_testpro_identification_handshake_is_answered(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1.0)
        request = bytes.fromhex("41 ec 95 b0 b8 8a 0d")

        driver.host_writes(request)
        panel.tick(now=1.1)

        self.assertEqual(1, panel.command_counts["A"])
        self.assertEqual(legacy_identify_reply(bytes.fromhex("6c 95 30 b8")), driver.frames[-1])
        panel.close()

    def test_handshake_reply_replaces_unread_telemetry(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1.0)
        panel.tick(now=1.01)
        self.assertEqual(37, driver.status_info().rx_bytes_queued)

        driver.host_writes(bytes.fromhex("41 ec 95 b0 b8 8a 0d"))
        panel.tick(now=1.02)

        expected = legacy_identify_reply(bytes.fromhex("6c 95 30 b8"))
        self.assertEqual([expected], driver.frames)
        panel.close()

    def test_force_target_and_mirror_stop_at_contact_without_overshoot(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver, synchronization_timeout_s=10)
        panel.start(now=1)
        panel.tick(now=1.1)
        driver.host_reads_telemetry()
        target = struct.pack("<fi", -120, 3250)
        driver.host_writes(encode_command(56, target) + encode_command(96, target))
        snapshot = panel.tick(now=3.1)
        self.assertEqual((-2.0, 0.0), (snapshot.position_mm, snapshot.speed_mm_min))
        self.assertEqual(3250, decode_telemetry_frame(driver.host_reads_telemetry()).load_counts)
        release = struct.pack("<fi", 120, 0)
        driver.host_writes(encode_command(55, release) + encode_command(95, release))
        snapshot = panel.tick(now=4.1)
        self.assertEqual((-1.0, 0.0, 0.0), (snapshot.position_mm, snapshot.force_kn,
                                          snapshot.speed_mm_min))

    def test_captured_zero_target_cancels_jog_without_rebasing_load(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1)
        panel.tick(now=1.1)
        driver.host_reads_telemetry()
        driver.host_writes(b"".join(motion_frames(-120)))
        moving = panel.tick(now=2.1)
        self.assertGreater(moving.force_kn, 0)
        driver.host_writes(bytes.fromhex("37808080808080808080800d5f808080808080808080800d"))
        stopped = panel.tick(now=2.2)
        self.assertEqual(0, stopped.speed_mm_min)
        self.assertEqual(moving.force_kn, stopped.force_kn)

    def test_masks_and_block_requests_are_observed_without_fake_data(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1)
        driver.host_writes(bytes.fromhex("40ff818080810d") + encode_command(66, bytes.fromhex("7e0808f3")))
        panel.tick(now=1.1)
        self.assertEqual({"@": 1, "B": 1}, panel.observed_only)
        self.assertEqual(127, driver.host_reads_telemetry()[0])
        self.assertEqual(0, panel.decoder.rejected)

    def _loaded_compress_panel(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1.0)
        panel.model.encoder_position_mm = -50.0176
        panel.model.step(0)
        panel.tick(now=1.01)
        driver.host_reads_telemetry()
        return driver, panel

    @staticmethod
    def _display(force, position, moving=0):
        text = f"{force:<8}{position:<8} 100    ".encode("ascii")
        return encode_command(ord("G"), text + bytes(7) + bytes([moving]))

    def test_testpro_masks_after_stop_do_not_tare_the_machine(self):
        driver, panel = self._loaded_compress_panel()
        for now, value in ((1.103, 257), (2.661, 4), (4.882, 268)):
            driver.host_writes(encode_command(ord("@"), struct.pack("<i", value)))
            snapshot = panel.tick(now=now)
            self.assertGreater(snapshot.force_kn, 2)
            self.assertAlmostEqual(snapshot.position_mm, -50.0176)
            self.assertEqual(0, decode_telemetry_frame(driver.host_reads_telemetry()).status_1)
        self.assertEqual({"@": 3}, panel.observed_only)

    def test_repeated_display_prefix_recovers_only_matching_complete_g(self):
        decoder = CommandDecoder()
        display = self._display("2,144", "43,536", moving=1)
        self.assertEqual([], decoder.feed_frames(display[:7]))
        recovered = decoder.feed_frames(display)
        self.assertEqual(["G"], [cmd.channel for cmd in recovered])
        self.assertEqual(0, decoder.rejected)
        self.assertEqual([], decoder.feed_frames(display[:7] + self._display("0", "0")))
        self.assertEqual(1, decoder.rejected)

    def test_testpro_display_zeroes_each_axis_without_double_tare_on_usb(self):
        driver, panel = self._loaded_compress_panel()
        # TESTPro, 16:38:50.916, 16:38:52.460 e 16:38:53.991.
        driver.host_writes(self._display("2,482", "50,018"))
        before = panel.tick(now=1.1)
        raw = driver.host_reads_telemetry()
        self.assertGreater(decode_telemetry_frame(raw).load_counts, 0)
        self.assertNotEqual(0, decode_telemetry_frame(raw).encoder_counts)

        driver.host_writes(self._display("1,600", "0,0000"))
        position = panel.tick(now=2.644)
        self.assertEqual(0.0, position.position_mm)
        self.assertEqual(before.force_kn, position.force_kn)
        self.assertEqual(raw, driver.host_reads_telemetry())

        driver.host_writes(self._display("0,000", "0,0000"))
        both = panel.tick(now=4.175)
        self.assertEqual((0.0, 0.0), (both.position_mm, both.force_kn))
        self.assertEqual(raw, driver.host_reads_telemetry())
        driver.host_writes(self._display("-0,022", "0,0000"))
        self.assertEqual(0.0, panel.tick(now=5.7).force_kn)
        driver.host_reads_telemetry()
        driver.host_writes(b"".join(motion_frames(-60.0)))
        moved = panel.tick(now=6.7)
        self.assertAlmostEqual(-1.0, moved.position_mm)
        self.assertAlmostEqual(0.05, moved.force_kn)
        self.assertEqual(0, panel.decoder.rejected)

    def test_testpro_force_only_and_session_reset(self):
        driver, panel = self._loaded_compress_panel()
        driver.host_writes(self._display("0,022", "52,221") + self._display("0,000", "52,221"))
        force = panel.tick(now=1.1)
        self.assertEqual(0.0, force.force_kn)
        self.assertAlmostEqual(-50.0176, force.position_mm)
        driver.host_writes(self._display("0,000", "0,0000") + virtual_session_reset_frame())
        reset = panel.tick(now=1.2)
        self.assertEqual((0, 0), (reset.position_mm, reset.force_kn))

    def test_startup_motion_and_invalid_display_cannot_rebase_measurements(self):
        driver, panel = self._loaded_compress_panel()
        zero = self._display("0,000", "0,0000")
        loaded = self._display("2,482", "50,018")
        for data in (zero, loaded + self._display("0", "0", moving=1),
                     loaded + self._display("NaN", "0"), loaded + b"".join(motion_frames(60.0)) + zero):
            driver.host_writes(data)
            snapshot = panel.tick(now=1.2)
            self.assertAlmostEqual(-50.0176, snapshot.position_mm)
            self.assertGreater(snapshot.force_kn, 2)

    def test_explicit_zeros_clear_previous_display_references(self):
        driver, panel = self._loaded_compress_panel()
        driver.host_writes(self._display("2,482", "50,018") + self._display("0", "0"))
        panel.tick(now=1.1)
        driver.host_reads_telemetry()
        driver.host_writes(virtual_zero_frame("position") + virtual_zero_frame("force"))
        snapshot = panel.tick(now=1.2)
        self.assertEqual((0, 0), (snapshot.position_mm, snapshot.force_kn))
        raw = decode_telemetry_frame(driver.host_reads_telemetry())
        self.assertEqual((0, 0), (raw.encoder_counts, raw.load_counts))
        self.assertEqual(VIRTUAL_FORCE_ZERO_STATUS | VIRTUAL_POSITION_ZERO_STATUS, raw.status_1)

    @unittest.skipUnless(os.name == "nt", "Transporte D2XX do Windows")
    def test_second_server_cannot_clear_existing_d2xx_session(self):
        name = f"Local\\M231Test-{os.getpid()}"
        with patch.object(shared_transport, "MAPPING_NAME", name), patch.object(
            shared_transport, "MUTEX_NAME", name + "Mutex"
        ):
            second = shared_transport.SharedD2xxTransport()
            with shared_transport.SharedD2xxTransport() as first:
                first.push_machine_bytes(b"original")
                with self.assertRaisesRegex(OSError, "em uso"):
                    second.open()
                self.assertEqual(8, first.status_info().rx_bytes_queued)
                self.assertTrue(first.status_info().plugged_in)
            with second:
                self.assertEqual(0, second.status_info().rx_bytes_queued)

    def test_compress_exchange_preserves_order_and_resumes_telemetry(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1.0)
        panel.tick(now=1.01)
        identify = bytes.fromhex("41dfb0959d840d")
        profile = bytes.fromhex("46d7ffd9c78a81bb83988384c9c2d183f4bac9dc820d")
        driver.host_writes(identify[:3])
        panel.tick(now=1.02)
        driver.host_writes(identify[3:] + profile)
        with patch.object(panel.model, "zero_force") as zero:
            panel.tick(now=1.03)
            zero.assert_not_called()
        self.assertEqual(driver.host_reads_telemetry().hex(), "41bff1fbde8d0d")
        panel.tick(now=1.04)
        self.assertEqual(
            driver.host_reads_telemetry().hex(),
            "4697d9f8b9839af8d6b481ab89e7c583bc9af8d6830d",
        )
        panel.tick(now=1.05)
        self.assertEqual(len(driver.host_reads_telemetry()), 37)

    def test_testpro_reopen_reads_one_identification_and_one_profile_without_retry(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1)
        panel.tick(now=1.01)
        driver.host_reads_telemetry()
        self.assertTrue(panel.tick(now=1.02).synchronized)
        self.assertFalse(panel.tick(now=4.88).synchronized)

        # TESTPro, 19:21:25. A leitura normal só começa com 34 bytes na fila.
        now = 5.0
        for request, reply in (
            ("41c29abfb78b0d", "41a2dbd1f4820d"),
            ("46c3ebcdd385b995faa680c089adf683a0979192870d",
             "4697d9f8b9839af8d6b481ab89e7c583bc9af8d6830d"),
        ):
            driver.host_writes(bytes.fromhex(request))
            for _ in range(5):
                now += 0.02
                panel.tick(now=now)
            self.assertGreaterEqual(driver.status_info().rx_bytes_queued, 34)
            self.assertEqual([bytes.fromhex(reply), panel.model.frame()], driver.frames)
            driver.host_reads_telemetry()
            driver.host_reads_telemetry()
        self.assertTrue(panel.tick(now=now + 0.02).synchronized)
        self.assertEqual([panel.model.frame()], driver.frames)
        panel.close()

    def test_testpro_each_profile_stays_readable_and_display_preserves_mode(self):
        for mode in range(256):
            with self.subTest(mode=mode):
                driver = FakePanelDriver()
                panel = MachinePanelController(driver)
                panel.start(now=1)
                panel.tick(now=1.01)
                driver.host_reads_telemetry()
                request = bytes([mode ^ 0x7D, 0, 0, 0xEF]) + bytes(12)
                driver.host_writes(encode_command(ord("F"), request))
                panel.tick(now=1.02)
                panel.tick(now=1.03)
                self.assertEqual(59, driver.status_info().rx_bytes_queued)
                reply = driver.host_reads_telemetry()
                profile = (0x2300 + mode if mode else 10) ^ 0x3978FA95
                expected = struct.pack("<I", profile) + bytes.fromhex("9a785634ab896745bc9a7856")
                self.assertEqual(encode_command(ord("F"), expected), reply)
                driver.host_reads_telemetry()
                driver.host_writes(legacy_panel_init_frame(8) + self._display("1", "2"))
                snapshot = panel.tick(now=1.04)
                self.assertTrue(snapshot.synchronized)
                self.assertTrue(panel.testpro_active)
                self.assertEqual(mode == 2, panel.model.testpro_compress)
                panel.tick(now=4.1)
                self.assertFalse(panel.testpro_active)
                panel.close()

    def test_testpro_switch_profile_in_same_session_preserves_all_replies(self):
        driver, panel = self._loaded_compress_panel()
        compress = bytes.fromhex("46c3ebcdd385b995faa680c089adf683a0979192870d")
        driver.host_writes(compress + self._display("2", "50") + self._display("0", "0"))
        self.assertEqual(0, panel.tick(now=1.1).position_mm)
        driver.host_reads_telemetry()
        identify = bytes.fromhex("41c29abfb78b0d")
        other = encode_command(ord("F"), bytes.fromhex("7c0000ef") + bytes(12))
        driver.host_writes(identify * 2 + other)
        snapshot = panel.tick(now=1.2)
        self.assertEqual([7, 7, 22], list(map(len, driver.frames)))
        self.assertEqual([b"A", b"A", b"F"], [frame[:1] for frame in driver.frames])
        self.assertEqual(36, panel.tick(now=1.3).queued_telemetry_bytes)
        self.assertTrue(snapshot.synchronized)
        self.assertTrue(panel.testpro_active)
        self.assertFalse(panel.model.testpro_compress)
        self.assertEqual("", snapshot.legacy_panel_text)
        self.assertAlmostEqual(-50.0176, snapshot.position_mm)
        panel.close()

    def test_compress_panel_text_and_motion_match_capture(self):
        driver = FakePanelDriver()
        panel = MachinePanelController(driver)
        panel.start(now=1.0)
        panel.tick(now=1.01)
        driver.host_reads_telemetry()
        display = bytes.fromhex(
            "47a0a0b0a080a0a0a0a080b0acb0b080b0b0a0a080a0b1b0b080a0a0a0a080808080808080808080800d"
        )
        motion = bytes.fromhex("30808096c3840d58808096c3840d")
        self.assertEqual(motion, b"".join(motion_frames(300.0)))
        driver.host_writes(display + motion)
        snapshot = panel.tick(now=1.02)
        self.assertEqual("TEXTO", snapshot.legacy_panel_state)
        self.assertEqual("  0     0,0000   100", snapshot.legacy_panel_text)
        self.assertEqual(300.0, snapshot.speed_mm_min)

    def test_malformed_identification_is_ignored(self):
        decoder = CommandDecoder()
        self.assertEqual([], decoder.feed(bytes.fromhex("41dfb0959dff0d4101020304050d")))

    def test_panel_telemetry_does_not_sync_itself(self):
        class SelfReportingPanelDriver(FakePanelDriver):
            def push_machine_bytes(self, payload: bytes) -> None:
                super().push_machine_bytes(payload)
                self.host_write_count += 1

        driver = SelfReportingPanelDriver()
        controller = MachinePanelController(driver)
        controller.start(now=8.0)

        waiting = controller.tick(now=8.1)

        self.assertFalse(waiting.synchronized)

    def test_stale_host_counters_do_not_sync_a_new_panel_session(self):
        driver = FakePanelDriver()
        driver.host_read_count = 12
        driver.host_write_count = 7
        controller = MachinePanelController(driver, synchronization_timeout_s=1.0)

        controller.start(now=9.0)
        waiting = controller.tick(now=9.1)

        self.assertFalse(waiting.synchronized)

    def test_values_and_manual_control_stay_locked_until_host_reads_telemetry(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver, synchronization_timeout_s=1.0)
        controller.start(now=10.0)

        waiting = controller.tick(now=10.1)
        self.assertFalse(waiting.synchronized)
        with self.assertRaisesRegex(RuntimeError, "Controle bloqueado"):
            controller.manual_jog(1, 60.0, now=10.1)

        driver.host_reads_telemetry()
        synchronized = controller.tick(now=10.2)
        self.assertTrue(synchronized.synchronized)
        controller.manual_jog(1, 60.0, now=10.2)
        moving = controller.tick(now=10.7)
        self.assertAlmostEqual(moving.position_mm, 0.5)
        self.assertEqual(moving.command_source, "PAINEL MANUAL")

    def test_lost_synchronization_stops_manual_motion_and_locks_panel(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver, synchronization_timeout_s=0.5)
        controller.start(now=20.0)
        controller.tick(now=20.1)
        driver.host_reads_telemetry()
        controller.tick(now=20.2)
        controller.manual_jog(-1, 120.0, now=20.2)

        stale = controller.tick(now=20.8)

        self.assertFalse(stale.synchronized)
        self.assertEqual(stale.speed_mm_min, 0.0)
        self.assertEqual(stale.command_source, "BLOQUEIO DE SEGURANCA")

    def test_software_command_alone_cannot_synchronize_the_emulator(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver)
        controller.start(now=30.0)
        driver.host_writes(b"".join(motion_frames(25.0)))

        snapshot = controller.tick(now=30.1)

        self.assertFalse(snapshot.synchronized)
        self.assertEqual(snapshot.speed_mm_min, 0.0)
        self.assertEqual(snapshot.command_source, "BLOQUEIO DE SEGURANCA")

    def test_waiting_for_either_software_does_not_build_a_stale_frame_backlog(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver)
        controller.start(now=40.0)

        for index in range(100):
            controller.tick(now=40.0 + index * 0.02)

        self.assertEqual(len(driver.frames), 1)
        self.assertEqual(driver.status_info().rx_bytes_queued, 37)

    def test_same_emulator_accepts_successive_m231pro_sessions(self):
        driver = FakePanelDriver()
        controller = MachinePanelController(driver, synchronization_timeout_s=0.5)
        controller.start(now=50.0)
        controller.tick(now=50.1)

        # Primeira sessao: um cliente consome telemetria.
        driver.host_reads_telemetry()
        self.assertTrue(controller.tick(now=50.2).synchronized)
        self.assertFalse(controller.tick(now=50.8).synchronized)

        # Segunda sessao: o M231Pro abre depois e envia os dois canais 0/X.
        driver.host_reads_telemetry()
        driver.host_writes(b"".join(motion_frames(15.0)))
        snapshot = controller.tick(now=50.9)

        self.assertTrue(snapshot.synchronized)
        self.assertEqual(snapshot.speed_mm_min, 15.0)
        self.assertEqual(snapshot.compatibility_text, "M231Pro")

    def test_dual_transport_refills_only_the_interface_consumed_by_its_client(self):
        shared = FakePanelDriver()
        physical = FakePanelDriver()
        shared.open()
        physical.open()
        shared.plug_in()
        physical.plug_in()
        shared.frames.append(b"shared-old")
        physical.frames.append(b"physical-old" * 4)
        transport = PhysicalAndSharedTransport.__new__(PhysicalAndSharedTransport)
        transport._shared = shared
        transport._physical = physical
        transport._physical_available = True

        shared.frames.clear()
        status = transport.status_info()
        self.assertEqual(status.rx_bytes_queued, 0)
        telemetry = telemetry_frame(load_counts=12, auxiliary_counts=789, encoder_counts=-456)
        transport.push_machine_bytes(telemetry)

        self.assertEqual(shared.frames, [for_m223_usb(telemetry)])
        self.assertEqual(physical.frames, [b"physical-old" * 4])


if __name__ == "__main__":
    unittest.main()
