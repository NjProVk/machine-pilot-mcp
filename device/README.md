# machine-pilot-device

The program that lets [machine-pilot-mcp](https://github.com/NjProVk/machine-pilot-mcp) on another computer work on this
machine. One file, no dependencies, Python 3.8 or newer: Windows, macOS, Linux, Android in Termux, iPhone and iPad in
iSH. It is on [PyPI](https://pypi.org/project/machine-pilot-device/), and the same file is with every
[release](https://github.com/NjProVk/machine-pilot-mcp/releases/latest).

**Pairing gives the other computer what an SSH key gives:** it can run commands here and read and change files, as the
user who started this program. Pair only with a computer that you trust. Its agents see this screen and use the mouse and
the keyboard only when its user has allowed that as well, and then a sign here says so, with a button that ends it.

On the other computer run `uvx machine-pilot-mcp pair`. Then, here:

```
uvx machine-pilot-device
```

or, with the Python that is there:

```
curl -fsSLO https://github.com/NjProVk/machine-pilot-mcp/releases/latest/download/machine_pilot_device.py
python3 machine_pilot_device.py
```

Both sides show six digits and ask. Say yes only if they are the same.

| Command | |
| --- | --- |
| `machine-pilot-device` | connect, or pair first when this machine is not paired yet |
| `machine-pilot-device pair mp1:...` | pair with a line from the other computer: over a VPN, or without a terminal |
| `machine-pilot-device code` | show a code to pair by |
| `machine-pilot-device autostart on` | start by itself from now on, when you log in or with the phone. `off` and `status` do what they say |
| `machine-pilot-device status` | what this machine is paired with and what it allows |
| `machine-pilot-device forget` | end the pairing and the commands that run |

| Option | |
| --- | --- |
| `--read-only` | refuse commands and changes: files are only read, keys and passwords included |
| `--full-access` | take that back |
| `--max-timeout SECONDS` | the longest that a command may run |
| `--screen off`, `look`, `control` | what agents may do with the screen here, when their user lets them: nothing, look at it, or also use the mouse and the keyboard. The last is the default, as whoever may run commands can get there anyway; with `--read-only` it is `off` |
| `--hub HOST[:PORT]` | where the other computer is, when it is not found by itself |
| `--name NAME` | what this machine calls itself |
| `--bluetooth ADDRESS` | pair over Bluetooth |

The limits stay until you change them here. The other computer cannot. Changes hold at once for all that is asked from
then on, also when the program is running.

- The program calls the other computer and opens no port. The connection is TLS, and the certificate of the paired
  computer is pinned.
- Each request is printed and kept in `~/.machine-pilot/device/journal.log`. Of what an agent types it says only how
  long it was, and pictures of the screen are kept nowhere.
- Commands that run go on when the connection breaks or this program ends.

How it is kept safe, and how to report a problem:
[SECURITY.md](https://github.com/NjProVk/machine-pilot-mcp/blob/main/SECURITY.md). MIT license.
