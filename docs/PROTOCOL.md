# The protocol between a hub and a machine

The **hub** is the process that `machine-pilot-mcp` keeps running for its user. A **machine** is any computer the hub
works on. On the machine runs the **device program**, `machine_pilot_device.py`. This document is enough to write
another device program, or another hub.

- [Messages](#messages)
- [The connection](#the-connection)
- [Saying hello](#saying-hello)
- [What a hub asks](#what-a-hub-asks)
- [What a hub tells](#what-a-hub-tells)
- [Pairing](#pairing)
- [Over SSH](#over-ssh)
- [Finding each other](#finding-each-other)
- [Errors](#errors)
- [Times and limits](#times-and-limits)

Numbers are big-endian where bytes are meant. `||` joins bytes. Hexadecimal text is lower-case.

## Messages

[JSON-RPC 2.0](https://www.jsonrpc.org/specification), one object a line, in UTF-8, each line ended by `\n`. A line has
at most 4 MiB. There are no batches.

Both sides may send requests, and each side numbers its own. Answers come in any order. `params` is always an object and
may be left out when it would be empty. A receiver ignores the fields and the notifications it does not know, and
answers a request it does not know with the error `-32601`.

A line that is not such an object ends the connection. The machine then comes back by itself. `NaN`, `Infinity`, numbers
that no double can hold and integers of more than 20 digits are not taken either.

## The connection

A paired machine always calls the hub, never the other way round, so it opens no port. The hub listens on TCP port 47900
unless its user chose another. Servers are the exception: the hub reaches them [over SSH](#over-ssh).

Everything is inside TLS 1.2 or newer. The hub's certificate is its own, signed by nobody else. Its **fingerprint** is
the SHA-256 of the certificate in DER form. A paired machine keeps the fingerprint and closes a connection that shows
another one before it says anything.

The same bytes can go over a Bluetooth RFCOMM link instead of TCP, channel 22 unless chosen otherwise. Everything here
holds there too, TLS included.

## Saying hello

The first message of a paired machine:

```json
{"jsonrpc": "2.0", "id": 1, "method": "hello", "params": {
  "protocols": [1], "id": "m-3f9a1c2b", "secret": "...",
  "machine": {"name": "laptop", "hostname": "laptop", "os": "Linux", "system": "Ubuntu 24.04.1 LTS", "user": "maria",
              "home": "/home/maria", "shell": "bash", "encoding": "utf-8", "file_encoding": "utf-8",
              "program": "0.1.0", "python": "3.12.3"},
  "allows": ["read", "write", "run"], "max_timeout": 0, "screen": "control"}}
```

| Field | Meaning |
| --- | --- |
| `protocols` | the versions of this protocol that the machine speaks |
| `id`, `secret` | what the hub gave it when they were paired |
| `machine.name` | what the machine calls itself; the hub may know it by another name |
| `machine.os` | `Windows`, `Linux`, `macOS`, `Android` or `iOS (iSH)` |
| `machine.shell` | what runs commands: `bash`, `sh`, `powershell` or `pwsh` |
| `machine.encoding` | how to read output that is not valid UTF-8, a name such as `cp866` |
| `machine.file_encoding` | the same for text files, such as `cp1251` |
| `allows` | what the owner of the machine permits: `read` files, `write` them, `run` commands. A machine permits all three or only `read`, as whoever may do one of the other two can get to the last one |
| `max_timeout` | the longest a command may run there, in seconds; 0 for no limit |
| `screen` | what the owner permits with the screen: `off`, `look`, or `control` for the mouse and the keyboard as well. A program that does not know [the screen](#the-screen) leaves this out |

The hub answers with the version it chose, `{"protocol": 1}`, and from then on asks. It refuses with `1001`, `1002` or
`1003` from the [errors](#errors). After `1001` and `1002` the machine erases its pairing: the pinned hub itself said
that it does not know this machine.

The hub keeps the SHA-256 of the secret, not the secret.

## What a hub asks

A hub begins the id of everything it starts with its **mark**, 4 to 32 characters of `a-z` and `0-9`: `job-MARK-...` for
a command, `write-MARK-...` and `copy-MARK-...` for a file. Two hubs may log in to one account of a server, and the mark
is how [`clean`](#clean) tells what is whose. A hub that machines are paired with takes the first eight digits of its
fingerprint: when the pairing ends, a machine knows by them which jobs end with it.

A machine answers `1002` to any request but `ping` when its owner has ended the pairing there, and then closes the
connection.

### `ping`

Answered with `{}` at once, whatever else is going on. The hub sends it every 20 seconds.

### `job/start`

Every command is a job.

| Parameter | Meaning |
| --- | --- |
| `id` | the job's name, chosen by the hub: 8 to 64 characters of `a-z`, `0-9` and `-`, not starting with `-` |
| `command` | the command, for the shell named in `hello`; at most 100,000 bytes |
| `cwd` | the folder it starts in; the user's home folder when empty. `~` is understood |
| `stop_after` | seconds after which it is ended, 3600 by default; 0 for no limit |

The answer is the [state](#the-state-of-a-job) of the job and `new`: whether this request started it.

**An id is started once.** When the id is known already, nothing starts, and the answer has `"new": false`. A hub that
lost the connection before the answer came sends the same request again and learns what became of the first one. This
holds also when the device program was started anew in between, and when two copies of it are asked at the same time.
A start for which the machine has no room on its disk is answered with an error (`-32603`), and the id stays free.

A job belongs to the machine, not to the connection. It goes on when the connection breaks, when the hub ends, and when
the device program ends.

Its standard input is closed. Standard output and standard error are kept together, in the order they were written.

### `job/read`

| Parameter | Meaning |
| --- | --- |
| `id` | the job |
| `offset` | the first byte wanted, 0 by default. A negative number counts from the end of what is there |
| `limit` | how many bytes at most, 65536 by default, 1 MiB at most |
| `wait` | seconds to wait when there is nothing to say yet, 0 by default, 60 at most |
| `until` | what the wait is for: `output` (something past `offset`, or the end; the default) or `end` |

The answer is the state of the job and

| Field | Meaning |
| --- | --- |
| `data` | the output from `offset` on, in base64 |
| `offset` | where `data` begins |
| `next` | the offset to go on from |
| `skipped` | how many bytes between the `offset` asked for and this one were dropped |

Of a long output only the beginning and the end are kept (here the first 1 MiB and the last 1.5 to 2 MiB). `data` never
joins the two sides of the gap: it stops before it, and the next read says in `skipped` how much is missing.

### `job/stop`

Ends the command and everything it started, waits for that, and answers with the state. For a job that has ended already
it changes nothing, except that processes it left in the background are ended.

### `job/list`

`{"jobs": [...]}`, the newest first: the state of each job with its `command` and the time it was `created` (Unix time).
A finished job is kept for seven days, and no more than 100 of them.

### `file/read`

A part of a file, or of the list of what is in a folder.

| Parameter | Meaning |
| --- | --- |
| `path` | the file or the folder. A path that does not say where it begins starts in the home folder; `~` is understood |
| `offset` | the first byte wanted, or the first entry of a folder; 0 by default. A negative number counts from the end |
| `limit` | how many bytes at most, 65536 by default, 1 MiB at most. Of a folder: how many entries, 2000 at most |
| `line` | instead of `offset`, the line to begin with, or the entry of a folder: 1 is the first one, -1 the last |
| `digest` | `true` to get the `sha256` too |
| `steady` | `true` to get what was there as a whole at one moment. The machine reads until two looks in a row have seen the same |
| `after` | of a folder: what `next` said on the page before. A page by name misses nothing when files come and go meanwhile |

The answer has the `path` in full, `modified` (Unix time) and `kind`.

`mode` has the rights of a file or a folder as a number, except on Windows.

With `"kind": "file"`: `size` in bytes, `offset` and `data`, the bytes from there in base64. An answer to `line` has the
number of that `line` and how many `lines` there are; a program need not count the lines of a file over 64 MiB and then
gives `null`. `sha256` is empty for such a file. `steady`, if it was asked for, is `false` when the file changed at
every look. To read a whole file, ask until an answer has fewer bytes than the limit: some files do not tell their size.

Lines are also found in a file that begins with the mark of UTF-16. The answer to `line` then has UTF-8 in `data`, and
`offset` counts in that.

With `"kind": "folder"`: `size` is the number of entries, `offset` the first one given, `next` a text for the page that
follows if there is one, and `entries` a list of objects sorted by name:

| Field | Meaning |
| --- | --- |
| `name` | without the path |
| `kind` | `file`, `folder`, `link` or `other`. A name that is not text also makes an entry `other` |
| `size`, `modified` | of a file its bytes; Unix time |
| `mode` | of a folder, as above |

A link in a path is followed. A pipe or a device is not read. On Windows a path to another computer (`\\server\share`)
is refused with `-32602`, here and in the requests that follow: only to look would already hand that computer the user's
login.

### `file/digest`

The SHA-256 of the first `size` bytes of the file `path`. The answer has the `sha256` and the `size`, which is smaller
when the file is shorter by now. Whoever has read a file in many pieces learns by it whether the file ever had all of
them at one moment, or was replaced or rewritten in between.

### `file/write`

A file is written in pieces, one request each, and appears when it is whole. The machine keeps the pieces beside the
file, or among its own files where nothing can be made beside it.

| Parameter | Meaning |
| --- | --- |
| `id` | chosen by the hub for this file, like the id of a job |
| `path` | the file. Folders that are missing are made. A link is followed |
| `offset` | where the piece begins; the first one at 0, each next one where the last one ended |
| `data` | the piece in base64 |
| `last` | `true` with the last piece |
| `sha256` | with the last piece, of the whole file |
| `if_sha256` | with the last piece: replace the file only when it still has this digest, else refuse with `2006` |
| `overwrite` | `false` to refuse with `2005` when there is a file already |
| `mode` | the rights of a new file as a number, less what the user's umask forbids. A file that is replaced keeps its rights and its owner |

The answer to the last piece has the `path` with links followed, the `size` and the `result`: `created`, `replaced` or
`same`, when the file had this content already. So the last piece may be sent again after a broken connection, or when
the hub did not wait for its answer, and any other piece may too. A machine that does not have the pieces before it any
more refuses a piece with `-32602`: then the file is sent anew.

A machine removes the pieces of a file that was not finished after a day, or when it is told to by `file/drop` with the
same `id` and `path`.

### `folder/make`

Makes the folder `path` and those it lies in. `mode`, if it is there, has the rights of a new folder, less what the
user's umask forbids; its owner can write into it in any case, as something is to be put there. The answer has the
`path` and `created`, which is `false` when it was there.

### `clean`

Ends the jobs of one hub and removes them with their outputs, and the pieces of files that it did not finish. `hub` is
its mark. The answer is `{"others": true}` when something of another hub is left. Nothing that another hub begins
meanwhile is touched.

Over SSH, when there are no others, the copies of the program and the journal go too, and the folder if nothing is left
in it. On a paired machine the journal stays, since it is the record of the owner. What the owner decided
(`limits.json`) always stays. A machine that allows only `read` refuses `clean`.

### The screen

The hub asks for these only when its own user has allowed it, and then sends a **grant** along, 8 to 64 characters that it
makes anew each time its user allows the screen of this machine. Somebody at the machine can stop whoever looks. The
machine then keeps the grant and refuses it from then on with `2009`, also after a new start, and tells the hub with
[`screen/stopped`](#what-a-machine-tells). So a stop holds even if the hub does not hear of it, and ends when the user of the
hub says so once more.

While somebody looks or acts, and for a minute after, the machine shows a sign with the words of `by` and a button to stop
it. Without a sign it refuses with `2008`.

Places are pixels of the screen. The upper left corner of the main monitor is 0, 0, and other monitors may have negative
places. An area is a list: left, top, width, height.

#### `screen/state`

What can be done with the screen now, without looking: `can` is `control`, `look` or empty, `reason` one of the names
[below](#why-there-is-nothing-to-see) when that is not everything, and `words` more about it.

#### `screen/look`

| Parameter | Meaning |
| --- | --- |
| `grant`, `by` | see above; `by` such as `An agent on DESK`, 80 characters at most |
| `area` | this part of the screen |
| `window_id` | or this window, |
| `monitor` | or this monitor by its number, or `"all"`. Without any of the three: the one with the window in front |
| `scale` | the size of the picture against that of the screen, from 0 to 1. Without it, or with 0, the machine chooses: here 1280 pixels at most on the long side, and a small `area` larger than it is |

| In the answer | Meaning |
| --- | --- |
| `type`, `data` | `image/png` or `image/jpeg`, and the picture in base64, 1,000,000 bytes at most |
| `width`, `height` | of the picture |
| `area` | what it shows |
| `monitors` | the areas of all, the main one first |
| `pointer` | where the mouse is: `[x, y]`, or an empty list |
| `windows` | those that can be seen, the topmost first: `id`, `title`, `program`, `area`, `process` (a number), `front`, and `part`: `desktop` or `panel` for what belongs to the system |
| `blank` | the picture has a single colour |
| `at` | when it was taken (Unix time of the machine) |

#### `screen/act`

`grant` and `by` as above, `steps`, and `look`: `true` to get a picture after them. It is not repeated: a hub that got no
answer does not know what was done, and says so.

A step is an object with the name of its `tool` and

| `tool` | |
| --- | --- |
| `click` | `x`, `y`, `button` (`left`, `right`, `middle`), `count` 1 to 3, `modifiers` (some of `ctrl`, `shift`, `alt`, `win`), `hold_ms` |
| `mouse_move` | `x`, `y` |
| `drag` | `start_x`, `start_y`, `end_x`, `end_y`, `button`, `modifiers` |
| `scroll` | `dx`, `dy` in notches, right and down are positive; `x`, `y` if it is not to be where the mouse is |
| `type_text` | `text`, 20,000 characters at most; `newline`: `enter`, `shift+enter` or `ctrl+enter`; `window_id` to bring a window to the front first |
| `press_keys` | `keys`: a list of shortcuts, each a list of keys such as `["ctrl", "s"]`; `repeat`; `window_id` |
| `window_control` | `window_id`, `action`: `activate`, `minimize`, `maximize`, `restore` |
| `pause` | `ms` |

A step with a place can have `seen`: the windows that were at this place in the picture, the topmost first, each as
`[id, left, top, width, height, process]`. The machine acts only when the one that would get the click, and all above it,
are still the same.

| In the answer | Meaning |
| --- | --- |
| `done` | how many steps were done |
| `why` | why no more: empty, `person` (somebody uses the mouse or the keyboard there), `stopped` (somebody pressed the button), `ended` (by `screen/end`), `changed` (something else is at this place), `focus` (another program came to the front), `protected` (the system lets nothing through to this window), `time`, or `screen` (there is nothing to see any more, see `reason`) |
| `words` | such as the title of the window that has come there |
| `typed` | how many characters of the step that was not finished were typed |
| `picture` | as the answer to `screen/look`, of the monitor where something was done last |

What was held down is let go in any case. The journal of a machine has the steps, and of a text only its length.

#### `screen/end`

Nobody looks any more: ends the steps that are being done, and takes the sign away.

#### Why there is nothing to see

An error `2008` has one of these names in `data.reason`: `locked`, `nobody` (is signed in), `other` (another user is),
`disconnected` (the user is signed in, but on no screen), `secure` (Windows asks something on a desktop of its own),
`none` (no desktop), `tools` (something is missing, `message` says what), `permission` (the system has to be asked first),
`sign`, `window` (there is no such window), `start` (the helper did not start) or `failed`.

### The state of a job

| Field | Meaning |
| --- | --- |
| `id` | the job |
| `state` | `running` or `ended` |
| `reason` | how it ended: `exit` (by itself), `stopped` (by `job/stop`), `time` (by `stop_after`), `failed` (it could not start) or `lost` (the machine restarted, or whatever watched the command was killed) |
| `exit_code` | with `exit`, the command's exit code; 128 + N after signal N. Otherwise `null` |
| `error` | with `failed` and `lost`, what happened |
| `size` | bytes of output so far, dropped ones included |
| `sha256` | of the whole output, once it is complete; empty before |
| `seconds` | how long it has run or ran |
| `left_running` | the command has ended, but processes it started still hold its output open |

## What a hub tells

Notifications, without an answer:

- `revoked`: the user removed this machine. It ends the jobs of this hub, erases the pairing and stops.
- `replaced`: another connection said hello as this machine. The program that hears it stops, as two that come back in
  turns would push each other out without end.

## What a machine tells

- `screen/stopped`: the person there has pressed Stop. `grants` are those that the machine refuses from now on, so the hub
  ends the right to this screen, and shows nobody at it any more.

## Pairing

A machine that is not paired yet sends one of three requests as its first message, over TLS like everything else. Each
of them has `protocols`, `machine`, `allows` and `max_timeout` as in `hello`. Each ends with the same result:

```json
{"id": "m-3f9a1c2b", "secret": "...", "hub": {"name": "DESK"}}
```

The machine keeps the two, the fingerprint of the certificate it saw, and where the hub was. Then it closes the
connection and calls again with `hello`.

**proof(key, label, part, ...)** is HMAC-SHA256 with the key over the label and every part, each preceded by its length
in four bytes.

### By six digits

For two machines on one network, or over Bluetooth. Nothing is typed. Two people, or one who looks at both screens,
compare six digits, and **both sides ask**.

| | Machine | Hub |
| --- | --- | --- |
| 1 | `pair/request` with `commit` | `{"protocol": 1, "nonce": N_h, "hub": {"name": ...}}` |
| 2 | `pair/reveal` with `nonce` N_m | checks the commitment, answers `{}`, shows the digits and asks its user |
| 3 | shows the digits and asks its user | |
| 4 | after a yes: `pair/confirm` | after its own user's yes: the credentials |

- N_m and N_h are 16 random bytes, sent in hexadecimal.
- `commit` = SHA-256(`"machine-pilot commit"` || N_m), in hexadecimal. The hub closes the connection when `nonce` does
  not match it.
- digits = the first 8 bytes of SHA-256(`"machine-pilot digits"` || fingerprint || N_m || N_h), modulo 1,000,000, shown
  as `123 456`. Each side takes the fingerprint it sees itself: the hub its own, the machine the one of the certificate
  it was shown.

A program between the two has a certificate of its own, so the digits differ. It cannot search for numbers that make
them agree: the machine's number is fixed by the commitment before the hub's number is known, and the hub's is sent
before the machine's is revealed.

**Why the machine asks too.** Any program on the network can answer in the hub's place, show nothing to anybody and say
yes by itself. Only the person at the machine can notice that no other screen shows the digits. So:

- a machine sends `pair/confirm` only after a yes typed there, and keeps nothing before it;
- a machine without a terminal does not pair this way;
- credentials that come before `pair/confirm` was sent end the connection.

When a machine's user says no, it sends the notification `pair/refuse` and closes. When the hub's user says no, or five
minutes have passed, the hub sends the notification `pair/refused` with a `message`, or refuses `pair/confirm` with
`1004`, and closes. The hub takes such requests only while its user is adding machines. Otherwise it answers
`pair/request` with `1006`.

### By a line from the hub

For a machine without a terminal, or on another network. The line proves both sides by itself, so nobody is asked.

The machine connects to the addresses in the line, checks the fingerprint, and sends `pair/line` with `nonce` (16 random
bytes) and `proof` = proof(key, `"device"`, fingerprint, nonce), both in hexadecimal. The key is good for one machine,
ten minutes and five wrong attempts.

The line is `mp1:` and the [Crockford base32](https://www.crockford.com/base32.html) of records and a check. A record is
a type (1 byte), a length (1 byte) and a value. The check is the first four bytes of the SHA-256 of all records.

| Type | Value | |
| --- | --- | --- |
| 1 | an IPv4 address, 4 bytes | any number of 1, 2 and 3, at least one in all |
| 2 | an IPv6 address, 16 bytes | |
| 3 | a host name in ASCII | |
| 4 | the port, 2 bytes | needed |
| 5 | the fingerprint, 32 bytes | needed |
| 6 | the key, 16 bytes | needed |
| 7 | good until, Unix time, 4 bytes | needed |

A reader skips types it does not know and reads the text in any case.

### By a code from the machine

For a user, or an agent with a screenshot, that can read the machine's screen. The machine makes a 16-byte key and shows
it as a code: `MP-`, the key in 26 characters of Crockford base32, and one character that checks them (the first byte of
the SHA-256 of the 26 characters in ASCII, modulo 32), with hyphens after every five.

It announces itself (see [below](#finding-each-other)) under tag = the first 8 bytes of proof(key, `"tag"`). A hub that
was given the code answers with an invitation, whose proof only a holder of the key can make:

```json
{"mp": 1, "type": "invite", "tag": "...", "port": 47900, "fingerprint": "...", "proof": "..."}
```

`proof` = proof(key, `"invite"`, fingerprint, port in 2 bytes), in hexadecimal. The machine ignores any other
invitation. It connects to the sender's address and that port, checks the fingerprint and sends `pair/code` with `tag`,
`nonce` and `proof` as for a line. The hub asks its user and answers. The machine asks nobody: showing the code to
somebody was its yes.

## Over SSH

Nothing is installed on a server and nothing is paired: whoever can log in there may run commands anyway. The hub runs
the `ssh` of its user, and `ssh` proves both sides. The protocol goes through the standard input and output of one
command, in the clear as far as this document is concerned, since `ssh` encrypts it.

1. The hub runs `python3 -I -c "import sys;exec(sys.stdin.buffer.readline())"` on the server, with the first Python of
   version 3.8 or newer that it finds there.
2. It sends one line of Python, which reads the device program from the bytes that follow, keeps it as a file in
   `~/.machine-pilot/device/programs` (the processes that watch over jobs are started from that file) and runs it with a
   random mark.
3. The program writes the mark as a line of its own. The hub skips everything before it: a login shell may greet its
   user.
4. The program sends `hello` as in [Saying hello](#saying-hello), without `id` and `secret`. The hub answers, and asks.

On Windows, what `ssh` starts is in a session without a screen. For [the screen](#the-screen) the program there has the
Task Scheduler start a helper in the session of the person who is signed in, and speaks with it over two named pipes. That
is a matter of this program and not of the protocol.

When the connection breaks, the program ends and its jobs go on. What must not be left half done, such as the start of a
job, it finishes first. The hub logs in again when it needs the server, asks for the job by its id and reads on. It
closes a connection that nobody has needed for ten minutes.

## Finding each other

JSON objects in UDP datagrams, at most 1200 bytes, with `"mp": 1` and a `type`. A machine sends its question every two
seconds from each of its addresses to port 47900: to 255.255.255.255, to the network's own broadcast address and to the
multicast group 239.255.47.90 with a TTL of 1. The hub answers the address it came from.

| Question | Answer | When the hub answers |
| --- | --- | --- |
| `{"type": "find"}` | `{"type": "hub", "name": ..., "port": ..., "tag": ...}` | while its user is adding machines |
| `{"type": "announce", "tag": ...}` | the invitation above | while it looks for that code |
| `{"type": "seek", "nonce": ..., "tag": ...}` | `{"type": "here", "port": ...}` | when the tag is its own |

- The `tag` in the answer to `find` is the first 8 bytes of the SHA-256 of the fingerprint. It joins the answers one hub
  gives from several addresses. The machine leaves a hub whose certificate does not fit it.
- `seek` is how a paired machine asks where its hub is now. `nonce` is 16 random bytes and `tag` the first 8 bytes of
  proof(fingerprint, `"seek"`, nonce). Only the hub that is meant can tell, and two questions have nothing in common, so
  a laptop cannot be followed from network to network by them.

Nothing that comes over UDP is trusted. The digits, the line and the code decide.

## Errors

| Code | Name | Meaning |
| --- | --- | --- |
| -32600 | | the request is not one |
| -32601 | | the method is not known |
| -32602 | | a parameter is missing or wrong |
| -32603 | | something went wrong in the program |
| 1001 | `UNKNOWN_DEVICE` | the hub does not know this id and secret |
| 1002 | `REVOKED` | the user removed this machine, or the owner of the machine ended the pairing |
| 1003 | `NO_COMMON_PROTOCOL` | the two speak no common version of this protocol |
| 1004 | `PAIRING_REFUSED` | the hub's user said no |
| 1005 | `PAIRING_EXPIRED` | the line or the code is used, too old or was tried too often |
| 1006 | `NOT_PAIRING` | the hub's user is not adding machines now |
| 2001 | `NOT_ALLOWED` | the owner of the machine does not permit this |
| 2002 | `NO_SUCH_JOB` | the machine has no job with this id |
| 2003 | `BUSY` | too many requests are waiting, or the program is ending: nothing was done, and the hub asks again |
| 2004 | `NO_SUCH_FILE` | there is no such file or folder |
| 2005 | `EXISTS` | there is something at that path already |
| 2006 | `CHANGED` | the file is not the one that was read |
| 2007 | `FILE_FAILED` | the system does not permit it, or the disk is full: `message` has its words |
| 2008 | `NO_SCREEN` | there is nothing to see or to use there now; `data.reason` has [the name of the reason](#why-there-is-nothing-to-see) |
| 2009 | `SCREEN_STOPPED` | the person at the machine has stopped whoever comes with this grant |

`message` says in English what happened and is meant for people. A program goes by the code, and where one code stands for
several things by `data.reason` in the error.

## Times and limits

| | |
| --- | --- |
| the machine calls again after a break | after 1, 2, 4, 8 and then every 15 seconds |
| silence after which a machine drops the connection | 75 seconds |
| time after which the hub does | 60 seconds in which nothing came and nothing that waits to be sent could leave; up to two minutes more when much was sent just before |
| time the hub gives an answer | 30 to 65 seconds by the kind of request, from when the request has left, and anew while bytes arrive. A late answer is dropped, and the connection stays |
| requests a machine works on at the same time | 64; at the screen one |
| all steps of a `screen/act` | 40 seconds, after up to 6 seconds in which the machine waits until its person has not used the mouse or the keyboard for 3 |
| the sign stays after the last look | 60 seconds |
| the hub waits for the first message | 30 seconds |
| the longest first message, and message while pairing | 64 KiB, 1 KiB |
| connections that have not said who they are | 64, then new ones are closed |
| messages from a machine that answer nothing | 1000 between two answers to `ping`, then the connection is closed |
| wrong hellos and proofs from one address | 8 a minute, then its connections are closed unread |
