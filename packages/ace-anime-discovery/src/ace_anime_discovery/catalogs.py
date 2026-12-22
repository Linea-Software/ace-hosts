"""Extension catalog registry, adapters and search/directory lead definitions.

Catalogs provide declared site home URLs; adapters stay pure and testable.
Mirrored or community-maintained repos of the same ecosystem share one
`family` name so they never double-count as independent catalog votes.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from ace_anime_discovery.taxonomy import Evidence, normalize_hostname, normalize_languages

MAX_CANDIDATES = 50_000


@dataclass(frozen=True)
class Catalog:
    name: str
    url: str
    adapter: str
    family: str
    license: str


# A catalog mirrored or derived from another is NOT an independent vote.
# Community anime forks share the ecosystem family (e.g. "aniyomi",
# "mangayomi") so they supply fresh active anime domains without inflating
# independent family counts.
CATALOGS: tuple[Catalog, ...] = (
    Catalog("keiyoushi", "https://raw.githubusercontent.com/keiyoushi/extensions/repo/index.min.json",
            "tachiyomi", "mihon", "Apache-2.0"),
    Catalog("aniyomi", "https://raw.githubusercontent.com/aniyomiorg/aniyomi-extensions/repo/index.min.json",
            "tachiyomi", "aniyomi", "Apache-2.0; archived"),
    Catalog("yuzono-anime", "https://raw.githubusercontent.com/yuzono/anime-repo/repo/index.min.json",
            "tachiyomi", "aniyomi", "Apache-2.0"),
    Catalog("mangayomi", "https://raw.githubusercontent.com/kashrtx/yomi-extensions/main/index.json",
            "mangayomi", "mangayomi", "Apache-2.0"),
    Catalog("mangayomi-novel", "https://raw.githubusercontent.com/kashrtx/yomi-extensions/main/novel_index.json",
            "mangayomi", "mangayomi", "Apache-2.0"),
    Catalog("mangayomi-anime-kashrtx", "https://raw.githubusercontent.com/kashrtx/yomi-extensions/main/anime_index.json",
            "mangayomi", "mangayomi", "Apache-2.0"),
    Catalog("mangayomi-anime-mallyd11", "https://raw.githubusercontent.com/Mallyd11/mangayomi-anime-extensions/main/anime_index.json",
            "mangayomi", "mangayomi", "Apache-2.0"),
    Catalog("mangayomi-anime-swakshan", "https://raw.githubusercontent.com/Swakshan/mangayomi-swak-extensions/main/anime_index.json",
            "mangayomi", "mangayomi", "Apache-2.0"),
    Catalog("aidoku", "https://raw.githubusercontent.com/Aidoku-Community/sources/gh-pages/index.min.json",
            "aidoku", "aidoku", "MIT OR Apache-2.0"),
    Catalog("miru", "https://raw.githubusercontent.com/miru-project/repo/main/index.json",
            "miru", "miru", "MIT"),
    Catalog("lnreader", "https://raw.githubusercontent.com/LNReader/lnreader-plugins/plugins/v3.0.0/.dist/plugins.min.json",
            "lnreader", "lnreader", "see upstream MIT license"),
    Catalog("kuiti", "https://raw.githubusercontent.com/kuiti/manga-source-index/main/01-all-sources/00-deduplicated-master.json",
            "kuiti", "derived", "MIT compilation; inherited upstream terms"),
)

WEB_QUERIES: dict[str, str] = {
    "en": "watch anime online sub dub manga scanlation reader",
    "it": "guardare anime streaming sub ita leggere manga online",
    "ja": "アニメ 動画 視聴 漫画 オンライン 読む",
    "ko": "애니메이션 보기 웹툰 만화 보기",
    "zh": "动漫 在线 观看 漫画 阅读",
    "id": "nonton anime sub indo baca komik manga",
    "vi": "xem anime vietsub đọc truyện tranh manga",
    "th": "ดูอนิเมะ ซับไทย อ่านการ์ตูน มังงะ",
    "es": "ver anime online sub español leer manga webtoon",
    "pt": "assistir anime online legendado ler mangá webtoon",
    "fr": "regarder anime vostfr streaming lire manga webtoon",
    "de": "anime online schauen ger sub manga lesen",
    "ru": "смотреть аниме онлайн читать мангу ранобэ",
    "tr": "anime izle türkçe altyazılı manga oku",
    "ar": "مشاهدة انمي مترجم قراءة مانجا",
}


def _category(value: object, default: str) -> str:
    kind = str(value).lower().strip() if value is not None else default
    return {
        "0": "manga", "1": "anime", "2": "webnovel",
        "bangumi": "anime", "comic": "manga", "novel": "webnovel",
        "video": "anime", "anime": "anime", "manga": "manga",
        "webtoon": "webtoon", "manhua": "manhua", "manhwa": "manhwa",
        "light-novel": "light-novel", "webnovel": "webnovel",
    }.get(kind, default)


def _evidence(
    item: dict[str, object],
    catalog: Catalog,
    *,
    url_key: str,
    lang_key: str,
    id_key: str,
    category: str,
) -> Evidence | None:
    url = item.get(url_key)
    host = normalize_hostname(url)
    if host is None:
        return None
    name = item.get("name")
    identifier = item.get(id_key)
    return Evidence(
        hostname=host,
        name=name.strip() if isinstance(name, str) and name.strip() else None,
        category=category,
        languages=normalize_languages(item.get(lang_key)),
        repository=catalog.name,
        extension_id=str(identifier) if isinstance(identifier, (str, int)) else None,
        family=catalog.family,
        field=url_key,
        license=catalog.license,
    )


def _parse_tachiyomi(item: dict[str, object], catalog: Catalog) -> list[Evidence]:
    """Parse a Mihon/Aniyomi extension's declared source home URLs."""
    entries = item.get("sources")
    if not isinstance(entries, list):
        return []
    default_category = "anime" if catalog.family == "aniyomi" else "manga"
    results: list[Evidence] = []
    for raw_source in cast(list[object], entries[:1000]):
        if not isinstance(raw_source, dict):
            continue
        source = cast(dict[str, object], raw_source)
        evidence = _evidence(
            source, catalog, url_key="baseUrl", lang_key="lang",
            id_key="id", category=default_category,
        )
        if evidence is not None:
            results.append(evidence)
    return results


