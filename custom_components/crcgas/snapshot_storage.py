"""Account-scoped validated snapshots; never store credentials."""
import hashlib
import logging
from datetime import datetime
from homeassistant.helpers.storage import Store
from .const import DOMAIN
from .health import money
from .tiers import TIER_KEYS, number
from .payments import CHINA_TZ

_LOGGER = logging.getLogger(__name__)


class LiveSnapshotStore:
    def __init__(self, hass, entry_id, cons_no):
        self._store = Store(hass, 1, f"{DOMAIN}_live_{entry_id}")
        self._account = hashlib.sha256(str(cons_no).encode()).hexdigest()
        self.balance = {}
        self.tiers = {}
        self.balance_at = self.tier_at = self.success_at = None
        self._dirty = False

    @staticmethod
    def _time(value):
        if not isinstance(value, str):
            return None
        try:
            stamp = datetime.fromisoformat(value)
            return value if stamp.tzinfo is not None else None
        except ValueError:
            return None

    def current_tiers(self):
        if self.tier_at and datetime.fromisoformat(self.tier_at).astimezone(CHINA_TZ).year == datetime.now(CHINA_TZ).year:
            return dict(self.tiers)
        return {}

    async def async_load(self):
        try:
            saved = await self._store.async_load()
            if not isinstance(saved, dict) or saved.get("account") != self._account:
                return
            balance = saved.get("balance")
            if isinstance(balance, dict) and all(money(balance.get(k)) is not None for k in ("arrears", "account_balance")):
                self.balance_at = self._time(saved.get("balance_at"))
                if self.balance_at:
                    self.balance = {k: money(balance[k]) for k in ("arrears", "account_balance")}
            tiers = saved.get("tiers")
            if isinstance(tiers, dict) and all(k in TIER_KEYS for k in tiers):
                valid = bool(tiers)
                for i in (1, 2, 3):
                    keys = [f"step{i}_gas_limit", f"step{i}_gas_sum", f"step{i}_remain"]
                    if not any(k in tiers for k in keys):
                        if i == 1:
                            valid = False
                        continue
                    limit, used, remain = (number(tiers.get(k)) for k in keys)
                    if None in (limit, used, remain) or limit <= 0 or abs(limit-used-remain) > 0.001:
                        valid = False
                if valid:
                    self.tier_at = self._time(saved.get("tier_at"))
                    if self.tier_at:
                        self.tiers = {k: number(v) for k, v in tiers.items()}
            self.success_at = self._time(saved.get("success_at"))
        except Exception:
            _LOGGER.warning("燃气有效快照读取失败")

    def record_balance(self, values):
        self.balance = dict(values)
        self.balance_at = datetime.now(CHINA_TZ).isoformat()
        self._dirty = True

    def record_tiers(self, values):
        self.tiers = dict(values)
        self.tier_at = datetime.now(CHINA_TZ).isoformat()
        self._dirty = True

    def record_success(self):
        self.success_at = datetime.now(CHINA_TZ).isoformat()
        self._dirty = True

    async def async_save(self):
        if not self._dirty:
            return
        try:
            await self._store.async_save({"account": self._account, "balance": self.balance,
                "balance_at": self.balance_at, "tiers": self.tiers, "tier_at": self.tier_at,
                "success_at": self.success_at})
            self._dirty = False
        except Exception:
            _LOGGER.warning("燃气有效快照保存失败")

    async def async_remove(self):
        await self._store.async_remove()
