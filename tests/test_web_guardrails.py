from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import privacy_guardian.web_app as web_app


app = web_app.app


def asgi_request(
    method: str,
    path: str,
    body: bytes = b"",
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
    host: str = "localhost",
    response_headers_out: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    async def run() -> tuple[int, bytes]:
        response_status = 500
        response_body = bytearray()
        response_headers: dict[str, str] = {}
        headers = [(b"host", host.encode())]
        if content_type:
            headers.append((b"content-type", content_type.encode()))
        for name, value in (extra_headers or {}).items():
            headers.append((name.lower().encode(), value.encode()))
        headers.append((b"content-length", str(len(body)).encode()))

        request_sent = False
        response_complete = asyncio.Event()

        async def receive() -> dict[str, object]:
            nonlocal request_sent
            if request_sent:
                # Keep the mock connection open until the entire response has been sent.
                await response_complete.wait()
                return {"type": "http.disconnect"}
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, object]) -> None:
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = int(message["status"])
                response_headers.update(
                    (name.decode().lower(), value.decode())
                    for name, value in message.get("headers", [])
                )
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    response_complete.set()

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers,
            "scheme": "http",
            "server": ("localhost", 80),
            "client": ("127.0.0.1", 12345),
            "root_path": "",
        }
        await app(scope, receive, send)
        if response_headers_out is not None:
            response_headers_out.update(response_headers)
        return response_status, bytes(response_body)

    return asyncio.run(run())


def multipart_body(
    mode: str,
    *,
    filename: str = "documento.txt",
    content: bytes = b"Mario Rossi",
    passphrase: str | None = None,
) -> tuple[bytes, str]:
    boundary = "web-guardrail-test"
    passphrase_part = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"passphrase\"\r\n\r\n{passphrase}\r\n"
        if passphrase is not None
        else ""
    )
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"mode\"\r\n\r\n{mode}\r\n"
        f"{passphrase_part}"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def restore_multipart_body(text: str, passphrase: str, mapping: bytes) -> tuple[bytes, str]:
    boundary = "web-restore-test"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"text\"\r\n\r\n{text}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"passphrase\"\r\n\r\n{passphrase}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"mapping\"; filename=\"mappa.omissis-map\"\r\n"
        "Content-Type: application/json\r\n\r\n"
    ).encode() + mapping + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


