"""Turns location text into places, workplace and remote scope (04 §4-5). Never guesses: unclear text stays unresolved."""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache

from app.ingestion.models import RawLocation
from app.normalize.gazetteer import (
    LONE_STATES_IN,
    NOT_A_CITY,
    STANDALONE_CODES,
    STATE_AFTER_TOWN,
    WEAK_CODES,
    Gazetteer,
    Place,
    fold,
    gazetteer,
    score,
)

MAX_LOCATIONS = 50
MIN_LONE_CITY = 15_000  # a bare name of a smaller town is more likely something else
MIN_UNIQUE_CITY = 5_000  # unless no other place has that name
DOMINANT = 4  # how much bigger a city must be than its namesakes when the text has words we don't know

HYBRID = re.compile(r"\bhybrid\w*\b", re.I)
REMOTE = re.compile(r"\b(remot(e|ely|o|a)|work from home|wfh|home[- ]?(based|office)|t[ée]l[ée]travail|teletrabajo|"
                    r"telecommut\w+|virtual|distributed|anywhere)\b", re.I)  # fmt: skip
ONSITE = re.compile(r"\b(on-?\s?site|in[- ](office|person)|vor ort|presencial)\b", re.I)

# "Portland, OR" is Oregon, "London OR Dublin" is a choice
HARD_SPLIT = re.compile(r"\s*(?:[;|•·\n]|\s\+\s|\bor\b|(?<!,)\s(?:OR|Or)\s(?=\S)|\s&\s)\s*")
SOFT_SPLIT = re.compile(r"\s*(?:,|\s[-–—]\s|[–—:()/\[\]_>]|\band\b)\s*")
NOISE = re.compile(
    r"\b(hybrid\w*|fully|remot(e|ely|o|a)([- ](first|friendly|ok|eligible))?|work from home|wfh|home[- ]?(based|office)|on-?\s?site|in[- ](office|person)|"
    r"t[ée]l[ée]travail|teletrabajo|telecommut\w+|virtual|distributed|offices?|hq|headquarters?|hub|only|based|within|"
    r"preferred|eligible|flexible|travel[- ]required|greater|metro(politai?n)?|area|city of|timezones?|time zones?|locations?|multiple|various|anywhere (in|within)( the)?|"
    r"(?-i:in the|in)|\d+ days?( (a|per) week)?|\d+%|any city|all|"
    r"nationwide|no preference)\b|-?\b\d[\d.,]*\b",  # the last part: postcodes and coordinates
    re.I,
)
UNSPECIFIC = re.compile(
    r"^\W*(n/?a|tbd|not specified|various|multiple|(blank[, ]*)+.*|\d+ locations?|see opening.*|all|other|none|location)\W*$",
    re.I,
)


@dataclass
class Resolved:
    raw: str
    place: Place | None


@dataclass
class LocationResult:
    places: list[Resolved] = field(default_factory=list)
    workplace: str | None = None  # remote | hybrid | onsite, only if the text says so
    remote_scope: list[str] = field(default_factory=list)
    unresolved: bool = False


