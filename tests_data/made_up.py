"""Made-up job-board pages for the offline parser tests. Every company, person, job and id here is invented; only the
markup and JSON shapes follow the real sites, since that is what the parsers read. Nothing is saved from a live page:
real pages carry the sites' keys, session ids and the address of whoever saved them. Keep it that way: when a site
changes its layout, change the shape here by hand."""
import html as htmllib
import json

COMPANIES = ["Northwind Labs", "Bluepine Analytics", "Copperfield Systems", "Larkspur Health", "Tidewater Robotics",
             "Quillfeather Media", "Marrowstone Bank", "Kestrel Works", "Lanternhome", "Saffron Freight"]
TITLES = ["Data Scientist", "Senior Data Scientist", "Machine Learning Engineer", "Data Analyst", "Analytics Engineer",
          "Research Scientist", "Data Engineer", "Applied Scientist", "Decision Scientist", "Staff Data Scientist"]
LONG_TEXT = ("You will turn messy operational records into forecasts that planners trust, own the pipeline from raw "
             "tables to a weekly report, and explain the results to people who do not write code. ")


def company(n: int) -> str:
    return COMPANIES[n % len(COMPANIES)]


def title(n: int) -> str:
    return TITLES[n % len(TITLES)]


def slug(text: str) -> str:
    return "-".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def next_data(props: dict) -> str:
    """A Next.js page with its props in __NEXT_DATA__."""
    return ('<html><body><div id="__next"></div><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"pageProps": props}, "page": "/"}) + "</script></body></html>")


def flight(*chunks: str) -> str:
    """A Next.js App Router page: React Server Components text streamed in self.__next_f.push calls."""
    return "<html><body>" + "".join(f"<script>self.__next_f.push({json.dumps([1, c], separators=(",", ":"))})</script>" for c in chunks) + "</body></html>"


def data_page(component: str, props: dict) -> str:
    """A Y Combinator / Work at a Startup page: escaped JSON in a data-page attribute."""
    return f'<div id="app" data-page="{htmllib.escape(json.dumps({"component": component, "props": props}))}"></div>'


def ld_json(data) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def job_posting(name: str, org: str, city: str, **extra) -> dict:
    return {"@context": "https://schema.org/", "@type": "JobPosting", "title": name,
            "description": f"<p>{LONG_TEXT * 3}</p><ul><li>Python</li><li>SQL</li></ul>", "datePosted": "2026-12-04",
            "employmentType": "FULL_TIME", "hiringOrganization": {"@type": "Organization", "name": org},
            "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", "addressLocality": city}}, **extra}


# ---------------------------------------------------------------- country boards (jobs_country)

def reed_page(count: int = 25) -> str:
    rows = [{"jobDetail": {"jobId": 1000 + n, "jobTitle": title(n), "displayDate": "2026-12-04T16:04:36", "ouName": company(n),
                           "displayLocationName": "London", "salaryFrom": 45000 + n * 1000, "salaryTo": 55000 + n * 1000},
             "profileName": company(n), "url": f"/jobs/{slug(title(n))}/{1000 + n}"} for n in range(count)]
    return next_data({"searchResults": {"jobs": rows}})


def reed_job() -> str:
    return "<html><body>" + ld_json(job_posting("Data Scientist", "Northwind Labs", "London")) + "</body></html>"


def seek_page(count: int = 32) -> str:
    """Seek's result cards: hashed class names, stable data-automation markers."""
    cards = [f'<article class="_1a2b3c0"><h3><a href="/job/{9000 + n}?type=standard" class="_1a2b3c1" id="job-title-{9000 + n}" '
             f'data-automation="jobTitle" target="_self">{title(n)}</a></h3><span>at<!-- --> </span>'
             f'<a href="/{slug(company(n))}-jobs" title="Jobs at {company(n)}" data-automation="jobCompany">{company(n)}</a>'
             '<span data-automation="jobCardLocation"><a href="/in-Sydney" data-automation="jobLocation">Sydney NSW</a></span>'
             '<span data-automation="jobSalary">$120,000 – $140,000 per year</span>'
             '<span data-automation="jobShortDescription">Forecasts for planners.</span>'
             f'<span data-automation="jobListingDate">{n + 1}d ago</span></article>' for n in range(count)]
    return "<html><body>" + "".join(cards) + "</body></html>"


def _seek_state(state: dict) -> str:
    return ('<html><body><script data-automation="server-state">\n    window.SEEK_CONFIG = {"brand":"made-up"};\n'
            f"    window.SEEK_REDUX_DATA = {json.dumps(state)};\n    window.SEEK_APP_CONFIG = {{}};\n</script></body></html>")


def jobstreet_page(count: int = 30) -> str:
    rows = [{"id": str(8000 + n), "title": title(n), "companyName": company(n), "advertiser": {"id": "1", "description": company(n)},
             "listingDate": f"2026-12-{14 - n % 10:02d}T04:59:09.000Z", "listingDateDisplay": "13h ago", "salaryLabel": "",
             "locations": [{"countryCode": "SG", "label": "Central Region"}]} for n in range(count)]
    return _seek_state({"results": {"results": {"jobs": rows}}})


def seek_job() -> str:
    return _seek_state({"jobdetails": {"result": {"job": {
        "id": "9100", "title": "A-Grade Electrician | $110K–$140K | Vehicle", "content": f"<p>{LONG_TEXT}</p>",
        "advertiser": {"id": "2", "name": "Copperfield Systems"}, "location": {"label": "Hallam, Melbourne VIC"},
        "salary": {"label": "$110,000 – $140,000 per year"}, "workTypes": {"label": "Full time"}}}}})


