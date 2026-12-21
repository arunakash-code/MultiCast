<p align="center">
  <img src="assets/multicast-banner.svg" alt="MultiCast" width="480">
</p>

<p align="center"><b>Connect many screens over Wi-Fi: PCs, monitors, Android phones and Android TVs.</b><br>
Send one screen to many at once, show many screens on one, or turn a TV or phone into an extra monitor.<br>
Up to 4K and HDR10, with sound. No cables, no cloud, no account.</p>

---

## What it does

| Mode | Example |
|---|---|
| **One → many** | Cast your PC to the living-room TV, the bedroom TV and a tablet at the same time. The picture is encoded once and sent to every screen. |
| **Many → one (grid)** | Four phones cast to one TV, shown side by side. Tap a tile (or use the remote) to choose whose sound plays; double-tap / OK for full screen. |
| **Many monitors** | On a PC with several monitors, share each one to a different device (Screen 1 → TV, Screen 2 → phone), or receive and spread several casts across your monitors, one per monitor. |
| **Extra monitor** | With a free virtual display driver, Windows gets a new monitor that lives on your TV, phone or another PC. Drag windows onto it. |
| **Remote control (PC → PC)** | When one PC casts to another, the receiving PC can use its own mouse and keyboard on the casting PC. Off by default, protected by a 6-digit code. |

Every device runs the same app and can both send and receive:

| Device | Sends | Receives |
|---|---|---|
| **Windows PC** (`multicast.py`) | any monitor, to many screens and Google Cast TVs | up to 9 screens: grid, one per monitor, or full screen |
| **Android phone / tablet** (`MultiCast.apk`) | its screen + sound, to many screens | up to 4 screens in a grid |
| **Android TV / Google TV** (`MultiCast.apk`) | — | up to 4 screens in a grid, remote-control friendly |

