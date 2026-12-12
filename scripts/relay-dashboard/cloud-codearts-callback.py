"""Complete eligible CodeArts OAuth continuations for the HTTPS admin panel."""

from http.client import HTTPConnection, HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import parse_qs, urljoin, urlsplit


CALLBACK_API = "/api/session/login/callback"
CODEARTS_HOSTS = {
    "codearts.huaweicloud.com",
    "codearts.ap-southeast-1.huaweicloud.com",
}
LOOPBACKS = {"127.0.0.1", "localhost", "::1"}
REDIRECTS = {301, 302, 303, 307, 308}
MAX_BODY = 65536
TIMEOUT = 4
REQUEST_HEADERS = (
    "Host", "Content-Type", "Cookie", "Authorization", "Origin",
    "X-API-Key", "X-Panel-Token", "X-Real-IP", "X-Forwarded-For",
    "X-Forwarded-Proto", "X-Forwarded-Host", "X-Forwarded-Port",
)


def checked_url(raw):
    if (
        not isinstance(raw, str) or len(raw) > 16384 or "\\" in raw
        or any(ord(char) <= 32 or ord(char) == 127 for char in raw)
    ):
        raise ValueError("Invalid OAuth URL")
    address = urlsplit(raw)
    if address.username is not None or address.password is not None or address.fragment:
        raise ValueError("Invalid OAuth URL")
    return address


def loopback_port(address):
    if (
        address.scheme == "http" and address.hostname in LOOPBACKS
        and address.port is not None and address.path == "/oauth/callback"
    ):
        return address.port
    return None


def same_loopback_result(address, port):
    if loopback_port(address) != port:
        return False
    fields = parse_qs(address.query, max_num_fields=32)
    return len(fields.get("code", [])) == 1 and "redirect" not in fields


def fetch_redirect(address):
    # This request deliberately carries no panel credentials or browser cookies.
    connection = HTTPSConnection(address.hostname, timeout=TIMEOUT)
    try:
        target = address.path
        if address.query:
            target += "?" + address.query
        connection.request("GET", target, headers={"Cache-Control": "no-store"})
        response = connection.getresponse()
        return response.getheader("Location") if response.status in REDIRECTS else None
    finally:
        connection.close()


def continuation_result(next_url, port, redirect=fetch_redirect):
    for _ in range(3):
        address = checked_url(next_url)
        if same_loopback_result(address, port):
            return next_url
        if (
            address.scheme != "https" or address.hostname not in CODEARTS_HOSTS
            or address.port not in (None, 443) or not address.path.startswith("/portal/")
        ):
            return None
        target = redirect(address)
        if not target:
            return None
        next_url = urljoin(next_url, target)
    address = checked_url(next_url)
    return next_url if same_loopback_result(address, port) else None


def post_gateway(body, headers):
    connection = HTTPConnection("127.0.0.1", 18082, timeout=TIMEOUT)
    try:
        connection.request("POST", CALLBACK_API, body=body, headers=headers)
        response = connection.getresponse()
        content = response.read(MAX_BODY + 1)
        if len(content) > MAX_BODY:
            raise ValueError("Gateway callback response too large")
        return response.status, response.getheader("Content-Type"), content
    finally:
        connection.close()


def complete_callback(body, headers, gateway=post_gateway, redirect=fetch_redirect):
    original = gateway(body, headers)
    if original[0] != 200:
        return original
    try:
        request = json.loads(body)
        received = json.loads(original[2])
        if not received.get("success") or not isinstance(received.get("data"), dict):
            return original
        next_url = received["data"].get("nextUrl")
        if not next_url or not request["state"].startswith("codearts_login_"):
            return original
        first = checked_url(request["callbackUrl"])
        port = loopback_port(first)
        fields = parse_qs(first.query, max_num_fields=32)
        if not port or len(fields.get("secret", [])) != 1 or fields.get("redirect") != [next_url]:
            return original
        final_url = continuation_result(next_url, port, redirect)
        if not final_url:
            return original
        final_body = json.dumps({"state": request["state"], "callbackUrl": final_url}).encode()
        return gateway(final_body, headers)
    except (AttributeError, KeyError, ValueError, OSError, HTTPException):
        return original


class CallbackHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(TIMEOUT)
        super().setup()

    def log_message(self, *_args):
        # Callback addresses and authorisation material must never reach logs.
        pass

    def do_POST(self):
        if self.path.split("?", 1)[0] != CALLBACK_API:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if not 0 < length <= MAX_BODY:
            self.send_error(413 if length > MAX_BODY else 400)
            return
        headers = {name: self.headers[name] for name in REQUEST_HEADERS if name in self.headers}
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                self.send_error(400)
                return
            status, content_type, response = complete_callback(body, headers)
        except (OSError, ValueError, HTTPException):
            self.send_error(502)
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(response)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18083), CallbackHandler).serve_forever()