def dice_page(count: int = 20) -> str:
    rows = [{"id": f"{n:032x}", "guid": f"00000000-0000-4000-8000-{n:012d}", "title": title(n), "companyName": company(n),
             "detailsPageUrl": f"https://www.dice.com/job-detail/00000000-0000-4000-8000-{n:012d}", "employmentType": "Contract",
             "jobLocation": {"city": "New York", "region": "NY", "displayName": "New York, New York, USA"},
             "postedDate": "2026-12-10T00:10:04Z", "salary": "$70 - $80 per hour", "summary": LONG_TEXT, "isRemote": n % 3 == 0}
            for n in range(count)]
    tree = '3a:["$","$L8c",null,' + json.dumps({"jobList": {"data": rows}}) + "]\n"
    return flight('8b:"JobSearchSplitView"\n', tree[:900], tree[900:])  # the stream cuts anywhere, mid-object included


def bayt_page(count: int = 20) -> str:
    cards = [f'<li data-js-job class="col is-12" data-job-id="{5000 + n}">\n<h2 class="t-large-d">\n'
             f'<a data-automation-is_aggregated="0" data-automation-is_external="1" data-js-aid="jobID" data-js-link '
             f'href="/en/uae/jobs/{slug(title(n))}-{5000 + n}/" target="_blank" title="{title(n)}">{title(n)}</a>\n</h2>\n'
             f'<div class="job-company-location-wrapper">\n<div><a class="t-default" target="_blank" '
             f'href="/en/company/{slug(company(n))}-{n}/">{company(n)}</a></div>\n</div>\n<dl class="dlist">\n'
             '<dt class="p0 m20r jb-label-location"><i class="icon is-location"></i> <a href="/en/uae/"><span>Abu Dhabi</span></a>, '
             '<a href="/en/uae/"><span>UAE</span></a></dt>\n<dt class="p0 m20r jb-label-remote"><i class="icon is-home"></i> Hybrid</dt>\n'
             f'</dl>\n<span id="jb-date-{5000 + n}" data-automation-jobActiveDate="{1796000000 + n * 86400}">\n5 days ago </span>\n</li>\n'
             for n in range(count)]
    return '<section><ul id="results">\n' + "".join(cards) + "</ul></section>"


def mycareersfuture_answer(count: int = 3) -> dict:
    return {"results": [{"title": title(n), "postedCompany": {"name": company(n)}, "hiringCompany": None, "salary": {"minimum": 7000, "maximum": 11000, "type": {"salaryType": "Monthly"}},
                         "address": {"districts": [{"location": "Islandwide" if n else "D01 Raffles Place"}]}, "skills": [{"skill": "Python"}],
                         "metadata": {"newPostingDate": "2026-12-30", "jobDetailsUrl": f"https://www.mycareersfuture.gov.sg/job/engineering/{slug(title(n))}-{n:032x}"}} for n in range(count)]}


def naukrigulf_answer(count: int = 3) -> dict:
    return {"Jobs": [{"Job": {"Designation": title(n), "Company": {"Name": company(n)}, "Location": "Dubai - United Arab Emirates", "LatestPostedDate": str(1798002000 + n * 86400),
                              "Experience": {"Min": "4", "Max": "9"}, "keywords": "Python,SQL", "JdURL": f"https://www.naukrigulf.com/{slug(title(n))}-jobs-in-dubai-uae-in-x-4-to-9-years-n-cd-1-jid-{900 + n}"}} for n in range(count)]}


def gulftalent_page(count: int = 3) -> str:
    rows = [f'<tr class="content-visibility-auto"><td><p><a class="ga-job-click" href="/uae/jobs/{slug(title(n))}-{600000 + n}" >\n {title(n)}\n</a>\n<span class="gt-icon-box"></span></p>\n{company(n)}\n</td>'
            '<td><a href="/uae/jobs/city/abu-dhabi"><span title="Abu Dhabi, UAE">\nAbu Dhabi</span></a></td><td class="col-sm-4">\n26 Dec\n</td></tr>\n' for n in range(count)]
    return "<table><thead><tr><th>Position</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"


def hellowork_page(count: int = 12) -> str:
    cards = [f'<li data-id-storage-target="item"\n    data-id-storage-item-id="{7000 + n}">\n<header>'
             f'<a href="/fr-fr/emplois/{7000 + n}.html"\n   data-cy="offerTitle" title="{title(n)} H/F - {company(n)}">\n'
             f'<h3><p class="typo-l">{title(n)} H/F</p>\n<span class="inline typo-s">{company(n)}</span></h3></a></header>\n'
             '<div data-cy="localisationCard">\n    Paris - 75\n</div>\n<div data-cy="contractCard">\n    CDI\n</div>\n'
             f'<div class="typo-s text-grey-500 pl-1">il y a {n + 1} jours</div></li>\n' for n in range(count)]
    return "<ul>\n" + "".join(cards) + "</ul>"


def hellowork_job() -> str:
    """Its JSON-LD sits in script tags whose type is HTML-escaped; the site's own WebSite block comes first."""
    blocks = [{"@context": "https://schema.org", "@type": "WebSite", "name": "Hellowork"},
              job_posting("Data Scientist H/F", "Marrowstone Bank", "Paris", employmentType="CDI")]
    return "".join(f'<script type="application/ld&#x2B;json">\n{json.dumps(b)}\n</script>\n' for b in blocks)


# ---------------------------------------------------------------- freelance boards (jobs_freelance)

UPWORK_JOB_URL = "https://www.upwork.com/jobs/Machine-Learning-project_~020000000000000000001/"
GURU_JOB_URL = "https://www.guru.com/jobs/label-street-photos/2000000"


def upwork_search(count: int = 10) -> str:
    tiles = []
    for n in range(count):
        pay = ('<li data-test="job-type-label"><strong>Hourly: $20.00 - $38.00 </strong></li>' if n % 2 == 0 else
               '<li data-test="job-type-label"><strong>Fixed price</strong></li><li data-test="is-fixed-price">'
               '<strong class="mr-1">Est. budget:</strong><strong data-v-1>$500.00</strong></li>')
        tiles.append(f'<article class="job-tile air3-card" data-ev-job-uid="{100 + n}" data-ev-position="{n}" data-v-1><!---->'
                     f'<small data-test="job-pubilshed-date"><span>Posted {n + 2} minutes ago</span></small><h2 class="h5">'
                     f'<a class="air3-link" href="/jobs/{title(n).replace(" ", "-")}_~02{n:019d}/?referrer_url_path=/nx/search/jobs/" '
                     f'data-test="job-tile-title-link" data-v-1><!--[--><span data-v-1>{title(n)} for a small shop</span><!--]--></a></h2>'
                     f'<ul>{pay}<li data-test="experience-level"><strong>Expert</strong></li></ul><p>{LONG_TEXT}</p>'
                     '<button class="air3-token" data-test="token" type="button"><span class="">Python</span></button>'
                     '<button class="air3-token" data-test="token" type="button"><span class="">Forecasting</span></button></article>')
    return "<html><body><section>" + "".join(tiles) + "</section></body></html>"


