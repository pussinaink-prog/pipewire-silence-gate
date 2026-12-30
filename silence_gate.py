#!/usr/bin/env python3
"""Release Bluetooth headphones while this computer only plays silence.

Browsers can hold an audio stream open that carries only silence or low-level
dither. That keeps the A2DP link active, and multipoint headphones then treat
this computer as playing and ignore the phone. Once a running stream feeding
the headphones has been quiet for QUIET seconds, that stream moves to a
temporary null sink so the Bluetooth sink can suspend. The first audible sample
moves that stream back. Bluetooth connections never change.
"""

import argparse
from array import array
import ctypes
import json
import re
import signal
import subprocess
import sys
import threading
import time
from typing import NamedTuple

ADDRESS = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")
QUIET = 3.0
NOISE_FLOOR = 8       # 16-bit signed PCM amplitude (~ -72 dBFS); ignores dither
IDLE_POLL = 15.0
METER_RETRY = 3.0
RESTORE_RETRY = 1.0
PR_SET_PDEATHSIG = 1
ROUTES = ("target.object", "target.node")
EVENT_PREFIXES = ("added:", "removed:", "changed:")
METER_APP_NAME = "Silence gate meter"


class MonitorFilter:
    """Filter `pw-mon -N -a -p` blocks to graph changes that can affect audio routing.

    Ignores transient PipeWire clients (including our own `pw-dump` and `pw-metadata`
    calls, which would otherwise trigger an infinite wake loop while active),
    non-graph objects, and our own silence-meter nodes and links.
    """

    def __init__(self, names):
        self.names = names
        self.tracked_ids = set()
        self.meter_node_ids = set()
        self.meter_link_ids = set()
        self._block = []

    def feed_line(self, line, active):
        stripped = line.strip()
        if not stripped:
            return self._flush(active)
        if stripped in EVENT_PREFIXES and self._block:
            wake = self._flush(active)
            self._block.append(stripped)
            return wake
        if self._block or stripped in EVENT_PREFIXES:
            self._block.append(stripped)
        return False

    def _flush(self, active):
        if not self._block:
            return False
        block = self._block
        self._block = []

        kind = block[0]
        obj_id = None
        obj_type = None
        is_meter_node = False
        has_headphone_name = False
        link_endpoints = []

        for entry in block[1:]:
            if obj_id is None and entry.startswith("id:"):
                try:
                    obj_id = int(entry.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif obj_type is None and entry.startswith("type:"):
                obj_type = entry.split(":", 1)[1].strip().split()[0]
            elif entry.startswith("application.name =") and f'"{METER_APP_NAME}"' in entry:
                is_meter_node = True
            elif entry.startswith(("link.input.node =", "link.output.node =")):
                raw = entry.split("=", 1)[1].strip().strip('"')
                if raw.isdigit():
                    link_endpoints.append(int(raw))
            if not has_headphone_name and any(name in entry for name in self.names):
                has_headphone_name = True

        if kind == "removed:":
            if obj_id is None:
                return False
            if obj_id in self.meter_node_ids or obj_id in self.meter_link_ids:
                self.meter_node_ids.discard(obj_id)
                self.meter_link_ids.discard(obj_id)
                self.tracked_ids.discard(obj_id)
                return False
            if obj_id in self.tracked_ids:
                self.tracked_ids.discard(obj_id)
                return active
            return False

        if obj_id is None:
            return False

        if obj_type == "PipeWire:Interface:Node":
            if is_meter_node or obj_id in self.meter_node_ids:
                self.meter_node_ids.add(obj_id)
                self.tracked_ids.discard(obj_id)
                return False
            self.tracked_ids.add(obj_id)
            return active or has_headphone_name

        if obj_type == "PipeWire:Interface:Link":
            if obj_id in self.meter_link_ids or any(node_id in self.meter_node_ids for node_id in link_endpoints):
                self.meter_link_ids.add(obj_id)
                self.tracked_ids.discard(obj_id)
                return False
            self.tracked_ids.add(obj_id)
            return active

        if obj_type is None and kind == "changed:":
            if obj_id in self.meter_node_ids or obj_id in self.meter_link_ids:
                return False
            if obj_id in self.tracked_ids:
                return active or has_headphone_name

        return False


def die_with_parent():
    # pw-cli and pw-record can outlive their parent otherwise, which would leave
    # audio stuck on a null sink.
    ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGTERM)


