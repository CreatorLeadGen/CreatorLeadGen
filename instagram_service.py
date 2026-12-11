import ipaddress
import os
import re
import socket
from urllib.parse import urljoin, urlparse
import requests

from youtube_service import extract_emails

# Official Meta Graph API base URL and configurable default version
DEFAULT_GRAPH_API_VERSION = "v27.0"
GRAPH_BASE_URL = "https://graph.facebook.com"
GRAPH_API_VERSION_PATTERN = re.compile(r"^v?\d+\.\d+$")

# Valid Instagram usernames: 1-30 characters (letters, numbers, periods, underscores)
USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9._]{1,30}$")

# Allowed hostnames for Instagram profile URLs
ALLOWED_IG_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}

# Non-profile path segments on instagram.com
NON_PROFILE_PATHS = {
    "p",
    "reel",
    "reels",
    "tv",
    "stories",
    "explore",
    "accounts",
    "about",
    "legal",
    "privacy",
    "developer",
    "directory",
    "api",
}

# Hostnames explicitly blocked to prevent Server-Side Request Forgery (SSRF)
BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata",
}

BLOCKED_HOSTNAME_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".corp",
    ".home",
    ".lan",
)

# Matches candidate phone numbers with international prefix, parentheses, or separators
PHONE_CANDIDATE_REGEX = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?|\d{2,4}[\s.-]){1,4}\d{2,5}(?!\w)"
)

# Matches ISO or slash-separated dates to avoid misclassifying dates as phone numbers
DATE_LIKE_REGEX = re.compile(
    r"^\s*(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\s*$|^\s*\d{1,2}[-/.]\d{1,2}[-/.](?:19|20)\d{2}\s*$"
)

# Strips HTML tags when inspecting a publicly linked website for contact details
HTML_TAG_REGEX = re.compile(r"<[^>]+>")

MAX_WEBSITE_BYTES = 250_000
MAX_WEBSITE_REDIRECTS = 3

class InstagramServiceError(Exception):
    """Raised when input validation, SSRF safety checks, or Meta Graph API calls fail."""

def get_graph_api_version(override_version: str | None = None) -> str:
    """
    Resolves the Meta Graph API version from an explicit override, the
    `META_GRAPH_API_VERSION` environment variable, or `DEFAULT_GRAPH_API_VERSION`.
    """
    raw_version = (
        override_version
        if override_version is not None
        else os.getenv("META_GRAPH_API_VERSION", DEFAULT_GRAPH_API_VERSION)
    )
    cleaned = (raw_version or "").strip()
    if not cleaned:
        return DEFAULT_GRAPH_API_VERSION

    if not GRAPH_API_VERSION_PATTERN.fullmatch(cleaned):
        raise InstagramServiceError(
            f"Invalid META_GRAPH_API_VERSION '{cleaned}'. Expected format like 'v27.0'."
        )

    return cleaned if cleaned.startswith("v") else f"v{cleaned}"

def normalize_instagram_username(identifier: str) -> str:
    """
    Validates and extracts a clean Instagram username from a handle
    (e.g., 'creator' or '@creator') or a safe Instagram profile URL
    (e.g., 'https://www.instagram.com/creator/').
    """
    if not identifier or not isinstance(identifier, str):
        raise ValueError("Instagram username or profile URL is required.")

    raw = identifier.strip()
    if not raw:
        raise ValueError("Instagram username or profile URL cannot be blank.")

    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ValueError("Instagram username or URL cannot contain spaces or control characters.")

    lower_raw = raw.lower()
    has_scheme = "://" in raw or ":" in raw.split("/")[0]

    if lower_raw.startswith(("http://", "https://")) or "instagram.com" in lower_raw:
        url_to_parse = raw if "://" in raw else f"https://{raw}"
        parsed = urlparse(url_to_parse)

        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError(f"Unsupported URL scheme: '{parsed.scheme}'.")

        if parsed.username is not None or parsed.password is not None:
            raise ValueError("URLs containing embedded credentials are not allowed.")

        host = (parsed.hostname or "").lower().rstrip(".")
        if host not in ALLOWED_IG_HOSTS:
            raise ValueError(f"Untrusted or non-Instagram hostname: '{host or 'missing'}'.")

        if parsed.query or parsed.fragment:
            raise ValueError("Profile URLs must not contain query strings or fragments.")

        path_segments = [seg for seg in parsed.path.split("/") if seg]
        if not path_segments:
            raise ValueError("Instagram profile URL is missing a username.")

        first_segment = path_segments[0].lstrip("@")
        if first_segment.lower() in NON_PROFILE_PATHS:
            raise ValueError(
                f"URL points to a non-profile path ('/{first_segment}/'), not a creator profile."
            )

        candidate = first_segment
    else:
        if has_scheme:
            raise ValueError(f"Invalid scheme or prefix in username: '{raw}'.")
        candidate = raw.lstrip("@")

    if not USERNAME_PATTERN.fullmatch(candidate):
        raise ValueError(
            f"Invalid Instagram username '{candidate}'. Usernames must be 1-30 letters, "
            "numbers, periods, or underscores."
        )

    return candidate

