import asyncio
import ipaddress
import os
import re
import socket
from urllib.parse import urljoin, urlparse, quote

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field

APP_VERSION = "2.0.0"
USER_AGENT = "JournalIssueDownloader/2.0 (open-access discovery; contact configured by operator)"
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 35 * 1024 * 1024
MAX_ARTICLES = 150

app = FastAPI(
    title="Journal Issue Downloader API",
    version=APP_VERSION,
    description="Metadata discovery and legal open-access PDF resolver for journal issues."
)

origins = [x.strip() for x in os.getenv(
    "ALLOWED_ORIGINS", "https://ibblibrary.site.je,https://www.ibblibrary.site.je"
).split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

class AnalyzeRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    journal_title: str | None = Field(default=None, max_length=300)
    volume: str | None = Field(default=None, max_length=40)
    issue: str | None = Field(default=None, max_length=40)
    contact_email: str | None = Field(default=None, max_length=254)

def validate_url(url: str) -> str:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HTTPException(400, "Only valid public http/https URLs are accepted.")
    if p.username or p.password:
        raise HTTPException(400, "URLs containing embedded credentials are not accepted.")
    host = p.hostname.lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise HTTPException(400, "Local network URLs are not allowed.")
    try:
        addresses = {x[4][0] for x in socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80))}
        if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
            raise HTTPException(400, "Private or non-public network addresses are not allowed.")
    except socket.gaierror:
        raise HTTPException(400, "The host name could not be resolved.")
    return url

async def safe_get(url: str, *, params=None, headers=None, max_bytes=MAX_PAGE_BYTES, timeout=25):
    current = validate_url(url)
    request_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        request_headers.update(headers)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, headers=request_headers) as client:
        for _ in range(6):
            validate_url(current)
            response = await client.get(current, params=params if current == url else None)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise HTTPException(502, "Remote server returned an invalid redirect.")
                current = urljoin(current, location)
                params = None
                continue
            if response.status_code >= 400:
                raise HTTPException(502, f"Remote source returned HTTP {response.status_code}.")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise HTTPException(413, "The remote file is larger than this service's download limit.")
            return bytes(data), response.headers.get("content-type", ""), current
    raise HTTPException(502, "Too many redirects from the remote source.")

