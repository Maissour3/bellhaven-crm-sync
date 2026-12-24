"""Scraper for Bellhaven Senior Living community locations."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from src.config import CRM_BASE_URL, MIN_EXPECTED_LOCATIONS


class ScrapeSanityError(RuntimeError):
    """Raised when scraped location count falls below the configured safety floor."""


@dataclass
class ScrapedLocation:
    slug: str
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str]
    administrator: str
    phone: str
    discovered_on: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_community_slugs(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    slugs: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        path = urlparse(href).path
        if re.match(r"^/communities/[a-z0-9-]+$", path, re.IGNORECASE):
            if path not in slugs:
                slugs.append(path)
    return slugs


def _parse_detail_page(slug: str, url: str, html: str, discovered_on: list[str]) -> ScrapedLocation:
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    name = h1.get_text(" ", strip=True) if h1 else slug

    street = city = state = zipcode = administrator = phone = ""
    care_offerings: list[str] = []

    dl = soup.find("dl", class_="detail") or soup.find("dl")
    if dl:
        dts = dl.find_all("dt")
        for dt in dts:
            dd = dt.find_next_sibling("dd")
            if not dd:
                continue
            label = dt.get_text(" ", strip=True).lower()
            if label == "address":
                lines = [ln.strip() for ln in dd.get_text("\n").splitlines() if ln.strip()]
                if lines:
                    street = lines[0]
                if len(lines) > 1:
                    m = re.match(r"^(.+?),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$", lines[1])
                    if m:
                        city, state, zipcode = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            elif label == "care offerings":
                badges = [b.get_text(" ", strip=True) for b in dd.find_all(class_="badge")]
                care_offerings = badges if badges else [dd.get_text(" ", strip=True)]
            elif label == "administrator":
                administrator = dd.get_text(" ", strip=True)
            elif label == "phone":
                phone = dd.get_text(" ", strip=True)

    return ScrapedLocation(
        slug=slug,
        url=url,
        name=name,
        street=street,
        city=city,
        state=state,
        zip=zipcode,
        care_offerings=care_offerings,
        administrator=administrator,
        phone=phone,
        discovered_on=discovered_on,
    )


def scrape_bellhaven(
    base_url: str = CRM_BASE_URL,
    min_expected: int = MIN_EXPECTED_LOCATIONS,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """
    Crawl Bellhaven Senior Living's homepage, about page, and all paginated /communities
    pages, then fetch every unique community detail page.

    Why we crawl `/` in addition to `/communities`: newly added communities (such as
    Bellhaven Meadows of Findlay) can be announced on the homepage before being indexed
    into the paginated directory.
    """
    base = base_url.rstrip("/")
    discovered: dict[str, list[str]] = {}
    claimed_count: int | None = None
    about_summary = ""
    pages_visited: list[str] = []

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        # 1. Crawl homepage and /about for announcement links + metadata
        for seed in ("/", "/about"):
            resp = client.get(urljoin(base + "/", seed.lstrip("/")))
            resp.raise_for_status()
            pages_visited.append(seed)
            text = resp.text
            if seed == "/":
                m = re.search(r"serve\s+(\d+)\s+communities", text, re.IGNORECASE)
                if m:
                    claimed_count = int(m.group(1))
            elif seed == "/about":
                soup = BeautifulSoup(text, "html.parser")
                wrap = soup.find(class_="wrap")
                if wrap:
                    about_summary = " ".join(p.get_text(" ", strip=True) for p in wrap.find_all("p"))

            for slug in _extract_community_slugs(text):
                discovered.setdefault(slug, []).append(seed)

        # 2. Follow paginated /communities directory dynamically
        next_path: str | None = "/communities"
        seen_dir_pages: set[str] = set()
        while next_path and next_path not in seen_dir_pages:
            seen_dir_pages.add(next_path)
            resp = client.get(urljoin(base + "/", next_path.lstrip("/")))
            resp.raise_for_status()
            pages_visited.append(next_path)
            html = resp.text

            for slug in _extract_community_slugs(html):
                discovered.setdefault(slug, []).append(next_path)

            soup = BeautifulSoup(html, "html.parser")
            pager = soup.find(class_="pager")
            next_link = None
            if pager:
                for a in pager.find_all("a", href=True):
                    if "next" in a.get_text(" ", strip=True).lower():
                        next_link = a["href"].strip()
                        break
            next_path = next_link

    # Circuit breaker: protect CRM from false orphan waves if site structure breaks
    if len(discovered) < min_expected:
        raise ScrapeSanityError(
            f"Scrape sanity check failed: found only {len(discovered)} locations "
            f"(minimum expected: {min_expected}). Aborting reconciliation to prevent false orphans."
        )

    # 3. Fetch all unique community detail pages politely in parallel
    def _fetch_one(item: tuple[str, list[str]]) -> ScrapedLocation:
        slug, sources = item
        url = f"{base}{slug}"
        with httpx.Client(timeout=timeout, follow_redirects=True) as c:
            r = c.get(url)
            r.raise_for_status()
            return _parse_detail_page(slug, url, r.text, sources)

    with ThreadPoolExecutor(max_workers=6) as pool:
        locations = list(pool.map(_fetch_one, sorted(discovered.items())))

    locations.sort(key=lambda loc: loc.name.lower())

    homepage_only = [
        loc.name
        for loc in locations
        if all(src == "/" for src in loc.discovered_on)
    ]

    return {
        "locations": [loc.to_dict() for loc in locations],
        "meta": {
            "total_scraped": len(locations),
            "claimed_count_on_homepage": claimed_count,
            "directory_pages_crawled": len(seen_dir_pages),
            "pages_visited": pages_visited,
            "homepage_only_discoveries": homepage_only,
            "about_context": about_summary,
        },
    }
