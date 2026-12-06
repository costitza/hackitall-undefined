import email.utils
import json
import logging
import time
import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger("GameAPI")


class GameAPI:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers.update({
            "X-Api-Key": api_key,
            "Content-Type": "application/json",
        })
        self.last_server_offset_ms: float | None = None
        self.last_rtt_ms: float | None = None
        self.last_status: int | None = None
        self.last_created_contract: dict | None = None

    def _record_meta(self, r: requests.Response, t0_ms: float, t1_ms: float):
        self.last_rtt_ms = max(1.0, t1_ms - t0_ms)
        self.last_status = r.status_code
        date_hdr = r.headers.get("Date") or r.headers.get("date")
        if date_hdr:
            try:
                dt = email.utils.parsedate_to_datetime(date_hdr)
                server_mid_ms = dt.timestamp() * 1000.0 + 500.0
                local_mid_ms = 0.5 * (t0_ms + t1_ms)
                sample_off = server_mid_ms - local_mid_ms
                if abs(sample_off) > 800.0:
                    if self.last_server_offset_ms is None:
                        self.last_server_offset_ms = sample_off
                    else:
                        self.last_server_offset_ms = 0.7 * self.last_server_offset_ms + 0.3 * sample_off
            except Exception:
                pass

    def get_me(self) -> dict:
        t0 = time.time() * 1000.0
        r = self.session.get(f"{self.base_url}/teams/me", timeout=5)
        self._record_meta(r, t0, time.time() * 1000.0)
        r.raise_for_status()
        return r.json()

    def set_display_name(self, display_name: str) -> bool:
        try:
            r = self.session.put(
                f"{self.base_url}/teams/me",
                json={"displayName": display_name},
                timeout=3,
            )
            return r.ok
        except Exception:
            return False

    def get_game_state(self) -> dict:
        t0 = time.time() * 1000.0
        r = self.session.get(f"{self.base_url}/game/state", timeout=5)
        self._record_meta(r, t0, time.time() * 1000.0)
        r.raise_for_status()
        return r.json()

    def get_suppliers(self) -> list:
        t0 = time.time() * 1000.0
        r = self.session.get(f"{self.base_url}/suppliers", timeout=5)
        self._record_meta(r, t0, time.time() * 1000.0)
        r.raise_for_status()
        return r.json()

    def get_store(self, store_id: int) -> dict:
        r = self.session.get(f"{self.base_url}/stores/{store_id}", timeout=5)
        r.raise_for_status()
        return r.json()

    def bid(self, round_id: int, amount: int) -> bool:
        t0 = time.time() * 1000.0
        r = self.session.post(
            f"{self.base_url}/auction/bid",
            json={"roundId": int(round_id), "amount": int(amount)},
            timeout=3,
        )
        self._record_meta(r, t0, time.time() * 1000.0)
        if r.status_code == 429:
            wait_ms = 500
            try:
                wait_ms = r.json().get("retryAfterMs", 500)
            except Exception:
                pass
            time.sleep(wait_ms / 1000.0)
            return False
        if not r.ok:
            log.debug(f"Bid rejected ({r.status_code}): {r.text}")
            return False
        return True

    def create_contract(
        self, supplier_id: int, store_id: int, qty_per_tick: int, offered_price: int, duration_ticks: int
    ) -> tuple[bool, str]:
        payload = {
            "supplierId": int(supplier_id),
            "storeId": int(store_id),
            "quantityPerTick": int(qty_per_tick),
            "offeredPrice": int(offered_price),
            "durationTicks": int(duration_ticks),
        }
        self.last_created_contract = None
        t0 = time.time() * 1000.0
        r = self.session.post(f"{self.base_url}/contracts", json=payload, timeout=3)
        self._record_meta(r, t0, time.time() * 1000.0)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 0.5)))
            return False, "429"
        if not r.ok:
            log.warning(f"Contract rejected ({r.status_code}): {r.text}")
            return False, r.text
        try:
            parsed = json.loads(r.text) if r.text else None
            if isinstance(parsed, dict):
                self.last_created_contract = parsed
        except Exception:
            pass
        return True, ""

    def cancel_contract(self, contract_id: int) -> bool:
        t0 = time.time() * 1000.0
        r = self.session.delete(f"{self.base_url}/contracts/{contract_id}", timeout=3)
        self._record_meta(r, t0, time.time() * 1000.0)
        return r.ok

    def set_price(self, store_id: int, price: int) -> bool:
        payload = {
            "productCategory": "PRODUCE",
            "qualityTier": "STANDARD",
            "price": int(price),
        }
        t0 = time.time() * 1000.0
        r = self.session.put(f"{self.base_url}/stores/{store_id}/pricing", json=payload, timeout=3)
        self._record_meta(r, t0, time.time() * 1000.0)
        if not r.ok:
            log.warning(f"Price rejected ({r.status_code}): {r.text}")
            return False
        return True
