"""Recent radiosonde flights from a launch site, tracked by SondeHub.

SondeHub (https://sondehub.org) collects radiosonde telemetry heard by
volunteer receivers. Four CW3E launch sites are SondeHub launch sites, so
their flights are tagged with the site. The layer draws the newest flights
launched in the chosen window: the newest one's full track while SondeHub
still holds its telemetry (3 days), and the others as a dashed line through
their first-heard, highest and last-heard points.

SondeHub asks clients not to poll its API. The layer makes at most two
requests per refresh and caches them in the process: for CACHE_SECONDS, or
for a finished flight's track, until SondeHub drops its telemetry.
"""

import math
import re
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone

import requests
from tethysapp.tethysdash.exceptions import VisualizationError
from tethysapp.tethysdash.plugin_helpers import (
    LayerConfigurationBuilder,
    TethysDashPlugin,
)

from .radiosonde_sites import SITE_ARG, get_launch_site

API_URL = "https://api.v2.sondehub.org"
HEADERS = {
    "User-Agent": (
        "tethysdash_plugin_cw3e "
        "(+https://github.com/FIRO-Tethys/tethysdash_plugin_cw3e)"
    )
}

# SondeHub launch site ids (see https://api.v2.sondehub.org/sites).
SONDEHUB_SITES = {
    "USSIO": "-58",
    "USCAT": "-78",
    "USBOD": "-101",
    "USTAC": "-75",
}

WINDOW_ARG = [
    {"value": "24", "label": "Last 24 hours"},
    {"value": "72", "label": "Last 3 days"},
    {"value": "168", "label": "Last 7 days"},
]
WINDOW_HOURS = {option["value"]: int(option["value"]) for option in WINDOW_ARG}

MAX_FLIGHTS = 3
# SondeHub keeps full telemetry for this long.
TELEMETRY_DAYS = 3
# Telemetry fetched before a flight's last-heard time; flights last 2-3 h.
TRACK_DURATION = "6h"
TRACK_SPACING_SECONDS = 30
# A sonde heard within this long is still flying.
IN_FLIGHT_MINUTES = 10
# A sonde this far below its highest point has burst.
BURST_DROP_METERS = 1000
CACHE_SECONDS = 300

# TethysDash refuses a FeatureCollection without a crs.
CRS = {"type": "name", "properties": {"name": "EPSG:4326"}}

TRACK_COLOR = "#d62728"
BURST_COLOR = "#ff7f0e"
LAST_HEARD_COLOR = "#2ca02c"

_STYLE_RULES = {
    "rules": [
        {
            "conditionField": "feature_type",
            "conditionType": "=",
            "conditionValue": "Track",
            "geometryType": "linestring",
            "name": "Flight Track",
            "stroke": TRACK_COLOR,
            "strokeWidth": "3",
        },
        {
            "conditionField": "feature_type",
            "conditionType": "=",
            "conditionValue": "Approximate Track",
            "geometryType": "linestring",
            "name": "Approximate Track",
            "stroke": TRACK_COLOR,
            "strokeWidth": "2",
            "strokeDash": "6,6",
        },
        {
            "conditionField": "feature_type",
            "conditionType": "=",
            "conditionValue": "Burst",
            "geometryType": "point",
            "name": "Burst",
            "fill": BURST_COLOR,
            "shape": "cross",
            "size": "9",
        },
        {
            "conditionField": "feature_type",
            "conditionType": "=",
            "conditionValue": "Last Heard",
            "geometryType": "point",
            "name": "Last Heard",
            "fill": LAST_HEARD_COLOR,
            "shape": "circle",
            "size": "7",
        },
    ],
    "default": {"point": {"stroke": "#000000", "strokeWidth": "1"}},
}

# One position reported by a sonde.
Frame = namedtuple("Frame", "time lat lon alt")

# SondeHub times, e.g. 2026-12-29T15:28:49.998000Z.
TIME_PATTERN = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?$"
)

# (path, params) -> (expires, data)
_cache = {}


def _now():
    return datetime.now(timezone.utc)


