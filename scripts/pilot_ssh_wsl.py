#!/usr/bin/env python3
"""Verify a two-site QA/QC message exchange through a local SSH tunnel."""

import contextlib
from datetime import datetime, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import select
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import subprocess
import tempfile
import threading
import time
import uuid

import paramiko


LOOPBACK = "127.0.0.1"
SITE = "SEDE-PILOTO-02"
SSH_USER = "piloto"
MESSAGE_PATH = "/pilot/messages"


def record(event, **details):
    print(json.dumps({
        "event": event,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **details,
    }), flush=True)


class PilotHTTPHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        if self.path != MESSAGE_PATH:
            self.send_error(404)
            return

        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024:
                raise ValueError("Invalid message size")
            message = json.loads(self.rfile.read(size))
            if message["site_id"] != SITE:
                raise ValueError("Unknown pilot site")
            message_id = str(uuid.UUID(message["message_id"]))
        except (ValueError, KeyError, TypeError, AttributeError):
            self.send_error(400)
            return

        response = json.dumps({
            "status": "ack",
            "site_id": SITE,
            "message_id": message_id,
            "central_instance": self.server.instance_id,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class PilotSSHAuthentication(paramiko.ServerInterface):
    def __init__(self, client_public_key, http_address):
        self.client_public_key = client_public_key
        self.http_address = http_address

    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        public_key = (key.get_name(), key.get_base64())
        if username == SSH_USER and public_key == self.client_public_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        if destination == self.http_address:
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


def relay(channel, target):
    peers = {channel: target, target: channel}
    while peers:
        readable, _, _ = select.select(peers, [], [], 5)
        if not readable:
            return
        for source in readable:
            destination = peers[source]
            data = source.recv(65536)
            if data:
                destination.sendall(data)
            else:
                destination.shutdown(socket.SHUT_WR)
                del peers[source]


class PilotSSHHandler(BaseRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            with paramiko.Transport(self.request) as transport:
                transport.add_server_key(self.server.host_key)
                transport.start_server(server=self.server.authentication)
                channel = transport.accept(timeout=5)
                if channel is not None:
                    with channel, socket.create_connection(self.server.http_address, timeout=5) as target:
                        channel.settimeout(5)
                        relay(channel, target)
        except (EOFError, OSError, paramiko.SSHException):
            # A closed test tunnel can interrupt the client or channel.
            return


@contextlib.contextmanager
def serving(server):
    with server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield
        finally:
            server.shutdown()
            worker.join()


@contextlib.contextmanager
def tunnel(workdir, ssh_port, local_port, http_port):
    forwarding = f"{LOOPBACK}:{local_port}:{LOOPBACK}:{http_port}"
    command = [
        "ssh", "-F", "/dev/null", "-N", "-T",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", f"UserKnownHostsFile={workdir / 'known_hosts'}",
        "-i", str(workdir / "client_key"),
        "-p", str(ssh_port),
        "-L", forwarding,
        f"{SSH_USER}@{LOOPBACK}",
    ]
    with tempfile.TemporaryFile(mode="w+t", dir=workdir) as errors:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stderr=errors)
        try:
            yield process
        except Exception as exc:
            errors.seek(0)
            diagnostics = errors.read().strip()
            if diagnostics:
                raise RuntimeError(f"OpenSSH: {diagnostics}") from exc
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def post(local_port, message):
    connection = http.client.HTTPConnection(LOOPBACK, local_port, timeout=3)
    try:
        connection.request("POST", MESSAGE_PATH, json.dumps(message), {
            "Content-Type": "application/json",
        })
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def exchange(event, workdir, ssh_port, local_port, http_port, instance_id):
    message = {"site_id": SITE, "message_id": str(uuid.uuid4())}
    with tunnel(workdir, ssh_port, local_port, http_port) as process:
        deadline = time.monotonic() + 8
        while True:
            if process.poll() is not None:
                raise RuntimeError("The SSH tunnel exited before the exchange")
            try:
                status, acknowledgment = post(local_port, message)
                break
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("The SSH tunnel did not open")
                time.sleep(0.1)

        expected = {"status": "ack", **message, "central_instance": instance_id}
        if status != 200 or acknowledgment != expected:
            raise RuntimeError(f"Unexpected acknowledgment: {status} {acknowledgment!r}")
        record(event, http=status, request=message, acknowledgment=acknowledgment)
    return message


def verify_port_closed(port):
    try:
        with socket.create_connection((LOOPBACK, port), timeout=3):
            raise RuntimeError(f"Pilot port {port} is still open")
    except ConnectionRefusedError:
        return


def main():
    with tempfile.TemporaryDirectory(prefix="daphne-pilot-") as directory:
        workdir = Path(directory)
        client_key = workdir / "client_key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(client_key)], check=True)
        client_public_key = tuple(client_key.with_suffix(".pub").read_text().split()[:2])

        http_server = ThreadingHTTPServer((LOOPBACK, 0), PilotHTTPHandler)
        http_server.instance_id = str(uuid.uuid4())
        with serving(http_server):
            ssh_server = ThreadingTCPServer((LOOPBACK, 0), PilotSSHHandler)
            ssh_server.http_address = http_server.server_address
            ssh_server.host_key = paramiko.RSAKey.generate(2048)
            ssh_server.authentication = PilotSSHAuthentication(client_public_key, ssh_server.http_address)
            ssh_port = ssh_server.server_address[1]
            host_key = ssh_server.host_key
            (workdir / "known_hosts").write_text(
                f"[{LOOPBACK}]:{ssh_port} {host_key.get_name()} {host_key.get_base64()}\n"
            )

            with socket.socket() as reservation:
                reservation.bind((LOOPBACK, 0))
                local_port = reservation.getsockname()[1]

            with serving(ssh_server):
                http_port = http_server.server_address[1]
                args = (workdir, ssh_port, local_port, http_port, http_server.instance_id)
                record("pilot_ready", http_port=http_port, ssh_port=ssh_port, local_port=local_port)
                first = exchange("before_cut", *args)
                try:
                    post(local_port, first)
                except ConnectionRefusedError:
                    record("during_cut", result="connection_refused")
                else:
                    raise RuntimeError("The site connected while the tunnel was closed")
                exchange("after_reconnect", *args)

    ports = [local_port, ssh_port, http_port]
    for port in ports:
        verify_port_closed(port)
    if workdir.exists():
        raise RuntimeError("The pilot directory still exists")
    record("cleanup_verified", closed_ports=ports, temporary_files_removed=True)


if __name__ == "__main__":
    main()
