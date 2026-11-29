"""Unit tests for hypruse-sandbox. None of them touch the live desktop: the
parent's hyprctl is faked, and the MCP proxy runs against a fake hypruse."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "hypruse-sandbox"


def _load():
    loader = importlib.machinery.SourceFileLoader("hypruse_sandbox", str(SCRIPT))
    spec = importlib.util.spec_from_loader("hypruse_sandbox", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


hs = _load()


@pytest.fixture
def runtime(monkeypatch):
    # short on purpose: the module refuses runtime paths too long for AF_UNIX
    path = Path(tempfile.mkdtemp(prefix="h", dir="/tmp"))
    monkeypatch.setattr(hs, "RUNTIME", path)
    yield path
    shutil.rmtree(path, ignore_errors=True)


# --- names and paths --------------------------------------------------------------


def test_names():
    assert hs.check_name("main") == "main"
    assert hs.check_name("7") == "7"
    for bad in ("", "Main", "toolong", "a/b", "../x"):
        with pytest.raises(hs.SandboxError):
            hs.check_name(bad)


def test_state_dir_refuses_paths_hyprland_would_truncate(monkeypatch):
    monkeypatch.setattr(hs, "RUNTIME", Path("/run/user/1000"))
    deepest = len("/run/user/1000/hus-main") + len("/hypr/") + hs.SIG_MAX + len("/.socket2.sock")
    assert deepest <= hs.SUN_PATH_MAX
    assert hs.state_dir("main") == Path("/run/user/1000/hus-main")
    monkeypatch.setattr(hs, "RUNTIME", Path("/run/user/1000/a-much-longer-runtime"))
    with pytest.raises(hs.SandboxError, match="too long"):
        hs.state_dir("main")


def test_lua_str_escapes_everything_but_plain_ascii():
    assert hs.lua_str("es") == '"es"'
    assert hs.lua_str('a"b\\c') == '"a\\034b\\092c"'
    assert hs.lua_str("x\ny") == '"x\\010y"'
    assert hs.lua_str("ñ") == '"\\195\\177"'


def test_parse_size():
    assert hs.parse_size("1920x1080") == (1920, 1080)
    with pytest.raises(Exception):
        hs.parse_size("1920*1080")


# --- environment -----------------------------------------------------------------


def test_client_env_points_everything_into_the_sandbox(runtime):
    box = hs.Sandbox("t")
    base = {"WAYLAND_DISPLAY": "wayland-1", "DISPLAY": ":1", "AT_SPI_BUS_ADDRESS": "x",
            "HYPRLAND_INSTANCE_SIGNATURE": "human", "HOME": "/home/u", "WAYLAND_SOCKET": "3"}
    env = box.client_env(base)
    assert env["XDG_RUNTIME_DIR"] == str(runtime / "hus-t")
    assert env["WAYLAND_DISPLAY"] == hs.WL_LINK
    assert env["HYPRLAND_INSTANCE_SIGNATURE"] == hs.SIG_LINK
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={runtime / 'hus-t' / 'bus'}"
    assert env["HOME"] == "/home/u"
    # the human's X display and a11y bus must never leak into the sandbox
    for gone in ("DISPLAY", "AT_SPI_BUS_ADDRESS", "WAYLAND_SOCKET"):
        assert gone not in env
    assert env[hs.MEMBER] == "t"
    # what `env` prints for a human's shell carries no membership marker
    assert hs.MEMBER not in box.client_env(base, member=False)
    box.dir.mkdir()
    (box.dir / "display").write_text(":5\n")
    assert box.client_env(base)["DISPLAY"] == ":5"


def _fake_hypr_bin(tmp: Path, *names: str) -> Path:
    bin_dir = tmp / "staging-bin"
    bin_dir.mkdir()
    for n in names:
        (bin_dir / n).write_text("#!/bin/sh\n")
        (bin_dir / n).chmod(0o755)
    return bin_dir


def test_a_staging_hyprland_comes_first_on_the_sandbox_path(runtime, monkeypatch):
    box = hs.Sandbox("t")
    monkeypatch.delenv("HUS_HYPR_BIN", raising=False)
    assert box.client_env({"PATH": "/usr/bin"})["PATH"] == "/usr/bin"
    bin_dir = _fake_hypr_bin(runtime, "Hyprland", "hyprctl")
    monkeypatch.setenv("HUS_HYPR_BIN", str(bin_dir))
    assert box.client_env({"PATH": "/usr/bin"})["PATH"] == f"{bin_dir}:/usr/bin"
    # `env` and `status` start from an empty base: the caller's PATH stays behind it
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
    assert box.client_env({})["PATH"] == f"{bin_dir}:/usr/local/bin:/usr/bin"
    # what `up` recorded wins over the caller's environment: `run` from a
    # shell without the variable still gets the sandbox's own hyprctl
    monkeypatch.delenv("HUS_HYPR_BIN")
    box.dir.mkdir()
    (box.dir / hs.HYPR_BIN).write_text(f"{bin_dir}\n")
    assert box.client_env({"PATH": "/usr/bin"})["PATH"] == f"{bin_dir}:/usr/bin"


def test_a_running_sandbox_keeps_its_build_whatever_the_shell_exports(runtime, monkeypatch):
    # HUS_HYPR_BIN exported in a shell rc must not put a 0.57 hyprctl in
    # front of a sandbox that runs the system 0.56, nor fail its `run` when
    # the variable names a bad directory
    box = hs.Sandbox("t")
    box.dir.mkdir()
    monkeypatch.setattr(hs.Sandbox, "running", lambda self: True)
    monkeypatch.setenv("HUS_HYPR_BIN", str(_fake_hypr_bin(runtime, "Hyprland", "hyprctl")))
    assert box.client_env({"PATH": "/usr/bin"})["PATH"] == "/usr/bin"
    monkeypatch.setenv("HUS_HYPR_BIN", str(runtime / "nowhere"))
    assert box.client_env({"PATH": "/usr/bin"})["PATH"] == "/usr/bin"


def test_up_on_a_running_sandbox_says_it_keeps_its_build(runtime, monkeypatch, capsys):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    monkeypatch.setattr(hs.Sandbox, "healthy", lambda self: True)
    monkeypatch.setattr(hs.Sandbox, "status", lambda self: {})
    monkeypatch.setenv("HUS_HYPR_BIN", str(_fake_hypr_bin(runtime, "Hyprland", "hyprctl")))
    box.up()
    assert "already running on the Hyprland on PATH" in capsys.readouterr().err
    monkeypatch.delenv("HUS_HYPR_BIN")
    box.up()
    assert capsys.readouterr().err == ""


def test_a_staging_dir_without_its_binaries_is_refused(runtime, monkeypatch):
    monkeypatch.setenv("HUS_HYPR_BIN", str(_fake_hypr_bin(runtime, "Hyprland")))
    with pytest.raises(hs.SandboxError, match="hyprctl"):
        hs.hypr_bin_from_env()


@pytest.mark.parametrize("staged", [False, True])
def test_nested_sh_runs_the_staging_hyprland(runtime, monkeypatch, staged):
    bin_dir = _fake_hypr_bin(runtime, "Hyprland", "hyprctl")
    if staged:
        monkeypatch.setenv("HUS_HYPR_BIN", str(bin_dir))
    else:
        monkeypatch.delenv("HUS_HYPR_BIN", raising=False)
    monkeypatch.setattr(hs, "parent_env", lambda: {"WAYLAND_DISPLAY": "wayland-1"})
    for step in ("_start_bus", "_write_config", "_start_audio", "_wait_started"):
        monkeypatch.setattr(hs.Sandbox, step, lambda self: None)
    monkeypatch.setattr(hs, "parent_exec", lambda rules, cmd: None)
    box = hs.Sandbox("t")
    box._make_dir()
    box._start(hs.DEFAULT_SIZE, audio=False)
    script = (box.dir / "nested.sh").read_text()
    last = script.strip().splitlines()[-1]
    if staged:
        assert last.startswith(f"exec {bin_dir}/Hyprland -c ")
        assert f'export PATH={bin_dir}:"$PATH"' in script
        assert (box.dir / hs.HYPR_BIN).read_text().strip() == str(bin_dir)
    else:
        assert last.startswith("exec Hyprland -c ")
        assert "export PATH=" not in script and not (box.dir / hs.HYPR_BIN).exists()
    # never LD_LIBRARY_PATH: every app the nested compositor starts inherits it
    assert "LD_LIBRARY_PATH" not in script


# --- the parent's dialect ---------------------------------------------------------


@pytest.mark.parametrize("reply,plain,want", [
    ('{"option": "input:kb_variant", "str": "[[EMPTY]]", "set": false }', "", ""),
    ('{"option": "input:kb_layout", "str": "es", "set": true }', "", "es"),
    # a quote breaks the Lua manager's JSON: the plain reply's str: line
    ('{"str": "a"b"}', 'str: [[EMPTY]]\nset: true', ""),
    ('{"str": "a"b"}', 'str: grp:alt_shift_toggle\nset: true', "grp:alt_shift_toggle"),
])
def test_parent_option_reads_hyprlands_empty_as_empty(monkeypatch, reply, plain, want):
    # getoption answers [[EMPTY]] for an unset string option in both managers;
    # the sandbox config had kb_variant = "[[EMPTY]]"
    monkeypatch.setattr(hs, "parent_env", lambda: {})
    monkeypatch.setattr(hs, "_hyprctl_ok", lambda args, env: subprocess.CompletedProcess(
        args, 0, reply if args[0] == "-j" else plain, ""))
    assert hs.parent_option("input:kb_variant") == want


class FakeHyprctl:
    def __init__(self, lua: bool):
        self.lua = lua
        self.calls: list[list[str]] = []

    def __call__(self, args, env):
        self.calls.append(args)
        out = "ok"
        if args[:2] == ["-j", "status"]:
            out = json.dumps({"configProvider": "lua" if self.lua else "hyprlang"})
        return subprocess.CompletedProcess(args, 0, out, "")


@pytest.mark.parametrize("lua", [False, True])
def test_parent_exec_speaks_both_dialects(monkeypatch, lua):
    fake = FakeHyprctl(lua)
    monkeypatch.setattr(hs, "_hyprctl_ok", fake)
    monkeypatch.setattr(hs, "parent_env", lambda: {})
    hs.parent_exec("workspace special:hypruse silent", "/x y/nested.sh")
    sent = fake.calls[-1]
    if lua:
        assert sent[0] == "dispatch" and sent[1].startswith("hl.dsp.exec_cmd(")
        assert "special:hypruse" in sent[1] and "nested.sh" in sent[1]
    else:
        # quoted for the /bin/sh -c Hyprland runs it through
        assert sent == ["dispatch", "exec", "[workspace special:hypruse silent] exec '/x y/nested.sh'"]


def test_parent_exec_reports_a_refusal(monkeypatch):
    monkeypatch.setattr(hs, "parent_env", lambda: {})
    monkeypatch.setattr(
        hs, "_hyprctl_ok",
        lambda args, env: subprocess.CompletedProcess(args, 0, "hyprlang" if args[1] == "status" else "invalid rule", ""),
    )
    with pytest.raises(hs.SandboxError, match="invalid rule"):
        hs.parent_exec("bad", "/x")


INSTANCES = [
    {"instance": "old_1", "time": 100, "pid": 1, "wl_socket": "wayland-2"},
    {"instance": "new_2", "time": 200, "pid": 2, "wl_socket": "wayland-10"},
]


def _instances(monkeypatch, listing):
    monkeypatch.setattr(
        hs, "_hyprctl_ok",
        lambda args, env: subprocess.CompletedProcess(args, 0, json.dumps(listing), ""),
    )


def test_parent_env_without_variables_takes_one_live_instance_whole(monkeypatch):
    _instances(monkeypatch, INSTANCES)
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    env = hs.parent_env()
    assert (env["HYPRLAND_INSTANCE_SIGNATURE"], env["WAYLAND_DISPLAY"]) == ("new_2", "wayland-10")


def test_parent_env_replaces_a_dead_signature_and_its_socket(monkeypatch):
    # a crashed instance leaves its socket file behind; only a live one counts
    _instances(monkeypatch, INSTANCES)
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "crashed_0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    env = hs.parent_env()
    assert (env["HYPRLAND_INSTANCE_SIGNATURE"], env["WAYLAND_DISPLAY"]) == ("new_2", "wayland-10")


def test_parent_env_keeps_a_live_signature(monkeypatch):
    _instances(monkeypatch, INSTANCES)
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "old_1")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    env = hs.parent_env()
    assert (env["HYPRLAND_INSTANCE_SIGNATURE"], env["WAYLAND_DISPLAY"]) == ("old_1", "wayland-2")


def test_parent_env_without_hyprland(monkeypatch):
    _instances(monkeypatch, [])
    with pytest.raises(hs.SandboxError, match="no running Hyprland"):
        hs.parent_env()


# --- processes --------------------------------------------------------------------


def _spawn(env_extra: dict[str, str]) -> subprocess.Popen:
    env = dict(os.environ, **env_extra)
    return subprocess.Popen(["sleep", "30"], env=env)


def _member_env(box) -> dict[str, str]:
    return {"XDG_RUNTIME_DIR": str(box.dir), hs.MEMBER: box.name}


def test_stop_processes_kills_the_sandbox_and_spares_the_rest(runtime):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    app = _spawn(_member_env(box))
    server = _spawn({**_member_env(box), "HUS_ROLE": "mcp"})
    stranger = _spawn({"XDG_RUNTIME_DIR": str(runtime)})
    # a human's shell after `eval "$(hypruse-sandbox env)"`: same runtime dir, no marker
    shell = _spawn({"XDG_RUNTIME_DIR": str(box.dir)})
    try:
        time.sleep(0.1)
        assert set(hs._members(box)) == {app.pid}
        box._stop_processes()
        assert app.wait(timeout=5) is not None
        time.sleep(0.1)
        assert server.poll() is None and stranger.poll() is None and shell.poll() is None
    finally:
        for p in (app, server, stranger, shell):
            p.kill()
            p.wait()


def test_stop_processes_follows_children_that_dropped_the_marker(runtime):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    # a member whose child runs with a wiped environment (Flatpak, env -i)
    parent = subprocess.Popen(
        ["sh", "-c", "env -i sleep 30 & echo $!; wait"],
        env=dict(os.environ, **_member_env(box)), stdout=subprocess.PIPE, text=True,
    )
    try:
        child = int(parent.stdout.readline())
        assert child in hs._members(box)
        box._stop_processes()
        time.sleep(0.1)
        assert not hs._alive(child)
    finally:
        parent.kill()
        parent.wait()


def test_the_caller_and_its_ancestors_are_never_members(runtime, monkeypatch):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    me = os.getpid()
    monkeypatch.setattr(hs, "_is_member", lambda pid, b: pid == me)
    assert me not in hs._members(box)


def test_a_zombie_counts_as_gone():
    proc = subprocess.Popen(["true"])
    deadline = time.monotonic() + 5
    while hs._state(proc.pid) not in ("Z", "") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not hs._alive(proc.pid)  # and it reaps it
    assert hs._state(proc.pid) == ""


def test_a_recycled_pid_is_never_signalled(runtime):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    other = _spawn({"XDG_RUNTIME_DIR": str(box.dir)})  # same dir, but not a member
    try:
        (box.dir / "nested.pid").write_text(str(other.pid))
        assert box.nested_pid() is None
        box._stop_processes()
        time.sleep(0.1)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_down_removes_the_state_directory(runtime):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    (box.dir / "hypr").mkdir()
    (box.dir / "nested.log").write_text("x")
    (box.dir / "hypruse").mkdir()  # hypruse's own state goes too: its server is gone
    (box.dir / "hypruse" / "state.json").write_text("{}")
    box.down()
    assert not box.dir.exists()
    assert box.lock.exists() and box.lock.parent == runtime  # never unlinked


def _stale_dir_with_a_serving_hypruse(box):
    box.dir.mkdir()
    (box.dir / "hypr").mkdir()
    (box.dir / "nested.log").write_text("old run")
    (box.dir / "hypruse").mkdir()  # made by the MCP server's hypruse, before the sandbox
    (box.dir / "hypruse" / "state.json").write_text('{"pid": 1}')
    (box.dir / "hypruse" / "state.tmp").write_text('{"pid": 1}')  # a write in flight
    # keyed by the instance signature, which in a sandbox is always the
    # symlink "sandbox": the dead compositor's marks, held button and seat
    (box.dir / "hypruse" / "cli-state-sandbox.json").write_text('{"marking_installed": true}')


@pytest.mark.parametrize("start_fails", [False, True])
def test_up_keeps_only_the_serving_hypruse_beacon(runtime, monkeypatch, start_fails):
    # an MCP server starts hypruse before its sandbox, and hypruse makes
    # <dir>/hypruse once, at startup, then rewrites its beacon there on every
    # call but desktop and binds: a start that deleted it failed all of those
    # with "No such file or directory: .../state.tmp". The beacon is the
    # server's and outlives the compositor; the CLI state beside it does not.
    box = hs.Sandbox("t")
    _stale_dir_with_a_serving_hypruse(box)

    def start(self, size, audio):
        if start_fails:
            raise hs.SandboxError("no GPU")

    monkeypatch.setattr(hs.Sandbox, "healthy", lambda self: False)
    monkeypatch.setattr(hs.Sandbox, "_stop_processes", lambda self: None)
    monkeypatch.setattr(hs.Sandbox, "_start", start)
    monkeypatch.setattr(hs.Sandbox, "status", lambda self: {})
    if start_fails:
        with pytest.raises(hs.SandboxError):
            box.up()
    else:
        box.up()
    assert sorted(p.name for p in (box.dir / "hypruse").iterdir()) == ["state.json", "state.tmp"]
    assert (box.dir / "hypruse" / "state.json").read_text() == '{"pid": 1}'
    assert not (box.dir / "nested.log").exists()  # the dead run's leftovers still go
    assert not (box.dir / "hypr").exists()


def test_up_and_mcp_make_the_state_directory_private(runtime):
    box = hs.Sandbox("t")
    box.dir.mkdir(mode=0o755)  # as hypruse leaves it when it starts first
    os.chmod(box.dir, 0o755)
    box._make_dir()
    assert (box.dir.stat().st_mode & 0o777) == 0o700


# --- the MCP proxy ----------------------------------------------------------------

FAKE_SERVER = r'''
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        res = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "hypruse", "version": "0"}, "instructions": "ORIGINAL"}
    elif msg["method"] == "server/discover":  # protocol revision 2026-07-28: no initialize
        res = {"supportedVersions": ["2026-07-28"], "capabilities": {}, "instructions": "ORIGINAL",
               "resultType": "complete", "ttlMs": 0, "cacheScope": "private",
               "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "hypruse", "version": "0"}}}
    elif msg["method"] == "tools/call":
        res = {"content": [{"type": "text", "text": "called " + msg["params"]["name"]}]}
    else:
        res = {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}), flush=True)
'''


def _run_proxy(monkeypatch, runtime, requests, up_fails=False):
    fake = runtime / "fake_hypruse.py"
    fake.write_text(FAKE_SERVER)
    wrapper = runtime / "fake_hypruse"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} -I {fake}\n")
    wrapper.chmod(0o755)
    monkeypatch.setenv("HUS_HYPRUSE", str(wrapper))
    state = {"running": False, "up": 0, "down": 0}

    def fake_up(self, size, audio):
        state["up"] += 1
        if up_fails:
            raise hs.SandboxError("no GPU")
        state["running"] = True
        return {}

    def fake_down(self):
        state["down"] += 1
        state["running"] = False

    monkeypatch.setattr(hs.Sandbox, "healthy", lambda self: state["running"])
    monkeypatch.setattr(hs, "_spawn_watcher", lambda name: None)
    monkeypatch.setattr(hs.Sandbox, "up", fake_up)
    monkeypatch.setattr(hs.Sandbox, "down", fake_down)
    stdin = io.TextIOWrapper(io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode()))
    stdout = io.TextIOWrapper(io.BytesIO())
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    hs.mcp(None, (1920, 1080), False)
    stdout.flush()
    lines = stdout.buffer.getvalue().decode().splitlines()
    return [json.loads(x) for x in lines], state


DYING_SERVER = r'''
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"instructions": "X"}}), flush=True)
    elif msg.get("method") == "tools/call":
        sys.exit(1)  # crashes mid-call, never answering
'''

INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
CALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "desktop", "arguments": {}}}


def test_proxy_rewrites_instructions_and_starts_the_sandbox_on_the_first_call(monkeypatch, runtime):
    out, state = _run_proxy(monkeypatch, runtime, [INIT, LIST, CALL])
    by_id = {m["id"]: m for m in out}
    init = by_id[0]["result"]
    assert init["instructions"].startswith("This is hypruse-sandbox")
    assert init["instructions"].endswith("ORIGINAL")
    assert 'sandbox "m1"' in init["instructions"]
    assert init["serverInfo"]["name"] == "hypruse-sandbox"
    assert by_id[2]["result"]["content"][0]["text"] == "called desktop"
    assert state["up"] == 1  # once, before the call, not for initialize or tools/list
    assert state["down"] >= 1  # a claimed sandbox goes down with the server


MODERN = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
DISCOVER = {"jsonrpc": "2.0", "id": 0, "method": "server/discover", "params": MODERN}
MODERN_CALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": "desktop", "arguments": {}, **MODERN}}


def test_proxy_rewrites_a_discover_result_as_it_does_an_initialize(monkeypatch, runtime):
    # a 2026-07-28 client never sends initialize: with only that rewritten,
    # the agent got hypruse's guide without the sandbox's note or its name
    out, state = _run_proxy(monkeypatch, runtime, [DISCOVER, LIST, MODERN_CALL])
    by_id = {m["id"]: m for m in out}
    intro = by_id[0]["result"]
    assert intro["instructions"].startswith("This is hypruse-sandbox")
    assert intro["instructions"].endswith("ORIGINAL")
    assert 'sandbox "m1"' in intro["instructions"]
    assert intro["_meta"]["io.modelcontextprotocol/serverInfo"] == {
        "name": "hypruse-sandbox", "version": "0"}
    assert intro["supportedVersions"] == ["2026-07-28"] and intro["resultType"] == "complete"
    assert by_id[2]["result"]["content"][0]["text"] == "called desktop"
    assert state["up"] == 1  # for the call, not for discover or tools/list


def test_a_failed_start_answers_a_modern_call_with_its_result_type(monkeypatch, runtime):
    out, _ = _run_proxy(monkeypatch, runtime, [DISCOVER, MODERN_CALL, {**CALL, "id": 3}],
                        up_fails=True)
    by_id = {m["id"]: m for m in out}
    assert by_id[2]["result"]["isError"] is True and by_id[2]["result"]["resultType"] == "complete"
    assert "no GPU" in by_id[2]["result"]["content"][0]["text"]
    assert "resultType" not in by_id[3]["result"]  # a handshake-era call is answered as before


# hypruse's closing paragraphs, as 0.15.2.r86 and as 0.13 word them
SHARED_NOW = """

