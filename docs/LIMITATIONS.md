# What was tested, and what does not work

## Tested

The tests run the real programs against each other on 127.0.0.1, more than 800 of them: breaks at every point of a
start, garbled and hostile messages from both sides, a hub that is killed, two hubs on one server, a private `sshd`.
Before the first release they were run on

| System | Server | Device program alone |
| --- | --- | --- |
| Windows 11 | Python 3.11, 3.15 | 3.8, 3.15 |
| Ubuntu 24.04, in WSL | Python 3.11, 3.13, 3.15 | 3.8, 3.15 |

And by hand, without any stand-in:

- the `ssh` of Windows (OpenSSH 9.5) and that of Git (9.9) to an OpenSSH server 9.6 on Ubuntu: commands, files and
  folders both ways;
- the same `ssh` of Windows to a laptop with Windows 11 and Microsoft's OpenSSH server 10.4, over Wi-Fi: commands, files,
  and a command that went on to its end while the connection was cut;
- the device program on that laptop, paired by six digits and by a line: commands in PowerShell and cmd, files of 6 MB
  both ways, 24 commands at once, the connection cut and the hub killed in the middle of a command, and autostart. The
  connection went through a tunnel of `ssh`;
- the screen of that laptop in both ways, over SSH and with the program: the steps of `machine_control` in a window made
  for it, a person who uses the mouse meanwhile, *Stop* on the sign, a question for administrator rights;
- the screen of a Linux system over `ssh` and with the program, on an X server that showed it to nobody. With several
  windows and a window manager only the parts were tried, and that manager was one of a few lines;
- a paired machine behind a line slowed down to 0.5 Mbit/s: 24 MB came in nine minutes, without a break;
- the questions in real terminals of Windows and Linux, with Ctrl+C at each of them;
- autostart as a user service of systemd: switched on, killed and back by itself with a command still running, switched
  off;
- the packages as they are published, started by `uvx` from an MCP client, in both editions of MCP that it may speak.

## Not tested on a real system

- **A real network between two computers**: broadcast and multicast, a firewall that asks, a Wi-Fi that keeps devices
  apart. The tests send these messages to 127.0.0.1.
- **macOS.** The code for it follows Apple's documents. The tests run there in CI only after the first publication.
- **Android in Termux, iPhone and iPad in iSH.** The program uses only what Python 3.8 has there, and the special cases
  of both are tested with stand-ins.
- **Bluetooth through the air.** The protocol was tested over a pair of sockets.
- **A Windows computer with an SSH server other than Microsoft's.** If that server ends what a session has started, a
  command ends with the connection.
- **Autostart on Windows after a restart.** The task was made, started the program, and was taken away again; the
  computer was not restarted in between.
- **Screens on macOS, and on Wayland with `grim`.** The code follows the documents of both. Its parts are tested with
  stand-ins, and nobody has seen a real picture from it.
- **Screens of Linux desktops as people have them**, with GNOME, KDE or Xfce on X11.
- **A locked screen, several monitors, and scaled ones on Windows.** Tested with stand-ins only, as is a computer at which
  another user, or nobody, is signed in.

## Commands

- **Nothing can be typed into a command**, and it has no terminal. `sudo` works where it needs no password (`sudo -n`).
  Programs that draw on the whole screen do not work.
- On Windows a command is for PowerShell. For `cmd` write `cmd /c "..."`.
- A command has at most 100,000 bytes. A longer script goes into a file with `machine_write` first.
- A command gets the environment of the device program. On a server that is the one of a login without a terminal: tools
  that are set up only in `~/.bashrc` for interactive shells are missing there. `bash -lc "..."` helps.
- `machine_job` with `stop` ends everything that a command started, except for what has left its process group on Linux
  and macOS on purpose, such as a service.
- On a line that is very slow or keeps breaking, an answer can come too late: the tool says that the machine is there
  and did not answer. A command goes on all the same, under its number.
- Of a long output the first 1 MiB and the last 2 MiB are kept. Write what you need in full into a file.
- **On a full disk no command starts.** It needs about 100 KB in the home folder of the machine, for its output and the
  note how it ended. The answer then says that no space is left: make some by hand, over `ssh`. A command that fills the
  disk itself still tells its exit code and its last words.
- `--read-only` and `--max-timeout` on a machine hold for what is asked from then on. A command that runs already goes
  on; `machine-pilot-device forget` ends it.