def resolve_locations(raw: list[RawLocation]) -> LocationResult:
    """All locations of one job."""
    out = LocationResult()
    seen: set[int | str] = set()
    hints: list[str] = []
    remote_places: list[Place] = []
    for loc in raw:
        parts = _parse(loc.text, loc.country)
        if loc.fallback and not any(places for _, places, _ in parts):
            mode = next((m for _, _, m in parts if m), None)
            better = [(loc.text, places, mode or m) for _, places, m in _parse(loc.fallback, loc.country) if places]
            parts = better or parts
        if not any(places for _, places, _ in parts):  # show what they wrote, not pieces of it
            modes = [m for _, _, m in parts]
            parts = [(loc.text.strip(), [], next((m for m in ("remote", "hybrid", "onsite") if m in modes), None))]
        if loc.is_address:  # "Makati, Metro Manila, Philippines" is Makati; "Stockholm, NJ, United States" isn't in Sweden
            inside = [p for _, places, _ in parts for p in places if not loc.country or p.country == loc.country]
            if not loc.country and len({p.country for p in inside}) > 1:  # "White River, Ontario" isn't the one in South Africa
                inside = [p for p in inside if p.kind != "city"] or inside
            parts = [(loc.text, inside[:1], next((m for _, _, m in parts if m), None))]
        for text, places, mode in parts:
            if mode:
                hints.append(mode)
            if mode == "remote":
                remote_places += places
            if not places and not _only_noise(text) and not UNSPECIFIC.match(text):
                out.unresolved = True
                if text not in seen:
                    seen.add(text)
                    out.places.append(Resolved(text[:200], None))
            for p in places:
                if p.id not in seen:
                    seen.add(p.id)
                    out.places.append(Resolved(text[:200], p))
    out.places = out.places[:MAX_LOCATIONS]
    # One office and one remote option on the same job: it can be done remotely.
    out.workplace = next((m for m in ("remote", "hybrid", "onsite") if m in hints), None)
    out.remote_scope = scope_of(remote_places)
    return out


def scope_of(places: list[Place]) -> list[str]:
    return list(dict.fromkeys("WORLD" if p.slug == "worldwide" else p.country or p.slug for p in places))


def resolve_one(text: str) -> Place | None:
    """What a visitor typed into the place box. Here the likeliest place is better than none: "Cambridge" gives one."""
    found = [p for _, places, _ in _parse(text, None, True) for p in places]
    return found[0] if found else None


@lru_cache(maxsize=200_000)
def _parse(text: str, hint: str | None, typed: bool = False) -> list[tuple[str, list[Place], str | None]]:
    """[(part of the text, its places, workplace hint)]"""
    gaz = gazetteer()
    whole = _candidates(gaz, text.strip())
    if whole:  # "Bosnia and Herzegovina", "Winston-Salem", "Trinidad & Tobago"
        best = _best(gaz, _Group(whole, fold(text)), hint, typed=typed)
        if best:
            return [(text.strip(), [best], _mode(text))]
    parts = []
    for part in HARD_SPLIT.split(text):
        if part.strip(" ,-"):
            parts.append((part.strip(), _places(gaz, part, hint, typed), _mode(part)))
    return parts


def _mode(text: str) -> str | None:
    if HYBRID.search(text):
        return "hybrid"
    if REMOTE.search(text):
        return "remote"
    return "onsite" if ONSITE.search(text) else None


def _only_noise(text: str) -> bool:
    return not fold(NOISE.sub(" ", text)).strip("0123456789 ")


@dataclass
class _Group:
    """Tokens that describe one place: 'Berlin' + 'Germany'."""

    cands: list[tuple[Place, bool]]
    token: str = ""
    nested: bool = False

    @property
    def is_code(self) -> bool:
        return not self.nested and len(self.token) <= 3

    @property
    def has_city(self) -> bool:
        return any(p.kind == "city" for p, _ in self.cands)

    @property
    def biggest_city(self) -> int:
        """Its population. Countries and regions count as big, so that "Canada, NY" stays two places."""
        if any(p.kind in ("country", "region") for p, _ in self.cands):
            return 10**9
        return max((p.population for p, _ in self.cands if p.kind == "city"), default=0)

    @property
    def is_filler(self) -> bool:
        return not self.nested and (self.is_code or all(p.kind == "admin1" for p, _ in self.cands))


