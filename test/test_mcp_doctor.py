#!/usr/bin/env python3
"""`oma-use mcp` (stdio protocol, tool surface, argument safety) and `oma-use doctor`."""
from __future__ import annotations

import isolate  # noqa: F401
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)

import oma_use_doctor as doctor  # noqa: E402
import oma_use_mcp as mcp  # noqa: E402

FAKE = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
mode = os.environ.get("FAKE_MODE", "")
if mode == "fail":
    sys.exit("no window matching")
if mode == "refused":
    print(json.dumps({"ok": False, "error": "no overlay"})); sys.exit(0)
if "shot" in sys.argv and mode == "png":
    out = sys.argv[sys.argv.index("--out") + 1]
    with open(out, "wb") as fh:
        fh.write(b"\\x89PNG\\r\\n\\x1a\\n\\0\\0\\0\\rIHDR" + (400).to_bytes(4, "big") + (300).to_bytes(4, "big"))
    print(json.dumps({"path": out, "bytes": 24})); sys.exit(0)
print("not json" if mode == "text" else json.dumps({"ok": True, "stdin": sys.stdin.read()}))
"""


def req(mid, method, **params):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.td = td.name
        self.log = os.path.join(self.td, "log")
        fake = os.path.join(self.td, "fake-oma-use")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(FAKE)
        os.chmod(fake, 0o755)
        env = mock.patch.dict(os.environ, {
            "OMA_USE_BIN": fake, "FAKE_LOG": self.log, "TMPDIR": self.td, "HOME": self.td, "XDG_RUNTIME_DIR": self.td,
            "XDG_CONFIG_HOME": os.path.join(self.td, "config"), "OMA_USE_CONFIG": os.path.join(self.td, "config.toml"),
            "OMA_USED_SOCKET": os.path.join(self.td, "none.sock"), "OMA_USE_LIVE_CDP_URL": "http://127.0.0.1:9",
        })
        env.start()
        self.addCleanup(env.stop)
        tmp = mock.patch.object(tempfile, "tempdir", self.td)
        tmp.start()
        self.addCleanup(tmp.stop)

    def calls(self) -> list[list[str]]:
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(ln) for ln in fh]

    def server(self, raw: bytes, argv=None) -> bytes:
        cp = subprocess.run(argv or [sys.executable, os.path.join(LIB, "oma_use_mcp.py")], input=raw, capture_output=True, timeout=30)
        self.assertEqual((cp.returncode, cp.stderr), (0, b""))
        return cp.stdout

    def talk(self, *msgs, argv=None) -> list:
        return [json.loads(ln) for ln in self.server(b"".join(json.dumps(m).encode() + b"\n" for m in msgs), argv).splitlines()]


class TestMcp(Case):
    def test_session_initialize_list_call(self) -> None:
        got = self.talk(
            req(1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t", "version": "0"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            req("p", "ping"), req(2, "tools/list"), req(3, "tools/call", name="oma_bg_status", arguments={}),
        )
        self.assertEqual([g["id"] for g in got], [1, "p", 2, 3])  # the notification gets no answer
        self.assertEqual((got[0]["result"]["protocolVersion"], got[0]["result"]["serverInfo"]["name"]), ("2025-06-18", "oma-use"))
        self.assertIn("tools", got[0]["result"]["capabilities"])
        self.assertEqual(got[1]["result"], {})
        res = got[3]["result"]
        self.assertFalse(res["isError"])
        # The tool must not eat the server's own stdin
        self.assertEqual((json.loads(res["content"][0]["text"]), res["structuredContent"]), ({"ok": True, "stdin": ""},) * 2)
        self.assertEqual(self.calls(), [["bg", "--session=default", "status", "--json"]])

    def test_tool_does_not_read_the_clients_messages(self) -> None:
        with subprocess.Popen([sys.executable, os.path.join(LIB, "oma_use_mcp.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
            stuck = threading.Timer(5, p.kill)  # a tool waiting on the shared stdin would never answer
            stuck.start()
            for m in (req(1, "tools/call", name="oma_bg_status"), req(2, "ping")):
                p.stdin.write(json.dumps(m).encode() + b"\n")
                p.stdin.flush()
                self.assertEqual(json.loads(p.stdout.readline() or b"{}").get("id"), m["id"])
            stuck.cancel()

    def test_installed_command_serves_the_same_tools(self) -> None:
        got = self.talk(req(1, "initialize", protocolVersion="1999-01-01"), req(2, "tools/list"), argv=[os.path.join(ROOT, "bin", "oma-use"), "mcp"])
        self.assertEqual(got[0]["result"]["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])
        self.assertRegex(got[0]["result"]["serverInfo"]["version"], r"^\d+\.\d+")
        self.assertEqual(got[1]["result"]["tools"], mcp.tool_list())

    def test_nothing_that_acts_or_approves_is_exposed(self) -> None:
        tools = mcp.tool_list()
        self.assertEqual([t["name"] for t in tools], ["oma_state", "oma_shot", "oma_ax_tree", "oma_annotate", "oma_bg_status", "oma_doctor"])
        for t in tools:
            words = t["name"] + " " + " ".join(t["inputSchema"]["properties"])
            self.assertIsNone(re.search(r"approve|deny|gate|mode|policy|allow|voice|click|type|key|scroll|drag|peek|out|run|launch", words), words)
            self.assertFalse(t["inputSchema"]["additionalProperties"])
        for name in ("oma_approve", "voice", "oma_voice_approve", "oma_click", "../oma-use", None, ["oma_state"]):
            self.assertEqual(mcp.handle(req(1, "tools/call", name=name))["error"]["code"], -32602, name)
        # Every command the server can build, from every accepted argument
        full = {"target": "live", "window": "a", "text": "voice approve", "id": "x", "session": "s", "limit": 5, "offline": True}
        for name, _, props, _, build in mcp.TOOLS:
            argv = build({k: v for k, v in full.items() if k in props})
            head = argv[2] if argv[0] == "bg" else argv[0]
            self.assertIn(head, ("state", "shot", "tree", "annotate", "status", "doctor"), name)
        self.assertEqual(self.calls(), [])

    def test_arguments_cannot_smuggle_options(self) -> None:
        bad = [
            ("oma_shot", {"window": "--peek"}), ("oma_shot", {"window": "-S"}), ("oma_shot", {"out": "/tmp/x"}), ("oma_shot", {"peek": True}),
            ("oma_shot", {"region": "1,2,3"}), ("oma_shot", {"region": "0,0,5,5\n"}), ("oma_shot", {"scale": True}), ("oma_shot", {"scale": 9e9}),
            ("oma_shot", {"target": "bg", "region": "0,0,5,5"}), ("oma_state", {"workspace": "1;id"}), ("oma_ax_tree", {"session": "../x"}),
            ("oma_ax_tree", {"window": ["a"]}), ("oma_annotate", {}), ("oma_annotate", {"text": "x", "ttl": float("nan")}),
            ("oma_annotate", {"text": "x", "ttl": 9999}), ("oma_annotate", {"text": "a\0b"}), ("oma_annotate", {"text": "x" * 201}),
            ("oma_doctor", {"offline": "yes"}), ("oma_doctor", "x"),
        ]
        for name, args in bad:
            self.assertTrue(mcp.handle(req(1, "tools/call", name=name, arguments=args))["result"]["isError"], (name, args))
        self.assertEqual(self.calls(), [])
        self.assertEqual([f for f in os.listdir(self.td) if f.endswith(".png")], [])

    def test_commands_built(self) -> None:
        for name, args, want in (
            ("oma_state", {}, ["state", "--workspace=visible", "--json"]),
            ("oma_state", {"target": "bg", "session": "qa"}, ["bg", "--session=qa", "windows", "--json"]),
            ("oma_ax_tree", {"window": "Files", "limit": 5}, ["bg", "--session=default", "tree", "--json", "--window", "Files", "--limit", "5"]),
            # Drawing on the person's own screen has to be asked for
            ("oma_annotate", {"text": "--clear"}, ["annotate", "--json", "--session=default", "--text=--clear"]),
            ("oma_annotate", {"target": "live", "clear": True}, ["annotate", "--json", "--live", "--clear"]),
            ("oma_doctor", {"offline": True}, ["doctor", "--json", "--offline"]),
        ):
            mcp.call_tool(name, args)
            self.assertEqual(self.calls()[-1], want)
        with mock.patch.dict(os.environ, {"FAKE_MODE": "png"}):
            shot = mcp.call_tool("oma_shot", {"target": "bg"})["structuredContent"]
        self.assertEqual((shot["width"], shot["height"], os.stat(shot["path"]).st_mode & 0o777), (400, 300, 0o600))
        os.unlink(shot["path"])
        with mock.patch.dict(os.environ, {"FAKE_MODE": "fail"}):
            mcp.call_tool("oma_shot", {"window": "Files"})
        argv = self.calls()[-1]
        self.assertEqual((argv[:4], argv[-1]), (["shot", "--window", "Files", "--out"], "--json"))
        self.assertTrue(argv[4].startswith(self.td))
        self.assertEqual([f for f in os.listdir(self.td) if f.endswith(".png")], [])  # an empty capture leaves no file

    def test_tool_failures_are_results(self) -> None:
        for mode, text in (("fail", "no window matching"), ("refused", "no overlay"), ("text", "no JSON")):
            with mock.patch.dict(os.environ, {"FAKE_MODE": mode}):
                res = mcp.call_tool("oma_bg_status", {})
            self.assertTrue(res["isError"])
            self.assertIn(text, res["content"][0]["text"])

    def test_malformed_input_and_framing(self) -> None:
        def body(m) -> bytes:
            return json.dumps(m).encode()
        raw = b"{oops\n\n[]\n5\n" + body(req(1, "nope")) + b"\n" + body({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": 3}) + b"\n" \
            + body({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "oma_state"}}) + b"\n" + body({"jsonrpc": "2.0", "id": 7, "result": {}}) + b"\n" \
            + body([req(3, "ping"), {"jsonrpc": "2.0", "method": "x"}]) + b"\n" + b"[" * 100_000 + b"\n" + body(req(4, "ping")) + b"\n"
        got = [json.loads(ln) for ln in self.server(raw).splitlines()]
        self.assertEqual([g[0]["id"] if isinstance(g, list) else g.get("error", {}).get("code", g["id"]) for g in got],
                         [-32700, -32600, -32600, -32601, -32602, 3, -32700, 4])
        self.assertEqual(self.calls(), [])  # a notification never runs a tool
        ping = body(req("é", "ping"))
        out = self.server(b"Content-Length: %d\r\nContent-Type: x\r\n\r\n%s" % (len(ping), ping))
        head, payload = out.split(b"\r\n\r\n", 1)
        self.assertEqual((head, json.loads(payload)["id"]), (b"Content-Length: %d" % len(payload), "é"))
        self.assertEqual(self.server(b"Content-Length: 999999999\r\n\r\n"), b"")

    def test_print_config(self) -> None:
        cmd = '/opt/my "odd" dir/oma-use'
        for host in mcp.HOSTS:
            _, text = mcp.host_config(host, cmd)
            conf = tomllib.loads(text) if host == "codex" else json.loads(text)
            entry = conf["mcp_servers" if host == "codex" else "mcp" if host == "opencode" else "mcpServers"]["oma-use"]
            argv = entry["command"] if host == "opencode" else [entry["command"], *entry["args"]]
            self.assertEqual(argv, [cmd, "mcp"], host)
        run = lambda host: subprocess.run([os.path.join(ROOT, "bin", "oma-use"), "mcp", "--print-config", "--host", host], capture_output=True, text=True, timeout=20)  # noqa: E731
        json.loads(run("claude").stdout)
        tomllib.loads(run("codex").stdout)
        both = run("all").stdout
        for word in ("claude", "codex", "cursor", "opencode", "antigravity", "agy"):
            self.assertIn(word, both)
        self.assertEqual(run("nope").returncode, 2)


class TestDoctor(Case):
    def test_offline_json_schema(self) -> None:
        with open(os.environ["OMA_USE_CONFIG"], "w", encoding="utf-8") as fh:
            fh.write('[vlm]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n')
        cp = subprocess.run([os.path.join(ROOT, "bin", "oma-use"), "doctor", "--json", "--offline"], capture_output=True, text=True, timeout=30)
        self.assertEqual((cp.returncode, cp.stderr), (0, ""))
        res = json.loads(cp.stdout)
        by = {c["name"]: c for c in res["checks"]}
        self.assertEqual(list(by), [n for n, _ in doctor.CHECKS])
        for c in res["checks"]:
            self.assertIn(c["status"], ("ok", "warn", "fail", "skip"))
            self.assertIs(c["ok"], {"ok": True, "skip": None}.get(c["status"], False))
            self.assertTrue(c["detail"])
            self.assertTrue(c["status"] in ("ok", "skip") or c.get("fix"), c)
        self.assertEqual({n for n, c in by.items() if c["status"] == "skip"}, {"vlm", "fast_vision", "asr"})
        self.assertEqual((by["daemon"]["status"], by["live_browser"]["status"], by["bar_plugin"]["status"]), ("warn",) * 3)
        self.assertEqual(sum(res["summary"].values()), len(by))
        self.assertLessEqual({"version", "hyprland", "hyprlandLua", "waylandDisplay", "tools", "ok", "offline"}, set(res))
        self.assertFalse(os.path.exists(os.environ["OMA_USED_SOCKET"]))  # looking must not start the daemon

    def test_endpoints(self) -> None:
        seen: list[tuple[str, dict]] = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((self.path, dict(self.headers)))
                if self.path.startswith("/slow"):
                    time.sleep(3)
                self.send_response({"/v1/models": 401, "/moved": 302}.get(self.path, 500))
                self.send_header("Location", "/followed")
                self.end_headers()

            def log_message(self, *a) -> None:
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        with open(os.environ["OMA_USE_CONFIG"], "w", encoding="utf-8") as fh:
            fh.write(f'[vlm]\nbase_url = "http://user:pa55@127.0.0.1:{srv.server_port}/v1"\nmodel = "m"\napi_key = "k3y"\n'.replace("user:pa55@", ""))
        self.assertEqual(doctor.check_vlm()["status"], "ok")  # 401 still means it is there
        self.assertNotIn("k3y", repr(seen))
        self.assertEqual(doctor._reach(base + "/moved")[0], True)
        self.assertNotIn("/followed", [p for p, _ in seen])
        self.assertFalse(doctor._reach(base + "/broken")[0])
        t0 = time.monotonic()
        self.assertFalse(doctor._reach(base + "/slow")[0])
        self.assertLess(time.monotonic() - t0, 2.5)
        both = doctor._check_endpoints("asr", [base + "/moved", "http://127.0.0.1:9/x"], "")
        self.assertEqual((both["status"], both["ok"]), ("warn", False))
        self.assertEqual(doctor._public_url("http://user:pa55@host:81/p?key=k3y"), "http://host:81")

    def test_broken_config_and_crashing_check_are_reported(self) -> None:
        with open(os.environ["OMA_USE_CONFIG"], "w", encoding="utf-8") as fh:
            fh.write('[vlm]\napi_key = "k3y\n')
        got = doctor.check_config()
        self.assertEqual(got["status"], "fail")
        self.assertNotIn("k3y", repr(got))
        with mock.patch.object(doctor, "CHECKS", (("hyprland", doctor.check_hyprland), ("accessibility", doctor.check_accessibility), ("x", lambda: 1 / 0))):
            res = doctor.run_checks(True)
        self.assertEqual((res["checks"][-1]["status"], res["ok"]), ("fail", False))

    def test_bar_plugin_states(self) -> None:
        conf = os.path.join(os.environ["XDG_CONFIG_HOME"], "omarchy")
        os.makedirs(os.path.join(conf, "plugins", doctor.PLUGIN_ID))
        open(os.path.join(conf, "plugins", doctor.PLUGIN_ID, "manifest.json"), "w").close()
        on = {"bar": {"layout": {"left": [{"id": "clock"}, {"id": doctor.PLUGIN_ID}]}}}
        for shell, want in ((on, "ok"), ({**on, "disabledPlugins": [doctor.PLUGIN_ID]}, "warn"), ({"bar": {}}, "warn"), ([], "warn")):
            with open(os.path.join(conf, "shell.json"), "w", encoding="utf-8") as fh:
                json.dump(shell, fh)
            self.assertEqual(doctor.check_bar_plugin()["status"], want, shell)

    def test_stripped_session_env_is_filled_from_a_live_session_only(self) -> None:
        for sig, pid in (("dead", 2 ** 22 + 1), ("alive", os.getpid())):
            os.makedirs(os.path.join(self.td, "hypr", sig))
            with open(os.path.join(self.td, "hypr", sig, "hyprland.lock"), "w", encoding="utf-8") as fh:
                fh.write(f"{pid}\nwayland-7\n")
        env = doctor.fill_session_env({"XDG_RUNTIME_DIR": self.td})
        self.assertEqual((env["HYPRLAND_INSTANCE_SIGNATURE"], env["WAYLAND_DISPLAY"]), ("alive", "wayland-7"))
        self.assertEqual(doctor.fill_session_env({"XDG_RUNTIME_DIR": self.td, "WAYLAND_DISPLAY": "mine"})["WAYLAND_DISPLAY"], "mine")


if __name__ == "__main__":
    unittest.main()
