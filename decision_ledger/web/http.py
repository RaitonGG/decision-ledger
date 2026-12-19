"""Minimal WSGI request/response helpers (stdlib only)."""
from __future__ import annotations

import email.parser
import email.policy
import json
import urllib.parse
from http import HTTPStatus
from http.cookies import SimpleCookie

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; object-src 'none'; "
       "base-uri 'none'; frame-ancestors 'none'; form-action 'self' https://checkout.stripe.com")


class HTTPError(Exception):
    def __init__(self, status: int, message: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message or HTTPStatus(status).phrase


class UploadedFile:
    def __init__(self, filename: str, data: bytes, content_type: str):
        self.filename, self.data, self.content_type = filename, data, content_type


class Request:
    def __init__(self, environ: dict, max_body: int, trust_proxy: bool = False):
        self.environ = environ
        self.method = environ.get("REQUEST_METHOD", "GET").upper()
        self.path = urllib.parse.unquote(environ.get("PATH_INFO", "/")) or "/"
        self.query = {k: v[0] for k, v in urllib.parse.parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True).items()}
        self.headers = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_")}
        ctype = environ.get("CONTENT_TYPE", "")
        if ctype:
            self.headers["content-type"] = ctype
        cookie = SimpleCookie()
        try:
            cookie.load(environ.get("HTTP_COOKIE", ""))
        except Exception:
            pass
        self.cookies = {k: m.value for k, m in cookie.items()}
        ip = environ.get("REMOTE_ADDR", "")
        if trust_proxy and self.headers.get("x-forwarded-for"):
            ip = self.headers["x-forwarded-for"].split(",")[0].strip()
        self.ip = ip
        self.host = self.headers.get("host", "")
        self.scheme = (self.headers.get("x-forwarded-proto") if trust_proxy else None) or environ.get("wsgi.url_scheme", "http")
        self._max = max_body
        self._body: bytes | None = None
        self._form: dict | None = None
        self.files: dict[str, UploadedFile] = {}
        self.state: dict = {}

    @property
    def body(self) -> bytes:
        if self._body is None:
            try:
                n = int(self.environ.get("CONTENT_LENGTH") or 0)
            except ValueError:
                n = 0
            if n > self._max:
                raise HTTPError(413, "Request is larger than the upload limit.")
            self._body = self.environ["wsgi.input"].read(n) if n else b""
        return self._body

    def form_list(self, name: str) -> list[str]:
        """All values of a repeated form field (e.g. several checked checkboxes)."""
        if self.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            return urllib.parse.parse_qs(self.body.decode("utf-8", "replace"), keep_blank_values=True).get(name, [])
        v = self.form.get(name)
        return v if isinstance(v, list) else ([v] if v else [])

    @property
    def form(self) -> dict:
        if self._form is None:
            ctype = self.headers.get("content-type", "")
            if ctype.startswith("application/x-www-form-urlencoded"):
                self._form = {k: v[0] for k, v in urllib.parse.parse_qs(self.body.decode("utf-8", "replace"),
                                                                         keep_blank_values=True).items()}
            elif ctype.startswith("multipart/form-data"):
                self._form = {}
                msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                    b"Content-Type: " + ctype.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + self.body)
                for part in msg.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    if not name:
                        continue
                    filename = part.get_filename()
                    payload = part.get_payload(decode=True) or b""
                    if filename is not None:
                        self.files[name] = UploadedFile(filename, payload, part.get_content_type())
                    else:
                        self._form[name] = payload.decode("utf-8", "replace")
            elif ctype.startswith("application/json"):
                try:
                    self._form = json.loads(self.body or b"{}")
                except ValueError:
                    raise HTTPError(400, "Invalid JSON.") from None
                if not isinstance(self._form, dict):
                    raise HTTPError(400, "Expected a JSON object.")
            else:
                self._form = {}
        return self._form


class Response:
    def __init__(self, body: str | bytes = "", status: int = 200, content_type: str = "text/html; charset=utf-8",
                 headers: list | None = None):
        self.body = body.encode() if isinstance(body, str) else body
        self.status = status
        self.headers = [("Content-Type", content_type)] + (headers or [])

    def set_cookie(self, name: str, value: str, *, max_age: int | None = None, secure: bool = False, http_only: bool = True,
                   same_site: str = "Lax", path: str = "/"):
        parts = [f"{name}={value}", f"Path={path}", f"SameSite={same_site}"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if secure:
            parts.append("Secure")
        if http_only:
            parts.append("HttpOnly")
        self.headers.append(("Set-Cookie", "; ".join(parts)))
        return self

    def delete_cookie(self, name: str):
        self.headers.append(("Set-Cookie", f"{name}=; Path=/; Max-Age=0; SameSite=Lax"))
        return self


def redirect(location: str, status: int = 303) -> Response:
    if not location.startswith("/") or location.startswith("//"):
        location = "/"
    return Response("", status, headers=[("Location", location)])


def json_response(obj, status: int = 200) -> Response:
    return Response(json.dumps(obj, default=str), status, "application/json")


def security_headers(resp: Response, secure: bool) -> None:
    resp.headers += [("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                     ("Referrer-Policy", "same-origin"), ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
                     ("Cache-Control", "no-store")]
    if secure:
        resp.headers.append(("Strict-Transport-Security", "max-age=31536000"))