The cursor and keyboard focus are SHARED with the human at the desk:
finish what you start, and expect every action on their screen to be
visible. Pass `keyboard(window=...)` so keys never land in the wrong
window."""
SHARED_OLD = """

The cursor and keyboard focus are SHARED with the human at the desk:
finish what you start, and expect every action on their screen to be
visible. Before typing, pass `keyboard(window=<address>)` so keystrokes
never land in the wrong window."""
OFF = """
Background mode is off for this session (HYPRUSE_BACKGROUND=0): every
action runs on the human's screen unless you pass background=true."""
BODY = "hypruse controls a live Hyprland desktop.\n\nWindows: a selector, or an address."


def test_the_note_fits_the_room_hypruse_leaves_it():
    # a client passes on 4096 characters: a longer note pushes the end of
    # hypruse's guide past the cut
    body = hs.MCP_NOTE.format(name="m999", w=15360, h=8640)
    assert len(body + hs.NOTE_SET_ASIDE + "\n\n") <= hs.NOTE_ROOM
    # the other last sentence comes with the guide's closing paragraphs cut,
    # which frees more than it adds (the sum is held below, against hypruse)
    assert len(hs.NOTE_OWN_SCREEN) - len(hs.NOTE_SET_ASIDE) < len(SHARED_NOW)
    for said in ("PRIVATE nested", 'sandbox "m999"', "hypruse-sandbox --name m999 run",
                 "NOT isolated", "its own profile"):
        assert said in body, said


