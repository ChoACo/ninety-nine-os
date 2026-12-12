from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from nnos.intelligence.grouping import (
    FORCED_TIME_GAP_SECONDS,
    _balance_small_groups,
    capture_time_for_path,
    discover_images,
    group_images_by_capture_time,
    sort_images_chronologically,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.grouping_cache_repo import GroupingCacheRepository


def _write_photo(path: Path, color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (120, 160), (225, 223, 216))
    draw = ImageDraw.Draw(image)
    draw.polygon(((35, 24), (85, 24), (108, 142), (12, 142)), fill=color)
    draw.rectangle((47, 45, 73, 58), fill=(235, 230, 215))
    image.save(path)
    return path


def _timestamp_path(folder: Path, moment: datetime) -> Path:
    return folder / f"{moment:%Y%m%d_%H%M%S}.jpg"


def test_body_tag_to_next_body_stays_two_products_at_three_second_gap(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 1, 10, 0, 0)
    photos = [
        _write_photo(_timestamp_path(tmp_path, start), (180, 35, 45)),
        _write_photo(_timestamp_path(tmp_path, start + timedelta(seconds=1)), (180, 35, 45)),
        _write_photo(_timestamp_path(tmp_path, start + timedelta(seconds=3)), (35, 90, 175)),
        _write_photo(_timestamp_path(tmp_path, start + timedelta(seconds=4)), (35, 90, 175)),
    ]
    types = dict(zip(map(str, photos), ("FRONT", "TAG", "FRONT", "TAG"), strict=True))

    groups = group_images_by_capture_time(photos, shot_types=types)

    assert [[path.name for path in group] for group in groups] == [
        [photos[0].name, photos[1].name],
        [photos[2].name, photos[3].name],
    ]


def test_front_burst_and_25_second_shoot_interval_preserve_order(tmp_path: Path) -> None:
    start = datetime(2026, 12, 1, 11, 0, 0)
    photos = [
        _write_photo(_timestamp_path(tmp_path, start), (180, 35, 45)),
        _write_photo(_timestamp_path(tmp_path, start + timedelta(seconds=25)), (180, 35, 45)),
        _write_photo(_timestamp_path(tmp_path, start + timedelta(seconds=27)), (180, 35, 45)),
    ]
    types = dict(zip(map(str, photos), ("UPPER", "FRONT", "FRONT"), strict=True))

    groups = group_images_by_capture_time(photos, shot_types=types)

    assert len(groups) == 1
    # Only the representative FRONT is promoted; all remaining photos retain
    # their original shooting chronology rather than being sorted by shot role.
    assert groups[0] == [photos[1], photos[0], photos[2]]


def test_small_tag_fragments_attach_back_and_front_fragments_forward(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 1, 12, 0, 0)
    photos = [
        _write_photo(_timestamp_path(tmp_path, start + timedelta(seconds=i * 2)), (90, 40, 140))
        for i in range(7)
    ]
    types = dict(
        zip(
            map(str, photos),
            ("FRONT", "BACK", "DETAIL", "TAG", "FRONT", "BACK", "DETAIL"),
            strict=True,
        )
    )
    type_by_path = dict(zip(photos, types.values(), strict=True))
    cuts, _sources = _balance_small_groups(
        photos,
        type_by_path,
        {2, 3, 4},
        {2: "ai_front_start", 3: "ai_tag_to_front", 4: "user_timeline_cut"},
        None,
    )

    assert cuts == {3}


def test_time_gap_threshold_is_exactly_three_minutes(tmp_path: Path) -> None:
    start = datetime(2026, 12, 1, 13, 0, 0)
    photos = [
        _write_photo(_timestamp_path(tmp_path, start), (180, 35, 45)),
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=FORCED_TIME_GAP_SECONDS - 1)),
            (35, 90, 175),
        ),
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=FORCED_TIME_GAP_SECONDS * 2)),
            (35, 90, 175),
        ),
    ]

    groups = group_images_by_capture_time(photos)

    # The 179-second interval does not create a time boundary; the later
    # 180-second interval does. The final one-shot group is protected.
    assert [len(group) for group in groups] == [2, 1]


