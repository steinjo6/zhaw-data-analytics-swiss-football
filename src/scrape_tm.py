import argparse
from datetime import datetime
import hashlib
import random
import re
import time
from pathlib import Path

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from sqlalchemy import text
from sqlalchemy.engine import Engine
from urllib3.util.retry import Retry

from src.db import BASE_DIR, get_engine

TARGET_SEASON_ID = "2025"
SEASON_LABEL = "2025/26"
CACHE_DIR = BASE_DIR / "data" / "raw" / "tm_cache"
DEFAULT_TIMEOUT = 20
SLEEP_RANGE = (2.5, 4.5)

LEAGUE_URLS: dict[str, dict[str, str]] = {
    "Super League": {
        "startseite": (
            "https://www.transfermarkt.ch/super-league/startseite/wettbewerb/C1/plus/"
            f"?saison_id={TARGET_SEASON_ID}"
        ),
        "tabelle": (
            "https://www.transfermarkt.ch/super-league/tabelle/wettbewerb/C1/"
            f"saison_id/{TARGET_SEASON_ID}"
        ),
    },
    "Challenge League": {
        "startseite": (
            "https://www.transfermarkt.ch/challenge-league/startseite/wettbewerb/C2/plus/"
            f"?saison_id={TARGET_SEASON_ID}"
        ),
        "tabelle": (
            "https://www.transfermarkt.ch/challenge-league/tabelle/wettbewerb/C2/"
            f"saison_id/{TARGET_SEASON_ID}"
        ),
    },
}

VEREIN_HREF_RE = re.compile(r"/([^/]+)/[^/]+/verein/(\d+)")
PLAYER_ID_RE = re.compile(r"/spieler/(\d+)")
AGE_IN_PARENS_RE = re.compile(r"\((\d+)\)")
YOUTH_SUFFIX_RE = re.compile(
    r"\b(U1[5-9]|U2[0-3]|II|Jugend|Youth|Nachwuchs|Acad[eé]mie)\b",
    re.IGNORECASE,
)

COMPETITION_CODES: dict[str, str] = {
    "Super League": "C1",
    "Challenge League": "C2",
}

CLUB_YOUTH_ALIASES: dict[str, tuple[str, ...]] = {
    "FC Aarau": ("team aargau",),
    "Neuchâtel Xamax FCS": ("team bejune",),
    "FC Lausanne-Sport": ("team vaud",),
    "FC St. Gallen 1879": ("fco st. gallen",),
}

CLUB_BFS_OVERRIDES: dict[str, dict[str, str | int | None]] = {
    "FC Vaduz": {"stadium_city": "Vaduz", "postal_code": "9490", "bfs_id": None},
    "Servette FC": {"stadium_city": "Lancy", "postal_code": "1212", "bfs_id": 6628},
    "Étoile Carouge FC": {"stadium_city": "Carouge", "postal_code": "1227", "bfs_id": 6608},
    "Etoile Carouge FC": {"stadium_city": "Carouge", "postal_code": "1227", "bfs_id": 6608},
    "BSC Young Boys": {"stadium_city": "Bern", "postal_code": "3014", "bfs_id": 351},
    "Grasshopper Club Zürich": {"stadium_city": "Zürich", "postal_code": "8048", "bfs_id": 261},
    "FC Zürich": {"stadium_city": "Zürich", "postal_code": "8048", "bfs_id": 261},
    "FC Lausanne-Sport": {"stadium_city": "Lausanne", "postal_code": "1018", "bfs_id": 5586},
    "FC Stade-Lausanne-Ouchy": {"stadium_city": "Lausanne", "postal_code": "1018", "bfs_id": 5586},
    "Yverdon Sport FC": {
        "stadium_city": "Yverdon-les-Bains",
        "postal_code": "1400",
        "bfs_id": 5938,
    },
    "Neuchâtel Xamax FCS": {"stadium_city": "Neuchâtel", "postal_code": "2000", "bfs_id": 6458},
    "FC Stade Nyonnais": {"stadium_city": "Nyon", "postal_code": "1260", "bfs_id": 5724},
    "FC Rapperswil-Jona": {
        "stadium_city": "Rapperswil-Jona",
        "postal_code": "8640",
        "bfs_id": 3340,
    },
}

POSTAL_CITY_RE = re.compile(r"^(\d{4})\s+(.+)$")


def create_tm_session() -> requests.Session:
    """Erstellt eine HTTP-Session mit Retry-Logik und realistischen Desktop-Headern."""
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "de-CH,de;q=0.9,en;q=0.8",
            "Connection": "keep-alive",
        }
    )
    return session


