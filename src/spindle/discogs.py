"""The Discogs API client. It returns raw JSON; `spindle.normalise` turns that into metadata."""

import time
from collections.abc import Callable
from typing import Any, Self

import httpx

from spindle import __version__

BASE_URL = "https://api.discogs.com"
USER_AGENT = f"spindle/{__version__}"

PER_PAGE = 100
UNCATEGORIZED_FOLDER = 1
ALL_FOLDER = 0

# Pause when this few requests are left in the one minute window.
LOW_REMAINING = 2
LOW_REMAINING_PAUSE = 10.0
MAX_ATTEMPTS = 6
FIRST_BACKOFF = 5.0
MAX_BACKOFF = 60.0

Json = dict[str, Any]


class DiscogsError(Exception):
    """Discogs could not be reached, or refused a request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DiscogsClient:
    def __init__(self, token: str, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._token = token
        self._sleep = sleep
        self._http = httpx.Client(
            headers={"User-Agent": USER_AGENT}, timeout=30.0, follow_redirects=True
        )
        self._username: str | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def release(self, release_id: int) -> Json:
        return self._json("GET", f"/releases/{release_id}")

    def master(self, master_id: int) -> Json:
        return self._json("GET", f"/masters/{master_id}")

    def search(self, *, max_pages: int | None = None, **params: str) -> list[Json]:
        """Every page of a release search, or only the first `max_pages`."""
        return self._pages("/database/search", "results", {"type": "release", **params}, max_pages)

    def username(self) -> str:
        """The name of the token's owner."""
        if self._username is None:
            self._username = self._json("GET", "/oauth/identity")["username"]
        return self._username

    def collection(self) -> list[Json]:
        """Every item in the owner's collection."""
        path = f"/users/{self.username()}/collection/folders/{ALL_FOLDER}/releases"
        return self._pages(path, "releases", {})

    def add_to_collection(self, release_id: int) -> int | None:
        """Add a release to the owner's Uncategorized folder and return the new instance's ID.

        The release has been added once Discogs accepts the request, so a response without the ID
        gives None rather than an error.
        """
        folder = f"/users/{self.username()}/collection/folders/{UNCATEGORIZED_FOLDER}"
        response = self._request("POST", f"{BASE_URL}{folder}/releases/{release_id}")
        try:
            data = response.json()
        except ValueError:
            return None
        instance_id = data.get("instance_id") if isinstance(data, dict) else None
        return instance_id if isinstance(instance_id, int) else None

    def collection_fields(self) -> list[Json]:
        """The fields each collection item has, such as `Media Condition` and `Notes`."""
        return self._json("GET", f"/users/{self.username()}/collection/fields").get("fields") or []

    def collection_copies(self, release_id: int) -> list[Json]:
        """Every copy of one release in the owner's collection; none if it is not owned."""
        path = f"/users/{self.username()}/collection/releases/{release_id}"
        try:
            return self._pages(path, "releases", {})
        except DiscogsError as error:
            if error.status != 404:
                raise
            return []

    def set_collection_field(
        self, folder_id: int, release_id: int, instance_id: int, field_id: int, value: str
    ) -> None:
        """Set one field of one copy in the collection. An empty value clears it."""
        path = (
            f"/users/{self.username()}/collection/folders/{folder_id}/releases/{release_id}"
            f"/instances/{instance_id}/fields/{field_id}"
        )
        self._request("POST", f"{BASE_URL}{path}", json={"value": value})

    def download_image(self, url: str) -> bytes:
        return self._request("GET", url).content

    def _pages(
        self, path: str, key: str, params: dict[str, str], max_pages: int | None = None
    ) -> list[Json]:
        items: list[Json] = []
        page = 1
        while True:
            query = {**params, "per_page": PER_PAGE, "page": page}
            data = self._json("GET", path, params=query)
            items += data[key]
            if page >= data["pagination"]["pages"] or page == max_pages:
                return items
            page += 1

    def _json(self, method: str, path: str, **kwargs: Any) -> Json:
        response = self._request(method, f"{BASE_URL}{path}", **kwargs)
        try:
            data = response.json()
        except ValueError as error:
            raise DiscogsError(f"Discogs sent an unreadable response for {path}") from error
        if not isinstance(data, dict):
            raise DiscogsError(f"Discogs sent an unexpected response for {path}")
        return data

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request, retrying when that is safe.

        A 429 means nothing was done, so it is always retried. After a server or network error a
        POST may have taken effect, so only a GET is retried.
        """
        headers = self._auth_headers(url)
        backoff = FIRST_BACKOFF
        for attempt in range(1, MAX_ATTEMPTS + 1):
            last = attempt == MAX_ATTEMPTS
            wait = backoff
            try:
                response = self._http.request(method, url, headers=headers, **kwargs)
            except httpx.TransportError as error:
                if method != "GET" or last:
                    raise DiscogsError(f"Cannot reach Discogs: {error}") from error
            except (httpx.HTTPError, httpx.InvalidURL) as error:
                raise DiscogsError(f"Request to {url} failed: {error}") from error
            else:
                status = response.status_code
                retry = status == 429 or (status >= 500 and method == "GET")
                if not retry or last:
                    return self._finish(response)
                wait = _retry_after(response) or backoff
            self._sleep(wait)
            backoff = min(backoff * 2, MAX_BACKOFF)
        raise AssertionError("unreachable")

    def _finish(self, response: httpx.Response) -> httpx.Response:
        if not response.is_success:
            status = response.status_code
            hint = " Check the Discogs token." if status == 401 else ""
            url = response.request.url
            raise DiscogsError(f"Discogs returned {status} for {url.host}{url.path}.{hint}", status)
        remaining = response.headers.get("X-Discogs-Ratelimit-Remaining", "")
        if remaining.isdigit() and int(remaining) <= LOW_REMAINING:
            self._sleep(LOW_REMAINING_PAUSE)
        return response

    def _auth_headers(self, url: str) -> dict[str, str]:
        # Image URLs come from data, so the token only ever goes to Discogs over HTTPS.
        try:
            parsed = httpx.URL(url)
        except httpx.InvalidURL as error:
            raise DiscogsError(f"Not a valid URL: {url}") from error
        host = parsed.host
        if parsed.scheme == "https" and (host == "discogs.com" or host.endswith(".discogs.com")):
            return {"Authorization": f"Discogs token={self._token}"}
        return {}


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After", "")
    return min(float(value), MAX_BACKOFF) if value.isdigit() else None
