"""Mocked checks for the silence gate. No PipeWire or Bluetooth access."""

import argparse
from array import array
import unittest
from unittest.mock import Mock, patch

import silence_gate as gate


def _node(node_id, serial, media_class, name, state="running", app=None):
    node_props = {
        "object.serial": serial,
        "media.class": media_class,
        "node.name": name,
    }
    if app is not None:
        node_props["application.name"] = app
    return {
        "id": node_id,
        "type": "PipeWire:Interface:Node",
        "info": {
            "state": state,
            "props": node_props,
        },
    }


def _link(out_id, in_id, state="active"):
    return {
        "type": "PipeWire:Interface:Link",
        "info": {"output-node-id": out_id, "input-node-id": in_id, "state": state},
    }


def _meta(entries):
    # Matches live pw-dump schema where PipeWire:Interface:Metadata stores props at top level.
    return {
        "id": 41,
        "type": "PipeWire:Interface:Metadata",
        "props": {"metadata.name": "default"},
        "metadata": entries,
    }


class GateChecks(unittest.TestCase):
    def test_address_is_validated_and_normalized(self):
        self.assertEqual(gate.bluetooth_address("aa:bb:cc:dd:ee:ff"), "AA:BB:CC:DD:EE:FF")
        with self.assertRaises(argparse.ArgumentTypeError):
            gate.bluetooth_address("headphones")

    def test_has_sound_ignores_dither_and_detects_audio(self):
        self.assertFalse(gate.has_sound(b"\x00" * 16))
        self.assertFalse(gate.has_sound(array("h", [0, 1, -1, 8, -8]).tobytes()))
        self.assertTrue(gate.has_sound(array("h", [0, 0, 9, 0]).tobytes()))
        self.assertTrue(gate.has_sound(array("h", [0, -12, 0]).tobytes()))
        self.assertFalse(gate.has_sound(b"\x01"))

    def test_set_metadata_passes_negative_sentinels_as_positional_arguments(self):
        prefix = ["pw-metadata", "-n", "default"]
        cases = [
            ({"value": "-1", "type": "Spa:Id"}, ["--", "20", "target.node", "-1", "Spa:Id"]),
            ({"value": -1, "type": "Spa:Id"}, ["--", "20", "target.node", "-1", "Spa:Id"]),
            (None, ["-d", "--", "20", "target.node"]),
        ]
        for entry, expected in cases:
            with self.subTest(entry=entry), patch.object(gate.subprocess, "run") as run:
                gate.set_metadata(20, "target.node", entry)
                self.assertEqual(run.call_args.args[0], prefix + expected)

    def test_analyze_graph_scopes_to_headphones_and_detects_reclaim_and_stray(self):
        items = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(11, 101, "Audio/Sink", "alsa_output.speakers"),
            _node(12, 102, "Audio/Sink", "silence-gate-1"),
            _node(20, 200, "Stream/Output/Audio", "Browser"),
            _node(21, 201, "Stream/Output/Audio", "Notifier"),
            _node(22, 202, "Stream/Output/Audio", "ParkedStillOnNull"),
            _node(23, 203, "Stream/Output/Audio", "UserMovedToSpeakers"),
            _node(24, 204, "Stream/Output/Audio", "BrowserSecondTabInheritedNull"),
            _link(20, 10),
            _link(21, 11),
            _link(22, 12),
            _link(23, 11),
            _link(24, 12),
        ]
        graph = gate.analyze_graph(
            items,
            ("AA:BB:CC:DD:EE:FF", "AA_BB_CC_DD_EE_FF"),
            parked_serials={202, 203},
            null_node_id=12,
        )
        self.assertEqual(graph["headphone_ids"], {10})
        self.assertEqual(graph["feeding"], {200})
        self.assertEqual(graph["parked_running"], {202})
        self.assertEqual(graph["reclaimed"], {203})
        self.assertEqual(graph["stray_on_null"], {204})

    def test_per_stream_parking_restores_explicit_route_and_adopts_stray_streams(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        fake_recorders = {}

        def fake_listen(monitored, now):
            for serial in monitored - fake_recorders.keys():
                proc = Mock()
                proc.poll.return_value = None
                fake_recorders[serial] = proc
                g.recorders[serial] = proc
                if serial not in g.parked:
                    g.last_sound[serial] = now

        def fake_create():
            owner = Mock()
            owner.poll.return_value = None
            g.owner = owner
            g.null_node_id = 99
            g.null_serial = 999

        def fake_destroy():
            g.owner = None
            g.null_node_id = None
            g.null_serial = None

        explicit_route = {"subject": 20, "key": "target.object", "value": "100", "type": "Spa:Id"}
        items_one = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA", app="Browser"),
            _link(20, 10),
            _meta([explicit_route]),
        ]
        items_two = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(99, 999, "Audio/Sink", "silence-gate-1"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA", app="Browser"),
            _node(21, 201, "Stream/Output/Audio", "BrowserB", app="Browser"),
            _node(22, 202, "Stream/Output/Audio", "BrowserStrayOnNull", app="Browser"),
            _link(20, 99),
            _link(21, 10),
            _link(22, 99),
            _meta([]),
        ]

        with patch.object(g, "listen", side_effect=fake_listen), \
             patch.object(g, "_create_null_sink", side_effect=fake_create), \
             patch.object(g, "_destroy_null_sink", side_effect=fake_destroy), \
             patch.object(gate, "set_metadata") as set_meta:
            with patch.object(gate, "snapshot", return_value=items_one), \
                 patch.object(gate.time, "monotonic", return_value=10.0):
                g.step()
            self.assertEqual(g.parked, {})
            set_meta.assert_not_called()

            with patch.object(gate, "snapshot", return_value=items_one), \
                 patch.object(gate.time, "monotonic", return_value=14.0):
                g.step()
            self.assertEqual(g.parked, {})
            set_meta.assert_not_called()

            g.last_pcm[200] = 13.9
            with patch.object(gate, "snapshot", return_value=items_one), \
                 patch.object(gate.time, "monotonic", return_value=14.0):
                g.step()
            self.assertIn(200, g.parked)
            self.assertEqual(g.parked[200][1]["target.object"], explicit_route)
            set_meta.assert_called_once_with(20, "target.object", {"value": "999", "type": "Spa:Id"})

            set_meta.reset_mock()
            g.last_pcm[200] = 14.9
            with patch.object(gate, "snapshot", return_value=items_two), \
                 patch.object(gate.time, "monotonic", return_value=15.0):
                g.step()
            self.assertIn(200, g.parked)
            self.assertIn(202, g.parked)
            self.assertIn(202, g.recorders)
            self.assertNotIn(201, g.parked)
            set_meta.assert_not_called()

            g.last_pcm[200] = 15.2
            g.last_pcm[202] = 15.2
            g.last_sound[202] = 15.2
            with patch.object(gate, "snapshot", return_value=items_two), \
                 patch.object(gate.time, "monotonic", return_value=15.3):
                g.step()
            self.assertNotIn(202, g.parked)
            self.assertIn(200, g.parked)
            self.assertTrue(g.closed)
            set_meta.assert_any_call(22, "target.object", explicit_route)

            set_meta.reset_mock()
            g.last_pcm[200] = 15.5
            g.last_sound[200] = 15.5
            with patch.object(gate, "snapshot", return_value=items_two), \
                 patch.object(gate.time, "monotonic", return_value=15.6):
                g.step()
            self.assertEqual(g.parked, {})
            self.assertFalse(g.closed)
            set_meta.assert_any_call(20, "target.object", explicit_route)

    def test_stalled_meter_unparks_and_unpark_all_isolates_failures(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        g.owner = Mock()
        g.owner.poll.return_value = None
        g.null_node_id = 99
        g.null_serial = 999
        nodes = {
            20: _node(20, 200, "Stream/Output/Audio", "BrowserA"),
            21: _node(21, 201, "Stream/Output/Audio", "BrowserB"),
        }
        g.parked = {
            200: (20, {"target.object": None, "target.node": None}),
            201: (21, {"target.object": None, "target.node": None}),
        }
        g.parked_at = {200: 10.0, 201: 10.0}

        calls = []
        def flaky_set(subject, key, entry):
            calls.append((subject, key))
            if subject == 20 and key == "target.object":
                raise RuntimeError("transient metadata failure")

        with patch.object(gate, "set_metadata", side_effect=flaky_set), \
             patch.object(g, "_terminate"):
            g.unpark_all(list(nodes.values()))
        self.assertIn((21, "target.object"), calls)
        self.assertIn((21, "target.node"), calls)
        self.assertEqual(g.parked, {})

        g2 = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        g2.owner = Mock()
        g2.owner.poll.return_value = None
        g2.null_node_id = 99
        g2.null_serial = 999
        g2.parked = {200: (20, {"target.object": None, "target.node": None})}
        g2.parked_at = {200: 10.0}
        g2.last_pcm = {200: 10.0}
        g2.last_sound = {200: 0.0}
        items = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(99, 999, "Audio/Sink", "silence-gate-1"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA"),
            _link(20, 99),
        ]
        with patch.object(gate, "snapshot", return_value=items), \
             patch.object(gate.time, "monotonic", return_value=14.0), \
             patch.object(g2, "listen"), \
             patch.object(g2, "_destroy_null_sink"), \
             patch.object(gate, "set_metadata") as set_meta:
            g2.step()
        self.assertEqual(g2.parked, {})
        set_meta.assert_any_call(20, "target.object", None)

    def test_disconnect_keeps_a_route_the_user_chose_while_parked(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        g.owner = Mock()
        g.owner.poll.return_value = None
        g.null_node_id = 99
        g.null_serial = 999
        g.parked = {
            200: (20, {"target.object": None, "target.node": None}),
            201: (21, {"target.object": None, "target.node": None}),
        }
        items = [
            _node(20, 200, "Stream/Output/Audio", "UserMovedToSpeakers"),
            _node(21, 201, "Stream/Output/Audio", "StillParked"),
            _meta([
                {"subject": 20, "key": "target.object", "value": "101", "type": "Spa:Id"},
                {"subject": 21, "key": "target.object", "value": "999", "type": "Spa:Id"},
            ]),
        ]
        with patch.object(gate, "snapshot", return_value=items), \
             patch.object(g, "_terminate"), \
             patch.object(gate, "set_metadata") as set_meta:
            g.step()
        self.assertEqual({call.args[0] for call in set_meta.call_args_list}, {21})
        self.assertEqual(g.parked, {})

    def test_meter_that_exits_is_retried_after_a_delay(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        meter = Mock()
        meter.stdout.read1.return_value = b""
        g.recorders[200] = meter
        with patch.object(g.stop_event, "wait", return_value=False) as wait:
            g.measure(200, meter)
        wait.assert_called_once_with(gate.METER_RETRY)
        self.assertNotIn(200, g.recorders)
        self.assertTrue(g.wake.is_set())

    def test_graph_events_do_not_restart_an_exited_meter_early(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        meter = Mock()
        meter.poll.return_value = 1
        g.recorders[200] = meter
        with patch.object(gate.subprocess, "Popen") as popen:
            g.listen({200}, 10.0)
        popen.assert_not_called()

    def test_exited_meter_does_not_park_or_schedule_a_feeding_stream(self):
        items = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA"),
            _link(20, 10),
        ]
        for last_sound in (10.0, 12.0):
            with self.subTest(last_sound=last_sound):
                g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
                meter = Mock()
                meter.poll.return_value = 1
                g.recorders[200] = meter
                g.last_sound[200] = last_sound
                g.last_pcm[200] = 13.9
                with patch.object(gate, "snapshot", return_value=items), \
                     patch.object(gate.time, "monotonic", return_value=14.0), \
                     patch.object(gate.subprocess, "Popen") as popen, \
                     patch.object(g, "_create_null_sink") as create, \
                     patch.object(gate, "set_metadata") as set_meta:
                    g.step()
                self.assertEqual(g.parked, {})
                self.assertIsNone(g.next_deadline)
                self.assertIs(g.recorders[200], meter)
                create.assert_not_called()
                set_meta.assert_not_called()
                popen.assert_not_called()

    def test_exited_meter_unparks_its_stream_without_an_early_restart(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        g.owner = Mock()
        g.owner.poll.return_value = None
        g.null_node_id = 99
        g.null_serial = 999
        dead, live = Mock(), Mock()
        dead.poll.return_value = 1
        live.poll.return_value = None
        g.recorders = {200: dead, 201: live}
        no_routes = {"target.object": None, "target.node": None}
        g.parked = {200: (20, dict(no_routes)), 201: (21, dict(no_routes))}
        g.parked_at = {200: 13.0, 201: 13.0}
        g.last_pcm = {200: 13.9, 201: 13.9}
        g.last_sound = {200: 10.0, 201: 10.0}
        items = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(99, 999, "Audio/Sink", "silence-gate-1"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA"),
            _node(21, 201, "Stream/Output/Audio", "BrowserB"),
            _link(20, 99),
            _link(21, 99),
        ]
        with patch.object(gate, "snapshot", return_value=items), \
             patch.object(gate.time, "monotonic", return_value=14.0), \
             patch.object(gate.subprocess, "Popen") as popen, \
             patch.object(gate, "set_metadata") as set_meta:
            g.step()
        self.assertEqual(set(g.parked), {201})
        self.assertEqual({call.args[0] for call in set_meta.call_args_list}, {20})
        self.assertIs(g.recorders[200], dead)
        popen.assert_not_called()

    def test_meter_exit_wakes_gate_before_retry_delay_only_when_parked(self):
        for parked in (True, False):
            with self.subTest(parked=parked):
                g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
                meter = Mock()
                meter.stdout.read1.return_value = b""
                g.recorders[200] = meter
                if parked:
                    g.parked[200] = (20, {"target.object": None, "target.node": None})
                observed = []

                def fake_wait(delay):
                    observed.append((delay, g.wake.is_set(), g.recorders.get(200) is meter))
                    return False

                with patch.object(g.stop_event, "wait", side_effect=fake_wait):
                    g.measure(200, meter)
                self.assertEqual(observed, [(gate.METER_RETRY, parked, True)])
                self.assertNotIn(200, g.recorders)

    def test_dead_owner_restores_routes_still_pointing_at_null_sink(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        g.owner = Mock()
        g.owner.poll.return_value = 1
        g.null_node_id = 99
        g.null_serial = 999
        explicit_route = {"subject": 20, "key": "target.object", "value": "100", "type": "Spa:Id"}
        g.parked = {
            200: (20, {"target.object": explicit_route, "target.node": None}),
            201: (21, {"target.object": None, "target.node": None}),
            202: (22, {"target.object": None, "target.node": None}),
        }
        g.parked_at = {200: 10.0, 201: 10.0, 202: 10.0}
        g.app_routes = {"Browser": {"target.object": None, "target.node": None}}
        items = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(20, 200, "Stream/Output/Audio", "ParkedOnDeadNull"),
            _node(21, 201, "Stream/Output/Audio", "UserMovedToSpeakers"),
            _node(22, 302, "Stream/Output/Audio", "ReusedNodeId"),
            _link(20, 10),
            _meta([
                {"subject": 20, "key": "target.object", "value": 999, "type": "Spa:Id"},
                {"subject": 20, "key": "target.node", "value": 45, "type": "Spa:Id"},
                {"subject": 21, "key": "target.object", "value": "101", "type": "Spa:Id"},
                {"subject": 22, "key": "target.object", "value": "999", "type": "Spa:Id"},
            ]),
        ]
        with patch.object(gate, "snapshot", return_value=items), \
             patch.object(gate.time, "monotonic", return_value=14.0), \
             patch.object(g, "listen"), \
             patch.object(g, "_terminate"), \
             patch.object(gate, "set_metadata") as set_meta:
            g.step()
        self.assertEqual(sorted(call.args for call in set_meta.call_args_list), [
            (20, "target.object", explicit_route),
        ])
        self.assertEqual(g.parked, {})
        self.assertEqual(g.app_routes, {})
        self.assertIsNone(g.owner)
        self.assertIsNone(g.null_serial)

    def _simulated_gate(self, routes, created_serials):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        meter = Mock()
        meter.poll.return_value = None
        g.recorders[200] = meter
        world = Mock()
        world.routes = {(20, key): entry for key, entry in routes.items()}
        world.nodes = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(11, 101, "Audio/Sink", "alsa_output.speakers"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA", app="Browser"),
        ]
        world.links = {20: 10}
        world.writes = []
        world.during_creation = lambda: None
        world.defer_writes = False
        world.on_write = lambda: None
        world.on_snapshot = lambda: None
        world.clock = 0.0
        serials = iter(created_serials)

        def fake_snapshot():
            world.on_snapshot()
            entries = [
                {"subject": subject, "key": key, **entry}
                for (subject, key), entry in world.routes.items()
            ]
            return [*world.nodes, *(_link(*pair) for pair in world.links.items()), _meta(entries)]

        def fake_set(subject, key, entry):
            world.writes.append((subject, key, entry and str(entry["value"])))
            world.on_write()
            if world.defer_writes:
                return
            if entry is None:
                world.routes.pop((subject, key), None)
            else:
                world.routes[subject, key] = {"value": entry["value"], "type": entry["type"]}

        def fake_create():
            g.owner = Mock()
            g.owner.poll.return_value = None
            g.null_node_id = 99
            g.null_serial = next(serials)
            world.during_creation()

        def tick(now, sound=False):
            g.last_pcm[200] = now
            if sound:
                g.last_sound[200] = now
            world.clock = now
            with patch.object(gate.time, "monotonic", side_effect=lambda: world.clock):
                g.step()

        world.tick = tick
        for replacement in (
            patch.object(gate, "snapshot", side_effect=fake_snapshot),
            patch.object(gate, "set_metadata", side_effect=fake_set),
            patch.object(gate.subprocess, "Popen", side_effect=AssertionError("no live processes")),
            patch.object(g, "_create_null_sink", side_effect=fake_create),
            patch.object(g, "listen"),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        return g, world

    def test_manual_switch_during_sink_creation_is_never_overwritten(self):
        headphones = {"value": "100", "type": "Spa:Id"}
        speakers = {"value": "101", "type": "Spa:Id"}
        for relinked in (True, False):
            with self.subTest(relinked=relinked):
                g, world = self._simulated_gate({"target.object": headphones}, [999])
                g.last_sound[200] = 10.0

                def switch_to_speakers():
                    world.routes[20, "target.object"] = speakers
                    if relinked:
                        world.links[20] = 11

                world.during_creation = switch_to_speakers
                world.tick(14.0)
                self.assertEqual(g.parked, {})
                self.assertEqual(g.app_routes, {})
                self.assertIsNone(g.owner)
                self.assertEqual(g.last_sound[200], 14.0)
                world.links[20] = 11
                world.tick(14.1)
                world.tick(18.0, sound=True)
                self.assertEqual(world.writes, [])
                self.assertEqual(world.routes[20, "target.object"], speakers)

    def test_link_change_during_sink_creation_skips_the_stream(self):
        g, world = self._simulated_gate({}, [999])
        g.last_sound[200] = 10.0
        world.during_creation = lambda: world.links.update({20: 11})
        world.tick(14.0)
        self.assertEqual(world.writes, [])
        self.assertEqual(g.parked, {})

    def test_node_id_reused_during_sink_creation_is_never_redirected(self):
        g, world = self._simulated_gate({}, [999])
        g.last_sound[200] = 10.0

        def reuse_node_id():
            world.nodes[2] = _node(20, 300, "Stream/Output/Audio", "Other", app="Other")

        world.during_creation = reuse_node_id
        world.tick(14.0)
        world.tick(14.1, sound=True)
        self.assertEqual(world.writes, [])
        self.assertEqual(g.parked, {})
        self.assertIsNone(g.owner)

    def test_unchanged_stream_still_parks_when_a_sibling_changes_during_sink_creation(self):
        g, world = self._simulated_gate({}, [999])
        g.recorders[201] = g.recorders[200]
        world.nodes.append(_node(21, 201, "Stream/Output/Audio", "BrowserB", app="Browser"))
        world.links[21] = 10
        g.last_sound = {200: 10.0, 201: 10.0}
        g.last_pcm[201] = 14.0
        world.during_creation = lambda: world.links.update({20: 11})
        world.tick(14.0)
        self.assertEqual(world.writes, [(21, "target.object", "999")])
        self.assertEqual(set(g.parked), {201})
        self.assertTrue(g.closed)

    def test_manual_switch_while_parked_survives_resume(self):
        speakers = {"value": "101", "type": "Spa:Id"}
        g, world = self._simulated_gate({}, [999])
        g.last_sound[200] = 10.0
        world.tick(14.0)
        self.assertEqual(world.writes, [(20, "target.object", "999")])
        world.writes.clear()
        world.routes[20, "target.object"] = speakers
        world.tick(15.0, sound=True)
        self.assertEqual(world.writes, [])
        self.assertEqual(g.parked, {})

    def test_dead_owner_recovery_never_reparks_with_the_dead_sink_as_saved_route(self):
        headphones = {"value": "100", "type": "Spa:Id"}
        for metadata_lags in (False, True):
            with self.subTest(metadata_lags=metadata_lags):
                g, world = self._simulated_gate({"target.object": headphones}, [999, 1000])
                g.last_sound[200] = 10.0
                world.tick(14.0)
                self.assertEqual(world.writes, [(20, "target.object", "999")])

                world.writes.clear()
                g.owner.poll.return_value = 1
                world.defer_writes = metadata_lags
                world.tick(20.0)
                self.assertEqual(world.writes, [(20, "target.object", "100")])
                self.assertEqual(g.parked, {})
                self.assertIsNone(g.owner)

                world.defer_writes = False
                world.routes[20, "target.object"] = headphones
                world.tick(20.4)
                world.tick(23.5)
                self.assertIn(200, g.parked)
                world.tick(24.0, sound=True)
                self.assertEqual(world.writes, [
                    (20, "target.object", "100"),
                    (20, "target.object", "1000"),
                    (20, "target.object", "100"),
                    (20, "target.node", None),
                ])
                self.assertEqual(world.routes, {(20, "target.object"): headphones})
                self.assertEqual(g.parked, {})

    def test_dead_owner_recovery_continues_with_a_fresh_graph(self):
        g, world = self._simulated_gate({}, [999])
        g.last_sound[200] = 10.0
        world.tick(14.0)
        world.links[20] = 99
        world.nodes.append(_node(99, 999, "Audio/Sink", "dead-sink"))
        g.owner.poll.return_value = 1

        def relink():
            world.nodes.pop()
            world.links[20] = 10

        world.on_write = relink
        world.tick(20.0)
        self.assertEqual(g.listen.call_args.args[0], {200})

    def _park_then_fail_restore(self, created_serials):
        headphones = {"value": "100", "type": "Spa:Id"}
        g, world = self._simulated_gate({"target.object": headphones}, created_serials)
        g.last_sound[200] = 10.0
        world.tick(14.0)
        self.assertEqual(world.writes, [(20, "target.object", "999")])
        world.writes.clear()
        g.owner.poll.return_value = 1
        world.on_write = Mock(side_effect=RuntimeError("pw-metadata failed"))
        world.tick(20.0)
        self.assertEqual(world.writes, [(20, "target.object", "100")])
        self.assertEqual(world.routes[20, "target.object"]["value"], "999")
        return g, world

    def test_failed_dead_sink_restore_is_retried_and_never_saved_as_the_prior_route(self):
        g, world = self._park_then_fail_restore([999, 1000])
        self.assertLessEqual(g._wait_timeout(20.0), gate.RESTORE_RETRY)
        world.tick(23.5)
        self.assertEqual(world.writes, [(20, "target.object", "100")] * 2)
        self.assertEqual(g.parked, {})
        self.assertIsNone(g.owner)

        world.on_write = lambda: None
        world.tick(27.0)
        self.assertEqual(world.writes, [(20, "target.object", "100")] * 3)
        self.assertEqual(world.routes[20, "target.object"]["value"], "100")
        self.assertEqual(g.recovering, {})
        self.assertEqual(g.parked, {})

        world.tick(30.5)
        self.assertIn(200, g.parked)
        self.assertEqual(world.routes[20, "target.object"]["value"], "1000")
        world.tick(31.0, sound=True)
        self.assertEqual(g.parked, {})
        self.assertEqual(world.routes[20, "target.object"]["value"], "100")

    def test_pending_recovery_yields_to_a_manual_switch_or_a_reused_node_id(self):
        speakers = {"value": "101", "type": "Spa:Id"}

        def switch_to_speakers(world):
            world.routes[20, "target.object"] = speakers
            world.links[20] = 11

        def reuse_node_id(world):
            world.nodes[2] = _node(20, 300, "Stream/Output/Audio", "Other", app="Other")

        for change in (switch_to_speakers, reuse_node_id):
            with self.subTest(change=change.__name__):
                g, world = self._park_then_fail_restore([999, 1000])
                world.on_write = lambda: None
                world.writes.clear()
                change(world)
                expected = dict(world.routes)
                world.tick(21.0)
                self.assertEqual(g.recovering, {})
                world.tick(25.0)
                world.tick(26.0, sound=True)
                self.assertEqual(world.writes, [])
                self.assertEqual(world.routes, expected)

    def test_manual_switch_during_a_sibling_restore_is_never_overwritten(self):
        g, world = self._simulated_gate({}, [999])
        g.recorders[201] = g.recorders[200]
        world.nodes.append(_node(21, 201, "Stream/Output/Audio", "SiblingB"))
        world.links[21] = 10
        g.last_sound = {200: 10.0, 201: 10.0}
        g.last_pcm[201] = 14.0
        world.tick(14.0)
        self.assertEqual(set(g.parked), {200, 201})
        world.writes.clear()
        g.owner.poll.return_value = 1

        def switch_sibling():
            sibling = 21 if world.writes[-1][0] == 20 else 20
            world.routes[sibling, "target.object"] = {"value": "101", "type": "Spa:Id"}
            world.links[sibling] = 11

        world.on_write = switch_sibling
        world.tick(20.0)
        self.assertEqual(len(world.writes), 1)
        self.assertEqual([entry["value"] for entry in world.routes.values()], ["101"])
        self.assertEqual(g.recovering, {})

    def test_failed_live_sink_restore_keeps_the_original_route_while_a_sibling_is_parked(self):
        headphones = {"value": "100", "type": "Spa:Id"}
        g, world = self._simulated_gate({"target.object": headphones}, [999])
        g.recorders[201] = g.recorders[200]
        world.nodes.append(_node(99, 999, "Audio/Sink", "live-null-sink"))
        world.nodes.append(_node(21, 201, "Stream/Output/Audio", "SiblingB"))
        world.links[21] = 10
        g.last_sound = {200: 10.0, 201: 10.0}
        g.last_pcm[201] = 14.0
        world.tick(14.0)
        self.assertEqual(set(g.parked), {200, 201})
        world.links.update({20: 99, 21: 99})
        world.writes.clear()

        world.on_write = Mock(side_effect=RuntimeError("pw-metadata failed"))
        world.tick(15.0, sound=True)
        self.assertTrue(g.closed)
        self.assertEqual(set(g.parked), {201})
        g.last_pcm[201] = 15.5
        world.tick(15.5)
        self.assertEqual(set(g.parked), {201})

        world.on_write = lambda: world.links.update({20: 10})
        world.tick(16.0)
        self.assertEqual(world.routes[20, "target.object"]["value"], "100")
        self.assertEqual(g.recovering, {})
        self.assertEqual(set(g.parked), {201})

    def test_restored_default_route_stays_protected_until_the_stream_leaves_the_null_sink(self):
        headphones = {"value": "100", "type": "Spa:Id"}
        speakers = {"value": "101", "type": "Spa:Id"}
        for switched, state in ((False, "running"), (False, "idle"), (True, "running")):
            with self.subTest(switched=switched, state=state):
                g, world = self._simulated_gate({}, [999])
                g.recorders[201] = g.recorders[200]
                world.nodes.append(_node(99, 999, "Audio/Sink", "live-null-sink"))
                app = gate.props(world.nodes[2])["application.name"]
                world.nodes.append(_node(21, 201, "Stream/Output/Audio", "SiblingB", app=app))
                world.links[21] = 10
                world.routes[21, "target.object"] = headphones
                g.last_sound = {200: 10.0, 201: 10.0}
                g.last_pcm[201] = 14.0
                world.tick(14.0)
                self.assertEqual(set(g.parked), {200, 201})
                g.app_routes[app] = {"target.object": headphones, "target.node": None}
                world.links.update({20: 99, 21: 99})
                world.writes.clear()

                world.tick(15.0, sound=True)
                restores = [(20, "target.object", None), (20, "target.node", None)]
                self.assertEqual(world.writes, restores)
                self.assertNotIn((20, "target.object"), world.routes)

                if switched:
                    world.routes[20, "target.object"] = speakers
                expected = dict(world.routes)
                world.nodes[2]["info"]["state"] = state
                for now in (15.5, 16.0):
                    g.last_pcm[201] = now
                    world.tick(now, sound=True)
                    self.assertEqual(world.writes, restores)
                    self.assertIn(200, g.recovering)
                    self.assertEqual(set(g.parked), {201})
                self.assertLessEqual(g._wait_timeout(16.0), gate.RESTORE_RETRY)

                world.nodes[2]["info"]["state"] = "running"
                world.links[20] = 11 if switched else 10
                g.last_pcm[201] = 16.5
                world.tick(16.5, sound=True)
                self.assertEqual(g.recovering, {})
                self.assertEqual(set(g.parked), {201})
                self.assertEqual(world.writes, restores)
                self.assertEqual(world.routes, expected)

    def test_snapshot_failure_during_unpark_all_keeps_the_original_route(self):
        headphones = {"value": "100", "type": "Spa:Id"}
        g, world = self._simulated_gate({"target.object": headphones}, [999])
        g.last_sound[200] = 10.0
        world.tick(14.0)
        world.on_snapshot = Mock(side_effect=RuntimeError("pw-dump failed"))
        with self.assertRaises(RuntimeError):
            g.unpark_all()
        self.assertEqual(g.parked, {})
        self.assertIsNone(g.owner)

        world.on_snapshot = lambda: None
        world.tick(20.0)
        self.assertEqual(world.routes[20, "target.object"]["value"], "100")
        self.assertEqual(g.recovering, {})
        self.assertEqual(g.parked, {})

    def test_slow_recovery_does_not_consume_the_quiet_window(self):
        headphones = {"value": "100", "type": "Spa:Id"}
        for slow_stage in ("restore", "snapshot"):
            with self.subTest(slow_stage=slow_stage):
                g, world = self._simulated_gate({"target.object": headphones}, [999, 1000])
                g.last_sound[200] = 10.0
                world.tick(14.0)
                world.writes.clear()
                g.owner.poll.return_value = 1

                def stall():
                    world.clock += 3.1
                    g.last_pcm[200] = world.clock

                def stall_after_restore():
                    if world.writes:
                        stall()

                if slow_stage == "restore":
                    world.on_write = stall
                else:
                    world.on_snapshot = stall_after_restore
                world.tick(20.0)
                self.assertEqual(world.clock, 23.1)
                self.assertEqual(world.writes, [(20, "target.object", "100")])
                self.assertEqual(g.parked, {})
                self.assertEqual(g.recovering, {})
                self.assertIsNone(g.owner)

                world.on_write = world.on_snapshot = lambda: None
                world.tick(26.0)
                self.assertEqual(g.parked, {})
                world.tick(26.2)
                self.assertIn(200, g.parked)

    def test_idle_wait_timeout_is_event_driven_and_meter_sets_dont_fallback(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        mon = Mock()
        mon.poll.return_value = None
        g.monitor = mon
        g.active = False
        self.assertIsNone(g._wait_timeout())
        g.active = True
        g.next_deadline = None
        self.assertIsNone(g._wait_timeout())
        g.next_deadline = 25.0
        self.assertAlmostEqual(g._wait_timeout(now=23.5), 1.5, places=2)
        g.monitor = None
        g.active = False
        self.assertEqual(g._wait_timeout(), gate.IDLE_POLL)

        fake_proc = Mock()
        fake_proc.poll.return_value = None
        fake_proc.stdout.read1.return_value = b""
        with patch.object(gate.subprocess, "Popen", return_value=fake_proc) as popen, \
             patch.object(gate.threading, "Thread"):
            g.listen({200}, 10.0)
        cmd = popen.call_args.args[0]
        self.assertIn("node.dont-fallback = true", " ".join(cmd))

    def test_stalled_feeding_meter_does_not_spin_and_audible_first_pcm_wakes_gate(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        proc = Mock()
        proc.poll.return_value = None
        g.recorders[200] = proc
        g.last_sound[200] = 10.0
        g.last_pcm[200] = 10.0
        items = [
            _node(10, 100, "Audio/Sink", "bluez_output.AA:BB:CC:DD:EE:FF"),
            _node(20, 200, "Stream/Output/Audio", "BrowserA", app="Browser"),
            _link(20, 10),
        ]
        with patch.object(gate, "snapshot", return_value=items), \
             patch.object(gate.time, "monotonic", return_value=14.0), \
             patch.object(g, "listen"):
            g.step()
        self.assertIsNone(g.next_deadline)

        g2 = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        loud = array("h", [500, -500]).tobytes()
        meter = Mock()
        meter.stdout.read1.side_effect = [loud, b""]
        g2.recorders[200] = meter
        with patch.object(gate, "METER_RETRY", 0):
            g2.measure(200, meter)
        self.assertTrue(g2.wake.is_set())
        self.assertIn(200, g2.last_pcm)
        self.assertIn(200, g2.last_sound)
        meter.stdout.close.assert_called_once()

    def test_terminate_reaps_killed_process_and_stale_measure_is_ignored(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        stuck = Mock()
        stuck.wait.side_effect = [gate.subprocess.TimeoutExpired("pw-record", 3), 0]
        g._terminate(stuck)
        stuck.terminate.assert_called_once()
        stuck.kill.assert_called_once()
        self.assertEqual(stuck.wait.call_count, 2)

        stale = Mock()
        loud = array("h", [500, -500]).tobytes()
        stale.stdout.read1.side_effect = [loud, b""]
        g.measure(200, stale)
        self.assertNotIn(200, g.last_pcm)
        self.assertNotIn(200, g.last_sound)
        self.assertFalse(g.wake.is_set())
        stale.stdout.close.assert_called_once()

    def test_run_rearms_wake_after_pipewire_restart_error(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        mon = Mock()
        mon.poll.return_value = None
        g.monitor = mon
        g.active = True
        calls = 0

        def flaky_step():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("pw-dump failed during PipeWire restart")
            g.stopped = True

        with patch.object(g, "step", side_effect=flaky_step), \
             patch.object(g.stop_event, "wait", return_value=False):
            g.run()
        self.assertEqual(calls, 2)
        self.assertIsNone(g.next_deadline)

    def test_create_null_sink_cleans_up_when_pw_cli_exits_early(self):
        g = gate.SilenceGate("AA:BB:CC:DD:EE:FF")
        owner = Mock()
        owner.poll.return_value = 1
        with patch.object(gate.subprocess, "Popen", return_value=owner):
            with self.assertRaises(RuntimeError):
                g._create_null_sink()
        self.assertIsNone(g.owner)
        owner.stdin.close.assert_called_once()

    def test_monitor_filter_ignores_pw_dump_clients_and_meter_nodes(self):
        names = ("AA:BB:CC:DD:EE:FF", "AA_BB_CC_DD_EE_FF")
        filt = gate.MonitorFilter(names)

        def feed(text, active):
            return any(filt.feed_line(line, active) for line in text.splitlines(True))

        pw_dump_events = (
            "added:\n"
            "\tid: 77\n"
            "\tpermissions: rwxm-\n"
            "\ttype: PipeWire:Interface:Client (version 3)\n"
            " \tproperties:\n"
            ' \t\tapplication.name = "pw-dump"\n'
            "\n"
            "removed:\n"
            "\tid: 77\n"
            "\n"
        )
        self.assertFalse(feed(pw_dump_events, active=True))

        meter_events = (
            "added:\n"
            "\tid: 80\n"
            "\tpermissions: rwxm-\n"
            "\ttype: PipeWire:Interface:Node (version 3)\n"
            " \tproperties:\n"
            ' \t\tapplication.name = "Silence gate meter"\n'
            "\n"
            "added:\n"
            "\tid: 81\n"
            "\tpermissions: rwxm-\n"
            "\ttype: PipeWire:Interface:Link (version 3)\n"
            " \tproperties:\n"
            ' \t\tlink.output.node = "20"\n'
            ' \t\tlink.input.node = "80"\n'
            "\n"
            "changed:\n"
            "\tid: 80\n"
            "\n"
            "removed:\n"
            "\tid: 81\n"
            "\n"
            "removed:\n"
            "\tid: 80\n"
            "\n"
        )
        self.assertFalse(feed(meter_events, active=True))

        other_node = (
            "added:\n"
            "\tid: 11\n"
            "\ttype: PipeWire:Interface:Node (version 3)\n"
            ' \t\tnode.name = "alsa_output.analog-stereo"\n'
            "\n"
        )
        self.assertFalse(feed(other_node, active=False))
        headphone_node = (
            "added:\n"
            "\tid: 10\n"
            "\ttype: PipeWire:Interface:Node (version 3)\n"
            ' \t\tnode.name = "bluez_output.AA_BB_CC_DD_EE_FF.1"\n'
            "\n"
        )
        self.assertTrue(feed(headphone_node, active=False))
        self.assertTrue(feed("removed:\n\tid: 10\n\n", active=True))
        self.assertFalse(feed("removed:\n\tid: 10\n\n", active=True))

        real_link = (
            "added:\n"
            "\tid: 90\n"
            "\ttype: PipeWire:Interface:Link (version 3)\n"
            ' \t\tlink.output.node = "20"\n'
            ' \t\tlink.input.node = "10"\n'
            "\n"
        )
        self.assertTrue(feed(real_link, active=True))
        self.assertTrue(feed("removed:\n\tid: 90\n\n", active=True))


if __name__ == "__main__":
    unittest.main()
