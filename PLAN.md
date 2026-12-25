# MaestroLauncher — Milestones

Work top to bottom. Each milestone must be runnable and verified before the next
one starts. Do not skip ahead to the GUI.

---

## M0 — Azure app registration (do this first, it blocks M2)

Not a coding task. Runs in parallel with M1.

- [x] Create an Azure app registration, "Personal Microsoft accounts only"
- [x] Redirect URI: `http://localhost:8000/callback`, under **Mobile and
      desktop applications** -- NOT "Web". A Web redirect URI makes the app a
      confidential client and Azure then rejects the login with AADSTS70002,
      demanding a client secret that this PKCE public-client flow does not use.
- [x] Submit the Minecraft API permission request form
- [x] Ship the client ID with the app; keep `.env` as a development override

The client ID is **not a secret** and is committed, in `gui_web/app.py`. An
earlier version of this note said to keep it out of the repo; that was wrong.
This is a PKCE public client -- the OAuth flow that exists specifically for
apps that cannot hold a secret, which is every desktop app, because anything
compiled into one can be read back out of it. The ID names the application and
authorises nothing by itself; the registered redirect URI and the PKCE
challenge are what stop another app from using it to obtain tokens. Desktop
clients are expected to ship theirs.

The alternative -- every person who installs this registering their own Azure
app and waiting for Mojang to approve it -- is not something anyone would do,
and would make the packaged installer useless on arrival.

`.env` is still read first, so a development build can point at a different app
registration without editing the source.

Without approval, `api.minecraftservices.com` returns 403 and login cannot work.
Approval is not instant. Submit it before writing any auth code.

---

## M1 — Install pipeline  ← start here

**Done when:** `python scripts/test_install.py` downloads 1.21.1 into `./test_mc/`
with a live progress readout and exits 0.

- [x] `core/installer.py`: list versions, check if installed, install vanilla
- [x] Progress reported through a callback, not printed from inside core
- [x] Library errors wrapped in `InstallError`
- [x] `scripts/test_install.py` passes

No auth required. Fully testable today.

---

## M2 — Microsoft login

**Done when:** `python scripts/test_login.py --login` opens a browser, completes login,
and prints the account username and UUID.

- [x] `core/auth.py` using `minecraft_launcher_lib.microsoft_account`
- [x] Local HTTP server on port 8000 to catch the redirect
- [x] Refresh token persisted to disk so login survives a restart
- [x] `AzureAppNotPermitted` surfaced as a clear message, not a traceback

## M3 — First real launch

**Done when:** vanilla 1.21.1 launches to the main menu, logged in.

- [x] `core/launch.py` builds the command and spawns the process
- [x] Configurable RAM allocation
- [x] Game stdout/stderr captured to a log file

## M4 — Fabric + Sodium

**Done when:** one function call produces a Fabric profile with Sodium installed
and it launches.

- [x] `install_fabric_loader()` in `core/installer.py` (stub already written)
- [x] Sodium jar pulled from the Modrinth API, matched to the game version
- [x] Dropped into `<dir>/mods/`

## M5 — Mod browser

**Done when:** search a term, get results, install one, and it appears in `mods/`.

- [x] `core/mods.py` — Modrinth search, version resolution, download
- [x] Filter by game version and loader
- [x] Resource packs go to `resourcepacks/`, not `mods/`

## M6 — GUI

**Done when:** the whole flow above works with zero terminal use.

- [x] CustomTkinter shell: account, version picker, play button, progress bar
- [x] All long work off the UI thread
- [x] Mod browser tab
- [x] Slice 5: import local files -- drop a jar or pack zip in and it lands in the
      right folder (`core/imports.py` + an "Add files" button)

## M7 — Ship

- [x] PyInstaller one-file build
- [x] "Not an official Minecraft product" notice in the README and About screen

---

## M8 — Web frontend

Replace the CustomTkinter GUI with an HTML/CSS/JS frontend hosted by pywebview
in a native window. `gui/` was retired once this covered it; `core/` does not
change at all. No frontend framework and no build step -- plain files.

Window opens at 1280x760, resizable, minimum 1024x640.

**Design brief** (reference: the Helios Launcher)

Full-bleed dark background. No panels, boxes or borders -- content floats
directly on the background. One large primary action; secondary items are small
icons at the edges.

