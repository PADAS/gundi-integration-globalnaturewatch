import random
from datetime import date

import pytest

from app.actions.patches.core import CLOSED, MERGED, OPEN, WITHDRAWN, Patch, Pixel
from app.actions.patches.drivers import summarise
from app.actions.patches.events import (
    CORNER_BRIDGE, DriverInfo, EventConfig, create_payload, event_status, patch_area_m2,
    patch_hull, patch_outline, update_payload,
)
from app.actions.patches.grid import cell_center, cell_index, pixel_area_m2

# A cell near the equator in the Congo Basin.
ROW, COL = cell_index(-1.23455, 23.45675)


def make_patch(cells, status=OPEN, merged_into=None, confidence=2,
               first=date(2026, 7, 1), last=date(2026, 7, 12)):
    dates = [first] + [last] * (len(cells) - 1)
    patch = Patch(patch_id="patch-1", created_order=0, seed=cells[0], status=status,
                  merged_into=merged_into)
    patch.pixels = {cell: Pixel(cell[0], cell[1], d, confidence) for cell, d in zip(cells, dates)}
    patch.refresh()
    return patch


def block(rows, cols):
    return [(ROW + r, COL + c) for r in range(rows) for c in range(cols)]


def labelled(*classes, version="v20261019"):
    return DriverInfo(covered=True, summary=summarise(classes), version=version, source="gnw")


def test_create_payload_for_a_patch_outside_drivers_coverage():
    patch = make_patch(block(2, 3))
    event = create_payload(patch)

    lat, lon = cell_center(ROW, COL)
    assert event["event_type"] == "gnw_forest_disturbance"
    assert event["recorded_at"] == "2026-07-01T00:00:00+00:00"
    assert event["location"] == {"lat": round(lat, 5), "lon": round(lon, 5)}
    assert event["status"] == "active"
    assert event["priority"] == 200
    assert event["title"] == "Forest disturbance, 0.07 ha"
    assert "geometry" not in event
    assert event["event_details"] == {
        "patch_id": "patch-1",
        "patch_status": "open",
        "first_alert": "2026-07-01",
        "last_alert": "2026-07-12",
        "pixel_count": 6,
        "area_ha": 0.07,
        "in_aoi_area_ha": None,
        "max_confidence": "high",
        "driver_status": "not_covered",
        "driver": None,
        "driver_share": None,
        "drivers_version": None,
        "driver_source": None,
        "merged_into": None,
    }


def test_labelled_patch_carries_the_driver_and_its_priority():
    patch = make_patch(block(2, 2))
    event = create_payload(patch, driver=labelled("mining", "mining", "mining", "wildfire"))

    assert event["title"] == "Forest disturbance: mining, 0.05 ha"
    assert event["priority"] == 300
    details = event["event_details"]
    assert details["driver_status"] == "labelled"
    assert details["driver"] == "mining"
    assert details["driver_share"] == 0.75
    assert details["drivers_version"] == "v20261019"
    assert details["driver_source"] == "gnw"


def test_covered_patch_without_labels_yet_is_pending_at_default_priority():
    patch = make_patch(block(1, 2))
    event = create_payload(
        patch, EventConfig(default_priority=100),
        DriverInfo(covered=True, summary=summarise([None, None]), version="v20261019"),
    )
    assert event["title"] == "Forest disturbance: driver pending, 0.02 ha"
    assert event["priority"] == 100
    assert event["event_details"]["driver_status"] == "pending"
    assert event["event_details"]["driver"] is None


def test_driver_name_with_underscores_reads_naturally_in_the_title():
    patch = make_patch(block(1, 1))
    event = create_payload(patch, driver=labelled("selective_logging"))
    assert event["title"].startswith("Forest disturbance: selective logging, ")


@pytest.mark.parametrize("driver, expected", [
    ("mining", 300), ("road_development", 300), ("large_scale_agriculture", 200),
    ("wildfire", 100), ("landslide", 100),
])
def test_default_driver_priorities(driver, expected):
    assert EventConfig().priority_for(driver) == expected


def test_priority_override_wins_and_unknown_class_gets_the_default():
    config = EventConfig(default_priority=0, driver_priority_overrides={"wildfire": 300})
    assert config.priority_for("wildfire") == 300
    assert config.priority_for("mining") == 300          # untouched default mapping
    assert config.priority_for("a_class_gnw_adds_later") == 0
    assert config.priority_for(None) == 0


