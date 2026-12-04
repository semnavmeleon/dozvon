"""Read-only SIP-T30 and AutoDialer diagnostics. Python 3.8+, no dependencies."""

import argparse
from datetime import datetime
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def app_json(opener, base, path, operator=None):
    headers = {"Accept": "application/json"}
    if operator:
        headers["X-Operator-Id"] = operator
    try:
        with opener.open(Request(base + path, headers=headers), timeout=4) as response:
            data = json.loads(response.read(4 * 1024 * 1024))
        if isinstance(data, dict):
            return data, None
        return {}, "expected a JSON object"
    except HTTPError as exc:
        exc.close()
        return {}, f"HTTP {exc.code}"
    except URLError as exc:
        return {}, type(exc.reason).__name__
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return {}, type(exc).__name__


def probe_phone(host, port, secure=False):
    if secure:
        # A reachability probe without credentials. App API still verifies TLS.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(host, port, timeout=3, context=context)
    else:
        connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        connection.request("GET", "/")
        with connection.getresponse() as response:
            return f"HTTP {response.status}"
    except (OSError, http.client.HTTPException) as exc:
        return type(exc).__name__
    finally:
        connection.close()


def safe_ip(value):
    try:
        return str(ipaddress.ip_address(value))
    except (TypeError, ValueError):
        return "unknown"


def valid_port(value):
    if type(value) is int and 1 <= value <= 65535:
        return value
    return None


def format_event(event):
    name = str(event.get("event", ""))
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", name):
        name = "unknown"
    try:
        stamp = datetime.fromisoformat(str(event.get("at", "")).replace("Z", "+00:00")).isoformat()
    except ValueError:
        stamp = "unknown"
    return f"{name} at {stamp}"


def event_status(api, operator, log, label):
    data, error = api("/api/phone/events-status", operator)
    last = data.get("lastEvent")
    log(f"{label}: {error or (format_event(last) if last else 'none')}")
    unmatched = data.get("unmatched")
    if unmatched:
        log(f"Unmatched callback: {format_event(unmatched)} from {safe_ip(unmatched.get('ip'))}"
            " (may be from another phone)")


def watch_events(api, operator, seconds, log):
    event_status(api, operator, log, "Last event before test")
    data, error = api("/api/phone/events", operator)
    cursor = data.get("last")
    if error or type(cursor) is not int:
        log(f"Live check skipped: {error or 'missing event cursor'}")
        return

    log(f"Monitoring for {seconds} seconds")
    print("Сейчас поднимите трубку, подождите 2–3 секунды и положите. Можно повторить. "
          "Номер набирать не нужно.", flush=True)
    deadline = time.monotonic() + seconds
    observed = 0
    poll_errors = 0
    last_error = "none"
    while time.monotonic() < deadline:
        time.sleep(min(0.9, max(0, deadline - time.monotonic())))
        batch, error = api(f"/api/phone/events?after={cursor}", operator)
        new_cursor = batch.get("last")
        if error or type(new_cursor) is not int:
            poll_errors += 1
            last_error = error or "missing cursor"
            continue
        if new_cursor < cursor:
            log("App event cursor went backwards.")
        cursor = new_cursor
        for event in batch.get("events", []):
            observed += 1
            log("New event: " + format_event(event))

    log(f"Observed events: {observed}; polling errors: {poll_errors}; last error: {last_error}")
    event_status(api, operator, log, "Last event after test")
    if not observed:
        log("No events observed. A phone-side trace or server logs may be needed to identify the cause.")


