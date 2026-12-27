"""Made-up employer-review pages for test_reviews_employer.py: invented companies, numbers and reviews in the markup and
JSON shapes the parsers in reviews.py read. Nothing is saved from a live page (those carry other people's reviews, names
and the sites' keys); when a site changes its layout, change the shape here by hand."""
import json

QUERY = "Lanternhome.com"  # how a person types it; the sites call it "Lanternhome"


def _next_data(props: dict) -> str:
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": props}, "page": "/"})}</script>'


def _ld(data) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def _flight(text: str) -> str:
    return f"<script>self.__next_f.push({json.dumps([1, text], separators=(',', ':'))})</script>"


_AB_HEADER = {"companyName": "Lanternhome", "reviewsCount": 3149, "infoTags": [
    {"name": "HQ - Bangalore,Karnataka, India", "type": "headquarters"}, {"id": 31, "name": "Internet"},
    {"name": "5k-10k Employees (India)", "type": "indianEmployeeCount"}]}

AMBITIONBOX_404 = _next_data({})


def ambitionbox_reviews() -> str:
    card = ('<div><h3 data-testid="ReviewCard_{n}_Likes" class="x">Likes</h3><p class="y">{likes}</p>'
            '<h3 data-testid="ReviewCard_{n}_Dislikes" class="x">Dislikes</h3><p class="y">{dislikes}</p></div>')
    return ("<title>Lanternhome Reviews by 3100+ Employees | Rated 3.0/5 | AmbitionBox</title>"
            '<meta name="description" content="Lanternhome is rated 3.0/5, based on 3100+ employee reviews.">'
            + _next_data({"companyHeaderData": _AB_HEADER,
                          "ratingsData": {"workLifeRating": 2.8, "companyCultureRating": 2.8, "jobSecurityRating": 2.7, "compensationBenefitsRating": 3.1,
                                          "careerGrowthRating": 2.6, "workSatisfactionRating": 2.7, "skillDevelopmentRating": 2.8},
                          "topJobProfiles": [{"name": "Sales Executive", "rating": 2.9, "count": 171}, {"name": "Relationship Manager", "rating": 2.6, "count": 371}]})
            + card.format(n=1, likes="The team explains the lease process well to new joiners.", dislikes="Weekend site visits in month-end weeks.")
            + card.format(n=2, likes="Salary arrives on the first.", dislikes="Two managers for one project."))