def cache_path_for_url(url: str, cache_dir: Path = CACHE_DIR) -> Path:
    """Erzeugt einen eindeutigen, dateisystemtauglichen Cache-Pfad für eine URL."""
    stripped = re.sub(r"^https?://", "", url)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", stripped)[:80].strip("_")
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
    return cache_dir / f"{slug}_{digest}.html"


def fetch_html(
    url: str,
    session: requests.Session | None = None,
    refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
    timeout: int = DEFAULT_TIMEOUT,
    sleep_range: tuple[float, float] = SLEEP_RANGE,
) -> str:
    """Lädt HTML aus `data/raw/tm_cache/` oder mit höflicher Wartezeit via HTTP."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_path_for_url(url, cache_dir=cache_dir)

    if not refresh and cache_file.exists() and cache_file.stat().st_size > 0:
        return cache_file.read_text(encoding="utf-8")

    active_session = session or create_tm_session()
    time.sleep(random.uniform(*sleep_range))
    resp = active_session.get(url, timeout=timeout)
    resp.raise_for_status()
    if not resp.encoding:
        resp.encoding = "utf-8"

    html = resp.text.replace("\r\n", "\n")
    cache_file.write_text(html, encoding="utf-8")
    return html


def parse_league_startseite(
    html: str, league: str, season: str = SEASON_LABEL
) -> list[dict]:
    """Extrahiert `club_name`, `verein_id` und `slug` aus der Liga-Startseite."""
    soup = BeautifulSoup(html, "lxml")
    overview_table = soup.select_one("div#yw1 table.items") or soup.select_one("table.items")
    if overview_table is None:
        raise ValueError(f"Keine Vereinstabelle auf Startseite für {league} gefunden.")

    clubs: list[dict] = []
    seen_ids: set[int] = set()

    for row in overview_table.select("tbody > tr"):
        club_link = None
        for link in row.select('a[href*="/startseite/verein/"]'):
            if link.get_text(strip=True):
                club_link = link
                break
        if club_link is None:
            continue

        match = VEREIN_HREF_RE.search(club_link.get("href", ""))
        if not match:
            continue
        slug, verein_id_str = match.groups()
        verein_id = int(verein_id_str)
        if verein_id in seen_ids:
            continue
        seen_ids.add(verein_id)

        # Falls der Kader-Link einen präziseren Slug trägt (z. B. neuchatel-xamax-fcs), bevorzugen
        kader_link = row.select_one(f'a[href*="/kader/verein/{verein_id}"]')
        if kader_link:
            kader_match = VEREIN_HREF_RE.search(kader_link.get("href", ""))
            if kader_match:
                slug = kader_match.group(1)

        clubs.append(
            {
                "verein_id": verein_id,
                "slug": slug,
                "club_name": club_link.get_text(" ", strip=True),
                "league": league,
                "season": season,
            }
        )

    if not clubs:
        raise ValueError(f"Keine Klubs aus Startseite für {league} extrahiert.")
    return clubs


def parse_league_table(html: str) -> dict[int, dict[str, int]]:
    """Extrahiert `league_rank` und `points` pro `verein_id` aus einer Liga-Tabelle.

    Unterstützt sowohl einteilige Tabellen (Challenge League) als auch zweigeteilte
    Tabellen mit Meister- und Abstiegsrunde (Super League), indem der Rang-Offset
    aufeinanderfolgender Tabellen addiert wird.
    """
    soup = BeautifulSoup(html, "lxml")
    standings: dict[int, dict[str, int]] = {}
    rank_offset = 0

    for table in soup.select("table.items"):
        table_entries: list[tuple[int, int, int]] = []
        for row in table.select("tbody > tr"):
            cells = row.select("td")
            if len(cells) < 3:
                continue

            rank_text = cells[0].get_text(strip=True)
            points_text = cells[-1].get_text(strip=True)
            if not rank_text.isdigit() or not points_text.lstrip("-").isdigit():
                continue

            verein_id = None
            for link in row.select('a[href*="/verein/"]'):
                match = VEREIN_HREF_RE.search(link.get("href", ""))
                if match:
                    verein_id = int(match.group(2))
                    break
            if verein_id is None:
                continue

            local_rank = int(rank_text)
            points = int(points_text)
            table_entries.append((verein_id, local_rank, points))

        if not table_entries:
            continue

        for verein_id, local_rank, points in table_entries:
            standings[verein_id] = {
                "league_rank": rank_offset + local_rank,
                "points": points,
            }
        rank_offset += len(table_entries)

    if not standings:
        raise ValueError("Keine Tabellenzeilen aus der Liga-Tabelle extrahiert.")
    return standings


def fetch_league_clubs(
    league: str,
    session: requests.Session | None = None,
    refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> list[dict]:
    """Lädt und kombiniert Startseite sowie Tabelle einer Liga."""
    if league not in LEAGUE_URLS:
        raise ValueError(f"Unbekannte Liga: {league}")

    active_session = session or create_tm_session()
    start_html = fetch_html(
        LEAGUE_URLS[league]["startseite"],
        session=active_session,
        refresh=refresh,
        cache_dir=cache_dir,
    )
    table_html = fetch_html(
        LEAGUE_URLS[league]["tabelle"],
        session=active_session,
        refresh=refresh,
        cache_dir=cache_dir,
    )

    clubs = parse_league_startseite(start_html, league=league)
    standings = parse_league_table(table_html)

    missing = [c["club_name"] for c in clubs if c["verein_id"] not in standings]
    if missing:
        raise ValueError(f"Tabellenplatzierung fehlt für {league}: {missing}")

    for club in clubs:
        stats = standings[club["verein_id"]]
        club["league_rank"] = stats["league_rank"]
        club["points"] = stats["points"]

    clubs.sort(key=lambda c: c["league_rank"])
    return clubs


def fetch_all_clubs(
    session: requests.Session | None = None,
    refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> list[dict]:
    """Lädt alle Klubs der Super League und Challenge League."""
    active_session = session or create_tm_session()
    all_clubs: list[dict] = []
    for league in LEAGUE_URLS:
        all_clubs.extend(
            fetch_league_clubs(
                league,
                session=active_session,
                refresh=refresh,
                cache_dir=cache_dir,
            )
        )
    return all_clubs


def parse_market_value_eur(raw: str | None) -> float | None:
    """Parst Transfermarkt-Marktwerte wie `'1,50 Mio. €'` oder `'450 Tsd. €'` in EUR."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned in {"", "-", "–", "?"}:
        return None

    match = re.search(r"([\d.,']+)\s*(Mio\.|Tsd\.|Mrd\.)?", cleaned, re.IGNORECASE)
    if not match:
        return None

    num_str, unit = match.groups()
    num_str = num_str.replace("'", "").replace("\u2019", "")
    if unit:
        num_str = num_str.replace(",", ".")
    else:
        if "," in num_str and "." not in num_str:
            num_str = num_str.replace(",", ".")
        elif num_str.count(".") == 1 and len(num_str.split(".")[1]) == 3:
            num_str = num_str.replace(".", "")
        else:
            num_str = num_str.replace(",", ".")

    try:
        value = float(num_str)
    except ValueError:
        return None

    unit_lower = (unit or "").lower()
    if unit_lower == "mrd.":
        value *= 1_000_000_000.0
    elif unit_lower == "mio.":
        value *= 1_000_000.0
    elif unit_lower == "tsd.":
        value *= 1_000.0

    return round(value, 2)


