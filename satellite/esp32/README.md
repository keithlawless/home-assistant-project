# ESP32 mic satellite (Waveshare ESP32-S3-AUDIO-Board)

This firmware turns the Waveshare ESP32-S3-AUDIO-Board into a Taco mic satellite. It mixes the board's two mics to mono and streams them to taco-voice over Wi-Fi. The ES7210 is read as four 16-bit channels (32-bit stereo I2S): 0 is the speaker loopback, 1 and 3 are the mics, and 2 is unused. Firmware before November 2026 read it as 16-bit stereo, which mixed one mic with the silent loopback. It uses the same protocol as `../taco_satellite.py`, so nothing changes on the Pi side. After the first USB flash, updates go over Wi-Fi (see [Firmware updates over Wi-Fi](#firmware-updates-over-wi-fi)). The LED ring shows when Taco is listening, and the middle key mutes the mic. The speaker plays replies and, through the `MUSIC` stream, music at 48 kHz.

## One-time setup on the Mac
```sh
brew install platformio
```
The first build downloads the ESP-IDF toolchain into `~/.platformio`, which takes a few minutes and about 1 GB.

The project pins `espressif32@7.1.3` (ESP-IDF 6.1). Older platform releases ship an Intel-only CMake, which fails on Apple Silicon without Rosetta ("Bad CPU type in executable"). If the build fails with `No module named 'intelhex'`, install it into the Python environment that Homebrew's PlatformIO uses: `$(brew --prefix platformio)/libexec/bin/python -m pip install intelhex`. A `brew upgrade platformio` replaces that environment, so run the command again after upgrading.

## 1. Configure the firmware
```sh
cd satellite/esp32
cp main/secrets.example.h main/secrets.h
```
Edit `main/secrets.h` and fill in:
- your Wi-Fi name and password (2.4 GHz; the ESP32 has no 5 GHz radio)
- `TACO_HOST` (the kitchen Pi, 192.168.4.239)
- a long random `SAT_TOKEN`, for example from `openssl rand -base64 18`

`secrets.h` is git-ignored.

## 2. Tell Taco about it
taco-voice only listens on the satellite port once a satellite is configured, so do this before flashing. Add this to `/srv/taco/config.toml` on the kitchen Pi, using the same token as `secrets.h`:
```toml
[[audio.satellites]]
name  = "living room"
port  = 10700
token = "<SAT_TOKEN>"
allow = ["192.168.4.0/24"]
```
Then restart taco-voice and leave its log open in another terminal:
```sh
systemctl --user restart taco-voice
journalctl --user-unit taco-voice -f
```

For a stable setup, give the board a DHCP reservation in the router and narrow `allow` to that one address, for example `["192.168.4.50/32"]`.

## 3. Flash
1. Plug the board into the Mac with a USB-C data cable.
2. Run:
   ```sh
   pio run -t upload
   pio device monitor        # Ctrl-C to quit
   ```
3. If the upload can't find the board, hold **BOOT**, tap **RESET**, release **BOOT**, and run the upload again.

A board flashed with the old single-app layout needs one USB flash to switch. That first flash with the OTA layout should start from a clean chip, because the old Wi-Fi calibration data sits where the OTA state now goes:
```sh
pio run -t erase && pio run -t upload
```
NVS holds only Wi-Fi calibration (credentials are compiled in), so nothing is lost.

## 4. Check it
The monitor should show:
```
mic ready: 16000 Hz, gain 30.0 dB
wifi up, ip 192.168.4.x
streaming to 192.168.4.239:10700
```
These lines print once, at boot. The board uses native USB, so opening the monitor doesn't reset it the way older ESP32 boards reset. If the monitor attaches after boot, it stays blank. Press **RESET** with the monitor open to see them. Once streaming starts, the board logs nothing more. The monitor's "Please build project in debug configuration" notice is harmless.

The taco-voice log on the Pi should show `satellite 'living room': connected from 192.168.4.x`. Saying "Hey Taco" in the living room then logs `wake word (0.xx, living room)`.

