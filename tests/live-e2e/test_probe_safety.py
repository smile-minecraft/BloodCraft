"""Offline tests for the live probe safety layer.

Nothing here talks to a server: the guard, the config reader, the cleanup and
the opt-in check are all exercised against a fake transport, and the probes'
own entry points are driven with a fake `Rcon` so "nothing was sent" is an
assertion rather than a promise.

Run with:

    python3 -m unittest discover -s tests/live-e2e -t tests/live-e2e
"""
import os
import re
import unittest

import liveharness as H

RUN_TAG = "bloodcraft_probe_testtag"
BOT_PREFIX = "piProbe"


def rcon(**kwargs):
    """A client whose transport records what it was asked to send."""
    sent = []

    def transport(endpoint, token, command, timeout):
        sent.append(command)
        return "ok"

    kwargs.setdefault("config", {"endpoint": "http://example.invalid/mcp", "token": "t"})
    kwargs.setdefault("bot_prefix", BOT_PREFIX)
    kwargs.setdefault("run_tag", RUN_TAG)
    kwargs.setdefault("transport", transport)
    client = H.Rcon(**kwargs)
    client.transport_log = sent
    # The names the older tests address, registered the way a probe registers
    # them (that is what the player-target guard checks against).
    for suffix in ("dig01",):
        client.bot_name(suffix)
    return client


