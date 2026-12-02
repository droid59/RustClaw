#!/usr/bin/env python3
"""starglasses: control E09/Eyevue-family smart glasses (the "Star Glasses" app's hardware
family) directly over Bluetooth LE. No vendor app and no cloud.

Everything goes phone/PC <-> glasses only: BLE commands, and for full-resolution media the
glasses' own Wi-Fi hotspot (192.168.169.1). Nothing in this tool opens a connection to the
internet.

Usage:  python starglasses.py --help
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

import protocol as P

try:
    from bleak import BleakClient, BleakScanner
except ImportError:  # keep `--help` and tests usable without bleak
    BleakClient = BleakScanner = None


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# --------------------------------------------------------------------------------------------
# BLE session
# --------------------------------------------------------------------------------------------

class Glasses:
    def __init__(self, client: "BleakClient", verbose: bool = False):
        self.client = client
        self.verbose = verbose
        self._waiters: dict[int, asyncio.Future] = {}
        self.event_handlers: list = []
        self.audio_packets: list[bytes] | None = None
        self.photo: P.PhotoAssembler | None = None
        self.photo_done = asyncio.Event()

    async def start(self) -> None:
        await self.client.start_notify(P.CMD_NOTIFY_UUID, self._on_cmd)
        try:
            await self.client.start_notify(P.PHOTO_NOTIFY_UUID, self._on_photo)
        except Exception as exc:  # some variants may lack AA15
            print(f"[warn] photo channel unavailable: {exc}")

    def _on_cmd(self, _char, data: bytearray) -> None:
        frame = P.parse_frame(bytes(data))
        if frame is None:
            if self.verbose:
                print(f"[raw AA14] {bytes(data).hex(' ')}")
            return
        if frame.command_id == P.APP_RECEIVE_VOICE_DATA:
            if self.audio_packets is not None:
                self.audio_packets.append(frame.payload)
            return
        if self.verbose:
            print(f"[rx] {frame.name} {frame.payload.hex(' ')}")
        fut = self._waiters.pop(frame.command_id, None)
        if fut and not fut.done():
            fut.set_result(frame)
        for handler in self.event_handlers:
            handler(frame)

    def _on_photo(self, _char, data: bytearray) -> None:
        frame = P.parse_file_frame(bytes(data))
        if frame is None or self.photo is None:
            return
        self.photo.feed(frame)
        if self.photo.done:
            self.photo_done.set()

    async def send(self, command_id: int, payload: bytes | list[int] = b"") -> None:
        frame = P.build_frame(command_id, payload)
        if self.verbose:
            print(f"[tx] {frame.hex(' ')}")
        await self.client.write_gatt_char(P.CMD_WRITE_UUID, frame, response=True)

    async def query(self, command_id: int, payload: bytes | list[int] = b"\x00",
                    expect: int | None = None, timeout: float = 5.0) -> P.Frame | None:
        expect = command_id if expect is None else expect
        fut = asyncio.get_running_loop().create_future()
        self._waiters[expect] = fut
        await self.send(command_id, payload)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._waiters.pop(expect, None)
            return None


async def find_device(name: str | None, address: str | None, timeout: float):
    if address:
        dev = await BleakScanner.find_device_by_address(address, timeout=timeout)
        if dev:
            return dev
        sys.exit(f"No device with address {address} found.")
    print(f"Scanning {timeout:.0f}s for glasses...")
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    matches = []
    for dev, adv in found.values():
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        dev_name = adv.local_name or dev.name or ""
        if (name and name.lower() in dev_name.lower()) or (not name and P.SERVICE_UUID in uuids):
            matches.append((adv.rssi, dev, dev_name))
    if not matches:
        sys.exit("No matching glasses found. Run `scan` to see all nearby devices, then pass "
                 "--name <part of its name> or --address <addr>. Make sure the official app is "
                 "closed/disconnected: the glasses accept only one BLE connection.")
    matches.sort(key=lambda m: m[0], reverse=True)
    rssi, dev, dev_name = matches[0]
    print(f"Using {dev_name or '?'} [{dev.address}] rssi={rssi}")
    return dev


async def with_glasses(args, body):
    if BleakClient is None:
        sys.exit("bleak is not installed: pip install -r requirements.txt")
    dev = await find_device(args.name, args.address, args.scan_time)
    async with BleakClient(dev) as client:
        if not any(s.uuid.lower() == P.SERVICE_UUID for s in client.services):
            print("[warn] Service AA12 not found on this device; it may not speak this protocol. "
                  "Run `gatt` and compare with the README.")
        glasses = Glasses(client, verbose=args.verbose)
        await glasses.start()
        if not args.no_time_sync:
            await glasses.query(P.TIME, P.time_payload(), timeout=2)
        return await body(glasses)


# --------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------

async def cmd_scan(args):
    if BleakScanner is None:
        sys.exit("bleak is not installed: pip install -r requirements.txt")
    found = await BleakScanner.discover(timeout=args.scan_time, return_adv=True)
    for dev, adv in sorted(found.values(), key=lambda x: x[1].rssi, reverse=True):
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        tag = "  <-- AA12 service (likely glasses)" if P.SERVICE_UUID in uuids else ""
        print(f"{adv.rssi:4d} dBm  {dev.address}  {adv.local_name or dev.name or '-'}{tag}")


async def cmd_gatt(args):
    async def body(g: Glasses):
        for service in g.client.services:
            print(f"service {service.uuid}")
            for ch in service.characteristics:
                print(f"    {ch.uuid}  {','.join(ch.properties)}")
    await with_glasses(args, body)


async def cmd_info(args):
    async def body(g: Glasses):
        out: dict = {}
        if (f := await g.query(P.GET_BATTERY)):
            level, charging = P.decode_battery(f.payload)
            out["battery_percent"], out["charging"] = level, charging
        if (f := await g.query(P.GET_DEVICE_INFO)):
            out["firmware"] = P.decode_device_info(f.payload)
        if (f := await g.query(P.GET_CAPACITY)):
            out["capacity_raw"] = P.decode_big_endian(f.payload)
        if (f := await g.query(P.GET_SUPPORT_FUNCTION)):
            out["capabilities"] = P.decode_capabilities(f.payload)
        if (f := await g.query(P.CUSTOMER_PID_VID, b"")):
            out["customer_pid_vid"] = f.payload.hex()
        if (f := await g.query(P.APP_PULL_THUMBNAIL_COUNT, expect=P.APP_RECEIVE_THUMBNAIL_COUNT)):
            out["stored_media_count_raw"] = f.payload.hex()
        if (f := await g.query(P.GET_VOICE_ASSISTANT_STATUS)):
            out["voice_assistant_status_byte"] = f"0x{f.payload[0]:02x}" if f.payload else None
        print(json.dumps(out, indent=2))
    await with_glasses(args, body)


async def cmd_photo(args):
    async def body(g: Glasses):
        if args.stored:
            ack = await g.query(P.TAKE_PHOTO, [P.PHOTO_STYLE_STORED])
            print("Photo taken and saved on the glasses." if ack else "No acknowledgement.")
            print("Download full resolution with: starglasses.py download")
            return
        g.photo, g.photo_done = P.PhotoAssembler(), asyncio.Event()
        await g.query(P.TAKE_PHOTO, [P.PHOTO_STYLE_PREVIEW])
        try:
            await asyncio.wait_for(g.photo_done.wait(), 20)
        except asyncio.TimeoutError:
            sys.exit("Timed out waiting for the photo transfer.")
        image = g.photo.image()
        path = Path(args.out or f"photo_{stamp()}.jpg")
        path.write_bytes(image)
        ok = "ok" if P.jpeg_is_terminated(image) else "WARNING: JPEG looks truncated"
        print(f"Saved {path} ({len(image)} bytes, announced {g.photo.announced}) {ok}")
    await with_glasses(args, body)


async def cmd_record(args):
    async def body(g: Glasses):
        g.audio_packets = []
        await g.send(P.APP_START_VOICE_RECOGNITION, [0x00])
        print(f"Recording microphone for {args.seconds}s...")
        await asyncio.sleep(args.seconds)
        await g.send(P.APP_STOP_VOICE_RECOGNITION, [0x00])
        await asyncio.sleep(0.5)
        packets, g.audio_packets = g.audio_packets, None
        if not packets:
            sys.exit("No audio packets received.")
        path = Path(args.out or f"mic_{stamp()}.ogg")
        path.write_bytes(P.build_ogg_opus(packets))
        print(f"Saved {path} ({len(packets)} Opus packets). Play with ffplay/VLC.")
    await with_glasses(args, body)


async def cmd_listen(args):
    """Print events from the glasses (button/gestures/wear/wake word) until Ctrl+C."""
    def on_event(frame: P.Frame):
        ts = datetime.now().strftime("%H:%M:%S")
        if frame.command_id == P.ACTION_SYNC:
            print(f"{ts} state: {', '.join(P.decode_action_sync(frame.payload)) or '(idle)'}")
        elif frame.command_id == P.WAKE_WORD_START:
            print(f"{ts} wake word detected")
        elif frame.command_id == P.VOICE_STREAM_END:
            print(f"{ts} voice stream ended")
        elif frame.command_id == P.APP_RECEIVE_THUMBNAIL_COUNT:
            print(f"{ts} new media stored on glasses ({frame.payload.hex()})")
        else:
            print(f"{ts} {frame.name} {frame.payload.hex(' ')}")

    async def body(g: Glasses):
        g.event_handlers.append(on_event)
        print("Listening. Tap, swipe, press the button, take the glasses off... Ctrl+C to stop.")
        while True:
            await asyncio.sleep(3600)
    await with_glasses(args, body)


async def cmd_gestures(args):
    async def body(g: Glasses):
        if args.set:
            gesture, action = args.set
            gid = {v: k for k, v in P.GESTURE_NAMES.items()}[gesture]
            aid = {v: k for k, v in P.GESTURE_ACTIONS.items()}[action]
            await g.send(gid, [aid])
            await asyncio.sleep(1)
        seen: dict[int, int] = {}
        g.event_handlers.append(lambda f: f.command_id in P.GESTURE_NAMES and f.payload
                                and seen.__setitem__(f.command_id, f.payload[0]))
        await g.send(P.APP_GET_DEVICE_STATUS, [0x00])
        await asyncio.sleep(2)
        for gid, name in P.GESTURE_NAMES.items():
            print(f"{name:13s} -> {P.GESTURE_ACTIONS.get(seen.get(gid), 'unknown') if gid in seen else '(not reported)'}")
    await with_glasses(args, body)


async def cmd_raw(args):
    async def body(g: Glasses):
        payload = bytes.fromhex(args.payload) if args.payload else b""
        reply = await g.query(int(args.command, 16), payload, timeout=args.timeout)
        print(f"reply: {reply.name} {reply.payload.hex(' ')}" if reply else "no reply")
    await with_glasses(args, body)


# --- Wi-Fi bulk download ------------------------------------------------------------------------

def mac_wifi_interface() -> str:
    """The Wi-Fi device on macOS (en0 on most MacBooks, but not guaranteed)."""
    out = subprocess.run(["networksetup", "-listallhardwareports"], capture_output=True, text=True).stdout
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line.strip() in ("Hardware Port: Wi-Fi", "Hardware Port: AirPort") and i + 1 < len(lines):
            return lines[i + 1].split(":", 1)[1].strip()
    return "en0"


def current_wifi() -> str | None:
    """Best effort. macOS 14.4+ may hide the SSID from command-line tools; then returns None."""
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["networksetup", "-getairportnetwork", mac_wifi_interface()],
                                 capture_output=True, text=True).stdout
            if "Current Wi-Fi Network:" in out:
                return out.split(":", 1)[1].strip() or None
        elif platform.system() == "Linux":
            out = subprocess.run(["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"],
                                 capture_output=True, text=True).stdout
            for line in out.splitlines():
                if line.startswith("yes:"):
                    return line[4:] or None
    except Exception:
        pass
    return None


def join_wifi(ssid: str, password: str | None) -> bool:
    """Join `ssid`. password=None rejoins a known network (macOS keychain / saved profile)."""
    system = platform.system()
    try:
        if system == "Darwin":
            cmd = ["networksetup", "-setairportnetwork", mac_wifi_interface(), ssid]
            if password:
                cmd.append(password)
            res = subprocess.run(cmd, capture_output=True, text=True)
            # networksetup exits 0 even on failure; it prints an error instead.
            if res.returncode != 0 or "Error" in res.stdout or "Could not" in res.stdout:
                raise RuntimeError((res.stdout + res.stderr).strip())
        elif system == "Windows":
            if password:
                profile = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
 <name>{ssid}</name><SSIDConfig><SSID><name>{ssid}</name></SSID></SSIDConfig>
 <connectionType>ESS</connectionType><connectionMode>manual</connectionMode>
 <MSM><security><authEncryption><authentication>WPA2PSK</authentication>
 <encryption>AES</encryption><useOneX>false</useOneX></authEncryption>
 <sharedKey><keyType>passPhrase</keyType><protected>false</protected>
 <keyMaterial>{password}</keyMaterial></sharedKey></security></MSM></WLANProfile>"""
                xml = Path(os.environ.get("TEMP", ".")) / "starglasses_wlan.xml"
                xml.write_text(profile)
                subprocess.run(["netsh", "wlan", "add", "profile", f"filename={xml}"], check=True,
                               capture_output=True)
            subprocess.run(["netsh", "wlan", "connect", f"name={ssid}"], check=True, capture_output=True)
        else:
            cmd = ["nmcli", "dev", "wifi", "connect", ssid] + (["password", password] if password else [])
            subprocess.run(cmd, check=True, capture_output=True)
        return True
    except Exception as exc:
        print(f"[wifi] could not join '{ssid}': {exc}")
        return False


