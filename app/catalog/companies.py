import re

from psycopg import AsyncConnection

from app.normalize.gazetteer import fold

AGENCY = re.compile(r"\b(staffing|recruitment|recruiting|recruiters?|zeitarbeit|personaldienstleistung|int[ée]rim)\b", re.I)

# Boards for staff referrals, internal moves and testing can be read by anyone, but aren't meant for outsiders.
# Boards that feed LinkedIn or Indeed repeat jobs from the company's main board. "Talent communities" have no real openings.
INTERNAL_KEY = re.compile(
    r"(referrals?(useonly)?|internal|sandbox|employeeopenings|privateroles|talent-?(community|communities|pool))$|^internaljobs",
    re.I,
)
INTERNAL_NAME = re.compile(r"\b(internal|referrals?|sandbox|private roles|linkedin|indeed|third-party)\b", re.I)

# Employers in a feed come without any selection, and Workable has many agencies. Names and sites that say so are left
# out. "Yorkshire", "Car Hire" and "Acme Careers" must not count.
AGENCY_NAME = re.compile(
    r"\b(talents?|(?<!car )(?<!van )(?<!tool )(?<!plant )hire|hiring|headhunt\w*|(?<!ministry of )manpower|"
    r"outsourcing|executive search|job|"
    r"job ?board|hr (solutions|services|consulting|consultancy)|human resources|placements?)\b|^jobs\b",
    re.I,
)
AGENCY_SITE = re.compile(r"staffing|recruit|headhunt|manpower|talent|(?<!s)hire|jobs", re.I)
# Also left out here: sites that seem to post mostly for other employers, or that aren't regular jobs. That's an impression
# from their listings, not a judgement; change the list as you like.
AGENCY_SITES = frozenset(
    "aliprofessional.it apexfocusgroup.com aptresources.ae aureolglobalconnections.com avomind.com blueunitedsourcing.com "
    "carrierikonassociates.com cmslexington.com continuumresource.net esseltek.com fuku.ai gothamenterprisesltd.com "
    "greenberg-larraby.com huzzle.com kreyco.com laborup.com mandynamic.gr mediix.com.au mullerssolutions.com nogigiddy.com "
    "pavago.co promedhs.com solutionsft.com symicorgroup.com tehora.ca two95intl.com weekday.works workana.com "
    "xcellinkgroup.com".split()
)
NO_NAME = re.compile(
    r"^\W*((my |the )?(company|client|employer)( name)?|confidential.*|test( company)?|demo( company)?)?\W*$", re.I
)


def unwanted_employer(name: str, website: str) -> str | None:
    """Why an employer from a feed isn't listed, or None. The verdict can be wrong; it goes by names."""
    host = re.sub(r"^(https?://)?(www\.)?", "", website.strip().lower()).split("/")[0]
    if NO_NAME.match(name):
        return "no company name"
    if host in AGENCY_SITES or AGENCY.search(name) or AGENCY_NAME.search(name) or AGENCY_SITE.search(_site_name(host)):
        return "a staffing agency"
    return "an internal or test board" if looks_internal("", name) else None


def _site_name(host: str) -> str:
    """'careers.acme.co.uk' -> 'acme'. A company's own 'jobs.' or 'talent.' address says nothing about the company."""
    parts = [p for p in host.split(".") if p]
    while len(parts) > 2 and len(parts[-2]) <= 3 and len(parts[-1]) == 2:  # co.uk, com.au
        parts = parts[:-2] + [parts[-1]]
    return parts[-2] if len(parts) > 1 else host


def looks_internal(key: str, name: str | None) -> bool:
    return bool(INTERNAL_KEY.search(key) or INTERNAL_NAME.search(name or ""))


async def free_slug(conn: AsyncConnection, name: str, company_id: int | None = None) -> str:
    base = slug = fold(name).replace(" ", "-").replace("_", "-")[:80] or "company"
    n = 2
    while await (await conn.execute(
        "SELECT 1 FROM company WHERE slug = %s AND id IS DISTINCT FROM %s", (slug, company_id)
    )).fetchone():  # fmt: skip
        slug, n = f"{base}-{n}", n + 1
    return slug
