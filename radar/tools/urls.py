"""URLs found in emails and postings are untrusted data (D-14, D-18).

  canonical_job_url(url)   identity-preserving canonical form: job-board links are rewritten to their canonical
                           job URL (Indeed `jk`, LinkedIn job id, ...); tracking parameters are removed only when
                           they are known not to identify the job. Unknown parameters are kept.
  job_identity(url)        a stable key for "is this the same job link" (used for email job ids and dedup).
  is_application_url(url)  True only for links that plausibly lead to a job application (ATS, job boards, or
                           job/career paths). Unsubscribe, tracking, sign-in, social, calendar and file links are not.
  unsafe_reason(url)       why an automated request to this URL is refused (non-http(s), credentials, unusual port,
                           localhost / private / link-local / reserved addresses, after DNS resolution), or None.
  safe_get(http, url)      GET without automatic redirects; every hop is validated with unsafe_reason.

Nothing here ever follows a link by itself: callers decide, and only the verification agent checks links, only
for validated application URLs.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import urllib.robotparser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

TRACKING_PARAMS = re.compile(
    r"^(utm_\w+|trk\w*|trackingid|refid|ref|referer|referrer|src|source|from|campaign\w*|cmp|cid|mc_\w+|gclid|fbclid|"
    r"msclkid|mkt_tok|_hsenc|_hsmi|hsctatracking|sessionid|lipi|midtoken|midsig|eid|otptoken|alertid|"
    r"gh_src|lever-source|lever-origin|impression\w*|click(?:id|_id|source)|email(?:_?id|_?source|token)?|"
    r"recipient\w*)$", re.I)
# parameters that identify a job and must never be dropped
IDENTITY_PARAMS = {"jk", "vjk", "gh_jid", "jobid", "job_id", "jid", "currentjobid", "joblistingid", "jl", "id", "req",
                   "reqid", "requisitionid", "postingid", "pid", "position_id", "positionid", "jobreqid", "jobcode"}

ATS_HOSTS = re.compile(
    r"(^|\.)(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|workdayjobs\.com|icims\.com|smartrecruiters\.com|"
    r"jobvite\.com|bamboohr\.com|workable\.com|taleo\.net|successfactors\.(?:com|eu)|adp\.com|paylocity\.com|"
    r"ultipro\.com|ukg\.net|rippling\.com|applytojob\.com|jazzhr\.com|breezy\.hr|recruitee\.com|teamtailor\.com|"
    r"dover\.com|wellfound\.com|ycombinator\.com|oraclecloud\.com|avature\.net|eightfold\.ai|pinpointhq\.com|"
    r"personio\.(?:de|com)|freshteam\.com|zohorecruit\.com|ceipal\.com|jobdiva\.com|bullhornstaffing\.com)$", re.I)
JOB_BOARDS = re.compile(r"(^|\.)(indeed\.com|linkedin\.com|dice\.com|ziprecruiter\.com|glassdoor\.com|monster\.com|"
                        r"careerbuilder\.com|simplyhired\.com|builtin\.com|hired\.com|techfetch\.com|"
                        r"jobs\.github\.com)$", re.I)
JOB_PATH = re.compile(r"/(jobs?|careers?|positions?|openings?|opportunit(?:y|ies)|vacanc(?:y|ies)|requisitions?|apply|"
                      r"job-detail|job-listing|job-openings|viewjob|posting)(/|$|[-_?.])", re.I)
_E = r"(?=/|$|\?|#|\.)"  # end of a path segment
NOT_APPLICATION = re.compile(
    r"unsubscribe|opt-?out|optout|email-?preferences|manage-?(?:alerts|subscriptions|preferences|notifications)|"
    rf"notification-?settings|/settings{_E}|/log-?in{_E}|/sign-?in{_E}|/logon{_E}|/oauth|/auth{_E}|/sso{_E}|/saml|"
    rf"/account{_E}|/accounts{_E}|password|/verify{_E}|/confirm{_E}|/track(?:ing)?{_E}|/click{_E}|/redirect{_E}|"
    r"/r\.php|/ls/click|/wf/click|list-manage\.com|sendgrid\.net|"
    rf"mailchimp|mandrillapp|sparkpost|mailgun|hubspot(?:links|email)|exacttarget|/privacy{_E}|/terms{_E}|/legal{_E}|"
    rf"/help{_E}|/support{_E}|/feedback{_E}|/survey{_E}|calendly\.com|zoom\.us|teams\.microsoft|meet\.google|"
    r"linkedin\.com/in/|facebook\.com|"
    r"twitter\.com|//x\.com|instagram\.com|youtube\.com|tiktok\.com|maps\.google|goo\.gl/maps|wa\.me|whatsapp|"
    r"docs\.google|drive\.google|dropbox\.com|onedrive|sharepoint|\.(?:png|jpe?g|gif|svg|pdf|docx?|zip)(?:\?|$)", re.I)
BLOCKED_HOST_SUFFIX = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet", ".home.arpa")


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def canonical_job_url(url: str | None) -> str | None:
    """https URL with the job's identity kept and known tracking removed; None if not an http(s) URL."""
    if not url or not re.match(r"https?://", url.strip(), re.I):
        return None
    u = urlsplit(url.strip())
    host = (u.hostname or "").lower().removeprefix("www.")
    q = parse_qsl(u.query, keep_blank_values=False)
    ql = {k.lower(): v for k, v in q}
    path = re.sub(r"/+$", "", u.path) or ""
    if host.endswith("indeed.com") and (ql.get("jk") or ql.get("vjk")):
        return f"https://www.indeed.com/viewjob?jk={(ql.get('jk') or ql.get('vjk')).lower()}"
    if host.endswith("linkedin.com"):
        m = re.search(r"/jobs/view/(?:[^/]*?-)?(\d{6,})", path)
        jid = m.group(1) if m else ql.get("currentjobid")
        if jid:
            return f"https://www.linkedin.com/jobs/view/{jid}"
    if host.endswith("glassdoor.com") and ql.get("joblistingid"):
        return f"https://www.glassdoor.com/job-listing/?jobListingId={ql['joblistingid']}"
    keep = [(k, v) for k, v in q if k.lower() in IDENTITY_PARAMS or not TRACKING_PARAMS.match(k)]
    return urlunsplit(("https" if u.scheme.lower() in ("http", "https") else u.scheme, (u.netloc or "").lower(),
                       path, urlencode(sorted(keep)), ""))