def normalize_website_url(website: str) -> str:
    """
    Validates a publicly listed website URL from a creator profile and ensures
    it uses a safe http or https scheme without embedded credentials or ports.
    """
    if not website or not isinstance(website, str):
        return ""

    cleaned = website.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return ""

    candidate = cleaned if "://" in cleaned else f"https://{cleaned}"
    parsed = urlparse(candidate)

    if parsed.scheme.lower() not in {"http", "https"}:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""

    try:
        _ = parsed.port
    except ValueError:
        return ""

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return ""

    return candidate

def _is_ip_safe_for_outbound(addr_str: str) -> bool:
    """
    Returns True only if the resolved IP address is a globally routable public
    address (blocking loopback, private, link-local/metadata, multicast,
    unspecified, and reserved ranges).
    """
    try:
        # Strip IPv6 zone index if present (e.g., fe80::1%eth0)
        clean_ip = addr_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
    except ValueError:
        return False

    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    ):
        return False

    return True

def _validate_outbound_url_ssrf_safe(url: str) -> tuple[str, list[str]]:
    """
    Validates a URL against SSRF risks and resolves DNS to verify that all
    resolved addresses are public, globally routable IPs.
    Returns `(validated_url, public_ips)`.
    """
    safe_url = normalize_website_url(url)
    if not safe_url:
        raise ValueError("Invalid or unsafe website URL.")

    parsed = urlparse(safe_url)
    host = (parsed.hostname or "").lower().rstrip(".")

    if host in BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in BLOCKED_HOSTNAME_SUFFIXES):
        raise ValueError(f"Blocked internal or local hostname: '{host}'.")

    # Only allow standard HTTP/HTTPS ports when an explicit port is specified
    if parsed.port is not None and parsed.port not in {80, 443}:
        raise ValueError(f"Blocked non-standard outbound port: {parsed.port}.")

    # If host is already an IP literal, validate it directly
    try:
        ip_literal = ipaddress.ip_address(host)
        if not _is_ip_safe_for_outbound(str(ip_literal)):
            raise ValueError(f"Blocked non-public IP address: '{host}'.")
        return safe_url, [str(ip_literal)]
    except ValueError:
        pass

    try:
        addr_info = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ValueError(f"DNS lookup failed for '{host}'.") from exc

    resolved_ips: list[str] = []
    for entry in addr_info:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if not _is_ip_safe_for_outbound(ip_str):
            raise ValueError(f"Resolved private or restricted IP '{ip_str}' for '{host}'.")
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise ValueError(f"No valid public IP addresses resolved for '{host}'.")

    return safe_url, resolved_ips

def _fetch_website_text_ssrf_safe(website_url: str, timeout: int = 8) -> str:
    """
    Fetches publicly accessible text from a creator's website while enforcing
    SSRF checks on initial request and every HTTP redirect hop, without
    following redirects to internal/private hosts.
    """
    current_url, _ = _validate_outbound_url_ssrf_safe(website_url)

    with requests.Session() as session:
        for _ in range(MAX_WEBSITE_REDIRECTS + 1):
            resp = session.get(
                current_url,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
                headers={"User-Agent": "CreatorLeadGenBot/1.0 (+public-contact-check)"},
            )
            try:
                if resp.is_redirect or resp.is_permanent_redirect:
                    location = resp.headers.get("Location")
                    if not location:
                        return ""
                    next_url = urljoin(current_url, location)
                    current_url, _ = _validate_outbound_url_ssrf_safe(next_url)
                    continue

                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "").lower()
                if (
                    "text" not in content_type
                    and "html" not in content_type
                    and "json" not in content_type
                ):
                    return ""

                chunks: list[bytearray] = []
                total_bytes = 0
                for chunk in resp.iter_content(chunk_size=16_384):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_WEBSITE_BYTES:
                        allowed = MAX_WEBSITE_BYTES - (total_bytes - len(chunk))
                        if allowed > 0:
                            chunks.append(bytearray(chunk[:allowed]))
                        break
                    chunks.append(bytearray(chunk))

                raw_bytes = bytes(b"".join(chunks))
                encoding = resp.encoding or "utf-8"
                return raw_bytes.decode(encoding, errors="replace")
            finally:
                resp.close()

    return ""