def snapshot():
    return json.loads(subprocess.check_output(["pw-dump"], text=True, timeout=5))


def props(item):
    return item.get("info", {}).get("props", {})


def has_sound(chunk, threshold=NOISE_FLOOR):
    """Return True if any 16-bit little-endian signed sample exceeds threshold."""
    even = len(chunk) & ~1
    if not even:
        return False
    samples = array("h")
    samples.frombytes(chunk[:even])
    if sys.byteorder != "little":
        samples.byteswap()
    return max(samples) > threshold or min(samples) < -threshold


def set_metadata(subject, key, entry):
    """Write a saved metadata entry back, or delete the key when there was none."""
    command = ["pw-metadata", "-n", "default"]
    if entry is None:
        command += ["-d", "--", str(subject), key]
    else:
        value = entry["value"]
        if not isinstance(value, str):
            value = json.dumps(value)
        command += ["--", str(subject), key, value, entry["type"]]
    subprocess.run(command, check=True, capture_output=True, timeout=5)


def default_routes(items):
    return {
        (entry["subject"], entry["key"]): entry
        for item in items
        if (item.get("props") or props(item)).get("metadata.name") == "default"
        for entry in item.get("metadata", [])
    }


def analyze_graph(items, names, parked_serials=(), null_node_id=None):
    """Classify PipeWire nodes and running audio streams relative to the headphones."""
    nodes = {
        item["id"]: item
        for item in items
        if item.get("type") == "PipeWire:Interface:Node"
    }
    sinks = {
        node_id
        for node_id, node in nodes.items()
        if props(node).get("media.class") in ("Audio/Sink", "Audio/Sink/Internal")
    }
    headphone_ids = {
        node_id
        for node_id in sinks
        if any(name in props(nodes[node_id]).get("node.name", "") for name in names)
    }
    streams = {}
    for node in nodes.values():
        node_props = props(node)
        serial = node_props.get("object.serial")
        if node_props.get("media.class") == "Stream/Output/Audio" and serial is not None:
            streams[serial] = node

    links = {}
    for item in items:
        if item.get("type") != "PipeWire:Interface:Link":
            continue
        info = item.get("info", {})
        if info.get("state") == "error":
            continue
        out_id = info.get("output-node-id")
        in_id = info.get("input-node-id")
        if out_id is not None and in_id is not None:
            links.setdefault(out_id, set()).add(in_id)

    def reached_sinks(start_id):
        found = set()
        pending = [start_id]
        seen = set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if current in sinks:
                found.add(current)
                continue
            pending.extend(links.get(current, ()))
        return found

    parked_set = set(parked_serials)
    feeding = set()
    parked_running = set()
    stray_on_null = set()
    reclaimed = set()
    reached = {serial: reached_sinks(node["id"]) for serial, node in streams.items()}

    for serial, node in streams.items():
        targets = reached[serial]
        running = node.get("info", {}).get("state") == "running"
        if serial in parked_set:
            other_real_sinks = targets - headphone_ids - ({null_node_id} if null_node_id is not None else set())
            if other_real_sinks:
                reclaimed.add(serial)
                continue
            if running:
                parked_running.add(serial)
        elif running and null_node_id is not None and null_node_id in targets:
            # A new stream from an app whose earlier stream was parked can inherit
            # the temporary null sink via WirePlumber's saved target. Adopt it so
            # silent streams stay parked and audible streams unpark immediately.
            stray_on_null.add(serial)
        elif running and (targets & headphone_ids):
            feeding.add(serial)

    return {
        "nodes": nodes,
        "streams": streams,
        "reached": reached,
        "headphone_ids": headphone_ids,
        "feeding": feeding,
        "parked_running": parked_running,
        "stray_on_null": stray_on_null,
        "reclaimed": reclaimed,
    }


