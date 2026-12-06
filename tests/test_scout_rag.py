"""Phase 2: enrichment, duplicates, chunking, incremental indexing, semantic_search.

All offline: HashingEmbedder replaces OpenAI, InMemoryVectorStore replaces
pgvector, and a fake session replaces the network. The pgvector store has its
own integration test at the bottom, skipped unless a database is configured.
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
import requests

from scout.data.details import DetailCache, DetailRecord
from scout.data.repository import Job, JobRepository, duplicate_key
from scout.rag import index_matches
from scout.rag.chunking import approx_tokens, chunk_job, header, split_sections
from scout.rag.embeddings import HashingEmbedder
from scout.rag.enrich import enrich, extract_description, html_to_text
from scout.rag.indexer import sync_index
from scout.rag.retriever import Retriever
from scout.rag.store import InMemoryVectorStore
from scout.tools import build_registry

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

LONG_REQUIREMENTS = "\n".join(f"- requirement number {i} about Terraform and Kubernetes" for i in range(80))


def make_job(job_id="test:1", title="DevOps Engineer", company="Acme s.r.o.", description="", **overrides) -> Job:
    values = dict(
        id=job_id,
        source=job_id.split(":")[0],
        title=title,
        company=company,
        url=f"https://example.com/{job_id}",
        location="Praha",
        district="Praha 8",
        posted_date="",
        description=description,
        matched_query="DevOps",
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    values.update(overrides)
    return Job(**values)


def jobs_file(tmp_path, records):
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"version": 1, "jobs": records}), encoding="utf-8")
    return path


def record(job_id, title, company, url, summary="", last_seen=NOW):
    return {
        "id": job_id, "source": job_id.split(":")[0], "title": title, "company": company, "url": url,
        "location": "Praha", "district_match": "Praha 8", "summary": summary,
        "first_seen_at": NOW.isoformat(), "last_seen_at": last_seen.isoformat(),
    }


# --- duplicates ---------------------------------------------------------------------

def test_duplicate_key_ignores_case_diacritics_punctuation_and_legal_form():
    a = make_job(title="Python/DevSecOps Engineer – CI/CD", company="Adastra, s.r.o.")
    b = make_job(title="python devsecops engineer CI CD", company="ADASTRA")
    assert duplicate_key(a) == duplicate_key(b)
    assert duplicate_key(make_job(company="")) != duplicate_key(make_job("test:2", company=""))


def test_repository_groups_cross_board_duplicates(tmp_path):
    path = jobs_file(tmp_path, [
        record("linkedin:1", "Platform Engineer", "Acme a.s.", "https://linkedin/1"),
        record("startupjobs:9", "Platform Engineer", "Acme", "https://startupjobs/9", summary="Kubernetes, Go"),
        record("jobs.cz:5", "Data Engineer", "Other", "https://jobs.cz/5"),
    ])
    repo = JobRepository.load(path)

    active = {job.id: job for job in repo.active()}
    assert set(active) == {"startupjobs:9", "jobs.cz:5"}  # the one with a description wins
    assert active["startupjobs:9"].also_at == ("https://linkedin/1",)
    assert [job.id for job in repo.search(["platform"])] == ["startupjobs:9"]
    assert repo.get("linkedin:1") is not None  # still reachable by its own id


def test_full_descriptions_replace_snippets(tmp_path):
    path = jobs_file(tmp_path, [record("jobs.cz:5", "Data Engineer", "Other", "u", summary="short")])
    repo = JobRepository.load(path, {"jobs.cz:5": "Full text: Spark, Airflow, hybrid 3+2"})
    job = repo.get("jobs.cz:5")
    assert job.description_source == "page" and "Airflow" in job.description
    assert repo.search(["airflow"])  # keyword search sees the full text too


# --- extraction & enrichment --------------------------------------------------------

JSONLD_PAGE = """<html><head><script type="application/ld+json">
{"@context": "https://schema.org", "@graph": [{"@type": "WebSite"}, {"@type": "JobPosting",
 "title": "DevOps", "description": "<p>Požadujeme:</p><ul><li>Terraform</li><li>AKS</li></ul><p>%s</p>"}]}
