"""
Cliente football-data.org v4 (https://www.football-data.org/documentation/quickstart).

Auth: header `X-Auth-Token: <API_KEY>`.  Base: https://api.football-data.org/v4
Mundial 2026: competición code "WC" (id 2000), season 2026.
Plan gratuito: incluye el Mundial (fixture completo, en vivo). 10 req/min.
Los goleadores/alineaciones pueden no estar disponibles en el free tier.
Horarios en UTC (utcDate) → se convierten a hora Argentina.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.services.flags import es_name, flag_for

logger = logging.getLogger(__name__)

AR_TZ = ZoneInfo(settings.display_timezone)
UTC = ZoneInfo("UTC")

_STATUS_MAP = {
    "SCHEDULED": "NS", "TIMED": "NS",
    "IN_PLAY": "LIVE", "PAUSED": "HT",
    "FINISHED": "FT", "AWARDED": "FT",
    "POSTPONED": "POSTP", "SUSPENDED": "POSTP", "CANCELLED": "POSTP",
}
_FINISHED = {"FT", "AET", "PEN"}

_STAGE_ES = {
    "GROUP_STAGE": "Fase de grupos", "LEAGUE_STAGE": "Fase de grupos",
    "LAST_32": "16avos", "ROUND_OF_32": "16avos",
    "LAST_16": "Octavos", "ROUND_OF_16": "Octavos",
    "QUARTER_FINALS": "Cuartos", "SEMI_FINALS": "Semifinal",
    "THIRD_PLACE": "3er puesto", "FINAL": "Final", "PLAY_OFFS": "Repechaje",
}


class FootballDataError(RuntimeError):
    pass


class _RateLimiter:
    def __init__(self, max_per_min: int) -> None:
        self.max = max_per_min
        self.calls: deque[float] = deque()

    def acquire(self) -> None:
        now = time.monotonic()
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        if len(self.calls) >= self.max:
            raise FootballDataError(f"Rate limit {self.max}/min alcanzado.")
        self.calls.append(now)


def _to_int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class FootballDataClient:
    def __init__(self) -> None:
        self.base = settings.footballdata_base_url.rstrip("/")
        self.key = settings.footballdata_api_key
        self.competition = settings.footballdata_competition
        self.season = settings.footballdata_season
        self.limiter = _RateLimiter(settings.footballdata_rate_limit_per_min)
        self._cache: dict[str, tuple[float, Any]] = {}
        self.last_error: str | None = None

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        if not self.key:
            raise FootballDataError("Falta FOOTBALLDATA_API_KEY en el entorno.")
        self.limiter.acquire()
        url = f"{self.base}/{path.lstrip('/')}"
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.get(
                    url, params=params or {}, headers={"X-Auth-Token": self.key}
                )
        except httpx.HTTPError as exc:
            raise FootballDataError(f"Error de red football-data: {exc}") from exc
        if resp.status_code == 429:
            raise FootballDataError("football-data 429 (rate limit).")
        if resp.status_code == 403:
            raise FootballDataError("Sin acceso (plan/token). Revisá tu suscripción.")
        if resp.status_code >= 400:
            raise FootballDataError(f"football-data {resp.status_code}: {resp.text[:160]}")
        return resp.json() or {}

    def _cached(self, key: str, ttl: float, fn):
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._cache[key] = (time.monotonic(), val)
        return val

    # ── Normalización ────────────────────────────────────────────────
    def _map_match(self, m: dict) -> dict:
        utc = m.get("utcDate") or ""
        try:
            ar = datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(AR_TZ)
        except ValueError:
            ar = None
        date = ar.date().isoformat() if ar else ""
        kickoff = ar.strftime("%H:%M") if ar else ""

        score = m.get("score") or {}
        duration = score.get("duration")
        status = _STATUS_MAP.get(m.get("status", "SCHEDULED"), "NS")
        if status == "FT":
            if duration == "PENALTY_SHOOTOUT":
                status = "PEN"
            elif duration == "EXTRA_TIME":
                status = "AET"

        ft = score.get("fullTime") or {}
        hs, as_ = _to_int(ft.get("home")), _to_int(ft.get("away"))
        if status in ("LIVE", "HT") and hs is None and as_ is None:
            hs, as_ = 0, 0
        pens = score.get("penalties") or {}

        stage = _STAGE_ES.get(m.get("stage") or "", m.get("stage") or "Mundial")
        group_raw = m.get("group") or ""
        group = group_raw.replace("GROUP_", "").strip() or None

        def team(t: dict | None) -> dict:
            t = t or {}
            return {
                "id": t.get("id"),
                "name": es_name(t.get("name") or t.get("shortName")),
                "code": None,
                "flag_url": flag_for(t.get("name"), t.get("crest")),
                "logo_url": t.get("crest"),
            }

        return {
            "id": m.get("id"),
            "date": date,
            "kickoff": kickoff,
            "status": status,
            "minute": _to_int(m.get("minute")),
            "stage": stage,
            "group": group,
            "venue": (m.get("venue") if isinstance(m.get("venue"), str) else None),
            "home": team(m.get("homeTeam")),
            "away": team(m.get("awayTeam")),
            "home_score": hs,
            "away_score": as_,
            "home_pens": _to_int(pens.get("home")),
            "away_pens": _to_int(pens.get("away")),
            "scorers": [],
            "red_cards": [],
        }

    # ── Fixture completo del Mundial (cache 30s) ─────────────────────
    def _all_matches(self) -> list[dict]:
        def fetch() -> list[dict]:
            data = self._get(
                f"competitions/{self.competition}/matches",
                {"season": self.season},
            )
            self.last_error = None
            return [self._map_match(x) for x in (data.get("matches") or [])]

        try:
            return self._cached("all", 30, fetch)
        except FootballDataError as exc:
            logger.warning("football-data no disponible: %s", exc)
            msg = str(exc).lower()
            self.last_error = (
                "Sin acceso a la API (revisá el token/plan)" if "acceso" in msg
                or "403" in msg else "Sin conexión con la API de datos"
            )
            return []

    def matches_on(self, day: str) -> list[dict]:
        return [m for m in self._all_matches() if m["date"] == day]

    def group_tables(self) -> list[dict]:
        return []  # tablas de posiciones desactivadas

    # ── Detalle del partido: goleadores, tarjetas, alineaciones ──────
    def _match_detail(self, match_id, finished: bool) -> dict:
        ttl = 600 if finished else 30
        return self._cached(
            f"match-{match_id}", ttl,
            lambda: self._get(f"matches/{match_id}"),
        )

    def enrich_with_events(self, matches: list[dict]) -> None:
        for m in matches:
            if m["status"] not in ("LIVE", "HT", "FT", "AET", "PEN"):
                continue
            try:
                d = self._match_detail(m["id"], m["status"] in _FINISHED)
            except FootballDataError as exc:
                logger.warning("detalle %s falló: %s", m["id"], exc)
                continue
            match = d.get("match") or d  # el endpoint devuelve {"match": {...}}
            home_id = (m["home"] or {}).get("id")
            scorers, reds = [], []
            for g in match.get("goals") or []:
                team_id = (g.get("team") or {}).get("id")
                side = "home" if team_id == home_id else "away"
                player = (g.get("scorer") or {}).get("name") or ""
                minute = g.get("minute")
                gtype = (g.get("type") or "").upper()
                if not player:
                    continue
                label = player
                if gtype == "OWN":
                    side = "away" if side == "home" else "home"
                    label = f"{player} (ec)"
                elif gtype == "PENALTY":
                    label = f"{player} (p)"
                scorers.append({"minute": minute, "player": label, "team_side": side})
            for b in match.get("bookings") or []:
                if (b.get("card") or "").upper().startswith("RED") or \
                        "RED" in (b.get("card") or "").upper():
                    team_id = (b.get("team") or {}).get("id")
                    side = "home" if team_id == home_id else "away"
                    player = (b.get("player") or {}).get("name") or ""
                    if player:
                        reds.append({"minute": b.get("minute"), "player": player,
                                     "team_side": side})
            scorers.sort(key=lambda e: e["minute"] or 0)
            reds.sort(key=lambda e: e["minute"] or 0)
            if scorers:
                m["scorers"] = scorers
            if reds:
                m["red_cards"] = reds

    def lineups(self, fixture_id) -> dict:
        _POS = {"Goalkeeper": "ARQ", "Defence": "DEF", "Midfield": "MED",
                "Offence": "DEL", "Attacker": "DEL"}

        def player(p: dict) -> dict:
            return {
                "name": p.get("name"),
                "number": _to_int(p.get("shirtNumber")),
                "pos": _POS.get(p.get("position"), p.get("position")),
            }

        try:
            d = self._match_detail(fixture_id, True)
        except FootballDataError as exc:
            logger.warning("lineup %s falló: %s", fixture_id, exc)
            return {"home": None, "away": None}
        match = d.get("match") or d

        def block(side: str) -> dict | None:
            t = match.get(side) or {}
            lineup = t.get("lineup") or []
            bench = t.get("bench") or []
            if not lineup and not bench:
                return None
            return {
                "team": {
                    "id": t.get("id"),
                    "name": es_name(t.get("name")),
                    "flag_url": flag_for(t.get("name"), t.get("crest")),
                    "logo_url": t.get("crest"),
                },
                "coach": (t.get("coach") or {}).get("name"),
                "formation": t.get("formation"),
                "startXI": [player(p) for p in lineup],
                "substitutes": [player(p) for p in bench],
            }

        return {"home": block("homeTeam"), "away": block("awayTeam")}


footballdata = FootballDataClient()