def _parse_mangayomi(item: dict[str, object], catalog: Catalog) -> list[Evidence]:
    default_category = "anime" if "anime" in catalog.name else "manga"
    evidence = _evidence(
        item, catalog, url_key="baseUrl", lang_key="lang",
        id_key="id", category=_category(item.get("itemType"), default_category),
    )
    return [evidence] if evidence is not None else []


def _parse_aidoku(item: dict[str, object], catalog: Catalog) -> list[Evidence]:
    evidence = _evidence(
        item, catalog, url_key="baseURL", lang_key="languages",
        id_key="id", category="manga",
    )
    return [evidence] if evidence is not None else []


def _parse_miru(item: dict[str, object], catalog: Catalog) -> list[Evidence]:
    evidence = _evidence(
        item, catalog, url_key="webSite", lang_key="lang",
        id_key="package", category=_category(item.get("type"), "anime"),
    )
    return [evidence] if evidence is not None else []


def _parse_lnreader(item: dict[str, object], catalog: Catalog) -> list[Evidence]:
    evidence = _evidence(
        item, catalog, url_key="site", lang_key="lang",
        id_key="id", category="webnovel",
    )
    return [evidence] if evidence is not None else []


def _parse_kuiti(item: dict[str, object], catalog: Catalog) -> list[Evidence]:
    """Derived dataset: useful leads, *not* a new independent family."""
    enriched: dict[str, object] = dict(item)
    if "name" not in enriched:
        names = enriched.get("names")
        if isinstance(names, str):
            enriched["name"] = names.split("|", 1)[0]
    for key in ("domain", "homeUrl", "url"):
        if key in enriched:
            evidence = _evidence(
                enriched, catalog, url_key=key, lang_key="langs",
                id_key="id", category="manga",
            )
            return [evidence] if evidence is not None else []
    return []


ADAPTERS: dict[str, Callable[[dict[str, object], Catalog], list[Evidence]]] = {
    "tachiyomi": _parse_tachiyomi,
    "mangayomi": _parse_mangayomi,
    "aidoku": _parse_aidoku,
    "miru": _parse_miru,
    "lnreader": _parse_lnreader,
    "kuiti": _parse_kuiti,
}


def parse_catalog(payload: object, catalog: Catalog) -> list[Evidence]:
    """Parse only declared site URLs; each adapter is independent and testable."""
    adapter = ADAPTERS.get(catalog.adapter)
    if adapter is None:
        raise ValueError(f"unknown adapter: {catalog.adapter}")
    if catalog.adapter == "aidoku":
        if not isinstance(payload, dict):
            raise ValueError("Aidoku catalog is not an object")
        records = cast(dict[str, object], payload).get("sources")
    elif catalog.adapter == "kuiti" and isinstance(payload, dict):
        item = cast(dict[str, object], payload)
        records = item.get("sources", item.get("sites"))
    else:
        records = payload
    if not isinstance(records, list):
        raise ValueError(f"{catalog.name}: invalid catalog structure")
    typed_records = cast(list[object], records)
    if len(typed_records) > MAX_CANDIDATES:
        raise ValueError(f"{catalog.name}: invalid catalog size")
    results: list[Evidence] = []
    for raw_item in typed_records:
        if isinstance(raw_item, dict):
            results.extend(adapter(cast(dict[str, object], raw_item), catalog))
    return results