def test_user_cut_merge_feedback_has_priority_and_classification_cache_skips_api(
    tmp_path: Path,
) -> None:
    photos = [
        _write_photo(tmp_path / f"photo-{index}.jpg", (100 + index, 40, 140))
        for index in range(4)
    ]
    hashes = [GroupingCacheRepository.sha256_file(path) for path in photos]
    types = ["FRONT", "BACK", "FRONT", "BACK"]
    with LedgerDatabase(tmp_path / "ledger.sqlite3") as db:
        cache = GroupingCacheRepository(db)
        cache.learn_boundaries(hashes, types, {0, 2})
        assert cache.get_learned_decisions(hashes, types) == {0: True, 1: False, 2: True}

        ordered_types = dict(zip(map(str, photos), types, strict=True))
        learned = cache.get_learned_decisions(hashes, types)
        groups = group_images_by_capture_time(
            photos, shot_types=ordered_types, learned_decisions=learned
        )
        assert [len(group) for group in groups] == [1, 2, 1]

        cache.cache_classification(
            sha256=hashes[0],
            shot_type="FRONT",
            confidence=0.97,
            rotation_degrees=90,
            rotation_confidence=0.93,
            model="fixture-model",
        )
        upright = cache.apply_rotation_correction(
            photos[0], output_path=tmp_path / "upright.jpg"
        )
        assert upright != photos[0]
        with Image.open(upright) as image:
            assert image.size == (160, 120)
        cache.cache_classification(
            sha256=hashes[0],
            shot_type="FRONT",
            confidence=0.97,
            rotation_degrees=90,
            rotation_confidence=0.87,
            model="fixture-model",
        )
        assert cache.apply_rotation_correction(photos[0]) == photos[0]

        from nnos.intelligence.openrouter_client import OpenRouterClient

        client = OpenRouterClient.__new__(OpenRouterClient)
        client._grouping_cache_repo = cache
        calls: list[object] = []

        def fake_call_role(*_args: object, **_kwargs: object) -> SimpleNamespace:
            calls.append(None)
            return SimpleNamespace(
                data={"results": []},
                model="fixture-model",
            )

        client.call_role = fake_call_role  # type: ignore[method-assign]
        assert client.classify_shots([photos[0]]) == {str(photos[0]): "FRONT"}
        assert calls == []


def test_hash_named_vault_files_sort_by_captured_time(tmp_path: Path) -> None:
    names = sorted(
        f"{hashlib.sha256(f'vault-{index}'.encode()).hexdigest()}_1200.jpg"
        for index in range(4)
    )
    photos = [
        _write_photo(tmp_path / name, (60 + index, 70, 80))
        for index, name in enumerate(names)
    ]
    start = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    captured_times = {
        path: start + timedelta(minutes=index * 10)
        for index, path in enumerate(reversed(photos))
    }

    ordered = sort_images_chronologically(photos, captured_times)

    assert ordered == list(reversed(photos))