- Background: pure black `#0a0a0a`, no photo.
- The wireframe logo is black-on-white at source; it is inverted to
  white-on-transparent and used as the hero image, top-left, large. It is the
  main visual on the screen.
- Type: white, thin weights, generous letter-spacing on small labels. All-caps
  for small labels, as in the reference.
- Royal blue `#2B4FD6` is the primary action colour -- PLAY and install buttons
  only.
- Minecraft grass green `#5CB85C` is for state only: progress bars, installed
  ticks, online indicators. Never for buttons.
- Everything else is white or grey on black.
- Buttons: generous corner radius, subtle lift and brightening on hover, quick
  scale-down on press. Rounded and tactile without being cartoonish -- it has to
  sit alongside the sharp cinematic layout without fighting it.

Measured contrast, so the palette is not re-litigated later: white on royal blue
6.58:1, white on black 19.8:1, green on black 7.98:1, grey `#8A8A8A` on black
5.73:1. Royal blue on black is 3.01:1, which is fine for a fill or a focus ring
but not for text -- blue is never a text colour.

Home screen: logo top-left, account placeholder top-right, large PLAY button
bottom-centre with the version selector as small text beside it, and a vertical
icon rail on the right edge for Content, Settings and About. Nothing else.

- [x] Slice 1: static shell in `gui_web/`, nothing wired to `core/`
- [x] Slice 2: version list and install wired through to `core/`
- [x] Slice 3: content browsing and local file import
- [x] Slice 4: account and launching
- [x] Retire `gui/` once the web frontend covers everything it did

---

## M9 — Reliability, mods, servers and accounts

Requested 2026-12-17. Code signing is out of scope.

### Phase 0 — Audit
- [x] Bug hunt across auth, launch, installer, downloads and UI state; fix high and medium bugs

### Phase 1 — Bug-proofing
- [x] Step 1: pre-flight check before Play and Join (disk, RAM, Java, install integrity)
- [x] Step 2: Repair button (re-verify and re-download game, Fabric, mods; user data untouched)
- [x] Step 3: Copy logs (one redacted .txt bundle, saved and copied to the clipboard)

### Phase 2 — Mods and modpacks
- [x] Step 4: mod manager (list, enable/disable, delete, update all via Modrinth)
- [x] Step 5: modpack import (.mrpack file or Modrinth link, zip-slip guarded, rolled back on failure)

### Phase 3 — Servers
- [x] Step 6: Servers tab (saved servers, live ping, Join with version-aware flags)

### Phase 4 — Accounts and skins
- [x] Step 8: multiple Microsoft accounts (migrated from the single saved login)
- [x] Step 7: skin viewer and changer for the active account

### Phase 5 — Integration
- [x] Cross-feature audit, full test run, release
- [x] Stabilize shared jobs, running-instance checks, account changes and pre-flight replay
- [x] Exercise Mods, Servers, skins and modal behavior in an isolated WebView2
- [x] v1.7.0 Step 2 — Vanilla, Fabric, Optimized, skins and multiplayer passed live testing. Optimized passed with VulkanMod disabled and C2ME enabled. Account switching had automated coverage only.
- [x] v1.7.0 Step 3 — Protect installed and disabled mods during retries, check version compatibility and run isolated regression tests
- [x] Verify a fresh installation and an upgrade from v1.5.0 on separate Windows runners, including startup, exit and preservation of test data

## M10 — Instances and local backups

- [x] Create and rename private Vanilla and Fabric instances with stable server links
- [x] Duplicate or export JAR and ZIP content as a private .mrpack, without worlds or accounts
- [x] Choose per-instance memory and Java for Play, Join and pre-flight
- [x] Manage local resource packs and shaders and show recently played instances
- [x] Verify local world backups on demand and before detected world format upgrades

## M11 — Appearance and activity

- [x] Add background themes, dimming and reduced motion
- [x] Show download sizes, session activity and release notes with offline feedback
- [x] Polish the desktop layout, keyboard navigation and version picker performance

## M12 — Friends