@pytest.mark.parametrize("kwargs", [
    {"default_priority": 150},
    {"default_priority": 200.0},     # serialises as 200.0, which the API refuses
    {"default_priority": False},     # equals 0, serialises as false
    {"default_priority": "200"},
    {"driver_priority_overrides": {"mining": 250}},
    {"driver_priority_overrides": {"mining": None}},
    {"driver_priority_overrides": {"mining": True}},
])
def test_config_rejects_a_priority_gundi_would_refuse(kwargs):
    with pytest.raises(ValueError):
        EventConfig(**kwargs)


def test_no_default_priority_leaves_the_priority_to_the_destination():
    config = EventConfig(default_priority=None)
    patch = make_patch(block(2, 2))

    # No driver, or a class with no priority of its own: the field is left
    # out, on create and on update, so EarthRanger's event type decides.
    assert "priority" not in create_payload(patch, config)
    assert "priority" not in update_payload(patch, config)
    assert "priority" not in update_payload(patch, config, labelled("a_class_gnw_adds_later"))
    # A driver with a priority still sets it. 0 is a real priority, not "unset".
    assert update_payload(patch, config, labelled("mining"))["priority"] == 300
    zero = EventConfig(default_priority=None, driver_priority_overrides={"wildfire": 0})
    assert update_payload(patch, zero, labelled("wildfire"))["priority"] == 0


def test_config_keeps_its_own_copy_of_the_overrides():
    overrides = {"wildfire": 300}
    config = EventConfig(driver_priority_overrides=overrides)
    overrides["wildfire"] = 100
    overrides["mining"] = 0

    assert config.priority_for("wildfire") == 300
    assert config.priority_for("mining") == 300
    with pytest.raises(TypeError):
        config.driver_priority_overrides["mining"] = 0
    assert EventConfig().driver_priority_overrides == {}


@pytest.mark.parametrize("status, expected", [
    (OPEN, "active"), (CLOSED, "active"), (MERGED, "resolved"), (WITHDRAWN, "resolved"),
])
def test_event_status(status, expected):
    assert event_status(make_patch(block(1, 1), status=status)) == expected


def emptied(status, merged_into=None):
    """A patch as the core leaves it once merged or fully withdrawn: no
    pixels, with the dates and confidence it last had."""
    patch = make_patch(block(1, 2), status=status, merged_into=merged_into)
    patch.pixels = {}
    return patch


def test_merged_patch_is_resolved_and_points_at_the_survivor():
    update = update_payload(emptied(MERGED, merged_into="patch-0"), driver=labelled("mining"))
    assert update["status"] == "resolved"
    assert update["title"] == "Forest disturbance: merged into another patch"
    assert update["event_details"]["patch_status"] == "merged"
    assert update["event_details"]["merged_into"] == "patch-0"


def test_resolving_an_event_does_not_report_a_size_of_zero():
    for status, title in ((MERGED, "Forest disturbance: merged into another patch"),
                          (WITHDRAWN, "Forest disturbance: alert withdrawn")):
        update = update_payload(emptied(status), EventConfig(include_geometry=True))
        details = update["event_details"]

        assert update["title"] == title
        # The patch has no pixels left, which is not the same as a size of
        # zero: the size is left out, not overwritten.
        assert "pixel_count" not in details
        assert "area_ha" not in details
        assert "geometry" not in update
        # What the patch last knew is still reported.
        assert details["first_alert"] == "2026-07-01"
        assert details["last_alert"] == "2026-07-12"
        assert details["max_confidence"] == "high"


def test_event_time_stays_where_it_was_created_when_the_first_alert_moves():
    patch = make_patch(block(2, 2))
    created = create_payload(patch)
    assert created["recorded_at"] == "2026-07-01T00:00:00+00:00"

    # An earlier sighting moves the patch's first alert back.
    cell = block(2, 2)[1]
    patch.pixels[cell] = Pixel(cell[0], cell[1], date(2026, 6, 20), 2)
    patch.refresh()
    update = update_payload(patch)

    assert "recorded_at" not in update
    assert update["event_details"]["first_alert"] == "2026-06-20"


def test_update_payload_never_moves_the_event_in_time_or_place():
    patch = make_patch(block(2, 2))
    update = update_payload(patch, driver=labelled("mining"))
    assert set(update) == {"title", "status", "priority", "event_details"}


def test_update_is_the_same_fields_the_create_carried():
    patch = make_patch(block(2, 2))
    driver = labelled("wildfire")
    created = create_payload(patch, driver=driver, in_aoi_area_m2=123.0)
    update = update_payload(patch, driver=driver, in_aoi_area_m2=123.0)
    assert update == {k: created[k] for k in update}


