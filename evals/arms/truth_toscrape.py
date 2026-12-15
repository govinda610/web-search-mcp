import re
import time
import urllib.parse
import urllib.request


def get(u):
    return urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "eval-truth/1.0"}), timeout=40).read().decode("utf-8", "replace")
T = {}
n, page = 0, 1
while True:
    h = get(f"https://quotes.toscrape.com/tag/love/page/{page}/"); n += h.count('class="quote"')
    if 'class="next"' not in h: break
    page += 1; time.sleep(1)
T["quotes_love"] = n
h = get("https://books.toscrape.com/catalogue/category/books/travel_2/index.html")
prices = [float(p) for p in re.findall(r'price_color">£([\d.]+)<', h)]; titles = re.findall(r'<h3><a [^>]*title="([^"]+)"', h)
T["travel_count"], T["travel_top"] = len(prices), titles[prices.index(max(prices))]
over = 0
for p in range(1, 51):
    over += sum(float(x) > 50 for x in re.findall(r'price_color">£([\d.]+)<', get(f"https://books.toscrape.com/catalogue/page-{p}.html"))); time.sleep(0.5)
T["books_over_50"] = over
print(T, flush=True)
