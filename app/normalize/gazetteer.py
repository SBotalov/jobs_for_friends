"""Place names from GeoNames (CC BY 4.0), held in memory. The same objects seed the `place` table."""

import csv
import hashlib
import math
import pickle
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from app.core.config import ROOT, settings

# Every country is in exactly one of these six areas, except five uninhabited territories such as Antarctica.
# EMEA is Europe, MENA and sub-Saharan Africa together.
# Borderline cases: Mexico is in Latin America, Türkiye and the Caucasus in Europe, Israel in MENA, Central Asia in APAC.
# fmt: off
NORTH_AMERICA = "BM CA GL PM US".split()
LATAM = "AG AI AN AR AW BB BL BO BQ BR BS BZ CL CO CR CU CW DM DO EC FK GD GF GP GT GY HN HT JM KN KY LC MF MQ MS MX NI PA PE PR PY SR SV SX TC TT UY VC VE VG VI".split()
EUROPE = "AD AL AM AT AX AZ BA BE BG BY CH CS CY CZ DE DK EE ES FI FO FR GB GE GG GI GR HR HU IE IM IS IT JE LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS RU SE SI SJ SK SM TR UA VA XK".split()
MENA = "AE BH DZ EG EH IL IQ IR JO KW LB LY MA OM PS QA SA SY TN YE".split()
AFRICA = "AO BF BI BJ BW CD CF CG CI CM CV DJ ER ET GA GH GM GN GQ GW KE KM LR LS MG ML MR MU MW MZ NA NE NG RE RW SC SD SH SL SN SO SS ST SZ TD TG TZ UG YT ZA ZM ZW".split()
APAC = "AF AS AU BD BN BT CC CK CN CX FJ FM GU HK ID IN IO JP KG KH KI KP KR KZ LA LK MH MM MN MO MP MV MY NC NF NP NR NU NZ PF PG PH PK PN PW SB SG TH TJ TK TL TM TO TV TW UM UZ VN VU WF WS".split()
EU = "AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split()
MIDDLE_EAST = [c for c in MENA if c not in ("DZ", "EG", "EH", "LY", "MA", "TN")]
NORTH_AFRICA = [c for c in MENA if c not in MIDDLE_EAST]
# fmt: on

# Regions are places too, with negative ids. Members are ISO country codes.
REGIONS: dict[str, tuple[int, str, list[str]]] = {
    "eu": (-1, "European Union", EU),
    "eea": (-2, "EEA", [*EU, "NO", "IS", "LI"]),
    "dach": (-3, "DACH", ["DE", "AT", "CH"]),
    "nordics": (-4, "Nordics", ["DK", "FI", "IS", "NO", "SE"]),
    "benelux": (-5, "Benelux", ["BE", "NL", "LU"]),
    "europe": (-6, "Europe", EUROPE),
    "emea": (-7, "EMEA", [*EUROPE, *MENA, *AFRICA]),
    "north-america": (-8, "North America", NORTH_AMERICA),
    "latam": (-9, "Latin America", LATAM),
    "americas": (-10, "Americas", [*NORTH_AMERICA, *LATAM]),
    "apac": (-11, "Asia-Pacific", APAC),
    "worldwide": (-12, "Worldwide", []),
    "mena": (-13, "MENA", MENA),
    "sub-saharan-africa": (-14, "Sub-Saharan Africa", AFRICA),
    "middle-east": (-15, "Middle East", MIDDLE_EAST),
    "africa": (-16, "Africa", [*AFRICA, *NORTH_AFRICA]),
}
REMOTE_ID = -100  # "Remote" as a location, for jobs that name no city or country

# The zones a visitor can filter by, in the order shown.
ZONES = {
    "north-america": "North America",
    "latam": "LATAM",
    "emea": "EMEA",
    "europe": "Europe",
    "mena": "MENA",
    "sub-saharan-africa": "Sub-Saharan Africa",
    "apac": "APAC",
}
ZONE_MEMBERS = {z: frozenset(REGIONS[z][2]) for z in ZONES}


