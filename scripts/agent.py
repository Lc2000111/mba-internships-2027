"""Internship agent for the Summer 2027 MBA internship feed.

Each run:
  1. Pulls current postings from live job feeds (Amazon Jobs, Workday career
     sites, and a community-maintained MBA internship list).
  2. Checks them against its memory in data.json. Only roles it has never seen
     get the expensive work: fetching the full posting and classifying it.
  3. Marks roles that disappeared from a feed as closed, and forgets them
     after CLOSED_KEEP_DAYS.
  4. Merges in the hand-curated roles from curated.json (MBB, China portals).
  5. Writes everything back to data.json, which the website reads.

If PORTKEY_API_KEY is set (via .env locally or a GitHub Actions secret), new
roles are also classified by gpt-6-luna through Portkey. Without the key the
agent falls back to keyword rules.

Run locally:  .venv/bin/python scripts/agent.py
"""

import json
import os
from functools import partial
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data.json"
CURATED_PATH = ROOT / "curated.json"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128 Safari/537.36"
CLOSED_KEEP_DAYS = 14
IGNORED_KEEP_DAYS = 30
NEW_DAYS = 7
MODEL = "gpt-6-luna"

try:  # python.org builds on macOS ship without CA certificates
    import certifi
    SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL_CONTEXT = ssl.create_default_context(cafile="/etc/ssl/cert.pem" if Path("/etc/ssl/cert.pem").exists() else None)

HK_QUERIES = ["Hong Kong intern", "Hong Kong 2027"]
# Workday career sites: (company, host, tenant, site, search queries[, mba_only])
WORKDAY_SITES = [
    ("Amgen", "amgen.wd1", "amgen", "Careers", ["MBA"]),
    ("Adobe", "adobe.wd5", "adobe", "external_experienced", ["MBA"]),
    ("Johnson & Johnson", "jj.wd5", "jj", "JJ", ["MBA 2027", "Leadership Development Program 2027"]),
    ("Marsh McLennan", "mmc.wd1", "mmc", "MMC", ["MBA Summer Associate", "MBA 2027"]),
    ("HP", "hp.wd5", "hp", "ExternalCareerSite", ["MBA intern", "Strategy Intern"]),
    ("General Motors", "generalmotors.wd5", "generalmotors", "Careers_GM", ["MBA 2027"]),
    # Hong Kong asset management: analyst-level internships are wanted too (mba_only=False keeps HK roles only)
    ("Invesco", "invesco.wd1", "invesco", "IVZ", ["2027 Summer Internship Hong Kong", "MBA 2027"], False),
    ("Deutsche Bank / DWS", "db.wd3", "db", "DBWebsite", ["Hong Kong intern", "Hong Kong 2027 Summer Internship"], False),
    ("Citi", "citi.wd5", "citi", "2", ["Hong Kong Summer Analyst 2027", "Hong Kong intern"], False),
    ("Wellington Management", "wellington.wd5", "wellington", "External", ["Hong Kong intern"], False),
    # Hong Kong / Chinese brokers (their summer internships mostly post in spring)
    ("Haitong International", "htisec.wd3", "htisec", "hti_careers", ["intern", "2027 Summer"], False),
    ("CITIC CLSA", "citicclsa.wd3", "citicclsa", "External", ["Internship", "Intern Hong Kong", "Summer Internship Programme"], False),
    # Hong Kong buy-side: private equity, credit, secondaries, pensions, asset managers, hedge funds
    *[(name, host, host.split(".")[0], site, HK_QUERIES, False) for name, host, site in [
        ("Blackstone", "blackstone.wd1", "Blackstone_Careers"),
        ("Blackstone", "blackstone.wd1", "Blackstone_Campus_Careers"),
        ("Carlyle", "carlyle.wd1", "Carlyle"),
        ("Bain Capital", "baincapital.wd1", "External_Public"),
        ("Ares", "aresmgmt.wd1", "External"),
        ("Apollo", "athene.wd5", "Apollo_Careers"),
        ("Brookfield", "brookfield.wd5", "brookfield"),
        ("HarbourVest", "harbourvest.wd5", "HVP"),
        ("Hamilton Lane", "hamiltonlane.wd108", "Search"),
        ("Ardian", "ardian.wd103", "ArdianCareers"),
        ("CPP Investments", "cppib.wd10", "cppinvestments"),
        ("Ontario Teachers'", "otppb.wd3", "OntarioTeachers_Careers"),
        ("PSP Investments", "investpsp.wd3", "psp_careers"),
        ("Morgan Stanley", "ms.wd5", "External"),
        ("Fidelity International", "fil.wd3", "001"),
        ("BlackRock", "blackrock.wd1", "BlackRock_Professional"),
        ("PIMCO", "pimco.wd1", "pimco-careers"),
        ("Eastspring", "prudential.wd3", "prudential_eastspring"),
        ("AllianceBernstein", "abglobal.wd1", "alliancebernsteincareers"),
        ("abrdn", "abrdn.wd3", "abrdn"),
        ("Manulife Investment Management", "manulife.wd3", "MFCJH_Jobs"),
        ("T. Rowe Price", "troweprice.wd5", "TRowePriceInternational"),
        ("Franklin Templeton", "franklintempleton.wd5", "Primary-External-1"),
        ("Neuberger Berman", "nb.wd1", "NBCareers"),
        ("State Street", "statestreet.wd1", "Global"),
    ]],
    ("Brevan Howard", "wd3.myworkdaysite.com", "brevanhoward", "BH_ExternalCareers", HK_QUERIES, False),
]
# Greenhouse job boards: (company, board token). Hong Kong finance internships only.
GREENHOUSE_BOARDS = [
    # hedge funds / multi-managers
    ("Point72", "point72"), ("Schonfeld", "schonfeld"), ("ExodusPoint", "exoduspoint"),
    ("Qube Research & Technologies", "quberesearchandtechnologies"), ("Verition", "veritiongroupllc"),
    ("Verition", "veritiongroupllcinternships"), ("Marshall Wace", "marshallwace"), ("Marshall Wace", "mwinternshipprogram"),
    ("Marshall Wace", "mw-tech-grad"), ("Man Group", "mangroup"), ("Dymon Asia", "dymonasiacapitalsingaporepteltd"),
    # trading firms
    ("Jump Trading", "jumptrading"), ("IMC Trading", "imc"), ("Tower Research Capital", "towerresearchcapital"),
    ("Squarepoint Capital", "squarepointcapital"), ("Flow Traders", "flowtraders"), ("Jane Street", "janestreet"),
    ("DRW", "drweng"), ("Hudson River Trading", "wehrtyou"), ("Optiver", "optiverus"),
    ("Maven Securities", "mavensecuritiesholdingltd"), ("Eclipse Trading", "eclipsetrading"),
    ("Y-Intercept", "yintercepthongkonglimited"), ("DV Trading", "dvtrading"),
    # private equity, growth, secondaries
    ("KKR", "stage"), ("KKR", "staged"), ("TPG", "tpgcareers"), ("EQT", "eqtpartners"),
    ("Warburg Pincus", "warburgpincusllc"), ("General Atlantic", "generalatlantic"), ("StepStone", "stepstone"),
    ("Lexington Partners", "lexingtonpartners"), ("Adams Street", "adamsstreetpartners"),
]
# Other public job-board APIs: (company, identifier). Hong Kong finance internships only.
LEVER_SITES = []          # api.lever.co/v0/postings/<slug>
ASHBY_ORGS = []           # api.ashbyhq.com/posting-api/job-board/<org>
SMARTRECRUITERS = []      # api.smartrecruiters.com/v1/companies/<id>/postings
WORKABLE = [("Capula", "capula-investment-management-ltd"), ("Polymer Capital", "polymer-capital")]  # Workable job widget
# Oracle Recruiting Cloud sites: (company, host, site number, keyword searches). Hong Kong internships only.
ORACLE_SITES = [
    ("J.P. Morgan", "jpmc.fa.oraclecloud.com", "CX_1001",
     ["Hong Kong Internship", "Hong Kong Summer Analyst", "Hong Kong Summer Associate", "Hong Kong Off-Cycle"]),
    ("Schroders", "ekbq.fa.em2.oraclecloud.com", "CX_2", ["Hong Kong"]),
]
# Teamtailor career sites: (company, subdomain). MBA internships anywhere, or any Hong Kong internship.
TEAMTAILOR_SITES = [("Coller Capital", "collercapital-1660725598")]
AMAZON_QUERIES = ["MBA 2027", "2027 MBA internship", "Leadership Development Program 2027 intern", "MBA intern China"]
COMMUNITY_URL = "https://raw.githubusercontent.com/TrevorDohm/MBA-Tech-Internships-2027/main/README.md"
COMMUNITY_SECTIONS = {"PM": "Other", "STRATEGY": "Strategy", "PMM": "Other", "FINANCE": "Other"}

