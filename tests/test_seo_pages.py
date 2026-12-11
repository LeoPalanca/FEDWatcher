import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_seo_pages as seo  # noqa: E402

STATEMENT_2024 = (
    "For release at 2:00 p.m. EDT Share Recent indicators suggest that economic activity has continued "
    "to expand at a solid pace. In support of its goals, the Committee decided to maintain the target "
    "range for the federal funds rate at 5-1/4 to 5-1/2 percent. For media inquiries, please email "
    "[emailprotected] or call 202-452-2955. Implementation Note issued June 12, 2024"
)
STATEMENT_2008 = (
    "An official website of the United States Government Resources for Consumers December 16, 2008 "
    "For immediate release Share The Federal Open Market Committee decided today to establish a target "
    "range for the federal funds rate of 0 to 1/4 percent. Inflationary pressures have diminished appreciably."
)


class TestSeoPages(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "fedwatcher.db"
        self.out = self.tmp / "www"
        self.out.mkdir()
        (self.out / "index.html").write_text(
            "<h1><!--seo:headline-->placeholder<!--/seo:headline--></h1>"
            "<span><!--seo:takeaway-->x<!--/seo:takeaway--></span>"
            "<div><!--seo:latest-->y<!--/seo:latest--></div>",
            encoding="utf-8",
        )
        with sqlite3.connect(self.db) as conn:
            conn.executescript(
                """
                CREATE TABLE documents (id INTEGER PRIMARY KEY, central_bank TEXT, doc_type TEXT,
                    release_date TEXT, url TEXT, raw_text TEXT);
                CREATE TABLE sentiment_w (id INTEGER PRIMARY KEY, document_id INTEGER,
                    forward_guidance_score REAL, inflation_score REAL, labor_market_score REAL,
                    tone_score REAL, overall_tone TEXT, inflation_assessment TEXT,
                    labor_market_assessment TEXT, forward_guidance TEXT, key_phrases TEXT,
                    confidence REAL, created_at TEXT);
                CREATE TABLE signals (id INTEGER PRIMARY KEY, document_id INTEGER, smoothed_tone REAL,
                    tone_implied_next_rate REAL, market_implied_next_rate REAL, divergence REAL,
                    signal_direction TEXT, prob_cut_50 REAL, prob_cut_25 REAL, prob_hold REAL,
                    prob_hike_25 REAL, prob_hike_50 REAL, created_at TEXT);
                """
            )
            docs = [
                (1, "FED", "statement", "2008-12-16", "fedtools://FED/statement/2008-12-16", STATEMENT_2008),
                (2, "FED", "statement", "2024-06-12", "fedtools://FED/statement/2024-06-12", STATEMENT_2024),
                (3, "FED", "statement", "2026-06-17", "https://fakefed.ellep.it/x.htm", "Synthetic <b>text</b>."),
                (4, "FED", "statement", "2025-01-29", "fedtools://FED/statement/2025-01-29", "Not analysed yet."),
            ]
            conn.executemany("INSERT INTO documents VALUES (?,?,?,?,?,?)", docs)
            for doc_id, tone, score in ((1, "dovish", -0.9), (2, "neutral", 0.1), (3, "hawkish", 0.9)):
                conn.execute(
                    "INSERT INTO sentiment_w (document_id, forward_guidance_score, inflation_score, "
                    "labor_market_score, tone_score, overall_tone, inflation_assessment, key_phrases, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (doc_id, score, score, 0.0, score, tone, "Inflation <eased>.",
                     json.dumps(["maintain the target range", "Tom & Jerry"]), "2026-12-01 10:00:00"),
                )
            conn.execute(
                "INSERT INTO signals (document_id, smoothed_tone, prob_cut_50, prob_cut_25, prob_hold, "
                "prob_hike_25, prob_hike_50, created_at) VALUES (2, 0.1, 0.05, 0.1, 0.6, 0.2, 0.05, '2026-12-02 09:00:00')"
            )

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_build_writes_archive_pages_sitemap_and_homepage(self):
        stats = seo.build(self.db, self.out)
        self.assertEqual(stats["statements"], 2)  # synthetic and unanalysed documents are skipped
        self.assertFalse((self.out / "statements" / "2026-06-17").exists())
        self.assertFalse((self.out / "statements" / "2025-01-29").exists())

        page = (self.out / "statements" / "2024-06-12" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<link rel="canonical" href="https://fedwatcher.ellep.it/statements/2024-06-12/">', page)
        self.assertIn("decided to maintain the target range", page)
        self.assertIn("Hold", page)
        self.assertIn("60%", page)
        self.assertIn("Inflation &lt;eased&gt;.", page)  # model text is escaped
        self.assertIn("Tom &amp; Jerry", page)
        self.assertNotIn("media inquiries", page)
        self.assertNotIn("For release at", page)
        self.assertIn('rel="prev" href="/statements/2008-12-16/"', page)

        old = (self.out / "statements" / "2008-12-16" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("official website", old)
        self.assertIn("No nowcast was recorded", old)

        sitemap = (self.out / "sitemap.xml").read_text(encoding="utf-8")
        self.assertEqual(sitemap.count("<url>"), 4)
        self.assertIn("<loc>https://fedwatcher.ellep.it/statements/2024-06-12/</loc><lastmod>2026-12-02</lastmod>", sitemap)

        home = (self.out / "index.html").read_text(encoding="utf-8")
        self.assertIn("Neutral FOMC tone, modal outcome is hold at 60%.", home)
        self.assertIn("FOMC · Jun 12, 2024 · latest read", home)
        self.assertIn('href="/statements/"', home)
        self.assertNotIn("placeholder", home)

    def test_rebuild_is_idempotent_and_prunes_stale_pages(self):
        seo.build(self.db, self.out)
        stale = self.out / "statements" / "1999-01-01"
        stale.mkdir()
        (stale / "index.html").write_text("old", encoding="utf-8")
        stats = seo.build(self.db, self.out)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["removed"], 1)
        self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