def zones_of(place: "Place") -> list[str]:
    """A country is in its zones. A region is in every zone it lies in or covers, so "EMEA" counts for MENA too."""
    if place.slug == "worldwide":
        return list(ZONES)
    if place.kind == "region":
        mine = set(REGIONS[place.slug][2]) if place.slug in REGIONS else set()
        return [z for z in ZONES if mine and (mine <= ZONE_MEMBERS[z] or ZONE_MEMBERS[z] <= mine)]
    return [z for z in ZONES if place.country in ZONE_MEMBERS[z]]


REGION_ALIASES = {
    "eu": "eu", "european union": "eu", "eea": "eea", "dach": "dach", "nordics": "nordics", "nordic": "nordics",
    "scandinavia": "nordics", "benelux": "benelux", "europe": "europe", "emea": "emea",
    "western europe": "europe", "eastern europe": "europe", "central europe": "europe", "northern europe": "europe",
    "southern europe": "europe", "continental europe": "europe",
    "north america": "north-america", "noram": "north-america", "na": "north-america", "latam": "latam",
    "latin america": "latam", "south america": "latam", "americas": "americas", "amer": "americas",
    "mena": "mena", "middle east and north africa": "mena", "middle east": "middle-east", "africa": "africa",
    "sub saharan africa": "sub-saharan-africa", "ssa": "sub-saharan-africa", "namer": "north-america",
    "apac": "apac", "apj": "apac", "asia pacific": "apac", "asia": "apac", "worldwide": "worldwide", "global": "worldwide",
    "globally": "worldwide", "world wide": "worldwide", "anywhere": "worldwide", "anywhere in the world": "worldwide", "international": "worldwide",
}  # fmt: skip

COUNTRY_ALIASES = {
    "usa": "US", "u s": "US", "u s a": "US", "united states of america": "US", "the united states": "US",
    "america": "US", "uk": "GB", "u k": "GB", "great britain": "GB", "britain": "GB", "holland": "NL",
    "netherlands": "NL", "the netherlands": "NL", "czech republic": "CZ", "turkey": "TR", "turkiye": "TR",
    "korea": "KR", "republic of korea": "KR", "uae": "AE", "viet nam": "VN", "deutschland": "DE", "espana": "ES",
    "italia": "IT", "osterreich": "AT", "schweiz": "CH", "suisse": "CH", "belgie": "BE", "belgique": "BE",
    "polska": "PL", "grand cayman": "KY", "sverige": "SE", "danmark": "DK", "norge": "NO", "suomi": "FI", "brasil": "BR",
    "republic of ireland": "IE", "hong kong sar": "HK", "taiwan": "TW", "russia": "RU", "ksa": "SA", "nederland": "NL",
}  # fmt: skip
COUNTRY_NAMES = {"US": "United States", "NL": "Netherlands", "CZ": "Czechia", "TR": "Türkiye"}

