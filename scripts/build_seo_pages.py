#!/usr/bin/env python3
"""Build static, crawlable pages from the FedWatcher database.

The dashboard at ``/`` is filled by JavaScript from the API, so crawlers that do not
run JavaScript see placeholders. This script writes plain HTML into the web root:

* ``statements/index.html``: archive of every analysed FOMC statement, with tone and nowcast;
* ``statements/YYYY-MM-DD/index.html``: one page per statement;
* ``sitemap.xml``;
* the prerendered blocks of ``index.html`` between ``<!--seo:NAME-->`` markers.

Standard library only. A file is rewritten only when its content changes, and the
sitemap ``lastmod`` comes from the data, so re-running the script is cheap and stable.

Usage::

    python scripts/build_seo_pages.py --db fedwatcher.db --out /var/www/fedwatcher
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

BASE_URL = "https://fedwatcher.ellep.it"
SITE_NAME = "FedWatcher"
FED_CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FED_HISTORICAL_URL = "https://www.federalreserve.gov/monetarypolicy/fomc_historical.htm"
REPO_URL = "https://github.com/LeoPalanca/FEDWatcher"
AUTHORS = [
    ("Magon", "https://www.linkedin.com/in/johnnymagon/"),
    ("Mottinelli", "https://www.linkedin.com/in/lorenzomottinelli/"),
    ("Palanca", "https://www.linkedin.com/in/leonardo-palanca/"),
    ("Pasz", "https://www.linkedin.com/in/sebastian-pasz-b78513274/"),
]
BUCKETS = [
    ("cut_50", "Cut 50 bps", -50),
    ("cut_25", "Cut 25 bps", -25),
    ("hold", "Hold", 0),
    ("hike_25", "Hike 25 bps", 25),
    ("hike_50", "Hike 50 bps", 50),
]
MARKER_RE = r"(<!--seo:{name}-->)(.*?)(<!--/seo:{name}-->)"


@dataclass
class Statement:
    doc_id: int
    release_date: str
    slug: str
    raw_text: str
    overall_tone: str | None
    tone_score: float | None
    section_scores: dict[str, float | None]
    inflation_assessment: str | None
    labor_market_assessment: str | None
    forward_guidance: str | None
    key_phrases: list[str]
    analysed_at: str | None
    signal_at: str | None
    smoothed_tone: float | None
    tone_implied: float | None
    market_implied: float | None
    divergence: float | None
    signal_direction: str | None
    probs: dict[str, float] | None

    @property
    def day(self) -> date:
        return date.fromisoformat(self.release_date[:10])

    @property
    def path(self) -> str:
        return f"/statements/{self.slug}/"

    @property
    def long_date(self) -> str:
        d = self.day
        return f"{d.strftime('%B')} {d.day}, {d.year}"

    @property
    def short_date(self) -> str:
        d = self.day
        return f"{d.strftime('%b')} {d.day}, {d.year}"

    @property
    def modal(self) -> tuple[str, float] | None:
        if not self.probs:
            return None
        key, label, _ = max(BUCKETS, key=lambda b: self.probs.get(b[0], 0.0))
        return label, self.probs[key]

    @property
    def expected_bps(self) -> float | None:
        if not self.probs:
            return None
        return sum(self.probs.get(k, 0.0) * bps for k, _, bps in BUCKETS)

    @property
    def lastmod(self) -> str:
        stamps = [str(s) for s in (self.analysed_at, self.signal_at) if s]
        return (max(stamps)[:10] if stamps else self.release_date[:10])


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def _float(value: Any) -> float | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def _phrases(value: Any) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return [str(value)]
    return [str(p) for p in parsed if str(p).strip()] if isinstance(parsed, list) else [str(parsed)]


def load_statements(db_path: Path) -> list[Statement]:
    """Analysed, non-synthetic FOMC statements, oldest first."""

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT d.id, d.release_date, d.raw_text,
               w.overall_tone, w.tone_score, w.forward_guidance_score, w.inflation_score,
               w.labor_market_score, w.inflation_assessment, w.labor_market_assessment,
               w.forward_guidance, w.key_phrases, w.created_at AS analysed_at,
               s.smoothed_tone, s.tone_implied_next_rate, s.market_implied_next_rate,
               s.divergence, s.signal_direction, s.prob_cut_50, s.prob_cut_25, s.prob_hold,
               s.prob_hike_25, s.prob_hike_50, s.created_at AS signal_at
        FROM documents d
        JOIN sentiment_w w ON w.id = (SELECT MAX(id) FROM sentiment_w WHERE document_id = d.id)
        LEFT JOIN signals s ON s.id = (SELECT MAX(id) FROM signals WHERE document_id = d.id)
        WHERE d.doc_type = 'statement'
          AND d.release_date IS NOT NULL
          AND (d.url IS NULL OR d.url NOT LIKE '%fakefed%')
        ORDER BY d.release_date, d.id
        """
    ).fetchall()
    conn.close()

    statements: list[Statement] = []
    seen: dict[str, int] = {}
    for r in rows:
        day = str(r["release_date"])[:10]
        seen[day] = seen.get(day, 0) + 1
        slug = day if seen[day] == 1 else f"{day}-{seen[day]}"
        probs = None
        if r["prob_hold"] is not None:
            probs = {k: _float(r[f"prob_{k}"]) or 0.0 for k, _, _ in BUCKETS}
        statements.append(Statement(
            doc_id=int(r["id"]),
            release_date=day,
            slug=slug,
            raw_text=str(r["raw_text"] or ""),
            overall_tone=(r["overall_tone"] or None),
            tone_score=_float(r["tone_score"]),
            section_scores={
                "Forward guidance": _float(r["forward_guidance_score"]),
                "Inflation": _float(r["inflation_score"]),
                "Labor market": _float(r["labor_market_score"]),
            },
            inflation_assessment=r["inflation_assessment"],
            labor_market_assessment=r["labor_market_assessment"],
            forward_guidance=r["forward_guidance"],
            key_phrases=_phrases(r["key_phrases"]),
            analysed_at=r["analysed_at"],
            signal_at=r["signal_at"],
            smoothed_tone=_float(r["smoothed_tone"]),
            tone_implied=_float(r["tone_implied_next_rate"]),
            market_implied=_float(r["market_implied_next_rate"]),
            divergence=_float(r["divergence"]),
            signal_direction=r["signal_direction"],
            probs=probs,
        ))
    return statements


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def signed(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:+.{digits}f}"


def pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def tone_word(st: Statement) -> str:
    return (st.overall_tone or "unscored").lower()


def tone_class(st: Statement) -> str:
    return {"hawkish": "hawk", "dovish": "dove"}.get(tone_word(st), "neutral")


RELEASE_RE = re.compile(
    r"For (?:immediate release|release at [0-9:.]+ ?[ap]\.m\.(?: E[SD]T)?)\s*(?:Share\s+)?", re.I)
TRAILER_RE = re.compile(
    r"\s*(?:For media inquiries\b|Implementation Note issued\b|Last Update:|(?:\d{4} )?Monetary policy Home \|).*$", re.S)


def clean_text(text: str) -> str:
    """Statement body only: drop federalreserve.gov page chrome before the release line and after it."""

    text = re.sub(r"\s+", " ", text).strip()
    m = RELEASE_RE.search(text)
    if m and m.start() < 3000:
        text = text[m.end():]
    return TRAILER_RE.sub("", text).strip()


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", clean_text(text)) if s.strip()]


def decision_sentence(st: Statement) -> str | None:
    """The statement's own sentence announcing the policy decision, quoted verbatim."""

    for s in sentences(st.raw_text):
        low = s.lower()
        acts = ("decided", "voted", "will maintain", "agreed", "approved")
        if any(a in low for a in acts) and ("federal funds" in low or "reserve positions" in low or "target" in low):
            return s if len(s) <= 420 else s[:417].rsplit(" ", 1)[0] + "…"
    return None


