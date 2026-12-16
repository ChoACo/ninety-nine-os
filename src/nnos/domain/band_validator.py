"""Pure Naver Band listing & deletion-safety validator (PR-33.3).

Mirrors ``bunjang_validator.py`` to bring Naver Band to full 1st-class parity:
- Validates title, body, price (>= 1,000 KRW, 100 KRW step), and photo presence.
- Enforces Damine store brand isolation (no Ninety-Nine tokens in Damine copy).
- Provides a strict fail-closed deletion guard: NEVER allow auto-deleting a Band
  post whose comment count is unknown (None), >= 1, or already SOLD.
"""

from __future__ import annotations

from dataclasses import dataclass

BAND_MIN_PRICE_KRW = 1_000
BAND_PRICE_STEP_KRW = 100
BAND_TITLE_MAX_LEN = 80
_DAMINE_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "나인티나인",
    "NINETY-NINE",
    "NINETYNINE",
    "99 VINTAGE",
)


@dataclass(frozen=True, slots=True)
class BandValidationResult:
    """Result of validating a Naver Band post payload before publishing."""

    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


def validate_band_listing(
    *,
    title: str,
    body: str,
    price_krw: int,
    plain_description: bool = False,
    photo_count: int | None = None,
) -> BandValidationResult:
    """Validate Naver Band listing copy, price, photos, and store brand isolation."""
    errors: list[str] = []
    warnings: list[str] = []

    clean_title = str(title or "").strip()
    clean_body = str(body or "").strip()

    if not clean_title:
        errors.append("밴드 게시 제목이 비어 있습니다.")
    elif len(clean_title) > BAND_TITLE_MAX_LEN:
        warnings.append(f"제목이 {len(clean_title)}자로 길어 모바일에서 잘릴 수 있습니다.")

    if not clean_body:
        errors.append("밴드 본문 내용이 비어 있습니다.")

    if isinstance(price_krw, bool) or not isinstance(price_krw, int):
        errors.append("밴드 판매가가 유효한 정수가 아닙니다.")
    elif price_krw < BAND_MIN_PRICE_KRW:
        errors.append(
            f"밴드 판매가({price_krw:,}원)는 최소 {BAND_MIN_PRICE_KRW:,}원 이상이어야 합니다."
        )
    elif price_krw % BAND_PRICE_STEP_KRW != 0:
        errors.append(f"밴드 판매가({price_krw:,}원)는 {BAND_PRICE_STEP_KRW}원 단위여야 합니다.")

    if photo_count is not None and photo_count <= 0:
        errors.append("밴드 게시에 필요한 상품 사진이 0장입니다.")

    if plain_description:
        combined_upper = f"{clean_title}\n{clean_body}".upper()
        leaked = [tok for tok in _DAMINE_FORBIDDEN_TOKENS if tok in combined_upper]
        if leaked:
            errors.append(
                f"다미네옷가게 밴드 게시물에 나인티나인 문구 혼입: {', '.join(leaked)}"
            )

    return BandValidationResult(
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def can_safely_delete_band_post(
    *,
    comment_count: int | None,
    post_status: str = "ACTIVE",
) -> tuple[bool, str]:
    """Fail-closed guard for Naver Band post auto-deletion.

    Returns ``(True, "OK")`` ONLY when ``comment_count == 0`` (explicitly verified)
    and the post is not marked SOLD. Unknown (``None``) or ``>= 1`` comments are
    strictly blocked to prevent deleting buyer bids or double-sale evidence.
    """
    normalized_status = str(post_status or "ACTIVE").strip().upper()
    if normalized_status == "SOLD":
        return False, "판매확정(SOLD) 게시글은 자동 삭제할 수 없습니다."
    if comment_count is None or isinstance(comment_count, bool):
        return False, "댓글 수를 확인할 수 없어 안전 차단(fail-closed)합니다."
    if int(comment_count) < 0:
        return False, "댓글 수 값이 비정상이어서 자동 삭제를 차단합니다."
    if int(comment_count) >= 1:
        return (
            False,
            f"댓글 {int(comment_count)}건이 존재하여 자동 삭제를 차단합니다 "
            "(⚠️ 경고: 이중판매 확인 필요).",
        )
    return True, "OK"
