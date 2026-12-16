"""Stable local profiles for separately logged-in BAND accounts."""
from dataclasses import asdict, dataclass, field
import json
import os
import shutil
from pathlib import Path

from ._profile_bridge import app_data_root
from .band_session import BandSession

FIXED_SLOT_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("default", "계정 1"),
    ("slot2", "계정 2"),
)


@dataclass
class BandAccount:
    id: str
    name: str
    enabled: bool = True
    remaining: int | None = None
    detail: str = "로그인 후 예약글 확인"
    identity: str = ""
    logged_in: bool | None = None
    reserved_count: int | None = None
    reserved_posts: list[dict[str, str]] = field(default_factory=list)
    checked_at: str = ""


class BandAccounts:
    def __init__(self, root: Path | None = None):
        self.root = root or app_data_root() / "band"
        self.path = self.root / "accounts.json"

    def load(self) -> list[BandAccount]:
        if not self.path.exists():
            return [BandAccount(*slot) for slot in FIXED_SLOT_DEFAULTS]
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        fields = BandAccount.__dataclass_fields__
        loaded = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                values = {key: value for key, value in item.items() if key in fields}
                if "id" not in values or "name" not in values:
                    continue
                values["id"] = str(values["id"] or "")
                values["name"] = str(values["name"] or "")
                loaded.append(BandAccount(**values))
        slot1 = next((account for account in loaded if account.id == "default"),
                     BandAccount("default", "계정 1"))
        if not slot1.name.strip() or slot1.name == "기존 계정":
            slot1.name = "계정 1"
        slot2 = next((account for account in loaded if account.id != "default"),
                     BandAccount("slot2", "계정 2"))
        if not slot2.name.strip():
            slot2.name = "계정 2"
        return [slot1, slot2]

    def save(self, accounts):
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps([asdict(a) for a in accounts], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    def session(self, account: BandAccount) -> BandSession:
        account_id = str(account.id or "")
        if account_id not in {"default", "slot2"} and (
            len(account_id) != 32 or any(c not in "0123456789abcdef" for c in account_id)
        ):
            raise ValueError("계정 프로필 ID가 올바르지 않습니다.")
        return BandSession(self.root / account_id)

    def has_saved_profile(self, account: BandAccount) -> bool:
        profile = self.session(account).profile
        return any(path.is_file() for path in (
            profile / "Default" / "Network" / "Cookies",
            profile / "Default" / "Cookies",
            profile / "Local State",
        ))

    def reset_slot(self, accounts: list[BandAccount], account_id: str) -> BandAccount:
        account = next((item for item in accounts if item.id == account_id), None)
        if account is None:
            raise ValueError("초기화할 계정을 찾을 수 없습니다.")
        session = self.session(account)
        session.close()
        profile_dir = session.profile
        if profile_dir.exists() and profile_dir.parent == self.root / account.id:
            shutil.rmtree(profile_dir)
        account.enabled = True
        account.remaining = None
        account.detail = "로그인 후 예약글 확인"
        account.identity = ""
        account.logged_in = None
        account.reserved_count = None
        account.reserved_posts = []
        account.checked_at = ""
        self.save(accounts)
        return account