If the monitor shows `can't reach Taco at 192.168.4.239:10700; retrying`, nothing on the Pi is listening on that port. Check that the `[[audio.satellites]]` entry is in `config.toml` and that taco-voice was restarted after adding it. The board retries on its own, so you don't need to reflash.

## Tuning
- **Mic gain:** `MIC_GAIN_DB` in `secrets.h`, max 37.5 dB. Raise it if Taco misses quiet speech from the couch; lower it if loud speech distorts.
- To hear what the satellite hears, record from the Pi side with taco-voice stopped. Or temporarily point `TACO_HOST` at your Mac and run `nc -l 10700 > out.raw`, then play it back with `play -t raw -r 16000 -e signed -b 16 -c 1 out.raw` (from sox). The first line of `out.raw` is the handshake text.

## Notes
- Every `LEVELS_EVERY_S` (in `main.c`; 0 turns it off), the board reports each channel's rms and peak dBFS. taco-voice logs it as `channel levels (rms/peak dBFS) …`.
  taco-voice also judges whether the board's mics are stuck from it: both mic channels at or over −40 dBFS RMS for two reports in a row raises the "mic is stuck" health card. The streamed audio isn't used for this, because with the speech front end on it's the front end's output, not the mics.
- Wi-Fi: the board scans every channel and joins the strongest access point with the SSID (`WIFI_ALL_CHANNEL_SCAN`, `WIFI_CONNECT_AP_BY_SIGNAL`), every time it connects. The ESP-IDF default joins the first one it hears, which in a mesh can be a far node, and then stays on it. The board doesn't roam while connected. The handshake carries `wifi=<access point MAC>/<channel>/<RSSI dBm>`, `wifi_drops=<disconnects since boot>` and `wifi_lost=<reason>/<RSSI>` for the last drop (ESP-IDF `wifi_err_reason_t`: 200 beacon timeout, 201 no AP found, …). The `LEVELS` report ends with the same `wifi=`, so the log shows the link once a minute.
- The audio isn't encrypted. The token and the `allow` list are the only protection, so keep port 10700 on the LAN.
- Possible next step on this board: barge-in from the living room, using the front end's echo cancellation with the ES7210's speaker-loopback channel (see `PLAN.md`, "Future features").

## Firmware updates over Wi-Fi
After one USB flash with this layout (`partitions.csv`: two 4 MB app slots, plus 6 MB kept for speech models), new builds go over Wi-Fi:
```sh
deploy/satellite-ota.sh            # from the repo root; builds and copies to the Pi
```
The script stamps a unique version (date, commit, and "+" for uncommitted changes), builds it, and puts the image in `/srv/taco/satellite/living_room.bin` on the Pi, mode 0600 because it holds the Wi-Fi password and token. No restart is needed.

taco-voice notices the new image within a second and tells the board (`UPDATE`, below). The board also checks at boot and every 15 minutes. It asks taco-voice, on the satellite port with its token, whether there's a build with a different version. If there is, it downloads it, checks its SHA-256, writes the other app slot and restarts. The taco-voice log shows `sending firmware <version>`.

A new image is on trial. Once it has streamed to Taco for 10 s, it's kept (`firmware <version> confirmed` on the monitor). If it crashes, or doesn't reach Taco within 5 minutes, the board goes back to the previous image and won't take that version again. Deploy a fixed build (any new version) to try again.

A reset while an image is still on trial (its first few seconds after an update) also counts as a failure and rolls it back. So after an update, give it about 30 s before pressing **RESET**.