class GuardTests(unittest.TestCase):
    def test_an_untagged_kill_is_refused(self):
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError) as caught:
            client.write("kill @e[type=!player]")
        self.assertIn("tag", str(caught.exception))
        self.assertEqual(client.transport_log, [])

    def test_a_kill_scoped_by_distance_is_still_refused(self):
        # The shape that was actually used before: a radius around a coordinate
        # reaches every player mob inside it, not just the probe's.
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.write("kill @e[type=minecraft:cow,x=340,y=80,z=340,distance=..20]")
        self.assertEqual(client.transport_log, [])

    def test_a_tagged_kill_is_allowed(self):
        client = rcon(allow_world_changes=True)
        client.write(H.kill_tagged_command(RUN_TAG))
        self.assertEqual(client.transport_log, [f"kill @e[tag={RUN_TAG}]"])

    def test_another_runs_tag_is_refused(self):
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.write("kill @e[tag=bloodcraft_probe_someoneelse]")

    def test_a_tagged_kill_with_a_type_still_carries_the_tag(self):
        client = rcon(allow_world_changes=True)
        client.write(H.kill_tagged_command(RUN_TAG, "minecraft:pig"))
        self.assertEqual(client.transport_log,
                         [f"kill @e[tag={RUN_TAG},type=minecraft:pig]"])

    def test_every_open_selector_needs_the_tag(self):
        client = rcon(allow_world_changes=True)
        for command in ("give @a minecraft:stone",
                        "tp @p 0 64 0",
                        "particle minecraft:flame @r 0 0 0 0 0 0 0 1",
                        "effect give @e[type=pig] speed"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_gamemode_for_every_player_is_refused(self):
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.write("gamemode creative @a")
        self.assertEqual(client.transport_log, [])

    def test_gamemode_for_another_player_is_refused(self):
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.write("gamemode creative SomebodyElse")

    def test_gamemode_for_this_runs_bot_is_allowed(self):
        client = rcon(allow_world_changes=True)
        client.write(f"gamemode survival {BOT_PREFIX}dig01")
        self.assertEqual(client.transport_log, [f"gamemode survival {BOT_PREFIX}dig01"])

    def test_teleporting_another_player_is_refused(self):
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.write("tp SomebodyElse 0 64 0")

    def test_teleporting_this_runs_bot_is_allowed(self):
        client = rcon(allow_world_changes=True)
        client.write(H.teleport_command(f"{BOT_PREFIX}dig01", 1.5, 80.0, 2.5))
        self.assertEqual(client.transport_log, [f"tp {BOT_PREFIX}dig01 1.5 80.0 2.5"])

    def test_a_command_outside_the_allow_list_is_refused(self):
        client = rcon(allow_world_changes=True)
        for command in ("op SomebodyElse", "stop", "difficulty peaceful",
                        "time set 0", "setworldspawn 0 0 0"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_writes_are_refused_without_the_opt_in(self):
        client = rcon(allow_world_changes=False)
        for command in ("setblock 1 2 3 minecraft:stone keep",
                        "fill 1 2 3 4 5 6 minecraft:air keep",
                        f"gamemode survival {BOT_PREFIX}dig01",
                        H.summon_command("minecraft:pig", 1, 2, 3, RUN_TAG)):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_reads_still_need_the_opt_in_because_nothing_may_be_sent(self):
        client = rcon(allow_world_changes=False)
        with self.assertRaises(H.ProbeError):
            client.call("version")
        self.assertEqual(client.transport_log, [])

    def test_read_command_cannot_be_used_to_write(self):
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.read("setblock 1 2 3 minecraft:stone keep")
        self.assertEqual(client.transport_log, [])

    def test_reads_are_allowed_once_opted_in(self):
        client = rcon(allow_world_changes=True)
        self.assertEqual(client.read("version"), "ok")
        self.assertEqual(client.transport_log, ["version"])


class OptInTests(unittest.TestCase):
    def test_a_probe_without_the_flag_stops_before_anything(self):
        with self.assertRaises(H.ProbeError) as caught:
            H.require_world_changes(False, ["probe_live_dig.py"])
        message = str(caught.exception)
        self.assertIn("--allow-world-changes", message)
        self.assertIn("Nothing was sent", message)

    def test_the_flag_lets_it_continue(self):
        H.require_world_changes(True, ["probe_live_dig.py"])

    def test_every_probe_main_refuses_before_sending_anything(self):
        import probe_combat
        import probe_dig
        import probe_live_attack
        import probe_live_dig
        import probe_live_particles
        import probe_particles

        probes = [probe_live_dig, probe_live_attack, probe_live_particles,
                  probe_dig, probe_combat, probe_particles]
        for module in probes:
            name = module.__name__ + ".py"
            with self.assertRaises(H.ProbeError, msg=name) as caught:
                module.main([name])
            self.assertIn("--allow-world-changes", str(caught.exception))


class ConfigTests(unittest.TestCase):
    def test_a_missing_endpoint_is_an_error_with_no_default(self):
        env = {H.ENV_TOKEN: "t"}
        with self.assertRaises(H.ProbeError) as caught:
            H.config_from_env(env)
        self.assertIn(H.ENV_ENDPOINT, str(caught.exception))

    def test_a_missing_token_is_an_error_with_no_default(self):
        env = {H.ENV_ENDPOINT: "http://example.invalid/mcp"}
        with self.assertRaises(H.ProbeError) as caught:
            H.config_from_env(env)
        self.assertIn(H.ENV_TOKEN, str(caught.exception))
        self.assertIn(H.ENV_TOKEN_FILE, str(caught.exception))

    def test_an_unreadable_token_file_names_the_path(self):
        env = {H.ENV_ENDPOINT: "http://example.invalid/mcp",
               H.ENV_TOKEN_FILE: "/nonexistent/token"}
        with self.assertRaises(H.ProbeError) as caught:
            H.config_from_env(env)
        self.assertIn("/nonexistent/token", str(caught.exception))

    def test_an_empty_token_file_is_an_error(self):
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".token", delete=False) as handle:
            handle.write("\n")
            path = handle.name
        try:
            env = {H.ENV_ENDPOINT: "http://example.invalid/mcp",
                   H.ENV_TOKEN_FILE: path}
            with self.assertRaises(H.ProbeError) as caught:
                H.config_from_env(env)
            self.assertIn("empty", str(caught.exception))
        finally:
            os.unlink(path)

    def test_a_token_file_is_read(self):
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".token", delete=False) as handle:
            handle.write("secret\n")
            path = handle.name
        try:
            config = H.config_from_env({H.ENV_ENDPOINT: "http://example.invalid/mcp",
                                        H.ENV_TOKEN_FILE: path})
            self.assertEqual(config["token"], "secret")
        finally:
            os.unlink(path)

    def test_the_token_itself_wins_over_the_file(self):
        config = H.config_from_env({H.ENV_ENDPOINT: "http://example.invalid/mcp",
                                    H.ENV_TOKEN: "direct",
                                    H.ENV_TOKEN_FILE: "/nonexistent/token"})
        self.assertEqual(config["token"], "direct")


