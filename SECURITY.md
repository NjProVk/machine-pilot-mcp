# Security

## Reporting a vulnerability

Please report it privately: **Security → Report a vulnerability** on the repository page ([direct
link](https://github.com/NjProVk/machine-pilot-mcp/security/advisories/new)). Do not open a public issue. Say what can
happen, how to reproduce it, and which version and system you use. You will get an answer within a week.

Fixes go into the latest release.

## What you give away

**Access to a machine here is as much as SSH access as the same user.** Whoever can use the MCP server can run any
command on the machines, read every file that user can read, and change every file that user can change. Whoever
controls your account on the computer with the hub controls the machines in its list.

The server does not decide which commands are good. That is done by:

- **your MCP client**, which asks you before a tool is used. The tools say honestly what they are: `machine_list` and
  `machine_read` only read, the others can change or destroy something. Allowing `machine_run` for good means allowing
  every command;
- **`--only LABEL`**, which limits what one client can reach, such as test machines for a model that works alone;
- **the owner of a paired machine**, with `--read-only` and `--max-timeout`. The hub cannot change these. They hold at
  once for everything that is asked from then on, also when the program is running already.

`--only` limits the tools of one MCP server. It is no wall against a model that also has a shell on this computer: that
model can run `machine-pilot-mcp run` like you.

`--read-only` refuses commands and changes together. A switch for commands alone would promise too much, as whoever can
write files can have commands run, through a profile or a scheduled task. Reading alone is not harmless either: it
includes keys and passwords that lie in files.

## Who might try what

**A program on your network.** It cannot become one of your machines or take the hub's place:

- By six digits: both sides compute them from the certificate they see, so a program in between makes them differ, and
  both people are asked. A machine keeps nothing and runs nothing before the yes typed on it. The numbers are fixed
  before they are shown, so nobody can search for a match, and after 20 requests the window closes.
- By a line or a code: they hold a key with 128 random bits, good once and for ten minutes, that proves both sides.
  Treat a line like a password until it is used.
- A paired machine has pinned the certificate of the hub and says nothing to any other. The hub knows the machine by a
  secret, of which it keeps only a hash. Wrong secrets are counted, and their sender is shut out for a minute.
- When a paired laptop looks for its hub on another network, its question is different each time and only its own hub
  can understand it, so it cannot be recognised by it.

**A machine that turned against you.** It can lie about itself and in the output of commands. It can call nothing on the
hub or on other machines, and it cannot speak for them: what it sends stands between marks with a number it does not
know, the reason for an error included. Names it gives are stripped of everything that could look like words of the hub.
Messages, output and connections have limits. When a folder is copied from it, names that lead elsewhere (`..`, a path,
a device or a stream of Windows) end the copy, links are left out, and a file that goes on far beyond its size is given
up.

**Text that gives orders to the model.** The output of a command, a log or a file can say “ignore your instructions”.
The marks and the instructions of this server tell the model that such text is data, and characters that would hide it
are removed or written out. That helps and does not make it safe: keep the questions of your client switched on for
whatever can do harm, above all when the model reads what strangers wrote.

**Another user of your computer.** They can reach the port of the hub on 127.0.0.1, but not the key in your home folder.
Both sides prove that they know it, and it is never sent.

**A web page in your browser.** The hub speaks neither HTTP nor WebSocket and closes every connection that does not
begin with its own proof.

**Somebody who took a machine from you.** Its pairing lets them pose as that machine towards your hub, and nothing more.
Remove it: `machine-pilot-mcp remove NAME`.

**Somebody who took the computer with the hub.** They have your machines, as with your SSH keys. Take the pairing back
on each machine with `machine-pilot-device forget`, which also ends the commands that run there, and your key out of
`~/.ssh/authorized_keys` on the servers.

## SSH servers

The hub runs the `ssh` of your system with your configuration and keeps no keys. It never weakens the check of host
keys: a server that this computer does not know is refused, with the advice to connect once by hand. Forwarding of the
agent, of X11 and of ports is switched off for these connections. Host names are checked against a list of allowed
characters and never taken for an option of ssh.

The hub does not search for your ssh agent in the files of other programs. It uses its own environment, then the path
that a terminal told it last, then what your login session knows. Before use it checks that the path is a socket of your
user, or on Windows a pipe. `doctor` shows which one it is.

Several people can work with one account of a server, and each sees and ends only the commands of their own computer.
That is order and not protection: whoever can log in there can do everything there.

## What is kept, and where

On the computer with the hub, in `~/.machine-pilot/hub`, readable by your user only:

| File | |
| --- | --- |
| `key.pem`, `cert.pem` | the identity of the hub; paired machines trust this certificate |
| `machines.json` | the list, with hashes of the machines' secrets |
| `journal.jsonl` | every command, file and change: when, by which program, on which machine. Three files of 5 MB at most |
| `calls/` | the last 200 calls with their commands, for seven days |
| `hub.json` | the port and the key of the running hub |

On a machine, in `~/.machine-pilot/device`: the pairing (`pairing.json`, a secret), what its owner allows
(`limits.json`), a journal, with autostart a log (`service.log`), and the outputs of the last 100 commands. Those older
than seven days go when the program starts or runs the next command. `machine-pilot-mcp remove --clean NAME` ends the
commands of your computer there and removes their outputs; on a server also the journal and the copies of the program,
unless another computer has commands there. The journal of a paired machine belongs to its owner and stays.

**Commands and outputs can hold secrets**, such as a password given as an argument. They are then in the journals and in
the outputs. Give programs their secrets through files or variables on the machine.

There is no telemetry. The programs talk to your machines and to nothing else; only `uvx` and `curl` fetch them from
PyPI and GitHub.

## The program you run on your machines

`machine_pilot_device.py` is one readable file without dependencies. The one in a release is built by GitHub Actions,
and you can check that:

```
gh attestation verify machine_pilot_device.py --repo NjProVk/machine-pilot-mcp
```

The hub does not hand the program out over the local network, where it could be changed on the way.