def _is_valid_phone_number(candidate: str) -> bool:
    """
    Validates whether a matched string is a plausible publicly listed phone
    number rather than a date, version number, or short numeric code.
    """
    trimmed = candidate.strip()
    if not trimmed or DATE_LIKE_REGEX.match(trimmed):
        return False

    digits_only = re.sub(r"\D", "", trimmed)
    if not (7 <= len(digits_only) <= 15):
        return False

    # Reject long unseparated digit strings without + or grouping separators
    has_grouping = any(ch in trimmed for ch in (" ", "-", ".", "(", ")", "+"))
    if not has_grouping and len(digits_only) > 11:
        return False

    # International numbers starting with + must have a valid non-zero country code
    if trimmed.startswith("+"):
        after_plus = re.sub(r"\D", "", trimmed[1:])
        if not after_plus or after_plus.startswith("0"):
            return False

    return True

def extract_phone_numbers(text: str) -> str:
    """
    Extracts and validates publicly listed phone numbers from text.
    Returns 'Not Listed' if no valid phone number is found.
    """
    if not text:
        return "Not Listed"

    matches = PHONE_CANDIDATE_REGEX.findall(text)
    valid_numbers: list[str] = []

    for raw_match in matches:
        cleaned = re.sub(r"\s+", " ", raw_match).strip()
        if _is_valid_phone_number(cleaned) and cleaned not in valid_numbers:
            valid_numbers.append(cleaned)

    return ", ".join(valid_numbers) if valid_numbers else "Not Listed"

def extract_website_contacts(website_url: str, timeout: int = 8) -> dict[str, str]:
    """
    Safely fetches publicly accessible text from a creator's listed website
    and extracts any publicly visible email addresses or valid phone numbers.
    """
    if not normalize_website_url(website_url):
        return {"email": "Not Listed", "phone": "Not Listed"}

    try:
        html_or_text = _fetch_website_text_ssrf_safe(website_url, timeout=timeout)
    except (ValueError, requests.RequestException, InstagramServiceError):
        return {"email": "Not Listed", "phone": "Not Listed"}

    if not html_or_text:
        return {"email": "Not Listed", "phone": "Not Listed"}

    plain_text = HTML_TAG_REGEX.sub(" ", html_or_text)
    return {
        "email": extract_emails(plain_text),
        "phone": extract_phone_numbers(plain_text),
    }

def _combine_contact_values(primary: str, secondary: str) -> str:
    """Merges two contact strings while deduplicating and omitting 'Not Listed'."""
    values: list[str] = []
    for source in (primary, secondary):
        if not source or source == "Not Listed":
            continue
        for part in source.split(","):
            item = part.strip()
            if item and item not in values:
                values.append(item)
    return ", ".join(values) if values else "Not Listed"

def _format_lead(discovery_data: dict, fallback_username: str) -> dict:
    """
    Converts Instagram Business Discovery fields (plus publicly linked website
    details when safely accessible) into a normalized lead dictionary.
    """
    username = discovery_data.get("username") or fallback_username
    display_name = discovery_data.get("name") or f"@{username}"
    biography = (discovery_data.get("biography") or "").strip()
    raw_website = (discovery_data.get("website") or "").strip()
    website_url = normalize_website_url(raw_website)

    bio_email = extract_emails(biography)
    bio_phone = extract_phone_numbers(biography)

    site_contacts = (
        extract_website_contacts(website_url)
        if website_url
        else {"email": "Not Listed", "phone": "Not Listed"}
    )

    business_email = _combine_contact_values(bio_email, site_contacts["email"])
    phone_number = _combine_contact_values(bio_phone, site_contacts["phone"])

    bio_summary = biography.replace("\r\n", " ").replace("\n", " ").strip()
    if website_url:
        bio_summary = f"{bio_summary} | Website: {website_url}".strip(" |")

    return {
        "Platform": "Instagram",
        "Creator Name": display_name,
        "Handle / ID": f"@{username}",
        "Profile Link": f"https://www.instagram.com/{username}/",
        "Subscribers / Followers": int(discovery_data.get("followers_count", 0) or 0),
        "Total Views": 0,
        "Total Videos / Posts": int(discovery_data.get("media_count", 0) or 0),
        "Country": "N/A",
        "Business Email": business_email,
        "Phone Number": phone_number,
        "Website": website_url or "Not Listed",
        "Linked IG Handle": username,
        "Bio / Description": bio_summary[:300],
    }

