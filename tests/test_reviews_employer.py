"""Employer-review parsing, run against made-up pages in each site's own shape (made_up_reviews.py; no network).
Every parser here is the one reviews.py runs in production."""
import sys
import unittest
from pathlib import Path

import reviews

sys.path.insert(0, str(Path(__file__).resolve().parent))
import made_up_reviews as pages  # noqa: E402


class HelperTests(unittest.TestCase):
    def test_plain_int(self):
        self.assertEqual(reviews._plain_int("1,494 reviews"), 1494)
        self.assertEqual(reviews._plain_int("1700+"), 1700)
        self.assertEqual(reviews._plain_int("163"), 163)
        self.assertEqual(reviews._plain_int("3.787 Bewertungen"), 3787)
        self.assertEqual(reviews._plain_int(""), 0)
        self.assertEqual(reviews._plain_int(None), 0)

    def test_rating_str(self):
        self.assertEqual(reviews._rating_str(2.8), "2.8")
        self.assertEqual(reviews._rating_str(3), "3")
        self.assertEqual(reviews._rating_str("4.0"), "4")
        self.assertEqual(reviews._rating_str("3,3"), "")  # a German decimal is not a float here
        self.assertEqual(reviews._rating_str(""), "")
        self.assertEqual(reviews._rating_str(None), "")

    def test_breakdown(self):
        line = reviews._breakdown([("Bengaluru", 2.9, 1706), ("Mumbai", "3", "177"),
                                   ("Unknown", None, 500), ("No count", 4.0, 0),
                                   ("Thane", 1.3, 6)])
        self.assertEqual(line, "Bengaluru 2.9 (1706) · Mumbai 3 (177) · Thane 1.3 (6)")

    def test_breakdown_caps_at_twelve_largest(self):
        items = [(f"Place {n}", 3.0, n) for n in range(1, 20)]
        line = reviews._breakdown(items)
        self.assertEqual(len(line.split(" · ")), 12)
        self.assertTrue(line.startswith("Place 19 3 (19)"))
        self.assertNotIn("Place 7", line)  # smallest counts fall off

    def test_subratings_keeps_order_drops_unknown(self):
        line = reviews._subratings([("work-life", 2.8), ("culture", None), ("salary", "3.1")])
        self.assertEqual(line, "work-life 2.8 · salary 3.1")

    def test_about_joins_known_facts(self):
        self.assertEqual(reviews._about(["Internet", "", "Bangalore", None]), "Internet · Bangalore")

    def test_next_flight(self):
        page = ('<script>self.__next_f.push([1,"{\\"averageRating\\":4.1}"])</script>'
                '<script>self.__next_f.push([1," broken "]x)</script>')
        self.assertIn("averageRating", reviews._next_flight(page))


class FormatTests(unittest.TestCase):
    def test_extras_lines_follow_the_rating_line(self):
        result = reviews._result("test", "Co", "https://x", "3.4/5", "120 reviews", "", [],
                                 extras=[("about", "Internet · Bangalore"), ("sub-ratings", "work-life 2.8"),
                                         ("by location", ""), ("recent", "3.9 (6 months, 1494)")])
        lines = reviews._format(result).splitlines()
        self.assertEqual(lines[0], "Co")
        self.assertEqual(lines[1], "  3.4/5 | 120 reviews")
        self.assertEqual(lines[2], "  about: Internet · Bangalore")
        self.assertEqual(lines[3], "  sub-ratings: work-life 2.8")
        self.assertNotIn("by location", "\n".join(lines))  # empty extras are dropped
        self.assertEqual(lines[4], "  recent: 3.9 (6 months, 1494)")

    def test_result_without_extras_is_unchanged(self):
        result = reviews._result("test", "Co", "https://x", "4/5", "1 review", "info")
        lines = reviews._format(result).splitlines()
        self.assertEqual(lines[1], "  4/5 | 1 review | info")
        self.assertEqual(len(lines), 3)  # title, rating line, url


