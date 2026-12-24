"""Why the game stopped: real log texts to plain words and one button.

Run with python -B scripts/test_crashhelp.py. No game and no network. The Fabric
texts are copied from Fabric Loader 0.20.1 with mods made to fail.
"""

from __future__ import annotations

import logging
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

logging.getLogger("maestro").addHandler(logging.NullHandler())  # Never the user's launcher log.
from core import crashhelp  # noqa: E402

FORGE = """[main/ERROR] [mixin/]: Missing or unsupported mandatory dependencies:
\tMod ID: '{0}', Requested by: 'sophisticatedbackpacks', Expected range: '[{1},)', Actual version: '{2}'
"""
QUILT = """---- Quilt Loader: Failed to load ----
Quilt Loader Version: 0.30.2
-- Error 1 --
Ok Zoomer requires version [0.102.0, \u221e) of fabric-api, which is missing!
"""
FABRIC = """[main/ERROR]: Incompatible mods found!
net.fabricmc.loader.impl.FormattedException: Some of your mods are incompatible with the game or each other!
A potential solution has been determined, this may resolve your problem:
\t - Install rope-lib, version 1.2 or later.
More details:
"""
MISSING = "\t - Mod 'Lamp Mod' (lamp) 1.0 requires version 1.2 or later of rope-lib, which is missing!\n\t - Mod 'Lamp Mod' (lamp) 1.0 requires any version of sodium, which is missing!\n"
CLASH = "\t - Mod 'Foe' (foe) 1.0 is incompatible with any version of mod 'Lamp Mod' (lamp), yet a conflicting version is present: 1.0!\n"
VERSION = "\t - Mod 'Picky' (picky) 1.0 requires version 2.0 or later of mod 'Lamp Mod' (lamp), but only the wrong version is present: 1.0!\n"
JAVA = "\t - Mod 'New Java' (newj) 1.0 requires version 25 or later of 'OpenJDK 64-Bit Server VM' (java), but only the wrong version is present: 21!\n"
GAME = "\t - Mod 'Old Mod' (old) 1.0 requires version 1.20.1 of 'Minecraft' (minecraft), but only the wrong version is present: 1.21.1!\n"
REPORT = """---- Minecraft Crash Report ----
Description: {title}

{error}
\tat net.minecraft.client.main.Main.main(Main.java:200)

-- System Details --
\tJVM Flags: 4 total; -XX:+HeapDumpOnOutOfMemoryError -Xmx2048M
\tnvoglv64.dll:NVIDIA Compatible OpenGL ICD:31.0.15.5222:NVIDIA Corporation
"""


def report(error: str, title: str = "Unexpected error") -> str:
    return REPORT.format(title=title, error=error)