def guru_search(count: int = 20) -> str:
    records = [f'<div class="record jobRecord" data-gid="{2000 + n}">\n<div class="jobRecord__meta">\n Posted\n <strong>{n + 5} mins ago</strong>\n'
               ' &middot;\n <strong class="toolTip">1 Quote Received</strong>\n</div>\n<h2 class="jobRecord__title jobRecord__title--changeVisited">\n'
               f'<a v-pre href="/jobs/{slug(title(n))}/{2000 + n}&SearchUrl=search.aspx?">{title(n)}</a>\n</h2>\n<div class="jobRecord__budget">\n'
               '<strong>Fixed Price</strong><span class="pipeDivider"> | </span> <strong>$500-$1k</strong>\n</div>\n'
               '<a href="/d/jobs/c/programming-development/skill/machine-learning/">Machine Learning</a></div>\n' for n in range(count)]
    return "<html><body>" + "".join(records) + '<div id="load_more_job"></div></body></html>'


def freelance_pages() -> dict:
    """name -> {url, text} for every page and API answer the freelance readers ask for."""
    truelancer = [{"id": n, "title": title(n), "city": "Pune" if n % 2 else None, "countryObj": {"name": "India"} if n % 2 else None,
                   "created_at": "2026-12-15T05:56:00.000000Z", "addon_location": 0, "jobTypeName": "Hourly" if n % 2 else "Fixed Price",
                   "link": f"https://www.truelancer.com/freelance-project/{slug(title(n))}-{n}", "budget": 3,
                   "skills": [{"id": 1, "name": "Python", "tag": "Python"}]} for n in range(8)]
    alignerr = [{"id": f"gig-{n}", "title": name, "description": text, "pay": pay, "location": "Remote", "applyUrl": f"/jobs/gig-{n}",
                 "category": "Coding"} for n, (name, text, pay) in enumerate([
                     ("Quantitative Developer: review AI-written pricing code", "Check formulas in generated code.", "$75-250/hr"),
                     ("Chemistry Reviewer", "Grade answers to lab questions.", "$40-60/hr")])]
    freelancer = [{"id": n, "title": title(n), "seo_url": f"python/{slug(title(n))}-{n}", "currency": {"code": "USD", "sign": "$"},
                   "submitdate": 1797300000 + n, "type": "hourly" if n % 2 else "fixed", "budget": {"minimum": 250.0, "maximum": 750.0},
                   "jobs": [{"id": 292, "name": "Machine Learning (ML)"}]} for n in range(8)]
    return {
        "upwork_search": {"url": "https://www.upwork.com/nx/search/jobs/?q=data+scientist", "text": upwork_search()},
        "upwork_job": {"url": UPWORK_JOB_URL, "text": ld_json(job_posting("Machine Learning project", "Upwork", "", jobLocationType="TELECOMMUTE"))},
        "guru_search": {"url": "https://www.guru.com/d/jobs/?q=machine+learning", "text": guru_search()},
        "guru_job": {"url": GURU_JOB_URL, "text": ld_json(job_posting("Label street photos", "Guru", "", skills="android, photography"))},
        "truelancer_search": {"url": "https://www.truelancer.com/freelance-jobs?search=machine+learning",
                              "text": next_data({"data": {"projects": {"data": truelancer}}})},
        "alignerr_jobs": {"url": "https://www.alignerr.com/jobs", "text": next_data({"initialJobs": alignerr})},
        "freelancer_search": {"url": "https://www.freelancer.com/api/projects/0.1/projects/active/?limit=25&offset=0&jobs=true",
                              "text": json.dumps({"status": "success", "result": {"projects": freelancer}})}}


# ---------------------------------------------------------------- global boards (jobs_global)

def was_search() -> dict:
    rows = [("Principal Backend Engineer, Python", "Northwind Labs", "United States / Remote (United States)", "$170K - $230K"),
            ("Senior Backend Engineer, Python", "Copperfield Systems", "San Francisco, CA, US", "$150K - $190K"),
            ("Python Data Engineer", "Bluepine Analytics", "Remote", "$120K - $150K"),
            ("Python Developer", "Kestrel Works", "Remote (Anywhere)", ""),
            ("ML Engineer, Python", "Tidewater Robotics", "Remote (India)", "$60K - $90K"),
            ("Product Designer", "Quillfeather Media", "New York, NY, US", "$110K - $140K")]
    return {"jobs": [{"id": 101 + n, "title": t, "companyName": c, "location": loc, "salary": pay, "jobType": "Full-time",
                      "roleType": "Backend"} for n, (t, c, loc, pay) in enumerate(rows)]}


def was_job() -> str:
    return data_page("JobDetailV2Page", {
        "job": {"id": 101, "title": "Principal Backend Engineer, Python", "salaryRange": "$170K - $230K", "equityRange": "0.05% - 0.10%",
                "location": "United States / Remote (United States)", "jobType": "Full-time", "minExperience": "6+ years",
                "skills": ["Python"], "interviewProcessHtml": None,
                "descriptionHtml": f"<p>{LONG_TEXT}</p>\n<p></p><p>We are looking for</p><ul><li>• Python in production</li><li>SQL</li></ul>"},
        "company": {"name": "Northwind Labs", "batch": "S18", "url": "http://northwind.example", "teamSize": 68, "industry": "Logistics"}})


YC_JOB_PATH = "/companies/tidewater/jobs/abc123-research-engineer-grippers"


