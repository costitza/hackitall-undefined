"""Client REST + SSE pentru serverul Spice Rush. Doar biblioteca standard Python.

Optimizări față de un client urllib simplu:
- conexiuni HTTP keep-alive (una per thread): fără handshake TCP/TLS la fiecare cerere, deci
  latență mică la licitație (contează la sniping) și la prețurile din fiecare tick;
- măsurăm latența (RTT) a fiecărei cereri; licitația o folosește ca să trimită oferta la timp;
- `localhost` -> `127.0.0.1` (pe Windows, IPv6 întâi pierde ~2 s la fiecare cerere).
"""
from __future__ import annotations

import http.client
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from queue import Queue

log = logging.getLogger("client")


class ApiError(Exception):
    """Eroare HTTP de la server. `code` = codul regulii (ex. WRONG_PHASE, BID_TOO_LOW)."""

    def __init__(self, status: int, body: dict, retry_after_ms: int | None = None):
        self.status = status
        self.body = body if isinstance(body, dict) else {"error": body}
        self.retry_after_ms = retry_after_ms
        super().__init__(f"HTTP {status}: {self.body}")

    @property
    def code(self) -> str | None:
        return self.body.get("code")

    @property
    def message(self) -> str:
        return str(self.body.get("error") or self.body.get("errors") or self.body)


class LatencyTracker:
    """Ține ultimele N durate de cerere (ms) și oferă mediana / percentila 90."""

    def __init__(self, n: int = 60):
        self.samples: deque[float] = deque(maxlen=n)
        self.lock = threading.Lock()

    def add(self, ms: float):
        with self.lock:
            self.samples.append(ms)

    def pct(self, q: float, default: float = 80.0) -> float:
        with self.lock:
            s = sorted(self.samples)
        if not s:
            return default
        return s[min(len(s) - 1, int(q * len(s)))]


