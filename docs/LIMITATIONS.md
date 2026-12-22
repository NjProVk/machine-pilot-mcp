# What was tested, and what does not work

## Tested

TESTED

## Not tested on a real system

- **A real network between two computers**: broadcast and multicast, a firewall that asks, a Wi-Fi that keeps devices apart. The
  tests send these messages to 127.0.0.1.
- **macOS.** The code for it follows Apple's documents. The tests run there in CI only after the first publication.
- **Android in Termux, iPhone and iPad in iSH.** The program uses only what Python 3.8 has there, and the special cases of both
  are tested with stand-ins.
- **Bluetooth through the air.** The protocol was tested over a pair of sockets.
- **The task of the Windows Task Scheduler.** Windows has checked its syntax; it was not run after a restart of the computer.

## Commands

- **Nothing can be typed into a command**, and it has no terminal. `sudo` works where it needs no password (`sudo -n`).
  Programs that draw on the whole screen do not work.
- On Windows a command is for PowerShell. For `cmd` write `cmd /c "..."`.
- A command has at most 100,000 bytes. A longer script goes into a file with `machine_write` first.
- A command gets the environment of the device program. On a server that is the one of a login without a terminal: tools that
  are set up only in `~/.bashrc` for interactive shells are missing there. `bash -lc "..."` helps.
- `machine_job` with `stop` ends everything that a command started, except for what has left its process group on Linux and
  macOS on purpose, such as a service.
- Of a long output the first 1 MiB and the last 2 MiB are kept. Write what you need in full into a file.
- After a restart of a machine a command that ran is `lost`: nobody saw how it ended.
- The clock of `stop_after` stands still while a laptop sleeps, on some systems.

## Files

- A file that is replaced keeps its owner, its rights and, on Windows, its access list. Extended attributes and access lists
  of Linux and macOS are not carried over.
- Where a file cannot be replaced in one step, its content is written over: when it has several names (hard links), another
  owner, stands on a mount of its own (a file in a Docker container), or lies in a folder where nothing can be made. A power
  cut in just that moment can leave half of it.
- Copies leave out links, sockets and devices, and do not keep times or owners.
- A file that grows while it is copied is copied as far as it went.
- A copy ends when the hub ends. What had been copied is there; start it again with `overwrite`.
- Everything passes through the computer with the hub, so between two servers far away a copy is as slow as your own line.

## Servers over SSH

- The server needs Python 3.8 or newer. Red Hat Enterprise Linux 8 has an older one by default: `sudo dnf install python3.12`.
- Logging in must work without a question: a key without a passphrase, a key in an agent, or a certificate. Passwords and codes
  are not asked for.
- The host key must be known. Connect once by hand before you add a server.
- Accounts that are tied to one command (`ForceCommand`, `command=` in `authorized_keys`), and devices without a common shell
  such as routers, do not work.
- When the hub is started by an MCP client, it finds your ssh agent only in the ways that [Security](../SECURITY.md#ssh-servers)
  names. `machine-pilot-mcp doctor` shows which one it found.

## Paired machines

- The six digits need both machines in one network that passes broadcasts or multicasts. Otherwise name the address with `--hub`,
  or use a line or a code.
- A machine finds its hub again when addresses change inside one network. In another network it needs a VPN, and the address
  from the time of the pairing.
- iOS stops iSH as soon as another app is in front. The machine is then gone and comes back when iSH is opened.
- Android may stop Termux to save power. Switch battery optimisation off for it.
- Bluetooth works between Windows and Linux only, since Python on macOS and phones has no sockets for it. It is slow: fit for
  commands, not for large files.

## The hub

- It is one for each user of a computer. Windows and WSL are two computers in this sense, with two lists.
- It runs while a program uses it and ten minutes longer. Machines wait for it and connect again by themselves.
- Several people cannot share a list.