INTERNISH = re.compile(r"\bintern(s|ship|ships)?\b|summer associate|summer consultant|summer \d{4}|summer analyst|off-cycle", re.I)
# Hong Kong feeds want finance roles only; skip pure tech, legal and HR internships.
NON_FINANCE = re.compile(r"software|developer|\bengineer|infrastructure|\btech(nology)?\b|legal|counsel|human resources|\bHR\b|"
                         r"recruit|graphic|design|cyber|actuar|communications", re.I)
MBAISH = re.compile(r"\bmba\b|leadership development|\bldp\b|summer associate|summer consultant", re.I)
FULLTIME = re.compile(r"full[- ]?time|co-?op\b", re.I)
HONG_KONG = re.compile(r"hong kong|kowloon|central and western|\bHKG?\b|\bHKSAR\b", re.I)
CHINA = re.compile(r"china|shanghai|beijing|shenzhen|guangzhou|hangzhou|\bchn\b", re.I)
ASSET_MGMT = re.compile(r"asset management|investment management|investment specialist|private equity|private investing|"
                        r"alternatives|hedge fund|portfolio|investment (analyst|team|services)|multi[- ]asset|"
                        r"venture|\bDWS\b|wellington|invesco|coller", re.I)
FINANCE = re.compile(r"trad(er|ing)|quant|markets|equity (research|analyst)|research (analyst|intern)|long/short|"
                     r"investment banking|capital markets|corporate banking|commercial banking|private bank|wealth|"
                     r"rates|fixed income|middle office|treasury|corporate access|\bM&A\b|summer analyst|"
                     r"jump trading|imc trading|tower research|squarepoint|flow traders|jane street|drw|"
                     r"point72|schonfeld|exoduspoint|securities|clsa|haitong", re.I)