def job_identity(url: str | None) -> str | None:
    """Comparison key: canonical URL without scheme and 'www.'."""
    c = canonical_job_url(url)
    return re.sub(r"^https?://(www\.)?", "", c).lower() if c else None


def is_application_url(url: str | None) -> bool:
    if not url or not re.match(r"https?://", url, re.I):
        return False
    host = _host(url)
    if not host or NOT_APPLICATION.search(url.split("#")[0]):
        return False
    path = urlsplit(url).path or "/"
    if ATS_HOSTS.search(host):
        return True
    if JOB_BOARDS.search(host):
        return bool(re.search(r"/(viewjob|rc/clk|jobs/view|job-detail|job-listing|job-openings|jobs/\w|c/|k/)", path + "/", re.I)
                    or "jk=" in url.lower() or "currentjobid=" in url.lower())
    return bool(JOB_PATH.search(path))


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local or ip.is_private)


def unsafe_reason(url: str | None, *, resolve: bool = True) -> str | None:
    if not url:
        return "empty URL"
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return "malformed URL"
    if u.scheme.lower() not in ("http", "https"):
        return f"scheme {u.scheme or '?'} not allowed"
    if u.username or u.password or "@" in (u.netloc or ""):
        return "credentials in URL"
    if port not in (None, 80, 443):
        return f"port {port} not allowed"
    host = (u.hostname or "").lower().rstrip(".")
    if not host:
        return "no host"
    if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIX) or "." not in host:
        return f"local host name {host}"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        return None if _ip_is_public(ip) else f"non-public address {host}"
    if re.fullmatch(r"[0-9.]+|0x[0-9a-f.x]+", host):  # odd numeric forms (e.g. 2130706433, 0x7f.1)
        return f"numeric host {host}"
    if not resolve:
        return None
    try:
        infos = socket.getaddrinfo(host, port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return f"DNS lookup failed for {host}"
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%")[0])
        if not _ip_is_public(addr):
            return f"{host} resolves to non-public address {addr}"
    return None


class UnsafeURL(Exception):
    pass


def safe_get(http, url: str, *, max_redirects: int = 5, resolver=unsafe_reason):
    """-> (response, final_url, hops). Redirects are followed manually and each hop is re-validated."""
    hops = []
    for _ in range(max_redirects + 1):
        why = resolver(url)
        if why:
            raise UnsafeURL(why)
        r = http.request("GET", url, ok_statuses=tuple(range(200, 600)), follow_redirects=False)
        loc = r.headers.get("location")
        if r.status_code in (301, 302, 303, 307, 308) and loc:
            hops.append(url)
            url = urljoin(url, loc)
            continue
        return r, url, hops
    raise UnsafeURL(f"more than {max_redirects} redirects")


_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
_robots_lock = threading.Lock()


def robots_allowed(http, url: str, resolver=unsafe_reason) -> bool:
    """robots.txt check whose own fetch is also validated (no redirect into private networks)."""
    u = urlsplit(url)
    base = f"{u.scheme}://{u.netloc}"
    with _robots_lock:
        cached = _robots.get(base, "missing")
    if cached == "missing":
        rp: urllib.robotparser.RobotFileParser | None = None
        try:
            r, _, _ = safe_get(http, base + "/robots.txt", resolver=resolver)
            if r.status_code == 200:
                rp = urllib.robotparser.RobotFileParser()
                rp.parse(r.text.splitlines())
        except UnsafeURL:
            raise
        except Exception:  # noqa: BLE001 - no robots.txt reachable => allowed (RFC 9309: unreachable 4xx)
            rp = None
        with _robots_lock:
            _robots[base] = rp
        cached = rp
    return True if cached is None else cached.can_fetch(http.user_agent, url)


def first_application_link(text: str | None) -> str | None:
    """First link in free text that is a plausible application link (never an unsubscribe/tracking link)."""
    for m in re.finditer(r"https?://[^\s<>\"')\]]+", text or ""):
        u = m.group(0).rstrip(".,;:")
        if is_application_url(u):
            return canonical_job_url(u)
    return None