def _places(gaz: Gazetteer, part: str, hint: str | None, typed: bool = False) -> list[Place]:
    groups: list[_Group] = []
    unknown = False  # the part has words we can't place, e.g. a street, a district or a small town
    for token in _tokens(gaz, part):
        cands = _candidates(gaz, token)
        if not cands:
            unknown = True
            continue
        # Usually the token before: "Munich, Germany". In "Cuneo, CN, Italy" and "Lille, Nord, France" the part in between
        # is a local name that means nothing to us.
        back = 1
        while back < len(groups) and groups[-back].is_filler and not _merge(gaz, groups[-back].cands, cands):
            back += 1
        merged = _merge(gaz, groups[-back].cands, cands) if groups else []
        if merged:
            groups[-back:] = [_Group(merged, nested=True)]
        elif (
            groups
            and _is_us_state(cands)
            and not groups[-1].nested
            and groups[-1].biggest_city < 100_000
            and not _is_us_state(groups[-1].cands)
        ):
            # "Pembroke, MA": a town we don't know, so the state. Not Pembroke in Malta, nor the one in Ontario.
            state = next(p for p, _ in cands if p.kind == "admin1" and p.country == "US")
            groups[-1] = _Group([(state, True)], nested=True)
        elif groups and groups[-1].has_city and _is_local_code(token, cands):
            unknown = unknown or not groups[-1].nested  # "Mumbai, MH", "Curitiba, PR", "Cape Town, SA"
        elif unknown and not groups and token in STATE_AFTER_TOWN:
            groups.append(_Group([(gaz.admin1_tokens[token][0], True)], nested=True))
        else:
            groups.append(_Group(cands, fold(token)))
    return [p for g in groups if (p := _best(gaz, g, hint, unknown, typed))]


def _is_local_code(token: str, cands: list[tuple[Place, bool]]) -> bool:
    code = token.replace(".", "").strip()
    return (
        code.isupper() and len(code) <= 3 and code not in STANDALONE_CODES
        and all(p.kind in ("country", "admin1") for p, _ in cands)
    )  # fmt: skip


def _is_us_state(cands: list[tuple[Place, bool]]) -> bool:
    return any(p.kind == "admin1" and p.country == "US" for p, _ in cands)


def _tokens(gaz: Gazetteer, part: str):
    for token in SOFT_SPLIT.split(part):
        token = " ".join(NOISE.sub(" ", token).split()).strip(" .-_#*")
        # "US-CA-San Francisco", but not "Winston-Salem" or "Baden-Baden"
        if "-" in token and not _candidates(gaz, token):
            yield from (t for t in (s.strip() for s in token.split("-")) if t)
        elif token and not _candidates(gaz, token):
            yield from _split_tail(gaz, token)
        elif token:
            yield token


def _split_tail(gaz: Gazetteer, token: str) -> tuple[str, ...]:
    """'Atlanta GA' -> Atlanta, GA. 'MA USA' -> MA, USA. Only a state or country can be split off."""
    words = token.split()
    for i in range(1, len(words)):
        tail = " ".join(words[i:])
        if tail in gaz.admin1_tokens or any(p.kind == "country" for p, _ in _candidates(gaz, tail)):
            return *_split_tail(gaz, " ".join(words[:i])), tail
    return (token,)


def _candidates(gaz: Gazetteer, token: str) -> list[tuple[Place, bool]]:
    key = fold(token)
    if not key:
        return []
    compact = token.replace(".", "").strip()
    is_code = compact.isupper() and 2 <= len(compact) <= 3
    if len(key) <= 2 and not is_code and key not in ("us", "uk", "eu", "sf"):  # "la", "in", "de" are words
        return []
    found = list(gaz.names.get(key, ()))
    if is_code:
        found = [c for c in found if c[0].kind != "city" or key in gaz.aliases]  # WA isn't the town of Wa in Ghana
        found += [(p, True) for p in gaz.admin1_tokens.get(compact, ())]
        if compact in gaz.country_codes:
            found.append((gaz.countries[gaz.country_codes[compact]], True))
    if any(exact and p.kind in ("region", "country") for p, exact in found):
        found = [c for c in found if c[1]]  # LATAM is also recorded as a spelling of Latham, New York
    return list(dict.fromkeys(found))