def _yc_row(name: str, org: str, n: int, **extra) -> dict:
    return {"id": n, "title": name, "url": f"/companies/{slug(org)}/jobs/x{n}-{slug(name)}", "companyName": org, "location": "San Francisco, CA, US",
            "type": "Full-time", "visa": "Will sponsor", "salaryRange": "$125K - $175K", "equityRange": "0.25% - 1.25%",
            "minExperience": "3+ years", "skills": [], "roleSpecificType": "Research", "companyOneLiner": "Tools for warehouses",
            "createdAt": f"{n} days", **extra}


def yc_science() -> str:
    first = _yc_row("Research Engineer, Grippers", "Tidewater Robotics", 1, url=YC_JOB_PATH, createdAt="4 months")
    rest = ["Data Scientist", "Senior Data Scientist", "Computational Biologist", "Data Analyst", "Perception Engineer"]
    return data_page("WaasJobListingsPage", {"jobPostings": [first] + [_yc_row(t, company(n), n + 2) for n, t in enumerate(rest)]})


def yc_landing(count: int = 12) -> str:
    return data_page("WaasLandingPage", {"jobsCount": "thousands", "jobPostings": [_yc_row(title(n), company(n), n + 1) for n in range(count)]})


def yc_job() -> str:
    text = f"**About the role**\n\n{LONG_TEXT * 3}\n\n**You have**\n\n- Built a gripper that did not drop things\n- Written tests for it"
    return data_page("WaasShowJobPage", {
        "job": _yc_row("Research Engineer, Grippers", "Tidewater Robotics", 1, url=YC_JOB_PATH, createdAt="4 months", description=text),
        "company": {"name": "Tidewater Robotics", "batch_name": "W24", "website": "https://www.tidewater.example/", "team_size": 4}})


def _rrs_row(name: str, org: str, day: int, **extra) -> dict:
    return {"id": day, "created_at": f"2026-12-{day:02d}T03:58:02+00:00", "roleTitle": name, "slug": slug(name) + "-remote", "location": "United States",
            "locationType": "remote", "employmentType": "full-time", "isMidLevel": False, "isSenior": True, "salaryRange": None,
            "salaryEstimate": None, "techStack": ["Python", "Docker"], "company": {"name": org, "slug": slug(org), "employeeRange": "1001,5000"}, **extra}


def rrs_search() -> str:
    return next_data({"initialJobOpenings": [
        _rrs_row("Software Engineer – Python/Typescript", "Northwind Labs", 10, employmentType="contract", isMidLevel=True),
        _rrs_row("Python Developer", "Bluepine Analytics", 9, salaryEstimate={"minUsd": 176000, "maxUsd": 194000}),
        _rrs_row("Senior Python Engineer", "Larkspur Health", 8, location="Anywhere",
                 salaryRange={"min": 115000, "salaryHumanReadableText": "$115,000 - $165,000 per year"}),
        _rrs_row("Python Data Engineer", "Kestrel Works", 7, location="India"),
        _rrs_row("Python Platform Lead", "Saffron Freight", 6, location="Germany", isSenior=False, isLead=True)]})


RRS_JOB_URL = "https://www.remoterocketship.com/company/kestrel-works/jobs/senior-python-genai-remote/"
RRS_APPLY_URL = "https://careers.kestrel.example/jobs/senior-python-genai"


def rrs_job() -> str:
    return next_data({"jobOpening": _rrs_row(
        "Senior Python – GenAI", "Kestrel Works", 14, url=RRS_APPLY_URL, location="Argentina", techStack=["Docker", "Kubernetes", "Python"],
        roleDescription="• Build agent workflows with Python and LangGraph\n• Keep them running", roleRequirements="• Five years of Python",
        benefits="", salaryEstimate={"minUsd": 50000, "maxUsd": 55000},
        company={"name": "Kestrel Works", "slug": "kestrel-works", "employeeRange": "5001,10000", "homePageURL": "https://kestrel.example/"})})


def _fdw_card(name: str, org: str, where: str, age: str, stamp: str, pay: str = "") -> str:
    salary = f'<span class="whitespace-nowrap px-1 font-bold text-ink">{pay}</span>' if pay else ""
    return (f'<div data-testid="job-card" class="group relative grid"><h3 class="text-ink"><a class="underline" href="/job/{slug(name)}-at-{slug(org)}">'
            f'<span aria-hidden="true" class="absolute"></span>{name}</a></h3><p class="mt-0.5"><a class="font-semibold text-ink" '
            f'href="/company/{slug(org)}">{org}</a> · {where}</p><time dateTime="{stamp}" class="text-sm">{age}</time>'
            '<span class="rounded-full" data-testid="schedule-tag"><svg></svg><span class="inline-flex"><span>4 Day Work Week</span></span></span>'
            f"{salary}</div>")


def fdw_page() -> str:
    return ("<html><body>" + _fdw_card("Senior Field Officer", "Larkspur Health", "Remote · Nairobi, Kenya", "5d", "2026-12-08T21:11:05.000Z", "$2,500 – $3,000")
            + _fdw_card("Data Analyst", "Bluepine Analytics", "Remote · UK", "1w", "2026-12-06T09:00:00.000Z", "£40,000 – £50,000")
            + _fdw_card("Data Engineer", "Marrowstone Bank", "Hybrid · Torino or Milano", "2w", "2026-11-29T09:00:00.000Z")
            + _fdw_card("Studio Manager", "Quillfeather Media", "Remote · Canada", "1mo", "2026-11-12T09:00:00.000Z") + '<div data-landing-row="1"></div></body></html>')


def fdw_remote_page() -> str:
    return ("<html><body>" + _fdw_card("Programme Coordinator", "Saffron Freight", "Remote · USA", "3d", "2026-12-11T09:00:00.000Z", "$60,000 – $70,000")
            + _fdw_card("Pastry Chef Trainer", "Lanternhome", "Remote · France", "6d", "2026-12-08T09:00:00.000Z") + "</body></html>")