def _get(path, params, ttl=CACHE_SECONDS):
    """GET a SondeHub API path, cached for ttl seconds."""
    now = time.monotonic()
    # Copied and popped so requests in other threads can't break the loop.
    for old_key, (expires, _) in list(_cache.items()):
        if expires <= now:
            _cache.pop(old_key, None)
    key = (path, tuple(sorted(params.items())))
    hit = _cache.get(key)
    if hit is not None:
        if isinstance(hit[1], VisualizationError):
            raise hit[1]
        return hit[1]
    try:
        response = requests.get(
            API_URL + path, params=params, headers=HEADERS, timeout=(5, 30)
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        failure = VisualizationError(
            f"SondeHub is unavailable ({type(error).__name__})."
        )
        # A rate-limited client waits out the cache rather than retrying.
        status = getattr(getattr(error, "response", None), "status_code", None)
        if status == 429:
            _cache[key] = (now + CACHE_SECONDS, failure)
        raise failure
    if not isinstance(data, dict):
        raise VisualizationError("SondeHub sent an unexpected response.")
    _cache[key] = (now + ttl, data)
    return data


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_frame(raw):
    """A Frame from SondeHub telemetry, or None if it lacks a usable position."""
    if not isinstance(raw, dict):
        return None
    lat, lon, alt = raw.get("lat"), raw.get("lon"), raw.get("alt")
    if not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        for v in (lat, lon, alt)
    ):
        return None
    # Python before 3.11 takes only 3 or 6 fraction digits and no "Z".
    match = TIME_PATTERN.match(str(raw.get("datetime")))
    if not match:
        return None
    whole, fraction, offset = match.groups()
    offset = "+00:00" if offset in (None, "Z") else offset
    try:
        moment = datetime.fromisoformat(f"{whole}.{(fraction or '')[:6]:0<6}{offset}")
    except ValueError:
        return None
    return Frame(moment, lat, lon, alt)


def _frames(raw_frames):
    """Usable frames, oldest first."""
    frames = (parse_frame(raw) for raw in raw_frames)
    return sorted((f for f in frames if f), key=lambda f: f.time)


def fetch_flights(sondehub_site, start, end):
    """Flights launched from a SondeHub site between start and end, newest first.

    Each flight is (serial, frames): SondeHub's summary frames, oldest first,
    which are the first heard, highest and last heard.
    """
    data = _get(
        "/sondes/summary",
        {
            "launchsite": sondehub_site,
            "from": _iso(start),
            "to": _iso(end),
            "predictions_only": "false",
        },
    )
    radiosondes = data.get("radiosondes")
    if not isinstance(radiosondes, dict):
        radiosondes = {}
    flights = []
    for serial, flight in radiosondes.items():
        summary = flight.get("summary") if isinstance(flight, dict) else None
        frames = _frames(summary if isinstance(summary, list) else [])
        if frames:
            flights.append((serial, frames))
    flights.sort(key=lambda flight: flight[1][0].time, reverse=True)
    return flights


def fetch_track(serial, last_heard, now):
    """All of a flight's telemetry frames, oldest first.

    A flight that has ended stays cached until SondeHub drops its telemetry.
    """
    ttl = CACHE_SECONDS
    if now - last_heard >= timedelta(minutes=IN_FLIGHT_MINUTES):
        kept_until = last_heard + timedelta(days=TELEMETRY_DAYS)
        ttl = max(CACHE_SECONDS, (kept_until - now).total_seconds())
    data = _get(
        "/sondes/telemetry",
        {
            "serial": serial,
            "duration": TRACK_DURATION,
            "datetime": _iso(last_heard + timedelta(minutes=1)),
        },
        ttl=ttl,
    )
    frames = data.get(serial)
    return _frames(frames.values() if isinstance(frames, dict) else [])


def thin_track(frames, spacing_seconds=TRACK_SPACING_SECONDS):
    """Positions from frames at least spacing_seconds apart."""
    track, previous = [], None
    for frame in frames:
        if previous and (frame.time - previous).total_seconds() < spacing_seconds:
            continue
        track.append([frame.lon, frame.lat])
        previous = frame.time
    return track


