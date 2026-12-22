"""Stands in for `ssh`: takes its arguments, and runs the command on this computer through the shell that the
server is said to have, as sshd would. FAKE_SSH names a file with the servers; each call is written beside it."""

import json
import os
import subprocess
import sys
import time


def main() -> int:
    if sys.argv[1:] == ["-V"]:
        sys.stderr.write("OpenSSH_9.6p1, for tests\n")
        return 0
    asked = sys.argv[1] == "-G"  # what ~/.ssh/config says about a server
    if asked:
        del sys.argv[1]
    with open(os.environ["FAKE_SSH"], encoding="utf-8") as stream:
        plan = json.load(stream)
    arguments, options, user, port = sys.argv[1:], {}, "", ""
    while arguments[0] != "--":  # a host after anything else could be taken for an option
        flag, value = arguments.pop(0), arguments.pop(0)
        if flag == "-o":
            options[value.partition("=")[0]] = value.partition("=")[2]
        elif flag == "-l":
            user = value
        elif flag == "-p":
            port = value
        else:
            sys.exit(f"an argument nobody expected: {flag}")
    if asked:
        identity = plan.get(arguments[1], {}).get("identity", "SSH_AUTH_SOCK")
        print(f"host {arguments[1]}\nidentityagent {identity}\nport 22")
        return 0
    _, host, command = arguments
    call = {"host": host, "user": user, "port": port, "options": options, "command": command, "pid": os.getpid()}
    call["agent"] = os.environ.get("SSH_AUTH_SOCK", "")
    with open(os.environ["FAKE_SSH"] + ".log", "a", encoding="utf-8") as stream:
        stream.write(json.dumps(call) + "\n")
    server = plan.get(host)
    if server is None:
        sys.stderr.write(f"ssh: Could not resolve hostname {host}: Name or service not known\r\n")
        return 255
    time.sleep(server.get("delay", 0))
    if "error" in server:
        sys.stderr.write(server["error"] + "\r\n")
        return server.get("code", 255)
    if options.get("BatchMode") != "yes" or options.get("RequestTTY") != "no":
        sys.exit("ssh would ask questions here, and nobody would hear them")
    sys.stdout.write(server.get("noise", ""))
    sys.stdout.flush()
    environment = {**os.environ, "MACHINE_PILOT_HOME": server["home"], **server.get("env", {})}
    shell = server.get("shell") or ("cmd" if os.name == "nt" else "/bin/sh")
    if shell == "cmd":
        return subprocess.call(f'cmd.exe /c "{command}"', env=environment)
    return subprocess.call([shell, "-c", command], env=environment)


sys.exit(main())