US_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
             "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()
US = re.compile(r"(?i:united states|remote|new york|san francisco|seattle)|\bU\.?S\.?A?\b|, (" + "|".join(US_STATES) + r")\b")

VISA_NO = [
    re.compile(r"(must not|will not|does not|do not|cannot|can ?not|unable to|won't|not able to|not eligible|no)\s[^.]{0,80}?sponsor", re.I),
    re.compile(r"without[^.]{0,50}sponsorship", re.I),
    re.compile(r"permanent(ly)?\s+authori[sz]ed", re.I),
]
VISA_YES = [
    re.compile(r"(will|can|may|able to|is able to)\s+(offer|provide|consider)\s+[^.]{0,30}?sponsorship", re.I),
    re.compile(r"sponsorship (is )?available", re.I),
    re.compile(r"hires international students", re.I),
]


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print(msg, flush=True)


def http(url, data=None, timeout=25):
    headers = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
        return resp.read().decode("utf-8", "replace")


def http_json(url, data=None):
    return json.loads(http(url, data))


def norm_url(url):
    p = urllib.parse.urlsplit(url.strip())
    host = p.netloc.lower().removeprefix("www.")
    path = re.sub(r"/en-US(?=/)", "", p.path).rstrip("/")
    return f"{host}{path}".lower()


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = s.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", s).strip()


def region_of(text):
    if HONG_KONG.search(text or ""):
        return "Hong Kong"
    if CHINA.search(text or ""):
        return "China"
    if US.search(text or ""):
        return "US"
    return None


def level_of(title, text=""):
    """MBA-level if the title says so, or the posting asks for an MBA / advanced degree; otherwise analyst-level."""
    if re.search(r"\bMBA\b|summer associate|summer consultant", title, re.I):
        return "MBA"
    if re.search(r"\bMBA\b|advanced degree", text or ""):
        return "MBA"
    return "Analyst"


def type_of(company, title, default="Other"):
    t = f"{company} {title}".lower()
    if ASSET_MGMT.search(t):
        return "AM"
    if FINANCE.search(t):
        return "Finance"
    if re.search(r"consult|oliver wyman|summer associate", t) and "product" not in t:
        return "Consulting"
    if re.search(r"leadership|development program|\bldp\b|fldp|mldp|rotation|accelerator|pathways", t):
        return "LDP"
    if re.search(r"strategy|bizops|business operations|corporate development|corp dev", t):
        return "Strategy"
    return default


def visa_from_text(text):
    for rx in VISA_NO:
        if rx.search(text or ""):
            return "no"
    for rx in VISA_YES:
        if rx.search(text or ""):
            return "yes"
    return "ask"


def parse_date(s):
    """Best-effort parse of the many date formats job sites use. Returns YYYY-MM-DD or None."""
    if not s:
        return None
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    m = re.match(r"([A-Za-z]{3}) (\d{1,2})$", s)  # "Oct 01" from the community list
    if m:
        today = date.today()
        try:
            d = datetime.strptime(f"{m.group(1)} {m.group(2)} {today.year}", "%b %d %Y").date()
        except ValueError:
            return None
        if d > today + timedelta(days=1):
            d = d.replace(year=today.year - 1)
        return d.isoformat()
    m = re.search(r"posted (\d+)\+? days? ago", s, re.I)
    if m:
        return (date.today() - timedelta(days=int(m.group(1)))).isoformat()
    if re.search(r"posted (today|yesterday)", s, re.I):
        return (date.today() - timedelta(days=0 if "today" in s.lower() else 1)).isoformat()
    return None


DEADLINE_HINT = re.compile(r"(deadline|closing date|closes|application period|apply by|applications? (close|due))[^.•]{0,90}", re.I)
DATE_IN_TEXT = re.compile(r"\b(\d{1,2} (?:January|February|March|April|May|June|July|August|September|October|November|December) 20\d\d|"
                          r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2},? 20\d\d)\b")


def deadline_from_text(text):
    """Find a deadline written in the posting text, e.g. 'Application Period: 26 October 2026 – 25 December 2026'."""
    for m in DEADLINE_HINT.finditer(text or ""):
        dates = DATE_IN_TEXT.findall(m.group(0))
        for raw in reversed(dates):  # the last date in a range is the closing date
            raw = raw.replace(",", "")
            for fmt in ("%d %B %Y", "%B %d %Y"):
                try:
                    return datetime.strptime(raw, fmt).date().isoformat()
                except ValueError:
                    pass
    return None


