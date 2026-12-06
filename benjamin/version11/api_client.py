import email.utils
import http.client
import json
import logging
import socket
import statistics
import threading
import time
import urllib.parse

log = logging.getLogger("GameAPI")


class APIError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class GameAPI:
    """Zero-dependency HTTP/1.1 keep-alive client built on stdlib http.client."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlsplit(self.base_url)
        self.scheme = parsed.scheme or "http"
        self.host = parsed.hostname or "localhost"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.api_key = api_key
        self._local = threading.local()
        self.last_server_offset_ms: float | None = None
        self._date_offset_samples: list[float] = []
        self.robust_clock_sync: bool = True
        self.last_rtt_ms: float | None = None
        self.last_status: int | None = None
        self.bid_rate_limit_until: float = 0.0
        self.last_created_contract: dict | None = None

    def _new_conn(self, timeout: float = 5.0) -> http.client.HTTPConnection:
        if self.scheme == "https":
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        return conn

    def _get_conn(self, timeout: float = 5.0) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.sock is None:
            conn = self._new_conn(timeout=timeout)
            self._local.conn = conn
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
        return conn

    def _close_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, dict[str, str], str]:
        full_path = f"{self.base_path}{path}"
        headers = {
            "X-Api-Key": self.api_key,
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None

        last_err: Exception | None = None
        for attempt in range(2):
            conn = None
            try:
                conn = self._get_conn(timeout=timeout)
                t0_ms = time.time() * 1000.0
                conn.request(method, full_path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                t1_ms = time.time() * 1000.0
                raw = resp.read().decode("utf-8", errors="replace")
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                self.last_rtt_ms = max(1.0, t1_ms - t0_ms)
                self.last_status = resp.status
                date_hdr = resp_headers.get("date")
                if date_hdr:
                    try:
                        dt = email.utils.parsedate_to_datetime(date_hdr)
                        server_mid_ms = dt.timestamp() * 1000.0 + 500.0
                        local_mid_ms = 0.5 * (t0_ms + t1_ms)
                        sample_off = server_mid_ms - local_mid_ms
                        if self.robust_clock_sync:
                            # Task 1.6: Collect median of Date samples (no >800ms blind spot),
                            # rejecting high-RTT / extreme-outlier samples.
                            if self.last_rtt_ms <= 2000.0 and abs(sample_off) < 86_400_000.0:
                                if len(self._date_offset_samples) >= 3:
                                    med = statistics.median(self._date_offset_samples)
                                    if abs(sample_off - med) > 2500.0:
                                        sample_off = med + (2500.0 if sample_off > med else -2500.0)
                                self._date_offset_samples.append(sample_off)
                                if len(self._date_offset_samples) > 15:
                                    self._date_offset_samples = self._date_offset_samples[-15:]
                                self.last_server_offset_ms = float(statistics.median(self._date_offset_samples))
                        elif abs(sample_off) > 800.0:
                            if self.last_server_offset_ms is None:
                                self.last_server_offset_ms = sample_off
                            else:
                                self.last_server_offset_ms = 0.7 * self.last_server_offset_ms + 0.3 * sample_off
                    except Exception:
                        pass
                return resp.status, resp_headers, raw
            except (http.client.HTTPException, OSError) as err:
                last_err = err
                self._close_conn()
                if attempt == 0:
                    continue
        raise last_err if last_err is not None else RuntimeError("HTTP request failed")

    def open_sse_stream(self, timeout: float = 60.0) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Open a dedicated streaming HTTPConnection for GET /stream."""
        conn = self._new_conn(timeout=timeout)
        headers = {
            "X-Api-Key": self.api_key,
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
        conn.request("GET", f"{self.base_path}/stream", headers=headers)
        resp = conn.getresponse()
        if resp.status >= 400:
            body = resp.read().decode("utf-8", errors="replace")
            conn.close()
            raise APIError(resp.status, body)
        return conn, resp

    def get_me(self) -> dict:
        status, _, raw = self._request("GET", "/teams/me", timeout=5.0)
        if status >= 400:
            raise APIError(status, raw)
        return json.loads(raw)

    def set_display_name(self, display_name: str) -> bool:
        try:
            status, _, _ = self._request("PUT", "/teams/me", payload={"displayName": display_name}, timeout=3.0)
            return 200 <= status < 300
        except Exception:
            return False

    def get_game_state(self) -> dict:
        status, _, raw = self._request("GET", "/game/state", timeout=5.0)
        if status >= 400:
            raise APIError(status, raw)
        return json.loads(raw)

    def get_suppliers(self) -> list:
        status, _, raw = self._request("GET", "/suppliers", timeout=5.0)
        if status >= 400:
            raise APIError(status, raw)
        return json.loads(raw)

    def get_store(self, store_id: int) -> dict:
        status, _, raw = self._request("GET", f"/stores/{store_id}", timeout=5.0)
        if status >= 400:
            raise APIError(status, raw)
        return json.loads(raw)

    def bid(self, round_id: int, amount: int) -> bool:
        status, headers, raw = self._request(
            "POST",
            "/auction/bid",
            payload={"roundId": int(round_id), "amount": int(amount)},
            timeout=3.0,
        )
        if status == 429:
            wait_ms = 500
            try:
                wait_ms = json.loads(raw).get("retryAfterMs", 500)
            except Exception:
                try:
                    wait_ms = int(float(headers.get("retry-after", 0.5)) * 1000)
                except Exception:
                    pass
            # Non-blocking: record cooldown timestamp so caller/timer loop is not stalled
            self.bid_rate_limit_until = max(self.bid_rate_limit_until, time.time() + max(0.05, wait_ms / 1000.0))
            return False
        if not (200 <= status < 300):
            log.debug(f"Bid rejected ({status}): {raw}")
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
        status, headers, raw = self._request("POST", "/contracts", payload=payload, timeout=3.0)
        if status == 429:
            try:
                time.sleep(float(headers.get("retry-after", 0.5)))
            except Exception:
                time.sleep(0.5)
            return False, "429"
        if not (200 <= status < 300):
            log.warning(f"Contract rejected ({status}): {raw}")
            return False, raw
        try:
            parsed = json.loads(raw) if raw else None
            if isinstance(parsed, dict):
                self.last_created_contract = parsed
        except Exception:
            pass
        return True, ""

    def cancel_contract(self, contract_id: int) -> bool:
        status, _, _ = self._request("DELETE", f"/contracts/{contract_id}", timeout=3.0)
        return 200 <= status < 300

    def set_price(self, store_id: int, price: int) -> bool:
        payload = {
            "productCategory": "PRODUCE",
            "qualityTier": "STANDARD",
            "price": int(price),
        }
        status, _, raw = self._request("PUT", f"/stores/{store_id}/pricing", payload=payload, timeout=3.0)
        if not (200 <= status < 300):
            log.warning(f"Price rejected ({status}): {raw}")
            return False
        return True
