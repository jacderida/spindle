import json
from collections.abc import Iterator

import httpx
import pytest
import respx

from spindle import __version__
from spindle.discogs import BASE_URL, DiscogsClient, DiscogsError
from spindle.release import fetch_release


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=BASE_URL) as router:
        yield router


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(sleeps: list[float]) -> Iterator[DiscogsClient]:
    with DiscogsClient("secret-token", sleep=sleeps.append) as client:
        yield client


def page(key: str, items: list, number: int, pages: int) -> httpx.Response:
    return httpx.Response(200, json={"pagination": {"page": number, "pages": pages}, key: items})


def test_headers(api: respx.MockRouter, client: DiscogsClient) -> None:
    route = api.get("/releases/1").respond(json={"id": 1})
    assert client.release(1) == {"id": 1}
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == "Discogs token=secret-token"
    assert headers["User-Agent"] == f"spindle/{__version__}"


def test_pauses_when_the_rate_limit_is_nearly_exhausted(
    api: respx.MockRouter, client: DiscogsClient, sleeps: list[float]
) -> None:
    api.get("/releases/1").respond(json={}, headers={"X-Discogs-Ratelimit-Remaining": "30"})
    api.get("/releases/2").respond(json={}, headers={"X-Discogs-Ratelimit-Remaining": "1"})
    client.release(1)
    assert sleeps == []
    client.release(2)
    assert len(sleeps) == 1


def test_backs_off_on_429(
    api: respx.MockRouter, client: DiscogsClient, sleeps: list[float]
) -> None:
    api.get("/releases/1").mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, json={"id": 1}),
        ]
    )
    assert client.release(1) == {"id": 1}
    assert sleeps == [5.0, 10.0, 7.0]


def test_gives_up_eventually(api: respx.MockRouter, client: DiscogsClient) -> None:
    route = api.get("/releases/1").respond(429)
    with pytest.raises(DiscogsError) as caught:
        client.release(1)
    assert caught.value.status == 429
    assert route.call_count == 6


@pytest.mark.parametrize("failure", [httpx.Response(502), httpx.ConnectError("down")])
def test_retries_a_get_after_a_server_or_network_error(
    api: respx.MockRouter, client: DiscogsClient, failure: object
) -> None:
    api.get("/releases/1").mock(side_effect=[failure, httpx.Response(200, json={})])
    assert client.release(1) == {}


def test_errors_do_not_reveal_the_token(api: respx.MockRouter, client: DiscogsClient) -> None:
    route = api.get("/releases/1").respond(401)
    with pytest.raises(DiscogsError, match="Check the Discogs token") as caught:
        client.release(1)
    assert "secret-token" not in str(caught.value)
    assert route.call_count == 1