def pretty_date(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%b %d, %Y").replace(" 0", " ")


# ---------------------------------------------------------------- AI classifier

class Classifier:
    """Optional gpt-6-luna classifier. Only called for roles the agent hasn't seen before."""

    def __init__(self):
        self.client = None
        self.calls = 0
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
        key = os.environ.get("PORTKEY_API_KEY")
        if not key:
            log("AI classifier: off (no PORTKEY_API_KEY). Using keyword rules.")
            return
        try:
            from openai import OpenAI
            self.client = OpenAI(
                api_key=key,
                base_url="https://api.portkey.ai/v1",
                default_headers={"x-portkey-api-key": key},
            )
            log(f"AI classifier: on ({MODEL} via Portkey).")
        except Exception as e:
            log(f"AI classifier: off ({e.__class__.__name__}). Using keyword rules.")

    def classify(self, company, title, location, description):
        if not self.client:
            return None
        prompt = (
            "You screen job postings for a first-year MBA student looking for a Summer 2027 internship "
            "in consulting, leadership development programs (LDP), corporate strategy, or asset management. "
            "They also want any finance internship in Hong Kong at MBA or analyst (undergrad/master's) level: private equity, "
            "asset management, hedge funds, trading, equity research, banking and markets.\n"
            "Return ONLY a JSON object with these keys:\n"
            '  "relevant": true if this is a Summer 2027 internship open to MBA students, OR any 2027 summer '
            "internship in Hong Kong in a finance role (not pure software, legal or HR), else false\n"
            '  "type": one of "Consulting", "LDP", "Strategy", "AM" (asset management, private equity, investing), '
            '"Finance" (trading, quant, equity research, banking, markets), "Other"\n'
            '  "level": "MBA" if the posting targets MBA / advanced-degree students, otherwise "Analyst"\n'
            '  "visa": "yes" if the posting explicitly offers visa sponsorship, "no" if it explicitly rules '
            'sponsorship out or requires permanent work authorization, otherwise "ask"\n'
            '  "note": at most 30 words of facts a candidate needs (dates, pay, eligibility, location). No hype.\n\n'
            f"Company: {company}\nTitle: {title}\nLocation: {location}\n"
            f"Posting text:\n{description[:6000]}"
        )
        try:
            self.calls += 1
            resp = self.client.responses.create(model=MODEL, input=prompt)
            text = resp.output_text.strip()
            text = re.sub(r"^```(json)?|```$", "", text, flags=re.M).strip()
            out = json.loads(text)
            if out.get("type") not in ("Consulting", "LDP", "Strategy", "AM", "Finance", "Other"):
                out["type"] = None
            if out.get("level") not in ("MBA", "Analyst"):
                out["level"] = None
            if out.get("visa") not in ("yes", "no", "ask"):
                out["visa"] = "ask"
            return out
        except Exception as e:
            log(f"  AI classify failed for {company} / {title}: {e.__class__.__name__}")
            return None


# ---------------------------------------------------------------- sources
# Each source returns a list of "stubs": cheap listing data plus an enrich()
# callable that does the expensive per-role work. The agent only calls enrich()
# for roles that aren't in memory yet.

def source_amazon():
    seen, stubs = set(), []
    for q in AMAZON_QUERIES:
        url = "https://www.amazon.jobs/en/search.json?" + urllib.parse.urlencode({"base_query": q, "result_limit": 100})
        for j in http_json(url).get("jobs", []):
            title = j.get("title", "").strip()
            if j["id"] in seen or not INTERNISH.search(title) or FULLTIME.search(title) or not MBAISH.search(title):
                continue
            seen.add(j["id"])
            cc = j.get("country_code")
            region = {"USA": "US", "CHN": "China", "HKG": "Hong Kong"}.get(cc)
            if not region:
                continue
            link = "https://www.amazon.jobs" + j["job_path"]
            text = strip_html(" ".join(j.get(k) or "" for k in ("description", "basic_qualifications", "preferred_qualifications")))

            def enrich(j=j, title=title, region=region, link=link, text=text):
                return {
                    "company": "Amazon", "role": title, "region": region,
                    "location": j.get("normalized_location") or j.get("location") or "",
                    "deadline": "Rolling (apply early)", "deadlineDate": None,
                    "posted": parse_date(j.get("posted_date")), "url": link,
                    "visa": visa_from_text(text), "_text": text,
                }
            stubs.append({"id": norm_url(link), "url": link, "enrich": enrich})
    return stubs


def source_workday(sites=WORKDAY_SITES):
    stubs, seen = [], set()
    for company, host, tenant, site, queries, *opts in sites:
        mba_only = opts[0] if opts else True
        if host.endswith("myworkdaysite.com"):
            api, public = f"https://{host}/wday/cxs/{tenant}/{site}", f"https://{host}/recruiting/{tenant}/{site}"
        else:
            api, public = f"https://{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}", f"https://{host}.myworkdayjobs.com/{site}"
        cap = 100 if mba_only else 60
        for q in queries:
            offset, total = 0, 1
            while offset < min(total, cap):
                page = http_json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": q})
                total = page.get("total") or 0
                for p in page.get("jobPostings", []):
                    title, path = p.get("title", ""), p.get("externalPath", "")
                    link = f"{public}{path}"
                    rid = norm_url(link)
                    if rid in seen or not INTERNISH.search(title) or FULLTIME.search(title):
                        continue
                    if mba_only and not MBAISH.search(title) and company != "Marsh McLennan":
                        continue
                    if not mba_only and NON_FINANCE.search(title):
                        continue
                    seen.add(rid)

                    def enrich(company=company, api=api, path=path, title=title, link=link, posted=p.get("postedOn"),
                               mba_only=mba_only):
                        info = http_json(f"{api}{path}").get("jobPostingInfo", {})
                        text = strip_html(info.get("jobDescription"))
                        locs = [info.get("location", "")] + (info.get("additionalLocations") or [])
                        country = (info.get("country") or {}).get("descriptor", "")
                        region = region_of(country) or region_of(" ".join(locs))
                        if region is None or (not mba_only and region != "Hong Kong" and not MBAISH.search(title)):
                            return None
                        name = company
                        if company == "Marsh McLennan":
                            name = "Oliver Wyman" if title.lower().startswith("oliver wyman") else "Marsh McLennan (Mercer)"
                        end = info.get("endDate")
                        short_locs = [re.sub(r",\s*United States of America$", "", l) for l in locs if l]
                        return {
                            "company": name, "role": re.sub(r"^Oliver Wyman\s*-\s*", "", title), "region": region,
                            "location": " · ".join(short_locs[:4]) + (f" +{len(short_locs) - 4} more" if len(short_locs) > 4 else ""),
                            "deadline": pretty_date(end) if end else "Rolling", "deadlineDate": end,
                            "posted": info.get("startDate") or parse_date(posted), "url": link,
                            "visa": visa_from_text(text), "_text": text,
                            "_type": "Consulting" if company == "Marsh McLennan" else None,
                        }
                    stubs.append({"id": rid, "url": link, "enrich": enrich})
                offset += 20
    return stubs


def source_greenhouse(boards=GREENHOUSE_BOARDS):
    """Hong Kong internships from firms that post on Greenhouse (e.g. Point72)."""
    stubs = []
    for company, board in boards:
        for j in http_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs").get("jobs", []):
            title, loc = j.get("title", "").strip(), j.get("location", {}).get("name", "")
            if not HONG_KONG.search(loc) or not INTERNISH.search(title) or FULLTIME.search(title) or NON_FINANCE.search(title):
                continue
            link = j["absolute_url"]  # some firms (e.g. Jump) share one careers URL and differ only by ?gh_jid=

            def enrich(company=company, board=board, j=j, title=title, loc=loc, link=link):
                d = http_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{j['id']}")
                text = strip_html(__import__("html").unescape(d.get("content", "")))
                return {
                    "company": company, "role": title, "region": "Hong Kong", "location": loc,
                    "deadline": "Rolling", "deadlineDate": None,
                    "posted": (j.get("updated_at") or "")[:10] or None, "url": link,
                    "visa": visa_from_text(text), "_text": text,
                }
            stubs.append({"id": f"greenhouse:{board}:{j['id']}", "url": link, "enrich": enrich})
    return stubs


def hk_finance_intern(title, location):
    """Shared filter for the Hong Kong buy-side feeds."""
    return bool(HONG_KONG.search(location or "") and INTERNISH.search(title)
                and not FULLTIME.search(title) and not NON_FINANCE.search(title))


def hk_role(company, title, location, link, posted, text):
    return {
        "company": company, "role": title, "region": "Hong Kong", "location": location,
        "deadline": "Rolling", "deadlineDate": None, "posted": posted, "url": link,
        "visa": visa_from_text(text), "_text": text,
    }


def source_lever(sites=LEVER_SITES):
    stubs = []
    for company, slug in sites:
        for j in http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json"):
            cats = j.get("categories") or {}
            loc = " · ".join(cats.get("allLocations") or [cats.get("location") or ""])
            if not hk_finance_intern(j.get("text", ""), loc):
                continue
            text = j.get("descriptionPlain", "") + " " + " ".join(strip_html(l.get("content", "")) for l in j.get("lists", []))
            posted = datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).date().isoformat() if j.get("createdAt") else None
            role = hk_role(company, j["text"], loc, j["hostedUrl"], posted, text)
            stubs.append({"id": f"lever:{slug}:{j['id']}", "url": j["hostedUrl"], "enrich": (lambda role=role: dict(role))})
    return stubs


