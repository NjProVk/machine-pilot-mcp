"""A hub as docs/PROTOCOL.md describes it, moved step by step by a test. It is written from the document and
not from the real hub, so the tests also show that the document is enough."""

import hashlib
import hmac
import json
import queue
import random
import socket
import ssl
import threading
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"


def free_port():
    """A port number free on 127.0.0.1 for TCP and for UDP: (tcp socket, udp socket). It is below those that systems
    give to outgoing connections: a test may close it and open it again, and nobody takes it in between."""
    while True:
        place = ("127.0.0.1", random.randrange(20000, 32000))
        tcp, udp = socket.socket(), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            tcp.bind(place)
            udp.bind(place)
            return tcp, udp
        except OSError:
            tcp.close()
            udp.close()


class Caller:
    """A connection a device made."""

    def __init__(self, tls):
        self.tls = tls
        self.stream = tls.makefile("rb")
        self.answers = {}  # they come in any order

    def read(self, wait=15):
        """The next message; None when the device closed the connection."""
        self.tls.settimeout(wait)
        try:
            line = self.stream.readline()
        except (ConnectionError, ssl.SSLError):
            return None
        return json.loads(line) if line else None

    def write(self, message):
        self.raw((json.dumps(message) + "\n").encode())

    def raw(self, data):
        self.tls.sendall(data)

    def result(self, request, **result):
        self.write({"jsonrpc": "2.0", "id": request["id"], "result": result})

    def error(self, request, code, message):
        self.write({"jsonrpc": "2.0", "id": request["id"], "error": {"code": code, "message": message}})

    def ask(self, number, method, **params):
        self.write({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        return self.answer(number)

    def answer(self, number):
        while number not in self.answers:
            message = self.read(40)
            assert message is not None, "the device closed the connection"
            self.answers[message.get("id")] = message
        return self.answers.pop(number)

    def close(self):
        for end in (lambda: self.tls.shutdown(socket.SHUT_RDWR), self.tls.close):
            try:
                end()
            except OSError:
                pass


class StandInHub:
    def __init__(self, certificate="hub"):
        path = str(DATA / (certificate + ".pem"))
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(path)
        with open(path, encoding="ascii") as stream:
            pem = stream.read()
        pem = pem[pem.index("-----BEGIN CERT") : pem.index("-----END CERTIFICATE-----") + 25]
        self.fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).digest()
        self.tcp, self.udp = free_port()
        self.tcp.listen(8)
        self.port = self.tcp.getsockname()[1]
        self.address = "127.0.0.1:%d" % self.port
        self.callers = queue.Queue()
        self.troubles = []
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                raw, _ = self.tcp.accept()
            except OSError as exc:
                self.troubles.append("it stopped listening: %s" % exc)
                return
            threading.Thread(target=self._shake, args=(raw,), daemon=True).start()

    def _shake(self, raw):
        try:
            self.callers.put(Caller(self.context.wrap_socket(raw, server_side=True)))
        except OSError as exc:
            self.troubles.append("a connection without a handshake: %s" % exc)
            raw.close()

    def job(self, number=1):
        """The id of a job as a hub gives it. The machine knows by it whose job it is."""
        return "job-%s-%d" % (self.fingerprint.hex()[:8], number)

    def caller(self, wait=30):
        try:
            return self.callers.get(timeout=wait)
        except queue.Empty:
            raise AssertionError("no device came in %d s; %s" % (wait, self.troubles or "nothing was heard")) from None

    def quiet(self, wait=1.0):
        """Whether nobody called for a while."""
        try:
            self.callers.get(timeout=wait)
        except queue.Empty:
            return True
        return False

    def learned_nothing(self, wait=1.0):
        """Whether nobody said a word here: no connection, or one that was closed at once."""
        try:
            caller = self.callers.get(timeout=wait)
        except queue.Empty:
            return True
        return caller.read() is None

    def datagram(self, wait=10):
        self.udp.settimeout(wait)
        while True:
            try:
                data, source = self.udp.recvfrom(4096)
            except ConnectionResetError:  # Windows: an earlier answer went to a closed port
                continue
            return json.loads(data), source

    def tell(self, source, **message):
        self.udp.sendto(json.dumps(dict(message, mp=1)).encode(), source)

    def deaf(self):
        """Close the TCP port. On Linux a waiting accept() keeps a closed one open until it is shut down."""
        self.closed = True
        try:
            self.tcp.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.tcp.close()

    def close(self):
        self.deaf()
        self.udp.close()


# The arithmetic of the protocol, written again ----------------------------------------------------------
def digits(fingerprint, device_nonce, hub_nonce):
    digest = hashlib.sha256(b"machine-pilot digits" + fingerprint + device_nonce + hub_nonce).digest()
    text = "%06d" % (int.from_bytes(digest[:8], "big") % 1000000)
    return text[:3] + " " + text[3:]


def commitment(nonce):
    return hashlib.sha256(b"machine-pilot commit" + nonce).hexdigest()


def proof(key, *parts):
    mac = hmac.new(key, digestmod=hashlib.sha256)
    for part in parts:
        mac.update(len(part).to_bytes(4, "big") + part)
    return mac.digest()
