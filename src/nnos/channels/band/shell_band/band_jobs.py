from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4

KST = timezone(timedelta(hours=9))


def earliest_schedule(now: datetime | None = None, *, hour: int = 10, minute: int = 0) -> datetime:
    now = (now or datetime.now(KST)).astimezone(KST)
    target_time = datetime.min.replace(hour=int(hour), minute=int(minute)).time()
    candidate = datetime.combine(now.date(), target_time, KST)
    while now > candidate - timedelta(minutes=40):
        candidate += timedelta(days=1)
    return candidate


DEFAULT_PRICE_TABLE: dict[str, int] = {
    "남성": 8000,
    "여성": 5000,
    "아동": 5000,
    "아우터": 2000,
    "패딩": 5000,
    "명품": 15000,
}

PADDING_KEYWORDS: tuple[str, ...] = (
    "패딩", "다운", "구스", "덕다운", "웰론", "충전재",
    "파카", "푸퍼", "경량패딩", "롱패딩", "숏패딩",
)


def is_padding(category: object) -> bool:
    text = str(category or "")
    return any(word in text for word in PADDING_KEYWORDS)


def normalize_price_table(custom: dict[str, int] | None = None) -> dict[str, int]:
    table = dict(DEFAULT_PRICE_TABLE)
    if isinstance(custom, dict):
        for key in DEFAULT_PRICE_TABLE:
            if key in custom and isinstance(custom[key], (int, float)) and int(custom[key]) >= 0:
                table[key] = int(custom[key])
    return table


def band_price(
    audience: str,
    outerwear: bool = False,
    *,
    padding: bool = False,
    luxury: bool = False,
    price_table: dict[str, int] | None = None,
) -> int:
    if audience not in ("남성", "여성", "아동"):
        raise ValueError("남성·여성·아동 구분을 선택하세요.")
    table = normalize_price_table(price_table)
    base = table[audience]
    if padding:
        addon = table["패딩"]
    elif outerwear:
        addon = table["아우터"]
    else:
        addon = 0
    luxury_addon = table["명품"] if luxury else 0
    return base + addon + luxury_addon


def listing_text(size: str, brand: str, price: int) -> str:
    identity = " ".join(" ".join(str(value).split()) for value in (size, brand) if str(value).strip())
    amount = f"{int(price):,}".replace(",", ".")
    return f"{identity}\n{amount}"


@dataclass
class BandJob:
    photos: list[str]
    content: str
    scheduled_at: str
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "대기"
    detail: str = ""
    brand: str = ""
    size: str = ""
    category: str = ""
    audience: str = ""
    outerwear: bool = False
    padding: bool = False
    luxury: bool = False
    price: int = 0
    account_id: str = ""
    analysis_required: bool = False
    manual_fields: list[str] = field(default_factory=list)
    catalog_data: dict = field(default_factory=dict)
    item_uid: str = ""
    post_key: str = ""

    def validate(self) -> None:
        if not 3 <= len(self.photos) <= 10:
            raise ValueError("한 벌의 사진은 3~10장이어야 합니다.")
        if len(set(self.photos)) != len(self.photos):
            raise ValueError("같은 사진을 한 벌에 중복 첨부할 수 없습니다.")
        if not self.content.strip():
            raise ValueError("게시글 문구를 입력하세요.")
        if self.analysis_required:
            raise ValueError("상품 분석 결과와 사진 분류를 확인하고 설정을 저장하세요.")
        when = datetime.fromisoformat(self.scheduled_at)
        if when.tzinfo is None:
            raise ValueError("예약 시간은 한국 시간 기준 미래여야 합니다.")
        when = when.astimezone(KST)
        if when.minute % 10 != 0 or when.second or when.microsecond:
            raise ValueError("예약 시간은 10분 단위로 설정해야 합니다.")
        now_kst = datetime.now(KST)
        if when <= now_kst:
            raise ValueError("예약 시간은 현재 시각보다 미래여야 합니다.")
        if when.hour == 10 and when.minute == 0 and when < earliest_schedule(now_kst, hour=10, minute=0):
            raise ValueError("오전 9시 20분 이후에는 다음날부터 예약할 수 있습니다.")
        for photo in self.photos:
            path = Path(photo)
            if not path.is_file() or path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                raise ValueError(f"사진을 찾을 수 없거나 지원하지 않습니다: {path.name}")


def save_jobs(path: Path, jobs: list[BandJob]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps([asdict(job) for job in jobs], ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def job_price(job: BandJob, price_table: dict[str, int] | None = None) -> int:
    if "price" in job.manual_fields and job.price > 0:
        return int(job.price)
    if job.audience in ("남성", "여성", "아동"):
        return band_price(
            job.audience,
            job.outerwear,
            padding=job.padding,
            luxury=job.luxury,
            price_table=price_table,
        )
    return int(job.price or 0)


def load_jobs(path: Path, price_table: dict[str, int] | None = None) -> list[BandJob]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    known_fields = set(BandJob.__dataclass_fields__)
    jobs = [BandJob(**{key: value for key, value in item.items() if key in known_fields})
            for item in data if isinstance(item, dict)]
    for job in jobs:
        if job.status == "대기":
            try:
                when = datetime.fromisoformat(job.scheduled_at).astimezone(KST)
                if when.minute % 10 != 0:
                    when = when.replace(minute=(when.minute // 10) * 10, second=0, microsecond=0)
                    job.scheduled_at = when.isoformat()
            except (ValueError, TypeError):
                pass
        if job.status in ("이번 계정 제외", "테스트 제외"):
            job.status = "대기"
        if job.status in ("작성 중", "저장 중"):
            job.status = "확인 필요"
            job.detail = "이전 실행이 중단됐습니다. 예약 목록을 확인한 뒤 새 작업으로 추가하세요."
        if job.status == "대기" and (job.audience in ("남성", "여성", "아동") or ("price" in job.manual_fields and job.price > 0)):
            resolved_price = job_price(job, price_table=price_table)
            job.price = resolved_price
            job.content = listing_text(job.size, job.brand, resolved_price)
    return jobs


def product_content(product) -> str:
    price = int(product.sale_price or product.recommended_price or 0)
    return listing_text(product.size, product.brand, price)
