import argparse
import hashlib
import random
import re
import time
from pathlib import Path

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
            "https://www.transfermarkt.ch/challenge-league/startseite/wettbewerb/CH2/plus/"
            f"?saison_id={TARGET_SEASON_ID}"
        ),
        "tabelle": (
            "https://www.transfermarkt.ch/challenge-league/tabelle/wettbewerb/CH2/"
            f"saison_id/{TARGET_SEASON_ID}"
        ),
    },
}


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
    sample_url = LEAGUE_URLS["Super League"]["startseite"]
    cache_file = cache_path_for_url(sample_url)
    from_cache = not args.refresh and cache_file.exists() and cache_file.stat().st_size > 0

    html = fetch_html(sample_url, session=session, refresh=args.refresh)
    source = "Cache" if from_cache else "HTTP"
    print(
        f"[{source}] {len(html)} Zeichen geladen für {sample_url} "
        f"(Cache-Datei: {cache_file.relative_to(BASE_DIR)})"
    )


if __name__ == "__main__":
    main()