CITY_ALIASES = {  # alias -> (country, GeoNames ascii name)
    "nyc": ("US", "New York City"), "ny": ("US", "New York City"), "chi": ("US", "Chicago"), "tor": ("CA", "Toronto"),
    "new york": ("US", "New York City"), "manhattan": ("US", "New York City"),
    "sf": ("US", "San Francisco"), "bay": ("US", "San Francisco"), "sf bay": ("US", "San Francisco"),
    "san francisco bay": ("US", "San Francisco"), "san fran": ("US", "San Francisco"),
    "silicon valley": ("US", "San Jose"), "la": ("US", "Los Angeles"), "dc": ("US", "Washington"),
    "washington dc": ("US", "Washington"), "washington d c": ("US", "Washington"), "philly": ("US", "Philadelphia"),
    "dfw": ("US", "Dallas"), "slc": ("US", "Salt Lake City"), "frankfurt": ("DE", "Frankfurt am Main"),
    "valencia": ("ES", "Valencia"), "bangalore": ("IN", "Bengaluru"), "gurgaon": ("IN", "Gurugram"),
    "delhi ncr": ("IN", "New Delhi"), "ncr": ("IN", "New Delhi"), "cdmx": ("MX", "Mexico City"),
    "ho chi minh": ("VN", "Ho Chi Minh City"), "hcmc": ("VN", "Ho Chi Minh City"), "saigon": ("VN", "Ho Chi Minh City"),
    "tel aviv": ("IL", "Tel Aviv"), "krakow": ("PL", "Krakow"), "geneva": ("CH", "Geneve"), "the hague": ("NL", "The Hague"),
    "santa clara": ("US", "Santa Clara"), "san mateo": ("US", "San Mateo"), "san carlos": ("US", "San Carlos"),
    "san jose": ("US", "San Jose"), "santa rosa": ("US", "Santa Rosa"), "san rafael": ("US", "San Rafael"),
    "raleigh durham": ("US", "Raleigh"), "research triangle park": ("US", "Durham"), "st louis": ("US", "St. Louis"),
    "wien": ("AT", "Vienna"), "cologne": ("DE", "Koeln"), "koln": ("DE", "Koeln"), "roma": ("IT", "Rome"),
    "milano": ("IT", "Milan"), "torino": ("IT", "Turin"), "napoli": ("IT", "Naples"), "firenze": ("IT", "Florence"),
    "venezia": ("IT", "Venice"), "lisboa": ("PT", "Lisbon"), "praha": ("CZ", "Prague"), "warszawa": ("PL", "Warsaw"),
    "kobenhavn": ("DK", "Copenhagen"), "den haag": ("NL", "The Hague"), "bruxelles": ("BE", "Brussels"),
    "ghent": ("BE", "Gent"), "ciudad de mexico": ("MX", "Mexico City"), "new delhi": ("IN", "New Delhi"),
    "saint louis": ("US", "St. Louis"), "quebec city": ("CA", "Quebec"), "montreal": ("CA", "Montreal"),
}  # fmt: skip
CITY_DISPLAY = {  # GeoNames has the local name here; these are the usual English ones
    5128581: "New York", 2886242: "Cologne", 2797656: "Ghent", 2510911: "Seville", 2624652: "Aarhus", 2925533: "Frankfurt",
}  # fmt: skip

# English counties aren't in our place list. They resolve to England, so that at least the country is right.
# Left out: Norfolk, Suffolk and Durham, which are just as often the US cities.
ENGLISH_COUNTIES = [
    "bedfordshire",
    "berkshire",
    "buckinghamshire",
    "cambridgeshire",
    "cheshire",
    "cornwall",
    "cumbria",
    "derbyshire",
    "devon",
    "dorset",
    "east sussex",
    "essex",
    "gloucestershire",
    "hampshire",
    "herefordshire",
    "hertfordshire",
    "kent",
    "lancashire",
    "leicestershire",
    "lincolnshire",
    "merseyside",
    "north yorkshire",
    "northamptonshire",
    "northumberland",
    "nottinghamshire",
    "oxfordshire",
    "shropshire",
    "somerset",
    "south yorkshire",
    "staffordshire",
    "surrey",
    "tyne and wear",
    "warwickshire",
    "west midlands",
    "west sussex",
    "west yorkshire",
    "wiltshire",
    "worcestershire",
    "yorkshire",
]

ADMIN1_CODES = {  # codes people write, where GeoNames uses numbers
    "CA": {"AB": "01", "BC": "02", "MB": "03", "NB": "04", "NL": "05", "NS": "07", "ON": "08", "PE": "09", "QC": "10", "SK": "11"},
    "AU": {"NSW": "02", "NT": "03", "QLD": "04", "SA": "05", "TAS": "06", "VIC": "07", "WA": "08", "ACT": "01"},
}  # fmt: skip
CA_CODES = {v: k for k, v in ADMIN1_CODES["CA"].items()}