def describe(st: Statement) -> str:
    """One-sentence meta description."""

    parts = [f"FedWatcher's reading of the FOMC statement of {st.long_date}: "
             f"{tone_word(st)} tone ({signed(st.tone_score)} on a −1 to +1 scale)"]
    if st.modal:
        label, p = st.modal
        parts.append(f"; next-meeting nowcast {label.lower()} at {pct(p)}")
    parts.append(". Inflation, labor-market and forward-guidance scores with key phrases.")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Page shell
# ---------------------------------------------------------------------------

def page(*, title: str, description: str, path: str, body: str, jsonld: list[dict], og_type: str = "article") -> str:
    url = BASE_URL + path
    ld = "\n".join(
        f'<script type="application/ld+json">{json.dumps(obj, ensure_ascii=False, separators=(",", ":"))}</script>'
        for obj in jsonld
    )
    authors = " ·\n      ".join(
        f'<a href="{e(href)}" target="_blank" rel="noopener noreferrer">{e(name)}</a>' for name, href in AUTHORS
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{e(title)}</title>
  <meta name="description" content="{e(description)}">
  <link rel="canonical" href="{e(url)}">
  <meta property="og:type" content="{e(og_type)}">
  <meta property="og:site_name" content="{SITE_NAME}">
  <meta property="og:title" content="{e(title)}">
  <meta property="og:description" content="{e(description)}">
  <meta property="og:url" content="{e(url)}">
  <meta name="twitter:card" content="summary">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Source+Serif+4:ital,opsz,wght@0,8..60,300..900;1,8..60,300..900&family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap">
  <link rel="stylesheet" href="/assets/fedwatcher.css">
  <link rel="stylesheet" href="/assets/fedwatcher-v2.css">
  <link rel="stylesheet" href="/assets/archive.css">
{ld}
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <a class="wordmark" href="/">Fed<em>Watcher</em><span class="dot">.</span><span class="topbar-tag">Policy&nbsp;Monitor</span></a>
    <nav class="top-nav">
      <a href="/">Dashboard</a>
      <a href="/statements/">Statement archive</a>
      <a href="/#method">Method</a>
      <a href="{REPO_URL}" rel="noopener">GitHub</a>
    </nav>
  </div>
</header>
<main class="page arc">
{body}
  <footer class="page-foot">
    <span>FedWatcher · model output, not investment advice</span>
    <span class="page-foot-authors">
      {authors}
    </span>
  </footer>
</main>
</body>
</html>
"""


def breadcrumbs(items: list[tuple[str, str]]) -> dict:
    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": name, "item": BASE_URL + path}
            for i, (name, path) in enumerate(items)
        ],
    }


def crumbs_html(items: list[tuple[str, str | None]]) -> str:
    parts = [f'<a href="{e(p)}">{e(n)}</a>' if p else f"<span>{e(n)}</span>" for n, p in items]
    return '<nav class="arc-crumbs" aria-label="Breadcrumb">' + " / ".join(parts) + "</nav>"


def prob_table(st: Statement) -> str:
    if not st.probs:
        return '<p class="arc-muted">No nowcast was recorded for this statement.</p>'
    modal = st.modal[0] if st.modal else None
    rows = []
    for key, label, _ in BUCKETS:
        p = st.probs.get(key, 0.0)
        cls = ' class="is-modal"' if label == modal else ""
        rows.append(
            f'<tr{cls}><th scope="row">{e(label)}</th><td class="num">{pct(p)}</td>'
            f'<td class="bar"><span style="width:{max(p * 100, 0.5):.1f}%"></span></td></tr>'
        )
    return (
        '<table class="arc-probs"><caption>Next-meeting probabilities after this statement</caption>'
        '<thead><tr><th scope="col">Outcome</th><th scope="col" class="num">Probability</th><th scope="col"><span class="sr">Bar</span></th></tr></thead>'
        "<tbody>" + "".join(rows) + "</tbody></table>"
    )


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def statement_page(st: Statement, prev: Statement | None, nxt: Statement | None) -> str:
    title = f"FOMC Statement {st.long_date}: {tone_word(st).capitalize()} Tone and Rate Odds | FedWatcher"
    desc = describe(st)
    decision = decision_sentence(st)
    exp = st.expected_bps

    scores = "".join(
        f'<div class="arc-kv"><span>{e(k)}</span><strong>{signed(v)}</strong></div>'
        for k, v in st.section_scores.items() if v is not None
    )
    reading = "".join(
        f"<h3>{e(head)}</h3><p>{e(text)}</p>"
        for head, text in (
            ("Inflation", st.inflation_assessment),
            ("Labor market", st.labor_market_assessment),
            ("Forward guidance", st.forward_guidance),
        ) if text
    )
    phrases = "".join(f"<li>&ldquo;{e(p)}&rdquo;</li>" for p in st.key_phrases)
    full_text = "".join(f"<p>{e(s)}</p>" for s in re.split(r"(?<=\.)\s+(?=[A-Z][a-z])", clean_text(st.raw_text)) if s)
    fed_source = FED_CALENDAR_URL if st.day.year >= 2021 else FED_HISTORICAL_URL

    nowcast_facts = ""
    if st.probs:
        nowcast_facts = (
            '<div class="arc-kvs">'
            f'<div class="arc-kv"><span>Modal outcome</span><strong>{e(st.modal[0])} · {pct(st.modal[1])}</strong></div>'
            f'<div class="arc-kv"><span>Expected move</span><strong>{exp:+.1f} bps</strong></div>'
            f'<div class="arc-kv"><span>Smoothed tone (EWMA)</span><strong>{signed(st.smoothed_tone)}</strong></div>'
            + (f'<div class="arc-kv"><span>Tone vs market proxy</span><strong>{signed(st.divergence)} pp</strong></div>'
               if st.divergence is not None else "")
            + "</div>"
        )

    pager = '<nav class="arc-pager" aria-label="Adjacent statements">'
    pager += (f'<a rel="prev" href="{prev.path}">&larr; {e(prev.long_date)}</a>' if prev else "<span></span>")
    pager += '<a href="/statements/">All statements</a>'
    pager += (f'<a rel="next" href="{nxt.path}">{e(nxt.long_date)} &rarr;</a>' if nxt else "<span></span>")
    pager += "</nav>"

    body = f"""  {crumbs_html([("FedWatcher", "/"), ("Statements", "/statements/"), (st.long_date, None)])}
  <article class="arc-article">
    <header class="arc-head">
      <p class="arc-kicker">FOMC statement · {e(st.long_date)}</p>
      <h1>FOMC statement of {e(st.long_date)}: {e(tone_word(st))} tone</h1>
      <p class="arc-lede">FedWatcher scores the statement at <strong>{signed(st.tone_score)}</strong> on a scale from −1 (dovish) to +1 (hawkish){f", and its nowcast puts the next meeting at <strong>{e(st.modal[0].lower())}</strong> with {pct(st.modal[1])} probability" if st.modal else ""}.</p>
      <span class="arc-badge arc-{tone_class(st)}">{e(tone_word(st))}</span>
    </header>

    {f'<blockquote class="arc-decision"><p>&ldquo;{e(decision)}&rdquo;</p><footer>Policy decision, as written in the statement</footer></blockquote>' if decision else ""}

    <section class="arc-sec">
      <h2>Tone by section</h2>
      <p class="arc-muted">Each section is scored by the analyst agent from −1 to +1; the overall score is their weighted average.</p>
      <div class="arc-kvs"><div class="arc-kv"><span>Overall tone</span><strong>{signed(st.tone_score)}</strong></div>{scores}</div>
    </section>

    <section class="arc-sec">
      <h2>Rate-move nowcast</h2>
      {nowcast_facts}
      {prob_table(st)}
    </section>

    {f'<section class="arc-sec"><h2>What the statement says</h2><p class="arc-muted">Summaries written by the analyst agent from the statement text.</p>{reading}</section>' if reading else ""}

    {f'<section class="arc-sec"><h2>Key phrases</h2><ul class="arc-phrases">{phrases}</ul></section>' if phrases else ""}

    <section class="arc-sec">
      <details class="arc-text">
        <summary>Full statement text</summary>
        {full_text}
        <p class="arc-muted">Text of the Federal Open Market Committee statement, as collected by FedWatcher. Official source: <a href="{fed_source}" rel="noopener">federalreserve.gov</a>.</p>
      </details>
    </section>

    <p class="arc-muted arc-note">Scores and probabilities are model output from FedWatcher's analyst and strategist agents (<a href="/#method">method</a>). They are not investment advice.</p>
  </article>
  {pager}
"""
    jsonld = [
        {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": f"FOMC statement of {st.long_date}: {tone_word(st)} tone",
            "description": desc,
            "url": BASE_URL + st.path,
            "mainEntityOfPage": BASE_URL + st.path,
            "dateModified": st.lastmod,
            "about": {
                "@type": "Event",
                "name": f"FOMC meeting, {st.long_date}",
                "startDate": st.release_date,
                "organizer": {"@type": "Organization", "name": "Federal Open Market Committee",
                              "url": "https://www.federalreserve.gov/monetarypolicy/fomc.htm"},
            },
            "author": [{"@type": "Person", "name": n, "url": u} for n, u in AUTHORS],
            "isPartOf": {"@type": "WebSite", "name": SITE_NAME, "url": BASE_URL + "/"},
            "inLanguage": "en",
        },
        breadcrumbs([("FedWatcher", "/"), ("Statements", "/statements/"), (st.long_date, st.path)]),
    ]
    return page(title=title, description=desc, path=st.path, body=body, jsonld=jsonld)


def tone_chart(statements: list[Statement]) -> str:
    pts = [(s.day, s.tone_score) for s in statements if s.tone_score is not None]
    if len(pts) < 2:
        return ""
    w, h, pad = 960, 220, 28
    t0, t1 = pts[0][0].toordinal(), pts[-1][0].toordinal()
    span = max(t1 - t0, 1)

    def x(d: date) -> float:
        return pad + (d.toordinal() - t0) / span * (w - 2 * pad)

    def y(v: float) -> float:
        return pad + (1 - (max(-1.0, min(1.0, v)) + 1) / 2) * (h - 2 * pad)

    line = " ".join(f"{x(d):.1f},{y(v):.1f}" for d, v in pts)
    years = sorted({d.year for d, _ in pts})
    ticks = "".join(
        f'<text x="{x(date(yr, 1, 1)):.1f}" y="{h - 6}" class="t">{yr}</text>'
        for yr in years if yr % 4 == 2 and date(yr, 1, 1).toordinal() >= t0
    )
    first, last = pts[0][0].year, pts[-1][0].year
    return f"""<figure class="arc-chart">
    <svg viewBox="0 0 {w} {h}" role="img" aria-labelledby="tone-chart-title">
      <title id="tone-chart-title">Tone score of {len(pts)} FOMC statements, {first} to {last}, on a scale from −1 dovish to +1 hawkish</title>
      <line x1="{pad}" x2="{w - pad}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="zero"/>
      <text x="{pad}" y="{y(1) - 6:.1f}" class="t">+1 hawkish</text>
      <text x="{pad}" y="{y(-1) + 14:.1f}" class="t">−1 dovish</text>
      <polyline points="{line}" class="line"/>
      {ticks}
    </svg>
    <figcaption>Tone score of every analysed FOMC statement, {first}–{last}.</figcaption>
  </figure>"""


def archive_page(statements: list[Statement]) -> str:
    latest = statements[-1]
    counts = {t: sum(1 for s in statements if tone_word(s) == t) for t in ("hawkish", "neutral", "dovish")}
    first_year = statements[0].day.year
    title = f"FOMC Statement Archive {first_year}–{latest.day.year}: Tone Scores and Rate Odds | FedWatcher"
    desc = (f"Every FOMC statement since {first_year} ({len(statements)} in total) scored for hawkish or dovish tone, "
            f"with inflation, labor-market and forward-guidance readings and next-meeting rate probabilities.")

    by_year: dict[int, list[Statement]] = {}
    for s in statements:
        by_year.setdefault(s.day.year, []).append(s)
    year_nav = " ".join(f'<a href="#y{yr}">{yr}</a>' for yr in sorted(by_year, reverse=True))
    blocks = []
    for yr in sorted(by_year, reverse=True):
        rows = []
        for s in reversed(by_year[yr]):
            modal = f"{e(s.modal[0])} · {pct(s.modal[1])}" if s.modal else "n/a"
            rows.append(
                f'<tr><th scope="row"><a href="{s.path}">{e(s.short_date)}</a></th>'
                f'<td><span class="arc-badge arc-{tone_class(s)}">{e(tone_word(s))}</span></td>'
                f'<td class="num">{signed(s.tone_score)}</td><td>{modal}</td></tr>'
            )
        blocks.append(
            f'<section class="arc-year" id="y{yr}"><h2>{yr}</h2>'
            '<table class="arc-table"><thead><tr><th scope="col">Statement</th><th scope="col">Tone</th>'
            '<th scope="col" class="num">Score</th><th scope="col">Nowcast (modal outcome)</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></section>'
        )

    body = f"""  {crumbs_html([("FedWatcher", "/"), ("Statements", None)])}
  <header class="arc-head">
    <p class="arc-kicker">Statement archive · {first_year}–{latest.day.year}</p>
    <h1>FOMC statement archive: tone scores since {first_year}</h1>
    <p class="arc-lede">{len(statements)} Federal Open Market Committee statements, each read by FedWatcher's analyst agent and scored from −1 (dovish) to +1 (hawkish): {counts['hawkish']} hawkish, {counts['neutral']} neutral, {counts['dovish']} dovish. Every page shows the section scores, the key phrases and the rate-move probabilities the nowcast produced after that statement.</p>
    <p class="arc-latest">Latest: <a href="{latest.path}">{e(latest.long_date)}</a>, {e(tone_word(latest))} ({signed(latest.tone_score)}){f", modal outcome {e(latest.modal[0].lower())} at {pct(latest.modal[1])}" if latest.modal else ""}.</p>
  </header>
  {tone_chart(statements)}
  <nav class="arc-years" aria-label="Years">{year_nav}</nav>
  {"".join(blocks)}
  <p class="arc-muted arc-note">Scores and probabilities are model output (<a href="/#method">method</a>), not investment advice. Statement texts come from the Federal Reserve: <a href="{FED_HISTORICAL_URL}" rel="noopener">federalreserve.gov</a>.</p>
"""
    jsonld = [
        {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "name": f"FOMC statement tone scores, {first_year}–{latest.day.year}",
            "description": desc,
            "url": BASE_URL + "/statements/",
            "creator": [{"@type": "Person", "name": n, "url": u} for n, u in AUTHORS],
            "temporalCoverage": f"{statements[0].release_date}/{latest.release_date}",
            "dateModified": max(s.lastmod for s in statements),
            "isAccessibleForFree": True,
            "license": "https://www.apache.org/licenses/LICENSE-2.0",
            "variableMeasured": ["tone score", "inflation score", "labor market score",
                                 "forward guidance score", "next-meeting rate-move probabilities"],
        },
        breadcrumbs([("FedWatcher", "/"), ("Statements", "/statements/")]),
    ]
    return page(title=title, description=desc, path="/statements/", body=body, jsonld=jsonld, og_type="website")


# ---------------------------------------------------------------------------
# Homepage blocks and sitemap
# ---------------------------------------------------------------------------

def homepage_blocks(statements: list[Statement]) -> dict[str, str]:
    latest = statements[-1]
    items = "".join(
        f'<li><a href="{s.path}">{e(s.long_date)}</a> <span class="arc-badge arc-{tone_class(s)}">{e(tone_word(s))}</span> '
        f'<span class="arc-muted">{signed(s.tone_score)}{f" · {e(s.modal[0])} {pct(s.modal[1])}" if s.modal else ""}</span></li>'
        for s in reversed(statements[-8:])
    )
    # Close in length to the /api/narrative headline that replaces it, to avoid a layout shift.
    headline = f"{tone_word(latest).capitalize()} FOMC tone"
    headline += (f", modal outcome is {latest.modal[0].lower()} at {pct(latest.modal[1])}." if latest.modal
                 else f" ({signed(latest.tone_score)}).")
    return {
        "takeaway": f"FOMC · {e(latest.short_date)} · latest read",
        "headline": e(headline),
        "latest": (
            '<h3 class="arc-home-title">Statement archive</h3>'
            f'<ul class="arc-home-list">{items}</ul>'
            f'<p><a class="arc-home-more" href="/statements/">All {len(statements)} statements since '
            f'{statements[0].day.year} &rarr;</a></p>'
        ),
    }


def patch_index(index_path: Path, blocks: dict[str, str]) -> str | None:
    if not index_path.exists():
        return None
    text = index_path.read_text(encoding="utf-8")
    for name, content in blocks.items():
        text = re.sub(MARKER_RE.format(name=re.escape(name)), lambda m: m.group(1) + content + m.group(3),
                      text, count=1, flags=re.S)
    return text


def sitemap(statements: list[Statement]) -> str:
    newest = max(s.lastmod for s in statements)
    urls = [("/", newest, "daily"), ("/statements/", newest, "weekly")]
    urls += [(s.path, s.lastmod, "yearly" if s is not statements[-1] else "weekly") for s in reversed(statements)]
    body = "".join(
        f"<url><loc>{BASE_URL}{p}</loc><lastmod>{m}</lastmod><changefreq>{c}</changefreq></url>\n"
        for p, m, c in urls
    )
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + body + "</urlset>\n")


def write_if_changed(path: Path, content: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    return True


def build(db_path: Path, out: Path) -> dict[str, int]:
    statements = load_statements(db_path)
    if not statements:
        raise SystemExit("No analysed statements found; nothing written.")

    files: dict[Path, str] = {out / "statements" / "index.html": archive_page(statements)}
    for i, st in enumerate(statements):
        prev = statements[i - 1] if i > 0 else None
        nxt = statements[i + 1] if i + 1 < len(statements) else None
        files[out / "statements" / st.slug / "index.html"] = statement_page(st, prev, nxt)
    files[out / "sitemap.xml"] = sitemap(statements)
    patched = patch_index(out / "index.html", homepage_blocks(statements))
    if patched is not None:
        files[out / "index.html"] = patched

    changed = sum(write_if_changed(p, c) for p, c in files.items())

    keep = {st.slug for st in statements}
    removed = 0
    for child in (out / "statements").iterdir():
        if child.is_dir() and child.name not in keep and re.fullmatch(r"\d{4}-\d{2}-\d{2}(-\d+)?", child.name):
            for f in child.iterdir():
                f.unlink()
            child.rmdir()
            removed += 1
    return {"statements": len(statements), "files": len(files), "changed": changed, "removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=Path("fedwatcher.db"))
    parser.add_argument("--out", type=Path, required=True, help="web root, e.g. /var/www/fedwatcher")
    args = parser.parse_args(argv)
    stats = build(args.db, args.out)
    print(f"{datetime.now().isoformat(timespec='seconds')} seo pages: {stats['statements']} statements, "
          f"{stats['files']} files, {stats['changed']} changed, {stats['removed']} removed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