class NullSink(NamedTuple):
    node_id: int
    serial: int
    name: str

    def is_target(self, routes, node_id):
        current = routes.get((node_id, "target.object"))
        return current is not None and str(current["value"]) in (str(self.serial), self.name)

    def is_reached(self, graph, stream_serial):
        node = graph["nodes"].get(self.node_id, {})
        return (
            props(node).get("object.serial") == self.serial
            and self.node_id in graph["reached"].get(stream_serial, ())
        )


class Recovery(NamedTuple):
    node_id: int
    saved_routes: dict
    sink: NullSink


class SilenceGate:
    def __init__(self, address):
        self.names = (address, address.replace(":", "_"))
        self.recorders = {}
        self.last_sound = {}
        self.last_pcm = {}
        self.parked = {}
        self.parked_at = {}
        self.recovering = {}
        self.app_routes = {}
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.stopped = False
        self.active = False
        self.next_deadline = None
        self.owner = None
        self.null_node_id = None
        self.null_serial = None
        self.null_name = None
        self.monitor = None

    @property
    def closed(self):
        owner = self.owner
        return owner is not None and owner.poll() is None

    def _monitor_alive(self):
        monitor = self.monitor
        return monitor is not None and monitor.poll() is None

    def _meter_alive(self, serial):
        recorder = self.recorders.get(serial)
        return recorder is not None and recorder.poll() is None

    def _wait_timeout(self, now=None):
        timeout = self._idle_timeout(now)
        if not self.recovering:
            return timeout
        return RESTORE_RETRY if timeout is None else min(timeout, RESTORE_RETRY)

    def _idle_timeout(self, now):
        if not self.active:
            return None if self._monitor_alive() else IDLE_POLL
        if self.next_deadline is not None:
            current = time.monotonic() if now is None else now
            return max(0.05, self.next_deadline - current)
        return None if self._monitor_alive() else 1.0

    def start(self):
        threading.Thread(target=self.watch_pipewire, daemon=True).start()
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        with self.lock:
            self.stopped = True
            if self.monitor is not None:
                self._terminate(self.monitor)
                self.monitor = None
            try:
                self.unpark_all()
            finally:
                self._stop_all_recorders()

    def _terminate(self, process):
        try:
            process.terminate()
            process.wait(timeout=3)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=2)
            except Exception:
                pass

    def _stop_all_recorders(self):
        for process in list(self.recorders.values()):
            self._terminate(process)
        self.recorders.clear()
        self.last_sound.clear()
        self.last_pcm.clear()

    def watch_pipewire(self):
        """Wake the gate on PipeWire graph events instead of polling on a timer."""
        while not self.stopped:
            try:
                process = subprocess.Popen(
                    ["stdbuf", "-oL", "pw-mon", "-N", "-a", "-p"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    preexec_fn=die_with_parent,
                )
            except OSError:
                self.stop_event.wait(IDLE_POLL)
                continue
            with self.lock:
                if self.stopped:
                    self._terminate(process)
                    return
                self.monitor = process
            self.wake.set()
            monitor_filter = MonitorFilter(self.names)
            try:
                for line in process.stdout:
                    if self.stopped:
                        break
                    if monitor_filter.feed_line(line, self.active):
                        self.wake.set()
            except OSError:
                pass
            finally:
                if process.poll() is None:
                    self._terminate(process)
                else:
                    try:
                        process.wait(timeout=2)
                    except Exception:
                        pass
                try:
                    if process.stdout is not None:
                        process.stdout.close()
                except OSError:
                    pass
                with self.lock:
                    if self.monitor is process:
                        self.monitor = None
                self.wake.set()
            if not self.stopped:
                self.stop_event.wait(2.0)

    def run(self):
        self.wake.set()
        while True:
            with self.lock:
                if self.stopped:
                    return
                timeout = self._wait_timeout()
            self.wake.wait(timeout)
            self.wake.clear()
            errored = False
            with self.lock:
                if self.stopped:
                    return
                try:
                    self.step()
                except Exception as error:
                    errored = True
                    self.next_deadline = None
                    print("Silence gate:", error, flush=True)
                    try:
                        self.unpark_all()
                    except Exception as recovery:
                        print("Silence gate recovery:", recovery, flush=True)
            if errored and not self.stop_event.wait(3.0):
                self.wake.set()

    def step(self):
        items = snapshot()
        if self.owner is not None and self.owner.poll() is not None:
            self._release_null_sink()
        items = self._recover_streams(items)
        routes = default_routes(items)

        now = time.monotonic()
        graph = analyze_graph(items, self.names, self.parked.keys(), self.null_node_id)
        nodes = graph["nodes"]
        streams = graph["streams"]
        headphone_ids = graph["headphone_ids"]

        if not headphone_ids:
            self.active = False
            self.next_deadline = None
            self.unpark_all(items)
            self._stop_all_recorders()
            return

        self.active = True

        for serial in list(self.parked):
            if serial not in streams or serial in graph["reclaimed"]:
                self.parked.pop(serial, None)
                self.parked_at.pop(serial, None)

        for serial in graph["stray_on_null"] - self.recovering.keys():
            node = streams[serial]
            app = props(node).get("application.name")
            inherited = self.app_routes.get(app) if app else None
            saved = dict(inherited) if inherited is not None else {key: None for key in ROUTES}
            self.parked[serial] = (node["id"], saved)
            self.parked_at[serial] = now
            self.last_sound.setdefault(serial, 0.0)

        for serial in list(self.parked):
            heard_sound = now - self.last_sound.get(serial, 0.0) < QUIET
            last_seen = self.last_pcm.get(serial, self.parked_at.get(serial, 0.0))
            stalled = now - last_seen >= QUIET
            recorder = self.recorders.get(serial)
            meter_exited = recorder is not None and recorder.poll() is not None
            if heard_sound or stalled or meter_exited:
                self._unpark_stream(serial, nodes, routes)

        if not self.parked and self.closed:
            self._destroy_null_sink()
            self.app_routes.clear()

        monitored = graph["feeding"] | graph["parked_running"] | (graph["stray_on_null"] & self.parked.keys())
        self.listen(monitored, now)

        parkable = graph["feeding"] - self.recovering.keys()
        to_park = [
            (serial, streams[serial])
            for serial in parkable
            if self._meter_alive(serial)
            and serial in self.last_pcm
            and now - self.last_pcm[serial] < QUIET
            and now - self.last_sound.get(serial, now) >= QUIET
        ]
        if to_park:
            if not self.closed:
                self._create_null_sink()

            for serial, node in to_park:
                saved = {key: routes.get((node["id"], key)) for key in ROUTES}
                if not self._still_feeding(serial, node["id"], saved):
                    self._restart_quiet_window(serial)
                    continue
                self.parked[serial] = (node["id"], saved)
                self.parked_at[serial] = now
                app = props(node).get("application.name")
                if app:
                    self.app_routes[app] = dict(saved)
                set_metadata(node["id"], "target.object", {"value": str(self.null_serial), "type": "Spa:Id"})

            if not self.parked:
                self._destroy_null_sink()

        deadlines = []
        for serial in parkable:
            if (
                serial not in self.parked
                and self._meter_alive(serial)
                and serial in self.last_pcm
                and now - self.last_pcm[serial] < QUIET
            ):
                deadlines.append(self.last_sound.get(serial, now) + QUIET)
        for serial in self.parked:
            last_seen = self.last_pcm.get(serial, self.parked_at.get(serial, now))
            deadlines.append(last_seen + QUIET)
        self.next_deadline = min(deadlines) if deadlines else None

    def _release_null_sink(self):
        for serial, (node_id, saved_routes) in self.parked.items():
            self.recovering[serial] = Recovery(node_id, saved_routes, self._null_sink())
        self.parked.clear()
        self.parked_at.clear()
        self.app_routes.clear()
        self._destroy_null_sink()

    def _recover_streams(self, items):
        waiting = list(self.recovering)
        for serial in waiting:
            self._drop_settled_recoveries(items)
            recovery = self.recovering.get(serial)
            if recovery and recovery.sink.is_target(default_routes(items), recovery.node_id):
                self._restore_routes(serial, ("target.object",))
                items = snapshot()
        self._drop_settled_recoveries(items)
        for serial in waiting:
            self._restart_quiet_window(serial)
        return items

    def _drop_settled_recoveries(self, items):
        graph = analyze_graph(items, self.names)
        routes = default_routes(items)
        for serial, (node_id, _, sink) in list(self.recovering.items()):
            same_stream = props(graph["nodes"].get(node_id, {})).get("object.serial") == serial
            on_sink = sink.is_target(routes, node_id) or sink.is_reached(graph, serial)
            if not same_stream or not on_sink:
                del self.recovering[serial]

    def _restore_routes(self, serial, keys):
        node_id, saved_routes, _ = self.recovering[serial]
        for key in keys:
            try:
                set_metadata(node_id, key, saved_routes.get(key))
            except Exception as error:
                print(f"Silence gate restore {serial}/{key}:", error, flush=True)

    def _still_feeding(self, serial, node_id, saved_routes):
        items = snapshot()
        graph = analyze_graph(items, self.names, self.parked.keys(), self.null_node_id)
        if serial not in graph["feeding"] or graph["streams"][serial]["id"] != node_id:
            return False
        routes = default_routes(items)
        return all(routes.get((node_id, key)) == saved_routes[key] for key in ROUTES)

    def _restart_quiet_window(self, serial):
        if serial in self.recorders:
            self.last_sound[serial] = time.monotonic()

    def listen(self, monitored, now):
        for serial in list(self.recorders):
            process = self.recorders[serial]
            if serial not in monitored:
                self.recorders.pop(serial)
                self._terminate(process)
                if serial not in self.parked:
                    self.last_sound.pop(serial, None)
                    self.last_pcm.pop(serial, None)

        for serial in monitored - self.recorders.keys():
            # GNOME hides level meters with this id from its microphone indicator,
            # and node.dont-fallback prevents falling back to a microphone if the
            # target stream exits before linking.
            process = subprocess.Popen(
                [
                    "pw-record", "--raw", "--target", str(serial), "--format", "s16",
                    "--rate", "8000", "--channels", "2", "-P",
                    '{ application.id = org.gnome.VolumeControl application.name = "Silence gate meter" node.dont-fallback = true }',
                    "-",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                preexec_fn=die_with_parent,
            )
            self.recorders[serial] = process
            if serial not in self.parked:
                self.last_sound[serial] = now
            threading.Thread(target=self.measure, args=(serial, process), daemon=True).start()

    def measure(self, serial, process):
        carry = b""
        try:
            for chunk in iter(lambda: process.stdout.read1(800), b""):
                if self.stopped or self.recorders.get(serial) is not process:
                    break
                data = carry + chunk
                even = len(data) & ~1
                carry = data[even:]
                if not even:
                    continue
                now = time.monotonic()
                prev_pcm = self.last_pcm.get(serial)
                recovered_pcm = prev_pcm is None or (now - prev_pcm >= QUIET)
                self.last_pcm[serial] = now
                if has_sound(data[:even]):
                    self.last_sound[serial] = now
                    if serial in self.parked or recovered_pcm:
                        self.wake.set()
                elif recovered_pcm:
                    self.wake.set()
        except OSError:
            pass
        finally:
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except Exception:
                pass
        with self.lock:
            if self.recorders.get(serial) is process and serial in self.parked:
                self.wake.set()
        if self.recorders.get(serial) is process and not self.stop_event.wait(METER_RETRY):
            with self.lock:
                if self.recorders.get(serial) is process:
                    del self.recorders[serial]
            self.wake.set()

    def _create_null_sink(self):
        # Unique name per close cycle ensures a stream exiting while parked can never
        # match a future gate sink on relaunch; state.restore-props=false prevents
        # WirePlumber from saving sink volume entries to stream-properties.
        name = f"silence-gate-{time.monotonic_ns()}"
        self.owner = subprocess.Popen(
            ["pw-cli"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            preexec_fn=die_with_parent,
        )
        try:
            self.owner.stdin.write(
                "create-node adapter { factory.name=support.null-audio-sink "
                f'node.name={name} node.description="Headphones released (computer silent)" '
                "media.class=Audio/Sink node.virtual=true audio.position=[FL FR] "
                "priority.session=0 state.restore-props=false }\n"
            )
            self.owner.stdin.flush()
            deadline = time.monotonic() + 3
            while True:
                if self.owner.poll() is not None:
                    raise RuntimeError("pw-cli exited before creating the temporary silent output")
                sink = next((item for item in snapshot() if props(item).get("node.name") == name), None)
                if sink:
                    self.null_node_id = sink["id"]
                    self.null_serial = props(sink)["object.serial"]
                    self.null_name = name
                    return
                if time.monotonic() > deadline:
                    raise RuntimeError("Could not create the temporary silent output")
                time.sleep(0.05)
        except Exception:
            self._destroy_null_sink()
            raise

    def _destroy_null_sink(self):
        if self.owner is not None:
            try:
                if self.owner.stdin is not None:
                    self.owner.stdin.close()
            except OSError:
                pass
            self._terminate(self.owner)
            self.owner = None
        self.null_node_id = None
        self.null_serial = None
        self.null_name = None

    def _null_sink(self):
        return NullSink(self.null_node_id, self.null_serial, self.null_name)

    def _unpark_stream(self, serial, nodes, routes):
        entry = self.parked.pop(serial, None)
        self.parked_at.pop(serial, None)
        if entry is None:
            return
        node_id, saved_routes = entry
        sink = self._null_sink()
        if (node_id, "target.object") in routes and not sink.is_target(routes, node_id):
            return  # The user has since moved this stream to another output.
        if props(nodes.get(node_id, {})).get("object.serial") == serial:
            self.recovering[serial] = Recovery(node_id, saved_routes, sink)
            self._restore_routes(serial, ROUTES)

    def unpark_all(self, items=None):
        if not self.parked and not self.recovering and not self.closed:
            return
        try:
            if items is None and (self.parked or self.recovering):
                items = self._recover_streams(snapshot())
            if self.parked:
                nodes = {item["id"]: item for item in items if "id" in item}
                routes = default_routes(items)
                for serial in list(self.parked):
                    self._unpark_stream(serial, nodes, routes)
        finally:
            self._release_null_sink()


def bluetooth_address(text):
    address = text.upper()
    if not ADDRESS.fullmatch(address):
        raise argparse.ArgumentTypeError(f"not a Bluetooth address: {text}")
    return address


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("address", type=bluetooth_address, help="headphones' Bluetooth address, e.g. AA:BB:CC:DD:EE:FF")
    args = parser.parse_args()
    gate = SilenceGate(args.address)
    done = threading.Event()

    def handle_signal(signum, frame):
        done.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    gate.start()
    try:
        done.wait()
    finally:
        gate.stop()


if __name__ == "__main__":
    main()