Also works with [StormCast](https://github.com/arunakash-code/StormCast): MultiCast finds StormCast receivers and casts to them, and StormCast senders can cast to MultiCast.

- **Sound plays on the receiving screens.** The phone or PC you cast from is muted while casting and gets its volume back when you stop. You can turn this off.
- **You choose the quality:** presets from *Data saver* (720p) up to *Maximum* (4K HDR10 on PC), or set resolution, frame rate, HEVC/H.264 and bitrate (2–120 Mbps) yourself.
- **A slow screen doesn't slow the others.** Each receiver has its own queue; one on weak Wi-Fi skips ahead to the next full frame on its own.
- **Hardware encoding and decoding:** Intel Quick Sync on the PC (tested), NVIDIA NVENC and AMD AMF (supported, not yet tested), and MediaCodec on Android.
- **Everything stays on your network.** Devices find each other automatically, even on routers that block broadcasts.

<p align="center">
  <img src="docs/screenshots/windows-send.png" alt="MultiCast for Windows: Send" width="720"><br>
  <img src="docs/screenshots/windows-extra-monitor.png" alt="MultiCast for Windows: Extra monitor" width="720">
</p>

## Download

- **Android (phone, tablet, Android TV / Google TV):** [`MultiCast.apk`](MultiCast.apk)
- **Windows:** download or clone this repository (green **Code** button → *Download ZIP*).

## Install

### Windows PC
1. Install [Python 3.10+](https://www.python.org/downloads/) and tick *Add python.exe to PATH*.
2. In the MultiCast folder, right-click **setup.ps1** → *Run with PowerShell*. It installs the two Python packages and FFmpeg (via `winget`).
3. Double-click **MultiCast.bat**.

The first time, allow MultiCast through Windows Firewall on **private** networks.

### Android phone or tablet
1. Copy `MultiCast.apk` to the phone (or open this page on the phone and download it).
2. Open it and allow *Install unknown apps* when Android asks.
3. Needs Android 7 or newer. Sending sound needs Android 10 or newer.

### Android TV / Google TV
Copy `MultiCast.apk` with a USB stick and a file manager, or with an app like *Send Files to TV*, or with `adb install MultiCast.apk` over Wi-Fi debugging. Opening MultiCast on a TV goes straight to *Ready to receive*.

MultiCast and StormCast are separate apps and can be installed side by side.

## Use

**Cast to several screens:** open MultiCast on each TV / phone / PC that should show your screen (on a PC: *Receive* → *Start receiving*). On the sender, tick every screen you want, choose the quality and press **Cast to N screens**. To add a screen while casting, tick it and press **Add picked**.

**Show several screens on one:** start receiving on the TV or PC, then start casting from each phone or PC. On a PC choose *Grid*, *One per monitor* or *Full screen*, and pick whose sound plays with 🔊. On a TV, use the arrow keys to choose whose sound plays, **OK** for full screen and **Back** to return to the grid. On a phone or tablet, tap and double-tap.

**Several monitors on the PC:** under *Share this screen* choose a monitor and cast it; then choose another monitor and cast that to other screens. Each runs on its own.

**Control another PC with this PC's mouse and keyboard:**
1. On the PC that casts: under *Casting now*, press **🖱 Allow control** and confirm. It shows a 6-digit code.
2. On the PC that receives: under *Showing now*, press **🖱 Control** on that screen and type the code.
3. Click the video window. While it is in front, your mouse and keyboard work on the other PC. **Ctrl+Alt+End** pauses and resumes; click any other window to use this PC again.

The casting PC can press **🖱 Block control** (or stop the cast) at any time, and any keys or buttons still held down are released. Only PCs that are receiving that cast and know the code can control it. Windows doesn't let MultiCast control windows that run as administrator unless MultiCast also runs as administrator. Phones and TVs can't be controlled this way.

**Extra monitor:** open the *Extra monitor* tab and follow the steps. It uses the free, open-source [Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver) to add a monitor to Windows, which you then cast like any other screen.

If a device isn't listed, type its IP address. Receivers show their address on the *Ready to receive* screen.

## Good to know

- All devices must be on the **same Wi-Fi network**. 5 GHz Wi-Fi works best. Every extra receiver needs its own share of Wi-Fi bandwidth: for 3–4 screens at once, use *High* or *Balanced* rather than 4K.
- **TVs and phones** decode each tile with their own hardware decoder. Most can show 4 screens at 1080p; if one can't, the tile says so. Lower the resolution on that sender.
- **HDR10** (Windows): turn on *Use HDR* in Windows display settings. HDR colour conversion runs on the CPU, so 4K HDR is limited to 30 fps.
- **Phone sound:** Android only lets apps capture sound from apps that allow it. Most video and music apps do. Apps that protect their content (some streaming services) show black and send no sound. This is an Android rule.
- **Delay:** typically around half a second between MultiCast devices. Google Cast adds 3–5 s.
- **Ports used:** UDP 47810 (finding devices), TCP 47811 (stream), TCP 47812 (remote control, only while allowed), TCP 8765 (Google Cast). For StormCast devices also UDP 47800 and TCP 47801.

## Build from source

- **Windows app:** plain Python, with Tkinter for the window and FFmpeg for capture, encoding and playback.
- **Android app:** `android/` is a small Java project with no extra libraries. With JDK 17 and the Android SDK installed, run `build-apk.ps1` (or `android/gradlew assembleRelease`). The included APK is signed with a debug key.
- **Icons:** every icon and the TV banner are generated from one drawing by `python tools/make_icons.py`.

## Project layout

```
multicast.py        Windows app (window, tabs, settings)
pipeline.py         capture + encoding with FFmpeg, Google Cast, one cast job per monitor
netcast.py          network: finding devices, sending to many screens, the receive grid
winmon.py           monitors, virtual display detection, window placement
remote.py           remote control: mouse and keyboard from the receiving PC to the casting PC
winmute.py          mutes / restores the PC speakers while casting
MultiCast.bat       starts the Windows app
setup.ps1           one-time setup on Windows
MultiCast.apk       ready-to-install Android app
android/            Android app source (sender + grid receiver)
assets/             logo, banner, Windows icon
tools/make_icons.py builds all icons from one drawing
```

## License

[MIT](LICENSE): free to use, change and share, including in other projects.
