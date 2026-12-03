import os
import time
import urllib.request
import urllib.parse
import urllib.error
import json
import logging
from datetime import datetime
from .base import BaseScraperProvider

logger = logging.getLogger(__name__)


class OpenAlexScraperProvider(BaseScraperProvider):
    """
    Scraper provider implementing OpenAlex API search and paper download.
    Supports optional OPENALEX_API_KEY, polite-pool User-Agent, retry backoff on 429/5xx,
    and direct PDF URL resolution across all OpenAlex locations.
    """

    MAX_QUERY_CHARS = 1350  # OpenAlex proxy enforces a hard 1500-char limit on `search`

    def __init__(self, n_last_days: int = 7, api_key: str | None = None, extra_n_days: int = 0):
        super().__init__(n_last_days=n_last_days, extra_n_days=extra_n_days)
        self.api_key = api_key or os.environ.get("OPENALEX_API_KEY", "").strip() or None

    @classmethod
    def _split_or_query(cls, query: str, max_len: int = MAX_QUERY_CHARS) -> list[str]:
        """
        Splits oversized top-level boolean OR queries into chunks <= max_len characters
        so OpenAlex never rejects them with HTTP 400 ('Search query too long').
        """
        q = (query or "").strip()
        if len(q) <= max_len:
            return [q] if q else []

        terms = []
        buf = []
        in_quotes = False
        paren_depth = 0
        i = 0
        n = len(q)
        while i < n:
            ch = q[i]
            if ch == '"':
                in_quotes = not in_quotes
                buf.append(ch)
                i += 1
            elif not in_quotes and ch == '(':
                paren_depth += 1
                buf.append(ch)
                i += 1
            elif not in_quotes and ch == ')' and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
                i += 1
            elif not in_quotes and paren_depth == 0 and q[i:i + 4] == ' OR ':
                term = "".join(buf).strip()
                if term:
                    terms.append(term)
                buf = []
                i += 4
            else:
                buf.append(ch)
                i += 1
        last = "".join(buf).strip()
        if last:
            terms.append(last)

        if len(terms) == 1 and terms[0].startswith('(') and terms[0].endswith(')'):
            return cls._split_or_query(terms[0][1:-1], max_len=max_len)

        if len(terms) <= 1:
            return [q[:max_len].rsplit(' ', 1)[0] if ' ' in q[:max_len] else q[:max_len]]

        chunks = []
        current = []
        current_len = 0
        for term in terms:
            if len(term) > max_len:
                term = term[:max_len]
            added_len = len(term) if not current else len(term) + 4
            if current and current_len + added_len > max_len:
                chunks.append(" OR ".join(current))
                current = [term]
                current_len = len(term)
            else:
                current.append(term)
                current_len += added_len
        if current:
            chunks.append(" OR ".join(current))
        return chunks

    def search(
        self,
        query: str,
        limit: int = 10000,
        sort_by: str = "relevance",
        sort_order: str = "desc",
        start_date: str | datetime | None = None,
        end_date: str | datetime | None = None,
        n_last_days: int | None = None,
    ) -> list[dict]:
        effective_limit = max(1, int(limit or 10000))
        query_chunks = self._split_or_query(query)
        if not query_chunks:
            return []
        if len(query_chunks) == 1:
            return self._search_single_query(
                query_chunks[0],
                effective_limit=effective_limit,
                sort_by=sort_by,
                sort_order=sort_order,
                start_date=start_date,
                end_date=end_date,
                n_last_days=n_last_days,
            )

        logger.info(
            f"Splitting oversized OpenAlex query ({len(query)} chars) into {len(query_chunks)} chunks <= {self.MAX_QUERY_CHARS} chars."
        )
        merged = []
        seen_ids = set()
        for chunk in query_chunks:
            if len(merged) >= effective_limit:
                break
            remaining = effective_limit - len(merged)
            chunk_results = self._search_single_query(
                chunk,
                effective_limit=remaining,
                sort_by=sort_by,
                sort_order=sort_order,
                start_date=start_date,
                end_date=end_date,
                n_last_days=n_last_days,
            )
            for item in chunk_results:
                hid = item.get("hash_id") or item.get("source_url") or item.get("title")
                if hid and hid in seen_ids:
                    continue
                if hid:
                    seen_ids.add(hid)
                merged.append(item)
                if len(merged) >= effective_limit:
                    break
        return merged

    def _search_single_query(
        self,
        query: str,
        effective_limit: int,
        sort_by: str = "relevance",
        sort_order: str = "desc",
        start_date: str | datetime | None = None,
        end_date: str | datetime | None = None,
        n_last_days: int | None = None,
    ) -> list[dict]:
        encoded_query = urllib.parse.quote(query)
        base_url = f"https://api.openalex.org/works?search={encoded_query}"
        if sort_by == "date":
            base_url += f"&sort=publication_date:{sort_order}"
        
        start_dt, end_dt = self.resolve_date_range(start_date, end_date, n_last_days)
        from_date, to_date = self.format_iso_date_range(start_dt, end_dt)
        date_filter = f"from_publication_date:{from_date},to_publication_date:{to_date}"
        if "from_publication_date" not in query and "from_publication_date" not in base_url:
            if "filter=" in base_url:
                base_url += f",{date_filter}"
            else:
                base_url += f"&filter={date_filter}"

        results = []
        page = 1
        max_page_size = 200

        while len(results) < effective_limit:
            remaining = effective_limit - len(results)
            current_per_page = min(remaining, max_page_size)
            page_url = f"{base_url}&per_page={current_per_page}&page={page}"
            if self.api_key:
                page_url += f"&api_key={urllib.parse.quote(self.api_key)}"

            data = None
            for attempt in range(3):
                try:
                    req = urllib.request.Request(
                        page_url,
                        headers={'User-Agent': 'ResearchIntelligence/1.0 (mailto:agentic-scanner@example.com)'}
                    )
                    with urllib.request.urlopen(req, timeout=20) as response:
                        data = json.loads(response.read().decode('utf-8'))
                    break
                except urllib.error.HTTPError as e:
                    if e.code in (429, 502, 503, 504) and attempt < 2:
                        retry_after = e.headers.get("Retry-After") if e.headers else None
                        wait_s = float(retry_after) if (retry_after and retry_after.isdigit()) else (1.5 * (2 ** attempt))
                        logger.warning(f"OpenAlex API HTTP {e.code} on page {page}; retrying in {wait_s:.1f}s...")
                        time.sleep(min(wait_s, 10.0))
                        continue
                    logger.exception(f"Error querying OpenAlex API (page {page}): {str(e)}")
                    try:
                        import sentry_sdk
                        sentry_sdk.capture_exception(e)
                    except Exception:
                        pass
                    data = None
                    break
                except Exception as e:
                    logger.exception(f"Error querying OpenAlex API (page {page}): {str(e)}")
                    try:
                        import sentry_sdk
                        sentry_sdk.capture_exception(e)
                    except Exception:
                        pass
                    data = None
                    break

            if not data:
                break
            
            items = data.get("results", [])
            if not items:
                break

            for item in items:
                title = item.get("title") or "Unknown Title"
                published = item.get("publication_date") or ""
                
                # Reconstruct abstract from inverted index
                abstract = ""
                inv_index = item.get("abstract_inverted_index")
                if isinstance(inv_index, dict):
                    word_positions = []
                    for word, positions in inv_index.items():
                        for pos in positions:
                            word_positions.append((pos, word))
                    word_positions.sort()
                    abstract = " ".join([word for _, word in word_positions])
                
                openalex_id = item.get("id") or ""
                hash_id = openalex_id.split('/')[-1] if '/' in openalex_id else openalex_id
                
                authors_list = []
                for auth in item.get("authorships", []):
                    author_name = auth.get("author", {}).get("display_name")
                    if author_name:
                        authors_list.append(author_name)
                authors = ", ".join(authors_list)
                
                pdf_url = ""
                best_oa = item.get("best_oa_location") or {}
                if best_oa:
                    pdf_url = best_oa.get("pdf_url") or ""

                if not pdf_url:
                    for loc in item.get("locations") or []:
                        if isinstance(loc, dict) and loc.get("pdf_url"):
                            pdf_url = loc["pdf_url"]
                            break

                if not pdf_url:
                    oa_info = item.get("open_access") or {}
                    pdf_url = oa_info.get("oa_url") or ""
                
                other_url = item.get("doi") or item.get("id") or ""
                
                raw_doi = (item.get("doi") or "").strip()
                if raw_doi.lower().startswith(("https://doi.org/", "http://doi.org/")):
                    source_url = raw_doi
                elif raw_doi:
                    clean_doi = raw_doi
                    for prefix in ("doi.org/", "doi:"):
                        if clean_doi.lower().startswith(prefix):
                            clean_doi = clean_doi[len(prefix):]
                    source_url = f"https://doi.org/{clean_doi}"
                else:
                    prim_loc = item.get("primary_location") or {}
                    source_url = prim_loc.get("landing_page_url") or item.get("id") or (f"https://openalex.org/{hash_id}" if hash_id.startswith("W") else "")

                results.append({
                    "title": title,
                    "authors": authors,
                    "abstract": abstract,
                    "hash_id": hash_id,
                    "pdf_url": pdf_url,
                    "other_url": other_url,
                    "source_url": source_url,
                    "source_database": "openalex",
                    "published_date": published,
                    "meta": item
                })

                if len(results) >= effective_limit:
                    break

            if len(items) < current_per_page:
                break

            page += 1
            if page * max_page_size > 10000:
                break

        return results

    def download_file(self, url: str) -> bytes:
        if not url or not url.lower().startswith(('http://', 'https://')):
            raise ValueError(f"Invalid URL scheme for download: '{url}'")
        from ..utils.url_guard import is_safe_external_url, safe_download_url
        if not is_safe_external_url(url):
            raise ValueError(f"Disallowed private/internal IP URL: '{url}'")
        try:
            return safe_download_url(
                url,
                headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'},
                max_bytes=100 * 1024 * 1024,
                timeout=15.0
            )
        except Exception as e:
            logger.exception(f"Error downloading file from {url}: {str(e)}")
            raise e