def _builtin_card(n: int, name: str, org: str, posted: str, arrangement: str, place: str, level: str) -> str:
    fact = '<span class="font-barlow text-gray-04">{}</span>'
    if isinstance(place, list):  # several places sit in a tooltip, escaped twice
        tip = htmllib.escape("".join(f"<div class='text-truncate'>{p}</div>" for p in place))
        where = f'<span class="font-barlow text-gray-04 text-decoration-underline" data-bs-toggle="tooltip" data-bs-title="{tip}">{len(place)} Locations</span>'
    else:
        where = fact.format(place)
    return (f'<div id="job-card-{n}" data-id="job-card" class="job-bounded-responsive"><a href="/company/{slug(org)}" data-id="company-title" '
            f'class="font-barlow"><span>{htmllib.escape(org)}</span></a><h2><a href="/job/{slug(name)}/{n}" target="_blank" data-id="job-card-title" '
            f'data-alias="/job/{slug(name)}/{n}" class="text-break">{name}</a></h2><span class="fs-xs fw-bold bg-gray-01 rounded-1">'
            f'<i class="fa-regular fa-clock"></i>{posted}</span>{fact.format(arrangement)}<div>{where}</div>{fact.format(level)}</div>')


def builtin_page() -> str:
    return ("<html><body>" + _builtin_card(301, "Data Scientist", "Ærø & Søn Foods", "3 Days Ago", "Remote or Hybrid", "India", "Mid level")
            + _builtin_card(302, "Senior Data Scientist", "Bluepine Analytics", "5 Days Ago", "Remote", "USA", "Senior level")
            + _builtin_card(303, "Data Science Manager", "Marrowstone Bank", "Reposted 4 Months Ago", "Remote", "United Kingdom", "Expert/Leader")
            + '<div id="search-results-bottom"></div></body></html>')


def builtin_fresh_page() -> str:
    return ("<html><body>" + _builtin_card(311, "Data Engineer", "Kestrel Works", "An Hour Ago", "Remote", "India", "Mid level")
            + _builtin_card(312, "Data Analyst", "Northwind Labs", "Reposted Yesterday", "Remote", "India", "Entry level")
            + _builtin_card(313, "Lead Engineer, Growth", "Quillfeather Media", "2 Days Ago", "Remote", ["Greece", "Norway", "Chile"], "Senior level")
            + "</body></html>")


def wellfound_page(names: list) -> str:
    """The Apollo cache of a role page: startups that reference their job listings by id."""
    state = {"ROOT_QUERY": {"__typename": "Query"}}
    for n, name in enumerate(names):
        state[f"StartupResult:{n}"] = {"__typename": "StartupResult", "id": str(n), "name": company(n), "highConcept": "Tools for warehouses",
                                       "highlightedJobListings": [{"__ref": f"JobListingSearchResult:{500 + n}"}]}
        state[f"JobListingSearchResult:{500 + n}"] = {
            "__typename": "JobListingSearchResult", "id": str(500 + n), "title": name, "slug": slug(name), "jobType": "full-time", "remote": True,
            "liveStartAt": 1795996800 - n * 86400, "locationNames": ["Charlotte"], "acceptedRemoteLocationNames": ["United States"],
            "compensation": "$72k – $120k", "yearsExperienceMin": 2}
    return next_data({"apolloState": {"data": state}})


WELLFOUND_ROLE = ["Data Scientist", "Senior Data Scientist", "Product Data Scientist", "Data Science Lead"]
WELLFOUND_ALL = WELLFOUND_ROLE + ["Head Chef", "Account Executive", "Office Manager"]


# ---------------------------------------------------------------- remote boards (jobs_remote)

WWR_CARDS = [("Senior Data Scientist (R100)", "Northwind Labs", "20d", "Asia Only"), ("Data Scientist", "Bluepine Analytics", "2d", "Anywhere in the World"),
             ("Data Science Manager", "Larkspur Health", "4d", "USA Only"), ("Applied Scientist, Data", "Kestrel Works", "4d", "Europe Only"),
             ("Data Platform Engineer", "Copperfield Systems", "5d", "Latin America Only"), ("Data Analyst", "Marrowstone Bank", "5d", "🇩🇪 Germany"),
             ("Lead Data Scientist", "Saffron Freight", "3 weeks ago", "Anywhere in the World")]


def wwr_search() -> str:
    """The first <li> links to a category in the menu, the third is an advert: neither is a job card."""
    cards = [f'<li class="feature"><a href="/remote-jobs/{slug(org)}-{slug(name)}"><div class="new-listing"><h3 class="new-listing__header__title">'
             f'<span class="new-listing__header__title__text">{name}</span></h3><p class="new-listing__header__icons__date"> {age} </p>'
             f'<p class="new-listing__company-name"> {org} <img alt="" src="/new.svg"/></p><div class="new-listing__categories">'
             f'<p class="new-listing__categories__category"> Full-Time </p><p class="new-listing__categories__category"> {region} </p></div></div></a></li>'
             for name, org, age, region in WWR_CARDS]
    cards.insert(1, '<li class="feature--ad"><a href="/listing_ads/1/click"><div class="new-listing">Advert</div></a></li>')
    return '<ul><li><a href="/remote-jobs/search">All jobs</a></li>' + "".join(cards) + "</ul>"


def wwr_job() -> str:
    item = '<li class="lis-container__job__sidebar__job-about__list__item">{}</li>'
    return ('<a href="/company/kestrel-works"><div class="hero__company-logo" alt="Kestrel Works is hiring a remote Backend Engineer (Python) at We Work Remotely."></div></a>'
            '<h1 class="lis-container__header__hero__company-info__title"> Backend Engineer (Python) </h1><span>Posted 19 days ago</span>'
            '<div class="lis-container__job__content__description"><p>Kestrel Works is the kind of place that writes things down.</p>'
            f'<p>{LONG_TEXT * 6}</p></div><div class="lis-container__job__content__description__hr"></div><ul>'
            + item.format("Posted on <span>25 Nov 2026</span>") + item.format("Job type <a href='/x'><span>Full-Time</span></a>")
            + item.format("Country <span>🇨🇦 Canada 🇮🇳 India (This job is GeoLocked)</span>") + "</ul>")