- After a restart of a machine a command that ran is `lost`: nobody saw how it ended.
- The clock of `stop_after` stands still while a laptop sleeps, on some systems.

## Screens

- **Somebody has to be signed in at the screen**, on Windows also after a restart. A session of Remote Desktop that was
  closed without signing out has no picture, and neither has a locked screen.
- A server without a desktop has nothing to show. Commands are the way there.
- On Windows, what comes over SSH needs the Task Scheduler to reach the screen, and the person at the screen has to be the
  user who logs in over SSH.
- Windows of programs that run as administrator are seen, but clicks and keys do not reach them. The questions for
  administrator rights are not even seen; the person there has to answer them.
- Windows that keep themselves out of pictures, as some players and password managers do, are black in them or missing.
- Pictures come one by one. This is no video, and no sound comes along.
- Buttons and fields are not known by name, as they are to
  [desktop-pilot-mcp](https://github.com/NjProVk/desktop-pilot-mcp) on its own computer. A model has to find them in the
  picture.
- Text goes through the keyboard. A program that reads single keys, such as a game or another remote desktop, may not
  understand letters that its layout does not have.
- On Linux with X11 a letter that no key has gets an unused key for a while. The sign is in the pictures there, and on
  macOS. Wayland lets no program use the mouse and the keyboard for others.
- On macOS a window can be brought to the front, but not be minimized or made larger. macOS asks for the permissions in
  the name of the program in which this one runs, such as a terminal.
- iPhones, iPads and Android phones show no screen.

## Files

- A file that is replaced keeps its owner, its rights and, on Windows, its access list. Extended attributes and access
  lists of Linux and macOS are not carried over.
- A name that is not UTF-8 is shown in a list and cannot be read, written or copied.
- Where a file cannot be replaced in one step, its content is written over: when it has several names (hard links),
  another owner, stands on a mount of its own (a file in a Docker container), or lies in a folder where nothing can be
  made. A power cut in just that moment, or an end of the program by force, can leave half of it. If the disk fails, the
  answer says so and names the place where the whole new content is.
- Copies leave out links, sockets, devices and files whose name is not UTF-8, and do not keep times or owners.
- A copy has what the file held at one moment. Of a file that somebody rewrites slowly in its place that can be half of
  the new version, as for every program that reads it just then.
- A copy ends when the hub ends. What had been copied is there; start it again with `overwrite`.
- Everything passes through the computer with the hub, so between two servers far away a copy is as slow as your own
  line.

## Servers over SSH

- The server needs Python 3.8 or newer. Red Hat Enterprise Linux 8 has an older one by default:
  `sudo dnf install python3.12`.
- Logging in must work without a question: a key without a passphrase, a key in an agent, or a certificate. Passwords
  and codes are not asked for.
- The host key must be known. Connect once by hand before you add a server.
- The `ssh` that comes with Windows sends about 11 MB a second at most, and keeps a processor core busy at that. While
  the computer is busy with something else it is slower still. The `ssh` of Git is several times faster:
  `machine-pilot-mcp config ssh "C:\Program Files\Git\usr\bin\ssh.exe"`. It does not find the agent of Windows, so it is
  for keys without a passphrase.
- A server that ends everything of a user at logout (`KillUserProcesses=yes` in the `logind.conf` of systemd, which few
  distributions have) also ends commands when the connection is closed. They are then `lost`.
- Accounts that are tied to one command (`ForceCommand`, `command=` in `authorized_keys`), and devices without a common
  shell such as routers, do not work.
- When the hub is started by an MCP client, it finds your ssh agent only in the ways that
  [Security](../SECURITY.md#ssh-servers) names. `machine-pilot-mcp doctor` shows which one it found.

## Paired machines

- The six digits need both machines in one network that passes broadcasts or multicasts. Otherwise name the address with
  `--hub`, or use a line or a code.
- A machine finds its hub again when addresses change inside one network. In another network it needs a VPN, and the
  address from the time of the pairing.
- iOS stops iSH as soon as another app is in front. The machine is then gone and comes back when iSH is opened.
- Android may stop Termux to save power. Switch battery optimisation off for it.
- Bluetooth works between Windows and Linux only, since Python on macOS and phones has no sockets for it. It is slow:
  fit for commands, not for large files.

## The hub

- It is one for each user of a computer. Windows and WSL are two computers in this sense, with two lists.
- It runs while a program uses it and ten minutes longer. Machines wait for it and connect again by themselves.
- Several people cannot share a list.
