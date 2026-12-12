#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

# ─── How to run ───
# 1. Install uv (if not installed):
#      curl -LsSf https://astral.sh/uv/install.sh | sh
# 2. Run directly (no venv or pip install needed):
#      uv run scripts/update_pageviews.py
# 3. Or run with Python 3.12+:
#      python3 scripts/update_pageviews.py
# ──────────────────

from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from typing import Final, TypeAlias
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API_ROOT: Final = "https://{site_code}.goatcounter.com/api/v0"
PAGE_SIZE: Final = 100
WINDOW_START: Final = "2019-01-01T00:00:00Z"
MAX_PAGES_PER_WINDOW: Final = 3
RETRY_DELAYS: Final = (2.0, 5.0)
SNAPSHOT_PATH: Final = Path("docs/assets/data/pageviews.json")
JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
QueryValue: TypeAlias = str | int | tuple[int, ...]
JsonRequester: TypeAlias = Callable[[str, dict[str, QueryValue], str], JsonValue]


@dataclass(frozen=True, slots=True)
class GoatCounterDataError(Exception):
    reason: str

    def __str__(self) -> str:
        return self.reason


@dataclass(frozen=True, slots=True)
class GoatCounterHttpError(Exception):
    status_code: int
    detail: str

    def __str__(self) -> str:
        return f"GoatCounter API returned HTTP {self.status_code}: {self.detail}"


def normalize_path(value: str) -> str:
    path = urlsplit(value).path or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    if path != "/" and not path.endswith("/"):
        path = f"{path}/"
    return path


def request_json(
    url: str,
    params: dict[str, QueryValue],
    api_key: str,
) -> JsonValue:
    query = urlencode(params, doseq=True)
    suffix = f"?{query}" if query else ""
    request = Request(
        f"{url}{suffix}",
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Authorization": f"Bearer {api_key}",
        },
    )
    attempt = 0
    while True:
        try:
            with urlopen(request, timeout=120) as response:
                body = response.read()
                headers = getattr(response, "headers", None)
                encoding = headers.get("Content-Encoding") if headers is not None else None
                if encoding == "gzip":
                    body = gzip.decompress(body)
        except HTTPError as error:
            body = error.read().decode("utf-8", errors="replace").strip()
            detail = body or str(error.reason)
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("error"), str):
                detail = payload["error"]
            retryable = error.code in {404, 429} or error.code >= 500
            if retryable and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            raise GoatCounterHttpError(error.code, detail[:500]) from error
        except (
            URLError,
            TimeoutError,
            ConnectionResetError,
            IncompleteRead,
            HTTPException,
            gzip.BadGzipFile,
            EOFError,
        ) as error:
            if attempt >= len(RETRY_DELAYS):
                raise GoatCounterDataError(
                    f"GoatCounter request failed after retries: {error}",
                ) from error
            time.sleep(RETRY_DELAYS[attempt])
            attempt += 1
            continue
        return json.loads(body)


def _utc_hour(value: datetime) -> str:
    rounded = value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return rounded.isoformat().replace("+00:00", "Z")


def month_windows(floor: str, end: datetime) -> Iterator[tuple[str, str]]:
    cursor = (
        datetime.fromisoformat(floor)
        .astimezone(UTC)
        .replace(minute=0, second=0, microsecond=0)
    )
    end_at = end.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    while cursor < end_at:
        if cursor.month == 12:
            next_month = cursor.replace(year=cursor.year + 1, month=1, day=1)
        else:
            next_month = cursor.replace(month=cursor.month + 1, day=1)
        yield _utc_hour(cursor), _utc_hour(min(next_month, end_at))
        cursor = next_month