</script></head><body><nav>menu</nav><main>ignored</main></body></html>""" % ("Nabízíme home office. " * 20)


def test_extract_prefers_jsonld_and_keeps_list_structure():
    text, method = extract_description(JSONLD_PAGE)
    assert method == "jsonld"
    assert "Požadujeme:\n\n- Terraform\n- AKS" in text


def test_extract_falls_back_to_main_text_without_navigation():
    page = f"<html><body><nav>Menu Login</nav><main><h2>Náplň práce</h2><p>{'Spravovat CI/CD. ' * 20}</p></main></body></html>"
    text, method = extract_description(page)
    assert method == "html" and "Spravovat CI/CD" in text and "Login" not in text
    assert extract_description("<html><body><p>Cookie consent</p></body></html>") == ("", "")


def test_html_to_text_paragraphs_and_list_items():
    assert html_to_text("<p>A</p><p>B<br>C</p>") == "A\n\nB\nC"
    assert html_to_text("<ul><li><p>Monitoring</p></li><li>Go</li></ul>") == "- Monitoring\n- Go"


class FakeResponse:
    def __init__(self, url, status=200, text=""):
        self.url, self.status_code, self.text = url, status, text

    @property
    def ok(self):
        return self.status_code < 400


class FakeSession:
    def __init__(self, pages):
        self.pages = pages  # url -> (status, text); robots.txt -> 404 unless given
        self.requested = []

    def get(self, url, timeout=None):
        self.requested.append(url)
        if url not in self.pages:
            if url.endswith("/robots.txt"):
                return FakeResponse(url, 404)
            raise requests.ConnectionError("no route")
        status, text = self.pages[url]
        return FakeResponse(url, status, text)


def test_enrich_fetches_caches_and_respects_blocks_and_robots(tmp_path):
    jobs = [
        make_job("startupjobs:1", url="https://www.startupjobs.cz/1"),
        make_job("jobs.cz:1", url="https://a.jobs.cz/pd/1"),
        make_job("jobs.cz:2", url="https://b.jobs.cz/pd/2"),  # same site: must not be requested after a 403
        make_job("cocuma:1", url="https://www.cocuma.cz/job/1"),
    ]
    session = FakeSession({
        "https://www.startupjobs.cz/1": (200, JSONLD_PAGE),
        "https://a.jobs.cz/pd/1": (403, "Access denied"),
        "https://www.cocuma.cz/robots.txt": (200, "User-agent: *\nDisallow: /job/"),
    })
    cache = DetailCache(tmp_path / "details")

    report = enrich(jobs, cache, session=session, sleep=lambda _: None, now=lambda: NOW)

    assert report.fetched == 1 and report.failed == {"blocked": 1, "robots": 1}
    assert "https://b.jobs.cz/pd/2" not in session.requested
    assert "https://www.cocuma.cz/job/1" not in session.requested
    assert cache.get("startupjobs:1").method == "jsonld"
    assert cache.get("jobs.cz:1").http_status == 403

    # Second run: successes and recent failures are cached, and the site that
    # blocked us is not asked again, even for a job it hasn't been asked about.
    session.requested.clear()
    report = enrich(jobs[:3], cache, session=session, sleep=lambda _: None, now=lambda: NOW)
    assert report.cached == 2 and session.requested == []


def test_failed_fetches_are_retried_later():
    blocked = DetailRecord("x", "u", "blocked", NOW.isoformat(), http_status=403)
    rate_limited = DetailRecord("x", "u", "blocked", NOW.isoformat(), http_status=429)
    assert blocked.is_fresh(NOW + timedelta(days=2))
    assert not blocked.is_fresh(NOW + timedelta(days=8))
    assert not rate_limited.is_fresh(NOW + timedelta(days=2))


# --- chunking -----------------------------------------------------------------------

def test_every_chunk_carries_the_job_header():
    job = make_job(description=f"Požadujeme:\n{LONG_REQUIREMENTS}\n\nNabízíme:\n- home office")
    chunks = chunk_job(job, max_tokens=200)
    assert len(chunks) > 1
    assert all(chunk.text.startswith("DevOps Engineer · Acme s.r.o. · Praha 8\n\n") for chunk in chunks)
    assert all(approx_tokens(chunk.text) <= 200 + 5 for chunk in chunks)
    assert [chunk.chunk_id for chunk in chunks][:2] == ["test:1#0", "test:1#1"]


def test_every_section_becomes_its_own_chunk():
    text = "O nás:\nJsme firma.\nPožadujeme:\n- Python\nNabízíme:\n- 5 týdnů dovolené"
    assert split_sections(text) == ["O nás:\nJsme firma.", "Požadujeme:\n- Python", "Nabízíme:\n- 5 týdnů dovolené"]
    assert [chunk.text.split("\n\n", 1)[1] for chunk in chunk_job(make_job(description=text))] == split_sections(text)


def test_listing_badges_are_not_embedded():
    (only,) = chunk_job(make_job(description="Odpověď do 2 týdnů Možnost občasné práce z domova"))
    assert only.text.endswith("\n\nMožnost občasné práce z domova")
    (header_only,) = chunk_job(make_job(description="Odpověď do 2 týdnů"))
    assert header_only.text == header(make_job())


def test_index_from_another_model_is_detected(tmp_path):
    repo = JobRepository([make_job(description="Terraform and Kubernetes")])
    embedder, store = HashingEmbedder(), InMemoryVectorStore()
    assert not index_matches(repo, embedder.model, store)  # empty index
    sync_index(repo.active(), embedder, store)
    assert index_matches(repo, embedder.model, store)
    assert not index_matches(repo, "another-model", store)


def test_jobs_with_many_matching_chunks_do_not_crowd_out_others():
    sections = "\n".join(f"Section {i}:\n- kubernetes" for i in range(15))
    jobs = [make_job(f"test:{i}", title=f"Job {i}", company=f"Company {i}", description=sections) for i in range(5)]
    repo, embedder, store = JobRepository(jobs), HashingEmbedder(), InMemoryVectorStore()
    sync_index(repo.active(), embedder, store)
    assert len(Retriever(embedder, store, repo, min_score=0.0).search("kubernetes", 5).hits) == 5


def test_job_without_description_still_gets_a_title_chunk():
    chunks = chunk_job(make_job(description="", district="Praha, district not specified", location="PostalAddress Praha"))
    assert [chunk.text for chunk in chunks] == ["DevOps Engineer · Acme s.r.o. · Praha"]


def test_header_and_hash_change_with_model():
    chunk = chunk_job(make_job(description="x"))[0]
    assert header(make_job()) == "DevOps Engineer · Acme s.r.o. · Praha 8"
    assert chunk.content_hash("model-a") != chunk.content_hash("model-b")


# --- incremental indexing -----------------------------------------------------------

def test_sync_index_embeds_only_what_changed():
    embedder, store = HashingEmbedder(), InMemoryVectorStore()
    jobs = [make_job("a:1", description="Terraform AKS"), make_job("a:2", title="Data Engineer", description="Spark")]

    first = sync_index(jobs, embedder, store)
    assert (first.embedded, first.unchanged, first.deleted) == (2, 0, 0)

    again = sync_index(jobs, embedder, store)
    assert (again.embedded, again.unchanged, again.deleted) == (0, 2, 0)
    assert again.embedding_tokens == 0

    changed = [make_job("a:1", description="Terraform AKS and Bicep")]  # a:2 disappeared
    third = sync_index(changed, embedder, store)
    assert (third.embedded, third.unchanged, third.deleted) == (1, 0, 1)
    assert set(store.index_state()) == {"a:1#0"}


# --- retrieval & tool ---------------------------------------------------------------

@pytest.fixture
def semantic_setup(tmp_path):
    path = jobs_file(tmp_path, [
        record("s:1", "DevOps Engineer", "Acme", "https://s/1"),
        record("s:2", "Data Engineer", "Beta", "https://s/2"),
        record("s:old", "DevOps Lead", "Gamma", "https://s/old", last_seen=NOW - timedelta(days=9)),
    ])
    repo = JobRepository.load(path, {
        "s:1": "Požadujeme:\n- GitLab CI pipelines\n- Terraform",
        "s:2": "Požadujeme:\n- Spark\n- Airflow",
        "s:old": "GitLab CI pipelines Terraform",
    })
    embedder, store = HashingEmbedder(), InMemoryVectorStore()
    # Index everything, including the inactive job, to prove the retriever filters it out.
    sync_index([repo.get(job_id) for job_id in ("s:1", "s:2", "s:old")], embedder, store)
    return repo, Retriever(embedder, store, repo, min_score=0.3), tmp_path


def test_semantic_search_returns_active_jobs_with_evidence(semantic_setup):
    repo, retriever, tmp_path = semantic_setup
    registry = build_registry(repo, tmp_path / "cv.md", retriever)
    tool = registry.get("semantic_search")

    result = tool.fn(tool.args_model.model_validate({"query": "GitLab CI pipelines and Terraform"}))

    assert [hit.id for hit in result.results] == ["s:1"]
    assert "GitLab CI" in result.results[0].evidence
    assert result.results[0].description_source == "page"
    assert result.results[0].score > 0.3


def test_semantic_search_says_when_nothing_is_relevant(semantic_setup):
    repo, retriever, tmp_path = semantic_setup
    tool = build_registry(repo, tmp_path / "cv.md", retriever).get("semantic_search")

    result = tool.fn(tool.args_model.model_validate({"query": "company car and dog friendly office"}))

    assert result.results == []
    assert "Nothing relevant" in result.note


def test_semantic_tool_only_registered_with_a_retriever(semantic_setup):
    repo, retriever, tmp_path = semantic_setup
    assert "semantic_search" not in build_registry(repo, tmp_path / "cv.md").names()
    assert build_registry(repo, tmp_path / "cv.md", retriever).names()[0] == "semantic_search"


# --- pgvector integration (needs a running database) --------------------------------

@pytest.mark.skipif(not os.environ.get("SCOUT_TEST_DATABASE_URL"), reason="set SCOUT_TEST_DATABASE_URL to run")
def test_pgvector_store_round_trip():
    from scout.rag.store import PgVectorStore

    embedder = HashingEmbedder(dimensions=64)
    store = PgVectorStore(os.environ["SCOUT_TEST_DATABASE_URL"], 64, table="test_job_chunks")
    try:
        store.delete(list(store.index_state()))
        jobs = [make_job("p:1", description="GitLab CI Terraform"), make_job("p:2", title="Chef", description="kitchen")]
        assert sync_index(jobs, embedder, store).embedded == 2
        assert sync_index(jobs, embedder, store).embedded == 0

        hits = store.search(embedder.embed(["GitLab CI Terraform DevOps"])[0], limit=2)
        assert hits[0].job_id == "p:1" and hits[0].score > hits[1].score

        sync_index(jobs[:1], embedder, store)
        assert set(store.index_state()) == {"p:1#0"}

        # More than hnsw.ef_search's default of 40, through the index.
        many = [make_job(f"p:{i}", title=f"Job {i}", company=f"Company {i}") for i in range(150)]
        sync_index(many, embedder, store)
        store._conn.execute("SET enable_seqscan = off")
        assert len(store.search(embedder.embed(["Job"])[0], limit=100)) == 100
    finally:
        store._conn.execute("DROP TABLE IF EXISTS test_job_chunks")
        store.close()


def test_semantic_search_infrastructure_errors_become_tool_errors(semantic_setup):
    import httpx
    import openai

    from scout.tools import ToolError

    repo, retriever, tmp_path = semantic_setup

    def out_of_credits(texts):
        request = httpx.Request("POST", "https://api.openai.com/v1/embeddings")
        raise openai.RateLimitError("no credits", response=httpx.Response(429, request=request), body=None)

    retriever.embedder.embed = out_of_credits
    tool = build_registry(repo, tmp_path / "cv.md", retriever).get("semantic_search")
    with pytest.raises(ToolError, match="search_jobs"):
        tool.fn(tool.args_model.model_validate({"query": "GitLab CI"}))
