from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from scripts import update_pageviews


class UpdatePageviewsTests(unittest.TestCase):
    def test_request_json_exposes_non_retryable_http_error_details(self) -> None:
        # Given GoatCounter returns a structured HTTP error
        response = HTTPError(
            "https://amoursec.goatcounter.com/api/v0/stats/hits",
            401,
            "Unauthorized",
            {},
            BytesIO(b'{"error":"site not found"}'),
        )

        # When the API request is made
        # Then the failure retains the status and safe response detail
        with (
            patch.object(
                update_pageviews,
                "urlopen",
                side_effect=response,
            ) as opener,
            self.assertRaises(update_pageviews.GoatCounterHttpError) as caught,
        ):
            update_pageviews.request_json(
                "https://amoursec.goatcounter.com/api/v0/stats/hits",
                {},
                "secret",
            )

        self.assertEqual(opener.call_count, 1)
        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(caught.exception.detail, "site not found")

    def test_normalize_path_merges_clean_urls(self) -> None:
        # Given equivalent clean and decorated article paths
        values = ("", "/docs", "/docs/?q=1#x")

        # When the paths are normalized
        normalized = tuple(update_pageviews.normalize_path(value) for value in values)

        # Then equivalent paths use the canonical trailing-slash form
        self.assertEqual(normalized, ("/", "/docs/", "/docs/"))

    def test_fetch_pageviews_paginates_and_merges_paths(self) -> None:
        # Given two GoatCounter pages containing two spellings of one article path
        calls: list[tuple[str, dict[str, update_pageviews.QueryValue]]] = []

        def fake_request(
            url: str,
            params: dict[str, update_pageviews.QueryValue],
            api_key: str,
        ) -> update_pageviews.JsonValue:
            del api_key
            calls.append((url, params))
            if "exclude_paths" not in params:
                return {
                    "hits": [
                        {
                            "count": 2,
                            "path_id": 11,
                            "path": "/article",
                            "event": False,
                            "title": "Article",
                            "max": 2,
                            "stats": [],
                        },
                        {
                            "count": 99,
                            "path_id": 12,
                            "path": "download",
                            "event": True,
                            "title": "Download",
                            "max": 99,
                            "stats": [],
                        },
                    ],
                    "total": 101,
                    "more": True,
                }
            return {
                "hits": [
                    {
                        "count": 3,
                        "path_id": 13,
                        "path": "/article/",
                        "event": False,
                        "title": "Article",
                        "max": 3,
                        "stats": [],
                    }
                ],
                "total": 3,
                "more": False,
            }

        # When all pages are fetched
        pages = update_pageviews.fetch_pageviews(
            "secret",
            "amoursec",
            request_json=fake_request,
            page_size=100,
            now=datetime(2026, 9, 1, 7, 42, tzinfo=UTC),
        )

        # Then aliases are merged, events are ignored, and returned IDs paginate
        self.assertEqual(pages, {"/article/": 5})
        self.assertEqual(
            calls,
            [
                (
                    "https://amoursec.goatcounter.com/api/v0/stats/hits",
                    {
                        "start": "1970-01-01T00:00:00Z",
                        "end": "2026-09-01T07:00:00Z",
                        "limit": 100,
                    },
                ),
                (
                    "https://amoursec.goatcounter.com/api/v0/stats/hits",
                    {
                        "start": "1970-01-01T00:00:00Z",
                        "end": "2026-09-01T07:00:00Z",
                        "limit": 100,
                        "exclude_paths": (11, 12),
                    },
                ),
            ],
        )

    def test_write_snapshot_keeps_timestamp_when_counts_do_not_change(self) -> None:
        # Given an existing snapshot with unchanged counts
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "pageviews.json"
            target.write_text(
                '{"schema_version":1,"updated_at":"2026-09-01T23:17:00+08:00",'
                '"pages":{"/article/":5}}\n',
                encoding="utf-8",
            )

            # When the same counts are written a day later
            changed = update_pageviews.write_snapshot(
                target,
                {"/article/": 5},
                now=datetime(2026, 9, 2, 23, 17, tzinfo=ZoneInfo("Asia/Taipei")),
            )

            # Then no file change is reported and the original timestamp remains
            self.assertFalse(changed)
            self.assertIn("2026-09-01T23:17:00+08:00", target.read_text())

    def test_malformed_hit_is_skipped_and_valid_counts_are_kept(self) -> None:
        # Given a page mixing one valid hit with one malformed hit
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "pageviews.json"
            target.write_text(
                '{"schema_version":1,"updated_at":null,"pages":{}}\n',
                encoding="utf-8",
            )

            def fake_request(
                url: str,
                params: dict[str, update_pageviews.QueryValue],
                api_key: str,
            ) -> update_pageviews.JsonValue:
                del url, params, api_key
                return {
                    "hits": [
                        {
                            "count": 3,
                            "path_id": 11,
                            "path": "/article/",
                            "event": False,
                        },
                        {
                            "count": "five",
                            "path_id": 12,
                            "path": "/broken/",
                            "event": False,
                        },
                    ],
                    "total": 8,
                    "more": False,
                }

            stderr = io.StringIO()

            # When the snapshot syncs the malformed response
            with redirect_stderr(stderr):
                changed = update_pageviews.sync_snapshot(
                    target,
                    "secret",
                    "amoursec",
                    request_json=fake_request,
                )

            # Then the malformed hit is warned about and skipped
            self.assertTrue(changed)
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(payload["pages"], {"/article/": 3})
            self.assertIn("warning: malformed hit path_id=12", stderr.getvalue())
            self.assertIn("warning: skipped 1 malformed hit(s)", stderr.getvalue())

    def test_duplicate_path_id_is_skipped_without_double_counting(self) -> None:
        # Given a later page repeating a path_id the server failed to exclude
        calls: list[dict[str, update_pageviews.QueryValue]] = []

        def fake_request(
            url: str,
            params: dict[str, update_pageviews.QueryValue],
            api_key: str,
        ) -> update_pageviews.JsonValue:
            del url, api_key
            calls.append(params)
            if len(calls) == 1:
                return {
                    "hits": [
                        {
                            "count": 2,
                            "path_id": 11,
                            "path": "/article",
                            "event": False,
                        }
                    ],
                    "total": 6,
                    "more": True,
                }
            return {
                "hits": [
                    {
                        "count": 2,
                        "path_id": 11,
                        "path": "/article",
                        "event": False,
                    },
                    {
                        "count": 4,
                        "path_id": 13,
                        "path": "/other/",
                        "event": False,
                    },
                ],
                "total": 4,
                "more": False,
            }

        stderr = io.StringIO()

        # When every page is fetched
        with redirect_stderr(stderr):
            pages = update_pageviews.fetch_pageviews(
                "secret",
                "amoursec",
                request_json=fake_request,
            )

        # Then the duplicate is skipped instead of aborting or double counting
        self.assertEqual(pages, {"/article/": 2, "/other/": 4})
        self.assertIn("warning: duplicate path_id 11, skipping", stderr.getvalue())
        self.assertEqual(calls[1]["exclude_paths"], (11,))

    def test_pagination_fails_when_page_cap_is_exceeded(self) -> None:
        # Given GoatCounter always claims another page of fresh path IDs
        issued: list[int] = []

        def fake_request(
            url: str,
            params: dict[str, update_pageviews.QueryValue],
            api_key: str,
        ) -> update_pageviews.JsonValue:
            del url, params, api_key
            path_id = len(issued) + 1
            issued.append(path_id)
            return {
                "hits": [
                    {
                        "count": 1,
                        "path_id": path_id,
                        "path": f"/page-{path_id}/",
                        "event": False,
                    }
                ],
                "total": 1,
                "more": True,
            }

        # When pagination exceeds the safety cap
        # Then the run fails instead of looping forever
        with self.assertRaises(update_pageviews.GoatCounterDataError) as caught:
            update_pageviews.fetch_pageviews(
                "secret",
                "amoursec",
                request_json=fake_request,
            )

        self.assertEqual(len(issued), update_pageviews.MAX_PAGES)
        self.assertIn("exceeded 500 pages", str(caught.exception))

    def test_pagination_rejects_more_without_new_path_ids(self) -> None:
        # Given a GoatCounter response claiming another page without any hits
        def fake_request(
            url: str,
            params: dict[str, update_pageviews.QueryValue],
            api_key: str,
        ) -> update_pageviews.JsonValue:
            del url, params, api_key
            return {"hits": [], "total": 0, "more": True}

        # When the inconsistent response is fetched
        # Then fetching stops instead of looping forever
        with self.assertRaises(update_pageviews.GoatCounterDataError):
            update_pageviews.fetch_pageviews(
                "secret",
                "amoursec",
                request_json=fake_request,
            )

    def test_write_snapshot_uses_stable_schema_and_sorted_paths(self) -> None:
        # Given counts arriving in a non-deterministic order
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "nested" / "pageviews.json"

            # When a new snapshot is written
            changed = update_pageviews.write_snapshot(
                target,
                {"/z/": 1, "/a/": 2},
                now=datetime(2026, 9, 1, 23, 17, tzinfo=ZoneInfo("Asia/Taipei")),
            )

            # Then the schema is complete and paths are written deterministically
            self.assertTrue(changed)
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["updated_at"], "2026-09-01T23:17:00+08:00")
            self.assertEqual(list(payload["pages"]), ["/a/", "/z/"])


if __name__ == "__main__":
    unittest.main()
