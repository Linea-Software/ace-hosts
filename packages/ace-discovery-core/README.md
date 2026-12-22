# ace-discovery-core

Shared, offline-testable crawling primitives used by ACE category discovery crawlers:

- `domain.py`: hostname validation, shared-infrastructure rules, segment sets, atomic file writes, domain streaming.
- `policy.py`: fail-closed public-HTML URL filter (`public_crawl_url`).
- `net.py`: pinned-DNS HTTPS client with shared `SSLContext`, TTL DNS cache, keep-alive pool, URL normalization, and bounded `RequestBudget`.
- `robots.py`: thread-safe `robots.txt` cache with safe same-host redirects, cross-host lead capture, crawl-delay pacing, and soft-404 handling.
- `html_helpers.py`: bounded Beautiful Soup 4 metadata, JSON-LD `@type`, heading, link, and paragraph extraction.
- `profile.py`: `CategoryProfile`, `VerificationResult`, `CandidateRecord`, and `SiteVerifier` protocol for domain-specific crawlers.
- `frontier.py`: lightweight persistent SQLite frontier with exponential backoff, per-host pacing, and evidence persistence.
- `runner.py`: continuous `FIRST_COMPLETED` category crawler runner and review-proposal formatter.
