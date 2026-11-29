"""Ownership matching between Humble entries and the owned Steam library.

Three tiers, most to least certain:
  1. owned_appid  — Humble's steam_app_id is in the owned library. Definitive.
  2. owned_name   — normalized names match exactly (case, punctuation,
                    trademark glyphs, 'and'/'&', unicode forms ignored).
  3. likely_owned — high fuzzy similarity; surfaced for review in the UI,
                    never silently skipped or silently redeemed.
Titles with insufficient Steam metadata stay unmatched.
"""
import re
import unicodedata

from fuzzywuzzy import fuzz

_PUNCT = re.compile(r"[^a-z0-9 ]+")
_SPACES = re.compile(r"\s+")
_EDITION = re.compile(
    r"\b(standard|deluxe|definitive|goty|game of the year|complete|remastered"
    r"|anniversary|enhanced|ultimate|gold|digital|special) edition\b"
)


def normalize(name):
    """Reduce a title to a comparable token string."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", str(name))
    s = s.encode("ascii", "ignore").decode("ascii")
    s = s.lower()
    s = s.replace("&", " and ")
    s = _PUNCT.sub(" ", s)
    s = _SPACES.sub(" ", s).strip()
    # "the" at the front is inconsistent between stores
    if s.startswith("the "):
        s = s[4:]
    return s


def normalize_loose(name):
    """normalize() plus edition-suffix stripping — used only for fuzzy tier."""
    s = normalize(name)
    s = _EDITION.sub(" ", s)
    return _SPACES.sub(" ", s).strip()


def catalog_name(name):
    # Keep meaningful punctuation and edition suffixes for catalog identification.
    name = name.translate(str.maketrans({"™": "", "®": "", "’": "'", "–": "-", "—": "-"}))
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", name).casefold()).strip()


def unique_catalog_matches(titles, catalog):
    wanted = {catalog_name(title) for title in titles if title}
    matches = {}
    ambiguous = set()
    for appid, name in catalog:
        normalized = catalog_name(name)
        if normalized not in wanted or normalized in ambiguous:
            continue
        previous = matches.get(normalized)
        if previous is not None and previous[0] != appid:
            ambiguous.add(normalized)
            del matches[normalized]
        else:
            matches[normalized] = (appid, name)
    return matches


class Matcher:
    def __init__(self, owned_app_details, fuzzy_threshold=90, catalog=None):
        """owned_app_details: {appid: name}"""
        self.owned = owned_app_details
        self.threshold = int(fuzzy_threshold)
        self.catalog = catalog or {}
        self.by_norm = {}
        self.loose_list = []
        self.complete_names = bool(owned_app_details)
        for appid, name in owned_app_details.items():
            norm = normalize(name)
            if not norm or norm == f"appid {appid}":
                self.complete_names = False
                continue
            self.by_norm.setdefault(norm, (appid, name))
            self.loose_list.append((normalize_loose(name), appid, name))

    def match(self, human_name, steam_app_id=None):
        """Returns (match_status, appid, matched_name, score)."""
        # Tier 1: appid
        try:
            appid = int(steam_app_id or 0)
        except (TypeError, ValueError):
            appid = 0
        if appid > 0 and appid in self.owned:
            return ("owned_appid", appid, self.owned[appid], 100)

        norm = normalize(human_name)
        if not norm:
            return ("unmatched", None, "", 0)

        # Tier 2: exact normalized name
        hit = self.by_norm.get(norm)
        if hit:
            return ("owned_name", hit[0], hit[1], 100)

        # A unique store title connects a Humble title to the complete owned
        # ID set even when some of the Steam library's titles are unavailable.
        catalog_hit = self.catalog.get(catalog_name(human_name)) if not appid else None
        if catalog_hit and self.owned:
            target_id, target_title = catalog_hit
            if target_id in self.owned:
                return ("owned_appid", target_id, target_title, 100)
        else:
            target_id = target_title = None

        # Tier 3: conservative fuzzy on edition-stripped names
        loose = normalize_loose(human_name)
        best = (0, None, "")
        for cand_norm, candidate_id, name in self.loose_list:
            if not cand_norm:
                continue
            score = fuzz.token_sort_ratio(loose, cand_norm)
            if score > best[0]:
                best = (score, candidate_id, name)
        if best[0] >= self.threshold:
            return ("likely_owned", best[1], best[2], best[0])
        if target_id:
            return ("unowned", target_id, target_title, 100)

        status = "unowned" if self.complete_names or (appid > 0 and self.owned) else "unmatched"
        return (status, None, "", best[0])


def match_all(store, fuzzy_threshold=90, progress=None, catalog=None):
    """Re-match every Humble key against the synced Steam library.

    Manual review decisions (owned_manual / not_owned_manual) are preserved.
    Returns counts by resulting status.
    """
    owned = store.get_steam_library()
    matcher = Matcher(owned, fuzzy_threshold, catalog)
    keys = store.get_keys()
    counts = {}
    for i, key in enumerate(keys):
        if progress:
            progress(i + 1, len(keys), key["human_name"])
        if key["match_status"] in ("owned_manual", "not_owned_manual"):
            counts[key["match_status"]] = counts.get(key["match_status"], 0) + 1
            continue
        if key.get("service", "Steam") != "Steam":
            status, appid, name, score = "unmatched", None, "", 0
        else:
            status, appid, name, score = matcher.match(key["human_name"], key["steam_app_id"])
            counts[status] = counts.get(status, 0) + 1
        if (status != key["match_status"] or (appid or 0) != (key["match_appid"] or 0)
                or score != key["match_score"]):
            store.set_key_fields(
                key["id"],
                match_status=status,
                match_appid=appid,
                match_name=name,
                match_score=score,
            )
    return counts