def parse_contract_date(raw: str | None) -> str | None:
    """Konvertiert `'DD.MM.YYYY'` in ISO-Format `'YYYY-MM-DD'` oder `None`."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned in {"", "-", "–", "?"}:
        return None
    try:
        return datetime.strptime(cleaned, "%d.%m.%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_position(raw: str | None) -> str:
    """Bereinigt Positionsangaben konsistent (Detailposition beibehalten)."""
    if raw is None:
        return "Unbekannt"
    cleaned = re.sub(r"\s+", " ", raw).strip()
    return cleaned if cleaned and cleaned not in {"-", "–", "?"} else "Unbekannt"


def parse_age(raw: str | None) -> int | None:
    """Extrahiert das Alter aus `'13.04.2004 (22)'` oder `'22'`."""
    if raw is None:
        return None
    cleaned = raw.strip()
    match = AGE_IN_PARENS_RE.search(cleaned)
    if match:
        return int(match.group(1))
    if cleaned.isdigit():
        return int(cleaned)
    return None


def _club_core_tokens(club_name: str) -> list[str]:
    stop_tokens = {"fc", "bsc", "ac", "sc", "fcs", "gc", "sv", "1879", "1893", "1900"}
    tokens = [
        t for t in re.split(r"[\s\-/]+", club_name.lower()) if t and t not in stop_tokens
    ]
    return tokens


def is_own_youth_club(prev_club: str | None, club_name: str) -> bool:
    """Prüft, ob der Vorverein in `Zuvor` eine eigene Jugend-/Nachwuchsmannschaft ist."""
    if not prev_club:
        return False
    prev_clean = prev_club.strip()
    if not YOUTH_SUFFIX_RE.search(prev_clean):
        return False

    prev_lower = prev_clean.lower()
    if club_name.lower() in prev_lower:
        return True

    for alias in CLUB_YOUTH_ALIASES.get(club_name, ()):
        if alias in prev_lower:
            return True

    tokens = _club_core_tokens(club_name)
    return bool(tokens) and all(tok in prev_lower for tok in tokens)


def parse_jugendarbeit_player_ids(html: str) -> set[int]:
    """Extrahiert alle Transfermarkt-Spieler-IDs aus der Eigengewächse-/Jugendarbeit-Tabelle."""
    soup = BeautifulSoup(html, "lxml")
    player_ids: set[int] = set()
    table = soup.select_one("table.items")
    if table is None:
        return player_ids

    for row in table.select("tbody > tr"):
        link = row.select_one('a[href*="/profil/spieler/"]')
        if link is None:
            continue
        match = PLAYER_ID_RE.search(link.get("href", ""))
        if match:
            player_ids.add(int(match.group(1)))
    return player_ids


def parse_kader_players(
    html: str,
    club_name: str,
    academy_player_ids: set[int] | None = None,
) -> list[dict]:
    """Parst alle Kaderspieler aus `/kader/verein/<id>/saison_id/2025/plus/1`.

    Definition `is_academy_product`:
      1. Primärquelle: Spieler ist auf der Transfermarkt-Eigengewächse-Ansicht des Klubs
         (`/jumplist/jugendarbeit/verein/<id>/wettbewerb_id/<comp>/option/4/art/0`) gelistet
         (erfasst auch Rückkehrer aus dem eigenen Nachwuchs).
      2. Fallback/Ergänzung für bereits gewechselte 2025/26-Kaderspieler: Vorverein (`Zuvor`)
         stammt nachweislich aus einer eigenen Nachwuchs-/Reserve-Mannschaft (`U15`–`U23`, `II`,
         `Jugend`) desselben Klubs.

    Hinweis: Bei historischen Saisonseiten (`saison_id/2025`) blendet Transfermarkt die Spalte
    `Vertrag` zugunsten von `Aktueller Verein` aus; `contract_until` ist dann `None`.
    """
    soup = BeautifulSoup(html, "lxml")
    table = soup.select_one("div#yw1 table.items") or soup.select_one("table.items")
    if table is None:
        raise ValueError(f"Keine Kadertabelle für {club_name} gefunden.")

    headers = [th.get_text(" ", strip=True) for th in table.select("thead th")]
    header_idx = {h: idx for idx, h in enumerate(headers)}

    idx_player = header_idx.get("Spieler", 1)
    idx_age = header_idx.get("Geb./Alter", 2)
    idx_nat = header_idx.get("Nat.", 3)
    idx_prev = header_idx.get("Zuvor")
    idx_contract = header_idx.get("Vertrag")
    idx_mv = header_idx.get("Marktwert", len(headers) - 1 if headers else 9)

    academy_ids = academy_player_ids or set()
    players: list[dict] = []
    seen_player_ids: set[int] = set()

    for row in table.select("tbody > tr.odd, tbody > tr.even"):
        cells = row.find_all("td", recursive=False)
        if len(cells) <= max(idx_player, idx_age, idx_nat):
            continue

        player_cell = cells[idx_player]
        player_link = player_cell.select_one('a[href*="/profil/spieler/"]')
        if player_link is None:
            continue

        player_name = player_link.get_text(" ", strip=True)
        tm_match = PLAYER_ID_RE.search(player_link.get("href", ""))
        tm_player_id = int(tm_match.group(1)) if tm_match else None
        if tm_player_id is not None and tm_player_id in seen_player_ids:
            continue
        if tm_player_id is not None:
            seen_player_ids.add(tm_player_id)

        inline_rows = player_cell.select("table.inline-table tr")
        raw_pos = inline_rows[1].get_text(" ", strip=True) if len(inline_rows) >= 2 else ""
        position = normalize_position(raw_pos)

        age = parse_age(cells[idx_age].get_text(" ", strip=True))

        flag_img = cells[idx_nat].select_one("img.flaggenrahmen")
        nationality = None
        if flag_img is not None:
            nationality = (flag_img.get("title") or flag_img.get("alt") or "").strip() or None

        prev_club = None
        if idx_prev is not None and idx_prev < len(cells):
            prev_img = cells[idx_prev].select_one("img")
            if prev_img is not None:
                prev_club = (prev_img.get("title") or prev_img.get("alt") or "").strip() or None
            if not prev_club:
                prev_link = cells[idx_prev].select_one("a[title]")
                if prev_link is not None:
                    prev_club = prev_link.get("title", "").split(":")[0].strip() or None

        is_academy_product = (
            (tm_player_id is not None and tm_player_id in academy_ids)
            or is_own_youth_club(prev_club, club_name)
        )

        contract_until = None
        if idx_contract is not None and idx_contract < len(cells):
            contract_until = parse_contract_date(cells[idx_contract].get_text(" ", strip=True))

        market_value_eur = (
            parse_market_value_eur(cells[idx_mv].get_text(" ", strip=True))
            if idx_mv < len(cells)
            else None
        )

        players.append(
            {
                "tm_player_id": tm_player_id,
                "player_name": player_name,
                "age": age,
                "position": position,
                "nationality": nationality,
                "market_value_eur": market_value_eur,
                "is_academy_product": is_academy_product,
                "contract_until": contract_until,
            }
        )

    if not players:
        raise ValueError(f"Keine Spieler aus Kader für {club_name} extrahiert.")
    return players


def compute_club_aggregates(players: list[dict]) -> dict[str, float | None]:
    """Berechnet `total_market_value_eur`, `academy_share_pct` und `avg_age` aus Spielern."""
    if not players:
        return {
            "total_market_value_eur": 0.0,
            "academy_share_pct": 0.0,
            "avg_age": None,
        }

    market_values = [p["market_value_eur"] for p in players if p["market_value_eur"] is not None]
    ages = [p["age"] for p in players if p["age"] is not None]
    academy_count = sum(1 for p in players if p["is_academy_product"])

    return {
        "total_market_value_eur": round(sum(market_values), 2),
        "academy_share_pct": round(100.0 * academy_count / len(players), 2),
        "avg_age": round(sum(ages) / len(ages), 2) if ages else None,
    }


def fetch_club_squad(
    club: dict,
    session: requests.Session | None = None,
    refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> list[dict]:
    """Lädt Kader-Detailseite und Eigengewächse für einen Klub und berechnet Aggregate."""
    active_session = session or create_tm_session()
    slug = club["slug"]
    verein_id = club["verein_id"]
    comp_code = COMPETITION_CODES[club["league"]]

    eig_url = (
        f"https://www.transfermarkt.ch/jumplist/jugendarbeit/verein/{verein_id}/"
        f"wettbewerb_id/{comp_code}/option/4/art/0"
    )
    kader_url = (
        f"https://www.transfermarkt.ch/{slug}/kader/verein/{verein_id}/"
        f"saison_id/{TARGET_SEASON_ID}/plus/1"
    )

    academy_ids: set[int] = set()
    try:
        eig_html = fetch_html(
            eig_url, session=active_session, refresh=refresh, cache_dir=cache_dir
        )
        academy_ids = parse_jugendarbeit_player_ids(eig_html)
    except requests.HTTPError as exc:
        print(f"Hinweis: Eigengewächse-Seite nicht verfügbar für {club['club_name']} ({exc})")

    kader_html = fetch_html(
        kader_url, session=active_session, refresh=refresh, cache_dir=cache_dir
    )
    players = parse_kader_players(
        kader_html,
        club_name=club["club_name"],
        academy_player_ids=academy_ids,
    )
    club.update(compute_club_aggregates(players))
    return players


def parse_stadium_location(html: str) -> tuple[str | None, str | None]:
    """Extrahiert `(stadium_city, postal_code)` aus der `Anschrift:`-Sektion der Stadionseite."""
    soup = BeautifulSoup(html, "lxml")
    address_lines: list[str] = []
    in_address = False

    for tr in soup.select("table.profilheader tr"):
        th = tr.select_one("th")
        td = tr.select_one("td")
        if td is None:
            continue
        th_text = th.get_text(" ", strip=True) if th else ""
        td_text = re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip()

        if th_text.startswith("Anschrift"):
            in_address = True
            if td_text:
                address_lines.append(td_text)
            continue

        if in_address:
            if th_text:
                break
            if td_text:
                address_lines.append(td_text)

    for line in reversed(address_lines):
        match = POSTAL_CITY_RE.match(line)
        if match:
            postal_code, city = match.groups()
            return city.strip(), postal_code.strip()

    return None, None


def load_municipality_lookup(engine: Engine) -> dict:
    """Lädt alle Gemeinden aus PostgreSQL für schnelles, validiertes BFS-Matching."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT bfs_id, municipality_name, postal_code "
                "FROM public.municipalities;"
            )
        ).mappings().all()

    valid_bfs_ids: set[int] = set()
    by_exact_name: dict[str, list[dict]] = {}
    by_base_name: dict[str, list[dict]] = {}
    by_postal_code: dict[str, list[dict]] = {}

    for row in rows:
        entry = {
            "bfs_id": int(row["bfs_id"]),
            "municipality_name": str(row["municipality_name"]),
            "postal_code": str(row["postal_code"]) if row["postal_code"] else None,
        }
        valid_bfs_ids.add(entry["bfs_id"])

        exact_key = entry["municipality_name"].strip().lower()
        by_exact_name.setdefault(exact_key, []).append(entry)

        base_name = re.sub(r"\s*\([A-Z]{2}\)$", "", entry["municipality_name"]).strip().lower()
        by_base_name.setdefault(base_name, []).append(entry)

        if entry["postal_code"]:
            by_postal_code.setdefault(entry["postal_code"], []).append(entry)

    return {
        "valid_bfs_ids": valid_bfs_ids,
        "by_exact_name": by_exact_name,
        "by_base_name": by_base_name,
        "by_postal_code": by_postal_code,
    }