def lookup_instagram_creator(
    access_token: str,
    ig_business_id: str,
    target_identifier: str,
    timeout: int = 15,
    graph_api_version: str | None = None,
) -> dict:
    """
    Fetches public profile data for a single Instagram Business or Creator account
    using Meta's official Graph API Business Discovery endpoint.
    """
    token = (access_token or "").strip()
    if not token or "your_instagram_access_token" in token:
        raise InstagramServiceError(
            "Missing valid Instagram Access Token. Configure it in the API Keys tab."
        )

    business_id = (ig_business_id or "").strip()
    if not business_id or "your_instagram_business_account_id" in business_id:
        raise InstagramServiceError(
            "Missing valid Instagram Business Account ID. Configure it in the API Keys tab."
        )

    if not re.fullmatch(r"[0-9]+", business_id):
        raise InstagramServiceError("Instagram Business Account ID must be numeric.")

    api_version = get_graph_api_version(graph_api_version)
    clean_username = normalize_instagram_username(target_identifier)

    url = f"{GRAPH_BASE_URL}/{api_version}/{business_id}"
    fields_expr = (
        f"business_discovery.username({clean_username})"
        "{id,username,name,biography,followers_count,media_count,website}"
    )

    try:
        response = requests.get(
            url,
            params={
                "fields": fields_expr,
                "access_token": token,
            },
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
    except requests.Timeout as exc:
        raise InstagramServiceError(
            f"Request to Meta Graph API timed out while looking up '@{clean_username}'."
        ) from exc
    except requests.HTTPError as exc:
        api_message = ""
        if exc.response is not None:
            try:
                err_obj = exc.response.json().get("error", {})
                api_message = err_obj.get("message", "")
            except ValueError:
                api_message = exc.response.text[:200]
        raise InstagramServiceError(
            f"Meta Graph API HTTP error for '@{clean_username}': {api_message or exc}"
        ) from exc
    except requests.RequestException as exc:
        raise InstagramServiceError(
            f"Network error while querying Meta Graph API for '@{clean_username}': {exc}"
        ) from exc
    except ValueError as exc:
        raise InstagramServiceError(
            f"Malformed JSON response from Meta Graph API for '@{clean_username}'."
        ) from exc

    if not isinstance(data, dict):
        raise InstagramServiceError(
            f"Unexpected response format from Meta Graph API for '@{clean_username}'."
        )

    if "error" in data:
        err = data["error"] if isinstance(data["error"], dict) else {}
        message = err.get("message", "Unknown Meta Graph API error.")
        code = err.get("code")
        subcode = err.get("error_subcode")
        details = []
        if code is not None:
            details.append(f"code={code}")
        if subcode is not None:
            details.append(f"subcode={subcode}")
        suffix = f" ({', '.join(details)})" if details else ""
        raise InstagramServiceError(f"@{clean_username}: {message}{suffix}")

    discovery = data.get("business_discovery")
    if not isinstance(discovery, dict):
        raise InstagramServiceError(
            f"No public Business or Creator profile returned for '@{clean_username}'. "
            "Personal, private, or age-gated accounts cannot be queried via Business Discovery."
        )

    return _format_lead(discovery, clean_username)

def lookup_instagram_creators_batch(
    access_token: str,
    ig_business_id: str,
    identifiers: list[str],
    timeout: int = 15,
    graph_api_version: str | None = None,
) -> tuple[list[dict], list[str]]:
    """
    Looks up multiple Instagram usernames or profile URLs and returns
    `(leads, errors)` without stopping the batch when individual handles fail.
    """
    leads: list[dict] = []
    errors: list[str] = []
    seen_handles: set[str] = set()

    for item in identifiers:
        if not item or not item.strip():
            continue

        try:
            username = normalize_instagram_username(item)
            key = username.lower()
            if key in seen_handles:
                continue
            seen_handles.add(key)

            lead = lookup_instagram_creator(
                access_token=access_token,
                ig_business_id=ig_business_id,
                target_identifier=username,
                timeout=timeout,
                graph_api_version=graph_api_version,
            )
            leads.append(lead)
        except (ValueError, InstagramServiceError) as exc:
            errors.append(str(exc))

    return leads, errors
