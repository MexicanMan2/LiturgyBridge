"""
LiturgyBridge Scraper for orthodoxer-gottesdienst.de (?stil=neu).

Fetches and caches daily liturgical texts, readings, troparia, kontakia,
prokeimena, alleluia verses, theotokion/megalynarion, communion hymns (koinonika),
and day/saint titles directly from https://www.orthodoxer-gottesdienst.de/.
Also resolves German Epistle texts from bibleserver.com/ELB/ when linked.
"""

import html
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

import httpx

BASE_URL = "https://www.orthodoxer-gottesdienst.de"
CACHE_DIR = Path(__file__).resolve().parent.parent / "cache" / "orthodoxer_gottesdienst"

# In-memory caches to avoid repeated network/disk hits during polling
_INDEX_CACHE: Optional[Dict[str, str]] = None
_INDEX_CACHE_TS: Optional[datetime] = None
_DAY_CACHE: Dict[str, Dict[str, Any]] = {}


def _clean_html_text(fragment: str) -> str:
    """
    Converts an HTML fragment from orthodoxer-gottesdienst.de into clean plain text.
    Important: Strips tags WITHOUT inserting spaces (so <span class="ersterBuchstabe">B</span>uch -> Buch),
    preserves line breaks for <br> and block tags, and normalizes whitespace.
    """
    if not fragment:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    text = re.sub(r"</?(?:div|p|h[1-6]|li)[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ").replace("\r", "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned.strip()


def _extract_div_blocks(section_html: str, class_name: str) -> List[str]:
    """
    Extracts inner HTML of <div class="class_name"...>...</div> blocks,
    handling nested <div> tags properly.
    """
    results: List[str] = []
    pattern = re.compile(rf'<div\b[^>]*class="[^"]*\b{re.escape(class_name)}\b[^"]*"[^>]*>', re.IGNORECASE)
    pos = 0
    while True:
        m = pattern.search(section_html, pos)
        if not m:
            break
        start_inner = m.end()
        depth = 1
        scan = start_inner
        while depth > 0:
            next_open = section_html.find("<div", scan)
            next_close = section_html.find("</div>", scan)
            if next_close == -1:
                break
            if next_open != -1 and next_open < next_close:
                depth += 1
                scan = next_open + 4
            else:
                depth -= 1
                if depth == 0:
                    results.append(section_html[start_inner:next_close])
                    pos = next_close + 6
                    break
                scan = next_close + 6
        else:
            break
    return results


def fetch_index_titles(force_refresh: bool = False) -> Dict[str, str]:
    """
    Fetches the list of dates and their official German liturgical descriptions
    from https://www.orthodoxer-gottesdienst.de/?stil=neu.
    Returns a dict mapping 'YYYYMMDD' -> description string.
    """
    global _INDEX_CACHE, _INDEX_CACHE_TS
    now = datetime.now()
    if (
        not force_refresh
        and _INDEX_CACHE is not None
        and _INDEX_CACHE_TS is not None
        and (now - _INDEX_CACHE_TS) < timedelta(hours=6)
    ):
        return _INDEX_CACHE

    mapping: Dict[str, str] = {}
    try:
        resp = httpx.get(f"{BASE_URL}/?stil=neu", timeout=12.0, follow_redirects=True)
        if resp.status_code == 200:
            pattern = re.compile(
                r'href="https?://www\.orthodoxer-gottesdienst\.de/index\.php\?datum=(\d{8})&amp;stil=neu"'
                r'|href="https?://www\.orthodoxer-gottesdienst\.de/index\.php\?datum=(\d{8})&stil=neu"',
                re.IGNORECASE,
            )
            for m in re.finditer(
                r'<a\s+href="https?://www\.orthodoxer-gottesdienst\.de/index\.php\?datum=(\d{8})&(?:amp;)?stil=neu"[^>]*>(.*?)</a>',
                resp.text,
                re.IGNORECASE | re.DOTALL,
            ):
                datum = m.group(1)
                raw_label = _clean_html_text(m.group(2))
                raw_label = re.sub(r"\s+", " ", raw_label).strip()
                if datum and raw_label and datum not in mapping:
                    mapping[datum] = raw_label
            if mapping:
                _INDEX_CACHE = mapping
                _INDEX_CACHE_TS = now
    except Exception as e:
        print(f"[orthodoxer-gottesdienst] Index fetch warning: {e}")

    return _INDEX_CACHE or mapping


def _parse_bibleserver_verse_numbers(ref: str) -> List[int]:
    """
    Parses verse numbers from a German reference like 'Hebr 11,9-10.17-23.32-40'
    or 'Gal 3,8-12' -> [9, 10, 17, ..., 23, 32, ..., 40].
    """
    if "," not in ref:
        return []
    verse_part = ref.split(",", 1)[1]
    # Remove any trailing chapter changes for simplicity, take first chapter's verses
    verses: List[int] = []
    for chunk in re.split(r"[.;]", verse_part):
        chunk = chunk.strip()
        if not chunk:
            continue
        m_range = re.match(r"^(\d+)\s*[-–]\s*(\d+)$", chunk)
        if m_range:
            start_v = int(m_range.group(1))
            end_v = int(m_range.group(2))
            if start_v <= end_v and (end_v - start_v) < 100:
                verses.extend(range(start_v, end_v + 1))
        else:
            m_single = re.match(r"^(\d+)$", chunk)
            if m_single:
                verses.append(int(m_single.group(1)))
    return verses


def fetch_epistle_from_bibleserver(bibleserver_url: str, ref_label: str) -> Optional[str]:
    """
    Fetches the German Elberfelder text for a bibleserver.com/ELB/... link
    and extracts the exact verses specified in ref_label.
    """
    try:
        safe_url = bibleserver_url.replace(" ", "%20")
        resp = httpx.get(safe_url, timeout=12.0, follow_redirects=True)
        if resp.status_code != 200:
            return None

        target_verses = set(_parse_bibleserver_verse_numbers(ref_label))
        html_text = resp.text

        # Each verse on bibleserver is inside <span ... class="verse ... vXXCCCZZZ ...">...<span class="verse-content--hover"><!--[-->TEXT<!--]--></span>
        verse_blocks = re.findall(
            r'class="verse\b[^"]*\bv\d{5}(\d{3})\b[^"]*"[^>]*>.*?<span class="verse-content--hover">(.*?)</span>',
            html_text,
            re.DOTALL,
        )
        extracted: List[str] = []
        for v_num_str, v_html in verse_blocks:
            v_num = int(v_num_str)
            if not target_verses or v_num in target_verses:
                v_clean = _clean_html_text(v_html)
                v_clean = re.sub(r"\s+", " ", v_clean).strip()
                if v_clean:
                    extracted.append(f"[{v_num}] {v_clean}")

        if extracted:
            return f"Epistellesung: {ref_label}\n" + " ".join(extracted)
    except Exception as e:
        print(f"[bibleserver] Fetch warning for {bibleserver_url}: {e}")
    return None


def _strip_date_prefix(raw_title: str) -> str:
    """
    Removes 'Sonntag, 20. Dezember 2026. ' from the index link label.
    """
    return re.sub(
        r"^(?:Montag|Dienstag|Mittwoch|Donnerstag|Freitag|Samstag|Sonntag),\s*\d{1,2}\.\s*[A-Za-zäöüÄÖÜ]+\s*\d{4}\.\s*",
        "",
        raw_title,
    ).strip()


def fetch_liturgy_for_date(target_date: date, force_refresh: bool = False) -> Optional[Dict[str, Any]]:
    """
    Fetches and parses all liturgical variable texts for `target_date` from:
      https://www.orthodoxer-gottesdienst.de/index.php?datum=YYYYMMDD&stil=neu

    Uses in-memory and disk JSON caching so polling is instantaneous.
    """
    datum = target_date.strftime("%Y%m%d")

    if not force_refresh and datum in _DAY_CACHE:
        return _DAY_CACHE[datum]

    cache_file = CACHE_DIR / f"{datum}_neu.json"
    if not force_refresh and cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached = json.load(f)
            # Only trust cache if it has at least troparia or gospel
            if cached and (cached.get("gospel_text") or cached.get("tonal_troparion")):
                _DAY_CACHE[datum] = cached
                return cached
        except Exception:
            pass

    url = f"{BASE_URL}/index.php?datum={datum}&stil=neu"
    try:
        resp = httpx.get(url, timeout=15.0, follow_redirects=True)
        if resp.status_code != 200 or 'id="id_liturgie_"' not in resp.text:
            return None
        full_html = resp.text
    except Exception as e:
        print(f"[orthodoxer-gottesdienst] Error fetching {url}: {e}")
        return None

    # Isolate Liturgy section (#id_liturgie_ up to #id_9Stunde_ or EOF)
    lit_start = full_html.find('id="id_liturgie_"')
    lit_end = full_html.find('id="id_9Stunde_"', lit_start)
    lit_html = full_html[lit_start:lit_end] if lit_end != -1 else full_html[lit_start:]

    # 1. Index day title & saints
    index_titles = fetch_index_titles(force_refresh=False)
    raw_day_title = index_titles.get(datum, "")
    clean_day_desc = _strip_date_prefix(raw_day_title) if raw_day_title else ""

    # Split clean_day_desc into german_day_name + saints_of_day without breaking on abbreviations (Hll., hl., IV., etc.)
    german_day_name = ""
    saints_of_day = ""
    if clean_day_desc:
        saints_of_day = clean_day_desc
        m_first = re.match(r"^(.*?(?<!\bHll)(?<!\bhl)(?<!\bhlm)(?<!\b[IVX]))\.\s+(.+)$", clean_day_desc)
        if m_first:
            german_day_name = m_first.group(1).strip()
            saints_of_day = m_first.group(2).strip()
        else:
            german_day_name = clean_day_desc

    # 2. Beatitudes (Seligpreisungen)
    beatitudes_texts: List[str] = []
    b_start = lit_html.find("Dritte Antiphon. Die Seligpreisungen")
    b_end = lit_html.find("Einzug mit dem Evangeliar", b_start) if b_start != -1 else -1
    if b_start != -1 and b_end != -1:
        for block in _extract_div_blocks(lit_html[b_start:b_end], "wechselText"):
            txt = _clean_html_text(block)
            if txt:
                beatitudes_texts.append(txt)

    # 3. Tropare & Kondake
    tropare: List[str] = []
    kondake: List[str] = []
    tone: Optional[int] = None

    t_start = lit_html.find("Tropare und Kondake")
    t_end = lit_html.find("„Herr, errette die Frommen“", t_start) if t_start != -1 else -1
    if t_end == -1 and t_start != -1:
        t_end = lit_html.find("Es beginnt der Gesang des Dreimalheilig", t_start)
    if t_start != -1 and t_end != -1:
        for block in _extract_div_blocks(lit_html[t_start:t_end], "wechselText"):
            txt = _clean_html_text(block)
            if not txt:
                continue
            if "An dieser Stelle wird das Kondak der Kirche gesungen" in txt:
                continue
            if tone is None:
                m_tone = re.search(r"\bTon\s+(\d)\b", txt)
                if m_tone:
                    tone = int(m_tone.group(1))
            first_line = txt.split("\n", 1)[0].lower()
            if "kondak" in first_line and "tropar" not in first_line:
                kondake.append(txt)
            elif "tropar" in first_line:
                tropare.append(txt)
            elif kondake:
                kondake.append(txt)
            else:
                tropare.append(txt)

    # Fallback tone search across liturgy HTML if not found in troparia
    if tone is None:
        m_tone_any = re.search(r"\bTon\s+(\d)\b", _clean_html_text(lit_html[:15000]))
        if m_tone_any:
            tone = int(m_tone_any.group(1))

    tonal_troparion = tropare[0] if tropare else None
    saint_troparion = "\n\n".join(tropare[1:]) if len(tropare) > 1 else None
    tonal_kontakion = kondake[0] if kondake else None
    saint_kontakion = "\n\n".join(kondake[1:]) if len(kondake) > 1 else None

    # 4. Prokeimenon, Epistle & Alleluia
    prokeimenon = None
    epistle_ref = None
    epistle_url = None
    epistle_text = None
    alleluia = None

    ep_start = lit_html.find("Lesung der Epistel")
    ep_end = lit_html.find("Lesung des Evangeliums", ep_start) if ep_start != -1 else -1
    if ep_start != -1 and ep_end != -1:
        ep_section = lit_html[ep_start:ep_end]

        # Bibleserver link for Epistle
        m_bible = re.search(
            r'<a\s+href="(https://www\.bibleserver\.com/[^"]+)"[^>]*>(.*?)</a>',
            ep_section,
            re.IGNORECASE | re.DOTALL,
        )
        if m_bible:
            epistle_url = html.unescape(m_bible.group(1)).strip()
            epistle_ref = _clean_html_text(m_bible.group(2)).strip()
            epistle_text = fetch_epistle_from_bibleserver(epistle_url, epistle_ref)

        # Split ep_section before and after bibleserver link to separate Prokeimenon and Alleluia
        link_pos = ep_section.find("bibleserver.com")
        before_link = ep_section[:link_pos] if link_pos != -1 else ep_section
        after_link = ep_section[link_pos:] if link_pos != -1 else ""

        fest_before = _extract_div_blocks(before_link, "fest")
        if fest_before:
            prok_parts = [_clean_html_text(fb) for fb in fest_before if "Prokimenon" in fb or "prokimenon" in fb]
            if prok_parts:
                prokeimenon = "\n\n".join(prok_parts)

        fest_after = _extract_div_blocks(after_link, "fest")
        if fest_after:
            all_parts = [_clean_html_text(fa) for fa in fest_after if "Allelu" in fa or "prokimenon" in fa]
            if all_parts:
                alleluia = "\n\n".join(all_parts)

    # 5. Gospel
    gospel_text = None
    gospel_intro = None
    gos_start = lit_html.find("Lesung des Evangeliums")
    gos_end = lit_html.find("Inständige Ektenie", gos_start) if gos_start != -1 else -1
    if gos_start != -1:
        gos_section = lit_html[gos_start:gos_end] if gos_end != -1 else lit_html[gos_start:gos_start + 15000]
        m_ev = re.search(r"Lesung aus dem heiligen Evangelium nach\s+([^.<]+)", gos_section)
        if m_ev:
            gospel_intro = f"Evangelium nach {m_ev.group(1).strip()}"
        wechsel_blocks = _extract_div_blocks(gos_section, "wechsel")
        gospel_candidates = [_clean_html_text(wb) for wb in wechsel_blocks if "Allelu" not in wb[:40]]
        if gospel_candidates:
            gospel_text = max(gospel_candidates, key=len)

    # 6. Hymn to the Theotokos (after Epiklese)
    hymn_to_theotokos = None
    epk_idx = lit_html.find("Vornehmlich für unsere allheilige")
    if epk_idx != -1:
        lords_prayer_idx = lit_html.find("Gebet des Herrn", epk_idx)
        theotokos_slice = lit_html[epk_idx:lords_prayer_idx] if lords_prayer_idx != -1 else lit_html[epk_idx:epk_idx + 5000]
        t_blocks = _extract_div_blocks(theotokos_slice, "wechselText")
        if t_blocks:
            hymn_to_theotokos = _clean_html_text(t_blocks[0])

    # 7. Communion Hymn (Koinonikon) - appears right before "Kommunion der Geistlichen"
    koinonikon = None
    kom_idx = lit_html.find("Gebet des Herrn")
    if kom_idx == -1:
        kom_idx = lit_html.find("Kinonikon")
    dank_idx = lit_html.find("Dank-Ektenie", kom_idx) if kom_idx != -1 else -1
    if kom_idx != -1:
        kom_slice = lit_html[kom_idx:dank_idx] if dank_idx != -1 else lit_html[kom_idx:kom_idx + 8000]
        k_blocks = [
            _clean_html_text(kb)
            for kb in _extract_div_blocks(kom_slice, "wechselText")
            if "Kommunionvers" in kb
        ]
        if k_blocks:
            koinonikon = "\n\n".join(k_blocks)

    result: Dict[str, Any] = {
        "source_url": url,
        "datum": datum,
        "tone": tone,
        "german_day_name": german_day_name,
        "saints_of_day": saints_of_day,
        "beatitudes_troparia": "\n\n".join(beatitudes_texts) if beatitudes_texts else None,
        "tonal_troparion": tonal_troparion,
        "saint_troparion": saint_troparion,
        "tonal_kontakion": tonal_kontakion,
        "saint_kontakion": saint_kontakion,
        "prokeimenon": prokeimenon,
        "epistle_ref": epistle_ref,
        "epistle_url": epistle_url,
        "epistle_text": epistle_text,
        "alleluia": alleluia,
        "gospel_intro": gospel_intro,
        "gospel_text": gospel_text,
        "hymn_to_theotokos": hymn_to_theotokos,
        "koinonikon": koinonikon,
    }

    _DAY_CACHE[datum] = result
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[orthodoxer-gottesdienst] Cache write warning: {e}")

    return result