class Causes(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="maestro-crashhelp-")
        self.addCleanup(temp.cleanup)
        self.instance = Path(temp.name)
        (self.instance / "config" / "lamp").mkdir(parents=True)

    def why(self, log: str = "", crash: str = "", **about: object) -> tuple[str, str]:
        found = crashhelp.explain(log, crash, self.instance, **about)
        self.text = found.text if found else ""
        return (found.id, found.fix) if found else ("", "")

    def test_other_loaders(self) -> None:
        """Texts copied from Forge 47.4.5, NeoForge 21.1.268 and Quilt Loader 0.30.2 with a mod taken away."""
        self.assertEqual(self.why(FORGE.format("sophisticatedcore", "1.5.47", "[MISSING]")), ("missing", "missing"))
        self.assertIn("sophisticatedbackpacks can't run without sophisticatedcore", self.text)
        self.assertEqual(self.why(FORGE.format("neoforge", "21.1.262", "21.1.99")), ("mods", "mods"))
        self.assertIn("needs NeoForge 21.1.262 or newer", self.text)
        self.assertEqual(self.why(FORGE.format("minecraft", "1.21.4", "1.21.1")), ("mods", "mods"))
        self.assertEqual(self.why("", QUILT), ("missing", "missing"))
        self.assertIn("Ok Zoomer can't run without fabric-api", self.text)
        broken = "Exception in thread \"main\" java.util.zip.ZipException: zip END header not found\n"
        self.assertEqual(self.why(broken), ("files", "repair"))
        (self.instance / "mods").mkdir()
        (self.instance / "mods" / "lamp-1.jar").write_bytes(b"PK cut off")
        self.assertEqual(self.why(broken), ("damaged", "mods"))
        self.assertIn("lamp-1.jar", self.text)
        self.assertEqual(self.why(broken, modded=False), ("files", "repair"))

    def test_fabric(self) -> None:
        self.assertEqual(self.why(FABRIC + MISSING + CLASH), ("missing", "missing"))
        self.assertEqual(self.text, "Lamp Mod can't run without rope-lib, sodium, which isn't installed.")
        self.assertEqual(self.why(FABRIC + CLASH), ("mods", "mods"))
        self.assertIn("Foe doesn't work together with Lamp Mod", self.text)
        self.assertEqual(self.why(FABRIC + VERSION + GAME), ("mods", "mods"))
        self.assertIn("Picky needs another version of Lamp Mod, Old Mod is for another Minecraft version", self.text)
        self.assertEqual(self.why(FABRIC + JAVA), ("java", "mods"))
        self.assertEqual(self.why(FABRIC), ("", ""), "said nothing we can read")
        self.assertEqual(self.why(FABRIC + MISSING, modded=False), ("", ""))

    def test_one_mod(self) -> None:
        for text in ("java.lang.RuntimeException: Could not execute entrypoint stage 'preLaunch' due to errors, provided by 'lamp' at 'no.such.Class'!",
                     "java.lang.RuntimeException: Error parsing or using Mixin config lamp.mixins.json for mod lamp",
                     "org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: @Inject annotation on tick "
                     "could not find any targets matching 'x' in lamp.mixins.json:TickMixin from mod lamp failed injection check",
                     "Mixin apply for mod lamp failed lamp.mixins.json:TickMixin from mod lamp -> net.minecraft.class_310: org.x.Error"):
            self.assertEqual(self.why(text), ("mod", "mods"), text)
            self.assertIn("The mod lamp stopped", self.text)
        self.assertEqual(self.why("[main/WARN]: @Mixin target foo.Bar was not found lamp.mixins.json:TickMixin from mod lamp"), ("", ""), "a warning is not a cause")
        old = "Mixin apply for mod lamp failed lamp.mixins.json:A from mod lamp -> x\n"
        self.assertEqual(self.why(old + "fine\n" * 9000), ("", ""), "long ago")
        self.assertEqual(self.why(old, report("java.lang.IllegalStateException: other")), ("", ""), "the report says what it was")

    def test_damaged_files(self) -> None:
        self.assertEqual(self.why("Caused by: java.lang.RuntimeException: Error analyzing [C:\\\\Games\\\\mods\\\\bad.jar]: java.util.zip.ZipException: zip END header not found"),
                         ("damaged", "mods"))
        self.assertIn("The file bad.jar in", self.text)
        self.assertEqual(self.why("Error: Could not find or load main class net.fabricmc.loader.impl.launch.knot.KnotClient"), ("files", "repair"))
        self.assertEqual(self.why("java.util.zip.ZipException: zip END header not found"), ("files", "repair"))

    def test_memory(self) -> None:
        self.assertEqual(self.why(crash=report("java.lang.OutOfMemoryError: Java heap space")), ("memory", "memory"))
        self.assertEqual(self.why("java.lang.OutOfMemoryError: unable to create native thread"), ("windows-memory", ""))
        self.assertEqual(self.why(java_error="# There is insufficient memory for the Java Runtime Environment to continue."), ("windows-memory", ""))
        self.assertEqual(self.why("Error occurred during initialization of VM\nCould not reserve enough space for 8388608KB object heap\n"
                                  "Error: Could not create the Java Virtual Machine.\n"), ("windows-memory", ""))
        for said in ("os::commit_memory(0x0, 1024, 0) failed; error='The paging file is too small for this operation to complete'",
                     "Could not reserve enough space for code cache"):
            for options in (False, True):
                self.assertEqual(self.why(f"Error occurred during initialization of VM\n{said}\n", java_options=options), ("windows-memory", ""))
        self.assertEqual(self.why(crash=report("java.lang.NullPointerException: x")), ("", ""), "a flag called OnOutOfMemoryError means nothing")

    def test_names_with_an_apostrophe_and_paths_with_a_drive(self) -> None:
        self.assertEqual(self.why(FABRIC + MISSING.replace("Lamp Mod", "Farmer's Delight")), ("missing", "missing"))
        self.assertIn("Farmer's Delight", self.text)
        self.assertEqual(self.why("Error reading mod file C:\\Users\\A B\\mods\\my lamp.jar\njava.util.zip.ZipException: x"), ("damaged", "mods"))
        self.assertIn("my lamp.jar", self.text)

    def test_a_forge_that_is_too_new(self) -> None:
        for wanted, there, words in (("[47.1,)", "46.0", "needs Forge 47.1 or newer"), ("(,47.1)", "47.2", "needs another version of Forge"),
                                     ("[46,47)", "47.2", "needs another version of Forge")):
            self.why(f"Mod ID: 'forge', Requested by: 'lamp', Expected range: '{wanted}', Actual version: '{there}'")
            self.assertIn(words, self.text)

    def test_java(self) -> None:
        wrong = "Unrecognized VM option 'UseMagic'\nError: Could not create the Java Virtual Machine.\n"
        self.assertEqual(self.why(wrong, java_options=True), ("options", "javaOptions"))
        self.assertIn("It said: Unrecognized VM option 'UseMagic'.", self.text)
        self.assertEqual(self.why(wrong, own_java=True), ("options", "java"))
        for said in ("Initial heap size set to a larger value than the maximum heap size", "Multiple garbage collectors selected"):
            self.assertEqual(self.why(f"Error occurred during initialization of VM\n{said}\n", java_options=True), ("options", "javaOptions"))
            self.assertIn(said, self.text)
        old = ("java.lang.UnsupportedClassVersionError: net/minecraft/client/main/Main has been compiled by a more recent version of the Java Runtime "
               "(class file version 65.0), this version of the Java Runtime only recognizes class file versions up to 61.0")
        self.assertEqual(self.why(old, own_java=True), ("java", "java"))
        self.assertEqual(self.why(old), ("java", "mods"))
        self.assertEqual(self.why(old, modded=False), ("java", "repair"))

    def test_graphics(self) -> None:
        for text in ("GLFW error 65542: WGL: The driver does not appear to support OpenGL", "[LWJGL] GLFW error 65543",
                     "org.lwjgl.LWJGLException: Pixel format not accelerated", "java.lang.IllegalStateException: Failed to create window"):
            self.assertEqual(self.why(text), ("graphics", ""), text)
        self.assertEqual(self.why(java_error="# Problematic frame:\n# C  [ig9icd64.dll+0x12]"), ("graphics", ""))
        self.assertEqual(self.why(java_error="# Problematic frame:\n# V  [jvm.dll+0x12]\n nvoglv64.dll"), ("", ""))

    def test_other(self) -> None:
        self.assertEqual(self.why("java.io.IOException: There is not enough space on the disk")[0], "disk")
        self.assertEqual(self.why(crash=report("net.minecraft.util.DirectoryLock$LockException: C:\\\\x\\\\session.lock: already locked"))[0], "world")
        self.assertEqual(self.why("Stopping!"), ("", ""))
        self.assertEqual(self.why(), ("", ""))

    def test_settings_file(self) -> None:
        config = self.instance / "config" / "lamp" / "main.json"
        config.write_text("{broken", "utf-8")
        near = f"java.lang.RuntimeException: Couldn't read {config}\nCaused by: com.google.gson.JsonSyntaxException: java.io.EOFException"
        self.assertEqual(self.why(crash=report(near)), ("config", "config"))
        self.assertIn("main.json", self.text)
        self.assertEqual(self.why(crash=report("com.google.gson.JsonSyntaxException: a recipe" + "\n\tat x" * 200 + f"\n{config}")), ("", ""), "too far away to blame it")
        outside = self.instance / "options.json"
        outside.write_text("mine", "utf-8")
        self.assertEqual(self.why(crash=report("JsonSyntaxException: /config/../options.json")), ("", ""))
        self.assertEqual(self.why(crash=report("JsonSyntaxException: /config/gone.json")), ("", ""))
        found = crashhelp.explain("", report(near), self.instance)
        first = crashhelp.set_aside(found.config)
        config.write_text("again", "utf-8")
        self.assertEqual((first.read_text("utf-8"), crashhelp.set_aside(config).name), ("{broken", "main.json.damaged2"))

    def test_files(self) -> None:
        log = self.instance / "game.log"
        log.write_bytes(b"\xff\xfe x\r\n" * 200_000 + b"java.lang.OutOfMemoryError: Java heap space\r\n")
        self.assertEqual(crashhelp.diagnose(log, None, self.instance).id, "memory")
        (self.instance / "hs_err_pid42.log").write_text("# Problematic frame:\n# C  [atio6axx.dll+0x1]", "utf-8")
        self.assertEqual(crashhelp.diagnose(None, None, self.instance, 42).id, "graphics")
        self.assertIsNone(crashhelp.diagnose(self.instance / "gone.log", self.instance, self.instance, 7))


if __name__ == "__main__":
    unittest.main(verbosity=2)
