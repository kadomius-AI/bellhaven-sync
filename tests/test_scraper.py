"""Offline tests for bellhaven.scraper using reconstructed fixtures."""
import os
import unittest

from bellhaven.scraper import parse_detail, parse_listing, scrape_locations

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
BASE = "https://example.test"


def read(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


def fake_fetch(url):
    path = url.replace(BASE, "")
    if path == "/communities":
        return read("listing_page1.html")
    if path == "/communities?page=2":
        return read("listing_page2.html")
    slug = path.rsplit("/", 1)[-1]
    p = os.path.join(FIX, f"detail_{slug}.html")
    if not os.path.exists(p):
        raise IOError("404 " + url)  # chesterton detail intentionally missing
    return read(f"detail_{slug}.html")


class TestScraper(unittest.TestCase):
    def test_listing_cards_and_next(self):
        cards, nxt = parse_listing(read("listing_page1.html"), BASE + "/communities")
        self.assertEqual(nxt, BASE + "/communities?page=2")
        self.assertEqual([c["name"] for c in cards], ["Bellhaven of Maplewood", "Bellhaven Shores of Erie"])
        self.assertEqual(cards[1]["care_offerings"], ["Assisted Living", "Memory Support"])
        self.assertEqual((cards[1]["city"], cards[1]["state"]), ("Erie", "PA"))

    def test_last_page_has_no_next(self):
        _, nxt = parse_listing(read("listing_page2.html"), BASE + "/communities?page=2")
        self.assertIsNone(nxt)

    def test_detail(self):
        d = parse_detail(read("detail_bellhaven-of-maplewood.html"), "u")
        self.assertEqual(d["address"], "210 Orchard Lane")
        self.assertEqual((d["city"], d["state"], d["zip"]), ("Maplewood", "OH", "44280"))
        self.assertEqual(d["care_offerings"], ["Assisted Living"])
        self.assertEqual(d["phone"], "(614) 250-9447")

    def test_normalization(self):
        d = parse_detail(read("detail_amberly-manor.html"), "u")
        self.assertEqual(d["address"], "4390 Darrow Rd")
        self.assertEqual((d["city"], d["state"], d["zip"]), ("Hudson", "OH", "44236"))

    def test_full_scrape(self):
        locs = scrape_locations(BASE, fetch=fake_fetch)
        self.assertEqual(len(locs), 4)
        keys = {"name", "address", "city", "state", "zip", "care_offerings", "url"}
        for l in locs:
            self.assertTrue(keys <= set(l))
        erie = next(l for l in locs if "Erie" in l["name"])
        self.assertEqual(erie["zip"], "16505")
        self.assertEqual(erie["care_offerings"], ["Assisted Living", "Memory Support"])
        ches = next(l for l in locs if "Chesterton" in l["name"])  # detail failed -> card fallback
        self.assertEqual((ches["city"], ches["state"], ches["zip"]), ("Chesterton", "IN", ""))
        self.assertEqual(ches["care_offerings"], ["Short-Term Rehabilitation & Nursing"])


if __name__ == "__main__":
    unittest.main()
