"""Deterministic marketplace query construction from canonical catalog fields."""

from __future__ import annotations

import re
from dataclasses import dataclass

from nnos.domain.enums import GenderTarget

_BRAND_ALIASES: dict[str, tuple[str, str]] = {
    "STONEISLAND": ("스톤아일랜드", "STONE ISLAND"),
    "BOSS": ("휴고보스", "BOSS"),
    "HUGOBOSS": ("휴고보스", "HUGO BOSS"),
    "LUCKYCHOUETTE": ("럭키슈에뜨", "LUCKY CHOUETTE"),
    "EIDER": ("아이더", "EIDER"),
    "HAZZYS": ("헤지스", "HAZZYS"),
    "NATIONALGEOGRAPHIC": ("내셔널지오그래픽", "NATIONAL GEOGRAPHIC"),
    "KARLLAGERFELD": ("칼라거펠트", "KARL LAGERFELD"),
    "SHESMISS": ("쉬즈미스", "SHE'S MISS"),
    "KENZO": ("겐조", "KENZO"),
    "SYSTEM": ("시스템", "SYSTEM"),
    "DISCOVERY": ("디스커버리", "DISCOVERY"),
    "ADIDAS": ("아디다스", "ADIDAS"),
    "LACOSTE": ("라코스테", "LACOSTE"),
    "NEWBALANCE": ("뉴발란스", "NEW BALANCE"),
    "UNIQLO": ("유니클로", "UNIQLO"),
    "ZARA": ("자라", "ZARA"),
    "TOMMYHILFIGER": ("타미힐피거", "TOMMY HILFIGER"),
    "BEANPOLE": ("빈폴", "BEANPOLE"),
    "FREDPERRY": ("프레드페리", "FRED PERRY"),
    "NIKE": ("나이키", "NIKE"),
    "JORDAN": ("조던", "JORDAN"),
    "POLHAM": ("폴햄", "POLHAM"),
    "POLO": ("폴로", "POLO"),
    "BURBERRY": ("버버리", "BURBERRY"),
    "MAISONKITSUNE": ("메종키츠네", "MAISON KITSUNE"),
    "RALPHLAUREN": ("랄프로렌", "RALPH LAUREN"),
    "CARHARTT": ("칼하트", "CARHARTT"),
    "THENORTHFACE": ("노스페이스", "THE NORTH FACE"),
    "PATAGONIA": ("파타고니아", "PATAGONIA"),
    "LEVIS": ("리바이스", "LEVI'S"),
    "STUSSY": ("스투시", "STUSSY"),
    "ARCTERYX": ("아크테릭스", "ARC'TERYX"),
    "MONCLER": ("몽클레르", "MONCLER"),
    "PRADA": ("프라다", "PRADA"),
    "GUCCI": ("구찌", "GUCCI"),
    "ACNESTUDIOS": ("아크네스튜디오", "ACNE STUDIOS"),
    "AMI": ("아미", "AMI"),
    "COMMEDESGARCONS": ("꼼데가르송", "COMME DES GARCONS"),
    "DAKS": ("닥스", "DAKS"),
    "MCM": ("엠씨엠", "MCM"),
    "FILA": ("휠라", "FILA"),
}


@dataclass(frozen=True, slots=True)
class DeterministicQuerySet:
    """Stable query variants; empty variants are omitted from ``queries``."""

    style_query: str
    primary_korean_query: str
    primary_english_query: str

    @property
    def queries(self) -> tuple[str, ...]:
        """Return unique query strings in deterministic priority order."""
        return tuple(
            dict.fromkeys(
                query
                for query in (
                    self.style_query,
                    self.primary_korean_query,
                    self.primary_english_query,
                )
                if query
            )
        )


class DeterministicQueryBuilder:
    """Build stable marketplace searches without using LLM-generated prose."""

    @staticmethod
    def _clean(value: object) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip()

    @classmethod
    def _brand_spellings(cls, canonical_brand: str) -> tuple[str, str]:
        brand = cls._clean(canonical_brand)
        key = re.sub(r"[^0-9A-Za-z가-힣]", "", brand).upper()
        if key in _BRAND_ALIASES:
            return _BRAND_ALIASES[key]
        parts = [part.strip() for part in brand.split("/") if part.strip()]
        if len(parts) > 1:
            korean_part = next((part for part in parts if re.search(r"[가-힣]", part)), "")
            english_part = next((part for part in parts if re.search(r"[A-Za-z]", part)), "")
            if korean_part and english_part:
                return korean_part, english_part
        for korean, english in _BRAND_ALIASES.values():
            if re.sub(r"[^0-9A-Za-z가-힣]", "", korean).upper() == key:
                return korean, english
        if re.search(r"[가-힣]", brand):
            return brand, ""
        return brand, brand

    @classmethod
    def build(
        cls,
        canonical_brand: str,
        core_category: str,
        gender_target: GenderTarget | str,
        style_code: str = "",
    ) -> DeterministicQuerySet:
        """Return style, Korean, and English variants in a fixed order.

        Gender is only included for kids and women, where it materially narrows
        otherwise ambiguous category queries.  The caller supplies canonical
        brand and category values; no titles, features, or free-form LLM text are
        read by this builder.
        """
        korean_brand, english_brand = cls._brand_spellings(canonical_brand)
        category = cls._clean(core_category)
        target_value = str(getattr(gender_target, "value", gender_target) or "").upper()
        gender_prefix = {
            GenderTarget.KIDS.value: "키즈",
            GenderTarget.WOMEN.value: "여성",
        }.get(target_value, "")
        korean_query = " ".join(
            part for part in (korean_brand, gender_prefix, category) if part
        )
        english_query = " ".join(
            part for part in (english_brand, gender_prefix, category) if part
        )
        code = cls._clean(style_code)
        style_query = " ".join(part for part in (korean_brand or english_brand, code) if part)
        if not re.search(r"[A-Za-z0-9]", code):
            style_query = ""
        if english_query.casefold() == korean_query.casefold():
            english_query = ""
        return DeterministicQuerySet(
            style_query=style_query,
            primary_korean_query=korean_query,
            primary_english_query=english_query,
        )


__all__ = ["DeterministicQueryBuilder", "DeterministicQuerySet"]