class WebGuardrailsTest(unittest.TestCase):
    @staticmethod
    def text_body() -> bytes:
        return json.dumps({"text": "Mario Rossi", "mode": "standard"}).encode()

    def test_health_exposes_only_web_modes(self) -> None:
        status, body = asgi_request("GET", "/api/health")

        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertNotIn("reversible", payload["modes"])
        self.assertNotIn("reversible", payload["mode_notes"])

    def test_reversible_text_is_rejected(self) -> None:
        body = json.dumps({"text": "Mario Rossi", "mode": "reversible", "passphrase": "segreta"}).encode()
        status, response_body = asgi_request("POST", "/api/anonymize", body, "application/json")
        self.assertEqual(status, 400)
        self.assertIn("solo nell'app desktop", json.loads(response_body)["detail"])

    def test_restore_is_rejected_in_web_app(self) -> None:
        restore_body, content_type = restore_multipart_body("<PERSONA_1>", "segreta", b"not-used")
        status, response_body = asgi_request("POST", "/api/restore", restore_body, content_type)

        self.assertEqual(status, 400)
        self.assertIn("app desktop", json.loads(response_body)["detail"])

    def test_restore_is_not_exposed(self) -> None:
        body, content_type = restore_multipart_body("<PERSONA_1>", "segreta", b"not-json")
        status, response_body = asgi_request("POST", "/api/restore", body, content_type)

        self.assertEqual(status, 400)
        self.assertIn("app desktop", json.loads(response_body)["detail"])

    def test_cross_site_browser_posts_are_rejected_even_with_ui_header(self) -> None:
        body, content_type = multipart_body("standard")
        browser_headers = (
            {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
            {"Origin": "null", "Sec-Fetch-Site": "none"},
        )
        for headers in browser_headers:
            with self.subTest(headers=headers):
                status, response_body = asgi_request(
                    "POST",
                    "/api/analyze-document",
                    body,
                    content_type,
                    {**headers, "X-OMISSIS-Request": "web-ui"},
                )

                self.assertEqual(status, 403)
                self.assertIn("origine", json.loads(response_body)["detail"].lower())

    def test_same_origin_browser_posts_require_ui_header(self) -> None:
        browser_headers = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}
        status, _ = asgi_request(
            "POST", "/api/analyze", self.text_body(), "application/json", browser_headers
        )
        self.assertEqual(status, 403)

        status, _ = asgi_request(
            "POST",
            "/api/analyze",
            self.text_body(),
            "application/json",
            {**browser_headers, "X-OMISSIS-Request": "web-ui"},
        )
        self.assertEqual(status, 200)

        body, content_type = multipart_body("standard")
        status, _ = asgi_request(
            "POST",
            "/api/analyze-document",
            body,
            content_type,
            {**browser_headers, "X-OMISSIS-Request": "web-ui"},
        )
        self.assertEqual(status, 200)

    def test_non_browser_api_client_without_origin_remains_supported(self) -> None:
        status, _ = asgi_request("POST", "/api/analyze", self.text_body(), "application/json")

        self.assertEqual(status, 200)

    def test_unconfigured_network_host_is_rejected(self) -> None:
        status, response_body = asgi_request("GET", "/api/health", host="rebound.evil.example")

        self.assertEqual(status, 400)
        self.assertIn("Host", json.loads(response_body)["detail"])

    def test_configured_network_host_is_accepted(self) -> None:
        with patch.object(web_app, "ALLOWED_HOSTS", web_app.ALLOWED_HOSTS | {"omissis.example"}):
            status, _ = asgi_request("GET", "/api/health", host="omissis.example")

        self.assertEqual(status, 200)

    def test_processing_admission_limit_returns_429(self) -> None:
        with patch.object(
            web_app,
            "_processing_active",
            web_app.MAX_CONCURRENT_PROCESSING,
        ):
            status, response_body = asgi_request(
                "POST", "/api/analyze", self.text_body(), "application/json"
            )

        self.assertEqual(status, 429)
        self.assertIn("Troppe elaborazioni", json.loads(response_body)["detail"])

    def test_text_processing_runs_outside_the_event_loop_thread(self) -> None:
        caller_thread = threading.get_ident()
        worker_threads: list[int] = []

        def fake_analyze(text: str, mode: str):
            worker_threads.append(threading.get_ident())
            return []

        with patch.object(web_app.engine, "analyze", side_effect=fake_analyze):
            status, _ = asgi_request(
                "POST", "/api/analyze", self.text_body(), "application/json"
            )

        self.assertEqual(status, 200)
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], caller_thread)

    def test_internal_error_response_keeps_privacy_headers(self) -> None:
        response = asyncio.run(
            web_app.generic_error_handler(None, RuntimeError("synthetic failure"))
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.headers["cache-control"], "no-store, max-age=0")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])

    def test_document_endpoints_reject_reversible_pdf(self) -> None:
        for path in ("/api/analyze-document", "/api/anonymize-document"):
            body, content_type = multipart_body("reversible", filename="documento.pdf", passphrase="segreta")
            status, response_body = asgi_request("POST", path, body, content_type)

            self.assertEqual(status, 400)
            self.assertIn("app desktop", json.loads(response_body)["detail"])

    def test_document_output_is_bounded_before_base64_encoding(self) -> None:
        body, content_type = multipart_body("standard")
        oversized = SimpleNamespace(
            filename="documento_anonimizzato.txt",
            data=b"x" * 11,
            text="",
            findings=[],
        )
        with patch.object(web_app, "MAX_WEB_OUTPUT_BYTES", 10):
            with patch.object(web_app, "load_document", return_value=SimpleNamespace(text="")):
                with patch.object(web_app, "anonymize_loaded_document", return_value=oversized):
                    status, response_body = asgi_request(
                        "POST", "/api/anonymize-document", body, content_type
                    )

        self.assertEqual(status, 413)
        self.assertIn("limite web", json.loads(response_body)["detail"])

    def test_static_ui_hides_reversible_flow_and_uses_safe_processing_fallback(self) -> None:
        html = asgi_request("GET", "/")[1].decode()
        javascript = asgi_request("GET", "/static/app.js")[1].decode()
        stylesheet = "\n".join(
            asgi_request("GET", "/static/styles.css")[1].decode().splitlines()
        )

        self.assertNotIn('value="reversible"', html)
        self.assertIn('Elaborazione sul server OMISSIS configurato.', html)
        self.assertIn("location.hostname", javascript)
        self.assertIn("i dati restano sul dispositivo", javascript)
        self.assertIn("i dati vengono inviati a questo server", javascript)
        self.assertEqual(html.count('id="primary-action"'), 1)
        self.assertNotIn('id="analyze-btn"', html)
        self.assertNotIn('id="anonymize-btn"', html)
        for step in ("load", "analyze", "review", "protect", "use"):
            self.assertIn(f'data-step="{step}"', html)
        self.assertIn("prefers-reduced-motion: reduce", stylesheet)
        self.assertIn(".action-stage.is-compact", stylesheet)
        self.assertIn(".workflow-steps {\n    grid-template-columns: 1fr;", stylesheet)
        self.assertIn("findingsSection.scrollIntoView", javascript)
        self.assertIn('"X-OMISSIS-Request": "web-ui"', javascript)

    def test_docker_quickstart_binds_only_to_host_loopback(self) -> None:
        root = Path(__file__).resolve().parents[1]
        readme = root.joinpath("README.md").read_text(encoding="utf-8")

        self.assertIn("docker run --rm -p 127.0.0.1:8080:8080", readme)
        self.assertNotIn("docker run --rm -p 8080:8080", readme)
