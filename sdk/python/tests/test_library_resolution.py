"""Where the SDK looks for libmcbot, and in which order.

The order is the whole point of shipping the library inside the wheel: an
installed `bloodcraft_sdk` must find its own copy before it ever considers a build
directory, so a user who has both a checkout and a wheel cannot silently run a
stale library. `$BLOODCRAFT_LIBRARY` still wins, because a developer pointing at a
debug build is an explicit decision.

These tests build the resolution order from scratch in a temporary directory
instead of importing the installed package, so they run in any checkout and
never depend on which library happens to exist on this machine.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

# `make unittest` puts sdk/python/src on PYTHONPATH, which is what the other
# SDK tests rely on too; no import-time path juggling is needed here.
from bloodcraft_sdk import library as sdk_library


class LibraryResolutionTests(unittest.TestCase):
    def test_the_override_wins_before_anything_is_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            explicit = pathlib.Path(scratch) / "libmcbot-explicit.dylib"
            with mock.patch.dict(os.environ, {"BLOODCRAFT_LIBRARY": str(explicit)}, clear=False):
                with mock.patch.object(sdk_library, "bundled_library_path") as bundled:
                    self.assertEqual(sdk_library.default_library_path(), explicit.resolve())
                    bundled.assert_not_called()

    def test_a_relative_override_is_resolved_against_the_working_directory(self) -> None:
        """A relative BLOODCRAFT_LIBRARY must become absolute before it is loaded.

        ctypes.CDLL treats a name without a slash as a library name and searches
        the system paths, so a relative override would be checked here and
        loaded from somewhere else.
        """
        with tempfile.TemporaryDirectory() as scratch:
            root = pathlib.Path(scratch).resolve()
            (root / "build" / "ffi-thin").mkdir(parents=True)
            local = root / "build" / "ffi-thin" / sdk_library.library_name()
            local.write_bytes(b"not a real library")
            with mock.patch.dict(os.environ, {"BLOODCRAFT_LIBRARY": "build/ffi-thin/" + local.name}, clear=False):
                with mock.patch("os.getcwd", return_value=str(root)):
                    resolved = sdk_library.default_library_path()
        self.assertTrue(resolved.is_absolute(), resolved)
        self.assertEqual(resolved, local)

    def test_a_bare_library_name_is_never_returned_unresolved(self) -> None:
        """`libmcbot.so` on its own would be resolved by the loader, not by us."""
        with mock.patch.dict(os.environ, {"BLOODCRAFT_LIBRARY": sdk_library.library_name()}, clear=False):
            resolved = sdk_library.default_library_path()
        self.assertTrue(resolved.is_absolute(), resolved)

    def test_a_relative_path_is_resolved_before_it_is_loaded(self) -> None:
        """ShmLibrary checks is_file(), then loads: both must use one path."""
        with tempfile.TemporaryDirectory() as scratch:
            root = pathlib.Path(scratch).resolve()
            local = root / "libmcbot-copy" / sdk_library.library_name()
            local.parent.mkdir(parents=True)
            local.write_bytes(b"not a real library")
            with mock.patch("os.getcwd", return_value=str(root)):
                with self.assertRaises(Exception) as caught:
                    sdk_library.ShmLibrary(pathlib.Path("libmcbot-copy") / local.name)
        # It got past is_file() and failed inside ctypes/CDLL, which is what
        # proves the path was made absolute before the load was attempted.
        self.assertNotIn("FileNotFoundError", type(caught.exception).__name__)

    def test_a_bundled_library_is_preferred_over_a_checkout_build(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            bundled = pathlib.Path(scratch) / "lib" / sdk_library.library_name()
            with mock.patch.object(sdk_library, "bundled_library_path", return_value=bundled):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("BLOODCRAFT_LIBRARY", None)
                    self.assertEqual(sdk_library.default_library_path(), bundled)

    def test_no_bundled_library_falls_through_to_the_checkout(self) -> None:
        """With no wheel copy, a checkout build is still found (and vice versa)."""
        with tempfile.TemporaryDirectory() as scratch:
            root = pathlib.Path(scratch)
            built = root / "build" / "ffi-thin" / sdk_library.library_name()
            built.parent.mkdir(parents=True)
            built.write_bytes(b"not a real library")
            fake_module = root / "site-packages" / "bloodcraft_sdk" / "library.py"
            fake_module.parent.mkdir(parents=True)
            fake_module.write_text("", encoding="utf-8")

            with mock.patch.object(sdk_library, "__file__", str(fake_module)):
                with mock.patch.object(sdk_library, "bundled_library_path", return_value=None):
                    with mock.patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("BLOODCRAFT_LIBRARY", None)
                        # resolve() both sides: /var is a symlink to /private/var
                        # on macOS, and the walk starts from the module's real
                        # path, so only the resolved forms can be compared.
                        self.assertEqual(
                            sdk_library.default_library_path().resolve(), built.resolve()
                        )

    def test_a_missing_library_says_how_to_fix_it(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            fake_module = pathlib.Path(scratch) / "bloodcraft_sdk" / "library.py"
            fake_module.parent.mkdir(parents=True)
            fake_module.write_text("", encoding="utf-8")
            # is_file is forced False as well: the walk climbs every ancestor,
            # and under `make unittest` the scratch directory sits inside the
            # checkout, so a real build/ffi-thin would otherwise answer.
            with mock.patch.object(sdk_library, "__file__", str(fake_module)):
                with mock.patch.object(sdk_library, "bundled_library_path", return_value=None):
                    with mock.patch("pathlib.Path.is_file", return_value=False):
                        with mock.patch.dict(os.environ, {}, clear=False):
                            os.environ.pop("BLOODCRAFT_LIBRARY", None)
                            with self.assertRaises(FileNotFoundError) as caught:
                                sdk_library.default_library_path()
        message = str(caught.exception)
        self.assertIn("bloodcraft_sdk", message)
        self.assertIn("BLOODCRAFT_LIBRARY", message)

    def test_bundled_library_path_points_inside_the_package(self) -> None:
        """In a checkout there is no lib/ inside the package, so this is None.

        A wheel install is the only arrangement where it answers, which is what
        keeps the packaged path from accidentally matching a build directory.
        """
        path = sdk_library.bundled_library_path()
        if path is not None:
            package = pathlib.Path(sdk_library.__file__).resolve().parent
            self.assertIn(package, path.parents)
            self.assertEqual(path.name, sdk_library.library_name())

    def test_the_library_name_follows_the_platform(self) -> None:
        if sys.platform == "darwin":
            self.assertEqual(sdk_library.library_name(), "libmcbot.dylib")
        elif sys.platform.startswith("win"):
            self.assertEqual(sdk_library.library_name(), "libmcbot.dll")
        else:
            self.assertEqual(sdk_library.library_name(), "libmcbot.so")


if __name__ == "__main__":
    unittest.main()