class CleanupTests(unittest.TestCase):
    def test_cleanup_runs_every_step_in_reverse(self):
        client = rcon(allow_world_changes=True)
        cleanup = H.Cleanup(client)
        cleanup.add(client_step := H.kill_tagged_command(RUN_TAG), "entities")
        cleanup.add(client_step2 := "fill 0 0 0 1 1 1 minecraft:stone keep", "arena")
        cleanup.run()
        self.assertEqual(client.transport_log, [client_step2, client_step])

    def test_a_failing_step_is_reported_and_raises(self):
        def transport(endpoint, token, command, timeout):
            if command.startswith("fill"):
                raise OSError("connection reset")
            return "ok"

        client = rcon(allow_world_changes=True, transport=transport)
        cleanup = H.Cleanup(client)
        cleanup.add(H.kill_tagged_command(RUN_TAG), "entities")
        cleanup.add("fill 0 0 0 1 1 1 minecraft:stone keep", "arena")
        failures = cleanup.run()
        self.assertEqual(len(failures), 1)
        self.assertIn("connection reset", failures[0][2])
        with self.assertRaises(H.ProbeError) as caught:
            cleanup.raise_on_failure()
        self.assertIn("arena", str(caught.exception))

    def test_a_refusal_from_the_console_counts_as_a_failure(self):
        def transport(endpoint, token, command, timeout):
            if command.startswith("fill"):
                return "Unknown or incomplete command. See below for error"
            return "ok"

        client = rcon(allow_world_changes=True, transport=transport)
        cleanup = H.Cleanup(client)
        cleanup.add("fill 0 0 0 1 1 1 minecraft:stone keep", "arena")
        failures = cleanup.run()
        self.assertEqual(len(failures), 1)
        with self.assertRaises(H.ProbeError):
            cleanup.raise_on_failure()

    def test_a_kill_that_finds_nothing_is_not_a_failure(self):
        def transport(endpoint, token, command, timeout):
            return "No entity was found"

        client = rcon(allow_world_changes=True, transport=transport)
        cleanup = H.Cleanup(client)
        cleanup.add(H.kill_tagged_command(RUN_TAG), "entities")
        self.assertEqual(cleanup.run(), [])


class SiteTests(unittest.TestCase):
    def site(self):
        return H.Site(rcon(allow_world_changes=True), x1=0, y1=64, z1=0,
                      x2=2, y2=66, z2=2)

    def test_an_empty_site_passes(self):
        site = self.site()
        site.verify_empty([0] * len(site.points()))

    def test_an_occupied_cell_aborts_before_any_write(self):
        client = rcon(allow_world_changes=True)
        site = H.Site(client, x1=0, y1=64, z1=0, x2=2, y2=66, z2=2)
        states = [0] * len(site.points())
        states[-1] = 1          # one block of stone somewhere in the volume
        with self.assertRaises(H.ProbeError) as caught:
            site.verify_empty(states)
        self.assertIn("not empty", str(caught.exception))
        self.assertEqual(client.transport_log, [])

    def test_an_unloaded_cell_aborts(self):
        site = self.site()
        states = [0] * len(site.points())
        states[3] = None
        with self.assertRaises(H.ProbeError) as caught:
            site.verify_empty(states)
        self.assertIn("not loaded", str(caught.exception))

    def test_a_short_read_aborts(self):
        site = self.site()
        with self.assertRaises(H.ProbeError):
            site.verify_empty([0, 0])

    def test_the_floor_is_placed_with_keep_and_never_replace(self):
        client = rcon(allow_world_changes=True)
        site = H.Site(client, x1=0, y1=64, z1=0, x2=2, y2=66, z2=2)
        site.build()
        for command in client.transport_log:
            self.assertTrue(command.startswith("fill"), command)
            self.assertTrue(command.endswith("keep"), command)
            self.assertNotIn("replace", command)

    def test_the_restore_puts_the_checked_volume_back_to_air(self):
        client = rcon(allow_world_changes=True)
        site = H.Site(client, x1=0, y1=64, z1=0, x2=2, y2=66, z2=2)
        site.verify_empty([0] * len(site.points()))
        site.build()
        client.transport_log.clear()
        site.restore()
        self.assertEqual(client.transport_log, ["fill 0 64 0 2 66 2 minecraft:air replace"])

    def test_a_restore_without_a_verified_read_is_refused(self):
        client = rcon(allow_world_changes=True)
        site = H.Site(client, x1=0, y1=64, z1=0, x2=2, y2=66, z2=2)
        with self.assertRaises(H.ProbeError):
            site.restore()
        self.assertEqual(client.transport_log, [])


