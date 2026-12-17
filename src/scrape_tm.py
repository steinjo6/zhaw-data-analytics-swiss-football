import argparse
import hashlib
import random
import re
import time
from pathlib import Path

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.db import BASE_DIR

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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Transfermarkt-Scraper für Schweizer Profiklubs und Kader."
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Ignoriert den lokalen HTML-Cache und lädt Seiten neu von transfermarkt.ch.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    session = create_tm_session()
    clubs = fetch_all_clubs(session=session, refresh=args.refresh)

    print(f"Geladene Klubs ({SEASON_LABEL}): {len(clubs)}")
    for club in clubs:
        print(
            f"  - [{club['league']}] #{club['league_rank']:>2} "
            f"{club['club_name']} (verein_id={club['verein_id']}, "
            f"points={club['points']}, slug={club['slug']})"
        )


if __name__ == "__main__":
    main()
