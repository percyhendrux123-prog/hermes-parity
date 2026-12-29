"""Failure paths and guards. Every test works in temp dirs; none touches a real Hermes home."""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from hermes_parity import checkpoint, cli, differ, driver, harness  # noqa: E402
from test_parity import FAKE, FIX, load_module  # noqa: E402

SEEDED = FIX / "scenarios" / "seeded"


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hermes-parity-hard-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def tree(self, name: str, old: str, new: str) -> Path:
        """A copy of the fake tree with one line of run_agent.py changed."""
        dest = self.tmp / name
        shutil.copytree(FAKE, dest, ignore=shutil.ignore_patterns("__pycache__"))
        path = dest / "run_agent.py"
        text = path.read_text()
        self.assertEqual(text.count(old), 1, old)
        path.write_text(text.replace(old, new))
        return dest

    def cli_run(self, tree: Path, *extra: str, scenarios: Path = SEEDED) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["run", "--old", str(tree), "--new", str(tree), "--scenarios", str(scenarios),
                "--out", str(self.tmp / "run"), "--old-python", sys.executable, "--new-python", sys.executable]
        if "--scratch" not in extra:
            argv += ["--scratch", str(self.tmp / "homes")]
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv + list(extra))
        return rc, out.getvalue() + err.getvalue()


