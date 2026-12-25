# Changelog

## 0.2.0

- **The screen of a machine.** `machine_screen` shows it, and `machine_control` uses its mouse and keyboard, over SSH as
  well as with the device program. It is off until you allow it for a machine with `machine-pilot-mcp screen`, and whoever
  sits there sees a sign with a button that ends it.
- `list` and `doctor` say how the screens stand, and `machine-pilot-device --screen` lets the owner of a machine set the
  limit.
- On Windows a connection over SSH and the program that the same user has started there get along with each other's files.
- On Windows a command over SSH finds the programs of the user, such as `python` and `winget`.
- `remove --clean` over SSH leaves the journal of a machine that is paired as well.
- `pair --line` gives the machine the name and the labels that were asked for.
- On macOS a change of the limits, and coming back after a sleep, reach the hub at once and not after a minute.
- A paired machine is connected at once when the computer it belongs to is where it was, and not after two seconds.
- After a stop on the screen of a machine an agent hears of it each time, until you allow the screen again.
- What you are told to run names the program as it is called on your computer, and there is a line for PowerShell.
- On some versions of Python a broken connection over SSH was not noticed while another program still held its pipes.
- A Mac is listed without the `.local` at the end of its name.
- The tools say which computers they are for, so that a model takes them for a server or a laptop instead of calling `ssh`
  by itself.

## 0.1.0

The first version.

- Eight tools for an AI model: list, run, follow, read, write, copy, label and add machines.
- Servers over `ssh` with nothing installed on them; PCs, laptops and phones through `machine-pilot-device`, paired by six
  digits, a line or a code, also over Bluetooth.
- Commands that survive a broken connection and never run twice.
- One background hub for all MCP clients and the terminal of a user.
- `doctor` for connections that do not work, `autostart` for the machines.
