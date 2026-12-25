"""The live game log: levels, half-written lines, secrets, and logs that grow too fast.

Run with python -B scripts/test_gamelog.py.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import gamelog  # noqa: E402

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the launcher's log file.

INFO, WARN = "[12:51:39] [main/INFO]: ", "[12:51:44] [Render thread/WARN]: "
ERROR = "[25Dec2026 12:51:47.123] [Render thread/ERROR] [net.minecraft/]: "


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-gamelog-")
        self.addCleanup(temp.cleanup)
        self.game = Path(temp.name)
        self.enterContext(patch.dict(os.environ, APPDATA=temp.name, LOCALAPPDATA=temp.name))
        (self.game / "launcher_logs").mkdir()
        self.log = self.game / "launcher_logs" / "1.21.1-20261225-120000.log"

    def write(self, text: str) -> None:
        with self.log.open("ab") as handle:
            handle.write(text.encode())


class Reading(Base):
    def setUp(self) -> None:
        super().setUp()
        self.reader = gamelog.Reader(self.log)

    def texts(self, **how) -> list[str]:
        return [line.text for line in self.reader.read(**how).lines]

    def test_levels_and_what_belongs_to_them(self) -> None:
        self.write(f"{INFO}Loading\n\t- mod\n{ERROR}Broken\r\njava.lang.Exception: no\n\tat x.y(Z.java:1)\n{WARN}Old\n"
                   "Exception in thread \"main\" java.lang.Error\n\tat q\nOpenJDK 64-Bit Server VM warning: hm\n")
        self.assertEqual([(line.level, line.head) for line in self.reader.read().lines], [
            ("info", True), ("info", False), ("error", True), ("error", False), ("error", False), ("warn", True),
            ("error", True), ("error", False), ("warn", True)])

    def test_colours_for_a_terminal_are_left_out(self) -> None:
        self.write("\x1b[31m" + ERROR + "Broken\x1b[m\n")
        self.assertEqual(self.reader.read().lines, (gamelog.Line("error", ERROR + "Broken", True),))

    def test_every_line_once_and_whole(self) -> None:
        self.assertEqual(self.texts(), [])  # Not even a file yet.
        self.write(INFO + "one\n" + INFO + "tw")
        self.assertEqual(self.texts(), [INFO + "one"])
        self.assertEqual(self.texts(), [])
        self.write("o é"[:-1])
        with self.log.open("ab") as handle:
            handle.write("é".encode()[:1])
        self.assertEqual(self.texts(), [])
        with self.log.open("ab") as handle:
            handle.write("é".encode()[1:] + b"\n\nend")
        self.assertEqual(self.texts(), [INFO + "two é", ""])
        self.assertEqual(self.texts(finished=True), ["end"])
        self.assertEqual(self.texts(finished=True), [])

    def test_the_level_goes_on_in_the_next_part(self) -> None:
        self.write(ERROR + "Broken\n")
        self.reader.read()
        self.write("\tat x.y(Z.java:1)\n")
        line, = self.reader.read().lines
        self.assertEqual((line.level, line.head), ("error", False))

    def test_secrets_never_come_out(self) -> None:
        token = "s3cr3t" * 6
        self.write(f"{INFO}Setting user, token {token}\n{INFO}Connecting to play.friend.example, 25565\n{INFO}C:\\Users\\Somebody\\x\n")
        first = self.texts(secrets=[token])
        self.write(f"{WARN}Lost play.friend.example\n")
        text = "\n".join(first + self.texts())
        for secret in (token, "play.friend.example", "Somebody"):
            self.assertNotIn(secret, text)

    def test_a_token_cut_in_two_by_a_read(self) -> None:
        token = "s3cr3t" * 6
        self.write(INFO + token[:10])
        first = self.texts(secrets=[token])
        self.write(token[10:] + "\n")
        self.assertNotIn("s3cr3t", "".join(first + self.texts(secrets=[token])))

    def test_too_much_at_once(self) -> None:
        self.write("".join(f"{INFO}{number}\n" for number in range(6000)))
        news = self.reader.read()
        self.assertEqual((len(news.lines), news.skipped, news.lines[-1].text), (5000, True, INFO + "5999"))
        self.write(f"{INFO}{'x' * 5000}\n")
        self.assertLess(len(self.reader.read().lines[0].text), 2010)
        with patch.object(gamelog, "BYTES_AT_ONCE", 100):
            self.write("".join(f"{INFO}{number}\n" for number in range(50)))
            news = self.reader.read()
        self.assertTrue(news.skipped)
        self.assertLess(len(news.lines), 5)
        self.assertTrue(all(line.head for line in news.lines))  # None without its beginning.

    def test_a_server_named_in_what_was_skipped_stays_hidden(self) -> None:
        self.write(f"{INFO}Connecting to play.friend.example, 25565\n{ERROR}Broken\n")
        self.write(f"{INFO}{'x' * 100}\n" * 12000 + f"{WARN}Lost play.friend.example\n")
        news = self.reader.read()
        self.assertTrue(news.skipped)
        self.assertNotIn("friend.example", news.lines[-1].text)

    def test_nothing_belongs_to_an_error_that_was_skipped(self) -> None:
        self.write(ERROR + "Broken\n")
        self.reader.read()
        with patch.object(gamelog, "BYTES_AT_ONCE", 100):
            self.write("\tat x.y(Z.java:1)\n" * 50)
            self.assertEqual({line.level for line in self.reader.read().lines}, {"info"})

    def test_a_full_part_is_quick(self) -> None:
        self.write(f"{ERROR}Could not load texture minecraft:block/stone.png from C:\\Users\\Somebody\\x\n\tat a.b.C(D.java:12)\n" * 7000)
        started = time.perf_counter()
        self.reader.read()
        self.assertLess(time.perf_counter() - started, 3)

    def test_the_newest_log(self) -> None:
        self.assertIsNone(gamelog.newest(self.game))
        self.assertIsNone(gamelog.newest(self.game / "none"))
        self.write("x")
        older = self.log.with_name("zzz-20200101-000000.log")
        older.write_text("x")
        os.utime(older, (1_000, 1_000))
        self.assertEqual(gamelog.newest(self.game), self.log)


class FromTheLauncher(Base):
    def setUp(self) -> None:
        super().setUp()
        from gui_web import app
        self.app = app
        self.api = app.Api()
        self.api._directory = self.game
        self.api._push = Mock()

    def running(self, running: bool = True, path: Path | None = None) -> SimpleNamespace:
        return SimpleNamespace(log_path=path or self.log, is_running=Mock(return_value=running), pid=1)

    def test_from_opening_it_to_the_end_of_the_game(self) -> None:
        self.assertEqual(self.api.game_log_read()["lines"], [])
        self.assertIn("no game log", self.api.game_log_folder()["error"])
        self.write(INFO + "one\n" + ERROR + "tw")
        self.api._game = self.running()
        first = self.api.game_log_read()
        self.assertEqual((first["fresh"], first["running"], first["name"], first["lines"]), (True, True, "1.21.1", [["info", True, INFO + "one"]]))
        self.write("o")
        second = self.api.game_log_read(first["turn"])
        self.assertEqual((second["fresh"], second["lines"]), (False, []))
        self.api._last_launch, self.api._game = {"game": self.running(False)}, None
        third = self.api.game_log_read(second["turn"])
        self.assertEqual((third["running"], third["lines"]), (False, [["error", True, ERROR + "two"]]))
        again = self.api.game_log_read()  # The panel was closed and opened.
        self.assertEqual((again["fresh"], len(again["lines"])), (True, 2))

    def test_the_next_game_takes_over(self) -> None:
        self.write(INFO + "old\n")
        self.api._last_launch = {"game": self.running(False)}
        first = self.api.game_log_read()
        other = self.log.with_name("26.2-optimized-20261225-130000.log")
        other.write_text(INFO + "new\n")
        self.api._game = self.running(path=other)
        second = self.api.game_log_read(first["turn"])
        self.assertEqual((second["fresh"], second["name"], second["lines"]), (True, "26.2-optimized", [["info", True, INFO + "new"]]))

    def test_a_game_from_before_the_launcher_was_closed(self) -> None:
        self.write(INFO + "one\n")
        self.api._earlier = self.running()
        self.assertEqual((self.api.game_log_read()["running"], self.api.game_log_read()["name"]), (True, "1.21.1"))

    def test_the_login_of_this_session_is_hidden(self) -> None:
        self.write(INFO + "hello abcdefghij1234\n")
        self.api._session_tokens.add("abcdefghij1234")
        self.assertNotIn("abcdefghij1234", str(self.api.game_log_read()))

    def test_copy_and_folder(self) -> None:
        self.write("x")
        with patch.object(self.app, "copy_text_to_clipboard", return_value=True) as copied:
            self.assertTrue(self.api.game_log_copy("a")["ok"])
            self.assertFalse(self.api.game_log_copy("")["ok"])
        copied.assert_called_once_with("a")
        with patch.object(self.app, "_open_path") as opened:
            self.assertTrue(self.api.game_log_folder()["ok"])
        opened.assert_called_once_with(self.log.parent)

    def test_a_failure_is_said(self) -> None:
        self.write("x")
        with patch.object(gamelog.Reader, "read", side_effect=ValueError):
            self.assertIn("could not be read", self.api.game_log_read()["error"])


if __name__ == "__main__":
    unittest.main()
