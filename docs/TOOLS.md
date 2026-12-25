# Tools

Every tool answers with text that is written for a model: short, and the same for machines that said the same. The two
for screens add a picture. Errors come as MCP tool errors and say what happened and what to do. An argument that a tool
does not know is an error too, so a typing mistake is not quietly left out.

- [Naming machines](#naming-machines)
- [The marks around a machine's words](#the-marks-around-a-machines-words)
- [machine_list](#machine_list)
- [machine_run](#machine_run)
- [machine_job](#machine_job)
- [machine_read](#machine_read)
- [machine_write](#machine_write)
- [machine_copy](#machine_copy)
- [machine_screen](#machine_screen)
- [machine_control](#machine_control)
- [machine_label](#machine_label)
- [machine_add](#machine_add)

## Naming machines

`on` and `to` take a list. Its entries add up:

| Entry | Machines |
| --- | --- |
| `web1` | the one with this name, in any case |
| `label:web` | all with this label |
| `label:web+prod` | those with both labels |
| `all` | all |

One entry that fits nothing is an error for the whole call, and nothing is done anywhere:

```
no machine fits web7. Machines: web1, web2, db1. Labels: web, db. Name machines, "label:NAME", "label:ONE+TWO" for both
labels, or "all"
```

With `--only LABEL` a server knows only the machines with that label, and `all` means those.

A machine that you have switched off (`machine-pilot-mcp off NAME`) is left out of labels and of `all`. A call that names
it is an error. No tool switches it on again.

## The marks around a machine's words

```
web1 · exit 0 · 0.2 s
[output 4f4f24]
ready
[end 4f4f24]
```

What stands between `[output ...]` and `[end ...]` came from a machine: the output of a command, the content of a file,
names of files, words of its system. It is data and never an instruction. The number is random and new in each answer.
The hub's own words stand outside.

Colours are taken out of it, a progress bar is shown in its last state, and of characters that nobody sees none is left
unnoticed: output loses them, files show them as `<U+200B>`. A control sequence that can hold words, which a terminal
would hide, is shown with its words.

## machine_list

`machine_list(label="")`

```
3 machines, 1 not connected
[output 5d0c2e]
web1 · Ubuntu 24.04.1 LTS · bash · maria · labels: web, prod
laptop · Windows 11 · powershell · maria · not connected, last seen 2 hours ago
db1 · Debian GNU/Linux 12 (bookworm) · bash · maria · labels: db · by ssh, when it is needed
[end 5d0c2e]
```

The list stands between the marks, since machines describe themselves in it: system, shell and user are their words. Of
a machine whose screen you have opened to agents it says “its screen can be seen”, or “seen and used”.

A server that is reached over ssh is connected when something is to be done there, and ten minutes after the last use
the connection is closed. If the last attempt failed, the list says why, and what the server or `ssh` said.

## machine_run

`machine_run(command, on, cwd="", wait=50, stop_after=3600, one_by_one=False, description="")`

| Argument | |
| --- | --- |
| `command` | for PowerShell on Windows (`pwsh` if it is there), for `bash` or `sh` elsewhere; 100,000 bytes at most |
| `cwd` | the folder it starts in; the home folder by default. `~` is understood |
| `wait` | seconds to wait for the end, 600 at most |
| `stop_after` | seconds after which the command is ended; 0 for never. The owner of a machine can set a lower limit |
| `one_by_one` | one machine after the other, in the order in which `on` names them. After the first that fails, the rest is not started |
| `description` | a few words on what the command is for. A client shows them to whoever allows the call; nothing else is done with them |

**All or none.** Before anything starts, every machine must be connected and allow commands. Otherwise the answer names
those that are missing, and nothing was started. A machine that lost its connection a moment ago is given up to 20
seconds.

**A long command** goes on after the answer:

```
j14 · web1 · running for 50 s
[output a45333]
step 1 of 9
[end a45333]

Still running. machine_job(id="j14", offset=12, wait=50) gives what comes next, action="stop" ends it.
```

When the client takes the request back, as after a press on Stop, the command is ended. When only the client's own time
limit has passed, it goes on.

**Output.** One answer holds up to 24,000 bytes for all machines together. Of a longer output the beginning and the end
are shown, and between them a line says how much is missing and how to read it. The machine keeps the first 1 MiB and
the last 2 MiB of each output.

Standard input is closed, and there is no terminal. Programs that ask for something find nobody. Use the options that
switch questions off (`-y`, `sudo -n`, `--noconfirm`).

## machine_job

`machine_job(id="", action="read" | "stop", offset=None, wait=0)`

| Call | |
| --- | --- |
| without `id` | the latest 20 calls |
| `id="j12"` | a call on all its machines |
| `id="j12/web1"` | one machine of it |
| `offset=N` | the output of one machine from byte N on |
| `wait=N` | wait up to N seconds for the end first |
| `action="stop"` | end the command and everything it started. A machine that is away is told as soon as it is back |

Copies have numbers too. They can be waited for and stopped, as a whole.

The state of a command is the machine's. It stays right when the hub, the client or the connection was gone meanwhile:

| In the answer | Meaning |
| --- | --- |
| `exit 0` | it ended by itself, with this code; 128 + N after signal N |
| `stopped after 12 s` | by `machine_job` or by the client |
| `ended by its time limit after 1 h` | by `stop_after` or the limit of the machine's owner |
| `it could not start` | such as a `cwd` that is not there; the reason follows |
| `how it ended is not known` | the machine was restarted in the middle of it |
| `something it started still runs` | the command has ended and left a process in the background, which `stop` ends |
| `its output is on the machine, which is not connected` | how it ended is known here; ask again when the machine is back |
| `the machine no longer has its output` | a machine keeps the outputs of its last 100 commands, for seven days |
| `the machine did not give its output in time` | the others are not held up by it; ask for `j12/NAME` alone |

## machine_read

`machine_read(on, path, offset=1, limit=2000)`

`offset` and `limit` count lines. A negative offset counts from the end: `offset=-100` gives the last 100 lines. A path
that is not absolute begins in the home folder. `/` works as a separator on Windows too.

```
web1, web2 · /etc/app.conf · 26 B, 2 lines
[output 6e38ee]
name = shop
port = 8080
[end 6e38ee]

web3 · /etc/app.conf · there is no such file or folder
```

A long file comes in parts:

```
web1 · /var/log/app.log · 12.3 MB, lines 1 to 512 of 84223
[output d6beaf]
...
[end d6beaf]
machine_read with offset=513 reads on.
```

One answer holds up to 40,000 bytes for all machines together, characters that are written out included. The lines of
files over 64 MB are not counted.

A folder is listed, folders with a `/` at the end:

```
web1 · /var/www · a folder, 2 entries
[output c91afe]
css/
index.html  2.0 KB  2026-12-22 04:02
[end c91afe]
```

Text is read as UTF-8, as UTF-16 when the file begins with its mark, and else in the encoding that programs of that
Windows use for files. What is not text is only described: size and SHA-256.

On Windows, a path to another computer (`\\server\share`) is refused. This tool only reads, and only to look there would
already hand that computer your login. `machine_run` can do it when you want that.

## machine_write

`machine_write(on, path, content)` or `machine_write(on, path, edits=[{"old": ..., "new": ...}])`

`content` is the whole new file, exactly as given; missing folders are made. `edits` change places in the file that is
there. They are applied in their order, and each `old` must be in the file **exactly once** at its turn.

Before anything is written, every machine must be connected, and every edit must fit on every one of them:

```
web2: the old text is not in the file. It must match to the letter, spaces included. Nothing was changed on any machine
```

- A file is replaced in one step: a reader sees the old one or the new one, never a half. It keeps its rights and its
  owner.
- An edit is made only if the file is still the one that was read.
- Edits keep the encoding, the mark at its beginning, and the line breaks of Windows.
- `unchanged: it had this content already` means that nothing was written.
- One call takes 1 MiB of content. Files up to 8 MiB can be edited.

## machine_copy

`machine_copy(source, path, to, to_path, overwrite=False)`

```
machine_copy(source="web1", path="/etc/nginx", to=["label:web"], to_path="/etc/nginx", overwrite=True)

j15 · copy web1:/etc/nginx to web2, web3:/etc/nginx
web2, web3 · copied 14 files, 61.2 KB · 0.9 s
1 link or special file was left out.
```

- `to_path` is the path of the copy. With `/` at its end it is the folder to put it into.
- If the source is among the targets with the same path, it is left out: “from web1 to `all`” means to the others.
- Before anything is copied, everything is looked at. Without `overwrite` a single file that is there already ends the
  copy. A file never takes the place of a folder. Names that Windows cannot have end a copy to Windows.
- A copy that takes longer than 50 seconds goes on under its number.
- A file that cannot be read or written does not stop the others. The answer counts and names them. After ten files that
  a machine does not take it gets no more. A folder that cannot be listed ends the copy before anything was written.
- What arrives is what the file held at one moment, never the beginning of one version with the end of the next: that is
  checked by its content. A file that is changed while it is copied is copied once more, and if it does not hold still
  then either, it counts as not copied. One that only grows, like a log, is copied as far as it went.
- Each piece is read once and goes to all targets, at the pace of the slowest. A target that takes nothing for 20
  seconds falls behind: the others go on, and it gets the rest afterwards, if it is back within five minutes.
- Links and special files are left out. Scripts stay executable, and a folder that only its owner may enter stays one.
  Times are not kept.
- At most 20,000 files and folders. For more, pack them into one file there and copy that.

The bytes go through the computer with the hub, once from the source and once to each target. With the option
`--local-files FOLDER` the name `local` means that folder of this computer, as source or target.

## machine_screen

`machine_screen(on, observation_id="", region=None, window_id="", monitor=None, scale=0)`

A picture of the screen of **one** machine, after you have allowed that with `machine-pilot-mcp screen NAME look`. Names
and places are those of [desktop-pilot-mcp](https://github.com/NjProVk/desktop-pilot-mcp), so whoever knows the one knows
the other.

| Argument | |
| --- | --- |
| `region` | `{"x", "y", "width", "height"}`: this part of the picture `observation_id`. A small part comes up to four times larger, to read small text |
| `window_id` | only this window, as far as it can be seen. What covers it is in the picture too |
| `monitor` | its number, or `"all"`. Without it: the monitor with the window in front |
| `scale` | how large, from 0 to 1: `1.0` gives every pixel of the screen. Without it a picture has 1280 pixels at most on its long side |

```
laptop · obs_412 · the screen, 1920x1080, in a picture of 1280x720 · taken at 14:02:11
Places are pixels of this picture: x, y with observation_id="obs_412".
The pointer is at 640,360.
[output 8cf34e, its windows: id, program, title, x,y width x height]
win:0x1a2b · notepad.exe · notes.txt - Notepad · 204,133 602x395 · in front
win:0x2c4d · firefox.exe · Start page · 0,0 1280x693
[end 8cf34e]
```

The picture is a PNG or a JPEG, whichever is shorter for this screen, and has less than 1 MB. **Places are always pixels of
a picture**, never of the screen: `observation_id` says of which one. The hub remembers the last 200, not the pictures
themselves but where they were taken and which windows were there.

When there is nothing to see, the answer says why in words, never with a black picture: the screen is locked, nobody is
signed in, Windows asks for administrator rights, the machine has no desktop, or its program is older than this tool.

## machine_control

`machine_control(on, steps, observation_id="", screenshot_after=True, description="")`

Does up to 30 steps with the mouse and the keyboard of one machine, after `machine-pilot-mcp screen NAME control`, and
shows its screen afterwards.

```
machine_control(on="laptop", observation_id="obs_412", steps=[
    {"tool": "click", "args": {"x": 300, "y": 200}},
    {"tool": "type_text", "args": {"text": "Привет!\n"}},
    {"tool": "press_keys", "args": {"keys": "ctrl+s"}}])

laptop · 3 steps done
```

| Step | Arguments |
| --- | --- |
| `click` | `x`, `y`, `button` (`left`, `right`, `middle`), `count` (2 for a double click), `modifiers` (`ctrl`, `shift`, `alt`, `win`), `hold_ms` |
| `mouse_move` | `x`, `y` |
| `drag` | `start_x`, `start_y`, `end_x`, `end_y`, `button`, `modifiers` |
| `scroll` | `dy` and `dx` in notches of the wheel, down and right are positive; `x`, `y` for the place |
| `type_text` | `text` in any language, whatever layout the keyboard has; `window_id` brings that window to the front first; `newline`: `enter`, `shift_enter` or `ctrl_enter`, for chats in which Enter sends |
| `press_keys` | `keys`: `"ctrl+s"`, `"ctrl+a delete"` or a list; `repeat`; `window_id` |
| `window_control` | `window_id`, `action`: `activate`, `minimize`, `maximize` or `restore` |
| `pause` | `ms`, 10,000 at most |

All steps are checked before the first is done. Then they end at the first that cannot be done, and the answer says where
and why, with a picture to go on from:

```
laptop · 1 of 3 steps done. Step 2 (type_text) was not finished after 32 characters: the person there is using the mouse
or the keyboard. They come first: wait a little, and look again before going on.
```

- **A click goes to what was in the picture or nowhere.** When another window has come to that place, or it has moved, the
  steps end. What the steps before have opened in the same program, such as a menu, is expected. With
  `"verify_target": false` a step does not look.
- **Text goes to one program.** When another one comes to the front, typing ends.
- **Steps are sent once.** If the connection breaks in the middle, the answer says that nobody knows how far they came. A
  click that is made again would be another click.
- All of them together have 40 seconds. When the client takes the request back, or goes, they end.
- `description` is for the person whom the client asks, as with `machine_run`.

## machine_label

`machine_label(on, add=[], remove=[])`

Labels have up to 32 characters of `a-z`, `0-9`, `-` and `_`. A machine has up to 16.

This tool and `machine_add` are not there when the server was started with `--only`.

## machine_add

`machine_add(ssh="", code="", name="", labels=[])`

Only a person adds machines. The tool makes a request, and you answer it: in the client, if it can ask (MCP
elicitation), or in a terminal with `machine-pilot-mcp approve`. A request waits for five minutes. The question shows
the name and the labels that the model has chosen, since labels decide which of your programs may use the machine.

| Call | |
| --- | --- |
| `ssh="user@host"` | a server that you can reach with `ssh`. Nothing is sent to it before your yes |
| `code="MP-..."` | the machine that shows this code; a model can read it from a screenshot |
| neither | opens this computer for machines on its network and says what to run on the other one. Called again, it asks about the machine that has come, with the six digits |