def test_boundary_history_only_applies_to_exact_hash_pairs(tmp_path: Path) -> None:
    history = [
        _write_photo(tmp_path / "history-a.jpg", (10, 20, 30)),
        _write_photo(tmp_path / "history-b.jpg", (40, 50, 60)),
    ]
    history_hashes = [GroupingCacheRepository.sha256_file(path) for path in history]
    start = datetime(2026, 12, 9, 10, 0, 0)
    photos = [
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=offset)),
            (180, 35, 45) if index < 4 else (35, 90, 175),
        )
        for index, offset in enumerate((0, 5, 10, 15, 20, 25, 30))
    ]
    types = ("FRONT", "BACK", "DETAIL", "CARE_LABEL", "FRONT", "BACK", "DETAIL")
    shot_types = dict(zip(map(str, photos), types, strict=True))
    hashes = [GroupingCacheRepository.sha256_file(path) for path in photos]
    with LedgerDatabase(tmp_path / "history.sqlite3") as db:
        cache = GroupingCacheRepository(db)
        cache.learn_boundaries(history_hashes, ("CARE_LABEL", "FRONT"), ())
        assert cache.get_learned_decisions(
            history_hashes, ("CARE_LABEL", "FRONT")
        ) == {0: False}
        learned = cache.get_learned_decisions(hashes, types)
        assert learned == {}

        short_groups = group_images_by_capture_time(
            photos, shot_types=shot_types, learned_decisions=learned
        )
        assert [len(group) for group in short_groups] == [4, 3]

        delayed_times = {
            path: start + timedelta(seconds=offset)
            for path, offset in zip(photos, (0, 5, 10, 15, 215, 220, 225), strict=True)
        }
        long_groups = group_images_by_capture_time(
            photos,
            shot_types=shot_types,
            captured_times=delayed_times,
            learned_decisions=learned,
        )
        assert [len(group) for group in long_groups] == [4, 3]


def test_front_after_second_position_keeps_capture_order(tmp_path: Path) -> None:
    start = datetime(2026, 12, 9, 13, 0, 0)
    photos = [
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=offset)),
            (90, 40, 140),
        )
        for offset in (0, 10, 20, 30)
    ]
    shot_types = dict(
        zip(map(str, photos), ("BACK", "DETAIL", "FRONT", "DETAIL"), strict=True)
    )

    groups = group_images_by_capture_time(photos, shot_types=shot_types)

    assert [path.name for path in groups[0]] == [path.name for path in photos]


def test_consecutive_front_without_tags_stays_single_product(tmp_path: Path) -> None:
    start = datetime(2026, 12, 9, 14, 0, 0)
    photos = [
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=offset)),
            (180, 35, 45),
        )
        for offset in (0, 10, 20, 30, 40, 50)
    ]
    shot_types = dict(
        zip(
            map(str, photos),
            ("FRONT", "BACK", "DETAIL", "FRONT", "DETAIL", "BACK"),
            strict=True,
        )
    )

    groups = group_images_by_capture_time(photos, shot_types=shot_types)

    assert [len(group) for group in groups] == [6]
    assert [path.name for path in groups[0]] == [path.name for path in photos]


def test_filename_timestamp_precedes_exif_and_captured_times_are_used(
    tmp_path: Path,
) -> None:
    path = _write_photo(tmp_path / "20261203_161259.jpg", (180, 35, 45))
    image = Image.open(path)
    exif = image.getexif()
    exif[36867] = "2026:12:04 12:00:00"
    image.save(path, exif=exif)
    assert group_images_by_capture_time([path])[0] == [path]

    no_timestamp = [
        _write_photo(tmp_path / f"uuid-{i}.jpg", (50 + i, 60, 70)) for i in range(4)
    ]
    start = datetime(2026, 12, 3, 16, 12, 0, tzinfo=UTC)
    captured_times = {
        path: start + timedelta(seconds=offset)
        for path, offset in zip(no_timestamp, (0, 5, 185, 190), strict=True)
    }
    groups = group_images_by_capture_time(no_timestamp, captured_times=captured_times)
    assert [len(group) for group in groups] == [2, 2]