def test_in_aoi_area_is_always_sent_and_null_when_unknown():
    patch = make_patch(block(2, 2))
    # Always present, so an update that no longer knows it clears the old value.
    assert create_payload(patch)["event_details"]["in_aoi_area_ha"] is None
    assert update_payload(patch)["event_details"]["in_aoi_area_ha"] is None
    event = create_payload(patch, in_aoi_area_m2=patch_area_m2(patch) / 2)
    assert event["event_details"]["in_aoi_area_ha"] == pytest.approx(0.02, abs=0.01)


def test_patch_without_pixels_cannot_be_created():
    patch = Patch(patch_id="empty", created_order=0, seed=(ROW, COL))
    with pytest.raises(ValueError):
        create_payload(patch)


@pytest.mark.parametrize("status", [MERGED, WITHDRAWN])
def test_a_patch_resolved_before_its_first_delivery_cannot_be_created(status):
    # It kept its first alert date but has nothing left to show.
    with pytest.raises(ValueError, match="no pixels"):
        create_payload(emptied(status))


def test_withdrawn_patch_that_lost_all_pixels_still_updates():
    update = update_payload(emptied(WITHDRAWN))
    assert update["status"] == "resolved"
    assert update["event_details"]["patch_status"] == "withdrawn"
    assert update["event_details"]["first_alert"] == "2026-07-01"


def test_a_different_grid_changes_the_whole_payload_not_part_of_it():
    patch = make_patch(block(2, 2))
    half = EventConfig(cells_per_degree=5_000, include_geometry=True)
    event = create_payload(patch, half)

    lat, lon = cell_center(ROW, COL, 5_000)
    point = create_payload(patch, EventConfig(cells_per_degree=5_000))
    assert point["location"] == {"lat": round(lat, 5), "lon": round(lon, 5)}
    area_ha = patch_area_m2(patch, 5_000) / 10_000
    assert event["event_details"]["area_ha"] == round(area_ha, 2)
    assert event["title"] == f"Forest disturbance, {round(area_ha, 2):g} ha"
    assert event["geometry"] == patch_outline(patch, 5_000)


def test_area_is_latitude_corrected():
    patch = make_patch(block(3, 3))
    assert patch_area_m2(patch) == pytest.approx(
        sum(3 * pixel_area_m2(ROW + r) for r in range(3)))
    polar = Patch(patch_id="north", created_order=0, seed=(300_000, COL))
    polar.pixels = {(300_000, COL): Pixel(300_000, COL, date(2026, 7, 1), 1)}
    assert patch_area_m2(polar) < pixel_area_m2(ROW)


def test_hull_of_one_pixel_is_that_pixels_square():
    hull = patch_hull(make_patch([(ROW, COL)]))
    lat, lon = cell_center(ROW, COL)
    ring = hull["coordinates"][0]
    assert hull["type"] == "Polygon"
    assert ring[0] == ring[-1] and len(ring) == 5
    assert sorted({p[0] for p in ring}) == pytest.approx([lon - 0.00005, lon + 0.00005])
    assert sorted({p[1] for p in ring}) == pytest.approx([lat - 0.00005, lat + 0.00005])


def test_hull_is_counter_clockwise_and_contains_every_pixel_centre():
    cells = [(ROW, COL), (ROW + 1, COL + 1), (ROW + 2, COL + 2), (ROW + 2, COL), (ROW + 4, COL + 1)]
    ring = patch_hull(make_patch(cells))["coordinates"][0]

    signed_area = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:]))
    assert signed_area > 0   # GeoJSON exterior rings run counter-clockwise

    def inside(lon, lat):
        return all(
            (x2 - x1) * (lat - y1) - (y2 - y1) * (lon - x1) >= -1e-12
            for (x1, y1), (x2, y2) in zip(ring, ring[1:])
        )
    for cell in cells:
        lat, lon = cell_center(*cell)
        assert inside(lon, lat)


def test_hull_of_a_straight_run_has_no_redundant_points():
    ring = patch_hull(make_patch([(ROW, COL + c) for c in range(10)]))["coordinates"][0]
    assert len(ring) == 5


def test_geometry_is_sent_only_when_enabled():
    patch = make_patch(block(2, 2))
    config = EventConfig(include_geometry=True)
    assert create_payload(patch, config)["geometry"] == patch_outline(patch)
    assert update_payload(patch, config)["geometry"] == patch_outline(patch)
    assert "geometry" not in update_payload(patch)


def test_an_event_with_an_outline_has_no_point_location():
    # EarthRanger refuses a location on an event whose type is a polygon:
    # "This field is not allowed for events with polygon type."
    patch = make_patch(block(2, 2))
    outlined = create_payload(patch, EventConfig(include_geometry=True))
    assert "location" not in outlined
    assert outlined["geometry"] == patch_outline(patch)
    assert "location" in create_payload(patch)