def normalize_doi(value: str | None) -> str | None:
    if not value:
        return None
    value = re.sub(r"^https?://(dx\.)?doi\.org/", "", value.strip(), flags=re.I)
    value = value.replace("doi:", "").strip()
    m = re.search(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", value, re.I)
    return m.group(0).rstrip(".,;") if m else None

def author_names(authors):
    names = []
    for a in (authors or [])[:12]:
        if a.get("name"):
            names.append(a["name"])
        else:
            n = " ".join(x for x in [a.get("given"), a.get("family")] if x)
            if n:
                names.append(n)
    return names

def crossref_article(item):
    doi = normalize_doi(item.get("DOI"))
    titles = item.get("title") or []
    container = item.get("container-title") or []
    date = item.get("published-print") or item.get("published-online") or item.get("published") or {}
    parts = date.get("date-parts") or [[]]
    year = parts[0][0] if parts and parts[0] else None
    links = item.get("link") or []
    return {
        "title": titles[0] if titles else "Untitled article",
        "authors": author_names(item.get("author")),
        "doi": doi,
        "year": year,
        "journal": container[0] if container else None,
        "volume": item.get("volume"),
        "issue": item.get("issue"),
        "landing_url": item.get("URL") or (f"https://doi.org/{doi}" if doi else None),
        "oa_pdf_url": None,
        "oa_source": None,
        "license": None,
        "metadata_source": "Crossref",
        "crossref_links": [x.get("URL") for x in links if x.get("URL")]
    }

def same_number(a, b):
    return str(a or "").strip().lstrip("0") == str(b or "").strip().lstrip("0")

async def crossref_issue(journal_title: str, volume: str | None, issue: str | None, email: str | None):
    params = {
        "filter": f"container-title:{journal_title}",
        "rows": 1000,
        "select": "DOI,title,author,volume,issue,published,published-print,published-online,container-title,URL,link,license,type",
    }
    if email:
        params["mailto"] = email
    try:
        raw, _, _ = await safe_get("https://api.crossref.org/works", params=params,
            headers={"Accept": "application/json"}, max_bytes=12 * 1024 * 1024)
        message = __import__("json").loads(raw).get("message", {})
        items = message.get("items", [])
    except Exception:
        return []
    out = []
    for item in items:
        if item.get("type") not in (None, "journal-article", "journal-issue"):
            continue
        if volume and not same_number(item.get("volume"), volume):
            continue
        if issue and not same_number(item.get("issue"), issue):
            continue
        out.append(crossref_article(item))
        if len(out) >= MAX_ARTICLES:
            break
    return out

async def crossref_doi(doi: str, email: str | None):
    url = "https://api.crossref.org/works/" + quote(doi, safe="/")
    params = {"mailto": email} if email else None
    try:
        raw, _, _ = await safe_get(url, params=params, headers={"Accept": "application/json"}, max_bytes=2*1024*1024)
        item = __import__("json").loads(raw).get("message", {})
        return crossref_article(item)
    except Exception:
        return None

async def openalex_oa(doi: str, email: str | None):
    # OpenAlex is used as the OA-location discovery source; it does not bypass access controls.
    url = "https://api.openalex.org/works/https://doi.org/" + quote(doi, safe="/")
    params = {"mailto": email} if email else None
    try:
        raw, _, _ = await safe_get(url, params=params, headers={"Accept": "application/json"}, max_bytes=3*1024*1024)
        data = __import__("json").loads(raw)
        locations = data.get("locations") or []
        ordered = [data.get("best_oa_location")] + locations
        for loc in ordered:
            if not loc or not loc.get("is_oa"):
                continue
            pdf = loc.get("pdf_url")
            if pdf:
                return {"oa_pdf_url": pdf, "oa_source": "OpenAlex", "license": loc.get("license")}
    except Exception:
        pass
    return None

async def unpaywall_oa(doi: str, email: str | None):
    email = email or os.getenv("UNPAYWALL_EMAIL")
    if not email:
        return None
    url = "https://api.unpaywall.org/v2/" + quote(doi, safe="/")
    try:
        raw, _, _ = await safe_get(url, params={"email": email},
            headers={"Accept": "application/json"}, max_bytes=2*1024*1024)
        data = __import__("json").loads(raw)
        if data.get("is_oa"):
            loc = data.get("best_oa_location") or {}
            pdf = loc.get("url_for_pdf")
            if not pdf:
                for item in data.get("oa_locations") or []:
                    if item.get("url_for_pdf"):
                        pdf = item["url_for_pdf"]
                        loc = item
                        break
            if pdf:
                return {"oa_pdf_url": pdf, "oa_source": "Unpaywall", "license": loc.get("license")}
    except Exception:
        pass
    return None

async def enrich_oa(article, email):
    doi = article.get("doi")
    if not doi:
        return article
    result = await openalex_oa(doi, email)
    if not result:
        result = await unpaywall_oa(doi, email)
    if result:
        article.update(result)
    return article

def html_metadata(html: str, page_url: str):
    soup = BeautifulSoup(html, "html.parser")
    meta = {}
    for tag in soup.find_all("meta"):
        key = (tag.get("name") or tag.get("property") or "").lower()
        val = tag.get("content")
        if key and val:
            meta[key] = val.strip()
    title = meta.get("citation_journal_title") or meta.get("dc.source") or ""
    volume = meta.get("citation_volume") or ""
    issue = meta.get("citation_issue") or ""
    dois = set()
    for key in ("citation_doi", "dc.identifier"):
        d = normalize_doi(meta.get(key))
        if d:
            dois.add(d)
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"])
        d = normalize_doi(href) or normalize_doi(a.get_text(" ", strip=True))
        if d:
            dois.add(d)
        if len(dois) >= MAX_ARTICLES:
            break
    # ACS issue URL pattern /issue/volume/issue and its journal code.
    parsed = urlparse(page_url)
    m = re.search(r"/issue/(\d+)/(\d+)", parsed.path)
    if m:
        volume = volume or m.group(1)
        issue = issue or m.group(2)
    if not title and "abmcb8" in parsed.path.lower():
        title = "ACS Bio & Med Chem Au"
    return soup, title, volume, issue, sorted(dois)

@app.get("/")
async def root():
    return {"service": "Journal Issue Downloader API", "version": APP_VERSION, "health": "/health", "docs": "/docs"}

@app.get("/health")
async def health():
    return {"ok": True, "service": "journal-downloader-api", "version": APP_VERSION}

@app.post("/api/analyze")
async def analyze(payload: AnalyzeRequest):
    issue_url = validate_url(payload.url)
    journal_title = (payload.journal_title or "").strip() or None
    volume = (payload.volume or "").strip() or None
    issue = (payload.issue or "").strip() or None
    email = (payload.contact_email or "").strip() or os.getenv("CROSSREF_MAILTO") or None
    page_error = None
    doi_list = []
    try:
        raw, content_type, final_url = await safe_get(issue_url, max_bytes=MAX_PAGE_BYTES)
        if "html" not in content_type.lower() and b"<html" not in raw[:1000].lower():
            raise HTTPException(415, "The supplied URL did not return an HTML issue page.")
        soup, detected_title, detected_volume, detected_issue, doi_list = html_metadata(raw.decode("utf-8", "replace"), final_url)
        journal_title = journal_title or detected_title or None
        volume = volume or detected_volume or None
        issue = issue or detected_issue or None
    except Exception as exc:
        page_error = str(exc.detail if isinstance(exc, HTTPException) else exc)
        # Still continue with Crossref when the journal details are known/inferred.
        parsed = urlparse(issue_url)
        m = re.search(r"/issue/(\d+)/(\d+)", parsed.path)
        if m:
            volume = volume or m.group(1)
            issue = issue or m.group(2)
        if not journal_title and "abmcb8" in parsed.path.lower():
            journal_title = "ACS Bio & Med Chem Au"

    articles = []
    if doi_list:
        semaphore = asyncio.Semaphore(8)
        async def get_one(d):
            async with semaphore:
                return await crossref_doi(d, email)
        records = await asyncio.gather(*(get_one(d) for d in doi_list))
        articles = [x for x in records if x]
    if not articles and journal_title:
        articles = await crossref_issue(journal_title, volume, issue, email)

    # De-duplicate by DOI, then title.
    unique = []
    seen = set()
    for a in articles:
        key = (a.get("doi") or a.get("title") or "").lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(a)
    if not unique:
        guidance = "No article records were found. Enter the journal title, volume and issue manually if the issue page blocks automated access."
        if page_error:
            guidance += " The issue page request also failed: " + page_error
        return {
            "ok": True, "journal_title": journal_title, "volume": volume, "issue": issue,
            "articles": [], "message": guidance, "page_access": "blocked" if page_error else "accessible"
        }

    semaphore = asyncio.Semaphore(6)
    async def enrich_one(a):
        async with semaphore:
            return await enrich_oa(a, email)
    enriched = await asyncio.gather(*(enrich_one(a) for a in unique))
    enriched.sort(key=lambda x: (
        str(x.get("volume") or ""),
        str(x.get("issue") or ""),
        str(x.get("page") or ""),
        str(x.get("title") or "").casefold()
    ))
    return {
        "ok": True,
        "journal_title": journal_title or (enriched[0].get("journal") if enriched else None),
        "volume": volume, "issue": issue, "articles": enriched[:MAX_ARTICLES],
        "page_access": "blocked" if page_error else "accessible",
        "message": ("Issue page could not be read directly; article metadata was recovered from Crossref." if page_error else "Metadata retrieved. Open-access PDF availability is checked separately."),
        "total": len(enriched)
    }

@app.get("/api/pdf")
async def get_pdf(url: str = Query(min_length=8, max_length=2048)):
    # This endpoint only fetches a public URL supplied by an OA metadata resolver.
    data, content_type, final_url = await safe_get(
        url, headers={"Accept": "application/pdf,*/*;q=0.8"},
        max_bytes=MAX_PDF_BYTES, timeout=45
    )
    if not (data.startswith(b"%PDF-") or "application/pdf" in content_type.lower()):
        raise HTTPException(422, "The resolved open-access link did not return a PDF file.")
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="open-access-article.pdf"',
                 "X-Content-Type-Options": "nosniff"}
    )