def flight_features(serial, frames, track, now):
    """The track line, burst point and last-heard point of one flight."""
    first, last = frames[0], frames[-1]
    highest = max(frames, key=lambda f: f.alt)
    in_flight = now - last.time < timedelta(minutes=IN_FLIGHT_MINUTES)
    properties = {
        "serial": serial,
        "first_heard": f"{first.time:%Y-%m-%d %H:%M} UTC",
        "last_heard": f"{last.time:%Y-%m-%d %H:%M} UTC",
        "status": "In flight" if in_flight else "Ended",
        "max_altitude": f"{highest.alt:.0f} m",
        "last_altitude": f"{last.alt:.0f} m",
        "tracker_link": f"https://sondehub.org/{serial}",
    }
    features = []
    if len(track) >= 2:
        features.append(({"type": "LineString", "coordinates": track}, "Track"))
    elif len(frames) >= 2:
        line = [[f.lon, f.lat] for f in frames]
        features.append(
            ({"type": "LineString", "coordinates": line}, "Approximate Track")
        )
    if highest.alt - last.alt > BURST_DROP_METERS:
        point = {"type": "Point", "coordinates": [highest.lon, highest.lat]}
        features.append((point, "Burst"))
    point = {"type": "Point", "coordinates": [last.lon, last.lat]}
    features.append((point, "Last Heard"))
    return [
        {
            "type": "Feature",
            "geometry": geometry,
            "properties": {**properties, "feature_type": feature_type},
        }
        for geometry, feature_type in features
    ]


class SondeHubFlightsLayer(TethysDashPlugin):
    name = "cw3e_sondehub_flights"
    type = "map_layer"
    label = "SondeHub Radiosonde Flights"
    group = "CW3E"
    tags = ["cw3e", "radiosonde", "sondehub", "tracking", "map", "map_layer"]
    description = (
        "Recent radiosonde flights from a CW3E launch site, tracked by "
        "SondeHub: the newest flight's track, burst and last-heard position. "
        "Available for the launch sites SondeHub lists: "
        f"{', '.join(SONDEHUB_SITES)}. Keep the refresh rate at 5 minutes or "
        "more; SondeHub asks clients not to poll."
    )
    attribution = "SondeHub"
    args = {"site": SITE_ARG, "window": WINDOW_ARG}
    dynamic_map_layer = True

    def run(self):
        layer_name = self.label
        builder = LayerConfigurationBuilder(layer_name, "GeoJSON")
        # The editor saves the args the author picks as the plugin source's
        # args, so none are given here.
        builder.set_plugin_source(self.name, {})
        builder.set_style(_STYLE_RULES)
        builder.set_queryable(True)

        builder.add_attribute_alias("serial", "Serial", layer_name)
        builder.add_attribute_alias("status", "Status", layer_name)
        builder.add_attribute_alias("first_heard", "First Heard", layer_name)
        builder.add_attribute_alias("last_heard", "Last Heard", layer_name)
        builder.add_attribute_alias("max_altitude", "Max Altitude", layer_name)
        builder.add_attribute_alias("last_altitude", "Last Altitude", layer_name)
        builder.add_attribute_alias("tracker_link", "SondeHub Tracker", layer_name)
        builder.omit_popup_attribute("feature_type", layer_name)

        return builder.build()

    def fetch_features(self):
        site = get_launch_site(self.received_args.get("site"))
        sondehub_site = SONDEHUB_SITES.get(site.code)
        if sondehub_site is None:
            raise VisualizationError(
                f"{site.label} is not a SondeHub launch site. Flights are "
                f"tracked for {', '.join(SONDEHUB_SITES)}."
            )
        window = self.received_args.get("window") or WINDOW_ARG[0]["value"]
        if window not in WINDOW_HOURS:
            raise VisualizationError(
                f"Unknown window '{window}'. Expected one of: "
                f"{', '.join(WINDOW_HOURS)}"
            )

        now = _now()
        # Rounded so the request, and its cache entry, holds for CACHE_SECONDS.
        end = datetime.fromtimestamp(
            now.timestamp() // CACHE_SECONDS * CACHE_SECONDS + CACHE_SECONDS,
            timezone.utc,
        )
        start = end - timedelta(hours=WINDOW_HOURS[window])
        flights = fetch_flights(sondehub_site, start, end)

        features = []
        for index, (serial, frames) in enumerate(flights[:MAX_FLIGHTS]):
            last_heard = frames[-1].time
            track = []
            if index == 0 and now - last_heard < timedelta(days=TELEMETRY_DAYS):
                try:
                    track = thin_track(fetch_track(serial, last_heard, now))
                except VisualizationError:
                    # The summary frames still give an approximate track.
                    track = []
            features.extend(flight_features(serial, frames, track, now))
        return {"type": "FeatureCollection", "crs": CRS, "features": features}