- [x] Engine: per-account identity, heartbeats, Away detection, strict address checks (`core/friends.py`, `core/idle.py`)
- [x] Service for Cloudflare Workers + D1, tested locally (`backend/`, setup steps in `wrangler.toml`)
- [x] Friends tab: status, requests by code, privacy choices, Join with version matching
- [x] Invite a friend to your server (popup with Join), and check every 10 seconds while the launcher is in front
- [x] Remove joined servers and friend codes from support bundles
- [x] Deploy the service and set `SERVICE_URL` in `gui_web/api_friends.py`
- [ ] Live check with two PCs and two accounts: add, Online/Away/Offline, Appear offline, share, invite, Join on 1.20+ and an older version

## M13 — Bug hunt, reliability and CI

Requested 2026-12-22 as one run, M13 to M17 in order. Code signing is out of scope.

- [x] CI runs every headless test script before a release, not only six
- [x] A test reproduces a mod installed without the mod it requires
- [x] Update all stays on stable releases unless the installed file is already a beta or alpha
- [x] No button or input stays disabled after a failed or rejected call
- [x] Leftover `.candidate-*` folders from killed mod installs are removed safely
- [x] Friends stays well inside the free tier with 100 players in the background for 8 hours a day
- [x] Friends, login checks, idle time and downloads survive sleep and wake
- [x] Hotel Wi-Fi pages, proxies and stalled connections give a clear error, never a bad file
- [x] Full disk, locked files, OneDrive, removed monitors and 150-200% scaling
- [x] Day-long sessions, 300+ mods, 100+ servers and large worlds stay responsive
- [x] Upgrades from 1.5, 1.6 and 1.7 keep settings, accounts, servers and instances

## M14 — Mods and packs

- [x] Install required mods automatically, with a preview and rollback
- [x] Check for missing required mods before Play, with Install missing
- [x] Undo last update
- [x] Mod browser: Load more, sorting, categories and mod details
- [x] Update an imported modpack, keeping worlds, settings and added mods
- [x] Find the bad mod: guided halving after a crash, original mods always restored

## M15 — Worlds, instances and storage

- [x] Delete an instance without touching shared worlds
- [x] Restore a world backup, protecting the current world first
- [x] Worlds tab: back up, restore, duplicate, delete, play
- [x] Storage cleaner
- [x] Screenshot gallery
- [x] Instance icons and desktop shortcuts

## M16 — Friends extras and everyday use

- [x] "Friend is online" notification, off by default
- [x] Nicknames and favourites, kept on this PC only
- [ ] Discord status, off by default (built; waits for a Discord application ID, see `gui_web/api_options.py`)
- [x] Same mods as my friend
- [x] Keep running in the system tray
- [x] Snapshots, off by default
- [x] Window size, fullscreen and Java options
- [x] Plain-language crash help with one-click fixes
- [x] First-start guide

## M17 — More loaders and languages

- [x] Forge, NeoForge and Quilt, as far as `minecraft-launcher-lib` supports them
- [x] Greek and other languages, with English as the fallback

## M18 — Import a world, capes, starter bundles (v1.10.0)

- [x] Import a world from a .zip in the Worlds tab: drop or choose, look inside first, pick the instance, never overwrite
- [x] Warn when the world is newer than the instance's Minecraft
- [x] Capes in the Skin panel: see an owned cape on the back, wear it or take it off
- [ ] Change a cape by hand with an account that owns one (only tested with stand-ins)
- [x] Starter bundles in Content: Best FPS, Looks pretty, Quality of life, with what fits the version and loader

## M19 — Copy settings, newer Minecraft, other launchers (v1.11.0)

- [x] Copy settings from another instance, into a new or an existing one, with undo and a warning when they are from a newer Minecraft
- [x] Check every mod for a newer Minecraft on Modrinth: Ready, Beta only, Not yet, Unknown
- [x] Make an upgraded copy with the ready mods and what they require; worlds only when asked
- [x] Import from Prism Launcher, MultiMC and CurseForge: find or choose, preview, copy, cancel
- [ ] Import by hand from a PC with each of those launchers installed (only tested with made-up folders and public instance files)

## M20 — Live game log, automatic world backups (not released yet)

- [x] Game log panel: follows the running or last game, search, warnings and errors, copy, no logins or server addresses
- [x] Automatic backups of the worlds played, after a normal close: off by default, the newest 3 of each world, never deletes other backups
- [x] Play and other jobs go before an automatic backup
- [ ] Try both by hand with a real game (only tested with stand-ins and copies of real worlds and logs)
