# hypruse-sandbox

A private, nested Hyprland desktop for an AI agent, driven with
[hypruse](https://github.com/IlyasKhallouki/hypruse). The agent clicks any
pixel, drags, types and takes screenshots in its own compositor, with its
own cursor, keyboard focus and D-Bus session. Your cursor, focus and
workspaces are never touched.

Use it for visual tests of games, canvas apps, Chromium/Electron and egui:
apps with no accessibility tree, which hypruse's background mode cannot
drive.

## How it works

`hypruse-sandbox up` asks your Hyprland to run a second Hyprland as an
ordinary window:

- The window goes on the special workspace `special:hypruse`, opened
  silently.
- The `render_unfocused` rule keeps it drawing while hidden.
- It starts with its own short runtime directory, `$XDG_RUNTIME_DIR/hus-<name>`,
  and its own D-Bus session bus.

hypruse, grim, wtype and hyprctl then target the sandbox through three
variables: `WAYLAND_DISPLAY`, `HYPRLAND_INSTANCE_SIGNATURE` and
`XDG_RUNTIME_DIR`.

Stable symlinks (`hypr/sandbox`, `wayland-sandbox`) keep those values the
same across restarts. This lets an MCP server start before its sandbox
exists.

No compositor plugin is needed, and nothing changes on your monitors.

| | |
|---|---|
| Isolated | cursor, keyboard focus, workspaces, windows, XWayland display, D-Bus session (only the accessibility bus can be activated on it), sound (see below) |
| Not isolated | the filesystem and your home directory; an app that is already running for you (a browser on the same profile) hands its new window to that instance, on your screen. Give such apps their own profile. |

### Sound

Each sandbox runs its own PipeWire, `pipewire-pulse` and WirePlumber with a
single null sink, so apps play at real-time speed and nothing reaches your
speakers. That sink matters: an app that finds no sound server at all does not
go quiet. Wine/Proton falls back to opening the sound card's ALSA device
directly, which takes the card from your PipeWire. Your sink disappears and
sound jumps to another output.

The sandbox's audio stack cannot touch hardware:
- its SPA plugin path holds no `alsa`, `bluez5` or `v4l2` plugin;
- WirePlumber runs the stock `policy` profile, which loads no device monitors;
- WirePlumber's state stays in the sandbox's runtime directory.

Apps in the sandbox also get an ALSA config (`ALSA_CONFIG_PATH`) that defines only
the PipeWire devices. A `hw:`/`plughw:` name fails to open, even if the sound
server is gone. `hypruse-sandbox status` warns if a sandbox process ever holds a
`/dev/snd` PCM device.

`up --audio` links your own PipeWire/Pulse sockets in instead, so you hear the app.

Proton games run inside a pressure-vessel container. The container maps the
sandbox's runtime directory to `/run/user/<uid>`, so it should find the
sandbox's own `pipewire-0` and `pulse/native` sockets there. This is not tested
with a Steam game yet: the live audio test covers plain Wine only.

## Use

```sh
hypruse-sandbox up [--size 1920x1080] [--audio]   # idempotent
hypruse-sandbox run ./my-game                    # any command, inside the sandbox
hypruse-sandbox run hypruse screenshot --out shot.png
eval "$(hypruse-sandbox env)"                     # or point a whole shell at it
hypruse-sandbox show / hide                       # watch it on your focused monitor
hypruse-sandbox status
hypruse-sandbox down                              # stops everything started in it
```

Every command takes `--name NAME` (1 to 4 of `a-z0-9`, default `main`).

## As an MCP server

```sh
claude mcp add --scope user hypruse-sandbox -- hypruse-sandbox mcp
```

Each MCP server process claims its own numbered sandbox. The sandbox:

- starts on the first tool call (a few seconds);
- goes down when the session ends;
- is never started at all for a session that does not use it.

The proxy prepends a short note to hypruse's server instructions. The note
tells the agent that it is in a sandbox and gives the sandbox's name. The
proxy also leaves out the two closing paragraphs of hypruse's guide that are
only true at a desk a human sits at (the cursor and focus are shared, and
actions run on the human's screen unless `background=true`), and the note
says instead that actions run on the sandbox's own screen.

Hyprland's `render_unfocused` caps a hidden window at
`misc:render_unfocused_fps` (15 by default). Run `hypruse-sandbox show`
for full speed while you watch.

While you have another special workspace open (a scratchpad, a stash of
minimized windows), the sandbox gets no frames at all: Hyprland counts every
window on a special workspace as drawn while any special workspace is shown,
so it stops feeding the hidden one. Its apps freeze and every screenshot
waits until you close that workspace; then it resumes at once. Seen with
Hyprland 0.56.2 and 0.57.1 as the parent.

## Another Hyprland build in the sandbox

`HUS_HYPR_BIN=DIR` runs the sandbox on another Hyprland than yours, to test
a release before you upgrade. DIR holds that build's `Hyprland` and
`hyprctl`, which must find their own libraries: set their RUNPATH (for
example with `patchelf --set-rpath`), not `LD_LIBRARY_PATH`, which every app
in the sandbox would inherit. `up` records DIR in the sandbox, so its apps,
the MCP server's hypruse and `run` get DIR first on `PATH`, and `status`
shows it.

```sh
HUS_HYPR_BIN=~/hypr-staging/bin hypruse-sandbox --name s57 up
hypruse-sandbox --name s57 run hyprctl version
```

## Requirements

- Hyprland 0.56+ (the sandbox config is written in Lua), with a hyprlang or
  a Lua config on your side. Tested with 0.56.2 and 0.57.1, as the sandbox
  and as the parent.
- A working GPU EGL stack: the nested compositor needs it, like any GL app.
- grim, wtype, dbus-daemon, hypruse.

## Tests

```sh
python3 -m pytest -q -p no:cacheprovider tests/test_sandbox.py   # unit, no desktop
python3 tests/live_check.py                                       # live: drives apps in a sandbox
python3 -I tests/audio/live_audio.py                              # live: sound isolation, Wine included
```
