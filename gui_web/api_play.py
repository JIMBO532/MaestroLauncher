"""Play: the login, the checks before it, starting the game, watching it, and explaining a crash."""

from __future__ import annotations

import ctypes
import dataclasses
import logging
import os
import re
import time
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from core import accounts, backups, badmod, crashhelp, disk, gameoptions, installer, instances, launch, loaders, logbundle, mods, mrpack, preflight, profiles, winpath, worlds
from core.accounts import AccountNeedsSignIn
from core.auth import Account, AuthError
from core.installer import InstallError, Progress
from core.launch import LaunchError
from core.mods import ModError

LOG = logging.getLogger("maestro")

# core.launch.RunningGame.wait() returning 0 is not a success signal -- the
# game exits 0 even when it never created a window, a fact this launcher
# already knew and forgot the moment Play grew a real implementation. It
# reported the process as "running" the instant it spawned, which is also
# true one line before a crash. scripts/test_launch.py verifies a real
# launch by reading the log instead, so this reuses its definition of
# "reached the main menu" rather than inventing a second one.
#
# The sound engine and the GUI texture atlas are both built while the main
# menu is constructed, so either arriving in the log is enough on its own.
MENU_MARKERS = ("Sound engine started", "OpenAL initialized", "textures/atlas")

# Generous on purpose: assets are already on disk by the time Play calls
# this (installing happens first), but a cold JVM, shader compilation or a
# slow machine can still take real time to get from spawn to menu.
PLAY_MENU_TIMEOUT_S = 90.0

# Minecraft writes this exact line, split across two "#@!@#" markers, when it
# crashes during startup -- the path after it is the crash report to point
# someone at instead of a bare "it didn't start".
_CRASH_REPORT_RE = re.compile(r"Crash report saved to:\s*#@!@#\s*(.+)")


def _same_path(first: Path, second: Path) -> bool:
    try:
        return os.path.normcase(str(Path(first).resolve())) == os.path.normcase(str(Path(second).resolve()))
    except OSError:
        return os.path.normcase(str(first)) == os.path.normcase(str(second))


class _LogTail:
    """Follows the game's log. Each part is read once, whatever its size: a game
    that logs an error every frame writes gigabytes over an evening."""

    CHUNK = 1024 * 1024
    OVERLAP = 4096  # A line cut in two by the last read is still found whole.

    def __init__(self, path: Path) -> None:
        self.path = path
        self._position = 0
        self._end = b""

    def read(self) -> Iterator[str]:
        """What came in since last time, in pieces. Nothing while there is no log yet."""
        while True:
            try:
                with self.path.open("rb") as handle:
                    handle.seek(self._position)
                    data = handle.read(self.CHUNK)
            except OSError:
                return
            if not data:
                return
            self._position += len(data)
            text = self._end + data
            self._end = text[-self.OVERLAP:]
            yield text.decode("utf-8", errors="replace")


def _close_game_log(game: launch.RunningGame) -> None:
    """Make sure the launcher's own handle on a finished game's log is
    closed. Nothing here ever wait()s on the game, and a handle left open
    per launch adds up over a long session."""
    try:
        game.wait(timeout=1.0)
    except Exception:  # noqa: BLE001 -- a still-running game or a closed handle: nothing to do
        pass


def _is_crash_report(path: Path, game_directory: Path) -> bool:
    """Whether a path the log named is a report of this game's. Anyone on a server can write such a line."""
    try:
        return (path.suffix.lower() == ".txt" and path.is_file()
                and path.resolve().parent == (game_directory / "crash-reports").resolve())
    except (OSError, ValueError):
        return False


