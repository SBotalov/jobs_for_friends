import pytest

from app.ingestion.adapters import ADAPTERS
from app.normalize.job import normalize
from app.normalize.title import employment_types, normalize_title, seniority, title_workplace
from tests.conftest import RATES, fixture, job


@pytest.mark.parametrize(
    "title, level",
    [
        ("Senior Backend Engineer (m/w/d)", "senior"), ("Sr. Product Manager", "senior"), ("Staff Software Engineer", "staff"),
        ("Staff Accountant", "unknown"), ("Senior Staff Engineer", "staff"), ("Chief of Staff", "unknown"),
        ("Chief Financial Officer", "executive"), ("Sponsorship Analyst at CFO Insights", "unknown"),
        ("Executive Assistant to the CEO", "unknown"), ("Account Executive", "unknown"), ("Account Executive, Mid-Market", "unknown"),
        ("Vice President, Sales", "vp"), ("Head of Talent", "director"), ("Head Chef", "unknown"), ("Art Director", "unknown"),
        ("Engineering Manager", "manager"), ("Manager, Sales Development", "manager"), ("Product Manager", "unknown"),
        ("Senior Account Manager", "senior"), ("Senior Manager, Product Design", "manager"), ("Tech Lead, Android", "lead"),
        ("Lead Generation Specialist", "unknown"), ("Software Engineering Intern - Summer 2027", "intern"),
        ("Internal Auditor", "unknown"), ("International Sales Associate", "unknown"), ("Senior Living Nurse", "unknown"),
        ("Software Engineer, New Grad", "entry"), ("Junior Designer", "junior"), ("Software Engineer", "unknown"),
        ("Praktikant Marketing (m/w/d)", "intern"), ("Data Engineer (Mid-level)", "mid"), ("Principal Scientist", "principal"),
    ],
)  # fmt: skip
def test_seniority(title, level):
    assert seniority(title) == level


def test_grouping_title():
    berlin = {2950159}
    forms = [
        "Senior Backend Engineer (m/w/d)",
        "Sr. Backend Engineer - Berlin",
        "Senior Back-end Engineer (Remote)",
        "Senior Backend Engineer [JR12345]",
    ]
    assert {normalize_title(t, seniority(t), berlin) for t in forms} == {"backend engineer"}
    # A region or team in the title stays, so these keep separate cards
    assert normalize_title("Account Executive, DACH", "unknown", berlin) != normalize_title(
        "Account Executive, Nordics", "unknown", berlin
    )
    assert normalize_title("Engineer - Munich", "unknown", berlin) == "engineer munich"


def test_workplace_needs_its_own_part_of_the_title():
    assert title_workplace("Designer (Remote)") == "remote"
    assert title_workplace("Designer - Hybrid") == "hybrid"
    assert title_workplace("Remote Sensing Engineer") is None
    assert title_workplace("Remote Support Technician") is None


def test_employment_type():
    assert employment_types("Nurse", "FullTime") == ["full_time"]
    assert employment_types("Verkäufer Teilzeit", None) == ["part_time"]
    assert employment_types("Contracts Lawyer", None) == []
    assert employment_types("Event Volunteer", None) == ["volunteer"]


@pytest.mark.parametrize("source", ["greenhouse", "lever", "ashby"])
def test_adapters_read_real_responses(source):
    listing = ADAPTERS[source].parse(fixture(source))
    assert listing.complete and listing.items and not listing.failures
    for j in listing.items:
        assert j.title and j.source_url.startswith("https://") and j.posted_at and j.locations
    normalized = [normalize(j, RATES) for j in listing.items]
    assert all(n.title_normalized for n in normalized)
    assert any(r.place for n in normalized for r in n.locations)


def test_lever_boards_on_the_eu_server_are_read_there():
    lever = ADAPTERS["lever"]
    assert lever.listing_url("eu:xentral") == "https://api.eu.lever.co/v0/postings/xentral?mode=json"
    assert lever.board_page("eu:xentral") == "https://jobs.eu.lever.co/xentral"
    assert lever.listing_url("palantir") == "https://api.lever.co/v0/postings/palantir?mode=json"
    assert lever.board_page("palantir") == "https://jobs.lever.co/palantir"


def test_ashby_jobs_fall_back_to_the_view_their_embed_loads():
    assert ADAPTERS["ashby"].fallback_link("posthog") == "https://jobs.ashbyhq.com/posthog/{id}?embed=js"


def test_ashby_pay_is_base_salary_only():
    n = normalize(ADAPTERS["ashby"].parse(fixture("ashby")).items[0], RATES)
    assert n.salaries and all(s.stated.period == "year" for s in n.salaries)
    assert not any("OTE" in (s.stated.raw or "") for s in n.salaries)


def _texts(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _texts(v)
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v)
    elif isinstance(value, str):
        yield value


@pytest.mark.parametrize(
    "source, field", [("greenhouse", "content"), ("lever", "descriptionPlain"), ("ashby", "descriptionHtml")]
)
def test_descriptions_never_survive(source, field):
    """ADR-0015: neither the known description fields nor any other long text."""
    payload = fixture(source)
    rows = payload if isinstance(payload, list) else payload["jobs"]
    rows[0][field] = "<p>We are looking for</p>"
    rows[0]["someNewField"] = "long text " * 100
    stripped = ADAPTERS[source].strip(payload)
    assert "We are looking for" not in str(stripped)
    assert max(len(t) for t in _texts(stripped) if not t.startswith("https://")) <= 300


def test_one_bad_job_makes_the_list_incomplete():
    payload = fixture("greenhouse")
    payload["jobs"][0]["absolute_url"] = None
    listing = ADAPTERS["greenhouse"].parse(payload)
    assert len(listing.items) == 5 and len(listing.failures) == 1 and not listing.complete


def test_location_is_remote_when_no_place_is_named():
    def one(text, title="Nurse"):
        n = normalize(job("1", title, text), RATES)
        return [r.place.slug if r.place else r.raw for r in n.locations], n.workplace, "remote_assumed" in n.quality_flags

    assert one("Remote") == (["remote"], "remote", False)
    assert one("Distributed") == (["remote"], "remote", False)
    assert one("Remote - US") == (["united-states"], "remote", False)
    assert one("N/A") == one("") == (["remote"], "remote", True)  # nothing stated: assumed, and flagged
    assert one("Hybrid") == ([], "hybrid", False)  # the source says it isn't remote
    assert one("In-Office") == ([], "onsite", False)
    assert one("New York Privy HQ") == (["New York Privy HQ"], "unknown", False)  # a place we can't read is still a place


def test_unbelievable_pay_is_dropped():
    from app.ingestion.models import RawSalary

    def pay(low, high, period="year", currency="USD"):
        return normalize(
            job("1", salary=[RawSalary(currency=currency, period=period, min_amount=low, max_amount=high)]), RATES
        ).salaries

    assert pay(50, 60, "hour")[0].max_usd_year == 124_800
    assert pay(80_000, 100_000, currency="EUR")[0].min_usd_year == 85_864
    assert pay(1, 2) == [] and pay(100_000, 90_000) == [] and pay(100_000, 120_000, "hour") == []
