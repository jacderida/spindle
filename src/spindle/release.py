"""Fetching a release from Discogs as metadata."""

from spindle.discogs import DiscogsClient, DiscogsError
from spindle.model import Release
from spindle.normalise import positive, release_from_json


def fetch_release(client: DiscogsClient, release_id: int) -> Release:
    """Fetch a release, taking the original year from its master release."""
    data = client.release(release_id)
    original_year = None
    if master_id := positive(data.get("master_id")):
        try:
            original_year = positive(client.master(master_id).get("year"))
        except DiscogsError as error:
            # A missing master leaves the pressing year; other failures must not silently.
            if error.status != 404:
                raise
    return release_from_json(data, original_year)
