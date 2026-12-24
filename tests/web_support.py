"""A minimal browser for tests that drive the real app over ASGI."""

import re
import secrets
from collections.abc import Mapping, Sequence
from http.cookies import SimpleCookie
from urllib.parse import urlencode

from starlette.applications import Starlette

from asgi_support import Response, call

PASSWORD = "correct horse battery staple"
ORIGIN = b"http://testserver"
HOST = b"testserver"


class Client:
    """A minimal browser: keeps cookies, sends Host and Origin like a real one."""

    def __init__(self, app: Starlette, state: Mapping[str, object]) -> None:
        self.app = app
        self.state = dict(state)
        self.cookies: dict[str, str] = {}

    async def get(self, path: str) -> Response:
        return await self._send("GET", path, b"", [])

    async def post(
        self,
        path: str,
        fields: Mapping[str, str] | Sequence[tuple[str, str]],
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> Response:
        body = urlencode(fields).encode()
        headers = [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
            *(extra_headers if extra_headers is not None else [(b"origin", ORIGIN)]),
        ]
        return await self._send("POST", path, body, headers)

    async def post_multipart(
        self,
        path: str,
        fields: Mapping[str, str] | Sequence[tuple[str, str]],
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> Response:
        """As a browser sends a form with enctype="multipart/form-data"."""
        boundary = secrets.token_hex(16)
        items = fields.items() if isinstance(fields, Mapping) else fields
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n'
            f"\r\n{value}\r\n"
            for name, value in items
        ]
        body = ("".join(parts) + f"--{boundary}--\r\n").encode()
        headers = [
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
            (b"content-length", str(len(body)).encode()),
            (b"origin", ORIGIN),
            *(extra_headers or []),
        ]
        return await self._send("POST", path, body, headers)

    async def post_file(
        self,
        path: str,
        fields: Mapping[str, str],
        file: tuple[str, str, bytes],
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> Response:
        """A multipart form with one file: (field name, file name, content)."""
        boundary = secrets.token_hex(16).encode()
        body = b""
        for name, value in fields.items():
            body += (
                b"--" + boundary + b"\r\n"
                b'Content-Disposition: form-data; name="' + name.encode() + b'"\r\n'
                b"\r\n" + value.encode() + b"\r\n"
            )
        field_name, file_name, content = file
        body += (
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="' + field_name.encode() + b'";'
            b' filename="' + file_name.encode() + b'"\r\n'
            b"Content-Type: application/octet-stream\r\n"
            b"\r\n" + content + b"\r\n"
            b"--" + boundary + b"--\r\n"
        )
        headers = [
            (b"content-type", b"multipart/form-data; boundary=" + boundary),
            (b"content-length", str(len(body)).encode()),
            (b"origin", ORIGIN),
            *(extra_headers or []),
        ]
        return await self._send("POST", path, body, headers)

    async def _send(
        self, method: str, path: str, body: bytes, headers: list[tuple[bytes, bytes]]
    ) -> Response:
        path, _, query = path.partition("?")
        all_headers = [(b"host", HOST), *headers]
        if self.cookies:
            cookie = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            all_headers.append((b"cookie", cookie.encode()))
        response = await call(
            self.app,
            method,
            path,
            query=query.encode(),
            headers=all_headers,
            state=self.state,
            body=body,
        )
        for header in response.set_cookies:
            for name, morsel in SimpleCookie(header).items():
                if morsel["max-age"] == "0" or not morsel.value.strip('"'):
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = morsel.value
        return response

    async def csrf(self) -> str:
        page = await self.get("/login")
        found = re.search(rb'name="csrf_token" value="([^"]+)"', page.body)
        assert found is not None
        return found.group(1).decode()

    async def login(self, username: str, password: str = PASSWORD) -> Response:
        token = await self.csrf()
        return await self.post(
            "/login",
            {"csrf_token": token, "username": username, "password": password},
        )


async def csrf_from(page: Response) -> str:
    found = re.search(rb'name="csrf_token" value="([^"]+)"', page.body)
    assert found is not None
    return found.group(1).decode()