def test_filename_order_wins_over_shuffled_mtime_and_millisecond_timestamps(
    tmp_path: Path,
) -> None:
    names = (
        "20261207_151933500.jpg",
        "20261207_151717.jpg",
        "20261207_151933.jpg",
        "20261207_151907.jpg",
    )
    photos = {name: _write_photo(tmp_path / name, (180, 35, 45)) for name in names}
    shuffled_mtimes = {
        "20261207_151933500.jpg": 1_700_000_100,
        "20261207_151717.jpg": 1_700_000_400,
        "20261207_151933.jpg": 1_700_000_300,
        "20261207_151907.jpg": 1_700_000_200,
    }
    for name, mtime in shuffled_mtimes.items():
        os.utime(photos[name], (mtime, mtime))

    ordered = sort_images_chronologically(photos.values())

    assert [path.name for path in ordered] == [
        "20261207_151717.jpg",
        "20261207_151907.jpg",
        "20261207_151933.jpg",
        "20261207_151933500.jpg",
    ]
    assert capture_time_for_path(photos["20261207_151933500.jpg"]) == (
        "2026-12-07T15:19:33.500000+00:00"
    )

    shot_types = {
        str(photos["20261207_151717.jpg"]): "FRONT",
        str(photos["20261207_151907.jpg"]): "BACK",
        str(photos["20261207_151933.jpg"]): "DETAIL",
        str(photos["20261207_151933500.jpg"]): "TAG",
    }
    groups = group_images_by_capture_time(photos.values(), shot_types=shot_types)

    assert [[path.name for path in group] for group in groups] == [
        [
            "20261207_151717.jpg",
            "20261207_151907.jpg",
            "20261207_151933.jpg",
            "20261207_151933500.jpg",
        ]
    ]


def test_later_tag_only_fragment_merges_after_unmergeable_fragment(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 7, 15, 0, 0)
    offsets = (0, 2, 4, 300, 302, 304, 600, 602, 604)
    photos = [
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=offset)),
            (180, 35, 45),
        )
        for offset in offsets
    ]
    shot_types = dict(
        zip(
            map(str, photos),
            (
                "FRONT",
                "BACK",
                "DETAIL",
                "FRONT",
                "TAG",
                "CARE_LABEL",
                "FRONT",
                "BACK",
                "DETAIL",
            ),
            strict=True,
        )
    )

    groups = group_images_by_capture_time(
        photos,
        shot_types=shot_types,
        learned_decisions={2: True, 3: True},
    )

    assert [[path.name for path in group] for group in groups] == [
        [photos[0].name, photos[1].name, photos[2].name],
        [photos[3].name, photos[4].name, photos[5].name],
        [photos[6].name, photos[7].name, photos[8].name],
    ]


def test_unclassified_fifteen_photos_split_into_three_hanger_swap_products(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 8, 10, 0, 0)
    offsets = (
        0,
        10,
        20,
        30,
        40,
        100,
        110,
        120,
        130,
        140,
        200,
        210,
        220,
        230,
        240,
    )
    colors = ((180, 35, 45), (35, 90, 175), (45, 145, 75))
    photos = [
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=offset)),
            colors[index // 5],
        )
        for index, offset in enumerate(offsets)
    ]

    groups = group_images_by_capture_time(photos)

    assert [[path.name for path in group] for group in groups] == [
        [path.name for path in photos[0:5]],
        [path.name for path in photos[5:10]],
        [path.name for path in photos[10:15]],
    ]


def test_care_label_after_hanger_swap_gap_stays_with_previous_product(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 8, 12, 0, 0)
    offsets = (0, 8, 16, 71)
    photos = [
        _write_photo(
            _timestamp_path(tmp_path, start + timedelta(seconds=offset)),
            (90, 40, 140),
        )
        for offset in offsets
    ]
    shot_types = dict(
        zip(
            map(str, photos),
            ("FRONT", "BACK", "DETAIL", "CARE_LABEL"),
            strict=True,
        )
    )

    groups = group_images_by_capture_time(photos, shot_types=shot_types)

    assert [[path.name for path in group] for group in groups] == [
        [path.name for path in photos]
    ]


def test_folder_discovery_skips_derived_and_exception_directories(tmp_path: Path) -> None:
    _write_photo(tmp_path / "original.jpg", (180, 35, 45))
    _write_photo(tmp_path / "sample_studio.jpg", (35, 90, 175))
    _write_photo(tmp_path / "원본사진" / "nested.jpg", (45, 145, 75))
    _write_photo(tmp_path / "확인요망" / "nested.jpg", (160, 110, 30))
    _write_photo(tmp_path / ".ninety-nine-studio" / "nested.jpg", (120, 55, 150))

    assert [path.name for path in discover_images(tmp_path)] == ["original.jpg"]