class PlayApi:
    """Mixed into app.Api."""

    # -- play ----------------------------------------------------------------

    def _signed_in(self) -> bool:
        """An account Play can use: a live session, or the active saved
        account kept while offline (see _restore_account) that Play renews
        first."""
        return self._account is not None

    def _session_for_play(self, account: Account, directory: Path) -> Optional[Account]:
        """The account to launch with, renewed first if its token is old.

        Returns None, having said why, when they have to sign in again.
        Offline is not that: a token that cannot be renewed for lack of a
        network still starts single-player.
        """
        obtained = self._account_obtained
        stale = obtained is not None and time.monotonic() - obtained > self._x_app().ACCESS_TOKEN_MAX_AGE_S
        if account.access_token and not stale:
            return account
        client_id = self._x_app()._client_id()
        if client_id is None:
            return account if account.access_token else self._offline(account)

        self._status("Checking your Minecraft login...")
        try:
            renewed = accounts.ensure_fresh(client_id, directory, account.uuid)
        except (AccountNeedsSignIn, accounts.AccountNotFound):
            with self._folder_lock:
                if self._account is account:
                    self._set_account(None)
            self._push("account", "onSignedOut", {"message": None})
            self._push_accounts(directory)
            self._failed(
                "Your Minecraft login has expired. Click Sign in at the top, then press Play again."
            )
            return None
        except AuthError as exc:
            if account.access_token:
                LOG.warning("Could not renew the login before Play; using the current one: %s", exc)
                return account
            if self._x_app()._is_network_failure(exc):
                return self._offline(account)
            self._failed(f"Could not check your Minecraft login: {exc} Click Sign in, then press Play again.")
            return None

        with self._folder_lock:
            # Not if they switched account (or changed folder) meanwhile:
            # that would swap the account back behind their back.
            if self._account is account:
                self._set_account(renewed)
        return renewed

    def _offline(self, account: Account) -> Account:
        self._status("Microsoft cannot be reached -- starting offline. Multiplayer needs the internet.")
        return dataclasses.replace(account, access_token=self._x_app().OFFLINE_ACCESS_TOKEN)

    @staticmethod
    def _parse_join(join: object) -> tuple[Optional[tuple[str, int]], Optional[str]]:
        """``{"host": str, "port": int}`` -> ``(host, port)``, or an error."""
        if join is None:
            return None, None
        if not isinstance(join, dict):
            return None, "That server address could not be read. Check it and click Join again."
        host = join.get("host")
        port = join.get("port")
        if isinstance(port, str) and port.strip().isdigit():
            port = int(port.strip())
        if not isinstance(host, str) or not host.strip():
            return None, "The server has no address. Edit it and add one, then click Join again."
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return None, "The server's port must be a number from 1 to 65535. Edit it and click Join again."
        return (host.strip(), port), None

    def play(
        self,
        version: str,
        variant: str,
        memory_mb: int,
        join: Optional[dict] = None,
        accept_warnings: bool = False,
    ) -> dict:
        """Install the chosen version if it is missing, check it, then launch it.

        One press for the whole thing: whether the files happen to be on
        disk already is not a decision worth making anyone take.

        ``variant`` is "fabric", "optimized", "vanilla" or "pack:<instance
        folder>" for an imported modpack. ``join`` is None or ``{"host": str,
        "port": int}`` to join that server once the game has loaded. The
        pre-flight check runs first; warnings stop the launch unless
        ``accept_warnings`` (the checklist's "Launch anyway"), blockers always.
        """
        # Only whether it is a Join: the address may be a friend's, and this log
        # goes into support bundles.
        # This entry is logged unconditionally, before any of the checks
        # below, so a press that produces no visible result at all still
        # proves the call reached Python and shows exactly which check (if
        # any) turned it away.
        LOG.info(
            "play() called: version=%r variant=%r memory_mb=%r join=%r accept_warnings=%r",
            version, variant, memory_mb, join is not None, accept_warnings,
        )
        if not self._x_app()._known_variant(variant):
            LOG.warning("play() refused: unknown variant %r.", variant)
            return {"ok": False, "error": f"unknown variant: {variant}"}
        if not version and not self._x_app()._is_pack(variant):
            LOG.warning("play() refused: no version selected.")
            return {"ok": False, "error": "Pick a version first."}
        world = join.get("world") if isinstance(join, dict) else None
        if world is not None:
            if not isinstance(world, str) or not world or Path(world).name != world or len(world) > 255:
                return {"ok": False, "error": "Refresh the list of worlds, then try again."}
            join = None
        join_target, join_error = self._parse_join(join)
        if join_error:
            LOG.warning("play() refused: %s", join_error)
            return {"ok": False, "error": join_error}
        if not self._signed_in():
            LOG.warning("play() refused: not signed in (account=%r).", self._account)
            return {
                "wait": self._restoring,
                "ok": False,
                "error": "Sign in first -- Minecraft will not start without an account.",
            }
        try:
            memory = int(memory_mb or launch.DEFAULT_MEMORY_MB)
        except (TypeError, ValueError):
            memory = launch.DEFAULT_MEMORY_MB
        if memory < launch.MINIMUM_MEMORY_MB:
            memory = launch.DEFAULT_MEMORY_MB
        if not self._claim():
            LOG.warning("play() refused: another job is already running.")
            return {"ok": False, "error": "Something else is still running."}
        if self._restoring:
            self._release()
            return {"ok": False, "wait": True, "error": "Still checking your saved login. Try Play again in a moment."}
        if self._game_running():
            self._release()
            return {
                "ok": False,
                "error": "Minecraft is already running. Close it before starting it again." if self._game else
                         "Minecraft is still open from before. Close it first. If you can't see it, end Java in Windows' Task Manager.",
            }
        # Checked again now the flag is held: a folder change that landed
        # between the check above and the claim signed the old login out,
        # and from here on nothing can change folder (or account) under it.
        if not self._signed_in():
            LOG.warning("play() refused: the game folder changed and signed out first.")
            self._release()
            return {
                "ok": False,
                "error": "Sign in first -- Minecraft will not start without an account.",
            }
        return self._start_job(
            "maestro-play", self._play_worker, version, variant, memory, join_target, bool(accept_warnings), world
        )

    # -- modpacks as versions ------------------------------------------------

    def _find_pack(self, variant: str, directory: Path) -> mrpack.PackInstance:
        """The installed pack a "pack:<folder>" variant names."""
        folder = variant[len(self._x_app().PACK_VARIANT_PREFIX):]
        for pack in mrpack.list_packs(directory):
            if pack.directory.name == folder:
                return pack
        raise LaunchError(
            "That modpack is not installed in this game folder any more. Pick another "
            "version, or import the pack again."
        )

    def _pack_entries(self, directory: Path) -> list[dict]:
        """Installed packs for the version selector."""
        try:
            packs = mrpack.list_packs(directory)
        except Exception:  # noqa: BLE001 -- a broken pack must not hide the version list
            LOG.exception("Listing modpacks in %s failed", directory)
            return []
        return [self._with_icon(self._pack_entry(pack), pack.directory) for pack in packs]

    def _pack_entry(self, pack: mrpack.PackInstance) -> dict:
        return {
            "variant": self._x_app().PACK_VARIANT_PREFIX + pack.directory.name,
            "label": f"{pack.name} · {pack.minecraft_version}",
            "name": pack.name,
            "version": pack.minecraft_version,
            "loader": pack.loader,
        }

    def _ensure_pack_profile(
        self, pack: mrpack.PackInstance, directory: Path, report: Callable[[Progress], None]
    ) -> str:
        """The profile a pack launches, installed again if the game folder
        lost it (or never finished downloading it)."""
        minecraft = pack.minecraft_version
        if not installer.is_installed(minecraft, directory) or not installer.version_files_complete(
            minecraft, directory
        ):
            self._status(f"Installing Minecraft {minecraft} for {pack.name}...")
            installer.install_version(minecraft, directory, on_progress=report)
        profile = pack.version_id_to_launch
        if installer.is_installed(profile, directory) and (
                profile == minecraft or installer.version_files_complete(profile, directory)):
            self._status(f"{pack.name} is ready.")
            return pack.version_id_to_launch
        if pack.loader_version:
            self._status(f"Installing {loaders.label(pack.loader)} for {pack.name}...")
            return installer.install_loader(
                pack.loader, minecraft, directory, loader_version=pack.loader_version, on_progress=report
            )
        return minecraft

    def _game_running(self) -> bool:
        game = self._game or self._earlier
        if game is None:
            return False
        try:
            running = game.is_running()
            if not running and game is self._earlier:
                self._earlier = None
            return running
        except Exception:
            # A failed poll is not proof of exit. Protect the game until
            # the watcher or a later poll can confirm that it has closed.
            LOG.warning("Could not check the Minecraft process", exc_info=True)
            return True

    def _open_instance(self) -> Optional[Path]:
        earlier = self._earlier
        return self._running_instance or (earlier.instance if earlier and self._game is None else None)

    def _instance_running(self, path: Path) -> bool:
        """Vanilla and Fabric can name the same instance, including through a junction."""
        running = self._open_instance()
        return (running is None or _same_path(running, path)) and self._game_running()

    def _require_idle(self, instance: Path) -> None:
        if self._instance_running(instance):
            raise InstallError("Close Minecraft first, then try changing this instance again.")
        if badmod.active(instance):
            raise InstallError(badmod.BUSY)

    def _shared_data_running(self, directory: Path) -> bool:
        """A different built-in version can still be using the same packs or saves."""
        running = self._open_instance()
        if running is None:
            return self._game_running()
        return (not running.name.startswith((instances.FOLDER_PREFIX, mrpack.PACK_DIR_PREFIX))
                and _same_path(running.parent, directory / installer.INSTANCES_DIRNAME)
                and self._game_running())

    # -- pre-flight -----------------------------------------------------------

    def _preflight_passes(
        self,
        request: dict,
        directory: Path,
        profile_id: str,
        variant: str,
        memory_mb: int,
        instance: Path,
        accept_warnings: bool,
        java: Optional[str] = None,
        first: Optional[preflight.PreflightCheck] = None,
    ) -> bool:
        """Run the pre-flight checks. True to go on launching.

        Anything to show goes to the page as a checklist, and the launch
        stops there: the page offers the fixes, "Launch anyway" for warnings
        only, and calls play() again. All-ok shows nothing at all.
        """
        self._status("Checking everything is ready to play...")
        try:
            result = preflight.run_preflight(
                directory, profile_id, variant, memory_mb, instance,
                **({"java_executable": java} if java else {}),
            )
        except Exception:  # noqa: BLE001 -- the checks failing must not be what stops a launch
            LOG.exception("Pre-flight checks failed to run for %s", profile_id)
            return True
        if first is not None:
            result.checks.insert(0, first)
        LOG.info("Pre-flight for %s: %s", profile_id, preflight.summarize(result.checks))
        if result.status == preflight.OK:
            return True
        if result.status == preflight.WARN and accept_warnings:
            LOG.info("Launching %s despite pre-flight warnings, as asked.", profile_id)
            return True
        self._push("preflight", "onResult", {**result.to_dict(), "request": request})
        return False

    def _snapshot_warning(self, version: str, sources: Sequence[Path]) -> Optional[preflight.PreflightCheck]:
        """Said once for each snapshot, and only when there is a world to lose."""
        if not installer.is_snapshot(version) or version in self._x_app()._known_snapshots():
            return None
        if not any((world / "level.dat").is_file() for saves in sources if saves.is_dir() for world in saves.iterdir()):
            return None
        return preflight.PreflightCheck(
            "snapshot", preflight.WARN, "This is a snapshot",
            f"{version} is a test version. A world opened in it can break, and older versions can't open it "
            "afterwards. Back up your worlds first: Instances > Worlds > Back up.",
        )

    def _remember_snapshot(self, version: str) -> None:
        self._x_app()._write_setting("snapshotsKnown", [*self._x_app()._known_snapshots(), version][-200:])

    def _play_worker(
        self,
        version: str,
        variant: str,
        memory_mb: int,
        join: Optional[tuple[str, int]] = None,
        accept_warnings: bool = False,
        world: Optional[str] = None,
    ) -> None:
        LOG.info(
            "Play worker started: version=%s variant=%s memory_mb=%s join=%s",
            version, variant, memory_mb, join is not None,
        )
        account = self._account
        directory = self._directory
        if account is None:
            # play() checked under the busy flag, but never trust it blindly:
            # a None here used to surface as "'NoneType' has no attribute".
            self._failed("Sign in first -- Minecraft will not start without an account.")
            return
        report = self._reporter()
        request = {
            "version": version,
            "variant": variant,
            "memoryMb": memory_mb,
            "join": {"host": join[0], "port": join[1]} if join else {"world": world} if world else None,
        }

        try:
            prefs = profiles.settings(self._x_app().data_dir(), directory, version, variant)
            if prefs["memoryMb"]:
                memory_mb = request["memoryMb"] = prefs["memoryMb"]
                request["instanceMemory"] = True
            java = prefs["java"]
            if prefs.get("invalidJava") or (java and not Path(java).is_file()):
                raise LaunchError("Your selected Java is missing. Open Instances and reset Java to Automatic.")
            pack: Optional[mrpack.PackInstance] = None
            if instances.is_named(variant):
                item = instances.get(directory, variant)
                if item.version != version:
                    raise LaunchError("This instance changed. Select it again beside Play.")
                profile_id = self._ensure_instance_profile(item, directory, report)
                game_directory, check_variant = item.directory, item.loader
            elif self._x_app()._is_pack(variant):
                pack = self._find_pack(variant, directory)
                profile_id = self._ensure_pack_profile(pack, directory, report)
                # A pack is its own world: its saves, options and screenshots
                # stay inside its folder. Linking the shared ones in would set
                # aside what the pack shipped (its options.txt, its own
                # resource packs), which is exactly what not to lose.
                game_directory = pack.directory
                check_variant = pack.loader
            else:
                profile_id = self._ensure_profile(version, variant, directory, report)
                # Every version launches in its own directory. Mods belong to
                # a game version, and two versions sharing one mods folder is
                # what makes Fabric refuse to start. Vanilla uses the same
                # one: it ignores mods/, and the shared worlds come along.
                game_directory = installer.instance_directory(profile_id, directory)
                check_variant = variant

            # After the install, so the checks that read the installed version
            # (Java, integrity) see what is actually about to run.
            sources = ([game_directory / "saves"] if self._x_app()._private_variant(variant)
                       else backups.shared_saves(directory, game_directory))
            snapshot = self._snapshot_warning(version, sources)
            if not self._preflight_passes(
                request, directory, profile_id, check_variant, memory_mb, game_directory, accept_warnings, java, snapshot
            ):
                LOG.info("Play stopped at the pre-flight checklist for %s.", profile_id)
                self._status("")
                return
            if snapshot is not None and accept_warnings:
                self._remember_snapshot(version)

            # After the install rather than before it: the world format
            # comes from the client jar, so a
            # version being installed by this very press would otherwise
            # never get its warning.
            if not all(self._confirm_world_state(profile_id, directory, saves) for saves in sources):
                LOG.info("Play cancelled at the world warning for %s.", profile_id)
                self._result("Launch cancelled.")
                return

            account = self._session_for_play(account, directory)
            if account is None:
                return

            self._status(f"Starting {pack.name if pack else 'Minecraft ' + profile_id}...")

            if self._x_app()._private_variant(variant):
                game_directory.mkdir(parents=True, exist_ok=True)
            else:
                # Worlds, settings and packs are shared across versions; only
                # mods are not. Relinking before every launch keeps an
                # instance made before this existed in step with one made
                # after. It also creates the instance folder, repairing
                # whatever is in the way first -- a plain mkdir here would
                # fail on a stray file before it could.
                for note in installer.link_shared_data(game_directory, directory):
                    self._status(note)

            if world and not (launch.can_open_world(profile_id, directory, world)
                              and (game_directory / "saves" / world / "level.dat").is_file()):
                self._notice("Minecraft can't open this world by itself here. Pick it under Singleplayer.")
                world = None

            if prefs["window"]:
                try:
                    gameoptions.set_fullscreen(game_directory, prefs["window"] == gameoptions.FULLSCREEN)
                except instances.InstanceError as exc:
                    self._notice(str(exc))  # Not worth keeping anyone from playing.
            size = gameoptions.size(prefs["window"])
            java_options = prefs["javaOptions"].split()

            # Logged (not shown as status) because this is the exact call that
            # either produces a game log or doesn't -- the detail a bare
            # exception message below would otherwise lose.
            LOG.info(
                "Constructing launch command: profile=%s directory=%s game_directory=%s "
                "memory_mb=%s join=%s",
                profile_id,
                directory,
                game_directory,
                memory_mb,
                join is not None,
            )
            # Record before launch, since even a failed launch can write logs.
            if account.access_token and account.access_token != self._x_app().OFFLINE_ACCESS_TOKEN:
                with self._folder_lock:
                    self._session_tokens.add(account.access_token)
            game = launch.launch(
                profile_id,
                directory,
                account.username,
                account.uuid,
                account.access_token,
                memory_mb=memory_mb,
                game_directory=game_directory,
                join=join,
                **({"world": world} if world else {}),
                **({"resolution": size} if size else {}),
                **({"jvm_arguments": java_options} if java_options else {}),
                **({"java_executable": java} if java else {}),
            )
        except (InstallError, ModError, LaunchError, instances.InstanceError) as exc:
            LOG.exception("Play failed for %s/%s", version, variant)
            self._failed(f"Could not start the game: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("Play failed unexpectedly for %s/%s", version, variant)
            if getattr(exc, "winerror", None) == 448:
                self._failed(
                    winpath.LINKS_BLOCKED if winpath.redirection_guarded() else
                    "Windows blocked a folder link in this installation (error 448). "
                    "Check the selected game folder and use the Windows account that created it. "
                    "Keep your saves and backups in place."
                )
                return
            self._failed(f"Could not start the game: {exc}")
            return

        self._friends_launched(game, account.uuid, version, variant, directory, join)
        with self._busy_lock:
            self._game = game
            self._running_instance = game_directory
        try:
            launch.remember_game(self._x_app().data_dir() / self._x_app().RUNNING_FILE, game, game_directory)
        except Exception:  # noqa: BLE001 -- only a launcher that is closed and opened again misses it
            LOG.warning("Could not note which game is running.", exc_info=True)
        self._crash_report = None
        self._last_launch = {
            "directory": directory,
            "version": profile_id,
            "variant": check_variant,
            "gameDirectory": game_directory,
            "memoryMb": memory_mb,
            "history": (version, variant),
            "java": java,
            "game": game,
        }
        self._push("play", "onLaunching", {"profile": profile_id, "pid": game.pid})
        self._status(f"Waiting for {profile_id} to reach the main menu...")
        try:
            outcome, detail = self._await_game_start(game)
        except Exception:  # noqa: BLE001 -- keep watching in the background instead
            LOG.exception("Watching %s start failed", profile_id)
            outcome, detail = "timeout", None

        if outcome == "menu":
            self._mark_playing(game)
            self._push(
                "job",
                "onPlayStarted",
                {"profile": profile_id, "pid": game.pid, "logPath": str(game.log_path)},
            )
            self._result(f"Minecraft {profile_id} is running (pid {game.pid}).")
            self._push("play", "onPlaying", {"profile": profile_id, "pid": game.pid})
            self._watch_until_exit(game, profile_id, game_directory)
        elif outcome in ("crashed", "exited"):
            crash = self._report_game_death(
                game, profile_id, game_directory, outcome, detail, started=False
            )
            self._after_death(game, profile_id, crash)
            return
        else:  # "timeout" -- still running, genuinely unknown either way
            self._status(
                f"Minecraft {profile_id} (pid {game.pid}) is taking a while to start. "
                f"Log: {game.log_path}"
            )
            # The job itself gives up here (the busy lock releases below like
            # any other finished job), but the Play button still needs an
            # answer eventually -- keep reading the log in the background,
            # unbounded this time, purely to resolve that.
            self._watch_after_timeout(game, profile_id, game_directory)

    def _game_exited(self, game: launch.RunningGame, profile_id: str) -> None:
        """Tell the Play button, and stop calling the instance busy."""
        with self._busy_lock:
            session = self._play_sessions.pop(id(game), None)
            current = self._game is None or self._game is game
            if self._game is game:
                self._running_instance = None
                self._game = None
        if session:
            self._save_playtime(session, final=True)
        if current:
            self._push("play", "onExited", {"profile": profile_id, "pid": game.pid})

    def _mark_playing(self, game: launch.RunningGame) -> None:
        with self._busy_lock:
            context = self._last_launch
            if self._game is not game or not context or "history" not in context:
                return
            try:
                session = profiles.Session(
                    self._x_app().data_dir(), context["directory"], *context["history"], time.monotonic(), int(time.time())
                )
            except OSError:
                LOG.warning("Launcher data unavailable. Skipping play history for this game.")
                return
            self._play_sessions[id(game)] = session
        self._save_playtime(session)

    @staticmethod
    def _save_playtime(session: profiles.Session, *, final: bool = False) -> None:
        try:
            session.checkpoint(final=final)
        except Exception:
            # Unwritable launcher data must never interfere with the game watcher.
            LOG.warning("Could not save play history.", exc_info=True)

    def _after_death(self, game: launch.RunningGame, profile_id: str, crash: dict) -> None:
        """Free the instance and offer help, but only once the game is really gone.

        Some mods catch a crash and play on after the report is written.
        """
        def end() -> None:
            self._wait_for_exit(game)
            _close_game_log(game)
            self._game_exited(game, profile_id)
            self._offer_help(crash)

        if not self._game_running():
            end()
        elif not self._spawn("maestro-play-watch", end)["ok"]:
            self._watch_failed(game, profile_id)

    def _wait_for_exit(self, game: launch.RunningGame) -> None:
        while self._game is game and self._game_running():
            session = self._play_sessions.get(id(game))
            if session:
                self._save_playtime(session)
            time.sleep(2.0)

    def _watch_after_timeout(
        self, game: launch.RunningGame, profile_id: str, game_directory: Path
    ) -> None:
        """Background continuation of _await_game_start() past its own
        deadline, for the Play button's benefit -- and, if the game dies
        instead of reaching the menu, to still say so."""

        def run() -> None:
            crash: Optional[dict] = None
            try:
                outcome, detail = self._await_game_start(game, timeout_s=None)
                if outcome == "menu":
                    self._mark_playing(game)
                    self._push("play", "onPlaying", {"profile": profile_id, "pid": game.pid})
                    self._watch_until_exit(game, profile_id, game_directory)
                    return
                # "crashed" or "exited" -- either way, not running any more
                crash = self._report_game_death(
                    game, profile_id, game_directory, outcome, detail, started=False
                )
            except Exception:  # noqa: BLE001 -- the Play button must still hear back
                LOG.exception("Watching %s past its start timeout failed", profile_id)
            self._wait_for_exit(game)  # A mod can catch a crash and play on.
            _close_game_log(game)
            self._game_exited(game, profile_id)
            self._offer_help(crash)

        if not self._spawn("maestro-play-watch", run)["ok"]:
            self._watch_failed(game, profile_id)

    def _watch_until_exit(
        self, game: launch.RunningGame, profile_id: str, game_directory: Path
    ) -> None:
        """Once a launch has reached the main menu, this is the only thing
        left to track: tell the Play button when the game actually closes,
        and say so if it crashed rather than being quit."""

        try:
            worlds_of = self._backup_wanted_after(game, game_directory)
        except Exception:  # noqa: BLE001 -- the Play button must still hear back
            LOG.exception("Looking for the worlds of %s failed", profile_id)
            worlds_of = None

        def run() -> None:
            self._wait_for_exit(game)
            crash: Optional[dict] = None
            quit_normally = False
            try:
                code = game.process.poll()
                if code != 0 or launch.find_crash_report(game_directory, game.started_at):
                    crash = self._report_game_death(
                        game, profile_id, game_directory, "exited", str(code), started=True
                    )
                quit_normally = crash is None
            except Exception:  # noqa: BLE001 -- the Play button must still hear back
                LOG.exception("Reporting how %s exited failed", profile_id)
            # The launcher's copy of the log handle; the game had its own.
            _close_game_log(game)
            self._game_exited(game, profile_id)
            self._offer_help(crash)
            if quit_normally and worlds_of:  # Never after a crash: a damaged world must not push out a good copy.
                self._back_up_played(*worlds_of, game.started_at)

        if not self._spawn("maestro-play-watch", run)["ok"]:
            self._watch_failed(game, profile_id)

    def _watch_failed(self, game: launch.RunningGame, profile_id: str) -> None:
        # Restore the button without discarding the process. A subsequent
        # Play or write must still poll it before accessing the instance.
        with self._busy_lock:
            self._play_sessions.pop(id(game), None)
        self._push("play", "onWatchFailed", {"profile": profile_id, "pid": game.pid})
        self._failed("Could not monitor Minecraft. Close the game before pressing Play again.")

    def _report_game_death(
        self,
        game: launch.RunningGame,
        profile_id: str,
        game_directory: Path,
        outcome: str,
        detail: Optional[str],
        started: bool,
    ) -> dict:
        """Put why the game died in the status line, as an error. Returns
        ``{"message": str, "report": Optional[Path], "game": game}`` for the help card.

        ``detail`` is the report path the log named (``outcome="crashed"``)
        or the exit code (``"exited"``). A game that exits without logging
        the crash line may still have written a report, so the game folder
        is checked for one newer than the launch either way.
        """
        try:
            return self._describe_game_death(
                game, profile_id, game_directory, outcome, detail, started
            )
        except Exception:  # noqa: BLE001 -- saying something beats saying nothing
            LOG.exception("Describing how %s stopped failed", profile_id)
            message = f"Minecraft {profile_id} stopped. Log: {game.log_path}"
            self._failed(message)
            return {"message": message, "report": None, "game": game}

    def _describe_game_death(
        self,
        game: launch.RunningGame,
        profile_id: str,
        game_directory: Path,
        outcome: str,
        detail: Optional[str],
        started: bool,
    ) -> dict:
        report: Optional[Path] = None
        if outcome == "crashed" and detail and _is_crash_report(Path(detail), game_directory):
            report = Path(detail)
        if report is None:
            report = launch.find_crash_report(game_directory, game.started_at)

        when = "" if started else " while starting"
        if report is not None:
            reason = logbundle.redact(launch.summarize_crash_report(report) or "", self._session_tokens)
            because = f": {reason}" if reason else ""
            because += "" if because.endswith(".") else "."
            message = f"Minecraft {profile_id} crashed{when}{because} Crash report: {report}"
        elif outcome == "crashed":
            message = f"Minecraft {profile_id} crashed{when}. Log: {game.log_path}"
        elif started:
            message = (
                f"Minecraft {profile_id} closed unexpectedly (exit code {detail}). "
                f"Log: {game.log_path}"
            )
        else:
            message = (
                f"Minecraft {profile_id} exited before reaching the main menu "
                f"(exit code {detail}). Log: {game.log_path}"
            )
        self._failed(message)
        return {"message": message, "report": report, "game": game}

    def _offer_help(self, crash: Optional[dict]) -> None:
        """Show the crash card: what happened, "Copy logs for help" and, when
        there is one, "Open crash report". Nothing when the game was quit."""
        if self._ask_about_test(crash is not None):
            return
        if crash is None:
            return
        report = crash.get("report")
        self._crash_report = report
        self._push(
            "play",
            "onCrashed",
            {"message": crash.get("message") or "Minecraft stopped unexpectedly.", "hasReport": report is not None,
             "findBadMod": self._can_find_bad_mod(), **self._crash_help(crash)},
        )

    def _crash_help(self, crash: dict) -> dict:
        """What the crash card says in plain words, and the button that goes with it."""
        self._crash_config = None
        context = self._last_launch
        if not context or "history" not in context or crash.get("game") is None:
            return {}
        if context.get("game", crash["game"]) is not crash["game"]:
            return {}  # Another one was started meanwhile. Its settings are not this game's.
        version, variant = context["history"]
        game = crash["game"]
        try:
            prefs = profiles.settings(self._x_app().data_dir(), context["directory"], version, variant)
            found = crashhelp.diagnose(
                game.log_path, crash.get("report"), context["gameDirectory"], game.pid,
                own_java=bool(context.get("java")), java_options=bool(prefs["javaOptions"]), modded=context["variant"] != "vanilla",
            )
        except Exception:  # noqa: BLE001 -- the card without it still helps
            LOG.exception("Reading why the game stopped failed")
            return {}
        if found is None:
            return {}
        LOG.info("The game stopped because: %s", found.id)
        fix, memory = found.fix, 0
        if fix == crashhelp.MEMORY:
            memory = self._more_memory(context["memoryMb"])
            fix = fix if memory else ""
        self._crash_config = found.config
        text = found.text if fix or found.fix != crashhelp.MEMORY else f"{found.text} This PC has no more to give it. Lower the render distance, or use fewer mods."
        return {"why": text, "fix": fix, "memoryMb": memory,
                "request": {"version": version, "variant": variant, "instanceMemory": bool(prefs["memoryMb"])}}

    @staticmethod
    def _more_memory(current: int) -> int:
        """2 GB more than it had, as long as Windows keeps enough. 0 when there is no more."""
        status = preflight.memory_status()
        if status is None:
            return 0
        most = min(status[0] - preflight.WINDOWS_COMFORT_MB, profiles.MAX_MEMORY_MB)
        wanted = min(current + 2048, most - most % 512)
        return wanted if wanted >= current + 512 else 0

    def crash_reset_config(self) -> dict:
        """Move the damaged settings file the crash card named out of the way, and only that."""
        config = self._crash_config
        if config is None:
            return {"ok": False, "error": "Nothing to reset any more."}
        if self._game_running():
            return {"ok": False, "error": "Close Minecraft first."}
        try:
            crashhelp.set_aside(config)
        except OSError as exc:
            return {"ok": False, "error": f"Could not move {config.name}. {disk.explain(exc)}"}
        self._crash_config = None
        return {"ok": True, "text": f"Moved {config.name} out of the way. Press Play to try again."}

    def open_crash_report(self) -> dict:
        """Open the last crash report the launcher found, and only that."""
        report = self._crash_report
        if report is None or not report.is_file():
            return {"ok": False, "error": "That crash report is not there any more."}
        try:
            self._x_app()._open_path(report)
        except OSError as exc:
            LOG.exception("Could not open %s", report)
            return {"ok": False, "error": f"Could not open the crash report ({exc}). It is at {report}"}
        return {"ok": True}

    def focus_game(self) -> dict:
        """Bring the running game's window to the front, best-effort.

        Windows normally refuses to let a background process steal focus,
        but this only ever runs from a click inside our own window, which
        the OS already treats as the foreground process -- exactly the case
        SetForegroundWindow is allowed to act on, no extra tricks needed.
        """
        game = self._game
        if game is None or not self._game_running():
            return {"ok": False, "error": "Minecraft is not running."}

        user32 = ctypes.windll.user32
        target_pid = game.pid
        hwnds: list[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) or user32.GetWindowTextLengthW(hwnd) == 0:
                return True
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == target_pid:
                hwnds.append(hwnd)
            return True

        user32.EnumWindows(_enum, 0)
        if not hwnds:
            return {"ok": False, "error": "Could not find the game window."}

        if user32.IsIconic(hwnds[0]):
            user32.ShowWindow(hwnds[0], 9)  # SW_RESTORE, which would make a maximized window smaller.
        user32.SetForegroundWindow(hwnds[0])
        return {"ok": True}

    def _await_game_start(
        self, game: launch.RunningGame, timeout_s: Optional[float] = PLAY_MENU_TIMEOUT_S
    ) -> tuple[str, Optional[str]]:
        """Wait for the log to say the game actually got somewhere.

        Returns ``("menu", None)``, ``("crashed", <report path or None>)``,
        ``("exited", <exit code as str>)`` or, only when ``timeout_s`` is not
        ``None``, ``("timeout", None)``. Reading the log rather than trusting
        the exit code is the whole point -- see the comment on MENU_MARKERS
        above.

        ``timeout_s=None`` waits as long as the process runs -- used to keep
        tracking a launch for the Play button's sake after the bounded job
        status wait above has already given up on it.
        """
        deadline = time.monotonic() + timeout_s if timeout_s is not None else float("inf")
        log = _LogTail(game.log_path)
        cut_off = ""  # A crash line whose end had not been written yet.

        def news() -> Optional[tuple[str, Optional[str]]]:
            nonlocal cut_off
            for text in log.read():
                if any(marker in text for marker in MENU_MARKERS):
                    return "menu", None
                match = _CRASH_REPORT_RE.search(text)
                if match and match.end() < len(text):
                    return "crashed", match.group(1).strip()
                cut_off = match.group(1).strip() if match else ""
            return None

        while time.monotonic() < deadline:
            found = news()
            if found:
                return found

            if not game.is_running():
                # The crash line can land a beat after the process handle
                # already reports gone; one more read before calling it a
                # bare exit avoids blaming a plain exit on what was actually
                # a crash.
                time.sleep(0.5)
                found = news()
                if found:
                    return found
                return ("crashed", cut_off) if cut_off else ("exited", str(game.process.poll()))

            time.sleep(1.0)

        return "timeout", None

    @staticmethod
    def _world_listing(affected: list[worlds.World]) -> str:
        """A short bulleted list of worlds, with the version each was made in."""
        shown = "\n".join(
            f"  - {world.name}"
            + (f" (made in {world.version_name})" if world.version_name else "")
            for world in affected[:8]
        )
        if len(affected) > 8:
            shown += f"\n  ... and {len(affected) - 8} more"
        return shown

    def _confirm_world_state(
        self, profile_id: str, directory: Path, saves: Optional[Path] = None
    ) -> bool:
        """Warn once about what this version will do to the shared worlds.

        Sharing saves across versions means a launch reaches worlds a
        different version made, and
        the two directions go wrong in opposite ways: an older world opened
        in a newer game is upgraded for good, and a newer world is silently
        left out of an older game's list -- which looks exactly like a
        deleted world. Remember consent only for the same set of worlds.
        Recheck backups on every launch even when the prompt is suppressed.
        """
        if saves is None:
            saves = installer.shared_data_directory(directory) / "saves"
        backups.world_names(directory, saves)  # Reject linked world folders before inspecting NBT.
        try:
            base = installer.base_game_version(profile_id, directory)
            upgrading = worlds.worlds_needing_upgrade(saves, base, directory)
        except Exception:  # noqa: BLE001 -- a warning must never stop a launch
            LOG.exception("World check failed for %s", profile_id)
            return True
        try:
            hidden = worlds.worlds_too_new(saves, base, directory)
        except Exception:  # noqa: BLE001 -- the backup of the others still has to be made
            LOG.exception("Looking for newer worlds failed for %s", profile_id)
            hidden = []

        # Hidden worlds first: that is the one that gets mistaken for data
        # loss, and the one where cancelling and picking a newer version is
        # the fix.
        key = (str(saves), profile_id, tuple((world.folder, world.data_version)
                                            for world in hidden + upgrading))
        if hidden and key not in self._world_warned:
            proceed = self._confirm(
                "Some worlds will not appear",
                f"{len(hidden)} world(s) were made in a version newer than {base}:\n\n"
                f"{self._world_listing(hidden)}\n\n"
                "Minecraft cannot open a world that is newer than the game, so "
                "these will be missing from the world list.\n\n"
                "Nothing is deleted or damaged -- they come back as soon as you "
                "launch the newer version again. Continue?",
            )
            if not proceed:
                return False

        if upgrading and key not in self._world_warned:
            proceed = self._confirm(
                "World format will be upgraded",
                f"{len(upgrading)} world(s) were made in an older version than {base}:\n\n"
                f"{self._world_listing(upgrading)}\n\n"
                "Opening one in this version upgrades its format permanently. It will "
                "not open in the older version afterwards.\n\n"
                "MaestroLauncher will save and verify a local ZIP in maestro-backups "
                "before starting Minecraft. Back up and continue?",
            )
            if not proceed:
                return False

        if upgrading:
            backups.save(directory, saves, [world.folder for world in upgrading],
                         automatic=True, on_progress=self._reporter())
        self._world_warned.add(key)
        return True

    def _ensure_profile(
        self,
        version: str,
        variant: str,
        directory: Path,
        report: Callable[[Progress], None],
    ) -> str:
        """The profile ID to launch, installing it first if it is missing.

        Fabric, Fabric+Optimized and Vanilla are the three the version
        selector offers, and they install by different routes: the optimized
        one additionally installs the Modrinth pack into the instance, and
        vanilla installs the plain version only -- no loader, no mods, and
        the Java runtime is mll's own, set up with the version.
        """
        self._migrate_for(version, directory)

        # An install cut short (offline, closed mid-download) leaves the
        # version listed as installed without its files, and every Play
        # after that failed the same way. mll's install repairs it.
        if installer.is_installed(version, directory) and not installer.version_files_complete(
            version, directory
        ):
            self._status(f"Minecraft {version} did not finish downloading last time -- repairing it...")
            installer.install_version(version, directory, on_progress=report)

        if variant == "vanilla":
            if installer.is_installed(version, directory):
                self._status(f"{version} is already installed.")
                return version
            self._status(f"Installing Minecraft {version}...")
            installer.install_version(version, directory, on_progress=report)
            return version

        if variant == "optimized":
            profile_id = installer.optimized_profile_id(version)
            instance = installer.variant_instance(version, variant, directory)
            profile_present = installer.is_installed(profile_id, directory)
            if profile_present and installer.optimized_pack_complete(instance):
                self._status(f"{profile_id} is already installed.")
                return profile_id

            if profile_present:
                # The profile is there but its pack never finished (offline,
                # Modrinth down): finish it rather than launch without it.
                self._status(f"Finishing the optimization pack for {profile_id}...")
            else:
                self._status(f"Installing Minecraft {version} and Fabric...")
                profile_id = installer.install_optimized_profile(
                    version, directory, on_progress=report
                )
                self._status("Installing the optimization pack from Modrinth...")
            # Sodium goes in first, so it wins any declared conflict (VulkanMod)
            # whatever order the collection lists things in. Where Sodium has no
            # build yet, the collection's own renderer stands in.
            entries = installer.install_optimization_pack(version, directory, on_progress=report)
            retry = mods.retryable_failures(entries)
            if retry:
                raise ModError(
                    f"{len(retry)} mod(s) of the optimization pack could not be downloaded "
                    f"({'; '.join(f'{e.title}: {e.error}' for e in retry)}). "
                    "Press Play again to finish installing it."
                )
            # Just installed, so the skip list it wrote is current: no point
            # re-asking Modrinth about it the moment this version is selected.
            self._skipped_checked.add((str(directory), version, "optimized"))
            self._report_optimization(profile_id, instance, entries)
            return profile_id

        existing = self._x_app()._installed_fabric_profile(version, directory)
        if existing is not None:
            self._status(f"{existing} is already installed.")
            self._recheck_sodium(version, installer.instance_directory(existing, directory), report)
            return existing

        self._status(f"Installing Minecraft {version} with Fabric and Sodium...")
        notes: list[str] = []
        profile_id = installer.install_fabric_with_sodium(
            version, directory, on_progress=report, notes=notes
        )
        if notes:
            self._show_report("Sodium not installed", " ".join(notes), [])
        return profile_id

    def _recheck_sodium(
        self, version: str, instance: Path, report: Callable[[Progress], None]
    ) -> None:
        """Plain Fabric without the Sodium it was meant to have: try again.

        Only when the skip list says Sodium could not be added before -- a
        Sodium someone removed on purpose is left removed.
        """
        if installer.sodium_jars(instance / "mods") or badmod.active(instance):
            return
        if not any(item.project_id == installer.SODIUM_PROJECT for item in mods.load_skipped(instance)):
            return
        self._status(f"Checking for a Sodium build for {version}...")
        note = installer.add_sodium(version, instance, on_progress=report)
        if note:
            self._status(note)
        else:
            self._status(f"Sodium is now available for {version} and was added.")

    def _report_optimization(self, profile_id: str, instance: Path, entries: list) -> None:
        """Report what the optimization pack install did: how many mods went
        in, which came from a prerelease, every skipped mod with its reason, and any
        version-ranged conflicts between the jars.

        A clean install says so on the status line and moves on. One that
        skipped something, or has a conflict to report, opens a dialog that
        stays until dismissed -- the next status line (a launch starting,
        say) would otherwise overwrite it before anyone read it.
        """
        try:
            conflicts = mods.ranged_conflict_warnings(instance)
        except Exception:  # noqa: BLE001 -- a report must never fail the install
            LOG.exception("Could not read conflict warnings in %s", instance)
            conflicts = []

        installed = [entry for entry in entries if entry.installed]
        failed = [entry for entry in entries if not entry.installed]
        prerelease = [entry for entry in installed if not entry.stable]

        summary = f"'{profile_id}' is ready. {len(installed)} mods installed into {instance.name}/mods."
        if not failed and not conflicts:
            parts = [summary.rstrip(".")]
            if prerelease:
                parts.append(
                    f"{len(prerelease)} came from a prerelease "
                    f"({', '.join(entry.title for entry in prerelease)})"
                )
            self._status(". ".join(parts) + ".")
            return

        sections: list[dict] = []
        if failed:
            # Naming the reason matters more than the count: "no build for
            # this version" and "conflicts with something else" are different
            # problems, and only one of them is worth changing version over.
            sections.append(
                {
                    "heading": f"{len(failed)} skipped",
                    "items": [f"{entry.title} ({entry.error})" for entry in failed],
                }
            )
        if prerelease:
            sections.append(
                {
                    "heading": f"{len(prerelease)} came from a prerelease",
                    "items": [entry.title for entry in prerelease],
                }
            )
        if conflicts:
            sections.append({"heading": "Possible conflicts", "items": list(conflicts)})
        self._show_report("Optimization pack installed", summary, sections)