def match_municipality_bfs_id(
    stadium_city: str | None,
    postal_code: str | None,
    municipality_lookup: dict,
) -> int | None:
    """Löst `(stadium_city, postal_code)` deterministisch auf eine `bfs_id` auf."""
    def _pick_candidate(candidates: list[dict]) -> int | None:
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]["bfs_id"]
        if postal_code:
            for c in candidates:
                if c["postal_code"] == postal_code:
                    return c["bfs_id"]
            for c in candidates:
                if c["postal_code"] and c["postal_code"][:2] == postal_code[:2]:
                    return c["bfs_id"]
        return candidates[0]["bfs_id"]

    if stadium_city:
        exact_hit = _pick_candidate(
            municipality_lookup["by_exact_name"].get(stadium_city.strip().lower(), [])
        )
        if exact_hit is not None:
            return exact_hit

        base_hit = _pick_candidate(
            municipality_lookup["by_base_name"].get(stadium_city.strip().lower(), [])
        )
        if base_hit is not None:
            return base_hit

    if postal_code:
        plz_hit = _pick_candidate(municipality_lookup["by_postal_code"].get(postal_code.strip(), []))
        if plz_hit is not None:
            return plz_hit

    return None


def resolve_club_location(
    club: dict,
    municipality_lookup: dict,
    session: requests.Session | None = None,
    refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> dict[str, str | int | None]:
    """Ermittelt `stadium_city`, `postal_code` und validierte `bfs_id` für einen Klub."""
    club_name = club["club_name"]
    valid_ids: set[int] = municipality_lookup["valid_bfs_ids"]

    if club_name in CLUB_BFS_OVERRIDES:
        override = CLUB_BFS_OVERRIDES[club_name]
        bfs_id = override["bfs_id"]
        if bfs_id is not None and bfs_id not in valid_ids:
            raise ValueError(
                f"Override-bfs_id={bfs_id} für {club_name} existiert nicht in municipalities."
            )
        location = {
            "stadium_city": override["stadium_city"],
            "postal_code": override["postal_code"],
            "bfs_id": bfs_id,
        }
        club.update(location)
        return location

    active_session = session or create_tm_session()
    stadion_url = (
        f"https://www.transfermarkt.ch/{club['slug']}/stadion/verein/{club['verein_id']}"
    )
    stadion_html = fetch_html(
        stadion_url, session=active_session, refresh=refresh, cache_dir=cache_dir
    )
    stadium_city, postal_code = parse_stadium_location(stadion_html)
    bfs_id = match_municipality_bfs_id(stadium_city, postal_code, municipality_lookup)

    if not stadium_city or bfs_id is None or bfs_id not in valid_ids:
        raise ValueError(
            f"Konnte {club_name} (city={stadium_city!r}, plz={postal_code!r}) "
            f"nicht eindeutig einer Gemeinde in municipalities zuordnen."
        )

    location = {
        "stadium_city": stadium_city,
        "postal_code": postal_code,
        "bfs_id": bfs_id,
    }
    club.update(location)
    return location


def upsert_clubs_and_players(
    engine: Engine,
    club_squads: list[tuple[dict, list[dict]]],
) -> dict:
    """Schreibt Klubs und deren Spieler transaktional und idempotent nach PostgreSQL."""
    upsert_club_sql = text(
        """
        INSERT INTO public.clubs (
            club_name, league, season, stadium_city, postal_code, bfs_id,
            points, league_rank, total_market_value_eur, academy_share_pct, avg_age
        )
        VALUES (
            :club_name, :league, :season, :stadium_city, :postal_code, :bfs_id,
            :points, :league_rank, :total_market_value_eur, :academy_share_pct, :avg_age
        )
        ON CONFLICT (club_name) DO UPDATE SET
            league = EXCLUDED.league,
            season = EXCLUDED.season,
            stadium_city = EXCLUDED.stadium_city,
            postal_code = EXCLUDED.postal_code,
            bfs_id = EXCLUDED.bfs_id,
            points = EXCLUDED.points,
            league_rank = EXCLUDED.league_rank,
            total_market_value_eur = EXCLUDED.total_market_value_eur,
            academy_share_pct = EXCLUDED.academy_share_pct,
            avg_age = EXCLUDED.avg_age
        RETURNING club_id;
        """
    )
    delete_players_sql = text("DELETE FROM public.players WHERE club_id = :club_id;")
    insert_player_sql = text(
        """
        INSERT INTO public.players (
            club_id, player_name, age, position, nationality,
            market_value_eur, is_academy_product, contract_until
        )
        VALUES (
            :club_id, :player_name, :age, :position, :nationality,
            :market_value_eur, :is_academy_product, :contract_until
        );
        """
    )

    with engine.begin() as conn:
        for club, players in club_squads:
            club_id = conn.execute(
                upsert_club_sql,
                {
                    "club_name": club["club_name"],
                    "league": club["league"],
                    "season": club["season"],
                    "stadium_city": club["stadium_city"],
                    "postal_code": club["postal_code"],
                    "bfs_id": club["bfs_id"],
                    "points": club["points"],
                    "league_rank": club["league_rank"],
                    "total_market_value_eur": club["total_market_value_eur"],
                    "academy_share_pct": club["academy_share_pct"],
                    "avg_age": club["avg_age"],
                },
            ).scalar_one()

            conn.execute(delete_players_sql, {"club_id": club_id})
            if players:
                player_rows = [
                    {
                        "club_id": club_id,
                        "player_name": p["player_name"],
                        "age": p["age"],
                        "position": p["position"],
                        "nationality": p["nationality"],
                        "market_value_eur": p["market_value_eur"],
                        "is_academy_product": p["is_academy_product"],
                        "contract_until": p["contract_until"],
                    }
                    for p in players
                ]
                conn.execute(insert_player_sql, player_rows)

        league_counts = conn.execute(
            text(
                "SELECT league, COUNT(*) AS cnt "
                "FROM public.clubs GROUP BY league ORDER BY league;"
            )
        ).mappings().all()
        total_clubs = conn.execute(text("SELECT COUNT(*) FROM public.clubs;")).scalar_one()
        total_players = conn.execute(text("SELECT COUNT(*) FROM public.players;")).scalar_one()
        null_bfs_clubs = [
            row["club_name"]
            for row in conn.execute(
                text("SELECT club_name FROM public.clubs WHERE bfs_id IS NULL ORDER BY club_name;")
            ).mappings().all()
        ]

    return {
        "league_counts": {row["league"]: int(row["cnt"]) for row in league_counts},
        "total_clubs": int(total_clubs),
        "total_players": int(total_players),
        "null_bfs_clubs": null_bfs_clubs,
    }


def run_parser_self_tests() -> None:
    """Unit-Selbsttests für Marktwert-, Datums-, Positions-, Nachwuchs- und BFS-Parser."""
    assert parse_market_value_eur("1,50 Mio. €") == 1_500_000.0
    assert parse_market_value_eur("1.50 Mio. €") == 1_500_000.0
    assert parse_market_value_eur("450 Tsd. €") == 450_000.0
    assert parse_market_value_eur("75.000 €") == 75_000.0
    assert parse_market_value_eur("-") is None
    assert parse_market_value_eur("") is None
    assert parse_market_value_eur("?") is None

    assert parse_contract_date("30.06.2027") == "2027-06-30"
    assert parse_contract_date("-") is None
    assert parse_contract_date("") is None
    assert parse_contract_date("ungültig") is None

    assert normalize_position("  Innenverteidiger \n ") == "Innenverteidiger"
    assert normalize_position("-") == "Unbekannt"
    assert normalize_position(None) == "Unbekannt"

    assert parse_age("13.04.2004 (22)") == 22
    assert parse_age("-") is None

    assert is_own_youth_club("FC Basel 1893 U21", "FC Basel 1893") is True
    assert is_own_youth_club("FC Vaduz II", "FC Vaduz") is True
    assert is_own_youth_club("Team Aargau U21", "FC Aarau") is True
    assert is_own_youth_club("Team BEJUNE U19", "Neuchâtel Xamax FCS") is True
    assert is_own_youth_club("FC St. Gallen 1879 U21", "FC Vaduz") is False
    assert is_own_youth_club("Borussia Dortmund", "FC Basel 1893") is False

    sample_stadion_html = """
    <table class="profilheader">
      <tr><th>Anschrift:</th><td>Lidl Arena</td></tr>
      <tr><th></th><td>Feldstrasse 40</td></tr>
      <tr><th></th><td>9500&nbsp;Wil</td></tr>
      <tr><th></th><td>Schweiz</td></tr>
      <tr><th>Tel:</th><td>+41 71 787 19 00</td></tr>
    </table>
    """
    assert parse_stadium_location(sample_stadion_html) == ("Wil", "9500")

    mock_lookup = {
        "valid_bfs_ids": {3427, 3426, 71, 6628, 6608},
        "by_exact_name": {
            "wil (sg)": [{"bfs_id": 3427, "municipality_name": "Wil (SG)", "postal_code": "9500"}],
            "wil (zh)": [{"bfs_id": 71, "municipality_name": "Wil (ZH)", "postal_code": "8196"}],
            "zuzwil (sg)": [{"bfs_id": 3426, "municipality_name": "Zuzwil (SG)", "postal_code": "9500"}],
        },
        "by_base_name": {
            "wil": [
                {"bfs_id": 3427, "municipality_name": "Wil (SG)", "postal_code": "9500"},
                {"bfs_id": 71, "municipality_name": "Wil (ZH)", "postal_code": "8196"},
            ]
        },
        "by_postal_code": {
            "9500": [{"bfs_id": 3426, "municipality_name": "Zuzwil (SG)", "postal_code": "9500"}],
        },
    }
    assert match_municipality_bfs_id("Wil", "9500", mock_lookup) == 3427
    vaduz = {"club_name": "FC Vaduz", "slug": "fc-vaduz", "verein_id": 163}
    assert resolve_club_location(vaduz, mock_lookup)["bfs_id"] is None
    servette = {"club_name": "Servette FC", "slug": "servette-fc", "verein_id": 61}
    assert resolve_club_location(servette, mock_lookup)["bfs_id"] == 6628


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Transfermarkt-Scraper für Schweizer Profiklubs und Kader."
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Ignoriert den lokalen HTML-Cache und lädt Seiten neu von transfermarkt.ch.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Führt Unit-Selbsttests für die Parser-Hilfsfunktionen aus.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_parser_self_tests()
    if args.self_test:
        print("Parser-Selbsttests erfolgreich bestanden.")
        return

    engine = get_engine()
    municipality_lookup = load_municipality_lookup(engine)
    session = create_tm_session()
    clubs = fetch_all_clubs(session=session, refresh=args.refresh)
    club_squads: list[tuple[dict, list[dict]]] = []

    for club in clubs:
        resolve_club_location(
            club,
            municipality_lookup=municipality_lookup,
            session=session,
            refresh=args.refresh,
        )
        players = fetch_club_squad(club, session=session, refresh=args.refresh)
        club_squads.append((club, players))
        mv_mio = (club["total_market_value_eur"] or 0.0) / 1_000_000.0
        print(
            f"  - [{club['league']}] #{club['league_rank']:>2} "
            f"{club['club_name']:25s} | {club['stadium_city']:17s} "
            f"({club['postal_code']}, bfs_id={str(club['bfs_id']):>4}) | "
            f"Kader={len(players):2d} | MW={mv_mio:6.2f} Mio € | "
            f"Academy={club['academy_share_pct']:5.1f}%"
        )

    summary = upsert_clubs_and_players(engine, club_squads)
    league_summary = ", ".join(
        f"{league}: {cnt}" for league, cnt in summary["league_counts"].items()
    )
    print(
        f"DB-Upsert abgeschlossen: {summary['total_clubs']} Klubs ({league_summary}), "
        f"{summary['total_players']} Spieler | "
        f"bfs_id IS NULL: {len(summary['null_bfs_clubs'])} ({summary['null_bfs_clubs']})"
    )


if __name__ == "__main__":
    main()
