"""Client HTTP + SSE pentru serverul Spice Rush.

Folosește doar biblioteca standard Python (fără pip install).
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from queue import Queue

log = logging.getLogger("client")


class ApiError(Exception):
    """Eroare HTTP de la server. `code` e codul de regulă al jocului (ex. WRONG_PHASE)."""

    def __init__(self, status: int, body: dict, retry_after_ms: int | None = None):
        self.status = status
        self.body = body
        self.retry_after_ms = retry_after_ms
        super().__init__(f"HTTP {status}: {body}")

    @property
    def code(self) -> str | None:
        return self.body.get("code")

    @property
    def message(self) -> str:
        return str(self.body.get("error") or self.body.get("errors") or self.body)


class Client:
    def __init__(self, server: str, api_key: str, timeout: float = 5.0):
        # Pe Windows, "localhost" încearcă întâi IPv6 (::1) și pierde ~2 s la FIECARE request,
        # pentru că serverul ascultă doar pe IPv4. Folosim direct 127.0.0.1.
        self.server = server.rstrip("/").replace("://localhost", "://127.0.0.1")
        self.api_key = api_key
        self.timeout = timeout

    # ------------------------------------------------------------------ HTTP
    def _request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.server + path, data=data, method=method)
        req.add_header("X-Api-Key", self.api_key)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"error": raw.decode(errors="replace")}
            retry = parsed.get("retryAfterMs") if isinstance(parsed, dict) else None
            if retry is None and e.headers.get("Retry-After"):
                try:
                    retry = int(float(e.headers["Retry-After"]) * 1000)
                except ValueError:
                    retry = None
            raise ApiError(e.code, parsed if isinstance(parsed, dict) else {"error": parsed}, retry) from None

    def me(self):
        return self._request("GET", "/teams/me")

    def game_state(self):
        return self._request("GET", "/game/state")

    def game_map(self):
        return self._request("GET", "/game/map")

    def suppliers(self):
        return self._request("GET", "/suppliers")

    def store(self, store_id: int):
        return self._request("GET", f"/stores/{store_id}")

    def bid(self, round_id: int, amount: int):
        return self._request("POST", "/auction/bid", {"roundId": int(round_id), "amount": int(amount)})

    def submit_contract(self, supplier_id: int, store_id: int, qty: int, offered_price: int, duration: int):
        return self._request("POST", "/contracts", {
            "supplierId": int(supplier_id),
            "storeId": int(store_id),
            "quantityPerTick": int(qty),
            "offeredPrice": int(offered_price),
            "durationTicks": int(duration),
        })

    def cancel_contract(self, contract_id: int):
        return self._request("DELETE", f"/contracts/{int(contract_id)}")

    def set_price(self, store_id: int, price: int):
        return self._request("PUT", f"/stores/{int(store_id)}/pricing", {
            "productCategory": "PRODUCE",
            "qualityTier": "STANDARD",
            "price": int(price),
        })

    # ------------------------------------------------------------------- SSE
    def start_stream(self, out: Queue, stop: threading.Event) -> threading.Thread:
        """Pornește un thread care citește /stream și pune (nume_eveniment, date) în coadă.

        Se reconectează singur cu backoff. După fiecare (re)conectare pune ("connected", None).
        """
        t = threading.Thread(target=self._stream_loop, args=(out, stop), daemon=True, name="sse")
        t.start()
        return t

    def _stream_loop(self, out: Queue, stop: threading.Event):
        backoff = 1.0
        while not stop.is_set():
            try:
                req = urllib.request.Request(self.server + "/stream")
                req.add_header("X-Api-Key", self.api_key)
                req.add_header("Accept", "text/event-stream")
                # Heartbeat la 15 s, deci un timeout de citire de 45 s detectează conexiunea moartă.
                with urllib.request.urlopen(req, timeout=45) as resp:
                    log.info("SSE conectat")
                    out.put(("connected", None))
                    backoff = 1.0
                    event, data = None, []
                    buf = b""
                    while not stop.is_set():
                        # read1 întoarce imediat ce sosesc date. Iterarea pe linii (`for line in resp`)
                        # ține evenimentele în buffer câteva secunde — fatal la licitație.
                        chunk = resp.read1(65536)
                        if not chunk:
                            break  # serverul a închis stream-ul
                        buf += chunk
                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            line = raw.decode("utf-8").rstrip("\r")
                            if line == "":
                                if event and data:
                                    try:
                                        out.put((event, json.loads("\n".join(data))))
                                    except ValueError:
                                        log.debug("SSE: JSON invalid pentru %s", event)
                                event, data = None, []
                            elif line.startswith("event:"):
                                event = line[6:].strip()
                            elif line.startswith("data:"):
                                data.append(line[5:].lstrip())
            except urllib.error.HTTPError as e:
                log.warning("SSE refuzat: HTTP %s", e.code)
            except Exception as e:  # rețea, timeout, server oprit
                log.warning("SSE deconectat: %s", e)
            if stop.is_set():
                return
            time.sleep(backoff)
            backoff = min(backoff * 2, 15.0)