### More satellites
Each board needs its own name, port and token:
1. Copy `main/secrets.h` to `main/secrets.<board>.h` (spaces become `_`, e.g. `secrets.bedroom.h`; git-ignored). Change `SAT_NAME`, give it its own `TACO_PORT` (10701, 10702, …) and a new `SAT_TOKEN` (`openssl rand -hex 24`).
2. Add its `[[audio.satellites]]` entry to `/srv/taco/config.toml` with the same name, port and token (and `volume`; 50 is a good start into an external amp), then restart taco-voice and taco-core. Its name is also its music room.
3. For echo cancellation, which keeps the wake word working over music, turn its speech front end on: `echo on > /srv/taco/satellite/<board>.afe`.
4. Flash it once over USB with that board's secrets: `TACO_SAT=<board> pio run -t erase && TACO_SAT=<board> pio run -t upload --upload-port ...` (touch `CMakeLists.txt` first if you built another board last).
5. After that, `deploy/satellite-ota.sh "<name>"` builds with `secrets.<board>.h` and serves `/srv/taco/satellite/<board>.bin`. Without a name it's the living room (`secrets.h`).

**Into an amplified speaker:** the board has no line-out; its speaker header is a bridged (BTL) class-D output, so neither wire is ground. Feed it through a transformer-isolated speaker-to-line converter (both converter inputs in parallel for a mono signal on both channels) into the amp's aux input. Never connect either speaker wire to ground.

## Control lines from Taco
taco-voice writes short text lines down the satellite's connection, and the board's receive task reads them as they arrive. A satellite that doesn't read them (older firmware, `taco_satellite.py`) just ignores them.

| Line | Meaning |
|---|---|
| `STATE idle` | Taco is waiting for the wake word |
| `STATE <listening\|thinking\|speaking> here` | a turn this satellite started (or is recording) |
| `STATE <listening\|thinking\|speaking> elsewhere` | a turn in another room |
| `MUTE on` / `MUTE off` | the kiosk's "stop listening", house-wide. While muted, the board sends silence, so its audio never leaves the room |
| `UPDATE` | new firmware is waiting; check now |
| `AFE on` / `AFE off` | switch the speech front end (below); the board saves it and restarts |
| `AUDIO <n>` + n bytes | reply audio for the board's speaker: mono s16le at the handshake's `spk` rate, paced by Taco |
| `MUSIC <n>` + n bytes | music, in the same format: its own 2 s buffer, mixed with replies |
| `STOP` | drop reply audio that hasn't played yet (the kiosk's stop button) |
| `MSTOP` | drop music that hasn't played yet |
| `VOLUME <0-100>` | speaker volume, sent on connect from `[[audio.satellites]] volume` (default 70) |

On each connection Taco sends the current `MUTE` and `STATE`, so a board that restarts mid-turn catches up. The monitor logs them (`taco is listening (here)`, `mic muted`).

## Light ring and mute button
The ring lights only for a conversation that started in this room:

| Ring | Meaning |
|---|---|
| off | idle, or a conversation in another room |
| solid blue | listening: speak now |
| cyan dot chasing round | thinking |
| green, breathing | speaking |
| dim red | this mic is muted |

**K2**, the middle key, mutes and unmutes this room's mic. The mute is kept on the board, so it lasts through a reboot or a Pi outage. While muted, the board sends silence. It tells taco-voice with a short `TACO-EVENT <name> <token> MUTE on|off` connection, and the log shows `mute button on (mic muted)`. The kiosk's "stop listening" mutes everything, this mic included, and also turns the ring dim red.

Pins, from Waveshare's demo code: the 7 WS2812 LEDs are on GPIO38 in RGB order. The keys are on the TCA9555 I/O expander (I²C 0x20, on the mic bus): K1 = P9, K2 = P10, K3 = P11, pressed = low. P8 enables the speaker amp. The brightness cap is `RING_MAX` in `main.c`.

## Speech front end (ESP-SR AFE)
The board can run Espressif's speech front end on its two mics. It uses source separation (BSS), with echo cancellation, noise suppression, VAD, WakeNet and AGC off. BSS splits the room's sound into two channels, each holding mostly one source: typically the TV on one, a person talking on the other. The board streams both, interleaved. taco-voice runs the wake word on each, as `living room` and `living room 2`, and takes the request from whichever one fired.