def ring_area_px(ring, cells_per_degree=10_000):
    """Signed area of a lon/lat ring in pixels: positive counter-clockwise."""
    twice = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:]))
    return twice / 2 * cells_per_degree ** 2


def outline_area_px(outline):
    return sum(ring_area_px(ring) for ring in outline["coordinates"])


def test_outline_of_a_rectangle_is_its_four_corners():
    patch = make_patch(block(2, 3))
    outline = patch_outline(patch)
    assert outline["type"] == "Polygon"
    (ring,) = outline["coordinates"]
    assert ring[0] == ring[-1] and len(ring) == 5
    assert set(map(tuple, ring)) == set(map(tuple, patch_hull(patch)["coordinates"][0]))


def test_outline_follows_the_pixels_where_a_hull_would_fill_in():
    # An L: three pixels down, then two more along the bottom.
    cells = [(ROW, COL), (ROW + 1, COL), (ROW + 2, COL), (ROW + 2, COL + 1), (ROW + 2, COL + 2)]
    patch = make_patch(cells)
    (ring,) = patch_outline(patch)["coordinates"]
    assert len(ring) == 7
    assert ring_area_px(ring) == pytest.approx(5, abs=0.01)
    assert ring_area_px(patch_hull(patch)["coordinates"][0]) > 6


def test_outline_keeps_a_hole_as_an_inner_ring():
    cells = [cell for cell in block(3, 3) if cell != (ROW + 1, COL + 1)]
    outer, hole = patch_outline(make_patch(cells))["coordinates"]
    # GeoJSON: the exterior runs counter-clockwise, a hole clockwise.
    assert ring_area_px(outer) == pytest.approx(9, abs=0.01)
    assert ring_area_px(hole) == pytest.approx(-1, abs=0.01)


def test_pixels_touching_at_a_corner_are_joined_by_a_bridge():
    # EarthRanger holds one polygon per event, and a ring may not touch
    # itself, so the shared corner is opened into a thin neck.
    outline = patch_outline(make_patch([(ROW, COL), (ROW + 1, COL + 1)]))
    (ring,) = outline["coordinates"]
    points = [tuple(p) for p in ring[:-1]]
    # Six free corners, and the shared one passed twice as two points each.
    assert len(set(points)) == len(points) == 10
    assert ring_area_px(ring) == pytest.approx(2 + CORNER_BRIDGE ** 2, abs=0.01)


def test_a_hole_touching_the_edge_at_a_corner_does_not_touch_the_outer_ring():
    # The gap at (1, 1) meets the outside only through the corner it shares
    # with the missing (0, 0) pixel.
    cells = [cell for cell in block(3, 3) if cell not in ((ROW, COL), (ROW + 1, COL + 1))]
    rings = patch_outline(make_patch(cells))["coordinates"]
    points = [tuple(p) for ring in rings for p in ring[:-1]]
    assert len(set(points)) == len(points)
    assert outline_area_px({"coordinates": rings}) == pytest.approx(7, abs=0.05)


def test_outline_of_any_connected_patch_is_one_valid_polygon():
    rng = random.Random(7)
    for _ in range(50):
        cells = [(ROW, COL)]
        while len(cells) < 40:
            row, col = rng.choice(cells)
            cell = (row + rng.choice((-1, 0, 1)), col + rng.choice((-1, 0, 1)))
            if cell not in cells:
                cells.append(cell)
        outline = patch_outline(make_patch(cells))
        rings = outline["coordinates"]
        assert outline["type"] == "Polygon"
        assert ring_area_px(rings[0]) > 0 and all(ring_area_px(r) < 0 for r in rings[1:])
        points = [tuple(p) for ring in rings for p in ring[:-1]]
        assert len(set(points)) == len(points)
        # Exactly the pixels, plus at most a bridge per pixel corner.
        assert 40 - 0.05 <= outline_area_px(outline) <= 40 + 4 * 40 * CORNER_BRIDGE ** 2 + 0.05


def test_a_patch_in_separate_pieces_falls_back_to_the_hull():
    # With an adjacency distance above 1 a patch can have gaps between its
    # pixels, and one polygon cannot follow them.
    patch = make_patch([(ROW, COL), (ROW, COL + 2)])
    assert patch_outline(patch) == patch_hull(patch)


def test_a_patch_with_no_pixels_has_no_outline():
    assert patch_outline(emptied(WITHDRAWN)) is None