def diagnose(phone_ip, base, seconds, log):
    opener = build_opener(NoRedirect())

    def api(path, operator=None):
        return app_json(opener, base, path, operator)

    log("SIP-T30 diagnostic; reported hardware 127.0.0.64.1.0.0; reported firmware 124.85.14.5")
    log(f"Phone IPv4 {phone_ip}; app {base}")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((phone_ip, 80))
            log(f"Local IPv4 for route to phone: {route.getsockname()[0]}")
    except OSError as exc:
        log(f"Local route lookup: {type(exc).__name__}")

    health, error = api("/api/health")
    log(f"App health: {error or ('OK' if health.get('status') == 'ok' else 'unexpected response')}")
    profiles, profiles_error = api("/api/profiles")
    if profiles_error:
        log("Profiles API: " + profiles_error)

    matches = []
    checked = 0
    failed = 0
    for profile in profiles.get("profiles", []):
        operator = profile.get("id")
        if not operator:
            continue
        checked += 1
        data, error = api("/api/phone/settings", operator)
        if error:
            failed += 1
            continue
        settings = data.get("settings")
        if settings and safe_ip(settings.get("host")) == phone_ip:
            matches.append((operator, settings))
    log(f"Profiles checked: {checked}; settings API errors: {failed}; exact phone IP matches: {len(matches)}")

    port = 80
    if len(matches) == 1:
        operator, settings = matches[0]
        port = valid_port(settings.get("port")) or 80
        log(f"Configured phone port: {port}; password stored: {bool(settings.get('hasPassword'))}; "
            f"password reset required: {bool(settings.get('passwordNeedsReset'))}; "
            f"Action URL key present: {bool(settings.get('actionToken'))}")
        info, error = api("/api/phone/server-info", operator)
        if error:
            log("Action URL server info: " + error)
        else:
            addresses = [safe_ip(value) for value in info.get("addresses", [])]
            callback_port = valid_port(info.get("port"))
            log(f"Suggested Action URL server addresses: {', '.join(addresses) or 'none'}; "
                f"port: {callback_port}; listed events: {len(info.get('actionEvents', []))}")
            if callback_port:
                for address in [item for item in addresses if item != "unknown"][:3]:
                    try:
                        with socket.create_connection((address, callback_port), timeout=2):
                            state = "open"
                    except OSError as exc:
                        state = type(exc).__name__
                    log(f"Callback TCP from this PC to {address}:{callback_port}: {state}")

    probes = [("http", port), ("https", 443)]
    if port not in {80, 443}:
        probes.append(("https", port))
    for scheme, probe_port in probes:
        result = probe_phone(phone_ip, probe_port, secure=scheme == "https")
        log(f"Phone {scheme}:{probe_port}: {result}")

    if profiles_error:
        log(f"Live check skipped: could not read profiles from {base} ({profiles_error}).")
        log("Use the address of the running AutoDialer instance. localhost refers to this PC.")
    elif len(matches) == 1:
        watch_events(api, matches[0][0], seconds, log)
    elif failed:
        log("Live check skipped: some phone settings could not be read.")
    else:
        log("Live check skipped: no unique phone profile found by IPv4.")


def main():
    parser = argparse.ArgumentParser(description="Проверка событий Yealink SIP-T30 без изменения настроек.")
    parser.add_argument("--phone-ip")
    parser.add_argument("--app-url")
    parser.add_argument("--seconds", type=int, default=35)
    args = parser.parse_args()
    if not 5 <= args.seconds <= 120:
        parser.error("--seconds должен быть от 5 до 120.")

    try:
        value = args.phone_ip or input("IPv4 телефона (коротко нажмите OK на аппарате): ")
        phone = ipaddress.IPv4Address(value.strip())
        if phone.is_loopback or phone.is_unspecified or phone.is_multicast:
            raise ValueError
    except ValueError:
        parser.error("Укажите IPv4 телефона, например 192.168.1.25.")

    value = args.app_url or input("Адрес Автодозвона из браузера (Enter: http://localhost:4000): ")
    value = value.strip() or "http://localhost:4000"
    if "://" not in value:
        value = "http://" + value
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or re.search(r"\s", parts.netloc) or parts.port == 0):
            raise ValueError
    except ValueError:
        parser.error("Укажите HTTP или HTTPS адрес Автодозвона без логина и пароля.")
    base = f"{parts.scheme}://{parts.netloc}"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    output = Path(__file__).resolve().with_name(f"t30-diagnostic-{stamp}.txt")

    with output.open("w", encoding="utf-8-sig") as file:
        def log(message):
            line = f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %z} {message}"
            print(line, flush=True)
            print(line, file=file, flush=True)

        try:
            diagnose(str(phone), base, args.seconds, log)
        except KeyboardInterrupt:
            log("Interrupted by user.")
        except (AttributeError, TypeError, ValueError, OSError) as exc:
            log(f"Diagnostic stopped: {type(exc).__name__}. Check that the URL points to AutoDialer.")

    print(f"Готово. Передайте файл {output}", flush=True)


if __name__ == "__main__":
    main()