It's off by default and switched from the Mac:
```sh
deploy/satellite-afe.sh on       # or off, or status
```
This writes `/srv/taco/satellite/living_room.afe` on the Pi. taco-voice sends `AFE on`, and the board keeps the setting in NVS and restarts (never while a new image is still on trial). Its handshake then says `afe=on ch=2`, the log shows `connected from … (speech front end on, 2 ch)`, and clips record `"afe": "on"`. If the AFE can't start, the board says `afe=failed`, streams the plain mic mix, and isn't asked again.

Build notes:
- The AFE needs PSRAM (the module is an ESP32-S3R8: 8 MB octal), enabled in `sdkconfig.defaults`.
- ESP-SR's ESP32-S3 libraries are prebuilt against **newlib**. With IDF 6's default picolibc, an image linking them crashed at boot and rolled back, so `CONFIG_LIBC_NEWLIB=y`. After changing the libc, run `pio run -t clean`; otherwise the link fails on a TLS `errno` mismatch.
- `AFE_RAW_INTERLEAVED` in `main.c` sets how the AFE's multi-channel output is laid out. It's undocumented. Interleaved was checked on the board (the two channels are distinct, and real speech transcribes).

## Replies on the board's speaker
A turn that Taco takes on this satellite gets its reply here, through the ES8311 DAC and the board's speaker, rather than in the kitchen. The wake chime plays in both rooms. Timers, alarms and reminders ring in the room they were set from; announcements stay in the kitchen. The handshake says `spk=<rate>` (48000; `spk=1` was the 16 kHz firmware) when the speaker is up, and older firmware just keeps the replies in the kitchen. Turn it off with `[audio] satellite_replies = false`.

- Pins (from Waveshare's demo and community firmware for this board): I2S DOUT is **GPIO16**, the ES8311 is at its default I²C address, and the amp is enabled by **TCA9555 P8, active high**. The ring task switches the amp on with the first audio and off after 300 ms of silence.
- The speaker shares I2S0 with the mics (full duplex), so both run at **48 kHz** in two 32-bit slots; each mono sample goes into both slots. The ES8311 is mono, so music is mono too, but at full bandwidth.
- The mics are low-passed (127-tap Kaiser FIR, −6 dB at 7.2 kHz) and decimated 3:1 to 16 kHz on the board, so the stream to taco-voice is unchanged. An `i2s` task only drains the DMA ring into a 0.5 s PSRAM buffer; the `mic` task decimates and feeds the front end from there, so its processing can run late without losing audio. `main.c` is built at `-O2` (the rest of the project at `-Og`).
- With the speech front end on, its AEC cancels the board's own speaker, using the ES7210's loopback channel as the reference. On the bench, music at volume 40 raised the mic stream only ~1–4 dB.
- Internal RAM is tight: Wi-Fi and lwIP may allocate from PSRAM (`CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP`), and so do mallocs over 4 KB. The `LEVELS` report ends with `heap=<free>K/<largest block>K` of internal RAM, and the load counters `wall` (time for 60 s of frames; above 60 means I2S overruns), `dec`/`feed` (ms per 80 ms frame), and frames `out`/`sent`/`drop`.
- The handshake also carries `boot` (reset reason), `up` (seconds) and `lost` (why the last connection ended); taco-voice logs them.
- `satellite/sat_music_test.py` bench-tests the speaker: music (or a tone sweep), a reply chime over it, and the mic level with and without music. Stop taco-voice while it runs.
- taco-voice resamples replies to the board's rate (polyphase, via scipy) and sends 100 ms chunks, about 0.4 s ahead of playback, into a 4 s buffer in PSRAM. After a reply it waits `satellite_lag_s` before dropping Taco's own voice from the mics. There's no barge-in here yet: Taco ignores the living-room mic while it talks.
- A new image is now confirmed only once the mics show real signal (about −84 dBFS on the first mic) as well as streaming for 10 s, so a firmware change that breaks the audio path rolls back.
