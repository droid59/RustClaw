# star-glasses: local control for "Star Glasses" / E09-family smart glasses

This tool replaces the vendor phone app ("Star Glasses", iOS id6760807657, Dongguan Chengxing
Electronic Technology) with a small local controller. It talks **only** to the glasses:

* **Bluetooth LE** for commands, events, low-res photos and the microphone;
* the **glasses' own Wi-Fi hotspot** (`192.168.169.1`) for full-resolution photos, videos and
  audio memos, and for the RTSP live view.

It never opens a connection to the internet: no vendor cloud, no AI backend, no telemetry.

The protocol comes from the independent reverse engineering in
[sctg-development/ai-smart-glasses-e09-reverse](https://github.com/sctg-development/ai-smart-glasses-e09-reverse)
(MIT), which documents the white-label ODM board these products share. This is a clean
re-implementation in Python, so it runs on Windows, macOS and Linux.

## macOS setup (MacBook)

```bash
brew install python ffmpeg            # ffmpeg only needed for `live` / playing recordings
cd tools/star-glasses
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python starglasses.py scan
```

Mac specifics:

* **Bluetooth permission:** the first run pops up "Terminal would like to use Bluetooth".
  Allow it. If you missed it: System Settings → Privacy & Security → Bluetooth → enable your
  terminal app (Terminal, iTerm, VS Code…), then restart the terminal.
* **No MAC addresses on macOS:** CoreBluetooth shows each device as a per-Mac UUID. `scan` prints
  it. Pass that to `--address`, or just use `--name`.
* **Unpair from the iPhone first:** if the glasses are connected to your phone (vendor app open or
  in the background), the Mac won't see them. Force-quit the app or turn off the phone's Bluetooth.
* **Wi-Fi download/live:** the tool finds your Wi-Fi interface itself (`networksetup`), joins the
  glasses' hotspot, and rejoins your previous network afterwards. macOS 14.4+ sometimes hides the
  current network name from command-line tools. If it can't tell, pass `--home-wifi "MyNetwork"`.
* **Local Network permission (macOS 15+):** if the download says it can't reach
  `192.168.169.1` although you're on the glasses' Wi-Fi, allow your terminal app under System
  Settings → Privacy & Security → Local Network.
* **Cross-check option:** the upstream project is itself a macOS Swift tool. If something
  behaves oddly, its `--validate` suite on the same Mac is a good second opinion.

## Step 0: check your glasses speak this protocol

The upstream work was done on "Eyevue E09" glasses. Star Glasses are believed to be the same
white-label family, but **this has not been confirmed on your unit yet**. Check it first:

```bash
pip install -r requirements.txt
python starglasses.py scan            # look for "<-- AA12 service"
python starglasses.py --name <part-of-name> gatt
```

Compatible glasses show service `0000aa12-…` with characteristics `aa13` (write), `aa14`
(notify) and `aa15` (notify). If not, run `gatt` and share the output, so the tool can be adapted.

**Close / force-quit the official app first.** The glasses accept only one BLE connection.

## Commands

| Command | What it does |
|---|---|
| `info` | Battery, charging, firmware versions, capability bits, storage, media count |
| `photo` | Take a photo and save the BLE preview JPEG locally |
| `photo --stored` | Take a full-res photo saved on the glasses (fetch later with `download`) |
| `record -s 10` | Stream the microphone over BLE for N seconds to `mic_*.ogg` (Opus) |
| `listen` | Live events: button, taps/swipes, nod/shake, worn/removed, wake word, new media |
| `gestures` / `gestures --set double-click next-track` | Read or reassign touch gestures |
| `download [--clear]` | Open the glasses' hotspot, join it, download every file. `--clear` deletes from the glasses **only if every file saved** |
| `live` | Start the RTSP camera stream: `ffplay rtsp://192.168.169.1/h264` |
| `raw 17 00` | Send any command id + hex payload and print the reply (for exploring) |

Global options: `--name`, `--address`, `-v` (hex dump of every frame), `--no-time-sync`
(by default the glasses' clock is set on connect, like the official app does).

Video recording: a double press of the physical button starts and stops video. No app-side
video command has been identified yet; use `listen` to see it, then `download` to fetch it.

## Protocol summary

```
app -> glasses   AB 55 | len (2 B, BE) | cmd | payload… | sum(cmd+payload) & 0xFF
glasses -> app   AC 55 | len (2 B, BE) | cmd | payload… | sum(cmd+payload) & 0xFF
photo (AA15)     52 58 | len | cmd (97 start / 98 chunk / 99 end) | payload | crc | 58 52
```

`len` counts cmd + payload + checksum. See `protocol.py` for every command id and decoder.

## Privacy hardening

1. **Stop using the vendor app**, or at least block its internet access: iOS Settings → Cellular
   (Mobile Data) → turn off Star Glasses, and use a firewall/DNS filter on Wi-Fi. Glasses pairing,
   photos and downloads all work without the cloud through this tool.
2. **Don't install firmware updates through the vendor app.** OTA is the one path that could
   change the glasses' behaviour. This tool never touches the OTA service (`AE00`).
3. **The glasses' hotspot uses the hardcoded password `12345678`.** Anyone nearby can join while
   it is open. Only open it (`download`/`live`) somewhere you trust, and power-cycle the glasses
   afterwards if it stays up.
4. "Hey Star" wake-word / AI answers ran on the vendor's cloud. Locally you can rebuild it with
   `record` (or `listen` for the wake-word event) + a local speech-to-text and LLM of your choice.

## Tests

```bash
python -m unittest -v test_protocol     # offline, no hardware needed
```
