# The DeskBoard

Turn an old Android phone into a desk dashboard and remote control for your Windows laptop.

The laptop runs a small Python server. The phone shows it full screen in **The DeskBoard phone app** over USB or Wi-Fi, with
live stats, music, notifications, laptop controls, a touchpad and a steering wheel for racing games.

![Home](docs/home.jpg)

*All screenshots use made-up sample data.*

## Features

| Page | What's on it |
| --- | --- |
| **Home** | Clock, date, weather, optional second clock, CPU / GPU / RAM / battery / network chips, music with album art, Windows notifications (clear one or all). While a game runs, the notifications card turns into **Game mode** (session time, CPU / GPU load and temps, RAM, ping), and the phone offers to switch to it (5 s countdown with Stay, back to where you were when you quit). |
| **Today** | Calendar with leave days and reminders (they pop up on the phone at their time), to-do list, upcoming episodes of every show you watch or have on your Trakt watchlist (posters, tap for details), a daily currency rate, up/down status for your websites, and optional Sri Lanka / US public holidays (pink / blue). |
| **Controls** | Laptop volume (follows whatever Windows plays on: speakers, headphones, Bluetooth), brightness, volume per app (like Windows' mixer), mute speakers, mute all mics, Lock, Screen off / Wake, Screenshot, Sleep, Shut down (30 s countdown, tap again to cancel), app buttons, games pop-up. |
| **Touchpad** | Touchpad and keyboard for the laptop. |
| **Tools** | Steering wheel, Processes (end frozen apps), Internet health + speed test, Now playing (play time per game), GitHub card, Peek, Timer / Pomodoro / stopwatch with **Focus mode** (mutes the apps you pick while it runs), Settings. |

![Today](docs/today.jpg)
![Controls](docs/controls.jpg)
![Tools](docs/tools.jpg)

### Settings (on the phone)
Show, hide and reorder pages and tools; hide cards and games; **arrange cards** on Home, Today and
Controls (move them, make them wider / narrower, full or half height - it warns you if a layout won't
fit on one screen); pick the weather city and °C / °F; Glass, **Light glass** (easier on old phones) or Classic look; second clock; reduce motion; go back to the first page and dim the screen after
a while without a touch; laptop battery reminders (unplug at 80–95%, plug in at 10–30%); reset. Everything is saved on the laptop in
`settings.json`.

![Settings](docs/settings.jpg)

### History graphs
Tap the stats in the top bar, then a box, to see CPU, GPU, RAM, temperatures, ping or network speed for the
last 10 minutes, 30 minutes or 2 hours. Touch the chart for exact values.

### Steering wheel
Tilt the phone like a wheel (uses the accelerometer, so no gyroscope needed), or use **touch steering**:
drag left or right on the wheel and let go to centre. Phone browsers only allow tilt over the USB link, so on
Wi-Fi, on an iPhone or on a phone without a tilt sensor the wheel switches to touch steering by itself
(the ✋ Touch button switches by hand). WASD + Space by default,
keys changeable on the phone, sensitivity and response settings, Respawn button. Optional analog
**Controller mode** (a virtual Xbox controller through ViGEmBus / `vgamepad`).

![Steering wheel](docs/steering.jpg)

### Internet health
Ping, jitter and drops for the last 5 minutes, live speed, today's data, an on-demand speed test
(Cloudflare, about 30 MB) and a check of the phone's own Wi-Fi signal.

![Internet](docs/internet.jpg)

## What you need
- A Windows 10 or 11 laptop with **Python 3.10 or newer**
- An Android phone, Android 7 or newer (an old one is fine)
- A USB cable, and Android **platform-tools** (adb) from Google

## Setup

You need a **Windows** laptop, an **Android** phone (Android 7 or newer), and a USB cable that carries data (not a charge-only one).

1. **Download and run** [**TheDeskBoard-Setup.exe**](https://github.com/MohamedAzri20/the-deskboard/releases/latest/download/TheDeskBoard-Setup.exe).
   It installs for your Windows account only (no admin password) and needs nothing else - Python is built in,
   and the Android tools (adb) download by themselves on first start.
   Windows may say *"Windows protected your PC"* because the app isn't code-signed: click **More info → Run anyway**.
2. **On the phone**: Settings → About phone → tap **Build number** 7 times, then in Developer options turn on
   **USB debugging** and **Stay awake**. Plug it into the laptop and tap **Allow**.
   Android only lets *you* do this step - no program can switch it on for you.
   The first time the app starts, Windows may ask about the **firewall**: tick **Private networks** and click **Allow**
   (that's what lets the phone connect over Wi-Fi; USB works either way).
3. **Unlock the phone.** The laptop asks *"Use this phone as your DeskBoard?"* - click **Yes**. It installs
   **The DeskBoard phone app** on the phone and opens it: full screen, the screen stays on, and it opens by itself
   whenever the phone connects. New versions of the phone app come with laptop updates and install by themselves.
   If the phone shows a **Play Protect** message, choose **More details → Install anyway** (the app isn't from the Play Store).
   Click **No** to leave a phone alone (a friend's phone you're only charging, say).

You can also install the phone app by hand: [**TheDeskBoard.apk**](https://github.com/MohamedAzri20/the-deskboard/releases/latest/download/TheDeskBoard.apk)
(open it on the phone and allow installing from your browser). Or skip it and open the dashboard in Chrome - it works the same.

The app lives in the **tray by the clock**: right-click its icon for *Open on this laptop*, *Start with Windows*,
*Open folder*, *Open log*, *Set up phone app* (asks again if you said No), *Phone setup help* and *Quit*. Uninstall it like any app (Windows Settings → Apps).

<details><summary>Running it from the source files instead (zip + Setup.bat)</summary>

1. Download [**TheDeskBoard.zip**](https://github.com/MohamedAzri20/the-deskboard/releases/latest/download/TheDeskBoard.zip)
   and unzip it (right-click → **Extract All**), e.g. to `C:\DeskBoard`.
2. Double-click **Setup.bat**. It installs Python if needed, downloads adb, installs the packages, shows the phone
   steps and waits for the phone, then starts the dashboard - which asks whether to use the phone and installs the phone app.

Day to day: `Start Hidden.vbs` starts it, `Stop Dashboard.bat` stops it, `Enable Autostart.vbs` /
`Disable Autostart.vbs` switch starting with Windows on or off.

</details>

<details><summary>Setting it up by hand instead</summary>

1. **Python**: if `python --version` doesn't work in Command Prompt, run
   `winget install Python.Python.3.12`, then reopen Command Prompt.
2. **adb**: download "SDK Platform-Tools for Windows" from Google's Android developer site and unzip it
   so you have `C:\DeskBoard\platform-tools\adb.exe`.
3. **Phone**: USB debugging and Stay awake on (see above), plug in, allow the prompt.
4. Double-click **Start Dashboard.bat**. The first time it installs the Python packages.

</details>

If something doesn't work, `dashboard.log` (tray icon → *Open log*) says what it's doing.

### Updates
On the phone: **Settings › Updates › Check now**. If a newer release exists you see what changed and an
**Update now** button. The app downloads the new `TheDeskBoard-Setup.exe`, checks it against GitHub's sha256
fingerprint and installs it over itself (your settings stay). The zip version downloads `TheDeskBoard.zip`, checks it against GitHub's
sha256 fingerprint, backs up the current files to `_backups\before-update-<version>`, swaps in the new ones
and restarts (about 10 seconds). Only the app's own files are replaced (`server.py`, `dashboard.html`,
`sw.js`, `requirements.txt`, the launchers and icons) - your settings, key, logins, to-dos and logs are never
touched. **Go back** puts the previous version back. It also checks once a day and only *tells* you;
nothing installs without your tap (switch the daily check off in the same place).
Versions before 1.1.2 have no update button: download the zip once by hand and copy the files over.
If you fork this and publish your own releases, change `UPDATE_REPO` near the top of `server.py`.

### Wi-Fi
Plug the phone in by USB once after each phone restart. The dashboard then switches on Wi-Fi mode and
keeps working when you unplug it. Tip: reserve the phone's address in your router so it doesn't change.

### Optional extras
- **Temperatures**: run [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)
  as administrator and turn on *Options → Remote Web Server* (port 8085).
- **Notifications**: Windows Settings → Privacy & security → Notifications → allow apps to access your notifications.
- **App buttons and extra games**: edit `shortcuts.json` (created on first start), then restart. Each
  button has a `name`, an `icon` (emoji) and a `target` (an app, a website, a link like `spotify:`, or
  `startmenu:<Start menu name>`). Steam games are found automatically.
- **Spotify extras** (like, shuffle, repeat; needs Premium): open `http://127.0.0.1:8765/spotify` on the laptop.
- **GitHub card**: open `http://127.0.0.1:8765/github` on the laptop and paste a fine-grained token with
  read-only *Metadata* access.
- **Releases** (next episodes): uses [Trakt](https://trakt.tv). Open `http://127.0.0.1:8765/trakt` on the
  laptop and follow the steps (your Trakt profile has to be public; it never logs in as you). Apps like Hobi
  can sync your shows to Trakt.
- **Public holidays**: switch Sri Lanka and/or US on in Settings › Today. Dates come from the
  [holidays](https://pypi.org/project/holidays/) package (no account); new years appear once the
  government announces them - update with `python -m pip install -U holidays`.
- **Backups**: calendar, to-dos and settings are copied once a day (last 14 days) to
  OneDrive\DeskBoard backups, or `_backups\data` if OneDrive isn't set up.
- **Currency and sites**: pick them in Settings › Today. Rates come once a day from
  [ExchangeRate-API](https://www.exchangerate-api.com)'s free endpoint.
- **Controller mode** (smooth, analog steering for games that support an Xbox controller, like NFS Most
  Wanted 2012): the phone becomes a virtual Xbox 360 controller - tilt = left stick, GAS = right trigger,
  BRAKE = left trigger.
  1. Install the driver **ViGEmBus 1.22.0** from its official page,
     [github.com/nefarius/ViGEmBus/releases](https://github.com/nefarius/ViGEmBus/releases)
     (`ViGEmBus_1.22.0_x64_x86_arm64.exe`). The project is retired but this last version is signed and works
     on Windows 10/11.
  2. Then `python -m pip install vgamepad`. Do this *after* step 1 - vgamepad would otherwise start its
     own older driver installer (if it still pops one up, cancel it).

  **Easier:** on the phone, Steering wheel → Keys → **Install driver on the laptop**. The laptop downloads the same
  ViGEmBus 1.22.0 installer (checked against its fingerprint) and starts it - approve it on the laptop. The app
  already includes vgamepad, so that's all it needs; the zip version still needs step 2.
  3. Restart the laptop, start the dashboard, and on the phone pick Steering wheel › Keys › *Controller*.
     The log should say `[pad] virtual Xbox controller ready`.
  4. In the game, switch its controls to Controller (in NFS Most Wanted: Settings › Controls, Page Up/Down).
- **Remote mode** (use it away from home): install [Tailscale](https://tailscale.com) on the laptop and on
  the phone you carry, sign in with the same account, restart the dashboard, then switch on
  *Settings → Laptop access → Remote mode*. Controls → Remote shows the link.
- **Unlock alert**: Controls → Remote → Unlock alert, then subscribe to the shown topic in the free
  [ntfy](https://ntfy.sh) app to get a notification whenever the laptop is unlocked.

> **Smart App Control**: if it's on, Windows may block some packages (the music card and Controller
> mode). Everything else still works.

## Security
Please read this. The dashboard can control your laptop, so treat it like a remote control you lock away.

- **The key.** On first start the laptop creates a random key in `key.txt`. Every data and control request needs it. Anyone
  who has the key *and* can reach the laptop can control it, so don't share the link or the key. To make a
  new key, stop the dashboard, delete `key.txt` and start again.
- **Who can connect.**
  - USB: only the laptop itself (`127.0.0.1`).
  - Wi-Fi: only the phone's own IP address.
  - Remote mode: only devices on your Tailscale network, and only when switched on.
- **Updates** come only from this repo's releases over HTTPS, and a download that doesn't match GitHub's
  sha256 fingerprint (or has a broken `server.py`) is refused before anything is changed. They can't be
  installed through Remote mode.
- **Wi-Fi is not encrypted.** The Wi-Fi link is plain HTTP on your home network, so use it only on a
  network you trust. Remote mode goes through Tailscale, which is encrypted.
- **Laptop access.** Peek (see the screen), Sleep & Shut down and Remote mode start **off**. When they're
  off, the laptop refuses them, not just the phone. They can only be switched on from the phone at home
  (USB or Wi-Fi), never over Remote mode. Peek always shows a notice on the laptop screen.
- **Browser attacks.** Requests from other websites are blocked (Origin check), and so is DNS rebinding
  (Host check).
- **Private files** (`key.txt`, `settings.json`, `calendar.json`, `todo.json`, tokens, logs) are listed in `.gitignore`. Keep them out
  of any fork.
- **Unlock alerts** go through the public ntfy.sh server. The topic name is long and random, but anyone
  who knows it can read those "unlocked" messages.
- **LibreHardwareMonitor's** web server can be reached by other devices on your network. Block port 8085
  in Windows Firewall if that matters to you.

Found a security problem? Please open an issue without the details and ask for a private way to report it.

## How it works
- `server.py`: aiohttp server on the laptop. It reads stats (psutil, LibreHardwareMonitor), media and
  notifications (WinRT), volume (pycaw), and sends keyboard and mouse input (SendInput). It manages adb
  for USB and Wi-Fi.
- `dashboard.html`: the whole phone app in one file. One WebSocket carries touchpad and steering input to
  the laptop and live updates back: the laptop sends only the parts that changed, as soon as they change.
  If that connection drops, the phone falls back to asking `/api/state` every second.
- `addons/` (optional, next to the app): your own extras. Every `addons/*.py` runs at start with access to everything
  in `server.py` (it can add background tasks to `ADDON_TASKS`), every `addons/*.js` is added to the phone page and
  gets `window.DeskBoard` (`ic`, `toast`, `post`, `settings`, `apply`, `onSettings`). Add-ons keep their settings under
  `"addons"` in settings.json. Updates never touch this folder.
- `android/`: the phone app - one full-screen WebView that shows `dashboard.html` from the laptop
  (`http://localhost:8765`, forwarded by adb), keeps the screen on, and opens other links in the phone's browser.
  GitHub Actions builds it without Gradle (aapt2, javac, d8, apksigner) and the laptop installs it over adb.
- Built to be light: about 80–150 MB RAM and 0–2% CPU on the laptop, no GPU use. The glass look uses a
  backdrop blurred once instead of a live blur, so it stays smooth on old phones. Heavier checks (process
  list, brightness) only run while they're on screen. Phone input is ignored while the laptop screen is off
  or the lid is closed.
- Ghost touches (some phones register touches nobody made, often while charging) can't move the laptop's
  mouse: the touchpad locks after a minute unused, and touches a finger can't make are ignored. Each minute
  with input from the phone is noted in `dashboard.log`, so you can tell what the phone sent.
- If something goes wrong, `dashboard.log` has it: crashes, errors and freezes (with where it got stuck) are
  all written there, even when it runs hidden.

## License
[MIT](LICENSE). Copyright © 2026 Mohamed Azri.

## Credits

Icons: [Lucide](https://lucide.dev) (ISC license; some icons derived from Feather, MIT). Their license text is in `dashboard.html`.