def source_ashby(orgs=ASHBY_ORGS):
    stubs = []
    for company, org in orgs:
        for j in http_json(f"https://api.ashbyhq.com/posting-api/job-board/{org}").get("jobs", []):
            locs = [j.get("location") or ""] + [x.get("location", "") for x in j.get("secondaryLocations") or []]
            loc = " · ".join(l for l in locs if l)
            if not j.get("isListed", True) or not hk_finance_intern(j.get("title", ""), loc):
                continue
            role = hk_role(company, j["title"], loc, j["jobUrl"], (j.get("publishedAt") or "")[:10] or None,
                           j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")))
            stubs.append({"id": f"ashby:{org}:{j['id']}", "url": j["jobUrl"], "enrich": (lambda role=role: dict(role))})
    return stubs


def source_smartrecruiters(companies=SMARTRECRUITERS):
    stubs = []
    for company, cid in companies:
        page = http_json(f"https://api.smartrecruiters.com/v1/companies/{cid}/postings?limit=100&q=Hong%20Kong")
        for j in page.get("content", []):
            l = j.get("location") or {}
            loc = ", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x)
            if not hk_finance_intern(j.get("name", ""), loc + " " + (l.get("fullLocation") or "")):
                continue
            link = f"https://jobs.smartrecruiters.com/{cid}/{j['id']}"

            def enrich(company=company, j=j, loc=loc, link=link):
                d = http_json(j["ref"])
                text = " ".join(strip_html(sec.get("text")) for sec in ((d.get("jobAd") or {}).get("sections") or {}).values())
                return hk_role(company, j["name"], loc, link, (j.get("releasedDate") or "")[:10] or None, text)
            stubs.append({"id": f"smartrecruiters:{cid}:{j['id']}", "url": link, "enrich": enrich})
    return stubs


def source_workable(accounts=WORKABLE):
    """Workable's public job widget (apply.workable.com/api/v1/widget/accounts/<slug>)."""
    stubs = []
    for company, slug in accounts:
        for j in http_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true").get("jobs", []):
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
            if not hk_finance_intern(j.get("title", ""), loc):
                continue
            link = j.get("url") or j.get("shortlink")
            role = hk_role(company, j["title"], loc, link, j.get("published_on"), strip_html(j.get("description")))
            stubs.append({"id": f"workable:{slug}:{j['shortcode']}", "url": link, "enrich": (lambda role=role: dict(role))})
    return stubs


def source_oracle(sites=ORACLE_SITES):
    """Oracle Recruiting Cloud (J.P. Morgan, Schroders) has a public JSON API."""
    stubs, seen = [], set()
    for company, host, site, queries in sites:
        base = f"https://{host}/hcmRestApi/resources/latest"
        for q in queries:
            url = (f"{base}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList&finder=findReqs;"
                   f"siteNumber={site},keyword=%22{urllib.parse.quote(q)}%22,limit=100")
            for r in http_json(url)["items"][0].get("requisitionList", []):
                title, loc = r.get("Title", ""), r.get("PrimaryLocation") or ""
                if r["Id"] in seen or not hk_finance_intern(title, loc + " " + title):
                    continue
                seen.add(r["Id"])
                link = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{r['Id']}"

                def enrich(company=company, base=base, site=site, r=r, title=title, loc=loc, link=link):
                    d = http_json(f"{base}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true&"
                                  f"finder=ById;Id=%22{r['Id']}%22,siteNumber={site}")["items"]
                    text = strip_html(d[0].get("ExternalDescriptionStr")) if d else ""
                    end = ((d[0].get("ExternalPostedEndDate") or "")[:10] or None) if d else None
                    role = hk_role(company, title, loc, link, (r.get("PostedDate") or "")[:10] or None, text)
                    if end:
                        role["deadlineDate"], role["deadline"] = end, pretty_date(end)
                    return role
                stubs.append({"id": norm_url(link), "url": link, "enrich": enrich})
    return stubs


def source_teamtailor(sites=TEAMTAILOR_SITES):
    """Teamtailor career sites publish an RSS feed of open jobs (e.g. Coller Capital)."""
    stubs = []
    for company, sub in sites:
        rss = http(f"https://{sub}.teamtailor.com/jobs.rss")
        for item in re.findall(r"<item>(.*?)</item>", rss, re.S):
            get = lambda tag: (re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S) or [None, ""])[1].strip()
            title, link = get("title"), get("link")
            countries = " ".join(re.findall(r"<tt:country>(.*?)</tt:country>", item)) + " " + title
            city = ", ".join(c.strip() for c in re.findall(r"<tt:city>(.*?)</tt:city>", item) if c.strip())
            region = region_of(countries)
            if not region or not INTERNISH.search(title) or FULLTIME.search(title):
                continue
            if region != "Hong Kong" and not MBAISH.search(title):
                continue
            posted = None
            try:
                posted = datetime.strptime(get("pubDate"), "%a, %d %b %Y %H:%M:%S %z").date().isoformat()
            except ValueError:
                pass

            def enrich(company=company, title=title, link=link, region=region, posted=posted, city=city):
                page = http(link)
                m = re.search(r'"description":"(.*?)","', page)
                text = strip_html(json.loads(f'"{m.group(1)}"')) if m else ""
                return {
                    "company": company, "role": re.sub(r"\s+", " ", title), "region": region,
                    "location": city or region,
                    "deadline": "Rolling", "deadlineDate": None, "posted": posted, "url": link,
                    "visa": visa_from_text(text), "_text": text,
                }
            stubs.append({"id": norm_url(link), "url": link, "enrich": enrich})
    return stubs


