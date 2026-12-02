# Movie Shelf update: navigation and sentiment v2

The original login, welcome, auth implementation, three.js assets, colors and shelf design remain intact. The existing saved-collection overlay now also hosts live lists and recommendations. Exact TMDB IDs open in the original book/detail flow; a temporary single-book shelf restores the prior shelf on close. Non-WebGL uses the existing detail panel. No new movie-detail page was introduced.

## Setup

1. Extract the updated website and model archives into separate folders. Copy **your existing `.env`** from the original website into the updated website (not included in this archive to avoid redistributing credentials). Alternatively populate `.env.example` and rename to `.env`.
2. In that `.env`, change only the sentiment connection settings to use the updated model service: `SENTIMENT_API_URL=http://127.0.0.1:8200` and `SENTIMENT_API_KEY=your-local-secret` (same key as model). For a remote service, deploy the updated model and use its HTTPS URL instead. Old v1 services are rejected rather than silently guessing exclusion reasons.
3. Start the model first as documented in its README_UPDATE.md. Confirm `/health` shows `pipeline_version: 2` and `hinglish_detector: true`.
4. In the website folder, run `powershell -ExecutionPolicy Bypass -File .\start-local.ps1 -Install` (Windows). The existing launcher installs website dependencies and starts cache and Express. Open http://localhost:8000 and sign in using the existing login.

## Features

Menu > The shelf: Popular right now, Now playing, Upcoming movies, Top rated. Menu > Recommendations: saved, opened, searched, other discoveries, or all. Recommendations use TMDB recommendations for up to five recent seed films per source, exclude known saved/opened/searched IDs, deduplicate all view results, and rank by reciprocal TMDB rank. Search history stores up to five top matching films per completed search, plus clicked suggestions; opened and searched histories retain 30 per source in this browser, keyed by authenticated account. Saved films use the existing database. Other discoveries come from popular movies, not personalized recommendations. No history synchronization between devices was added.

## Sentiment statistics

The cache now submits complete cleaned comments (maximum 600 retrieved across up to six review videos, up to 100 top-level comments per video). Emoji-only, short, duplicate, non-English, Hinglish, Neutral, low-confidence, sample-limit and model-skipped reasons are mutually exclusive. Emoji/symbol cleaning is separately counted and can overlap retained/removed comments. Positive percentages are based solely on retained directional comments; if zero, no percentage is shown. Overall, aspect and per-video counts report received, used, removed, positives, negatives and exclusion reasons. Aspect keyword tags inherit the whole-comment label; they are not independently trained aspect classifiers and counts may overlap. Results cover the retrieved sample, not all YouTube comments. The previous heuristic title/English-stopword prefilter was replaced to avoid silently discarding English comments and let the Hinglish model make the decision; review-video relevance is still limited to the YouTube search results. The old `sentences_scored` API field remains as a compatibility alias for retained comments; `scoring_unit` identifies comment-level analysis. Versioned cache keys avoid old erroneous results. Trailer and description load independently of sentiment.

## Checks performed

- 3/3 synthetic filtering unit tests passed, using mocked sentiment labels. Fixture: 9 collected, 2 used (1 positive, 1 negative), 7 removed (1 each empty/emoji-only, short, duplicate, non-English, Hinglish, Neutral, low-confidence); 3 comments had emoji/symbols stripped, 5 were submitted to the model. Overall, aspect and video counts reconciled.
- Python syntax compilation and Node syntax checks passed. Original public login HTML, server/auth.js and welcome assets are unchanged.
- The actual Hinglish detector and independent checkpoint probe were tested separately (see model README). The complete authenticated browser + live TMDB, YouTube, database, and hosted Transformers service were not exercised here. Live provider counts and full model accuracy are not verified.
- Run the fixture locally with `python tests/test_filtering_v2.py`. The existing integration test is updated to mock the model and requires `aiosqlite` in addition to the website requirements.
