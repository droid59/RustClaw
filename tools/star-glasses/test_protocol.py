"""Offline tests for protocol.py. Run: python -m unittest test_protocol.py"""

import unittest
from datetime import datetime

import protocol as P


def reply(command_id: int, payload: bytes) -> bytes:
    body = bytes([command_id]) + payload
    return P.SOF_GLASSES_TO_APP + (len(body) + 1).to_bytes(2, "big") + body + bytes([P.checksum(command_id, payload)])


def file_frame(command_id: int, payload: bytes) -> bytes:
    return P.FILE_SOF + (len(payload) + 2).to_bytes(2, "big") + bytes([command_id]) + payload + b"\x00" + P.FILE_FOOTER


class FrameTests(unittest.TestCase):
    def test_build_battery_query(self):
        # SOF, len=0x0003 (cmd + 1 payload + crc), cmd 0x17, payload 0x00, crc 0x17
        self.assertEqual(P.build_frame(P.GET_BATTERY, [0]), bytes.fromhex("ab55 0003 17 00 17"))

    def test_build_no_payload(self):
        self.assertEqual(P.build_frame(P.CUSTOMER_PID_VID), bytes.fromhex("ab55 0002 64 64"))

    def test_checksum_wraps(self):
        self.assertEqual(P.build_frame(0x95, [0xFF])[-1], (0x95 + 0xFF) & 0xFF)

    def test_parse_documented_battery_reply(self):
        # Example from the upstream project: 25%, charging. Their doc example omits the checksum,
        # so build it properly here.
        frame = P.parse_frame(reply(P.GET_BATTERY, bytes([0x02, 0x05, 0x01])))
        self.assertEqual(frame.command_id, P.GET_BATTERY)
        self.assertEqual(P.decode_battery(frame.payload), (25, True))

    def test_parse_observed_capacity_reply(self):
        # Captured on real hardware: AC 55 00 04 16 00 01 17
        frame = P.parse_frame(bytes.fromhex("ac55000416000117"))
        self.assertEqual(frame.command_id, P.GET_CAPACITY)
        self.assertEqual(P.decode_big_endian(frame.payload), 1)

    def test_parse_rejects_bad_checksum_and_sof(self):
        self.assertIsNone(P.parse_frame(bytes.fromhex("ac55000416000118")))
        self.assertIsNone(P.parse_frame(bytes.fromhex("ab55000416000117")))

    def test_time_payload(self):
        self.assertEqual(P.time_payload(datetime(2026, 12, 2, 13, 4, 5)), bytes([26, 12, 2, 13, 4, 5]))

    def test_decoders(self):
        self.assertEqual(P.decode_device_info(bytes([1, 2, 3, 4, 5, 6, 7])),
                         {"bt": "1.2.3", "isp": "4.5.6", "device": "7"})
        caps = P.decode_capabilities((1 | 1 << 7).to_bytes(4, "big"))
        self.assertTrue(caps["live"] and caps["aiWakeWord"])
        self.assertFalse(caps["wearDetection"])
        self.assertEqual(P.decode_action_sync(bytes([1, 0, 0, 0, 0, 0, 0, 0, 1, 0])), ["photo", "worn"])
        self.assertEqual(P.decode_ssid(b"E09-5DD9\x00\x00"), "E09-5DD9")


class PhotoTests(unittest.TestCase):
    JPEG = b"\xff\xd8" + bytes(range(256)) * 6 + b"\xff\xd9"

    def _feed(self, chunks, announced):
        asm = P.PhotoAssembler()
        asm.feed(P.parse_file_frame(file_frame(P.PHOTO_START, b"\x00\x00" + announced.to_bytes(2, "big"))))
        for offset, data in chunks:
            asm.feed(P.parse_file_frame(file_frame(P.PHOTO_TRANS, offset.to_bytes(4, "big") + data)))
        asm.feed(P.parse_file_frame(file_frame(P.PHOTO_END, b"")))
        return asm

    def _chunks(self, data, size=500):
        return [(i, data[i:i + size]) for i in range(0, len(data), size)]

    def test_in_order(self):
        asm = self._feed(self._chunks(self.JPEG), len(self.JPEG))
        self.assertTrue(asm.done)
        self.assertEqual(asm.image(), self.JPEG)

    def test_out_of_order_and_resent(self):
        chunks = self._chunks(self.JPEG)
        asm = self._feed([chunks[1], chunks[0], chunks[1]] + chunks[2:], len(self.JPEG))
        self.assertEqual(asm.image(), self.JPEG)

    def test_duplicated_block_with_shifted_offsets(self):
        # Hardware quirk: chunk 1 is re-sent and the declared offsets keep advancing.
        raw = self._chunks(self.JPEG)
        stream = [raw[0][1], raw[1][1], raw[1][1]] + [d for _, d in raw[2:]]
        offset, shifted = 0, []
        for data in stream:
            shifted.append((offset, data))
            offset += len(data)
        asm = self._feed(shifted, len(self.JPEG))
        self.assertEqual(asm.image(), self.JPEG)


class OggTests(unittest.TestCase):
    def test_ogg_structure(self):
        packets = [bytes([0x08 << 3]) + b"\x00" * 40] * 3  # config 8 = SILK WB 10ms? -> uses table
        data = P.build_ogg_opus(packets)
        self.assertEqual(data.count(b"OggS"), 5)
        self.assertIn(b"OpusHead", data)
        self.assertIn(b"OpusTags", data)

    def test_crc_known_value(self):
        # CRC-32/MPEG-2-style (no reflection, init 0) used by Ogg: "123456789" -> 0x89A1897F
        self.assertEqual(P._ogg_crc(b"123456789"), 0x89A1897F)


if __name__ == "__main__":
    unittest.main()