def working_nomads() -> list:
    rows = [("Senior Vue Developer", "Quillfeather Media", "vuejs,typescript", "Europe, Latin America, Asia-Pacific, the U.S., Canada"),
            ("Machine Learning Engineer", "Tidewater Robotics", "python,ml", "Anywhere"), ("Support Lead", "Lanternhome", "support", "USA")]
    return [{"url": f"https://www.workingnomads.com/job/go/{n}/", "title": t, "company_name": c, "category_name": "Development", "tags": tags,
             "location": loc, "pub_date": f"2026-12-{10 - n:02d}T08:12:10-05:00", "description": f"<p>{LONG_TEXT}</p>"}
            for n, (t, c, tags, loc) in enumerate(rows)]


def jobicy() -> dict:
    rows = [("IT Systems Engineer II", "Northwind Labs", 123300, 188100), ("Principal Portfolio Manager", "Larkspur&#8217;s Kitchen", 145000, 165000),
            ("Content Editor", "Quillfeather Media", None, None)]
    return {"apiVersion": "2", "jobCount": len(rows), "jobs": [
        {"id": 100 + n, "url": f"https://jobicy.com/jobs/{100 + n}-{slug(t)}", "jobTitle": t, "companyName": c, "jobIndustry": ["Operations"],
         "jobType": ["Full-Time"], "jobGeo": "USA", "jobExcerpt": "Keep the lights on.", "pubDate": "2026-12-10T10:12:32+00:00", "salaryMin": low,
         "salaryMax": high, "salaryCurrency": "USD", "salaryPeriod": "yearly"} for n, (t, c, low, high) in enumerate(rows)]}


# ---------------------------------------------------------------- Indian boards (jobs_india3)

TIMESJOBS_URL = "https://www.timesjobs.com/job-detail/principal-data-systems-engineer-northwind-bengaluru-jobid-made-up==&source=srp"
UNSTOP_URL = "https://unstop.com/jobs/crm-executive-saffron-freight-4001"
INTERNSHIP_URL = "https://internshala.com/internship/detail/quality-analyst-internship-in-bangalore-at-lanternhome1"
EXPIRED_JOB_URL = "https://internshala.com/job/details/data-associate-job-in-bangalore-at-bluepine2"  # its /detail/ spelling has the posting


def timesjobs_list() -> str:
    return json.dumps({"jobs": [{"jobId": str(n), "title": title(n), "company": company(n), "location": "Bengaluru", "jobType": "On-site",
                                 "jobDetailUrl": f"https://www.timesjobs.com/job-detail/{slug(title(n))}-{n}", "postDate": f"2026-12-{14 - n:02d}",
                                 "skills": "Python, SQL, Forecasting", "experienceFrom": 3, "experienceTo": 6, "lowSalary": 800000 if n else -1,
                                 "highSalary": 1200000 if n else -1} for n in range(6)]})


def timesjobs_job() -> str:
    text = ("Jobs\nLogin\nPrincipal Data Systems Engineer\nNorthwind Labs14-12-2026\nBengaluru\n6 - 10 Years\nAs per industry standard\nApply \n"
            f"Job Description\nPrincipal Data Systems Engineer\n\nLocation: Bengaluru\n\n{LONG_TEXT}")
    posting = job_posting("Principal Data Systems Engineer role at Northwind Labs", "Northwind Labs", "Bengaluru", datePosted="2026-12-14T19:18:27.061Z")
    return json.dumps({"ld": json.dumps(posting), "h1": "Principal Data Systems Engineer", "text": text})


def unstop_list() -> str:
    rows = [("CRM Executive", "Saffron Freight", "Bangalore"), ("Sales Executive", "Lanternhome", "Bangalore"),
            ("Marketing Executive", "Quillfeather Media", "Pune"), ("Full Stack Developer", "Kestrel Works", "Bangalore")]
    return json.dumps({"data": {"data": [
        {"id": 4001 + n, "title": t, "public_url": f"jobs/{slug(t)}-{slug(c)}-{4001 + n}", "approved_date": f"2026-12-{14 - n:02d} 19:16:05 GMT+0530",
         "organisation": {"id": n, "name": c}, "locations": [{"id": n, "city": city, "country": "India"}],
         "required_skills": [{"id": 1, "skill": "Excel", "skill_name": "Excel"}],
         "jobDetail": {"min_salary": 400000, "max_salary": 600000, "type": "in_office", "timing": "full_time"}} for n, (t, c, city) in enumerate(rows)]}})


def unstop_job() -> str:
    return json.dumps({"data": {"competition": {
        "id": 4001, "title": " CRM Executive", "details": f"<p><strong>Saffron Freight is hiring</strong></p>\n<p>{LONG_TEXT}</p>",
        "created_at": "2026-12-14T12:59:56+05:30", "end_date": "2026-12-28T00:00:00+05:30", "organisation": {"name": "Saffron Freight"},
        "locations": [{"city": "Bangalore"}], "skills": [{"skill": "Excel"}],
        "job_detail": {"min_salary": 400000, "max_salary": 600000, "timing": "full_time"}}}})


def internshala_page(kind: str, count: int = 6) -> str:
    """A listing page: a JSON-LD ItemList of names and links, and a card per row with everything else."""
    intern = kind == "internship"
    paths = [f"/{kind}/detail/{slug(title(n))}-{kind}-in-bangalore-at-{slug(company(n))}{n}" for n in range(count)]
    items = {"@context": "http://schema.org", "@type": "ItemList", "itemListElement": [
        {"@type": "ListItem", "position": n + 1, "name": title(n), "url": "https://internshala.com" + p} for n, p in enumerate(paths)]}
    money = "<span class='stipend'>₹ 8,000 - 12,000 /month</span>" if intern else \
        '<span class="desktop">\n   ₹ 2,80,000   </span><span class="mobile">₹ 2,80,000 /year</span>'
    extra = "<span>5 Months</span>" if intern else "<span>2 year(s)</span>"
    cards = [f'<div class="container-fluid individual_internship visibilityTrackerItem" id="individual_internship_{n}" employment_type="{kind}" '
             f"data-href='{p}'>\n<h2><a class=\"job-title-href\" id=\"job_title\" href=\"{p}\">{title(n)}</a></h2>\n"
             f'<p class="company-name">\n   {company(n)}   </p>\n<p class="row-1-item  locations"><span>\n<a>Bangalore</a>, <a>Chennai</a></span></p>\n'
             f"<div class=\"row-1-item\">{money}</div>\n<div class=\"row-1-item\">{extra}</div>\n<div class='job_skill'>Python</div><div class='job_skill'>SQL</div>\n"
             f"<div class=\"status-inactive\"><span>{n + 1} days ago</span></div></div>\n" for n, p in enumerate(paths)]
    return "<html><head>" + ld_json(items) + "</head><body>" + "".join(cards) + "</body></html>"


