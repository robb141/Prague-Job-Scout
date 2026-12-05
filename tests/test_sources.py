import json
from bs4 import BeautifulSoup

from findwork.config import AppConfig
from findwork.sources.company_pages import CompanyPagesSource
from findwork.sources.jenprace import JenPraceSource
from findwork.sources.nofluffjobs import NoFluffJobsSource


def make_config(**overrides) -> AppConfig:
    defaults = dict(
        roles=["DevOps engineer", "Python developer", "Data engineer"],
        include_unspecified_prague=True,
        max_pages_per_query=1,
        request_delay_seconds=0.0,
        sources={},
    )
    defaults.update(overrides)
    return AppConfig(**defaults)


def test_nofluffjobs_categories_cover_backend_and_data():
    source = NoFluffJobsSource()
    categories = source._categories_for_roles(["DevOps engineer", "Python developer", "Data engineer"])
    assert categories == ["backend", "data", "devops"]


def test_nofluffjobs_categories_default_to_devops():
    source = NoFluffJobsSource()
    assert source._categories_for_roles(["Accountant"]) == ["devops"]


def nfj_posting(**overrides) -> dict:
    posting = {
        "title": "DevOps/SRE Engineer",
        "name": "Ework Group",
        "url": "devops-sre-engineer-ework-group-remote",
        "fullyRemote": False,
        "posted": 1783685514457,
        "salary": {"from": 122100, "to": 150600, "currency": "CZK"},
        "technology": "Python",
        "tiles": {"values": [{"value": "K8s", "type": "requirement"}]},
        "location": {
            "places": [
                {"city": "Remote"},
                {"city": "Warsaw", "country": {"code": "POL", "name": "Poland"}},
                {"country": {"code": "POL", "name": "Poland"}},
            ]
        },
    }
    posting.update(overrides)
    return posting


def test_nofluffjobs_drops_polish_remote_postings():
    # The exact case reported: remote posting whose only offices are in Poland.
    job = NoFluffJobsSource()._parse_posting(nfj_posting(), make_config())
    assert job is None


def test_nofluffjobs_keeps_prague_postings():
    posting = nfj_posting(
        location={"places": [{"city": "Prague", "country": {"code": "CZE"}}, {"city": "Remote"}]},
    )
    job = NoFluffJobsSource()._parse_posting(posting, make_config())
    assert job is not None
    assert job.district_match == "Praha, district not specified"
    assert job.posted_date == "2026-07-10"
    assert "122 100" in job.summary
    assert job.url == "https://nofluffjobs.com/cz/job/devops-sre-engineer-ework-group-remote"


def test_nofluffjobs_czech_remote_becomes_remote():
    posting = nfj_posting(
        location={"places": [{"city": "Brno", "country": {"code": "CZE"}}, {"city": "Remote"}]},
    )
    job = NoFluffJobsSource()._parse_posting(posting, make_config())
    assert job is not None
    assert job.district_match == "Remote"
    assert job.location == "Brno / remote"


def test_nofluffjobs_czech_office_street_resolves_district():
    posting = nfj_posting(
        location={"places": [{"city": "Praha", "street": "Rohanské nábřeží, Karlín", "country": {"code": "CZE"}}]},
    )
    job = NoFluffJobsSource()._parse_posting(posting, make_config())
    assert job is not None
    assert job.district_match == "Praha 8"


def test_jenprace_dedupe_repeated():
    source = JenPraceSource()
    assert source._dedupe_repeated("Acme s.r.o. | Acme s.r.o.") == "Acme s.r.o."
    assert source._dedupe_repeated("Praha 8 Praha 8") == "Praha 8"
    assert source._dedupe_repeated("Praha 8") == "Praha 8"


def test_company_pages_respects_unspecified_prague_flag():
    html = """
    <div><a href="/jobs/devops">DevOps Engineer – Praha</a></div>
    """
    source = CompanyPagesSource()

    included = source._parse_page(html, "https://example.com", "Example", "", make_config())
    assert included[0].district_match == "Praha, district not specified"

    excluded = source._parse_page(
        html, "https://example.com", "Example", "", make_config(include_unspecified_prague=False)
    )
    assert excluded[0].district_match == ""


def test_company_pages_nearby_text_stops_before_whole_page():
    html = "<body><main>" + "x" * 500 + "<section><div><a href='/j'>DevOps</a></div></section></main></body>"
    soup = BeautifulSoup(html, "html.parser")
    link = soup.find("a")
    nearby = CompanyPagesSource()._nearby_text(link)
    assert "x" * 50 not in nearby
    assert "DevOps" in nearby


def nfj_page(raw_search: str, postings: list[dict], escaped: bool = False) -> str:
    state = {
        "a1": {"rawSearch": raw_search, "totalCount": len(postings), "postings": postings},
        "b2": {"rawSearch": "city=remote", "totalCount": 1, "postings": [nfj_posting(url="padding")]},
    }
    text = json.dumps(state)
    if escaped:
        text = text.replace('"', "&q;")
    return f'<html><script id="serverApp-state" type="application/json">{text}</script></html>'


def test_nofluffjobs_reads_only_the_matching_state_entry():
    source = NoFluffJobsSource()
    page = nfj_page("city=praha", [nfj_posting(url="prague-job")])
    assert [p["url"] for p in source._postings_from_state(page, "city=praha")] == ["prague-job"]
    assert source._postings_from_state(page, "city=brno") == []


def test_nofluffjobs_handles_escaped_state_and_missing_state():
    source = NoFluffJobsSource()
    page = nfj_page("city=praha", [nfj_posting(url="prague-job")], escaped=True)
    assert [p["url"] for p in source._postings_from_state(page, "city=praha")] == ["prague-job"]
    assert source._postings_from_state("<html></html>", "city=praha") == []


def test_nofluffjobs_listing_paths():
    source = NoFluffJobsSource()
    assert source._listing_path("city=praha") == "https://nofluffjobs.com/cz/praha"
    assert source._listing_path("city=remote category=devops") == "https://nofluffjobs.com/cz/remote/devops"


def jenprace_card(slug: str, title: str) -> str:
    return (
        f'<article data-cy="offer-slug-{slug}" id="{slug}">'
        f'<a data-cy="offer-link-label" href="/nabidka/{slug}/">{title}</a>'
        '<span data-cy="offer-ownership-company">Acme</span>'
        '<span data-cy="offer-locality">Praha 8</span></article>'
    )


def test_jenprace_browses_category_pages_until_they_repeat(monkeypatch):
    pages = {
        "https://www.jenprace.cz/nabidky/praha/informatika": jenprace_card("a", "DevOps Engineer")
        + jenprace_card("b", "Řidič"),
        "https://www.jenprace.cz/nabidky/praha/informatika?page=2": jenprace_card("c", "Senior Data Engineer"),
        # The site redirects past the last page, so page 3 repeats page 2.
        "https://www.jenprace.cz/nabidky/praha/informatika?page=3": jenprace_card("c", "Senior Data Engineer"),
    }
    requested = []

    class FakeResponse:
        def __init__(self, text):
            self.text = text

    source = JenPraceSource()

    def fake_get(url, *args, **kwargs):
        requested.append(url)
        return FakeResponse(pages[url])

    monkeypatch.setattr(source, "_get", fake_get)
    jobs = source.fetch(make_config())

    assert sorted((job.title, job.matched_query) for job in jobs) == [
        ("DevOps Engineer", "DevOps engineer"),
        ("Senior Data Engineer", "Data engineer"),
    ]
    assert len(requested) == 3