class AmbitionBoxTests(unittest.TestCase):
    def setUp(self):
        self.page = pages.ambitionbox_reviews()
        self.overview = pages.ambitionbox_overview()
        self.result = reviews._ambitionbox_result(pages.QUERY, self.page, self.overview, 2,
                                                  "https://www.ambitionbox.com/reviews/lanternhome-reviews")

    def test_overall_rating_line_is_unchanged(self):
        self.assertEqual(self.result["title"], "Lanternhome")
        self.assertEqual(self.result["rating"], "3.0/5")
        self.assertEqual(self.result["count"], "3,100+ employee reviews")

    def test_about_line(self):
        about = dict(self.result["extras"])["about"]
        self.assertEqual(about, "Internet · Bangalore · 5,532 employees · www.lanternhome.example")

    def test_sub_ratings_line(self):
        self.assertEqual(dict(self.result["extras"])["sub-ratings"],
                         "work-life 2.8 · culture 2.8 · job security 2.7 · salary 3.1 · growth 2.6 · "
                         "satisfaction 2.7 · learning 2.8")

    def test_by_location_line(self):
        locations = dict(self.result["extras"])["by location"].split(" · ")
        self.assertEqual(len(locations), 12)
        self.assertEqual(locations[0], "Bengaluru 2.9 (1706)")
        counts = [int(x.rsplit("(", 1)[1].rstrip(")")) for x in locations]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertTrue(all("," not in x and "+" not in x for x in locations))

    def test_by_role_line(self):
        self.assertTrue(dict(self.result["extras"])["by role"]
                        .startswith("Relationship Manager 2.6 (371) · Sales Executive 2.9 (171)"))

    def test_extras_order_matches_the_report_format(self):
        self.assertEqual([label for label, _ in self.result["extras"]],
                         ["about", "sub-ratings", "by location", "by role"])

    def test_reviews_are_positive_then_negative(self):
        self.assertEqual([r["label"] for r in self.result["reviews"]], ["positive", "negative"])

    def test_404_page_has_no_result(self):
        self.assertIsNone(reviews._ambitionbox_result(pages.QUERY, pages.AMBITIONBOX_404,
                                                      "", 2, "https://www.ambitionbox.com/reviews/x-reviews"))

    def test_overview_page_is_recognised_as_a_company_page(self):
        self.assertTrue(reviews._ab_props(self.overview).get("officeLocations"))


class GlassdoorTests(unittest.TestCase):
    def setUp(self):
        self.html = pages.glassdoor_page()
        self.data = pages.GLASSDOOR_DATA
        self.extras = dict(reviews._glassdoor_extras(self.html, self.data))

    def test_employer_is_found_on_the_search_page(self):
        self.assertEqual(reviews.glassdoor_employer(pages.QUERY, pages.GLASSDOOR_SEARCH),
                         ("Lanternhome", "1000001"))

    def test_the_closest_fuzzy_match_wins(self):
        # the signed-out search for 'Larkspur Global Solutions' lists no India entity, only near-misses;
        # the closest one must win over whatever happened to come first on the page
        self.assertEqual(reviews.glassdoor_employer("Larkspur Global Solutions", pages.GLASSDOOR_NEAR_MISSES),
                         ("Larkspur Global Solutions Colombia", "2000003"))

    def test_about_line_has_industry_and_website(self):
        self.assertEqual(self.extras["about"], "Real estate · lanternhome.example")

    def test_sub_ratings_come_from_the_category_block(self):
        self.assertEqual(self.extras["sub-ratings"],
                         "work-life 3.8 · culture 4.1 · salary 4 · growth 4.1 · management 4 · diversity 4.1")

    def test_recent_line_averages_the_trend(self):
        self.assertEqual(self.extras["recent"], "3.9 (6 months, 1494)")

    def test_faq_counts_without_ratings_stay_empty(self):
        self.assertNotIn("by location", self.extras)  # counts exist, per-item ratings do not
        self.assertNotIn("by role", self.extras)

    def test_rating_and_count_regexes_on_the_page(self):
        rating, count = reviews._glassdoor_rating(self.html)
        self.assertEqual(rating.group(1), "4.2")
        self.assertEqual(count.group(1), "1494")