@pytest.mark.parametrize("shared", [SHARED_NOW, SHARED_OLD], ids=["now", "0.13"])
@pytest.mark.parametrize("dry", ["", "DRY RUN IS ON for this session.\n\n"], ids=["", "dry"])
def test_the_guide_goes_on_without_what_is_false_in_a_sandbox(shared, dry):
    # under a note that says PRIVATE, "SHARED with the human" and "runs on
    # the human's screen unless you pass background=true" left an agent to
    # guess which to believe
    guide, private = hs.for_a_sandbox(dry + BODY + shared + OFF)
    assert private and guide == dry + BODY
    msg = hs.rewrite_intro({"result": {"instructions": dry + BODY + shared + OFF}}, "NOTE.")
    text = msg["result"]["instructions"]
    assert text == f"NOTE.{hs.NOTE_OWN_SCREEN}\n\n{dry}{BODY}"
    assert "SHARED" not in text and "human's screen" not in text and "does not apply" not in text


def test_a_guide_that_closes_another_way_goes_on_whole():
    # another hypruse: nothing is cut on a guess, and the note says what to set aside
    other = BODY + "\n\nThe seat is the human's too."
    assert hs.for_a_sandbox(other) == (other, False)
    assert hs.for_a_sandbox(BODY + OFF) == (BODY + OFF, False)  # only with the shared paragraph
    text = hs.rewrite_intro({"result": {"instructions": other}}, "NOTE.")["result"]["instructions"]
    assert text == f"NOTE.{hs.NOTE_SET_ASIDE}\n\n{other}"
    assert hs.rewrite_intro({"result": {}}, "NOTE.")["result"]["instructions"].startswith("NOTE.")