def internshala_job(kind: str) -> str:
    """What the page's own text says once its JavaScript has run."""
    intern = kind == "internship"
    name, org = ("Quality Analyst", "Lanternhome") if intern else ("Data Associate", "Bluepine Analytics")
    terms = "START DATE\nImmediately\nDURATION\n6 Months\nSTIPEND\n₹ 10,000 - 15,000 /month" if intern else "START DATE\nImmediately\nCTC (ANNUAL)\n₹ 4,00,000"
    return json.dumps({"h1": f"{name} - Internship" if intern else name,
                       "text": f"Internships\nJobs\nLogin / Register\n{name}\n{org}\nBangalore\n{terms}\nAPPLY BY\n9 Jan' 27\nPosted 4 days ago\n99 applicants\n"
                               f"About the {kind}\n{LONG_TEXT}\nSkill(s) required\nMS-Excel\nWho can apply\nAnyone"})


INTERNSHALA_HOME = json.dumps({"h1": "Fresher jobs, internships and courses", "text": "Home\nInternships\nJobs\nTrending now\nWine Specialist\nView details"})


# ---------------------------------------------------------------- India non-tech and AI-training work (jobs_nontech, jobs_work)

def proz_page() -> str:
    rows = [("15k words, evaluation report", "English", "Marshallese", "Translation", True), ("Medical leaflet for patients, 900 words", "German", "Hindi", "Medical", False),
            ("Medical device manual", "French", "Tamil", "Translation", False)]
    member = '<a href="/membership" class="member_only_message"><img alt="Members only"></a> Members first'
    return "<table>" + "".join(
        f'<tr id="job_row_{600 + n}" class="job_row"> <td class="jobs_time"><span title="Dec {16 - n}, 2026 17:25 GMT">17:25</span></td> '
        f'<td><div class="job_lp"><a  href="/{a.lower()}/">{a}</a> to <a  href="/{b.lower()}/">{b}</a></div></td> <td><b><a href=/translation-jobs/{600 + n}> {name}  </a></b>'
        f'<br> <div class="pd_top sm"> {field} </div> {member if first else ""}</td></tr>' for n, (name, a, b, field, first) in enumerate(rows)) + "</table>"


def urbanpro_page() -> str:
    """One page stands for both the city's index of subjects and a subject's own page."""
    return ("<html><head><title>Data Science Instructor Jobs in Bangalore | Tutor Jobs</title></head><body>"
            '<a href="https://jobs.urbanpro.com/india/bangalore/data-science-instructor-jobs" class="x">Data Science Instructor</a>'
            '<a href="https://jobs.urbanpro.com/india/bangalore/violin-teacher-jobs" class="x">Violin Teacher</a>'
            "<p>Teaching 10 students a month will allow you to earn ₹36,000 to ₹60,000 per month.</p>"
            "<table><tr><td>Group class</td> <td>₹ 400 - ₹ 800</td></tr></table></body></html>")


def himalayas_markdown() -> str:
    rows = [("Chemistry AI Training Expert", "Bluepine Analytics", "$25 – $40 per hour", "Colombia"), ("Physics Reviewer", "Kestrel Works", "", "Ukraine")]
    return "# Remote AI Training Jobs\n\n| Job | Company | Salary | Location requirements | Posted |\n| --- | --- | --- | --- | --- |\n" + "\n".join(
        f"| [{t}](https://himalayas.app/companies/{slug(c)}/jobs/{slug(t)}.md) | [{c}](https://himalayas.app/companies/{slug(c)}.md) | {pay} | {where} | 2026-12-01 |"
        for t, c, pay, where in rows)


def aitraining_reply() -> str:
    roles = [("Machine Learning Expert", "Math & STEM", "$100/hr", "Remote"), ("Machine Learning Code Reviewer", "Coding", "", "Remote (India)")]
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "2 roles"}], "structuredContent": {"roles": [
        {"title": t, "platform": company(n), "kind": kind, "pay": pay, "location": where, "listed": "2026-11-10",
         "url": f"https://aitraining.jobs/jobs/{slug(t)}?src=mcp"} for n, (t, kind, pay, where) in enumerate(roles)]}}})


def maven_feed() -> str:
    topics = ["Payment Gateways for Small Shops", "Cold Storage for Mangoes", "Hospital Laundry Contracts", "Ferry Ticketing", "Warehouse Robots",
              "Choosing a Payment Provider"]
    items = "".join(f"<item><title>{t}</title><link>https://www.maven.co/open-projects/{slug(t)}</link><pubDate>Fri, {11 - n:02d} Dec 2026 20:13:44 +0000</pubDate>"
                    f'<guid isPermaLink="false">https://www.maven.co/?p={n}</guid><description><![CDATA[<p>We would like to speak with someone who has done this.</p>]]>'
                    "</description></item>" for n, t in enumerate(topics))
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Open Projects</title>{items}</channel></rss>'


def kaggle_list() -> str:
    return json.dumps([{"title": t, "url": f"https://www.kaggle.com/competitions/{slug(t)}", "organizationName": company(n), "category": "Featured",
                        "reward": "50,000 Usd", "tags": [{"name": "classification"}], "deadline": "2027-02-01T23:59:00Z", "enabledDate": "2026-12-01T00:00:00Z",
                        "teamCount": 120, "submissionsDisabled": closed} for n, (t, closed) in enumerate([("Spot the LLM", False), ("LLM Riddles", False), ("Closed LLM Cup", True)])])


