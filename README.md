# Résumé site pipeline

The build and release pipeline behind [cameron.teamfox.cloud](https://cameron.teamfox.cloud), my résumé and portfolio site.

The site is small: a single static page and a two-page PDF résumé. The interesting part is how changes reach it. The published copy is pinned to a reviewed version, and key facts are checked against private source documents. Automated checks block known kinds of private data from the published files. Every release is sealed and verified, and a failed install is rolled back.

I built this with AI coding agents: Hermes for implementation, with an independent model reviewing each plan and the finished code. My role was the product owner's. I wrote the requirements and release criteria, decided what the tests had to prove, reviewed every change and approved each release. AI wrote most of the code.

## What it does

| Part | What it does |
|---|---|
| `build.py` | Renders the page and the PDF from one content file, `content.json`. Case studies and experience are plain HTML, so the page is complete without JavaScript. |
| Source checks | The build refuses to run if the private résumé and portfolio snapshots don't match their pinned SHA-256 hashes. It also refuses if the rendered page differs from the reviewed version byte for byte, so any change to the copy fails the build until someone reviews it again. Specific required phrases (titles, metrics, attribution) are checked against the sources. Whether each paraphrase keeps its meaning is a human review step, not something the code can prove. |
| Privacy checks | Email addresses other than my public alias, phone-like numbers and a private list of internal project names are rejected in the HTML, the PDF text and metadata, and every released file. These catch known patterns; they aren't a guarantee. My private working repo also has a narrower pre-commit hook that blocks Gmail addresses, phone-like numbers, private keys and `noindex` in committed files and PDFs. This public copy is a screened export. |
| PDF checks | The résumé must be exactly two pages, use embedded Source Serif 4, contain explicit links, and its text must match the pinned résumé source. |
| `build.py prepare` / `seal` | `prepare` builds once into a new directory. `seal` packages that already-tested output without rebuilding it, writing a manifest with the file hashes, archive, Git revision, source hashes, test evidence and the updater's own hash. |
| `update.py` | Installs a sealed release in place on the server. It checks the release fingerprint, backs up the live files first and replaces each file atomically, with the HTML last. It then checks every served byte over HTTPS. On failure it attempts a verified restore from the backup and reports clearly if that fails. After an interruption it refuses to run anything except recovery. |

## Release flow

```text
approved content ─► build ─► tests + browser checks ─► sealed release ─► independent review
                                                                             │
                                               operator approval ─► install ─► verify every served file
                                                                             │
                                                              failure ─► automatic restore from backup
```

## Exit codes (`update.py`)

| Code | Meaning |
|---|---|
| 0 | Installed and verified |
| 3 | Refused before changing anything |
| 5 | Failed, then restored and verified |
| 6 | Recovery failed: operator action required |
| 7 | An earlier update is pending recovery |

## Running the tests

```bash
python3 -m unittest discover -s tests -v
```

The 28 updater tests run on Linux or macOS (they use POSIX file locking). They cover refusals, lock contention, interrupted copies, failed recovery, retries and old/new file mixes, all on temporary fixtures with no network. The build tests skip here.

This repo is for reading, not for building my site: `build.py` needs the private source snapshots, the private name list and the published baseline manifest, none of which are included.

## What's not in this repo

- The private résumé and portfolio snapshots, and the list of internal names the build blocks.
- Production hosts and paths. `update.py` pins example values; the deployed copy pins the real ones. It checks a status endpoint for the app that shares the server.
- Browser screenshots, review records and release evidence.

## License

Code: MIT (see `LICENSE`). Site copy in `content.json` and `templates/` is my own; all rights reserved. Source Serif 4 is under the SIL Open Font License (`assets/OFL-SourceSerif.txt`).
