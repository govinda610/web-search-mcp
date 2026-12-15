import csv
import io
import json
import re
import urllib.request


def get(u):
    return urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "eval-truth/1.0"}), timeout=60).read().decode("utf-8", "replace")
T = {}
c = get("https://raw.githubusercontent.com/datasets/population/main/data/population.csv")
T["csv_bytes"] = len(c)
T["india_2020"] = [r for r in csv.DictReader(io.StringIO(c)) if r.get("Country Name") == "India" and r.get("Year") == "2020"]
q = urllib.parse.quote('ti:"speculative decoding" AND submittedDate:[202611010000 TO 202612010000]') if False else None
import urllib.parse

q = urllib.parse.quote('ti:"speculative decoding" AND submittedDate:[202611010000 TO 202612010000]')
a = get(f"http://export.arxiv.org/api/query?search_query={q}&max_results=1")
T["arxiv_nov"] = re.search(r"<opensearch:totalResults[^>]*>(\d+)<", a).group(1)
r = json.loads(get("https://api.github.com/repos/pola-rs/polars/releases/latest")); T["polars"] = (r["tag_name"], r["published_at"])
rs = json.loads(get("https://api.github.com/repos/fastapi/fastapi/releases?per_page=5")); T["fastapi5"] = [(x["tag_name"], x["published_at"][:10]) for x in rs]
s = get("https://releases.ubuntu.com/24.04/SHA256SUMS"); T["ubuntu_sha"] = [l for l in s.splitlines() if "desktop-amd64.iso" in l]
print(json.dumps(T, indent=1))