def ambitionbox_overview() -> str:
    """Fourteen offices, so the twelve-largest cap shows; one without a rating, one with a comma in its count."""
    cities = ["Bengaluru", "Mumbai", "Pune", "Chennai", "Hyderabad", "Delhi", "Noida", "Kolkata", "Thane", "Mysuru", "Kochi", "Jaipur", "Surat"]
    offices = [{"name": c, "avgCompanyRating": 2.9 + n / 10, "reviewsCount": 1706 // (n + 1)} for n, c in enumerate(cities)]
    offices += [{"name": "Unrated Town", "avgCompanyRating": None, "reviewsCount": 900}]
    return "<title>Life at Lanternhome</title>" + _next_data({
        "companyHeaderData": _AB_HEADER, "officeLocations": offices[::-1],
        "companyMetaInformation": {"primaryIndustryName": "Internet", "hq": {"cityState": "Bangalore, Karnataka"}, "indianEmployeeCount": 5532,
                                   "website": "https://www.lanternhome.example/"}})


def glassdoor_search(*employers: tuple) -> str:
    """A company search page: one card per (name, employer id)."""
    cards = [f'<div data-test="company-card"><a class="card" href="/Overview/Working-at-{name.replace(" ", "-")}-EI_IE{eid}.11,19.htm">'
             f'<span class="name">{name}</span></a></div>' for name, eid in employers]
    return "<title>results | Glassdoor</title>" + "".join(cards)


GLASSDOOR_SEARCH = glassdoor_search(("Lanternhome", 1000001), ("Copperfield Systems", 1000002))
# a signed-out search that lists near-misses only, the closest one not first
GLASSDOOR_NEAR_MISSES = glassdoor_search(("Larkspur", 2000001), ("Plus One a Larkspur Company", 2000002), ("Larkspur Global Solutions Colombia", 2000003),
                                         ("Larkspur Global", 2000004))


def glassdoor_page() -> str:
    def qa(question: str, answer: str) -> dict:
        return {"@type": "Question", "name": question, "acceptedAnswer": {"@type": "Answer", "text": answer}}
    rating = {"@context": "https://schema.org/", "@type": "EmployerAggregateRating", "ratingValue": "4.2", "bestRating": "5", "ratingCount": "1494",
              "itemReviewed": {"@type": "Organization", "sameAs": "http://www.lanternhome.example", "name": "Lanternhome"}}
    return ("<title>Lanternhome Reviews | Glassdoor</title>" + _ld(rating) + _ld({"@type": "FAQPage", "mainEntity": [
        qa("What is the company culture like at Lanternhome?", "Employees rate culture at 4.1 out of 5 stars, 26% above similar Real estate companies."),
        qa("What are the top reviewed jobs at Lanternhome?", "Sales Manager (120), Team Leader (80)"),
        qa("What are the top reviewed Lanternhome locations?", "Bengaluru (900), Mumbai (200)")]}))


GLASSDOOR_DATA = {
    "reviews": [{"title": "Good start, long days", "who": "", "rating": "4.0", "pros": "Clear targets and a patient manager.", "cons": "Commute between sites."}],
    "categories": [["Culture and values", "4.1"], ["Diversity and inclusion", "4.1"], ["Career opportunities", "4.1"], ["Senior management", "4.0"],
                   ["Compensation and benefits", "4.0"], ["Work/Life balance", "3.8"]],
    "trend": {"subtitle": "Ratings trend for the last 6 months (1,494 reviews)", "dots": [
        f"{month} 2026: {stars} out of 5 stars" for month, stars in (("Jul", 3.8), ("Aug", 3.9), ("Sept", 3.8), ("Oct", 3.9), ("Nov", 4.1), ("Dec", 4.2))]}}


def indeed_page() -> str:
    data = {"companyPageHeader": {"companyHeader": {"name": "Lanternhome", "rating": 3.5, "reviewCount": 51}},
            "sidebarWidgets": {"companyPageStats": {"overallCompanyRating": {"rating": 3.5, "totalReviewCount": 51},
                                                    "reviewCategories": {"workLifeBalance": 3.6, "culture": 3.8, "jobSecurityAdvancement": 3.3,
                                                                         "compensationBenefits": 3.6, "management": 3.4}}},
            "reviewsList": {"items": [{"title": {"text": "Steady work"}, "overallRating": 4, "pros": {"text": "Paid on time"}, "cons": {"text": "Old laptops"}},
                                      {"title": {"text": "Left after a year"}, "overallRating": 2, "pros": None, "cons": "Targets kept moving"}]}}
    return f'<title>Working at Lanternhome</title><script id="comp-initialData" type="application/json">{json.dumps(data)}</script>'


def comparably_page(name: str, rating: float, count: int) -> str:
    """rating 0 is a claimed profile the site has emptied."""
    cats = [("culture_values", "Culture & Values", 4), ("leadership", "Leadership", 4.1), ("compensation", "Compensation", 4.2)] if rating else []
    payload = json.dumps({"companyName": name, "averageRating": rating, "totalReviewCount": count, "categoryBreakdowns": [
        {"categoryId": n, "categoryKey": key, "categoryName": label, "averageRating": value, "reviewCount": 100} for n, (key, label, value) in enumerate(cats)]},
        separators=(",", ":"))
    org = {"@context": "https://schema.org", "@graph": [{"@type": "Organization", "name": name, "url": "http://www.northwind.example/"}]}
    return f"<title>{name} Reviews | Comparably</title>" + _ld(org) + _flight(f'12:["$","$L9",null,{payload}]\n')


def blind_page() -> str:
    payload = json.dumps({"isLoggedIn": False, "companyName": "Northwind Labs", "industryName": "Internet", "starOverall": "4.2", "reviewCount": 12317},
                         separators=(",", ":"))
    return "<title>Northwind Labs Careers - Blind</title>" + _flight(f'86:["$","$L8e",null,{payload}]\n')


KUNUNU = ("<title>Marrowstone als Arbeitgeber: Gehalt, Karriere, Benefits</title>"
          '<div data-testid="mobile_kununu_score"><div class="score"><span class="value">3,3</span><span class="stars" data-score="3.5"></span></div>'
          '<span class="title">kununu Score</span><span class="helper">3.787 Bewertungen</span></div>')

# JobBuzz served an empty Angular shell whose reviews loaded later; there is nothing to read in it
JOBBUZZ_SHELL = ("<title data-ng-bind=\"pageTitle\">Marrowstone Bank reviews | JobBuzz</title><body data-ng-cloak=\"\">"
                 '<div data-ng-repeat="review in reviews">{{review.text}} {{review.rating}}/5</div></body>')
