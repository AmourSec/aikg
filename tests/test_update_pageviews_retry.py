from __future__ import annotations

import gzip
import unittest
from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from scripts import update_pageviews

ENDPOINT = "https://amoursec.goatcounter.com/api/v0/stats/hits"


class TruncatedResponse:
    """Stand-in for a response whose chunked body is cut off mid-read."""

    def __enter__(self) -> TruncatedResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def read(self) -> bytes:
        raise IncompleteRead(b'{"hits":[{"path_id":1,')


class GzipResponse:
    """Stand-in for a gzip-compressed JSON response."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.headers = {"Content-Encoding": "gzip"}

    def __enter__(self) -> GzipResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def read(self) -> bytes:
        return self.payload


class UpdatePageviewsRetryTests(unittest.TestCase):
    def test_request_json_retries_transient_404_then_succeeds(self) -> None:
        # Given GoatCounter returns one transient 404 before a valid response
        transient_error = HTTPError(
            ENDPOINT,
            404,
            "Not Found",
            {},
            BytesIO(b"<html><title>GoatCounter Error!</title></html>"),
        )
        response = BytesIO(b'{"hits":[],"total":0,"more":false}')

        # When the API request is made
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=(transient_error, response),
            ) as opener,
            patch("time.sleep", return_value=None),
        ):
            try:
                result = update_pageviews.request_json(ENDPOINT, {}, "secret")
            except update_pageviews.GoatCounterHttpError:
                result = None

        # Then the retry returns the successful response
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(result, {"hits": [], "total": 0, "more": False})

    def test_request_json_stops_after_three_transient_failures(self) -> None:
        # Given GoatCounter keeps returning a retryable server error
        responses = tuple(
            HTTPError(
                ENDPOINT,
                503,
                "Service Unavailable",
                {},
                BytesIO(b'{"error":"temporarily unavailable"}'),
            )
            for _ in range(3)
        )

        # When the API request exhausts its retry budget
        # Then the final failure remains visible after exactly three attempts
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=responses,
            ) as opener,
            patch("time.sleep", return_value=None),
            self.assertRaises(update_pageviews.GoatCounterHttpError) as caught,
        ):
            update_pageviews.request_json(ENDPOINT, {}, "secret")

        self.assertEqual(opener.call_count, 3)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(caught.exception.detail, "temporarily unavailable")

    def test_request_json_retries_incomplete_read_then_succeeds(self) -> None:
        # Given a chunked response body is truncated during read
        response = BytesIO(b'{"hits":[],"total":0,"more":false}')

        # When the API request is made
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=(TruncatedResponse(), response),
            ) as opener,
            patch("time.sleep", return_value=None),
        ):
            result = update_pageviews.request_json(ENDPOINT, {}, "secret")

        # Then the truncated transfer is retried and the body is parsed
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(result, {"hits": [], "total": 0, "more": False})

    def test_request_json_retries_url_error_then_succeeds(self) -> None:
        # Given the connection fails before a response is created
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=(URLError("connection reset"), BytesIO(b"{}")),
            ) as opener,
            patch("time.sleep", return_value=None),
        ):
            result = update_pageviews.request_json(ENDPOINT, {}, "secret")

        # Then the transfer is retried instead of aborting the run
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(result, {})

    def test_request_json_decodes_gzip_body(self) -> None:
        # Given the server honours Accept-Encoding: gzip
        payload = gzip.compress(b'{"hits":[],"more":false}')

        # When the API request is made
        with patch.object(
            update_pageviews,
            "urlopen",
            return_value=GzipResponse(payload),
        ):
            result = update_pageviews.request_json(ENDPOINT, {}, "secret")

        # Then the compressed body is inflated before parsing
        self.assertEqual(result, {"hits": [], "more": False})

    def test_request_json_retries_truncated_gzip_then_succeeds(self) -> None:
        # Given the gzip stream is cut off mid-transfer
        payload = gzip.compress(b'{"hits":[],"more":false}')
        truncated = GzipResponse(payload[: len(payload) // 2])

        # When the API request is made
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=(truncated, GzipResponse(payload)),
            ) as opener,
            patch("time.sleep", return_value=None),
        ):
            result = update_pageviews.request_json(ENDPOINT, {}, "secret")

        # Then the truncated stream is retried instead of aborting
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(result, {"hits": [], "more": False})

    def test_request_json_raises_after_network_retries_are_exhausted(self) -> None:
        errors = tuple(ConnectionResetError("reset") for _ in range(3))

        # When the retry budget is exhausted
        # Then the failure surfaces as a GoatCounter data error
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=errors,
            ) as opener,
            patch("time.sleep", return_value=None),
            self.assertRaises(update_pageviews.GoatCounterDataError) as caught,
        ):
            update_pageviews.request_json(ENDPOINT, {}, "secret")

        self.assertEqual(opener.call_count, 3)
        self.assertIn("failed after retries", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