def test_the_installed_hypruse_closes_the_way_the_proxy_expects():
    # the two paragraphs are hypruse's to word: this fails here when it rewords them
    srv = pytest.importorskip("hypruse.server")
    guide, private = hs.for_a_sandbox(srv.INSTRUCTIONS + srv.BACKGROUND_OFF)
    assert private and "SHARED" not in guide and "Background mode" not in guide
    assert guide == srv.INSTRUCTIONS[:srv.INSTRUCTIONS.index("\n\nThe cursor and keyboard focus")]
    dry = srv.DRYRUN_NOTE + srv.INSTRUCTIONS + srv.BACKGROUND_OFF
    assert hs.for_a_sandbox(dry)[0].startswith("DRY RUN IS ON")
    # the longest text a sandbox session can be sent fits what a client passes on
    note = hs.MCP_NOTE.format(name="m999", w=15360, h=8640)
    sent = hs.rewrite_intro({"result": {"instructions": dry}}, note)["result"]["instructions"]
    assert len(sent) <= srv.INSTRUCTIONS_LIMIT, len(sent)


def test_proxy_does_not_start_a_sandbox_nobody_used(monkeypatch, runtime):
    _, state = _run_proxy(monkeypatch, runtime, [INIT, LIST])
    assert state["up"] == 0