def fetch_pageviews(
    api_key: str,
    site_code: str,
    request_json: JsonRequester = request_json,
    page_size: int = PAGE_SIZE,
    now: datetime | None = None,
    window_start: str = WINDOW_START,
) -> dict[str, int]:
    if page_size <= 0 or page_size > 100:
        raise GoatCounterDataError("GoatCounter page size must be between 1 and 100")

    pages: dict[str, int] = {}
    malformed_hits = 0
    truncated_windows = 0
    endpoint = f"{API_ROOT.format(site_code=site_code)}/stats/hits"
    end_at = now or datetime.now(UTC)
    for start, end in month_windows(window_start, end_at):
        excluded_path_ids: list[int] = []
        fetched_pages = 0
        while True:
            params: dict[str, QueryValue] = {
                "start": start,
                "end": end,
                "limit": page_size,
            }
            if excluded_path_ids:
                params["exclude_paths"] = tuple(excluded_path_ids)
            response = request_json(endpoint, params, api_key)
            if not isinstance(response, dict):
                raise GoatCounterDataError("GoatCounter hits response must be an object")
            hits = response.get("hits")
            more = response.get("more")
            if not isinstance(hits, list) or type(more) is not bool:
                raise GoatCounterDataError("GoatCounter hits response is invalid")
            fetched_pages += 1

            new_path_ids = 0
            for hit in hits:
                if not isinstance(hit, dict):
                    print(
                        "warning: malformed hit (not an object), skipping",
                        file=sys.stderr,
                    )
                    malformed_hits += 1
                    continue
                path_id = hit.get("path_id")
                path_name = hit.get("path")
                count = hit.get("count")
                event = hit.get("event")
                if (
                    type(path_id) is not int
                    or path_id < 0
                    or not isinstance(path_name, str)
                    or type(count) is not int
                    or count < 0
                    or type(event) is not bool
                ):
                    print(
                        f"warning: malformed hit path_id={path_id!r}, "
                        f"path={path_name!r}, count={count!r}, event={event!r}, "
                        "skipping",
                        file=sys.stderr,
                    )
                    malformed_hits += 1
                    continue
                if path_id in excluded_path_ids:
                    print(
                        f"warning: duplicate path_id {path_id}, skipping",
                        file=sys.stderr,
                    )
                    continue
                excluded_path_ids.append(path_id)
                new_path_ids += 1
                if event:
                    continue
                path = normalize_path(path_name)
                pages[path] = pages.get(path, 0) + count

            if not more:
                break
            if new_path_ids == 0:
                print(
                    f"warning: window {start}: server stopped honouring "
                    "exclude_paths, moving on",
                    file=sys.stderr,
                )
                truncated_windows += 1
                break
            if fetched_pages >= MAX_PAGES_PER_WINDOW:
                print(
                    f"warning: window {start}: page cap reached "
                    f"({len(excluded_path_ids)} paths), remaining tail ignored",
                    file=sys.stderr,
                )
                truncated_windows += 1
                break

    if truncated_windows:
        print(
            f"warning: {truncated_windows} window(s) truncated",
            file=sys.stderr,
        )
    if malformed_hits:
        print(
            f"warning: skipped {malformed_hits} malformed hit(s)",
            file=sys.stderr,
        )
    return dict(sorted(pages.items()))


def write_snapshot(
    target: Path,
    pages: dict[str, int],
    now: datetime | None = None,
) -> bool:
    current = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    if isinstance(current, dict) and current.get("pages") == pages:
        return False

    timestamp = now or datetime.now(ZoneInfo("Asia/Taipei"))
    payload = {
        "schema_version": 1,
        "updated_at": timestamp.isoformat(timespec="seconds"),
        "pages": dict(sorted(pages.items())),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            delete=False,
        ) as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            temporary = Path(handle.name)
        temporary.replace(target)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return True


def sync_snapshot(
    target: Path,
    api_key: str,
    site_code: str,
    request_json: JsonRequester = request_json,
    now: datetime | None = None,
    window_start: str = WINDOW_START,
) -> bool:
    pages = fetch_pageviews(
        api_key,
        site_code,
        request_json=request_json,
        now=now,
        window_start=window_start,
    )
    return write_snapshot(target, pages)


def main() -> int:
    api_key = os.environ.get("GOATCOUNTER_API_KEY")
    site_code = os.environ.get("GOATCOUNTER_SITE_CODE")
    if not api_key or not site_code:
        raise SystemExit(
            "GOATCOUNTER_API_KEY and GOATCOUNTER_SITE_CODE are required",
        )
    changed = sync_snapshot(SNAPSHOT_PATH, api_key, site_code)
    print("Pageview snapshot updated" if changed else "Pageview snapshot unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