def opire_rewards() -> str:
    return json.dumps([{"id": str(n), "title": t, "url": f"https://github.com/{slug(company(n))}/tool/issues/{n + 1}", "programmingLanguages": langs,
                        "createdAt": 1796700000000 + n * 86400000, "pendingPrice": {"value": 10000 * (n + 1), "unit": "USD_CENT"},
                        "organization": {"name": company(n)}} for n, (t, langs) in enumerate([("Fix the date parser", ["Python"]), ("Add dark mode", ["TypeScript"]),
                                                                                             ("Speed up the build", ["Rust"])])])


# ---------------------------------------------------------------- structured readers (jobs_stable)

def linkedin_search(count: int = 10) -> str:
    return "<!DOCTYPE html>\n" + "".join(
        f'<li>\n<div class="base-card relative base-search-card job-search-card" data-entity-urn="urn:li:jobPosting:{4000 + n}" data-row="{n}">\n'
        f'<a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/{slug(title(n))}-{4000 + n}"><span class="sr-only">{title(n)}</span></a>\n'
        f'<h3 class="base-search-card__title">\n   {title(n)}\n</h3>\n<h4 class="base-search-card__subtitle">\n<a class="hidden-nested-link" href="#">\n {company(n)}\n</a>\n</h4>\n'
        '<span class="job-search-card__location">\n Bengaluru, Karnataka, India\n</span>\n<time class="job-search-card__listdate" datetime="2026-12-14">1 day ago</time>\n</div>\n</li>\n'
        for n in range(count))


def linkedin_job() -> str:
    fact = '<li><h3 class="description__job-criteria-subheader">\n {} \n</h3>\n<span class="description__job-criteria-text description__job-criteria-text--criteria">\n {} \n</span></li>'
    return ('<section class="top-card-layout"><h2 class="top-card-layout__title font-sans">Data Scientist</h2><h4><span class="topcard__flavor">'
            '<a class="topcard__org-name-link topcard__flavor--black-link" href="#">\n Northwind Labs\n</a></span><span class="topcard__flavor topcard__flavor--bullet">\n'
            ' Bengaluru, Karnataka, India\n</span></h4><span class="posted-time-ago__text topcard__flavor--metadata">1 day ago</span></section>'
            f'<div class="show-more-less-html__markup relative"><p>{LONG_TEXT * 6}</p><ul><li>Python</li></ul></div>'
            + fact.format("Seniority level", "Mid-Senior level") + fact.format("Employment type", "Full-time"))


def indeed_cards() -> dict:
    return {"metaData": {"mosaicProviderJobCardsModel": {"results": [
        {"jobkey": f"{n:016x}", "displayTitle": title(n), "company": company(n), "formattedLocation": "Bengaluru, Karnataka", "formattedRelativeTime": age,
         "jobTypes": [], "taxoAttributes": [], "remoteLocation": False, "salarySnippet": {"currency": "INR", "text": pay},
         "jobSeekerMatchSummaryModel": {"sortedMatchingEntityDisplayText": ["Python", "SQL"]}} for n, (age, pay) in enumerate([("Just posted", ""), ("1 day ago", "₹8,00,000 a year")])]}}}


def naukri_results() -> dict:
    return {"noOfJobs": 2, "jobDetails": [
        {"jobId": str(700 + n), "title": title(n), "companyName": company(n), "footerPlaceholderLabel": age, "experienceText": "8-13 Yrs", "tagsAndSkills": "Python,SQL,Forecasting",
         "jdURL": f"/job-listings-{slug(title(n))}-{slug(company(n))}-{700 + n}",
         "placeholders": [{"type": "experience", "label": "8-13 Yrs"}, {"type": "salary", "label": "Not disclosed"}, {"type": "location", "label": "Hybrid - Bengaluru"}]}
        for n, age in enumerate(["Just Now", "1 Day Ago"])]}


def glassdoor_props() -> dict:
    rows = [{"jobview": {"header": {"ageInDays": n, "employer": {"name": company(n) + " Private Limited", "shortName": company(n), "ratings": {"overallRating": 3.7}},
                                    "jobTitleText": title(n), "locationName": "Bengaluru", "payCurrency": "INR", "payPeriod": "ANNUAL", "salarySource": "ESTIMATED",
                                    "payPeriodAdjustedPay": {"p10": 285000, "p50": 506000, "p90": 900000},
                                    "seoJobLink": f"https://www.glassdoor.co.in/job-listing/{slug(title(n))}-JV.htm?jl={900 + n}"},
                         "job": {"jobTitleText": title(n), "listingId": 900 + n}}} for n in range(2)]
    return {"jobSearchPage": {"searchResultsData": {"searchResultsData": {"jobListings": {"jobListings": rows}}}}}


def levels_props() -> dict:
    return {"company": {"name": "Northwind Labs"}, "jobFamily": "Software Engineer", "median": {"level": "L4", "totalCompensation": 210000}, "locationCurrency": "USD",
            "dataDate": "2026-12-14", "percentiles": {"base_salary": {"p50": 150000}, "tc": {"p50": 210000}, "bonus": {"p50": 20000}, "stock_grant": {"p50": 40000},
                                                      "count": 130, "locationName": "United States"}}


def ambitionbox_props() -> dict:
    return {"companyName": "Northwind Labs", "designation": "software-engineer", "location": "", "salaryData": {"data": {
        "profileInfo": {"companyShortName": "Northwind Labs", "profileName": "Software Engineer", "locationName": None},
        "summaryData": {"totalSalaryAverage": "1450000.5", "totalSalaryDataPoints": "542", "lastUpdated": "2026-12-10 23:47:28", "minExp": 0, "maxExp": 7,
                        "percentiles": {"75.0": "1900000", "10.0": "600000.25", "90.0": "2600000", "50.0": "1300000", "25.0": "900000"}}}}}