def restore_wifi(home: str | None) -> None:
    if not home:
        print("Reconnect to your normal Wi-Fi when done (or pass --home-wifi NAME next time).")
        return
    print(f"Rejoining '{home}'...")
    join_wifi(home, None)


def http_get(path: str, timeout: float = 30) -> bytes:
    with urllib.request.urlopen(f"http://{P.WIFI_AP_HOST}/{path}", timeout=timeout) as resp:
        return resp.read()


def parse_file_list(body: bytes) -> list[str]:
    try:
        data = json.loads(body)
        return [f["name"] for folder in data.get("info", []) for f in folder.get("files", [])]
    except ValueError:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(body)
        return [el.findtext("NAME") for el in root.iter("File") if el.findtext("NAME")]


async def cmd_download(args):
    async def body(g: Glasses):
        reply = await g.query(P.OPEN_WIFI, [P.WIFI_MODE_AP], expect=P.APP_RECEIVE_WIFI_INFO, timeout=10)
        if not reply:
            sys.exit("Glasses did not open their Wi-Fi hotspot.")
        ssid = P.decode_ssid(reply.payload)
        print(f"Glasses hotspot: SSID '{ssid}', password '{P.WIFI_AP_PASSWORD}'")
        home = args.home_wifi or current_wifi()
        if args.no_auto_join or not join_wifi(ssid, P.WIFI_AP_PASSWORD):
            input(f"Join Wi-Fi '{ssid}' (password {P.WIFI_AP_PASSWORD}) manually, then press Enter...")

        names: list[str] = []
        for _ in range(15):  # give DHCP a moment
            try:
                names = parse_file_list(http_get("app/getfilelist", timeout=5))
                break
            except Exception:
                await asyncio.sleep(2)
        else:
            sys.exit(f"Could not reach http://{P.WIFI_AP_HOST}/app/getfilelist. On macOS 15+, allow "
                     "your terminal app under System Settings > Privacy & Security > Local Network.")

        out_dir = Path(args.out or f"glasses_media_{stamp()}")
        out_dir.mkdir(parents=True, exist_ok=True)
        print(f"{len(names)} file(s) on the glasses -> {out_dir}/")
        ok = 0
        for name in names:
            target = out_dir / Path(name).name
            try:
                target.write_bytes(http_get(name, timeout=120))
                ok += 1
                print(f"  saved {target.name}")
            except Exception as exc:
                print(f"  FAILED {name}: {exc}")

        # Same end-of-import signal as the official app. Only ask the glasses to delete their
        # copies when --clear was given AND every file was saved locally.
        if args.clear and names and ok == len(names):
            await g.send(P.FILE_DOWNLOAD_FINISH, [P.DOWNLOAD_FINISH, P.DOWNLOAD_CLEAR])
            print("All files saved; told the glasses to delete their copies.")
        elif ok == len(names):
            await g.send(P.FILE_DOWNLOAD_FINISH, [P.DOWNLOAD_FINISH, P.DOWNLOAD_NOT_CLEAR])
        else:
            await g.send(P.FILE_DOWNLOAD_FINISH, [P.DOWNLOAD_FINISH_PARTIAL, min(ok, 255)])
        print(f"Downloaded {ok}/{len(names)}.")
        if not args.no_auto_join:
            restore_wifi(home)
    await with_glasses(args, body)