def test_proxy_answers_a_failed_start_without_forwarding(monkeypatch, runtime):
    out, state = _run_proxy(monkeypatch, runtime, [INIT, CALL], up_fails=True)
    call = next(m for m in out if m["id"] == 2)
    assert call["result"]["isError"] is True
    assert "no GPU" in call["result"]["content"][0]["text"]


def test_each_server_claims_its_own_number(runtime):
    a, fd_a = hs._claim_name()
    b, fd_b = hs._claim_name()
    try:
        assert (a, b) == ("m1", "m2")
    finally:
        os.close(fd_a)
        os.close(fd_b)
    c, fd_c = hs._claim_name()  # released claims are reused
    os.close(fd_c)
    assert c == "m1"


def test_proxy_starts_the_sandbox_for_a_batched_call(monkeypatch, runtime):
    out, state = _run_proxy(monkeypatch, runtime, [INIT, [LIST, CALL]])
    assert state["up"] == 1


def test_a_failed_start_is_not_retried_on_every_call(monkeypatch, runtime):
    call2 = dict(CALL, id=3)
    out, state = _run_proxy(monkeypatch, runtime, [INIT, CALL, call2], up_fails=True)
    assert state["up"] == 1
    assert all(m["result"]["isError"] for m in out if m["id"] in (2, 3))


