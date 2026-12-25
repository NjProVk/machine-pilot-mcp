# machine-pilot — your other computers for an AI model (MCP)

[![PyPI](https://img.shields.io/pypi/v/machine-pilot-mcp?label=PyPI)](https://pypi.org/project/machine-pilot-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/machine-pilot-mcp?label=Python)](https://pypi.org/project/machine-pilot-mcp/)
[![Tests](https://github.com/NjProVk/machine-pilot-mcp/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/NjProVk/machine-pilot-mcp/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue)](https://github.com/NjProVk/machine-pilot-mcp/blob/main/LICENSE)

An MCP server through which an AI model works on your servers, PCs, laptops and phones: it runs commands, follows long
jobs, and reads, changes and copies files, on one machine or on a whole group at once. Where you allow it, it also sees
the screen of a machine and uses its mouse and keyboard.

**What you give away.** On every machine you add, the model can do what you can do there yourself. That is as much as an
SSH key gives. So let your MCP client ask you before commands run, and read
[Security](https://github.com/NjProVk/machine-pilot-mcp/blob/main/SECURITY.md) before you add a machine that matters.

- **Servers need no installation.** Whatever you reach with `ssh` is added with one command.
- **PCs, laptops and phones** run one small program without dependencies. It calls your computer and opens no port. Two
  people, or one at both screens, compare six digits and say yes on both sides.
- **A broken connection neither loses a command nor runs it twice.** Commands belong to the machine: they go on, and
  their output waits there.
- **Screens are off until you allow them**, for each machine by itself. Whoever sits there sees a sign with a button
  that ends it.
- **One list of machines** for all your MCP clients and for the terminal.
- No cloud, no account, no telemetry. Connections go to your machines and nowhere else.

```
MCP client ─► machine-pilot-mcp ─┐             ┌─ ssh ─► a server
MCP client ─► machine-pilot-mcp ─┼─► the hub, ─┤         (nothing is installed)
terminal   ─► machine-pilot-mcp ─┘  one a user └─ TLS ◄─ a PC, laptop or phone
                                                         (it calls, and opens no port)
```

## What it looks like

> Which web servers still run the old version? Bring them up to date, one after the other.

![An agent asks three web servers for their version in one call, updates the two that run the old one, one after the other, and looks at all three again](https://raw.githubusercontent.com/NjProVk/machine-pilot-mcp/main/docs/media/group.webp)

Its first call, and what comes back:

```
machine_run(command="myapp --version", on=["label:web"])

j1 on 3 machines

web1, web3 · exit 0 · 0.8 s
[output 9c27db]
myapp 2.4.1
[end 9c27db]

web2 · exit 0 · 0.7 s
[output 9c27db]
myapp 2.5.0
[end 9c27db]
```

Equal answers are given once, and of a long output the beginning and the end are shown with a note on how to read the
rest. What stands between the two marks came from a machine. The number in them is new in every answer, so a machine
cannot make its own text look like another machine or like this server.

## Quick start

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). It brings the right Python along, and its `uvx`
takes the program from [PyPI](https://pypi.org/project/machine-pilot-mcp/) and starts it, so there is nothing to install
first. Whoever wants it installed runs `uv tool install machine-pilot-mcp` or `pipx install machine-pilot-mcp` and leaves
out `uvx` from then on.

### 1. Connect your MCP client

**Claude Code**

```
claude mcp add --scope user machine-pilot -- uvx machine-pilot-mcp
```

**Codex CLI**

```
codex mcp add machine-pilot -- uvx machine-pilot-mcp
```

**Claude Desktop, Cursor and others** with an `mcpServers` section in a JSON file. In VS Code the same entry goes into
`mcp.json` under `servers`:

```json
{
  "mcpServers": {
    "machine-pilot": {
      "command": "uvx",
      "args": ["machine-pilot-mcp"]
    }
  }
}
```

If the client does not find `uvx`, write its full path there: `which uvx` tells it, or `where uvx` on Windows.

### 2. Add machines

**A server that you reach with `ssh`:**

```
uvx machine-pilot-mcp add maria@web1.example.com --label web
```

Your own keys, `~/.ssh/config`, jump hosts and known hosts are used. You must be able to log in without typing a
password, and the server needs Python 3.8 or newer, which most have.

**A PC or a laptop on your network:**

```
uvx machine-pilot-mcp pair
```

This shows what to run on the other machine: `uvx machine-pilot-device`, or one file with the Python that is there
already. Both sides then show six digits and ask.

![Two terminals side by side: one command on each computer, the same six digits on both, a yes on both, and then a command typed on the first runs on the laptop](https://raw.githubusercontent.com/NjProVk/machine-pilot-mcp/main/docs/media/pair.webp)

For a phone, a machine on another network, or one without a screen, see [the other ways](#other-machines).

You can also just ask the model to add a machine. It cannot do that alone: you are asked in the client, or in a terminal
with `machine-pilot-mcp approve`.

### 3. Ask

- “Which of my servers have less than 10 % of disk left?”
- “Copy the nginx configuration of web1 to the other web servers, test it there, and reload them one by one.”
- “Run the tests on the Windows laptop too and tell me what differs.”

## Tools

| Tool | What it does |
| --- | --- |
| `machine_list` | the machines: name, system, shell, user, labels, and whether each is connected |
| `machine_run` | runs a command on machines, at once or `one_by_one` up to the first failure. After `wait` seconds (50) it answers with a number, and the command goes on |
| `machine_job` | reads the output of a command, waits for its end, or stops it with everything it started |
| `machine_read` | reads lines of a text file, or lists a folder, on several machines at once |
| `machine_write` | writes a file, or changes places in it that must be there exactly once |
| `machine_copy` | copies a file or a folder from one machine to others |
| `machine_screen` | a picture of the screen of one machine, of a window or of a part of it |
| `machine_control` | clicks, drags, scrolls, types and presses keys there, several steps at once, and shows the screen afterwards |
| `machine_label` | names groups: `label:web`, `label:web+prod` |
| `machine_add` | asks you to add a machine, also one whose code the model sees on a screenshot |

Machines are named by their name, by a label, or with `all`. A command starts only when all the machines it is for can
be reached, so a group is not left half done because one of them is off.

All ten take about 2,100 tokens of each request.
[docs/TOOLS.md](https://github.com/NjProVk/machine-pilot-mcp/blob/main/docs/TOOLS.md) describes them in full.

## Other machines

| Machine | How it is added |
| --- | --- |
| Server with SSH | `machine-pilot-mcp add user@host`. Nothing is installed; one folder, `~/.machine-pilot`, appears there |
| PC or laptop with [uv](https://docs.astral.sh/uv/) or pipx | `uvx machine-pilot-device` or `pipx run machine-pilot-device` |
| Linux or macOS with Python | `curl -fsSLO https://github.com/NjProVk/machine-pilot-mcp/releases/latest/download/machine_pilot_device.py && python3 machine_pilot_device.py` |
| Windows without Python | install uv in PowerShell with `irm https://astral.sh/uv/install.ps1 \| iex`, open a new window, then `uvx machine-pilot-device` |
| Android in [Termux](https://termux.dev) | `pkg install python`, then as on Linux |
| iPhone or iPad in [iSH](https://ish.app) | `apk add python3 curl`, then as on Linux with `--hub ADDRESS`. It works while iSH is on the screen |
| Another network, a VPN, no terminal | `machine-pilot-mcp pair --line` prints a line that is good for one machine and ten minutes: `machine-pilot-device pair mp1:...` |
| You sit at the other machine | `machine-pilot-device code` shows a code there. Type it here, `machine-pilot-mcp pair --code MP-...`, or give the model a screenshot of it |
| No network at all | Bluetooth between Windows and Linux computers, after `machine-pilot-mcp config bluetooth on`. It is off by default |

On the machine itself:

| Command | |
| --- | --- |
| `machine-pilot-device autostart on` | start by itself from now on: when you log in (systemd, launchd, Task Scheduler) or with the phone (Termux:Boot). On Linux also before anybody logs in, if you wish |
| `machine-pilot-device --read-only` | from now on files are only read: no commands, no changes. `--full-access` takes that back |
| `machine-pilot-device --max-timeout 600` | no command may run longer than ten minutes |
| `machine-pilot-device --screen look` | agents may look at this screen when their user allows it, and not use the mouse and the keyboard. `off`: neither. `control`: both, as it is by default |
| `machine-pilot-device status` | what it is paired with and what it allows |
| `machine-pilot-device forget` | end the pairing from this side, and the commands that run |

Only the owner of a machine can change these limits, not the computer that it is paired with. They hold at once for all
that is asked from then on, also when the program is running already. Each request is printed there and kept in a
journal.

## Screens

An agent sees the screen of a machine only after you have said so in a terminal:

```
uvx machine-pilot-mcp screen laptop look       # it may look
uvx machine-pilot-mcp screen laptop control    # and use the mouse and the keyboard
uvx machine-pilot-mcp screen laptop off
```

No tool can change that, and neither can the other machine. It works for paired machines as well as for those that are
reached over `ssh`, and it needs nothing there beyond the Python that commands need, too.

![An agent sees the screen of a laptop and presses a button there; when the person at the laptop moves the mouse its typing ends, and when they press Stop it sees nothing any more](https://raw.githubusercontent.com/NjProVk/machine-pilot-mcp/main/docs/media/screen.webp)

**Whoever sits there comes first.** While an agent looks or acts, a sign on that screen says so and whose agent it is.
Its button *Stop*, or Ctrl+Alt+End on Windows, ends that at once, and then only you can allow it again. When the person
uses the mouse or the keyboard, the agent's steps stop, and the agent is told why.

**What it can do** depends on the system. Somebody has to be signed in at the screen; a locked one shows nothing.

| System | |
| --- | --- |
| Windows 10 and 11 | seen and used. Not the questions for administrator rights, and no windows of programs that run as administrator. Tried on Windows 11 |
| Linux with X11 | seen and used. Tried on an X server without a desktop such as GNOME or KDE |
| Linux with Wayland | only seen, and only where `grim` is installed and works, as on Sway and Hyprland. Not tried on a real one yet |
| macOS | seen and used, after macOS has asked its user. Not tried on a real one yet |

Pictures go to your MCP client and are kept on neither computer. The journal has each look and each step, and of what
was typed only how long it was. More in
[Security](https://github.com/NjProVk/machine-pilot-mcp/blob/main/SECURITY.md#screens).

## In Workroom Agent

[Workroom Agent](https://github.com/NjProVk/workroom-agent), a desktop app for AI agents by the same author, brings this
server along and has a tab for your machines, *Settings → Devices*. A computer is added there by the same six digits, a
phone by a QR code. Each call shows a card with the exact machines and waits for your yes, until you allow more, and
what the agent sees of a screen stands in its answer.

![An invoice program on a laptop does not open: the agent looks at its screen, starts the stopped database with a command and presses Retry there](https://raw.githubusercontent.com/NjProVk/workroom-agent/main/docs/media/devices.webp)

The list of machines is the one that your other MCP clients and the terminal have.

## Options of the server

Written after `machine-pilot-mcp` in the configuration of the client:

- `--only LABEL`: this client sees the machines with that label and no others, and cannot add or label any.
- `--local-files FOLDER`: `machine_copy` may then copy between machines and this one folder of the computer you sit at,
  which it calls `local`. Without the option no file of this computer is touched.

## In a terminal

`uvx machine-pilot-mcp` followed by:

| Command | |
| --- | --- |
| `add`, `pair`, `approve` | add machines |
| `list`, `rename`, `label`, `remove` | the list. `remove --clean` also ends your commands on the machine and removes what they left |
| `off NAME`, `on NAME` | a machine that is off stays in the list, and nothing is done on it, whoever asks |
| `screen NAME look` | lets agents see the screen of a machine; `control` also its mouse and keyboard, `off` neither. Without the last word it says how that stands |
| `run web1,web2 uptime` | run a command yourself; with one machine you see the output as it comes |
| `log` | what was done on the machines, and by which program |
| `doctor` | checks the port, the firewall, ssh and its keys, every machine and the screens that you have allowed, and says what to do |
| `config`, `status`, `stop` | settings, state, and the end of the background process |

Settings: `port` (47900), `listen` (one address of this computer instead of all), `name` (what it calls itself), `ssh`
(another ssh program), `bluetooth` and `bluetooth_channel`.

## When something does not connect

`machine-pilot-mcp doctor` finds most reasons. The usual ones:

- **Windows Firewall.** Windows asks once whether Python may be reached. After a no, or on a network that is marked as
  public, machines do not get through. `doctor` prints the command that repairs it.
- **Guest networks** often keep devices apart. Use a VPN such as Tailscale, with `pair --line`.
- **Keys with a passphrase.** MCP clients start programs without the variables of your terminal, so the hub may not know
  your ssh agent. Run any `machine-pilot-mcp` command once in a terminal: it tells the hub where the agent is.

## When to take something else

- **One server, now and then:** a client with a shell can run `ssh` itself.
- **Hundreds of servers in a described state:** Ansible and the like. This is for asking and doing, not for keeping.
- **To work at the screen of another computer yourself:** a remote desktop. This is for agents, which look at one
  picture after the other.
- **An agent for the computer you sit at:** [desktop-pilot-mcp](https://github.com/NjProVk/desktop-pilot-mcp), which also
  knows buttons and fields by their names. The words for screens are the same here and there.
- **Programs that ask questions**, such as `sudo` with a password or `vim`: nothing can be typed into a command here.
- **Machines in different networks without SSH or a VPN:** there is no relay server.

## How it works

The first program that needs it starts the **hub**, a background process of your user that ends ten minutes after the
last one has gone. It alone keeps the list and the connections; MCP servers and terminals talk to it on 127.0.0.1 with a
key that only your user can read.

A **server** gets the device program through the ssh connection itself and runs it with its own Python. A **paired
machine** calls the hub over TLS and has pinned its certificate; port 47900 is open only while machines are paired this
way or being added. If only servers are in the list, no port is ever opened. Both speak the same small protocol,
described in [docs/PROTOCOL.md](https://github.com/NjProVk/machine-pilot-mcp/blob/main/docs/PROTOCOL.md) well enough to
write another implementation.

Every command becomes a **job** under a number that the hub has written down before. The machine starts a number once
and keeps the output in files, so whoever lost the connection asks again and reads on.

For a **screen** the device program starts a helper in the session of the person who is signed in. On Windows a program
that `ssh` has started is in another session and sees nothing, so there the Task Scheduler starts the helper. It ends
with the connection, or when nobody has needed it for ten minutes.

## Documents

- [Tools](https://github.com/NjProVk/machine-pilot-mcp/blob/main/docs/TOOLS.md): arguments, answers and limits of each
  tool
- [Security](https://github.com/NjProVk/machine-pilot-mcp/blob/main/SECURITY.md): who can do what, what is kept where,
  how to report a problem
- [Limitations](https://github.com/NjProVk/machine-pilot-mcp/blob/main/docs/LIMITATIONS.md): what was tested and how,
  and what does not work
- [Protocol](https://github.com/NjProVk/machine-pilot-mcp/blob/main/docs/PROTOCOL.md) between the hub and a machine
- [Changelog](https://github.com/NjProVk/machine-pilot-mcp/blob/main/CHANGELOG.md)

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

The tests use the real programs on 127.0.0.1 and folders of their own: no test reaches your network, your list of
machines or your settings. With `sshd` installed (Linux) they also run a private one.

```
device/machine_pilot_device.py   the program on the machines: one file, Python 3.8 or newer, no dependencies
src/machine_pilot/
  server.py                      the MCP server and its tools
  render.py                      answers as text
  cli.py, doctor.py, guide.py    the terminal
  client.py                      finds the hub, starts it, comes back to it
  hub/                           machines, pairing, ssh, commands, files, copies
```

MIT license.
