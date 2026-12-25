"""Unit tests for configuration defaults, safety checks and server.properties."""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from testserver import config as tsconfig
from testserver.config import Config, ConfigError, is_inside, render_server_properties


class ConfigDefaultsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("config-")
        self.addCleanup(_support.cleanup, self.scratch)
        self.fake_repo = self.scratch / "repo"
        self.fake_repo.mkdir()

    def test_none_environment_means_the_process_environment(self) -> None:
        env = {
            tsconfig.ENV_DATA_DIR: str(self.scratch / "data"),
            tsconfig.ENV_PORT: "25599",
            tsconfig.ENV_ACCEPT_EULA: "1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = Config.from_env(repo_root=self.fake_repo)
        self.assertEqual(cfg.data_dir, (self.scratch / "data").resolve())
        self.assertEqual(cfg.port, 25599)
        self.assertTrue(cfg.accept_eula)

    def test_defaults_keep_server_on_loopback_offline_and_external(self) -> None:
        cfg = Config.from_env({}, repo_root=self.fake_repo)
        self.assertEqual(cfg.version, "26.1.2")
        self.assertEqual(cfg.port, 25565)
        self.assertEqual(cfg.memory, "2G")
        self.assertEqual(cfg.view_distance, 6)
        self.assertTrue(cfg.flat)
        self.assertFalse(cfg.accept_eula)
        self.assertEqual(cfg.data_dir, pathlib.Path(tsconfig.DEFAULT_DATA_DIR).resolve())
        self.assertEqual(
            cfg.data_dir,
            pathlib.Path(os.path.join(tempfile.gettempdir(), "bloodcraft-testserver")).resolve(),
        )
        self.assertEqual(cfg.jar_path, cfg.data_dir / "server-26.1.2.jar")
        self.assertEqual(cfg.manifest_url, tsconfig.DEFAULT_MANIFEST_URL)
        self.assertIn("launchermeta.mojang.com/mc/game/version_manifest_v2.json", cfg.manifest_url)
        self.assertEqual(cfg.java_bin, "java")
        self.assertEqual(cfg.pid_path, cfg.data_dir / "run" / "server.pid")
        self.assertEqual(cfg.fifo_path, cfg.data_dir / "run" / "console.in")
        self.assertEqual(cfg.log_path, cfg.data_dir / "logs" / "testserver.log")
        self.assertEqual(cfg.previous_log_path, cfg.data_dir / "logs" / "testserver.prev.log")
        self.assertEqual(cfg.eula_path, cfg.data_dir / "eula.txt")
        self.assertEqual(cfg.properties_path, cfg.data_dir / "server.properties")
        self.assertEqual(cfg.sha1_sidecar_path, cfg.data_dir / "server-26.1.2.jar.sha1")

    def test_environment_overrides_every_setting(self) -> None:
        env = {
            tsconfig.ENV_DATA_DIR: str(self.scratch / "external"),
            tsconfig.ENV_JAR: str(self.scratch / "jars" / "mc.jar"),
            tsconfig.ENV_VERSION: "26.1",
            tsconfig.ENV_PORT: "25600",
            tsconfig.ENV_MEMORY: "1536m",
            tsconfig.ENV_VIEW_DISTANCE: "4",
            tsconfig.ENV_FLAT: "0",
            tsconfig.ENV_JAVA: "/opt/java/bin/java",
            tsconfig.ENV_MANIFEST_URL: "https://example.invalid/manifest.json",
            tsconfig.ENV_ACCEPT_EULA: "1",
        }
        cfg = Config.from_env(env, repo_root=self.fake_repo)
        self.assertEqual(cfg.data_dir, (self.scratch / "external").resolve())
        self.assertEqual(cfg.jar_path, (self.scratch / "jars" / "mc.jar").resolve())
        self.assertEqual(cfg.version, "26.1")
        self.assertEqual(cfg.port, 25600)
        self.assertEqual(cfg.memory, "1536M")
        self.assertEqual(cfg.view_distance, 4)
        self.assertFalse(cfg.flat)
        self.assertTrue(cfg.accept_eula)
        self.assertEqual(cfg.java_bin, "/opt/java/bin/java")
        self.assertEqual(cfg.manifest_url, "https://example.invalid/manifest.json")

    def test_cli_overrides_win_over_environment(self) -> None:
        env = {
            tsconfig.ENV_DATA_DIR: str(self.scratch / "env-data"),
            tsconfig.ENV_PORT: "25600",
            tsconfig.ENV_MEMORY: "3G",
            tsconfig.ENV_VIEW_DISTANCE: "4",
            tsconfig.ENV_FLAT: "0",
            tsconfig.ENV_VERSION: "26.1.1",
        }
        cfg = Config.from_env(
            env,
            repo_root=self.fake_repo,
            overrides={
                "data_dir": str(self.scratch / "cli-data"),
                "port": "25580",
                "memory": "1G",
                "view_distance": 8,
                "flat": True,
                "version": "26.1.2",
            },
        )
        self.assertEqual(cfg.data_dir, (self.scratch / "cli-data").resolve())
        self.assertEqual(cfg.jar_path, cfg.data_dir / "server-26.1.2.jar")
        self.assertEqual(cfg.port, 25580)
        self.assertEqual(cfg.memory, "1G")
        self.assertEqual(cfg.view_distance, 8)
        self.assertTrue(cfg.flat)
        self.assertEqual(cfg.version, "26.1.2")

    def test_accept_eula_requires_exactly_one(self) -> None:
        for value, expected in (("1", True), ("0", False), ("true", False), ("yes", False), ("", False)):
            with self.subTest(value=value):
                cfg = Config.from_env({tsconfig.ENV_ACCEPT_EULA: value}, repo_root=self.fake_repo)
                self.assertIs(cfg.accept_eula, expected)
        cfg = Config.from_env({}, repo_root=self.fake_repo)
        self.assertFalse(cfg.accept_eula)

    def test_refuses_data_directory_inside_repository(self) -> None:
        for candidate in (self.fake_repo / "data", self.fake_repo, self.fake_repo / "a" / "b"):
            with self.subTest(candidate=str(candidate)):
                with self.assertRaises(ConfigError) as caught:
                    Config.from_env(
                        {tsconfig.ENV_DATA_DIR: str(candidate)}, repo_root=self.fake_repo
                    )
                self.assertIn("repository", str(caught.exception))

    def test_refuses_jar_inside_repository_even_when_data_is_external(self) -> None:
        with self.assertRaises(ConfigError) as caught:
            Config.from_env(
                {
                    tsconfig.ENV_DATA_DIR: str(self.scratch / "data"),
                    tsconfig.ENV_JAR: str(self.fake_repo / "server.jar"),
                },
                repo_root=self.fake_repo,
            )
        self.assertIn("server jar", str(caught.exception))
        self.assertIn("repository", str(caught.exception))

    def test_refuses_repository_itself_through_a_relative_symlink(self) -> None:
        link = self.scratch / "data-link"
        link.symlink_to(self.fake_repo)
        with self.assertRaises(ConfigError):
            Config.from_env({tsconfig.ENV_DATA_DIR: str(link)}, repo_root=self.fake_repo)

    def test_allows_paths_next_to_the_repository(self) -> None:
        cfg = Config.from_env(
            {tsconfig.ENV_DATA_DIR: str(self.scratch / "data")}, repo_root=self.fake_repo
        )
        self.assertEqual(cfg.data_dir, (self.scratch / "data").resolve())
        self.assertFalse(is_inside(cfg.data_dir, self.fake_repo))
        self.assertTrue(is_inside(self.fake_repo / "x", self.fake_repo))
        self.assertTrue(is_inside(self.fake_repo, self.fake_repo))

    def test_refuses_jar_equal_to_data_directory(self) -> None:
        with self.assertRaises(ConfigError):
            Config.from_env(
                {
                    tsconfig.ENV_DATA_DIR: str(self.scratch / "data"),
                    tsconfig.ENV_JAR: str(self.scratch / "data"),
                },
                repo_root=self.fake_repo,
            )

    def test_invalid_values_are_rejected(self) -> None:
        cases = [
            {tsconfig.ENV_PORT: "0"},
            {tsconfig.ENV_PORT: "65536"},
            {tsconfig.ENV_PORT: "abc"},
            {tsconfig.ENV_MEMORY: "0G"},
            {tsconfig.ENV_MEMORY: "2GB"},
            {tsconfig.ENV_MEMORY: "lots"},
            {tsconfig.ENV_VIEW_DISTANCE: "1"},
            {tsconfig.ENV_VIEW_DISTANCE: "33"},
            {tsconfig.ENV_VIEW_DISTANCE: "far"},
            {tsconfig.ENV_FLAT: "maybe"},
            {tsconfig.ENV_VERSION: "../../etc/passwd"},
            {tsconfig.ENV_VERSION: "26.1/2"},
        ]
        for env in cases:
            with self.subTest(env=env):
                with self.assertRaises(ConfigError):
                    Config.from_env(env, repo_root=self.fake_repo)

    def test_empty_environment_values_fall_back_to_defaults(self) -> None:
        cfg = Config.from_env(
            {
                tsconfig.ENV_DATA_DIR: "",
                tsconfig.ENV_PORT: "  ",
                tsconfig.ENV_MEMORY: "",
                tsconfig.ENV_VERSION: "",
                tsconfig.ENV_VIEW_DISTANCE: "",
            },
            repo_root=self.fake_repo,
        )
        self.assertEqual(cfg.port, tsconfig.DEFAULT_PORT)
        self.assertEqual(cfg.memory, tsconfig.DEFAULT_MEMORY)
        self.assertEqual(cfg.version, tsconfig.DEFAULT_VERSION)
        self.assertEqual(cfg.view_distance, tsconfig.DEFAULT_VIEW_DISTANCE)


class ServerPropertiesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("props-")
        self.addCleanup(_support.cleanup, self.scratch)
        self.cfg = _support.make_config(self.scratch)

    def parse(self, text: str) -> dict[str, str]:
        values: dict[str, str] = {}
        for line in text.splitlines():
            if not line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            self.assertNotIn(key, values, f"duplicate key {key}")
            values[key] = value
        return values

    def test_generated_properties_bind_loopback_offline_flat_and_small(self) -> None:
        text = render_server_properties(self.cfg)
        values = self.parse(text)
        self.assertEqual(values["server-ip"], "127.0.0.1")
        self.assertEqual(values["online-mode"], "false")
        self.assertEqual(values["server-port"], "25571")
        self.assertEqual(values["enforce-secure-profile"], "false")
        self.assertEqual(values["view-distance"], "6")
        self.assertEqual(values["simulation-distance"], "6")
        self.assertEqual(values["level-type"], "minecraft" + chr(92) + ":flat")
        self.assertEqual(values["generate-structures"], "false")
        self.assertEqual(values["generator-settings"], "{}")
        self.assertEqual(values["pause-when-empty-seconds"], "0")
        self.assertEqual(values["level-name"], "world")
        self.assertEqual(values["difficulty"], "peaceful")
        self.assertTrue(text.startswith(tsconfig.PROPERTIES_HEADER))
        self.assertTrue(text.endswith(chr(10)))

    def test_non_flat_world_switches_level_type(self) -> None:
        cfg = _support.make_config(self.scratch, BLOODCRAFT_TEST_FLAT="0")
        values = self.parse(render_server_properties(cfg))
        self.assertEqual(values["level-type"], "minecraft" + chr(92) + ":normal")
        self.assertEqual(values["generate-structures"], "true")

    def test_existing_file_is_merged_preserving_user_keys(self) -> None:
        existing = "\n".join(
            [
                "# a comment written by hand",
                "motd=My own motd",
                "server-port=1234",
                "online-mode=true",
                "server-ip=0.0.0.0",
                "custom-key=keep-me",
                "view-distance=10",
                "duplicate=first",
                "duplicate=second",
            ]
        )
        text = render_server_properties(self.cfg, existing)
        values = self.parse(text)
        self.assertEqual(values["motd"], "My own motd")
        self.assertEqual(values["custom-key"], "keep-me")
        self.assertEqual(values["duplicate"], "first")
        self.assertEqual(values["server-port"], "25571")
        self.assertEqual(values["online-mode"], "false")
        self.assertEqual(values["server-ip"], "127.0.0.1")
        self.assertEqual(values["view-distance"], "6")
        self.assertNotIn("# a comment written by hand", text)
        self.assertNotIn("0.0.0.0", text)
        self.assertNotIn("online-mode=true", text)

    def test_rendering_is_idempotent(self) -> None:
        once = render_server_properties(self.cfg)
        twice = render_server_properties(self.cfg, once)
        self.assertEqual(once, twice)
        custom = render_server_properties(self.cfg, "motd=custom\nserver-port=1\n")
        self.assertEqual(custom, render_server_properties(self.cfg, custom))


if __name__ == "__main__":
    unittest.main()