def test_proxy_ends_and_answers_when_hypruse_dies(monkeypatch, runtime):
    fake = runtime / "dying.py"
    fake.write_text(DYING_SERVER)
    wrapper = runtime / "dying"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} -I {fake}\n")
    wrapper.chmod(0o755)
    monkeypatch.setenv("HUS_HYPRUSE", str(wrapper))
    monkeypatch.setattr(hs.Sandbox, "healthy", lambda self: True)
    monkeypatch.setattr(hs.Sandbox, "down", lambda self: None)
    monkeypatch.setattr(hs, "_spawn_watcher", lambda name: None)
    rfd, wfd = os.pipe()  # a client that keeps stdin open, like Claude Code
    os.write(wfd, (json.dumps(INIT) + "\n" + json.dumps(CALL) + "\n").encode())
    stdout = io.TextIOWrapper(io.BytesIO())
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(os.fdopen(rfd, "rb")))
    monkeypatch.setattr(sys, "stdout", stdout)
    try:
        hs.mcp(None, (1920, 1080), False)  # returns instead of blocking on stdin
    finally:
        os.close(wfd)
    stdout.flush()
    msgs = [json.loads(x) for x in stdout.buffer.getvalue().decode().splitlines()]
    call = next(m for m in msgs if m.get("id") == 2)
    assert call["error"]["message"] == "hypruse exited"


