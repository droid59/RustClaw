"""Pure protocol layer for the white-label "E09 / Eyevue"-family smart-glasses BLE protocol.

No I/O here: only frame building/parsing and payload decoding, so it can be unit-tested
without hardware.

Protocol source: independent BLE captures documented in
https://github.com/sctg-development/ai-smart-glasses-e09-reverse (MIT). Wire facts used below
were taken from that project's source code (BleProbe.swift), which is more precise than its
README in two places:
  * the length field is 2 bytes (big-endian), not 1;
  * the checksum is the sum of commandId + payload bytes (mod 256) -- the SOF and length bytes
    are NOT included.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# --- GATT -------------------------------------------------------------------------------------

SERVICE_UUID = "0000aa12-0000-1000-8000-00805f9b34fb"
CMD_WRITE_UUID = "0000aa13-0000-1000-8000-00805f9b34fb"   # app -> glasses (write with response)
CMD_NOTIFY_UUID = "0000aa14-0000-1000-8000-00805f9b34fb"  # glasses -> app (replies, events, mic audio)
PHOTO_NOTIFY_UUID = "0000aa15-0000-1000-8000-00805f9b34fb"  # glasses -> app (JPEG transfer)
BATTERY_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
# Service AE00/AE01/AE02 is the BT chipset vendor's OTA channel. This tool never touches it.

# --- Frame markers ----------------------------------------------------------------------------

SOF_APP_TO_GLASSES = bytes([0xAB, 0x55])
SOF_GLASSES_TO_APP = bytes([0xAC, 0x55])
FILE_SOF = bytes([0x52, 0x58])
FILE_FOOTER = bytes([0x58, 0x52])

# --- Command ids ------------------------------------------------------------------------------

VOICE_COMMAND = 0x06
GESTURE_SWIPE_FRONT = 0x07
GESTURE_SWIPE_BACK = 0x08
GESTURE_CLICK = 0x09
DEVICE_PHOTO_RECOGNITION = 0x0A
GESTURE_DOUBLE_CLICK = 0x10
GESTURE_TRIPLE_CLICK = 0x11
GET_CAPACITY = 0x16
GET_BATTERY = 0x17
TAKE_PHOTO = 0x22
RECORD_VIDEO_EVENT = 0x23
APP_RECEIVE_WIFI_INFO = 0x25
RECORD_AUDIO = 0x34
OPEN_WIFI = 0x39
APP_PULL_THUMBNAIL_COUNT = 0x40
APP_RECEIVE_THUMBNAIL_COUNT = 0x42
GESTURE_RECOVER = 0x43
FILE_DOWNLOAD_FINISH = 0x44
ACTION_SYNC = 0x45
APP_RECEIVE_VOICE_DATA = 0x46
APP_GET_DEVICE_STATUS = 0x48
APP_CANCEL_VOICE_RECOGNITION = 0x49
APP_CANCEL_AI_VOICE = 0x51
GET_DEVICE_INFO = 0x55
APP_STOP_VOICE_RECOGNITION = 0x56
APP_START_VOICE_RECOGNITION = 0x57
TIME = 0x59
CUSTOMER_PID_VID = 0x64
APP_LIVE = 0x67
GET_VOICE_ASSISTANT_STATUS = 0x71
SET_VOICE_ASSISTANT_STATUS = 0x72
GET_SUPPORT_FUNCTION = 0x95
WAKE_WORD_START = 0x97  # on the command channel
VOICE_STREAM_END = 0x99  # on the command channel

# File channel (AA15) ids -- same numbers, different meaning
PHOTO_START = 0x97
PHOTO_TRANS = 0x98
PHOTO_END = 0x99

# Parameters
PHOTO_STYLE_STORED = 0x30   # what the physical button / official app use (saved on the glasses)
PHOTO_STYLE_PREVIEW = 0x31  # "AI" style: low-res JPEG streamed over BLE
WIFI_MODE_AP = 0x30
WIFI_MODE_P2P = 0x31
WIFI_AP_PASSWORD = "12345678"  # hardcoded in firmware
WIFI_AP_HOST = "192.168.169.1"
DOWNLOAD_FINISH = 0x30
DOWNLOAD_FINISH_PARTIAL = 0x31
DOWNLOAD_CLEAR = 0x00      # tells the glasses to DELETE the imported media
DOWNLOAD_NOT_CLEAR = 0x01

GESTURE_ACTIONS = {
    0x30: "volume-down",
    0x31: "volume-up",
    0x32: "play-pause/answer/hangup",
    0x33: "previous-track",
    0x34: "next-track",
}
GESTURE_NAMES = {
    GESTURE_SWIPE_FRONT: "swipe-front",
    GESTURE_SWIPE_BACK: "swipe-back",
    GESTURE_CLICK: "click",
    GESTURE_DOUBLE_CLICK: "double-click",
    GESTURE_TRIPLE_CLICK: "triple-click",
}

COMMAND_NAMES = {v: k for k, v in globals().items() if k.isupper() and isinstance(v, int)
                 and not k.startswith(("PHOTO_", "WIFI_", "DOWNLOAD_", "GESTURE_ACTIONS"))
                 and k not in ("PHOTO_START", "PHOTO_TRANS", "PHOTO_END")}

CAPABILITY_BITS = [
    "live", "quickVolume", "photoWatermark", "wearDetectionDynamic", "wearDetection",
    "stabilizationDynamic", "stabilization", "aiWakeWord", "localOfflineVoice",
    "dynamicLanguageSwitch", "screenOrientationDynamic", "screenOrientation",
    "independentFactoryResetButton",
]

ACTION_SYNC_FLAGS = ["photo", "audio", "video", "volumeUp", "volumeDown", "nod", "shake",
                     "music", "worn", "import"]


# --- Command frames ---------------------------------------------------------------------------

def checksum(command_id: int, payload: bytes) -> int:
    return (command_id + sum(payload)) & 0xFF


def build_frame(command_id: int, payload: bytes | list[int] = b"") -> bytes:
    payload = bytes(payload)
    length = 1 + len(payload) + 1  # commandId + payload + checksum
    return (SOF_APP_TO_GLASSES + length.to_bytes(2, "big") + bytes([command_id]) + payload
            + bytes([checksum(command_id, payload)]))


@dataclass
class Frame:
    command_id: int
    payload: bytes

    @property
    def name(self) -> str:
        return COMMAND_NAMES.get(self.command_id, f"0x{self.command_id:02X}")


def parse_frame(data: bytes, sof: bytes = SOF_GLASSES_TO_APP) -> Frame | None:
    """Parse a command-channel frame. Returns None on bad SOF, short data or bad checksum."""
    if len(data) < 6 or data[:2] != sof:
        return None
    command_id = data[4]
    payload = bytes(data[5:-1])
    if data[-1] != checksum(command_id, payload):
        return None
    return Frame(command_id, payload)


def parse_file_frame(data: bytes) -> Frame | None:
    """Parse a photo-channel frame: [52 58][len:2][id][payload][crc][58 52]."""
    if len(data) < 8 or data[:2] != FILE_SOF:
        return None
    return Frame(data[4], bytes(data[5:-3]))


# --- Request helpers --------------------------------------------------------------------------

def time_payload(now: datetime | None = None) -> bytes:
    now = now or datetime.now()
    return bytes([now.year - 2000, now.month, now.day, now.hour, now.minute, now.second])


# --- Reply decoders ---------------------------------------------------------------------------

def decode_battery(payload: bytes) -> tuple[int, bool | None]:
    """BCD-ish: [tens, units, charging?]."""
    if len(payload) < 2:
        raise ValueError("battery payload too short")
    level = (payload[0] & 0x0F) * 10 + (payload[1] & 0x0F)
    charging = payload[2] == 1 if len(payload) >= 3 else None
    return level, charging


def decode_device_info(payload: bytes) -> dict:
    if len(payload) < 7:
        raise ValueError("device-info payload too short")
    return {
        "bt": ".".join(str(b) for b in payload[0:3]),
        "isp": ".".join(str(b) for b in payload[3:6]),
        "device": str(payload[6]),
    }


def decode_capabilities(payload: bytes) -> dict[str, bool]:
    if len(payload) < 4:
        raise ValueError("capability payload too short")
    mask = int.from_bytes(payload[:4], "big")
    return {name: bool(mask & (1 << bit)) for bit, name in enumerate(CAPABILITY_BITS)}


def decode_action_sync(payload: bytes) -> list[str]:
    return [name for i, name in enumerate(ACTION_SYNC_FLAGS) if i < len(payload) and payload[i] == 1]


def decode_ssid(payload: bytes) -> str:
    return payload.rstrip(b"\x00").decode("utf-8", errors="replace")


def decode_big_endian(payload: bytes) -> int:
    return int.from_bytes(payload, "big") if payload else 0


# --- Photo reassembly -------------------------------------------------------------------------

def jpeg_is_terminated(data: bytes) -> bool:
    return len(data) > 4 and data[:2] == b"\xff\xd8" and data.rstrip(b"\x00")[-2:] == b"\xff\xd9"


@dataclass
class PhotoAssembler:
    """Reassembles the AA15 JPEG stream (PHOTO_START / PHOTO_TRANS* / PHOTO_END).

    Handles the two hardware quirks found by the upstream project: chunks may be re-sent, and in
    ~25% of captures one chunk is duplicated while the declared offsets keep advancing, making the
    image exactly `announced + chunk` bytes long with a repeated block.
    """

    announced: int | None = None
    chunks: list[tuple[int, bytes]] = field(default_factory=list)
    done: bool = False

    def feed(self, frame: Frame) -> None:
        if frame.command_id == PHOTO_START:
            self.announced = int.from_bytes(frame.payload[2:4], "big") if len(frame.payload) >= 4 else None
            self.chunks = []
            self.done = False
        elif frame.command_id == PHOTO_TRANS and len(frame.payload) > 4:
            offset = int.from_bytes(frame.payload[:4], "big")
            self.chunks.append((offset, frame.payload[4:]))
        elif frame.command_id == PHOTO_END:
            self.done = True

    def image(self) -> bytes:
        buf = bytearray()
        for offset, data in self.chunks:
            end = offset + len(data)
            if len(buf) < end:
                buf.extend(b"\x00" * (end - len(buf)))
            buf[offset:end] = data
        result = bytes(buf)
        if self.announced and len(result) > self.announced:
            repaired = _drop_duplicate_block(b"".join(d for _, d in self.chunks), self.announced)
            if repaired is not None:
                return repaired
        return result


def _drop_duplicate_block(stream: bytes, announced: int) -> bytes | None:
    excess = len(stream) - announced
    if excess <= 0 or excess * 2 > len(stream):
        return None
    candidates = set()
    for pos in range(0, len(stream) - 2 * excess + 1):
        if stream[pos:pos + excess] == stream[pos + excess:pos + 2 * excess]:
            rebuilt = stream[:pos] + stream[pos + excess:]
            if len(rebuilt) == announced and jpeg_is_terminated(rebuilt):
                candidates.add(rebuilt)
    return candidates.pop() if len(candidates) == 1 else None


# --- Ogg Opus writer (for the live microphone stream) -----------------------------------------

_OPUS_FRAME_MS = [10, 20, 40, 60] * 3 + [10, 20] * 2 + [2.5, 5, 10, 20] * 4


def _opus_packet_samples_48k(packet: bytes) -> int:
    if not packet:
        return 0
    toc = packet[0]
    ms = _OPUS_FRAME_MS[toc >> 3]
    code = toc & 0x03
    if code == 0:
        count = 1
    elif code in (1, 2):
        count = 2
    else:
        count = packet[1] & 0x3F if len(packet) > 1 else 1
    return int(round(ms * count * 48))


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
            crc &= 0xFFFFFFFF
    return crc


def _ogg_page(packet: bytes, header_type: int, granule: int, serial: int, seq: int) -> bytes:
    segments = [255] * (len(packet) // 255) + [len(packet) % 255]
    header = (b"OggS" + bytes([0, header_type]) + granule.to_bytes(8, "little", signed=True)
              + serial.to_bytes(4, "little") + seq.to_bytes(4, "little") + b"\x00\x00\x00\x00"
              + bytes([len(segments)]) + bytes(segments))
    page = bytearray(header + packet)
    page[22:26] = _ogg_crc(bytes(page)).to_bytes(4, "little")
    return bytes(page)


def build_ogg_opus(packets: list[bytes], input_rate: int = 16000, channels: int = 1) -> bytes:
    serial = 0x53544152  # "STAR"
    head = (b"OpusHead" + bytes([1, channels]) + (312).to_bytes(2, "little")
            + input_rate.to_bytes(4, "little") + b"\x00\x00" + b"\x00")
    vendor = b"star-glasses-local"
    tags = b"OpusTags" + len(vendor).to_bytes(4, "little") + vendor + (0).to_bytes(4, "little")
    out = [_ogg_page(head, 0x02, 0, serial, 0), _ogg_page(tags, 0x00, 0, serial, 1)]
    granule = 0
    for i, packet in enumerate(packets):
        granule += _opus_packet_samples_48k(packet)
        last = i == len(packets) - 1
        out.append(_ogg_page(packet, 0x04 if last else 0x00, granule, serial, i + 2))
    return b"".join(out)