# Codes that are both a US state and a country. After an unknown town ("Orange County, CA") these mean the state.
# NY and DC are here because on their own they mean the city.
STATE_AFTER_TOWN = {"NY", "DC", "CA", "MD", "VA", "AL", "PA", "GA", "MS", "LA", "MN", "NE", "SC", "MO", "ME", "MA", "MT"}

# Country codes that are more often something else: AI, ET (time zone), IT, BY (Bavaria), MH (Maharashtra)...
# They only count next to a place in that country.
WEAK_CODES = set(
    "AI AM AS AT BA BE BS BY CC CV DO EC ET GS IO IQ IS IT KW MC ME MG MH MP MY NAM NO PM PR PT SO ST TO TV VC WF YT".split()
)
# Codes that people do use on their own in a list: "London, US"
STANDALONE_CODES = {"US", "USA", "UK", "UAE", "EU"}
# Where a bare state or province name is reliable. Elsewhere it's usually a coincidence (Eastern, Ghana; Pembroke, Malta).
LONE_STATES_IN = set(
    "US CA AU GB DE IN BR MX ES IT CH AT NL BE PL UA CN JP MY ID PH NZ ZA NG AR CO PT IE RO BG CZ TH VN PK TR AE SA".split()
)

# Words that are also names of real towns, but never mean them in a job list.
NOT_A_CITY = {
    "eastern", "western", "northern", "southern", "central region", "eastern region", "western region", "northern region",
    "southern region", "north east", "north west", "south east", "south west", "nord", "sud", "est", "ouest", "centre",
    "atlantique", "maritime", "time", "police", "strand", "san", "dade", "perm", "noord", "marin", "nan", "tama", "vic", "alba",
    "saran", "cascade", "forest", "falcon", "delta", "long island", "distrito federal", "punjab",
    # real cities, but a bare name in a job list is just as often another one
    "georgetown", "alexandria", "trinidad", "motherwell", "east london",
    "fully", "spa", "friendly", "resort",
    "remote", "office", "central", "various", "multiple", "field", "home", "hybrid", "flexible", "mobile", "national",
    "nationwide", "other", "any", "all", "east", "west", "north", "south", "northeast", "southeast", "northwest",
    "southwest", "midwest", "west coast", "east coast", "corporate", "headquarters", "main", "university", "airport", "center",
    "time zone", "pst", "cet", "gmt", "utc", "full", "part", "new", "march", "union", "commerce", "enterprise",
    "independence", "campus", "lab", "store", "plant", "warehouse", "normal", "best", "male", "split",
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class Place:
    id: int
    kind: str  # city | admin1 | country | region
    name: str
    ascii_name: str
    slug: str
    country: str | None
    admin1: str | None = None
    parent_id: int | None = None
    lat: float | None = None
    lon: float | None = None
    population: int = 0
    timezone: str | None = None

    @property
    def label(self) -> str:
        if self.kind == "city" and self.country == "US" and self.admin1:
            return f"{self.name}, {self.admin1}"
        if self.kind == "city" and self.country == "CA" and self.admin1 in CA_CODES:
            return f"{self.name}, {CA_CODES[self.admin1]}"
        if self.kind in ("city", "admin1") and self.country:
            country = gazetteer().countries[self.country].name
            return self.name if country == self.name else f"{self.name}, {country}"
        return self.name

    def contains(self, other: "Place") -> bool:
        if self.id == other.id:
            return False
        if self.kind == "region":
            return other.country in REGIONS[self.slug][2]
        if self.kind == "country":
            return other.kind != "country" and other.country == self.country
        if self.kind == "admin1":
            return other.kind == "city" and other.country == self.country and other.admin1 == self.admin1
        return False


LETTERS = str.maketrans({"ß": "ss", "ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "'": "", "’": ""})


def fold(text: str) -> str:
    """'São  Paulo!' -> 'sao paulo'"""
    text = text.translate(LETTERS)
    if not text.isascii():
        text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(re.sub(r"\W+", " ", text).lower().split())


class Gazetteer:
    def __init__(self, folder: Path):
        self.by_id: dict[int, Place] = {}
        self.countries: dict[str, Place] = {}
        self.country_codes: dict[str, str] = {}  # 'US', 'USA' -> 'US'
        self.admin1_by_code: dict[tuple[str, str], Place] = {}
        self.admin1_tokens: dict[str, list[Place]] = defaultdict(list)  # 'CA', 'NSW'
        self.names: dict[str, list[tuple[Place, bool]]] = defaultdict(list)  # folded name -> (place, exact)
        self.aliases: dict[str, Place] = {}  # 'sf', 'valencia': what the name means on its own
        self.needs_context: set[int] = set()  # districts: only accepted next to their state
        self._slugs: set[str] = set()
        self._big_cities: set[tuple[str, str]] = set()
        self._load_countries(folder / "countryInfo.txt")
        self._load_regions()
        population: dict[str, int] = defaultdict(int)  # of each state or province: the sum of its cities
        for f in _rows(folder / "cities1000.txt"):
            if f[7] != "PPLX":
                population[f"{f[8]}.{f[10]}"] += int(f[14] or 0)
                if int(f[14] or 0) >= 100_000:
                    self._big_cities.add((fold(f[2]), f[8]))
        self._load_admin1(folder / "admin1CodesASCII.txt", population)
        self._load_cities(folder / "cities1000.txt", folder / "cities15000.txt")

    def _add(self, place: Place, *names: str) -> Place:
        self.by_id[place.id] = place
        for key in dict.fromkeys(fold(n) for n in names):
            if key:
                self.names[key].append((place, True))
        return place

    def _slug(self, *parts: str) -> str:
        base = slug = "-".join(fold(p).replace(" ", "-") for p in parts if p)
        n = 2
        while slug in self._slugs:
            slug, n = f"{base}-{n}", n + 1
        self._slugs.add(slug)
        return slug

    def _load_countries(self, path: Path) -> None:
        for line in path.read_text("utf-8").splitlines():
            if line.startswith("#") or not line.strip():
                continue
            f = line.split("\t")
            code, iso3, name, population, gid = f[0], f[1], COUNTRY_NAMES.get(f[0], f[4]), f[7], f[16]
            if not gid:
                continue
            p = Place(int(gid), "country", name, name, self._slug(name), code, population=int(population or 0))
            self.countries[code] = self._add(p, name, f[4])
            self.country_codes[code] = self.country_codes[iso3] = code
        for alias, code in COUNTRY_ALIASES.items():
            self.names[alias].append((self.countries[code], True))

    def _load_regions(self) -> None:
        for slug, (rid, name, _) in REGIONS.items():
            self._slugs.add(slug)
            self._add(Place(rid, "region", name, name, slug, None), name)
        self.by_id[REMOTE_ID] = Place(REMOTE_ID, "region", "Remote", "Remote", "remote", None)
        self._slugs.add("remote")
        for alias, slug in REGION_ALIASES.items():
            place = self.by_id[REGIONS[slug][0]]
            if (place, True) not in self.names[alias]:
                self.names[alias].append((place, True))

    def _load_admin1(self, path: Path, population: dict[str, int]) -> None:
        for line in path.read_text("utf-8").splitlines():
            code, name, ascii_name, gid = line.split("\t")
            country, admin1 = code.split(".")
            if country not in self.countries:
                continue
            # 'sao-paulo-br' is the city; the state of the same name gets 'sao-paulo-region-br'
            same_name = country != "US" and (fold(ascii_name), country) in self._big_cities
            slug = self._slug(ascii_name, "region" if same_name else "", country)
            p = Place(int(gid), "admin1", name, ascii_name, slug, country, admin1,
                      parent_id=self.countries[country].id, population=population[code])  # fmt: skip
            self.admin1_by_code[country, admin1] = self._add(p, name, ascii_name)
            if country == "US":
                self.admin1_tokens[admin1].append(p)
        for country, codes in ADMIN1_CODES.items():
            for token, admin1 in codes.items():
                self.admin1_tokens[token].append(self.admin1_by_code[country, admin1])

    def _load_cities(self, all_cities: Path, big_cities: Path) -> None:
        alternates = {}
        for f in _rows(big_cities):  # other-language names only for places above 15,000 people
            alternates[int(f[0])] = [a for a in f[3].split(",") if _latin(a)]
        rows = sorted(_rows(all_cities), key=lambda f: -int(f[14] or 0))  # bigger cities get the short slugs
        for f in rows:
            country, gid = f[8], int(f[0])
            if country not in self.countries or f[7] in ("PPLH", "PPLQ", "PPLW"):  # abandoned places
                continue
            if f[7] == "PPLX" and country != "US":  # districts; in the US these are often towns (Culver City)
                continue
            state = self.admin1_by_code.get((country, f[10]))
            name = CITY_DISPLAY.get(gid, f[1])
            suffix = [f[10], country] if country == "US" else [country]
            p = Place(gid, "city", name, f[2], self._slug(CITY_DISPLAY.get(gid, f[2]), *suffix), country, f[10] or None,
                      parent_id=(state or self.countries[country]).id, lat=float(f[4]), lon=float(f[5]),
                      population=int(f[14] or 0), timezone=f[17] or None)  # fmt: skip
            self._add(p, f[1], f[2], name)
            if f[7] == "PPLX":
                self.needs_context.add(gid)
            exact = {fold(f[1]), fold(f[2])}
            for key in {fold(a) for a in alternates.get(gid, ())} - exact:
                if len(key) >= 4:
                    self.names[key].append((p, False))
        england = self.admin1_by_code["GB", "ENG"]
        for county in ENGLISH_COUNTIES:
            self.names[county].append((england, True))
        for alias, (country, ascii_name) in CITY_ALIASES.items():
            matches = [p for p, _ in self.names.get(fold(ascii_name), []) if p.kind == "city" and p.country == country]
            if not matches:
                raise ValueError(f"city alias {alias!r} matches nothing in GeoNames")
            best = max(matches, key=lambda p: p.population)
            self.aliases[alias] = best
            if (best, True) not in self.names[alias]:
                self.names[alias].append((best, True))


def _rows(path: Path):
    with path.open(encoding="utf-8", newline="") as fh:
        yield from csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)


def _latin(text: str) -> bool:
    return len(text) >= 4 and all(ord(c) < 0x250 for c in text)


def score(place: Place, exact: bool, hint: str | None) -> float:
    """How likely a bare name means this place: population, exact spelling, and the source's country."""
    return math.log10(place.population + 10) + (0.7 if exact else 0) + (2.5 if hint and place.country == hint else 0)


@lru_cache(maxsize=1)
def gazetteer() -> Gazetteer:
    """Building it takes ~15 s on a small machine, so the result is cached on disk until the code or data changes."""
    folder = settings().data_dir / "geonames"
    inputs = [Path(__file__), *sorted(folder.glob("*.txt"))]
    key = hashlib.sha256(repr([(p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in inputs]).encode()).hexdigest()
    cache = ROOT / ".local" / "cache" / "gazetteer.pickle"
    if cache.exists():
        with cache.open("rb") as fh:
            if pickle.load(fh) == key:
                return pickle.load(fh)
    gaz = Gazetteer(folder)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(f".{uuid4().hex}")  # not the process id: in containers every process can be number 1
    with tmp.open("wb") as fh:
        pickle.dump(key, fh)
        pickle.dump(gaz, fh, protocol=pickle.HIGHEST_PROTOCOL)
    tmp.replace(cache)
    return gaz