class IndeedTests(unittest.TestCase):
    def setUp(self):
        data = reviews._json_scripts(pages.indeed_page(), "comp-initialData")[0]
        self.result = reviews._indeed_result(pages.QUERY, data, 2, "https://in.indeed.com/cmp/Lanternhome/reviews")

    def test_rating_and_count(self):
        self.assertEqual(self.result["rating"], "3.5/5")
        self.assertEqual(self.result["count"], "51 reviews")
        self.assertEqual(self.result["title"], "Lanternhome")

    def test_sub_ratings_line(self):
        self.assertEqual(dict(self.result["extras"])["sub-ratings"],
                         "work-life 3.6 · culture 3.8 · job security 3.3 · salary 3.6 · management 3.4")

    def test_review_excerpts(self):
        self.assertTrue(self.result["reviews"][0]["text"].startswith("Steady work — Pros: Paid on time"))

    def test_a_different_employer_is_no_result(self):
        data = reviews._json_scripts(pages.indeed_page(), "comp-initialData")[0]
        self.assertIsNone(reviews._indeed_result("Larkspur Global Solutions", data, 2, "https://x"))


class ComparablyTests(unittest.TestCase):
    def test_ratings_from_the_flight_payload(self):
        result = reviews._comparably_result("Northwind Labs", pages.comparably_page("Northwind Labs", 4.1, 7377),
                                            "https://www.comparably.com/companies/northwind-labs")
        self.assertEqual(result["title"], "Northwind Labs")
        self.assertEqual(result["rating"], "4.1/5")
        self.assertEqual(result["count"], "7,377 reviews")
        self.assertEqual(dict(result["extras"])["about"], "northwind.example")
        self.assertEqual(dict(result["extras"])["sub-ratings"], "culture 4 · management 4.1 · salary 4.2")

    def test_a_emptied_profile_is_no_result(self):
        self.assertIsNone(reviews._comparably_result("Lanternhome", pages.comparably_page("Lanternhome", 0, 0),
                                                     "https://www.comparably.com/companies/lanternhome"))


class BlindTests(unittest.TestCase):
    def test_rating_visible_signed_out(self):
        result = reviews._blind_result("Northwind Labs", pages.blind_page(),
                                       "https://www.teamblind.com/company/Northwind-Labs")
        self.assertEqual(result["title"], "Northwind Labs")
        self.assertEqual(result["rating"], "4.2/5")
        self.assertEqual(result["count"], "12,317 reviews")
        self.assertEqual(dict(result["extras"])["about"], "Internet")

    def test_a_different_company_is_no_result(self):
        self.assertIsNone(reviews._blind_result("Sarvam AI", pages.blind_page(), "https://x"))


class KununuTests(unittest.TestCase):
    def test_german_score_and_count_markup(self):
        result = reviews._kununu_result("Marrowstone", pages.KUNUNU,
                                        "https://www.kununu.com/de/marrowstone", 2)
        self.assertIn("Marrowstone", result["title"])
        self.assertEqual(result["rating"], "3.3/5")
        self.assertEqual(result["count"], "3,787 reviews")


class JobBuzzTests(unittest.TestCase):
    def test_the_dead_site_yields_no_result(self):
        """JobBuzz review pages were an Angular shell whose data loaded via XHR;
        the live domain serves a jobs board today, so this must stay a soft miss."""
        self.assertIsNone(reviews._jobbuzz_result("Marrowstone Bank", pages.JOBBUZZ_SHELL,
                                                  "https://jobbuzz.timesjobs.com/review/marrowstone-bank", 2))


if __name__ == "__main__":
    unittest.main()
