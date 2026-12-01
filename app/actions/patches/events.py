"""Map a patch to the Gundi event that represents it in EarthRanger.

Pure logic: builds the payload for the create (`POST /v2/events/`) and for
every later update (`PATCH /v2/events/{id}/`). Sending them, and remembering
the Gundi event ID per connection, is the delivery action's job.

Spec: "EarthRanger mapping". Still unconfirmed and therefore conservative:
- Polygon geometry (P0-3). EarthRanger accepts a polygon event, but only
  without a point location, so an event carries one or the other, and it
  holds a single polygon: a MultiPolygon is refused and only one feature of
  a FeatureCollection is kept. The outline follows the pixels
  (`patch_outline`). ER wants it wrapped in a Feature, which nothing does
  yet, so `include_geometry` stays off by default and an event is a point
  at the seed pixel.
- Driver class names (P0-5). `DEFAULT_DRIVER_PRIORITY` uses the names in the
  spec's priority table; an unknown class falls back to the default priority.
"""
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional, Tuple

from .core import MERGED, WITHDRAWN, Patch
from .drivers import DriverSummary
from .grid import CELLS_PER_DEGREE, cell_center, pixel_area_m2

EVENT_TYPE = "gnw_forest_disturbance"

# Gundi's event priority scale (gundi-core EventPriority).
PRIORITIES = (0, 100, 200, 300)

DEFAULT_DRIVER_PRIORITY: Dict[str, int] = {
    "mining": 300,
    "selective_logging": 300,
    "road_development": 300,
    "large_scale_agriculture": 200,
    "small_scale_agriculture": 200,
    "wildfire": 100,
    "flooding": 100,
    "landslide": 100,
    "other_natural": 100,
}

CONFIDENCE_LABEL = {1: "nominal", 2: "high", 3: "highest"}

# Driver status of a patch, shown in the title and details.
LABELLED, PENDING, NOT_COVERED = "labelled", "pending", "not_covered"


def _check_priority(value: int, what: str) -> None:
    # Exactly an int: 200.0 and False pass a plain membership test but
    # serialise as 200.0 and false, which the API refuses.
    if type(value) is not int or value not in PRIORITIES:
        raise ValueError(f"{what} must be one of {PRIORITIES}, got {value!r}")


@dataclass(frozen=True)
class EventConfig:
    """Per-connection choices that shape the event.

    `default_priority` applies to a patch with no driver, or with a driver
    class that has no priority of its own. None leaves the priority out of
    the event, so the destination's event type decides it. 0 is a priority
    like any other, not "unset".
    """
    default_priority: Optional[int] = 200
    driver_priority_overrides: Mapping[str, int] = field(default_factory=dict)
    event_type: str = EVENT_TYPE
    include_geometry: bool = False
    cells_per_degree: int = CELLS_PER_DEGREE

    def __post_init__(self):
        if self.default_priority is not None:
            _check_priority(self.default_priority, "default_priority")
        for driver, value in self.driver_priority_overrides.items():
            _check_priority(value, f"priority override for {driver!r}")
        # A private, read-only copy: the caller's dict can change later, and
        # one config is shared as the default argument of the payload builders.
        object.__setattr__(self, "driver_priority_overrides",
                           MappingProxyType(dict(self.driver_priority_overrides)))

    def priority_for(self, driver: Optional[str]) -> Optional[int]:
        if driver is None:
            return self.default_priority
        if driver in self.driver_priority_overrides:
            return self.driver_priority_overrides[driver]
        return DEFAULT_DRIVER_PRIORITY.get(driver, self.default_priority)


@dataclass(frozen=True)
class DriverInfo:
    """What is known about a patch's driver. `covered` is whether the patch
    lies inside the drivers dataset's extent at all."""
    covered: bool = False
    summary: Optional[DriverSummary] = None
    version: Optional[str] = None
    source: Optional[str] = None

    @property
    def driver(self) -> Optional[str]:
        if not self.covered or self.summary is None or self.summary.driver is None:
            return None
        return str(self.summary.driver)

    @property
    def status(self) -> str:
        if not self.covered:
            return NOT_COVERED
        return LABELLED if self.driver is not None else PENDING


NO_DRIVER = DriverInfo()


def patch_area_m2(patch: Patch, cells_per_degree: int = CELLS_PER_DEGREE) -> float:
    return sum(pixel_area_m2(row, cells_per_degree) for row, _ in patch.pixels)


