import logging
import time
import requests

log = logging.getLogger("GameAPI")


class GameAPI:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "X-Api-Key": api_key,
            "Content-Type": "application/json",
        })

    def get_me(self) -> dict:
        r = self.session.get(f"{self.base_url}/teams/me", timeout=5)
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
        r = self.session.get(f"{self.base_url}/game/state", timeout=5)
        r.raise_for_status()
        return r.json()

    def get_suppliers(self) -> list:
        r = self.session.get(f"{self.base_url}/suppliers", timeout=5)
        r.raise_for_status()
        return r.json()

    def get_store(self, store_id: int) -> dict:
        r = self.session.get(f"{self.base_url}/stores/{store_id}", timeout=5)
        r.raise_for_status()
        return r.json()

    def bid(self, round_id: int, amount: int) -> bool:
        r = self.session.post(
            f"{self.base_url}/auction/bid",
            json={"roundId": int(round_id), "amount": int(amount)},
            timeout=3,
        )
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
        r = self.session.post(f"{self.base_url}/contracts", json=payload, timeout=3)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 0.5)))
            return False, "429"
        if not r.ok:
            log.warning(f"Contract rejected ({r.status_code}): {r.text}")
            return False, r.text
        return True, ""

    def cancel_contract(self, contract_id: int) -> bool:
        r = self.session.delete(f"{self.base_url}/contracts/{contract_id}", timeout=3)
        return r.ok

    def set_price(self, store_id: int, price: int) -> bool:
        payload = {
            "productCategory": "PRODUCE",
            "qualityTier": "STANDARD",
            "price": int(price),
        }
        r = self.session.put(f"{self.base_url}/stores/{store_id}/pricing", json=payload, timeout=3)
        if not r.ok:
            log.warning(f"Price rejected ({r.status_code}): {r.text}")
            return False
        return True
