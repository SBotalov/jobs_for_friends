import pytest

from app.ingestion.models import RawLocation
from app.normalize.location import resolve_locations, resolve_one


def places(text, **kw):
    return [r.place.slug if r.place else None for r in resolve_locations([RawLocation(text=text, **kw)]).places]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("San Francisco, CA", ["san-francisco-ca-us"]),
        ("Seattle, SF, NYC", ["seattle-wa-us", "san-francisco-ca-us", "new-york-ny-us"]),
        ("New York, New York, United States", ["new-york-ny-us"]),
        ("Cambridge, MA USA", ["cambridge-ma-us"]),
        ("Vancouver, CA", ["vancouver-ca"]),  # Canada here, not California
        ("Paris, Texas", ["paris-tx-us"]),
        ("California - Palo Alto", ["palo-alto-ca-us"]),
        ("US-CA-San Francisco", ["san-francisco-ca-us"]),
        ("US > Arizona > Phoenix", ["phoenix-az-us"]),
        ("Portland, OR", ["portland-or-us"]),  # Oregon, not "or"
        ("London OR Dublin", ["london-gb", "dublin-ie"]),
        ("Carmel, IN", ["carmel-in-us"]),
        ("Mobile, AL", ["mobile-al-us"]),
        ("New York, Rome", ["new-york-ny-us", "rome-it"]),  # not Rome in New York State
        ("Springfield, VT 05156 | 43.300 | -72.478", ["springfield-vt-us"]),
        ("München, Deutschland", ["munich-de"]),
        ("Bosnia and Herzegovina", ["bosnia-and-herzegovina"]),
        ("Winston-Salem, NC", ["winston-salem-nc-us"]),
        ("San Francisco Bay Area", ["san-francisco-ca-us"]),
        ("Ontario", ["ontario-ca"]),  # the province, not the city in California
        ("Dubai, United Arab Emirates", ["dubai-ae"]),
        ("Lisbon", ["lisbon-pt"]),
        ("Mumbai, MH", ["mumbai-in"]),  # Maharashtra, not the Marshall Islands
        ("Cape Town, SA", ["cape-town-za"]),
        ("Curitiba, PR", ["curitiba-br"]),
        ("Nairobi, US", ["nairobi-ke", "united-states"]),
        ("Lille, Nord, France", ["lille-fr"]),
        ("Pembroke, MA", ["massachusetts-us"]),  # not Pembroke in Malta
        ("US - Eastern - Remote", ["united-states"]),  # not Eastern in Ghana
        ("Santa Clara", ["santa-clara-ca-us"]),
        ("Bothell, WA", ["bothell-wa-us"]),
        ("Manchester (Wythenshawe)", ["manchester-gb"]),
        ("Read AI - Seattle HQ", ["seattle-wa-us"]),
        ("New York, California, Texas", ["new-york-ny-us", "california-us", "texas-us"]),
        ("Salt Point, NY", ["new-york-us"]),  # a town we don't know, so the state and not New York City
        ("LATAM (Remote), US (Remote)", ["latam", "united-states"]),
        ("Hampshire", ["england-gb"]),  # not Hampshire, Illinois
        ("Hampshire, IL", ["hampshire-il-us"]),
        ("Portugal - Lisbon", ["lisbon-pt"]),
        ("Cuneo, CN, Italy", ["cuneo-it"]),  # CN is the province here, not China
        ("Remote-Friendly, United States", ["united-states"]),  # not Friendly, Maryland
        ("Berlin, Munich, Germany", ["berlin-de", "munich-de"]),
        ("Toronto, ON, CA", ["toronto-ca"]),
    ],
)  # fmt: skip
def test_resolves(text, expected):
    assert places(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Georgia",
        "WA 98101",
        "CA",
        "DE",
        "Remote - CA",
        "Statistician Network",
        "Waterloo Academy",
        "Brest",
        "Cambridge",
        "Punjab",
        "Remote in Eastern Time Zone",
        "Seafire Resort & Spa",
    ],
)
def test_unclear_text_is_not_guessed(text):
    result = resolve_locations([RawLocation(text=text)])
    assert result.unresolved and [r.place for r in result.places] == [None]


def test_country_hint_settles_ambiguous_names():
    assert places("Georgia", country="GE") == ["georgia"]
    assert places("Georgia", country="US") == ["georgia-us"]


@pytest.mark.parametrize(
    "text", ["Remote", "N/A", "4 Locations", "Hybrid", "Multiple Locations", "Remote-Friendly (Travel-Required)", "Fully Remote"]
)
def test_text_without_a_place_is_not_an_error(text):
    result = resolve_locations([RawLocation(text=text)])
    assert not result.places and not result.unresolved


@pytest.mark.parametrize(
    "text, workplace, scope",
    [
        ("US-Remote", "remote", ["US"]),
        ("Remote - European Union", "remote", ["eu"]),
        ("Remote - Anywhere", "remote", ["WORLD"]),
        ("Remote, Canada; Remote, US", "remote", ["CA", "US"]),
        ("New York, NY or Remote", "remote", []),  # where you may work from isn't stated
        ("Hybrid - Berlin", "hybrid", []),
        ("London", None, []),
    ],
)  # fmt: skip
def test_workplace_and_scope(text, workplace, scope):
    result = resolve_locations([RawLocation(text=text)])
    assert (result.workplace, result.remote_scope) == (workplace, scope)


def test_structured_address_is_the_fallback():
    assert places("Our HQ", fallback="Berlin, Berlin, Germany") == ["berlin-de"]


def test_every_inhabited_country_is_in_exactly_one_area():
    from app.normalize.gazetteer import AFRICA, APAC, EUROPE, LATAM, MENA, NORTH_AMERICA, gazetteer

    areas = [*NORTH_AMERICA, *LATAM, *EUROPE, *MENA, *AFRICA, *APAC]
    assert len(areas) == len(set(areas))
    assert set(gazetteer().countries) - set(areas) == {"AQ", "BV", "GS", "HM", "TF"}  # nobody lives there
    assert set(areas) <= set(gazetteer().countries)


@pytest.mark.parametrize(
    "text, zones",
    [
        ("Berlin", ["emea", "europe"]), ("Dubai", ["emea", "mena"]), ("Cairo, Egypt", ["emea", "mena"]),
        ("Lagos, Nigeria", ["emea", "sub-saharan-africa"]), ("Bengaluru", ["apac"]), ("Sydney", ["apac"]),
        ("Mexico City", ["latam"]), ("Toronto, ON", ["north-america"]), ("DACH", ["emea", "europe"]),
        ("EMEA", ["emea", "europe", "mena", "sub-saharan-africa"]), ("Americas", ["north-america", "latam"]),
        ("Middle East", ["emea", "mena"]), ("MENA", ["emea", "mena"]),
    ],
)  # fmt: skip
def test_geo_zones(text, zones):
    from app.normalize.gazetteer import zones_of

    assert zones_of(resolve_one(text)) == zones


def test_labels_resolve_to_themselves():
    """The place box shows a label, and submitting it unchanged must mean the same place."""
    for text in (
        "Berlin",
        "Cambridge",
        "New York",
        "Toronto",
        "United States",
        "California",
        "European Union",
        "Cologne",
        "Worldwide",
    ):
        place = resolve_one(text)
        assert resolve_one(place.label) == place, text