def test_add_to_collection(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    route = api.post("/users/someone/collection/folders/1/releases/42").respond(201, json={})
    client.add_to_collection(42)
    assert route.call_count == 1


def test_add_to_collection_returns_the_new_instance(
    api: respx.MockRouter, client: DiscogsClient
) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    api.post("/users/someone/collection/folders/1/releases/42").respond(
        201, json={"instance_id": 3, "resource_url": "https://api.discogs.com/..."}
    )
    assert client.add_to_collection(42) == 3


def test_add_to_collection_without_an_instance_in_the_response(
    api: respx.MockRouter, client: DiscogsClient
) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    api.post("/users/someone/collection/folders/1/releases/42").respond(201, content=b"")
    assert client.add_to_collection(42) is None


def test_collection_fields(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    api.get("/users/someone/collection/fields").respond(
        json={"fields": [{"id": 1, "name": "Media Condition"}]}
    )
    assert client.collection_fields() == [{"id": 1, "name": "Media Condition"}]


def test_collection_copies_follow_pages(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    api.get("/users/someone/collection/releases/42").mock(
        side_effect=[
            page("releases", [{"instance_id": 1}], 1, 2),
            page("releases", [{"instance_id": 2}], 2, 2),
        ]
    )
    assert client.collection_copies(42) == [{"instance_id": 1}, {"instance_id": 2}]


@pytest.mark.parametrize(
    "response",
    [httpx.Response(404), page("releases", [], 1, 0)],
    ids=["not found", "empty"],
)
def test_a_release_not_owned_has_no_copies(
    api: respx.MockRouter, client: DiscogsClient, response: httpx.Response
) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    api.get("/users/someone/collection/releases/42").mock(return_value=response)
    assert client.collection_copies(42) == []


def test_set_collection_field(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    route = api.post(
        "/users/someone/collection/folders/5/releases/42/instances/7/fields/2"
    ).respond(204)
    client.set_collection_field(5, 42, 7, 2, "Very Good (VG)")
    request = route.calls.last.request
    assert json.loads(request.content) == {"value": "Very Good (VG)"}
    assert request.headers["Content-Type"] == "application/json"


def test_a_failed_field_write_is_not_repeated(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    route = api.post(
        "/users/someone/collection/folders/5/releases/42/instances/7/fields/2"
    ).respond(502)
    with pytest.raises(DiscogsError):
        client.set_collection_field(5, 42, 7, 2, "")
    assert route.call_count == 1


def test_a_failed_post_is_not_repeated(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/oauth/identity").respond(json={"username": "someone"})
    route = api.post("/users/someone/collection/folders/1/releases/42").respond(500)
    with pytest.raises(DiscogsError):
        client.add_to_collection(42)
    assert route.call_count == 1


def test_search_follows_pages(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/database/search").mock(
        side_effect=[page("results", [{"id": 1}], 1, 2), page("results", [{"id": 2}], 2, 2)]
    )
    assert client.search(catno="X") == [{"id": 1}, {"id": 2}]


def test_search_can_stop_after_some_pages(api: respx.MockRouter, client: DiscogsClient) -> None:
    route = api.get("/database/search").mock(return_value=page("results", [{"id": 1}], 1, 50))
    assert client.search(catno="X", max_pages=1) == [{"id": 1}]
    assert route.call_count == 1


@respx.mock
def test_download_image(client: DiscogsClient) -> None:
    route = respx.get("https://i.discogs.com/a.jpg").respond(content=b"jpeg")
    assert client.download_image("https://i.discogs.com/a.jpg") == b"jpeg"
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == "Discogs token=secret-token"
    assert headers["User-Agent"].startswith("spindle/")


@respx.mock
@pytest.mark.parametrize("url", ["https://example.com/a.jpg", "http://i.discogs.com/a.jpg"])
def test_token_is_not_sent_elsewhere(client: DiscogsClient, url: str) -> None:
    route = respx.get(url).respond(content=b"jpeg")
    client.download_image(url)
    assert "Authorization" not in route.calls.last.request.headers


def test_fetch_release_takes_the_original_year_from_the_master(
    api: respx.MockRouter, client: DiscogsClient
) -> None:
    api.get("/releases/1").respond(json={"id": 1, "title": "T", "year": 1997, "master_id": 9})
    api.get("/masters/9").respond(json={"year": 1966})
    release = fetch_release(client, 1)
    assert (release.year, release.original_year) == (1997, 1966)


def test_fetch_release_with_a_missing_master(api: respx.MockRouter, client: DiscogsClient) -> None:
    api.get("/releases/1").respond(json={"id": 1, "title": "T", "year": 1997, "master_id": 9})
    api.get("/masters/9").respond(404)
    assert fetch_release(client, 1).original_year == 1997


def test_fetch_release_ignores_a_master_year_after_the_pressing_year(
    api: respx.MockRouter, client: DiscogsClient
) -> None:
    """Release 6134500, from the task 10 smoke test: a 2004 pressing whose master gives 2018."""
    api.get("/releases/6134500").respond(
        json={"id": 6134500, "title": "T", "year": 2004, "master_id": 1343275}
    )
    api.get("/masters/1343275").respond(json={"year": 2018})
    release = fetch_release(client, 6134500)
    assert (release.year, release.original_year, release.later_master_year) == (2004, 2004, 2018)