def _convex_hull(points: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    # Andrew's monotone chain; counter-clockwise, no repeated last point.
    points = sorted(set(points))
    if len(points) <= 2:
        return points

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def half(seq):
        out: List[Tuple[int, int]] = []
        for p in seq:
            while len(out) >= 2 and cross(out[-2], out[-1], p) <= 0:
                out.pop()
            out.append(p)
        return out[:-1]

    return half(points) + half(reversed(points))


def patch_hull(patch: Patch, cells_per_degree: int = CELLS_PER_DEGREE) -> Optional[dict]:
    """Convex hull of the patch's pixel squares as a GeoJSON Polygon, or None
    for a patch with no pixels. Worked out on integer pixel corners, so the
    ring is exact and a one-pixel patch is that pixel's square."""
    corners = []
    for row, col in patch.pixels:
        # y = -row so that north is up and the ring comes out counter-clockwise.
        for d_row in (0, 1):
            for d_col in (0, 1):
                corners.append((col + d_col, -(row + d_row)))
    ring = _convex_hull(corners)
    if len(ring) < 3:
        return None
    digits = len(str(cells_per_degree)) + 1
    coordinates = [
        [round(x / cells_per_degree - 180.0, digits), round(90.0 + y / cells_per_degree, digits)]
        for x, y in ring
    ]
    coordinates.append(coordinates[0])
    return {"type": "Polygon", "coordinates": [coordinates]}


# Width of the neck left where two pixels touch only at a corner, as a
# fraction of a pixel.
CORNER_BRIDGE = 0.15


def patch_outline(patch: Patch, cells_per_degree: int = CELLS_PER_DEGREE) -> Optional[dict]:
    """Outline of the patch as one GeoJSON Polygon that follows its pixels,
    holes included, or None for a patch with no pixels.

    One polygon, because that is all an EarthRanger event holds. It is the
    union of the pixel squares, except where pixels touch only at a corner:
    there each side stops CORNER_BRIDGE of a pixel short of the corner,
    leaving a thin neck through it, so diagonal neighbours stay one shape
    and no ring touches itself or another.

    A patch whose pixels are not 8-connected (an adjacency distance above 1
    allows gaps) cannot be one such polygon and gets its convex hull.
    """
    cells = set(patch.pixels)
    if not cells:
        return None
    # Boundary edges between pixel corners, each directed so the patch is on
    # its left. y = -row so that north is up, as in patch_hull.
    out: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
    for row, col in cells:
        x, top, bottom = col, -row, -(row + 1)
        if (row + 1, col) not in cells:
            out.setdefault((x, bottom), []).append((x + 1, bottom))
        if (row, col + 1) not in cells:
            out.setdefault((x + 1, bottom), []).append((x + 1, top))
        if (row - 1, col) not in cells:
            out.setdefault((x + 1, top), []).append((x, top))
        if (row, col - 1) not in cells:
            out.setdefault((x, top), []).append((x, bottom))
    # A corner with two edges leaving it is one shared by diagonal pixels.
    shared = {corner for corner, ends in out.items() if len(ends) == 2}
    todo = {(a, b) for a, ends in out.items() for b in ends}

    def following(a, b):
        ends = out[b]
        if len(ends) == 1:
            return ends[0]
        # At a shared corner turn right, which crosses to the other pixel.
        dx, dy = b[0] - a[0], b[1] - a[1]
        right = (b[0] + dy, b[1] - dx)
        return right if right in ends else next(e for e in ends if e != right)

    rings = []
    while todo:
        first = a, b = min(todo)
        ring: List[Tuple[float, float]] = []
        while True:
            todo.discard((a, b))
            c = following(a, b)
            came = (b[0] - a[0], b[1] - a[1])
            goes = (c[0] - b[0], c[1] - b[1])
            if came != goes:    # a corner; points along a straight run are dropped
                if b in shared:
                    ring.append((b[0] - CORNER_BRIDGE * came[0], b[1] - CORNER_BRIDGE * came[1]))
                    ring.append((b[0] + CORNER_BRIDGE * goes[0], b[1] + CORNER_BRIDGE * goes[1]))
                else:
                    ring.append(b)
            a, b = b, c
            if (a, b) == first:
                break
        rings.append(ring)

    def twice_area(ring):
        return sum(ring[i - 1][0] * ring[i][1] - ring[i][0] * ring[i - 1][1]
                   for i in range(len(ring)))

    # Counter-clockwise rings are exteriors, clockwise ones holes.
    exteriors = [ring for ring in rings if twice_area(ring) > 0]
    if len(exteriors) != 1:
        return patch_hull(patch, cells_per_degree)
    holes = sorted((ring for ring in rings if twice_area(ring) < 0), key=twice_area)
    # Two more digits than a pixel corner needs, for the bridge points.
    digits = len(str(cells_per_degree)) + 2

    def lon_lat(ring):
        points = [[round(x / cells_per_degree - 180.0, digits),
                   round(90.0 + y / cells_per_degree, digits)] for x, y in ring]
        return points + [points[0]]

    return {"type": "Polygon", "coordinates": [lon_lat(ring) for ring in exteriors + holes]}


def event_status(patch: Patch) -> str:
    """ER state for the patch. A closed patch stays active: the disturbance
    has stopped growing, but nobody has dealt with it."""
    return "resolved" if patch.status in (MERGED, WITHDRAWN) else "active"


def _hectares(area_m2: float) -> float:
    return round(area_m2 / 10_000.0, 2)


def _driver_label(driver: str) -> str:
    return driver.replace("_", " ")


def event_title(
    patch: Patch, driver: DriverInfo = NO_DRIVER, *, area_m2: Optional[float] = None,
) -> str:
    """Title of the event. A merged or withdrawn patch has no pixels left, so
    its title says what became of it, not a size of zero."""
    if patch.status == MERGED:
        return "Forest disturbance: merged into another patch"
    if patch.status == WITHDRAWN:
        return "Forest disturbance: alert withdrawn"
    if area_m2 is None:
        area_m2 = patch_area_m2(patch)
    area = f"{_hectares(area_m2):g} ha"
    if driver.status == LABELLED:
        return f"Forest disturbance: {_driver_label(driver.driver)}, {area}"
    if driver.status == PENDING:
        return f"Forest disturbance: driver pending, {area}"
    return f"Forest disturbance, {area}"


def event_details(
    patch: Patch, driver: DriverInfo = NO_DRIVER, *, in_aoi_area_m2: Optional[float] = None,
    area_m2: Optional[float] = None,
) -> dict:
    """Details of the event. Every key is always present, null when unknown,
    so an update replaces what an earlier one said. The exception is the
    size of a patch with no pixels left (merged or withdrawn): `pixel_count`
    and `area_ha` are left out, because it has no size to report and zero
    would overwrite the last real one."""
    if area_m2 is None:
        area_m2 = patch_area_m2(patch)
    size = {"pixel_count": patch.pixel_count, "area_ha": _hectares(area_m2)} if patch.pixels else {}
    details = {
        "patch_id": patch.patch_id,
        "patch_status": patch.status,
        "first_alert": patch.first_alert.isoformat() if patch.first_alert else None,
        "last_alert": patch.last_alert.isoformat() if patch.last_alert else None,
        **size,
        "in_aoi_area_ha": _hectares(in_aoi_area_m2) if in_aoi_area_m2 is not None else None,
        "max_confidence": CONFIDENCE_LABEL.get(patch.max_confidence),
        "driver_status": driver.status,
        "driver": driver.driver,
        "driver_share": (
            round(driver.summary.share, 2)
            if driver.status == LABELLED and driver.summary.share is not None else None
        ),
        "drivers_version": driver.version if driver.covered else None,
        "driver_source": driver.source if driver.covered else None,
        "merged_into": patch.merged_into,
    }
    return details


def _changeable_fields(patch, config, driver, in_aoi_area_m2) -> dict:
    area_m2 = patch_area_m2(patch, config.cells_per_degree)
    fields = {
        "title": event_title(patch, driver, area_m2=area_m2),
        "status": event_status(patch),
        "event_details": event_details(
            patch, driver, in_aoi_area_m2=in_aoi_area_m2, area_m2=area_m2),
    }
    priority = config.priority_for(driver.driver)
    if priority is not None:
        fields["priority"] = priority
    if config.include_geometry:
        outline = patch_outline(patch, config.cells_per_degree)
        if outline is not None:
            fields["geometry"] = outline
    return fields


def create_payload(
    patch: Patch,
    config: EventConfig = EventConfig(),
    driver: DriverInfo = NO_DRIVER,
    *,
    in_aoi_area_m2: Optional[float] = None,
) -> dict:
    """The event to post the first time a patch is delivered.

    Raises ValueError for a patch with no pixels. That includes one merged
    or withdrawn before it was ever delivered: there is nothing to show, so
    delivery skips it instead of creating an event that is already resolved.
    """
    if not patch.pixels or patch.first_alert is None:
        raise ValueError(f"Patch {patch.patch_id} has no pixels to report")
    lat, lon = cell_center(*patch.seed, config.cells_per_degree)
    recorded_at = datetime.combine(patch.first_alert, time.min, tzinfo=timezone.utc)
    event = {
        "event_type": config.event_type,
        "recorded_at": recorded_at.isoformat(),
        **_changeable_fields(patch, config, driver, in_aoi_area_m2),
    }
    if "geometry" not in event:
        # The seed pixel, so the event stays put while the patch grows. An
        # outlined event has no point: EarthRanger refuses a location on an
        # event whose type is a polygon, and the outline places it instead.
        event["location"] = {"lat": round(lat, 5), "lon": round(lon, 5)}
    return event


def update_payload(
    patch: Patch,
    config: EventConfig = EventConfig(),
    driver: DriverInfo = NO_DRIVER,
    *,
    in_aoi_area_m2: Optional[float] = None,
) -> dict:
    """The fields to send on every update: the patch's whole current state,
    never a diff, so an update is safe to repeat and safe to skip.

    Time and location are left out on purpose: they are fixed when the event
    is created. An outlined event has no location; its outline is sent here
    and follows the patch. A patch's first alert can still move, earlier when an older
    sighting arrives or a merge absorbs an older patch, so the event's time
    can differ from `event_details.first_alert`, which is always current.
    """
    return _changeable_fields(patch, config, driver, in_aoi_area_m2)