# --- show / hide ------------------------------------------------------------------


def _monitors(focused: str, special_on: str | None, version: str = "0.57"):
    def special(on: bool) -> dict:
        name = "special:hypruse" if on else ""
        if version == "0.56":
            return {"id": -98 if on else 0, "name": name}
        # 0.57: an address and a type, and an id only when there is a workspace
        return {"address": "0x55d0c0de" if on else "0x0", **({"id": -98} if on else {}),
                "type": "special" if on else "", "name": name}

    return [{"name": n, "focused": n == focused, "specialWorkspace": special(n == special_on)}
            for n in ("DP-1", "HDMI-A-1")]


@pytest.mark.parametrize(
    "show,focused,open_on,toggles,raises",
    [
        (True, "DP-1", None, True, False),
        (True, "DP-1", "DP-1", False, False),
        (False, "DP-1", "DP-1", True, False),
        (False, "DP-1", None, False, False),
        # open on the other monitor: a toggle here would MOVE it, not hide it
        (False, "DP-1", "HDMI-A-1", False, True),
    ],
)
@pytest.mark.parametrize("version", ["0.56", "0.57"])
def test_show_hide_acts_on_the_focused_monitor_only(monkeypatch, runtime, show, focused, open_on, toggles, raises,
                                                   version):
    sent = []
    monkeypatch.setattr(hs.Sandbox, "healthy", lambda self: True)
    monkeypatch.setattr(hs.Sandbox, "window", lambda self: None)
    monkeypatch.setattr(hs, "parent_q", lambda what: _monitors(focused, open_on, version))
    monkeypatch.setattr(hs, "parent_dispatch", lambda name, arg, lua: sent.append(name))
    box = hs.Sandbox("t")
    if raises:
        with pytest.raises(hs.SandboxError, match="HDMI-A-1"):
            hs.show_hide(box, show)
    else:
        hs.show_hide(box, show)
    assert ("togglespecialworkspace" in sent) == toggles