class ScratchTests(TmpCase):
    def test_an_existing_scratch_dir_keeps_its_files(self):
        scratch = self.tmp / "mine"
        (scratch / "venv").mkdir(parents=True)
        (scratch / "venv" / "keep.txt").write_text("keep")
        rc, _ = self.cli_run(FAKE, "--scratch", str(scratch))
        self.assertEqual(rc, 0)
        self.assertEqual((scratch / "venv" / "keep.txt").read_text(), "keep")
        self.assertEqual(sorted(p.name for p in scratch.iterdir()), ["venv"], "run homes must still be removed")

    def test_a_scenario_name_cannot_leave_the_scratch_dir(self):
        for bad in ("../victim", str(self.tmp / "victim"), "..", "", "a\\b", 7):
            scen = self.tmp / "scen"
            shutil.rmtree(scen, ignore_errors=True)
            shutil.copytree(SEEDED, scen)
            setup = next(scen.iterdir()) / "scenario.json"
            setup.write_text(json.dumps({**json.loads(setup.read_text()), "name": bad}))
            with self.assertRaises(ValueError, msg=repr(bad)):
                harness.load_scenarios(scen)

    def test_a_folder_that_was_there_before_the_run_is_never_deleted(self):
        scratch = self.tmp / "mine"
        kept = [scratch / f"s1_search_then_read.{mode}.{label}" for mode in "AB" for label in ("old", "new")]
        for folder in kept:
            folder.mkdir(parents=True)
            (folder / "keep.txt").write_text("keep")
        rc, out = self.cli_run(FAKE, "--scratch", str(scratch))
        self.assertEqual(rc, 0, out)
        self.assertEqual([(f / "keep.txt").read_text() for f in kept], ["keep"] * 4)
        self.assertEqual(sorted(scratch.iterdir()), sorted(kept))

    def test_two_runs_can_share_a_scratch_dir(self):
        sc = harness.load_scenarios(SEEDED)[0]
        seen = []
        real = harness._run_in
        with mock.patch.object(harness, "_run_in", side_effect=lambda base, *a: seen.append(base) or real(base, *a)):
            for _ in range(2):
                harness.run_one(FAKE, sys.executable, sc, "B", self.tmp / "homes", "old", keep_home=True)
        self.assertEqual(len(set(seen)), 2)
        self.assertTrue(all((b / "driver.jsonl").exists() for b in seen))

    def test_a_very_long_scenario_name_is_an_input_error(self):
        scen = self.tmp / "scen"
        shutil.copytree(SEEDED, scen)
        setup = next(scen.iterdir()) / "scenario.json"
        for name, code in (("x" * 30_000, 2), ("x" * 201, 2), ("é" * 100, 0)):
            setup.write_text(json.dumps({**json.loads(setup.read_text()), "name": name}))
            rc, out = self.cli_run(FAKE, scenarios=scen)
            self.assertEqual(rc, code, out[-300:])

    def test_a_timeout_is_a_failed_run_and_leaves_no_home(self):
        slow = self.tree("slow", "        api_calls = 0\n", "        api_calls = 0\n        __import__('time').sleep(60)\n")
        sc = harness.load_scenarios(SEEDED)[0]
        res = harness.run_one(slow, sys.executable, sc, "B", self.tmp / "homes", "old", timeout=3)
        self.assertEqual(res.status, "timeout")
        self.assertEqual(list((self.tmp / "homes").iterdir()), [])

    def test_an_interrupted_run_leaves_no_home(self):
        sc = harness.load_scenarios(SEEDED)[0]
        with mock.patch.object(harness.subprocess, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                harness.run_one(FAKE, sys.executable, sc, "B", self.tmp / "homes", "old")
        self.assertEqual(list((self.tmp / "homes").iterdir()), [])

    def test_disk_full_leaves_no_report_from_an_earlier_run(self):
        self.assertEqual(self.cli_run(FAKE)[0], 0)
        self.assertTrue((self.tmp / "run" / "run.json").exists())
        with mock.patch.object(checkpoint, "write", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.cli_run(FAKE)
        self.assertFalse((self.tmp / "run" / "run.json").exists())


class NeverAFalsePassTests(TmpCase):
    def test_a_replay_with_too_few_replies_is_not_a_clean_comparison(self):
        scen = self.tmp / "scen"
        shutil.copytree(SEEDED, scen)
        replay = next(scen.iterdir()) / "replay.jsonl"
        lines = replay.read_text().splitlines(keepends=True)
        for kept, code in ((lines, 0), (lines[:-1], 1), (lines[:1], 1)):
            replay.write_text("".join(kept))
            rc, out = self.cli_run(FAKE, scenarios=scen)
            self.assertEqual(rc, code, out)
            self.assertEqual("Not a clean comparison" in out, bool(code), out)
            self.assertEqual("replies-exhausted" in out, bool(code), out)

    def test_no_scenarios_is_an_error(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        rc, text = self.cli_run(FAKE, scenarios=empty)
        self.assertEqual(rc, 2, text)
        self.assertNotIn("No differences", text)

    def test_unknown_or_empty_modes_are_an_error(self):
        for modes in ("", "C", "A,C"):
            rc, text = self.cli_run(FAKE, "--modes", modes)
            self.assertEqual(rc, 2, f"{modes!r}: {text}")

    def assert_failed_run(self, tree: Path, status: str):
        rc, text = self.cli_run(tree)
        self.assertEqual(rc, 1, text)
        self.assertIn(status, text)
        self.assertIn("Not a clean comparison", text)
        self.assertNotIn("\nNo differences.\n", text)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["report", str(self.tmp / "run")]), 1)

    def test_a_tree_that_sends_no_request_fails(self):
        self.assert_failed_run(self.tree("mute", "while api_calls < self.max_iterations:", "while False:"),
                               "no-request")

    def test_a_tree_where_the_recorder_never_loads_fails(self):
        self.assert_failed_run(self.tree("deaf", "for name in _enabled_plugins(home):", "for name in []:"),
                               "recorder-silent")

    def test_a_crashing_tree_fails(self):
        self.assert_failed_run(self.tree("boom", "        api_calls = 0\n",
                                         "        api_calls = 0\n        raise RuntimeError('x')\n"),
                               "driver-exit-3")


class IsolationTests(TmpCase):
    def test_each_run_gets_a_fresh_home_and_a_minimal_environment(self):
        seen = self.tmp / "env.jsonl"
        spy = self.tree("spy", "        api_calls = 0\n",
                        "        api_calls = 0\n        with open(" + repr(str(seen)) + ", 'a') as fh:\n"
                        "            fh.write(json.dumps(dict(os.environ)) + '\\n')\n")
        with mock.patch.dict(os.environ, {"PARITY_TEST_SECRET": "made-up"}):
            self.assertEqual(self.cli_run(spy)[0], 0)
        envs = [json.loads(line) for line in seen.read_text().splitlines()]
        self.assertEqual(len(envs), 4)
        self.assertEqual(len({e["HOME"] for e in envs}), 4)
        for env in envs:
            self.assertTrue(env["HOME"].startswith(str(self.tmp / "homes")), env["HOME"])
            self.assertEqual(env["HERMES_HOME"], os.path.join(env["HOME"], ".hermes"))
            self.assertNotIn("PARITY_TEST_SECRET", env)


class RecorderFailureTests(TmpCase):
    def test_a_failed_write_never_reaches_the_agent(self):
        plugin = load_module(harness.PLUGIN_DIR / "__init__.py", "parity_recorder_full_disk")
        env = {"PARITY_RECORDER_OUT": str(self.tmp / "c.jsonl"), "PARITY_REPLAY_OUT": str(self.tmp / "r.jsonl")}
        full = OSError(errno.ENOSPC, "full")
        with mock.patch.dict(os.environ, env), mock.patch.object(plugin, "_write", side_effect=full):
            for hook in (plugin.on_pre_api_request, plugin.on_post_api_request, plugin.on_pre_tool_call,
                         plugin.on_post_tool_call, plugin.on_pre_llm_call):
                self.assertIsNone(hook(tool_name="t", args={}, result="{}", user_message="hi", turn_id="t1"))


class StubGuardTests(unittest.TestCase):
    """If a real handler cannot be swapped out, the run must stop instead of running it."""

    def stub(self, registry):
        mod = types.ModuleType("tools.registry")
        mod.registry = registry
        with mock.patch.dict(sys.modules, {"tools": types.ModuleType("tools"), "tools.registry": mod}):
            driver._stub_tools([], [])

    def test_unknown_registry_shape_stops(self):
        with self.assertRaises(RuntimeError):
            self.stub(types.SimpleNamespace())

    def test_an_entry_that_cannot_be_stubbed_stops(self):
        with self.assertRaises(RuntimeError):
            self.stub(types.SimpleNamespace(_tools={"t": ("frozen", "tuple")}))


_NET_PROBE = """
import json, socket, sys
sys.path.insert(0, sys.argv[1])
from hermes_parity import driver
driver._pin_environment([])
def tcp():
    s = socket.socket(); s.settimeout(0.2); s.connect(("192.0.2.1", 9))
def tcp_ex():
    s = socket.socket(); s.settimeout(0.2); s.connect_ex(("192.0.2.1", 9))
def udp():
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("192.0.2.1", 9))
def helper():
    socket.create_connection(("192.0.2.1", 9), timeout=0.2)
def by_label():
    socket.socket().connect(("localhost", 9))
def unix():
    socket.socket(socket.AF_UNIX).connect("/nonexistent.sock")
def name():
    socket.getaddrinfo("example.invalid", 80)
def nameinfo():
    socket.getnameinfo(("192.0.2.1", 80), socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)
def byname():
    socket.gethostbyname("example.invalid")
def aio():
    import asyncio
    async def go():
        await asyncio.wait_for(asyncio.open_connection("192.0.2.1", 9), 0.2)
    asyncio.run(go())
out = {}
for fn in (tcp, tcp_ex, udp, helper, by_label, unix, name, nameinfo, byname, aio):
    try:
        fn(); out[fn.__name__] = "allowed"
    except BaseException as exc:
        out[fn.__name__] = "refused" if "network disabled" in str(exc) else type(exc).__name__
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen()
socket.create_connection(srv.getsockname(), timeout=2).close()
socket.create_connection(("localhost", srv.getsockname()[1]), timeout=2).close()
socket.getnameinfo(("127.0.0.1", 80), socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)
a, b = socket.socketpair(); a.sendall(b"x"); a.sendmsg([b"x"])
out["loopback"] = "ok"
print(json.dumps(out))
"""


class NetworkGuardTests(unittest.TestCase):
    def test_only_loopback_leaves_the_driver(self):
        proc = subprocess.run([sys.executable, "-c", _NET_PROBE, str(REPO)], capture_output=True, text=True, timeout=60)
        got = json.loads(proc.stdout)
        self.assertEqual(got.pop("loopback"), "ok")
        self.assertEqual(got, dict.fromkeys(got, "refused"))


class SinkTests(TmpCase):
    def test_raw_text_does_not_go_through_a_proxy(self):
        seen: dict[str, list] = {"sink": [], "proxy": []}

        def server(label):
            class H(BaseHTTPRequestHandler):
                def log_message(self, *_a):
                    pass

                def do_POST(self):  # noqa: N802
                    seen[label].append(self.rfile.read(int(self.headers["Content-Length"])))
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return f"http://127.0.0.1:{srv.server_address[1]}"

        env = {"PARITY_SINK": server("sink") + "/parity/sink", "http_proxy": server("proxy"),
               "PARITY_RECORDER_OUT": str(self.tmp / "c.jsonl")}
        plugin = load_module(harness.PLUGIN_DIR / "__init__.py", "parity_recorder_proxy")
        with mock.patch.dict(os.environ, env):
            for name in ("no_proxy", "NO_PROXY", "REQUEST_METHOD"):
                os.environ.pop(name, None)
            plugin.on_pre_tool_call(tool_name="t", args={"x": "raw"}, turn_id="t1")
        self.assertEqual((len(seen["sink"]), len(seen["proxy"])), (1, 0))

    def test_a_remote_sink_is_refused(self):
        plugin = load_module(harness.PLUGIN_DIR / "__init__.py", "parity_recorder_remote")
        for url in ("http://192.0.2.1/x", "http://127.0.0.1.example.invalid/x", "http://127.0.0.1@192.0.2.1/x"):
            with mock.patch.dict(os.environ, {"PARITY_SINK": url}):
                self.assertIsNone(plugin._sink_url(), url)


class RecordInstallTests(TmpCase):
    def install(self, home: Path, *extra: str, hermes_home: Path | None = None) -> int:
        fake_user = self.tmp / "user"
        (fake_user / ".hermes" / "profiles" / "p1").mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"HOME": str(fake_user)}):
            os.environ.pop("HERMES_HOME", None)
            if hermes_home:
                os.environ["HERMES_HOME"] = str(hermes_home)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return cli.main(["record", "install", "--home", str(home), *extra])

    def test_every_live_home_is_refused(self):
        live = self.tmp / "user" / ".hermes"
        custom = self.tmp / "custom-home"
        custom.mkdir()
        self.assertEqual(self.install(live), 2)
        link = self.tmp / "link"
        link.symlink_to(live)
        self.assertEqual(self.install(link), 2)
        self.assertEqual(self.install(live / "profiles" / "p1"), 2)
        self.assertEqual(self.install(live / "profiles" / "new"), 2)
        self.assertEqual(self.install(custom, hermes_home=custom), 2)
        other_case = self.tmp / "user" / ".HERMES"
        if other_case.exists():  # case-insensitive disk
            self.assertEqual(self.install(other_case), 2)
        self.assertFalse((live / "plugins").exists())
        self.assertFalse((custom / "plugins").exists())

    def test_installing_again_deletes_nothing(self):
        dest = self.tmp / "scratch-home" / "plugins" / harness.PLUGIN_DIR.name
        self.assertEqual(self.install(self.tmp / "scratch-home"), 0)
        (dest / "mine.txt").write_text("keep")
        (dest / "plugin.yaml").write_text("old")
        self.assertEqual(self.install(self.tmp / "scratch-home"), 0)
        self.assertEqual((dest / "mine.txt").read_text(), "keep")
        self.assertEqual((dest / "plugin.yaml").read_text(), (harness.PLUGIN_DIR / "plugin.yaml").read_text())
        outside = self.tmp / "outside.txt"
        outside.write_text("keep")
        (dest / "plugin.yaml").unlink()
        (dest / "plugin.yaml").symlink_to(outside)
        self.assertEqual(self.install(self.tmp / "scratch-home"), 0)
        self.assertEqual(outside.read_text(), "keep")
        self.assertFalse((dest / "plugin.yaml").is_symlink())
        self.assertEqual(sorted(p.name for p in dest.iterdir()), sorted(["mine.txt", *(p.name for p in harness.PLUGIN_DIR.iterdir() if p.is_file())]))
        shutil.move(dest, self.tmp / "elsewhere")
        dest.symlink_to(self.tmp / "elsewhere")
        self.assertEqual(self.install(self.tmp / "scratch-home"), 2)

    def test_another_home_and_the_override_still_work(self):
        self.assertEqual(self.install(self.tmp / "scratch-home"), 0)
        self.assertEqual(self.install(self.tmp / "user" / ".hermes", "--i-mean-it"), 0)


