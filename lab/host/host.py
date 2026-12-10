"""Small Linux endpoint. Each endpoint serves real HTTPS; every host accepts a TCP control on 22.

The port-22 listener is a reachable control service for negative ACL checks, not SSH.
Router management checks use real SSH banners on Cisco IOS.

A container restart drops addressing applied from the controller, so the declared
interface configuration arrives in NSSA_ENDPOINT_CONFIG and is restored at boot.
"""
import http.server
import json
import os
import socketserver
import ssl
import subprocess
import threading
import time


def run_ip(args):
    subprocess.run(['ip', *args], check=True, capture_output=True, text=True, timeout=30)


def announce(name, address):
    # A recreated container has a new MAC; gratuitous ARP refreshes the gateway's cache.
    subprocess.run(['arping', '-c', '2', '-U', '-I', name, address.split('/')[0]],
                   capture_output=True, text=True, timeout=30)


def configure():
    raw = os.environ.get('NSSA_ENDPOINT_CONFIG')
    if not raw:
        return
    for interface in json.loads(raw).get('interfaces', []):
        name = interface['name']
        deadline = time.monotonic() + 90
        while not os.path.exists('/sys/class/net/' + name):
            if time.monotonic() >= deadline:
                raise ValueError(name + ' did not appear in this container')
            time.sleep(1)
        run_ip(['-4', 'address', 'flush', 'dev', name])
        run_ip(['address', 'add', interface['address'], 'dev', name])
        run_ip(['link', 'set', name, 'up'])
        if interface.get('gateway'):
            run_ip(['route', 'replace', 'default', 'via', interface['gateway'], 'dev', name])
        announce(name, interface['address'])


def configure_quietly():
    try:
        configure()
    except Exception as exc:
        print('Interface self-configuration failed:', exc, flush=True)


class Control(socketserver.BaseRequestHandler):
    def handle(self):self.request.sendall(b'NSSA ACL control endpoint\r\n')


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class LMS(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'<!doctype html><title>Network Lab</title><h1>Network Lab Test Service</h1><p>HTTPS is working through the configured network.</p>'
        self.send_response(200); self.send_header('Content-Type', 'text/html'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)


def serve():
    server = http.server.ThreadingHTTPServer(('0.0.0.0', 443), LMS)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain('/opt/nssa/tls/cert.pem', '/opt/nssa/tls/key.pem')
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == '__main__':
    threading.Thread(target=configure_quietly, daemon=True).start()
    threading.Thread(target=Server(('0.0.0.0', 22), Control).serve_forever, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    while True:time.sleep(3600)
