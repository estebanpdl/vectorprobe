from datetime import datetime, timezone
from email.utils import format_datetime
from io import BytesIO
from unittest.mock import patch
import zlib

from vectorprobe.blueprint.recipe import web_url
from vectorprobe.blueprint.transport import FetchError, _body, exchange, public_address
from .fixtures import ARTICLE, OTHER, PAGE, SITE, CaptureCase, result


class TransportTests(CaptureCase):
    def test_each_redirect_is_scoped_resolved_and_pinned(self):
        recipe = self.recipe(extra=f'redirect_origins = ["{OTHER}"]\n')
        calls = []
        def resolver(host, port, seconds):
            calls.append((host, port))
            return ["93.184.216.34"] if host == "source.test" else ["1.1.1.1"]
        client = self.client(recipe, resolve_host=resolver)
        dest = OTHER + "/final"
        self.wire.responses.update({PAGE: result(b"", 302, {"location": dest}), dest: result(ARTICLE)})
        response = client.get(PAGE, {SITE, OTHER})
        self.assertEqual(response.body, ARTICLE)
        self.assertEqual(calls, [("source.test", 443), ("redirect.test", 443)])
        self.assertEqual([(h["status"], h["address"]) for h in response.history],
                         [(302, "93.184.216.34"), (200, "1.1.1.1")])
        with self.assertRaises(FetchError) as caught:
            client.get(PAGE, {SITE})
        self.assertEqual(caught.exception.outcome, "out_of_scope")
        self.assertEqual(len(caught.exception.history), 1)
        self.assertEqual(self.wire.counts[dest], 1)

    def test_all_dns_answers_are_validated_before_connecting_including_on_redirect(self):
        recipe = self.recipe()
        self.wire.responses[PAGE] = result(b"", 302, {"location": "/other"})
        answers = iter([["1.1.1.1"], ["1.1.1.1", "10.0.0.1"]])
        client = self.client(recipe, resolve_host=lambda *args: next(answers))
        with self.assertRaises(FetchError) as caught:
            client.get(PAGE, {SITE})
        self.assertEqual(caught.exception.outcome, "unsafe_destination")
        self.assertEqual(len(self.wire.calls), 1)
        self.assertEqual(len(caught.exception.history), 1)
        for ip in ("127.0.0.1", "::1", "224.0.0.1", "169.254.1.1", "::ffff:127.0.0.1", "64:ff9b::7f00:1"):
            with self.subTest(ip=ip), self.assertRaises(FetchError):
                public_address(ip)

    def test_numeric_socket_pin_and_tls_hostname_survive_to_the_wire(self):
        with (patch("vectorprobe.blueprint.transport.socket.socket") as socket_factory,
              patch("vectorprobe.blueprint.transport.ssl.create_default_context") as tls,
              patch("vectorprobe.blueprint.transport.http.client.HTTPConnection") as http):
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = None
            response.read.return_value = b"body"
            secure = tls.return_value.wrap_socket.return_value
            self.assertEqual(exchange(PAGE + "?v=2", "93.184.216.34", 2, 8000)[2], b"body")
            raw = socket_factory.return_value
            raw.connect.assert_called_once_with(("93.184.216.34", 443))
            tls.return_value.wrap_socket.assert_called_once_with(raw, server_hostname="source.test",
                                                                 do_handshake_on_connect=False)
            secure.do_handshake.assert_called_once()
            self.assertIs(http.return_value.sock, secure)
            args, kwargs = http.return_value.request.call_args
            self.assertEqual(args, ("GET", "/garden?v=2"))
            self.assertEqual(kwargs["headers"]["Host"], "source.test")
            self.assertNotIn("Cookie", kwargs["headers"])

    def test_pacing_and_retry_after_survive_across_requests_without_unbounded_wait(self):
        self.wire.responses.update({PAGE: result(b"", 429, {"retry-after": "7"})})
        recipe = self.recipe(extra="[limits]\ntimeout_seconds=10\ninterval_seconds=2\n")
        client = self.client(recipe, wall_time=lambda: 1000)
        for url in [PAGE, SITE + "/next", OTHER + "/prompt", SITE + "/last"]:
            client.get(url, {SITE, OTHER})
        self.assertEqual([call[2] for call in self.wire.calls], [10, 17, 17, 19])
        date = format_datetime(datetime.fromtimestamp(1300, timezone.utc), usegmt=True)
        self.wire.responses[PAGE] = result(b"", 503, {"retry-after": date})
        client.get(PAGE, {SITE})
        now = self.wire.now
        with self.assertRaises(FetchError) as caught:
            client.get(PAGE, {SITE})
        self.assertEqual(caught.exception.outcome, "throttled")
        self.assertEqual(self.wire.now, now)

    def test_bounds_cover_redirect_count_and_aggregate_bytes_and_elapsed_time(self):
        recipe = self.recipe(extra="[limits]\nmax_redirects=1\nmax_bytes=5\ntimeout_seconds=3\n")
        client = self.client(recipe)
        self.wire.responses[PAGE] = result(b"xx", 302, {"location": PAGE})
        with self.assertRaises(FetchError) as caught:
            client.get(PAGE, {SITE})
        self.assertEqual(caught.exception.outcome, "redirect_limit")
        self.assertEqual(len(caught.exception.history), 2)
        self.wire.responses[PAGE] = result(b"too many")
        with self.assertRaises(FetchError) as caught:
            client.get(PAGE, {SITE})
        self.assertEqual(caught.exception.outcome, "size_limit")
        def slow(*args):
            self.wire.sleep(5)
            return 200, {}, b"", 0
        client.send = slow
        with self.assertRaises(FetchError) as caught:
            client.get(OTHER + "/x", {OTHER})
        self.assertEqual(caught.exception.outcome, "timeout")

    def test_response_size_covers_encoded_and_decoded_bytes(self):
        class Body(BytesIO):
            def getheader(self, key):
                return "deflate" if key == "Content-Encoding" else None
        payload = zlib.compress(b"x" * 150)
        self.assertEqual(_body(Body(payload), 150), (b"x" * 150, 150))
        with self.assertRaises(FetchError) as caught:
            _body(Body(payload), 50)
        self.assertEqual(caught.exception.outcome, "size_limit")

    def test_truncated_declared_entity_and_zero_redirect_budget(self):
        class Partial(BytesIO):
            status = 200
            chunked = False

            def getheader(self, key):
                return "15" if key == "Content-Length" else None

        with self.assertRaises(FetchError) as caught:
            _body(Partial(b"partial"), 200)
        self.assertEqual(caught.exception.outcome, "invalid_response")
        recipe = self.recipe(extra="[limits]\nmax_redirects=0\nmax_subresources=0\n")
        self.wire.responses[PAGE] = result(b"", 302, {"location": "/next"})
        with self.assertRaises(FetchError) as caught:
            self.client(recipe).get(PAGE, {SITE})
        self.assertEqual(caught.exception.outcome, "redirect_limit")
        self.assertEqual(self.wire.counts[PAGE], 1)
        self.assertNotIn(SITE + "/next", self.wire.counts)

    def test_url_normalization_keeps_named_bytes_separate(self):
        self.assertEqual(web_url("https://SOURCE.test:443/café?q=ñ#section"), SITE + "/caf%C3%A9?q=%C3%B1")
        for value in ["https://src.test:0/a", "https://bad.test\\part", "http://[::1", "ssh://host.test/a"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                web_url(value)