def source_community():
    """Parse the community-maintained MBA tech internship list (markdown tables)."""
    md = http(COMMUNITY_URL)
    stubs = []
    for section, default_type in COMMUNITY_SECTIONS.items():
        m = re.search(rf"<!-- TABLE_START:{section} -->(.*?)<!-- TABLE_END:{section} -->", md, re.S)
        if not m:
            continue
        company = ""
        for line in m.group(1).splitlines():
            if not line.startswith("|") or line.startswith("| Company") or line.startswith("| ---"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 8:
                continue
            comp, role, loc, app, pay, visa, posted, notes = cells[:8]
            comp = comp.replace("*", "").strip()
            company = company if comp in ("↳", "") else comp
            if "🔒" in app:
                continue
            link = re.search(r"\((https?://[^)\s]+)\)", app)
            if not link:
                continue
            loc = re.sub(r"</?br\s*/?>", " · ", loc, flags=re.I)
            region = region_of(loc)
            if region is None:
                continue
            expected = "⏳" in app
            note = re.sub(r"\s+", " ", notes)
            if pay and pay != "—":
                note = f"Pay: {pay}. {note}"
            item = {
                "company": company, "role": role, "region": region, "location": loc,
                "deadline": "Not yet posted" if expected else "Open now", "deadlineDate": None,
                "posted": None if expected else parse_date(posted), "url": link.group(1),
                "visa": "yes" if "✅" in visa else "no" if "🚫" in visa else "hk" if region == "Hong Kong" else "ask",
                "type": type_of(company, role, default_type), "level": "MBA",
                "note": note[:260] + ("…" if len(note) > 260 else ""),
            }
            stubs.append({"id": norm_url(item["url"]), "url": item["url"], "enrich": (lambda item=item: item), "cheap": True})
    return stubs


SOURCES = (
    [("Amazon Jobs", source_amazon)]
    + [(f"Workday: {w[0]} ({w[3]})", partial(source_workday, [w])) for w in WORKDAY_SITES]
    + [(f"Greenhouse: {c} ({b})", partial(source_greenhouse, [(c, b)])) for c, b in GREENHOUSE_BOARDS]
    + [(f"Lever: {c}", partial(source_lever, [(c, x)])) for c, x in LEVER_SITES]
    + [(f"Ashby: {c}", partial(source_ashby, [(c, x)])) for c, x in ASHBY_ORGS]
    + [(f"SmartRecruiters: {c}", partial(source_smartrecruiters, [(c, x)])) for c, x in SMARTRECRUITERS]
    + [(f"Teamtailor: {c}", partial(source_teamtailor, [(c, x)])) for c, x in TEAMTAILOR_SITES]
    + [(f"Workable: {c}", partial(source_workable, [(c, x)])) for c, x in WORKABLE]
    + [(f"Oracle: {o[0]}", partial(source_oracle, [o])) for o in ORACLE_SITES]
    + [("Community list", source_community)]
)


# ---------------------------------------------------------------- agent loop

def load_memory():
    if DATA_PATH.exists():
        try:
            return json.loads(DATA_PATH.read_text())
        except json.JSONDecodeError:
            log("data.json was unreadable; starting with empty memory.")
    return {"created_at": iso(now_utc()), "roles": [], "ignored": {}, "runs": []}


def finish_role(role, ai, source):
    """Fill in type/visa/note using AI output when available, rules otherwise."""
    text = role.pop("_text", "")
    forced_type = role.pop("_type", None)
    if not role.get("deadlineDate"):
        found = deadline_from_text(text)
        if found:
            role["deadlineDate"], role["deadline"] = found, pretty_date(found)
    if ai:
        if ai.get("relevant") is False:
            return None
        role["type"] = forced_type or ai.get("type") or type_of(role["company"], role["role"])
        if role.get("visa") == "ask":  # explicit posting language (rules) wins over the model
            role["visa"] = ai.get("visa", "ask")
        role["note"] = (ai.get("note") or "").strip()
        role["level"] = ai.get("level") or level_of(role["role"], text)
    else:
        role["type"] = forced_type or role.get("type") or type_of(role["company"], role["role"])
        role.setdefault("note", "")
        if not role["note"] and text:
            m = re.search(r"[^.]*\b(weeks?|pay|salary|\$)[^.]*\.", text, re.I)
            role["note"] = (m.group(0).strip()[:220] if m else "")
        role.setdefault("level", level_of(role["role"], text))
    if role.get("region") == "Hong Kong" and role.get("visa") != "no":
        role["visa"] = "hk"  # sponsorship language on HK postings rarely exists; flag the HK work-visa question instead
    role["source"] = source
    return role


def per_board_source(role):
    """Memory written before boards were split into separate sources used one name per platform."""
    src = role.get("source")
    if src == "Workday":
        for w in WORKDAY_SITES:
            if role["id"].startswith(f"{w[1]}.myworkdayjobs.com/{w[3]}/".lower()):
                return f"Workday: {w[0]} ({w[3]})"
    if src == "Greenhouse":
        for c, b in GREENHOUSE_BOARDS:
            if role["id"].startswith(f"greenhouse:{b}:"):
                return f"Greenhouse: {c} ({b})"
    if src == "Teamtailor":
        for c, x in TEAMTAILOR_SITES:
            if x in role.get("url", ""):
                return f"Teamtailor: {c}"
    return src


def run():
    started = now_utc()
    today = date.today()
    mem = load_memory()
    first_run = not mem.get("roles")
    by_id = {r["id"]: r for r in mem.get("roles", []) if r.get("source") != "curated"}
    for r in by_id.values():
        r["source"] = per_board_source(r)
    ignored = mem.get("ignored", {})
    ai = Classifier()
    stats = {"new": 0, "closed": 0, "reopened": 0, "skipped_known": 0, "sources": {}}

    for name, fn in SOURCES:
        try:
            stubs = fn()
        except Exception as e:
            log(f"[{name}] FAILED: {e}. Keeping its roles from memory unchanged.")
            stats["sources"][name] = f"error: {e.__class__.__name__}"
            continue
        seen_ids = set()
        added = 0
        for stub in stubs:
            rid = stub["id"]
            seen_ids.add(rid)
            if rid in ignored:
                ignored[rid] = iso(started)
                continue
            known = by_id.get(rid)
            if known and known.get("source") != name:
                # Same posting already tracked by a richer feed. Borrow the list's visa flag if ours is unknown.
                if stub.get("cheap") and known.get("visa") == "ask":
                    known["visa"] = stub["enrich"]().get("visa", "ask")
                continue
            if known and not stub.get("cheap"):
                # Memory hit: no detail fetch, no AI call.
                known["last_seen"] = iso(started)
                if known.get("status") == "closed":
                    known["status"] = "open"
                    known.pop("closed_at", None)
                    stats["reopened"] += 1
                stats["skipped_known"] += 1
                continue
            try:
                role = stub["enrich"]()
            except Exception as e:
                log(f"  [{name}] could not fetch {stub['url']}: {e.__class__.__name__}")
                continue
            if role is None:
                ignored[rid] = iso(started)
                continue
            if known:  # cheap source: refresh fields, keep memory timestamps
                stats["skipped_known"] += 1
                role.update({k: known[k] for k in ("first_seen",) if k in known})
                role["source"] = name
                role["type"] = role.get("type") or known.get("type")
            else:
                text = role.get("_text", "")
                verdict = ai.classify(role["company"], role["role"], role["location"], text) if text else None
                role = finish_role(role, verdict, name)
                if role is None:
                    ignored[rid] = iso(started)
                    continue
                role["first_seen"] = iso(started)
                added += 1
                stats["new"] += 1
                log(f"  + NEW [{name}] {role['company']}: {role['role']} ({role['region']}, visa={role['visa']})")
            role.pop("_text", None)
            role.pop("_type", None)
            role.update({"id": rid, "status": "open", "last_seen": iso(started)})
            by_id[rid] = role
        # Roles from this source that vanished from the feed are closed.
        for r in by_id.values():
            if r.get("source") == name and r["id"] not in seen_ids and r.get("status") == "open":
                r["status"] = "closed"
                r["closed_at"] = iso(started)
                stats["closed"] += 1
                log(f"  - CLOSED [{name}] {r['company']}: {r['role']}")
        stats["sources"][name] = f"{len(seen_ids)} listed, {added} new"
        if seen_ids or added:  # ~70 boards; only mention the ones with something on them
            log(f"[{name}] {len(seen_ids)} listed, {added} new")

    # Forget roles closed long ago and ignore-list entries not seen in a while.
    cutoff = iso(started - timedelta(days=CLOSED_KEEP_DAYS))
    by_id = {k: r for k, r in by_id.items() if not (r.get("status") == "closed" and r.get("closed_at", "") < cutoff)}
    ign_cutoff = iso(started - timedelta(days=IGNORED_KEEP_DAYS))
    ignored = {k: v for k, v in ignored.items() if v >= ign_cutoff}

    # Live roles win over curated duplicates.
    curated = json.loads(CURATED_PATH.read_text())
    old_curated = {r["id"]: r for r in mem.get("roles", []) if r.get("source") == "curated"}
    for c in curated:
        cid = norm_url(c["url"]) + "#" + re.sub(r"\W+", "-", c["company"].lower())
        if norm_url(c["url"]) in by_id:
            continue
        prev = old_curated.get(cid, {})
        by_id[cid] = {**c, "id": cid, "source": "curated", "status": "open",
                      "first_seen": prev.get("first_seen", iso(started)), "last_seen": iso(started)}

    # "New" = posted in the last week, or first spotted in the last week (after the first run).
    new_cutoff = (today - timedelta(days=NEW_DAYS)).isoformat()
    for r in by_id.values():
        posted_recent = bool(r.get("posted")) and r["posted"] >= new_cutoff
        spotted_recent = not first_run and r.get("first_seen", "") >= iso(started - timedelta(days=NEW_DAYS)) \
            and r.get("first_seen", "") > mem.get("created_at", "")
        r["new"] = r.get("status") == "open" and (posted_recent or spotted_recent)

    roles = sorted(by_id.values(), key=lambda r: (r.get("status") != "open", r.get("region"), r.get("type"), r.get("company"), r.get("role")))
    run_log = {"at": iso(started), "seconds": round((now_utc() - started).total_seconds(), 1), "ai_calls": ai.calls, **stats}
    out = {
        "updated_at": iso(started),
        "created_at": mem.get("created_at", iso(started)),
        "refresh_hours": 6,
        "roles": roles,
        "ignored": ignored,
        "runs": ([run_log] + mem.get("runs", []))[:30],
    }
    DATA_PATH.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    open_count = sum(r["status"] == "open" for r in roles)
    log(f"Done: {open_count} open roles, {stats['new']} new, {stats['closed']} closed, "
        f"{stats['skipped_known']} remembered (no re-fetch), {ai.calls} AI calls, {run_log['seconds']}s.")


if __name__ == "__main__":
    sys.exit(run())
