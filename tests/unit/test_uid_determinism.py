from __future__ import annotations

import re
from pathlib import Path

import pytest

from nnos.domain.uid import compute_item_uid

_HEAD = b"A" * (64 * 1024)
_TAIL = b"Z" * (64 * 1024)


def _photo(path: Path, payload: bytes) -> Path:
    path.write_bytes(payload)
    return path


def test_uid_is_order_independent_for_the_same_photo_set(tmp_path: Path) -> None:
    first = _photo(tmp_path / "front.jpg", b"front-image-bytes")
    second = _photo(tmp_path / "back.jpg", b"back-image-bytes")
    third = _photo(tmp_path / "tag.jpg", b"tag-image-bytes")

    canonical = compute_item_uid([first, second, third])

    assert compute_item_uid([third, first, second]) == canonical
    assert compute_item_uid([second, third, first]) == canonical


def test_uid_is_deterministic_across_repeated_calls(tmp_path: Path) -> None:
    photos = [
        _photo(tmp_path / f"{index}.jpg", f"image-{index}".encode()) for index in range(3)
    ]

    assert compute_item_uid(photos) == compute_item_uid(photos)
    assert compute_item_uid(iter(photos)) == compute_item_uid(photos)


def test_distinct_photo_sets_produce_distinct_uids(tmp_path: Path) -> None:
    first = _photo(tmp_path / "one.jpg", b"alpha")
    second = _photo(tmp_path / "two.jpg", b"beta")

    assert compute_item_uid([first]) != compute_item_uid([second])
    assert compute_item_uid([first, second]) != compute_item_uid([first])


def test_uid_is_sixteen_lowercase_hex_characters(tmp_path: Path) -> None:
    photo = _photo(tmp_path / "front.jpg", b"hex-contract")

    uid = compute_item_uid([photo])

    assert re.fullmatch(r"[0-9a-f]{16}", uid)
    assert len(uid) == 16


def test_empty_photo_list_raises_value_error() -> None:
    with pytest.raises(ValueError, match="사진이 없습니다"):
        compute_item_uid([])


def test_identical_bytes_at_different_paths_share_a_uid(tmp_path: Path) -> None:
    payload = b"same image bytes"
    first = _photo(tmp_path / "first.jpg", payload)
    second = _photo(tmp_path / "second-copy.jpg", payload)

    assert compute_item_uid([first]) == compute_item_uid([second])


def test_changing_the_head_changes_the_uid(tmp_path: Path) -> None:
    original = _photo(tmp_path / "original.jpg", _HEAD + b"middle" + _TAIL)
    changed = _photo(tmp_path / "changed.jpg", b"B" + _HEAD[1:] + b"middle" + _TAIL)

    assert compute_item_uid([original]) != compute_item_uid([changed])


def test_changing_the_tail_changes_the_uid(tmp_path: Path) -> None:
    original = _photo(tmp_path / "original.jpg", _HEAD + b"middle" + _TAIL)
    changed = _photo(tmp_path / "changed.jpg", _HEAD + b"middle" + _TAIL[:-1] + b"Y")

    assert compute_item_uid([original]) != compute_item_uid([changed])


def test_changes_outside_sampled_ranges_are_ignored(tmp_path: Path) -> None:
    first = _photo(tmp_path / "first.jpg", _HEAD + b"M" * 128 + _TAIL)
    second = _photo(tmp_path / "second.jpg", _HEAD + b"N" * 128 + _TAIL)

    assert compute_item_uid([first]) == compute_item_uid([second])


def test_size_difference_changes_uid_even_with_same_sampled_ranges(tmp_path: Path) -> None:
    shorter = _photo(tmp_path / "shorter.jpg", _HEAD + b"m" * 10 + _TAIL)
    longer = _photo(tmp_path / "longer.jpg", _HEAD + b"m" * 11 + _TAIL)

    assert compute_item_uid([shorter]) != compute_item_uid([longer])


def test_missing_photo_fallback_is_stable_and_path_specific(tmp_path: Path) -> None:
    first = tmp_path / "missing-front.jpg"
    second = tmp_path / "missing-back.jpg"

    assert compute_item_uid([first]) == compute_item_uid([first])
    assert compute_item_uid([first]) != compute_item_uid([second])