async def cmd_live(args):
    async def body(g: Glasses):
        reply = await g.query(P.APP_LIVE, [P.WIFI_MODE_AP], expect=P.APP_RECEIVE_WIFI_INFO, timeout=10)
        if not reply:
            sys.exit("Glasses did not start live mode.")
        ssid = P.decode_ssid(reply.payload)
        print(f"Join Wi-Fi '{ssid}' (password {P.WIFI_AP_PASSWORD}), then open:")
        print(f"    ffplay rtsp://{P.WIFI_AP_HOST}/h264     (or VLC: Media > Open Network Stream)")
        if not args.no_auto_join:
            join_wifi(ssid, P.WIFI_AP_PASSWORD)
        print("Keeping the BLE link open; Ctrl+C to stop.")
        while True:
            await asyncio.sleep(3600)
    await with_glasses(args, body)


# --------------------------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", help="substring of the glasses' BLE name (default: match service AA12)")
    ap.add_argument("--address", help="BLE MAC address (Windows/Linux) or the per-Mac device UUID "
                    "shown by `scan` (macOS never exposes MAC addresses)")
    ap.add_argument("--scan-time", type=float, default=10.0)
    ap.add_argument("--no-time-sync", action="store_true", help="don't set the glasses' clock on connect")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every frame sent/received")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scan", help="list nearby BLE devices")
    sub.add_parser("gatt", help="dump the glasses' GATT services (check compatibility)")
    sub.add_parser("info", help="battery, firmware, capabilities, storage")
    p = sub.add_parser("photo", help="take a photo")
    p.add_argument("--stored", action="store_true", help="full-res photo saved on the glasses (download later)")
    p.add_argument("-o", "--out")
    p = sub.add_parser("record", help="record the microphone over BLE to .ogg")
    p.add_argument("-s", "--seconds", type=float, default=10)
    p.add_argument("-o", "--out")
    sub.add_parser("listen", help="print button/gesture/wear/wake-word events")
    p = sub.add_parser("gestures", help="show (or set) touch-gesture actions")
    p.add_argument("--set", nargs=2, metavar=("GESTURE", "ACTION"),
                   help=f"GESTURE in {list(P.GESTURE_NAMES.values())}, ACTION in {list(P.GESTURE_ACTIONS.values())}")
    p = sub.add_parser("download", help="download all photos/videos/audio over the glasses' Wi-Fi")
    p.add_argument("-o", "--out")
    p.add_argument("--clear", action="store_true", help="delete from glasses after ALL files saved")
    p.add_argument("--no-auto-join", action="store_true")
    p.add_argument("--home-wifi", help="network to rejoin afterwards (auto-detected when macOS allows)")
    p = sub.add_parser("live", help="start the RTSP live camera view")
    p.add_argument("--no-auto-join", action="store_true")
    p = sub.add_parser("raw", help="send a raw command, e.g. raw 17 00")
    p.add_argument("command", help="command id in hex")
    p.add_argument("payload", nargs="?", default="", help="payload hex")
    p.add_argument("--timeout", type=float, default=5)

    args = ap.parse_args()
    handler = globals()[f"cmd_{args.cmd}"]
    try:
        asyncio.run(handler(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