# --- the watcher ------------------------------------------------------------------


def _watch_proc(runtime, name, pid):
    return subprocess.Popen(
        [sys.executable, "-I", str(SCRIPT), "--name", name, "_watch", str(pid)],
        env=dict(os.environ, XDG_RUNTIME_DIR=str(runtime)),
    )


def test_watcher_takes_the_sandbox_down_after_its_server_dies(runtime):
    box = hs.Sandbox("m7")
    box.dir.mkdir()
    (box.dir / "nested.log").write_text("x")
    server = subprocess.Popen(["sleep", "30"])
    watcher = _watch_proc(runtime, "m7", server.pid)
    time.sleep(0.3)
    assert box.dir.exists()  # nothing happens while the server lives
    server.kill()
    server.wait()
    watcher.wait(timeout=10)
    assert not box.dir.exists()


def test_watcher_leaves_a_reclaimed_sandbox_alone(runtime):
    box = hs.Sandbox("m8")
    box.dir.mkdir()
    claim = hs._try_claim("m8")  # a new server already took the name
    try:
        watcher = _watch_proc(runtime, "m8", 999999999)  # long gone
        watcher.wait(timeout=10)
        assert box.dir.exists()
    finally:
        os.close(claim)


# --- silent audio -----------------------------------------------------------------


def test_sandbox_apps_get_the_alsa_lockout_unless_audio_is_the_humans(runtime):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    env = box.client_env({"PULSE_SERVER": "unix:/run/user/1000/pulse/native", "PIPEWIRE_REMOTE": "x",
                          "ALSA_CONFIG_PATH": "/usr/share/alsa/alsa.conf"})
    assert env["ALSA_CONFIG_PATH"] == str(box.alsa_conf)
    assert "PULSE_SERVER" not in env and "PIPEWIRE_REMOTE" not in env
    (box.dir / "audio-host").write_text("1\n")
    assert "ALSA_CONFIG_PATH" not in box.client_env({})


def test_the_alsa_config_names_no_hardware():
    conf = "\n".join(ln for ln in hs.ALSA_CONF.splitlines() if not ln.lstrip().startswith("#"))
    assert "type pipewire" in conf
    for hw in ("pcm.hw", "plughw", "pcm.front", "cards.", "type hw"):
        assert hw not in conf


def test_the_audio_stack_cannot_load_hardware_plugins(runtime, monkeypatch):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    spawned = []

    class FakePopen:
        def __init__(self, argv, env, **kw):
            spawned.append((argv, env))

    monkeypatch.setattr(hs.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(hs.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(hs.Sandbox, "_wait_socket", lambda self, path, timeout: True)
    box._start_audio()
    spa = box.dir / "audio" / "spa"
    assert {p.name for p in spa.iterdir()} <= set(hs.SPA_ALLOWED)
    for banned in ("alsa", "bluez5", "v4l2", "libcamera", "avb"):
        assert not (spa / banned).exists()
    assert (box.dir / "audio" / "pw" / "pipewire.conf.d" / "50-silent-sink.conf").read_text() == hs.SILENT_SINK_CONF
    argvs = [a for a, _ in spawned]
    assert argvs[-1][-1] == "--profile=policy"  # stock profile: no hardware monitors
    for _, env in spawned:
        assert env["SPA_PLUGIN_DIR"] == str(spa)
        assert env["XDG_STATE_HOME"].startswith(str(box.dir))  # never the human's WirePlumber state
        assert env[hs.MEMBER] == "t"  # so `down` stops it


def test_no_pipewire_still_writes_the_alsa_lockout(runtime, monkeypatch):
    box = hs.Sandbox("t")
    box.dir.mkdir()
    monkeypatch.setattr(hs.shutil, "which", lambda name: None)
    monkeypatch.setattr(hs.subprocess, "Popen", lambda *a, **k: pytest.fail("nothing to start"))
    box._start_audio()
    assert box.alsa_conf.read_text() == hs.ALSA_CONF
