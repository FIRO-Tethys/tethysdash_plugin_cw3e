from datetime import datetime, timedelta, timezone

import pytest
import requests
from tethysapp.tethysdash.exceptions import VisualizationError

from tethysdash_plugin_cw3e import sondehub_flights as sondehub
from tethysdash_plugin_cw3e.radiosonde_sites import LAUNCH_SITES
from tethysdash_plugin_cw3e.sondehub_flights import (
    Frame,
    SondeHubFlightsLayer,
    parse_frame,
    thin_track,
)

NOW = datetime(2026, 12, 29, 17, 41, 10, tzinfo=timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def frame(moment, lat, lon, alt):
    return {"datetime": iso(moment), "lat": lat, "lon": lon, "alt": alt}


def flight(launched, landed=None):
    """SondeHub summary frames for a flight: first heard, highest, last heard."""
    landed = landed or launched + timedelta(hours=2)
    return {
        "launchsite": "-58",
        "summary": [
            frame(launched, 32.88, -117.26, 250.0),
            frame(launched + timedelta(minutes=95), 33.9, -115.8, 23774.7),
            frame(landed, 34.8, -114.6, 1518.9),
        ],
    }


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class Clock:
    """Frozen wall clock and monotonic clock, moved by advance()."""

    def __init__(self):
        self.now = NOW
        self.monotonic = 1000.0

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.monotonic += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = Clock()
    sondehub._cache.clear()
    monkeypatch.setattr(sondehub, "_now", lambda: clock.now)
    monkeypatch.setattr(sondehub.time, "monotonic", lambda: clock.monotonic)
    return clock


@pytest.fixture
def sondehub_api(monkeypatch):
    """Serve canned SondeHub responses by path; record each request."""
    responses, requested = {}, []

    def fake_get(url, params, headers, timeout):
        path = url[len(sondehub.API_URL):]
        requested.append((path, params))
        result = responses[path]
        if isinstance(result, Exception):
            raise result
        return FakeResponse(result)

    monkeypatch.setattr(sondehub.requests, "get", fake_get)
    return responses, requested


def features_for(site="USSIO", window="72"):
    collection = SondeHubFlightsLayer(site=site, window=window).fetch_features()
    assert collection["crs"]["properties"]["name"] == "EPSG:4326"
    return collection["features"]


def by_type(features, feature_type):
    return [f for f in features if f["properties"]["feature_type"] == feature_type]


def test_layer_is_a_dynamic_geojson_layer():
    config = SondeHubFlightsLayer().run()

    assert config["configuration"]["type"] == "VectorLayer"
    assert config["configuration"]["props"]["source"]["type"] == "GeoJSON"
    assert SondeHubFlightsLayer.dynamic_map_layer


def test_asks_for_the_sites_flights_in_the_window(sondehub_api):
    responses, requested = sondehub_api
    responses["/sondes/summary"] = {"radiosondes": {}}

    assert features_for(site="USTAC", window="24") == []

    path, params = requested[0]
    assert path == "/sondes/summary"
    assert params["launchsite"] == "-75"
    assert params["to"] == "2026-12-29T17:45:00Z"
    assert params["from"] == "2026-12-28T17:45:00Z"


def test_newest_flight_gets_its_full_track(sondehub_api):
    responses, requested = sondehub_api
    launched = NOW - timedelta(hours=5)
    responses["/sondes/summary"] = {
        "radiosondes": {
            "OLDER": flight(NOW - timedelta(hours=20)),
            "NEWEST": flight(launched),
        }
    }
    telemetry = {
        str(s): frame(launched + timedelta(seconds=s), 32.88 + s / 1000, -117.26, 250.0)
        for s in range(0, 120)
    }
    responses["/sondes/telemetry"] = {"NEWEST": telemetry}

    features = features_for()

    tracks = by_type(features, "Track")
    assert [t["properties"]["serial"] for t in tracks] == ["NEWEST"]
    assert len(tracks[0]["geometry"]["coordinates"]) == 4  # 0, 30, 60, 90 s
    approximate = by_type(features, "Approximate Track")
    assert [t["properties"]["serial"] for t in approximate] == ["OLDER"]
    assert [path for path, _ in requested] == ["/sondes/summary", "/sondes/telemetry"]
    assert requested[1][1]["serial"] == "NEWEST"


def test_failed_telemetry_falls_back_to_the_approximate_track(sondehub_api):
    responses, _ = sondehub_api
    responses["/sondes/summary"] = {
        "radiosondes": {"NEWEST": flight(NOW - timedelta(hours=5))}
    }
    responses["/sondes/telemetry"] = requests.Timeout("slow")

    features = features_for()

    assert len(by_type(features, "Approximate Track")) == 1
    assert len(by_type(features, "Last Heard")) == 1


def test_flight_older_than_sondehub_telemetry_is_drawn_approximately(sondehub_api):
    responses, requested = sondehub_api
    responses["/sondes/summary"] = {
        "radiosondes": {"OLD": flight(NOW - timedelta(days=4))}
    }

    features = features_for(window="168")

    assert len(by_type(features, "Approximate Track")) == 1
    assert [path for path, _ in requested] == ["/sondes/summary"]


def test_ended_flight_marks_burst_and_last_heard(sondehub_api):
    responses, _ = sondehub_api
    launched = NOW - timedelta(days=4)
    responses["/sondes/summary"] = {"radiosondes": {"DONE": flight(launched)}}

    features = features_for(window="168")

    burst = by_type(features, "Burst")[0]
    assert burst["geometry"]["coordinates"] == [-115.8, 33.9]
    last = by_type(features, "Last Heard")[0]
    assert last["geometry"]["coordinates"] == [-114.6, 34.8]
    assert last["properties"]["status"] == "Ended"
    assert last["properties"]["first_heard"] == f"{launched:%Y-%m-%d %H:%M} UTC"
    assert last["properties"]["max_altitude"] == "23775 m"
    assert last["properties"]["tracker_link"] == "https://sondehub.org/DONE"


def test_rising_flight_is_in_flight_without_a_burst(sondehub_api):
    responses, _ = sondehub_api
    rising = {
        "summary": [
            frame(NOW - timedelta(minutes=40), 32.88, -117.26, 250.0),
            frame(NOW - timedelta(minutes=1), 33.1, -116.9, 12000.0),
        ]
    }
    responses["/sondes/summary"] = {"radiosondes": {"UP": rising}}
    responses["/sondes/telemetry"] = {"UP": {}}

    features = features_for()

    assert by_type(features, "Burst") == []
    assert by_type(features, "Last Heard")[0]["properties"]["status"] == "In flight"


def test_falling_flight_is_in_flight_with_its_burst(sondehub_api):
    responses, _ = sondehub_api
    falling = flight(NOW - timedelta(hours=2), landed=NOW - timedelta(minutes=1))
    responses["/sondes/summary"] = {"radiosondes": {"DOWN": falling}}
    responses["/sondes/telemetry"] = {"DOWN": {}}

    features = features_for()

    assert by_type(features, "Burst")[0]["geometry"]["coordinates"] == [-115.8, 33.9]
    assert by_type(features, "Last Heard")[0]["properties"]["status"] == "In flight"


def test_draws_at_most_the_newest_flights(sondehub_api):
    responses, _ = sondehub_api
    responses["/sondes/summary"] = {
        "radiosondes": {
            f"S{n}": flight(NOW - timedelta(days=4, hours=n)) for n in range(5)
        }
    }

    features = features_for(window="168")

    serials = [f["properties"]["serial"] for f in by_type(features, "Last Heard")]
    assert serials == ["S0", "S1", "S2"]


def test_skips_frames_and_flights_it_cannot_read(sondehub_api):
    responses, _ = sondehub_api
    good = flight(NOW - timedelta(days=4))
    good["summary"].append(
        {"datetime": "garbage", "lat": 1.0, "lon": 1.0, "alt": 1.0}
    )
    responses["/sondes/summary"] = {
        "radiosondes": {"GOOD": good, "LIST": ["x"], "EMPTY": {"summary": None}}
    }

    features = features_for(window="168")

    assert {f["properties"]["serial"] for f in features} == {"GOOD"}
    line = by_type(features, "Approximate Track")[0]
    assert len(line["geometry"]["coordinates"]) == 3


def test_single_frame_flight_has_no_line(sondehub_api):
    responses, _ = sondehub_api
    lone = {"summary": [frame(NOW - timedelta(days=4), 32.88, -117.26, 250.0)]}
    responses["/sondes/summary"] = {"radiosondes": {"LONE": lone}}

    features = features_for(window="168")

    assert [f["properties"]["feature_type"] for f in features] == ["Last Heard"]


def test_finished_flight_track_stays_cached(sondehub_api, clock):
    responses, requested = sondehub_api
    responses["/sondes/summary"] = {
        "radiosondes": {"DONE": flight(NOW - timedelta(hours=5))}
    }
    responses["/sondes/telemetry"] = {"DONE": {}}

    features_for()
    clock.advance(sondehub.CACHE_SECONDS + 1)
    features_for()

    assert [path for path, _ in requested] == [
        "/sondes/summary",
        "/sondes/telemetry",
        "/sondes/summary",
    ]


def test_cache_holds_for_cache_seconds_then_expires(sondehub_api, clock):
    responses, requested = sondehub_api
    responses["/sondes/summary"] = {"radiosondes": {}}

    features_for()
    clock.advance(60)
    features_for()
    assert len(requested) == 1

    clock.advance(sondehub.CACHE_SECONDS)
    features_for()
    assert len(requested) == 2
    assert len(sondehub._cache) == 1


@pytest.mark.parametrize(
    "site",
    sorted(set(LAUNCH_SITES) - set(sondehub.SONDEHUB_SITES)),
)
def test_site_sondehub_does_not_list_raises(site):
    with pytest.raises(VisualizationError, match="not a SondeHub launch site"):
        features_for(site=site)


@pytest.mark.parametrize("window", ["876000", "-24", "soon"])
def test_unknown_window_raises(window):
    with pytest.raises(VisualizationError, match=f"Unknown window '{window}'"):
        features_for(window=window)


def test_sondehub_errors_name_only_the_error_type(sondehub_api):
    responses, _ = sondehub_api
    responses["/sondes/summary"] = requests.ConnectionError("refused: details")

    with pytest.raises(VisualizationError) as raised:
        features_for()

    assert str(raised.value) == "SondeHub is unavailable (ConnectionError)."


def test_non_object_response_raises(sondehub_api):
    responses, _ = sondehub_api
    responses["/sondes/summary"] = ["not", "an", "object"]

    with pytest.raises(VisualizationError, match="unexpected response"):
        features_for()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"lat": 1.0, "lon": 1.0, "alt": 1.0},
        {"datetime": "2026-12-29T15:28:49Z", "lat": "1", "lon": 1.0, "alt": 1.0},
        {"datetime": "2026-12-29T15:28:49Z", "lat": True, "lon": 1.0, "alt": 1.0},
        {"datetime": "not a time", "lat": 1.0, "lon": 1.0, "alt": 1.0},
        {"datetime": "2026-12-29T15:28:49Z", "lat": 1.0, "lon": 1.0,
         "alt": float("nan")},
    ],
    ids=["not-a-dict", "no-time", "string-lat", "bool-lat", "bad-time", "nan-alt"],
)
def test_parse_frame_rejects_unusable_frames(raw):
    assert parse_frame(raw) is None


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-29T15:28:49.9980Z",
        "2026-12-29T15:28:49.998+00:00",
        "2026-12-29T07:28:49.998-08:00",
    ],
)
def test_parse_frame_reads_sondehub_times(text):
    raw = {"datetime": text, "lat": 38.4, "lon": -123.1, "alt": 2695.8}

    parsed = parse_frame(raw)

    assert parsed.time == datetime(
        2026, 12, 29, 15, 28, 49, 998000, tzinfo=timezone.utc
    )


def test_rate_limited_requests_wait_out_the_cache(sondehub_api, clock):
    responses, requested = sondehub_api
    limited = requests.HTTPError("429")
    limited.response = type("Response", (), {"status_code": 429})()
    responses["/sondes/summary"] = limited

    for _ in range(2):
        with pytest.raises(VisualizationError, match="HTTPError"):
            features_for()

    assert len(requested) == 1


def test_thin_track_keeps_positions_spacing_apart():
    frames = [
        Frame(NOW + timedelta(seconds=s), s, -s, 0.0) for s in (0, 10, 30, 45, 61)
    ]

    assert thin_track(frames, spacing_seconds=30) == [[0, 0], [-30, 30], [-61, 61]]