class RepoTests(unittest.TestCase):
    def test_no_probe_file_carries_a_personal_path(self):
        # This file is skipped because it quotes the refused shapes on purpose;
        # every other probe has to be clean.
        here = os.path.dirname(os.path.abspath(__file__))
        own = os.path.basename(__file__)
        offenders = []
        for name in os.listdir(here):
            if not name.endswith(".py") or name == own:
                continue
            with open(os.path.join(here, name), "r", encoding="utf-8") as handle:
                if re.search(r"/Users/|/home/", handle.read()):
                    offenders.append(name)
        self.assertEqual(offenders, [])

    def test_no_probe_file_carries_an_untagged_kill(self):
        here = os.path.dirname(os.path.abspath(__file__))
        own = os.path.basename(__file__)
        offenders = []
        for name in os.listdir(here):
            if not name.endswith(".py") or name == own:
                continue
            with open(os.path.join(here, name), "r", encoding="utf-8") as handle:
                for line in handle:
                    if "kill @" in line and "tag=" not in line:
                        offenders.append(f"{name}: {line.strip()}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()


class SelectorDefaultDenyTests(unittest.TestCase):
    """A selector the guard does not know about must be refused, not skipped."""

    def test_every_selector_sigil_is_refused_unless_it_carries_the_tag(self):
        client = rcon(allow_world_changes=True)
        for sigil in ("a", "e", "n", "p", "r", "s", "d", "x"):
            with self.assertRaises(H.ProbeError, msg=sigil):
                client.write(f"kill @{sigil}")
        self.assertEqual(client.transport_log, [])

    def test_the_nearest_entity_selector_cannot_kill(self):
        # `@n` is the newest selector and was missing from the old list, so
        # `kill @n` used to pass straight through.
        client = rcon(allow_world_changes=True)
        with self.assertRaises(H.ProbeError):
            client.write("kill @n")
        self.assertEqual(client.transport_log, [])

    def test_sigils_are_refused_case_insensitively(self):
        client = rcon(allow_world_changes=True)
        for command in ("kill @E", "kill @A", "kill @N[limit=1]"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_a_negated_tag_does_not_count(self):
        client = rcon(allow_world_changes=True)
        for command in (f"kill @e[tag=!{RUN_TAG}]",
                        "kill @e[tag=!bloodcraft_probe_other]",
                        "kill @e[tag=]"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_only_a_tagged_entity_selector_is_allowed(self):
        client = rcon(allow_world_changes=True)
        client.write(H.kill_tagged_command(RUN_TAG))
        self.assertEqual(client.transport_log, [f"kill @e[tag={RUN_TAG}]"])

    def test_only_the_shapes_the_probes_build_are_allowed(self):
        client = rcon(allow_world_changes=True)
        client.write(H.kill_tagged_command(RUN_TAG, "minecraft:pig"))
        self.assertEqual(len(client.transport_log), 1)
        with self.assertRaises(H.ProbeError):
            client.write(f"kill @e[tag={RUN_TAG},type=minecraft:pig,limit=4]")
        self.assertEqual(len(client.transport_log), 1)

    def test_a_command_with_a_newline_is_refused(self):
        client = rcon(allow_world_changes=True)
        for command in ("version\nkill @e[type=!player]",
                        "version\rkill @e[type=!player]",
                        "version\x00kill"):
            with self.assertRaises(H.ProbeError, msg=repr(command)):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_a_command_with_any_control_character_is_refused(self):
        client = rcon(allow_world_changes=True)
        for command in ("version\x07", "version\tlist", "version\x1b[2J"):
            with self.assertRaises(H.ProbeError, msg=repr(command)):
                client.write(command)
        self.assertEqual(client.transport_log, [])


class PlayerTargetTests(unittest.TestCase):
    """The player a command targets has to be the word the command puts it in."""

    def client(self):
        client = rcon(allow_world_changes=True)
        client.bot_name("dig01")          # registers the name
        return client

    def test_give_names_the_player_second(self):
        client = self.client()
        client.write("give piProbedig01 minecraft:stone 1")
        self.assertEqual(client.transport_log, ["give piProbedig01 minecraft:stone 1"])

    def test_give_to_somebody_else_is_refused(self):
        client = self.client()
        # The old code looked at the last word, so `SomebodyElse` passed as long
        # as the *count* happened to look like a name.
        with self.assertRaises(H.ProbeError):
            client.write("give SomebodyElse minecraft:stone piProbe")
        self.assertEqual(client.transport_log, [])

    def test_clear_names_the_player_second(self):
        client = self.client()
        client.write("clear piProbedig01")
        self.assertEqual(client.transport_log, ["clear piProbedig01"])

    def test_tp_names_the_player_second(self):
        client = self.client()
        client.write("tp piProbedig01 1 2 3")
        self.assertEqual(client.transport_log, ["tp piProbedig01 1 2 3"])

    def test_gamemode_names_the_player_third(self):
        client = self.client()
        client.write("gamemode survival piProbedig01")
        self.assertEqual(client.transport_log, ["gamemode survival piProbedig01"])

    def test_gamemode_with_the_player_missing_is_refused(self):
        client = self.client()
        for command in ("gamemode creative", "gamemode", "clear", "give piProbedig01"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_a_prefix_match_is_not_a_registered_bot(self):
        client = self.client()
        # Same prefix, different name: it is not a bot this run logged in.
        for command in ("gamemode survival piProbedig02",
                        "clear piProbex",
                        "tp piProbeFake 1 2 3"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_an_unregistered_lookalike_is_refused_even_with_the_exact_prefix(self):
        client = rcon(allow_world_changes=True)
        client.bot_name("dig01")
        with self.assertRaises(H.ProbeError):
            client.write("gamemode survival piProbedig0")


class PlacementGuardTests(unittest.TestCase):
    """Writes are `keep` only; a restore is a separate, registered path."""

    def client(self):
        client = rcon(allow_world_changes=True)
        client.bot_name("dig01")
        return client

    def test_a_fill_with_replace_is_refused(self):
        client = self.client()
        with self.assertRaises(H.ProbeError):
            client.write("fill 0 64 0 2 66 2 minecraft:air replace")
        self.assertEqual(client.transport_log, [])

    def test_a_setblock_with_replace_is_refused(self):
        client = self.client()
        with self.assertRaises(H.ProbeError):
            client.write("setblock 0 64 0 minecraft:air replace")
        self.assertEqual(client.transport_log, [])

    def test_a_keep_fill_and_setblock_are_allowed(self):
        client = self.client()
        client.write("fill 0 64 0 2 66 2 minecraft:stone keep")
        client.write("setblock 0 64 0 minecraft:stone keep")
        self.assertEqual(len(client.transport_log), 2)

    def test_a_destructive_fill_mode_is_refused(self):
        client = self.client()
        for mode in ("destroy", "hollow", "outline"):
            with self.assertRaises(H.ProbeError, msg=mode):
                client.write(f"fill 0 64 0 2 66 2 minecraft:stone {mode}")
        self.assertEqual(client.transport_log, [])

    def test_a_summon_without_the_run_tag_is_refused(self):
        client = self.client()
        for command in ("summon minecraft:pig 0 64 0",
                        'summon minecraft:pig 0 64 0 {NoAI:1b}',
                        f'summon minecraft:pig 0 64 0 {{Tags:["bloodcraft_probe_other"]}}'):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_a_summon_with_the_run_tag_is_allowed(self):
        client = self.client()
        client.write(H.summon_command("minecraft:pig", 0, 64, 0, RUN_TAG))
        self.assertEqual(len(client.transport_log), 1)

    def test_a_restore_of_an_unverified_range_is_refused(self):
        client = self.client()
        with self.assertRaises(H.ProbeError):
            client.restore_fill((0, 64, 0, 2, 66, 2))
        self.assertEqual(client.transport_log, [])

    def test_a_restore_of_a_verified_range_is_allowed(self):
        client = self.client()
        client.register_empty((0, 64, 0, 2, 66, 2))
        client.restore_fill((0, 64, 0, 2, 66, 2))
        self.assertEqual(client.transport_log, ["fill 0 64 0 2 66 2 minecraft:air replace"])

    def test_a_restore_outside_the_verified_range_is_refused(self):
        client = self.client()
        client.register_empty((0, 64, 0, 2, 66, 2))
        with self.assertRaises(H.ProbeError):
            client.restore_fill((0, 64, 0, 9, 66, 9))
        self.assertEqual(client.transport_log, [])

    def test_a_cleanup_restore_of_an_unverified_range_is_never_sent(self):
        client = self.client()
        cleanup = H.Cleanup(client)
        cleanup.add_restore((0, 64, 0, 50, 80, 50))
        self.assertEqual(len(cleanup.run()), 1)
        self.assertEqual(client.transport_log, [])

    def test_a_cleanup_restore_of_an_unplaced_cell_is_never_sent(self):
        client = self.client()
        cleanup = H.Cleanup(client)
        cleanup.add_cell_restore((5, 64, 5))
        self.assertEqual(len(cleanup.run()), 1)
        self.assertEqual(client.transport_log, [])

    def test_a_direct_restore_argument_does_not_bypass_the_registry(self):
        client = self.client()
        cells = (0, 64, 0, 2, 66, 2)
        with self.assertRaises(H.ProbeError):
            client.call("fill 0 64 0 2 66 2 minecraft:air replace",
                        restore=("range", cells))
        self.assertEqual(client.transport_log, [])

    def test_a_block_that_did_not_land_is_an_error_and_not_restorable(self):
        client = rcon(allow_world_changes=True,
                      transport=lambda *_: "Could not set the block")
        with self.assertRaises(H.ProbeError):
            client.place_block(5, 64, 5, "minecraft:dirt")
        with self.assertRaises(H.ProbeError):
            client.restore_cell(5, 64, 5)

    def test_the_tag_must_be_a_real_filter_not_text_inside_another(self):
        client = self.client()
        for command in (f'kill @e[name=",tag={RUN_TAG},"]',
                        f"kill @e[tag={RUN_TAG}] @e",
                        f"kill Smile @e[tag={RUN_TAG}]"):
            with self.assertRaises(H.ProbeError, msg=command):
                client.write(command)
        self.assertEqual(client.transport_log, [])

    def test_the_summon_tag_must_be_on_the_summoned_entity(self):
        client = self.client()
        for data in (f"{{CustomName:'Tags:[\"{RUN_TAG}\"]'}}",
                     f'{{Passengers:[{{id:"minecraft:pig",Tags:["{RUN_TAG}"]}}]}}',
                     f'{{Tags:["{RUN_TAG}"],Passengers:[{{id:"minecraft:pig"}}]}}',
                     f'{{Tags:["{RUN_TAG}"],Tags:["other"]}}'):
            with self.assertRaises(H.ProbeError, msg=data):
                client.write(f"summon minecraft:pig 0 64 0 {data}")
        self.assertEqual(client.transport_log, [])

    def test_dig_targets_are_air_above_the_floor(self):
        """A target on the floor layer would silently stay floor stone."""
        world = {}

        def transport(endpoint, token, command, timeout):
            words = command.split()
            if words[0] == "fill":
                x1, y1, z1, x2, y2, z2 = map(int, words[1:7])
                for x in range(x1, x2 + 1):
                    for y in range(y1, y2 + 1):
                        for z in range(z1, z2 + 1):
                            if words[8] == "replace" or world.get(
                                    (x, y, z), "minecraft:air") == "minecraft:air":
                                world[(x, y, z)] = words[7]
            elif words[0] == "setblock":
                cell = tuple(map(int, words[1:4]))
                if words[5] == "keep" and world.get(cell) != "minecraft:air":
                    return "Could not set the block"
                world[cell] = words[4]
            return "ok"

        client = rcon(allow_world_changes=True, transport=transport)
        site = H.Site(client, x1=0, y1=64, z1=0, x2=4, y2=68, z2=4)
        site.verify_empty([0] * len(site.points()))
        site.build()
        for x, y, z in site.target_points():
            client.place_block(x, y, z, "minecraft:dirt")
            self.assertEqual(world[(x, y, z)], "minecraft:dirt")
            # The bot stands one block to the west, on the floor.
            self.assertEqual(world[(x - 1, y - 1, z)], "minecraft:stone")
            client.restore_cell(x, y, z)
        for x, y, z in site.floor_points():
            self.assertEqual(world[(x, y, z)], "minecraft:stone")
        site.restore()
        self.assertEqual(set(world.values()), {"minecraft:air"})

    def test_the_target_layer_skips_the_column_the_bot_stands_in(self):
        """A target in the centre column lands inside the bot's own body.

        `Site.centre()` is where `probe_dig.py` puts the bot, so a dig target in
        that column is placed in the two cells the bot occupies. The probe
        walks a fresh target per attempt, and without this exclusion its
        eighteenth cell is exactly the block the bot is standing in.
        """
        client = self.client()
        site = H.Site(client, x1=0, y1=64, z1=0, x2=6, y2=68, z2=6)
        centre_x = (site.x1 + site.x2) // 2
        centre_z = (site.z1 + site.z2) // 2
        points = site.target_points()

        # The stand point really is in that column, so the exclusion is the one
        # that matters rather than an accident of an even width.
        self.assertEqual(site.centre()[0], centre_x + 0.5)
        self.assertEqual(site.centre()[2], centre_z + 0.5)
        self.assertNotIn((centre_x, site.y1 + 1, centre_z), points)
        self.assertEqual([p for p in points if p[0] == centre_x], [])

        # The westmost column stays out and every other cell stays in, so the
        # layer is a rectangle minus two columns and nothing else.
        self.assertEqual(set(points),
                         {(x, site.y1 + 1, z)
                          for x in range(site.x1 + 1, site.x2 + 1)
                          for z in range(site.z1, site.z2 + 1)
                          if x != centre_x})
        self.assertEqual(len(points), len(set(points)))

    def test_the_dig_probes_use_the_target_layer(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ("probe_dig.py", "probe_live_dig.py"):
            with open(os.path.join(here, name), encoding="utf-8") as handle:
                source = handle.read()
            self.assertIn("site.target_points()", source, name)
            self.assertNotIn("site.floor_points()", source, name)

    def test_a_cell_restore_is_allowed_only_for_a_cell_this_run_placed(self):
        client = self.client()
        with self.assertRaises(H.ProbeError):
            client.restore_cell(5, 64, 5)
        client.place_block(5, 64, 5, "minecraft:stone")
        client.restore_cell(5, 64, 5)
        self.assertEqual(client.transport_log,
                         ["setblock 5 64 5 minecraft:stone keep",
                          "setblock 5 64 5 minecraft:air replace"])
