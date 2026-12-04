"""Temporary Action URL receiver for Yealink SIP-T30 (standard-library Python)."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import secrets
import socket
import time
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser(description="Временная проверка запроса Action URL от Yealink.")
    parser.add_argument("--phone-ip", default="172.26.47.19")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--seconds", type=int, default=180)
    args = parser.parse_args()
    try:
        phone = str(ipaddress.IPv4Address(args.phone_ip))
    except ValueError:
        parser.error("--phone-ip должен быть IPv4-адресом телефона")
    if not 1024 <= args.port <= 65535:
        parser.error("--port должен быть от 1024 до 65535")
    if not 10 <= args.seconds <= 900:
        parser.error("--seconds должен быть от 10 до 900")

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((phone, args.port))
            host = route.getsockname()[0]
    except OSError as exc:
        parser.exit(1, f"Не удалось определить локальный IP для связи с телефоном: {exc}\n")

    path = "/t30-check-" + secrets.token_hex(4)
    seen = False

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *_):
            pass

        def do_GET(self):
            nonlocal seen
            if urlsplit(self.path).path != path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")
            seen = True
            print(f"ПОЛУЧЕН HTTP GET от {self.client_address[0]}; ответ 200 OK.", flush=True)

    try:
        server = ThreadingHTTPServer((host, args.port), Handler)
    except OSError as exc:
        parser.exit(1, f"Не удалось открыть порт {host}:{args.port}: {exc}\n")

    with server:
        server.timeout = 0.25
        print(f"Временно вставьте в Yealink → Features → Action URL → Off Hook:\n"
              f"http://{host}:{args.port}{path}\n"
              "Сохраните, поднимите и положите трубку. Затем верните прежний URL.\n"
              f"Ожидание {args.seconds} секунд. Ctrl+C завершает проверку.", flush=True)
        deadline = time.monotonic() + args.seconds
        try:
            while not seen and time.monotonic() < deadline:
                server.handle_request()
        except KeyboardInterrupt:
            pass
    if not seen:
        print("HTTP GET не получен. Этот тест не определяет, где потерялся пакет.", flush=True)


if __name__ == "__main__":
    main()
