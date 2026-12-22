# ace-category-crawlers

Distinct non-anime discovery crawlers built on `ace-discovery-core`. Every crawler has its own domain verifier, taxonomy, public indexes, SQLite state, and review proposal output — zero duplicated HTTP, robots, or scheduler code.

## Crawlers

- **`streaming`** — video/audio streaming and entertainment platforms (players, embeds, `VideoObject`/`Movie`/`TVSeries`/`MusicAlbum` schema, `/watch`/`/movie`/`/show`/`/stream` routes).
- **`ai-tools`** — AI chatbots and generative AI web apps (interactive prompt/chat/studio UI, `SoftwareApplication`/`WebApplication` schema, `/chat`/`/playground`/`/generate`/`/models` routes), vetoing news, blogs, tutorials, and research papers.
- **`gambling`** — casinos, sportsbooks, betting, poker, and slots platforms (wagering terms, age-gate/18+, `/casino`/`/sportsbook`/`/slots`/`/betting` routes), strictly vetoing addiction-help, rehab, helpline, regulatory, and government sites.

## CLI

```sh
uv run ace-category-discover --list-categories
uv run ace-category-discover --category streaming --requests 400 --seconds 600 --workers 8
uv run ace-category-discover --category ai-tools --requests 400 --seconds 600 --workers 8
uv run ace-category-discover --category gambling --requests 400 --seconds 600 --workers 8
```

Candidates are written to `downloads/<category>-discovery/` and never auto-published; human review is required before updating `seeds/<category>.txt`.