class Client:
    def __init__(self, server: str, api_key: str, timeout: float = 5.0, admin_secret: str | None = None):
        self.server = server.rstrip("/").replace("://localhost", "://127.0.0.1")
        u = urllib.parse.urlparse(self.server)
        self.scheme, self.host = u.scheme or "http", u.hostname or "127.0.0.1"
        self.port = u.port or (443 if self.scheme == "https" else 80)
        self.base_path = u.path.rstrip("/")
        self.api_key = api_key
        self.admin_secret = admin_secret
        self.timeout = timeout
        self.latency = LatencyTracker()
        self._local = threading.local()

    # ------------------------------------------------------------------ HTTP
    def _conn(self) -> http.client.HTTPConnection:
        c = getattr(self._local, "conn", None)
        if c is None:
            if self.scheme == "https":
                c = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                context=ssl.create_default_context())
            else:
                c = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            self._local.conn = c
        return c

    def _drop_conn(self):
        c = getattr(self._local, "conn", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        self._local.conn = None

    def request(self, method: str, path: str, body: dict | None = None, admin: bool = False,
                raw_body: bytes | None = None, content_type: str | None = None):
        data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
        headers = {"Accept": "application/json", "Connection": "keep-alive"}
        if admin:
            headers["X-Admin-Secret"] = self.admin_secret or ""
        else:
            headers["X-Api-Key"] = self.api_key
        if data is not None:
            headers["Content-Type"] = content_type or "application/json"
        # Retrimitem automat doar cererile idempotente când o conexiune keep-alive a murit.
        idempotent = method in ("GET", "PUT", "DELETE")
        for attempt in (0, 1):
            t0 = time.perf_counter()
            try:
                c = self._conn()
                c.request(method, self.base_path + path, body=data, headers=headers)
                resp = c.getresponse()
                raw = resp.read()
            except (http.client.HTTPException, OSError) as e:
                self._drop_conn()
                if attempt == 0 and (idempotent or isinstance(e, (http.client.RemoteDisconnected,
                                                                   BrokenPipeError, ConnectionResetError))):
                    continue
                raise ApiError(0, {"error": f"network: {e}"}) from None
            self.latency.add((time.perf_counter() - t0) * 1000.0)
            if resp.getheader("Connection", "").lower() == "close":
                self._drop_conn()
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = {"error": raw.decode(errors="replace")}
            if resp.status >= 400:
                retry = parsed.get("retryAfterMs") if isinstance(parsed, dict) else None
                ra = resp.getheader("Retry-After")
                if retry is None and ra:
                    try:
                        retry = int(float(ra) * 1000)
                    except ValueError:
                        retry = None
                raise ApiError(resp.status, parsed if isinstance(parsed, dict) else {"error": parsed}, retry)
            return parsed
        raise ApiError(0, {"error": "unreachable"})

    # ------------------------------------------------------------- endpoint-uri
    def me(self):
        return self.request("GET", "/teams/me")

    def game_state(self):
        return self.request("GET", "/game/state")

    def game_map(self):
        return self.request("GET", "/game/map")

    def suppliers(self):
        return self.request("GET", "/suppliers")

    def store(self, store_id: int):
        return self.request("GET", f"/stores/{int(store_id)}")

    def leaderboard(self):
        return self.request("GET", "/leaderboard")

    def bid(self, round_id: int, amount: int):
        return self.request("POST", "/auction/bid", {"roundId": int(round_id), "amount": int(amount)})

    def submit_contract(self, supplier_id: int, store_id: int, qty: int, offered: int, duration: int):
        return self.request("POST", "/contracts", {
            "supplierId": int(supplier_id), "storeId": int(store_id), "quantityPerTick": int(qty),
            "offeredPrice": int(offered), "durationTicks": int(duration)})

    def cancel_contract(self, contract_id: int):
        return self.request("DELETE", f"/contracts/{int(contract_id)}")

    def set_price(self, store_id: int, price: int):
        return self.request("PUT", f"/stores/{int(store_id)}/pricing", {
            "productCategory": "PRODUCE", "qualityTier": "STANDARD", "price": int(price)})

    # ------------------------------------------------------------------- SSE
    def start_stream(self, out: Queue, stop: threading.Event) -> threading.Thread:
        """Thread care citește /stream și pune (eveniment, date, timp_local_ms) în coadă.
        Se reconectează singur cu backoff; după fiecare conectare pune ("connected", None, t)."""
        t = threading.Thread(target=self._stream_loop, args=(out, stop), daemon=True, name="sse")
        t.start()
        return t

    def _stream_loop(self, out: Queue, stop: threading.Event):
        backoff = 1.0
        ctx = ssl.create_default_context() if self.scheme == "https" else None
        while not stop.is_set():
            try:
                req = urllib.request.Request(self.server + "/stream")
                req.add_header("X-Api-Key", self.api_key)
                req.add_header("User-Agent", "spicerush-bot/1.0")  # Cloudflare blochează „Python-urllib” (403)
                req.add_header("Accept", "text/event-stream")
                with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
                    log.info("SSE conectat")
                    out.put(("connected", None, time.time() * 1000))
                    backoff = 1.0
                    event, data, buf = None, [], b""
                    while not stop.is_set():
                        # read1 întoarce imediat ce sosesc date (iterarea pe linii ține evenimente în buffer).
                        chunk = resp.read1(65536)
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            line = raw.decode("utf-8").rstrip("\r")
                            if line == "":
                                if event and data:
                                    try:
                                        out.put((event, json.loads("\n".join(data)), time.time() * 1000))
                                    except ValueError:
                                        log.debug("SSE: JSON invalid pentru %s", event)
                                event, data = None, []
                            elif line.startswith("event:"):
                                event = line[6:].strip()
                            elif line.startswith("data:"):
                                data.append(line[5:].lstrip())
            except urllib.error.HTTPError as e:
                log.warning("SSE refuzat: HTTP %s", e.code)
            except Exception as e:
                log.warning("SSE deconectat: %s", e)
            if stop.is_set():
                return
            time.sleep(backoff)
            backoff = min(backoff * 2, 10.0)