class PieceTests(unittest.TestCase):
    def rec(self, *names):
        return {"turn": 0, "step": 0, "kind": "api_request",
                "pieces": [{"piece": n, "hash": "sha256:1", "len": 1} for n in names]}

    def test_missing_and_extra_pieces_count(self):
        got = differ.diff([self.rec("a", "b")], [self.rec("a", "c")])
        self.assertEqual({(d["piece"], d["change"]) for d in got}, {("b", "missing_piece"), ("c", "extra_piece")})


class BaselineTests(TmpCase):
    def test_write_baseline_then_nothing_is_new(self):
        changed = self.tree("changed", 'if name not in self.enabled:', 'if name not in self.enabled or name == "read_file":')
        run_dir, base = self.tmp / "run", self.tmp / "base.json"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(["run", "--old", str(FAKE), "--new", str(changed), "--scenarios", str(SEEDED),
                      "--out", str(run_dir), "--old-python", sys.executable, "--new-python", sys.executable])
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            cli.main(["report", str(run_dir), "--write-baseline", str(base), "--baseline", str(base)])
        self.assertIn("| seen |", out.getvalue())
        self.assertNotIn("| NEW |", out.getvalue())
        base.write_text(json.dumps(json.loads(base.read_text())["fingerprints"]))  # plain list form
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["report", str(run_dir), "--baseline", str(base)]), 0)


class VersionTests(unittest.TestCase):
    def test_version_strings_agree(self):
        import hermes_parity
        v = hermes_parity.__version__
        self.assertIn(f"version: {v}\n", (harness.PLUGIN_DIR / "plugin.yaml").read_text())
        self.assertIn(f"## {v}", (REPO / "CHANGELOG.md").read_text())


if __name__ == "__main__":
    unittest.main()