def _merge(gaz: Gazetteer, a: list[tuple[Place, bool]], b: list[tuple[Place, bool]]) -> list[tuple[Place, bool]]:
    """'Berlin' + 'Germany' -> the Berlins in Germany. Empty if the two don't nest."""
    inner = [x for x in a if any(y[0].contains(x[0]) for y in b)]
    if not inner and not any(p.kind == "city" and p.population >= 100_000 for p, _ in a):
        # "Germany - Berlin", but "New York, Rome" is two cities and not Rome in New York State
        inner = [y for y in b if any(x[0].contains(y[0]) for x in a)]
    return inner


def _plausible(g: _Group) -> list[tuple[Place, bool]]:
    """Drop far-fetched readings: GeoNames knows 'Waterloo' as an old name of Austin, and 'Roles' as one of Raleigh."""
    exact = [c for c in g.cands if c[1]]
    if g.nested:
        return exact or g.cands
    if any(p.kind != "city" or p.population >= MIN_UNIQUE_CITY for p, _ in exact):
        return exact
    words = set(g.token.split())
    for p, is_exact in g.cands:
        name = fold(p.ascii_name)
        if (
            not is_exact
            and p.population >= 100_000
            and (words <= set(name.split()) or SequenceMatcher(None, g.token, name).ratio() >= 0.6)
        ):
            exact.append((p, False))
    return exact


def _city_wins(city: Place, state: Place) -> bool:
    """'Lisbon' and 'New York' mean the city, 'Ontario' and 'Washington' the province or state."""
    if city.country == state.country and city.country not in ("US", "CA") and city.population >= 100_000:
        return True
    return city.population >= 0.2 * state.population


def _best(gaz: Gazetteer, g: _Group, hint: str | None, unknown: bool = False, typed: bool = False) -> Place | None:
    cands = _plausible(g)

    def of(kind: str) -> list[tuple[Place, bool]]:
        return sorted((c for c in cands if c[0].kind == kind), key=lambda c: -score(*c, hint))

    regions, countries, states, cities = of("region"), of("country"), of("admin1"), of("city")
    if not g.nested and (g.token in NOT_A_CITY or g.token.upper() in WEAK_CODES):
        return None  # "Mobile, AL" is a place, "Mobile" isn't
    alias = gaz.aliases.get(g.token)
    if alias and not g.nested and hint in (None, alias.country):
        return alias  # NYC, SF, LA, DC, Valencia
    if regions:
        return regions[0][0]
    if countries:
        country = countries[0][0]
        rival = next((p for p, _ in states if p.country in ("US", "CA")), None)
        if rival and (g.is_code or country.country == "GE"):
            # 'CA', 'DE' or 'Georgia' alone: only the source's own country field can settle it
            return {country.country: country, rival.country: rival}.get(hint)
        return country
    state = states[0][0] if states else None
    if state and not g.nested and not typed and (state.country not in LONE_STATES_IN or _rival_abroad(states, hint)):
        state = None
    if cities:
        city, exact = cities[0]
        known = g.nested or (hint and city.country == hint)
        if not known and city.id not in gaz.needs_context and (typed or not _rival_abroad(cities, hint)):
            rest = max((p.population for p, _ in cities[1:]), default=0)
            big = city.population >= MIN_LONE_CITY and (not unknown or city.population >= DOMINANT * rest)
            known = big or (exact and not cities[1:] and city.population >= MIN_UNIQUE_CITY)
        if state is None or _city_wins(city, state):
            return city if known else None  # "Brest", "Newcastle": one of them, but we can't tell which
    return state


def _rival_abroad(places: list[tuple[Place, bool]], hint: str | None) -> bool:
    """Is there a place of the same name in another country that is at least a third as big?"""
    top = places[0][0]
    if hint and top.country == hint:
        return False
    return any(p.country != top.country and 3 * p.population >= top.population for p, _ in places[1:])
