import re
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Matches publicly listed email addresses in channel descriptions
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

# Matches Instagram links or explicit IG/Insta handle mentions in descriptions
IG_HANDLE_REGEX = re.compile(
    r"(?:instagram\.com/|ig:\s*@?|insta:\s*@?)([a-zA-Z0-9_.]{2,30})",
    re.IGNORECASE,
)

def extract_emails(text: str) -> str:
    """
    Extracts publicly listed email addresses from a channel description.
    Returns 'Not Listed' if no valid email address is found.
    """
    if not text:
        return "Not Listed"

    matches = set(EMAIL_REGEX.findall(text))
    valid_emails = [
        email
        for email in matches
        if not email.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))
    ]
    return ", ".join(sorted(valid_emails)) if valid_emails else "Not Listed"

def extract_instagram_handle(text: str) -> str:
    """
    Extracts a linked Instagram handle if listed in the channel description.
    """
    if not text:
        return ""

    match = IG_HANDLE_REGEX.search(text)
    if match:
        handle = match.group(1).strip(".")
        if handle.lower() not in {"p", "reel", "reels", "explore", "stories"}:
            return handle
    return ""

def search_youtube_creators(
    api_key: str,
    niche: str,
    max_results: int = 25,
    min_subscribers: int = 1000,
    region_code: str = "",
) -> list[dict]:
    """
    Searches YouTube channels by niche via the official YouTube Data API v3.
    Returns normalized lead dictionaries compatible with Flask, Excel export,
    and Instagram enrichment in CreatorLeadGen.
    """
    if not api_key or "your_youtube_api_key" in api_key:
        raise ValueError("Missing valid YouTube API Key. Add it in the API Keys tab.")

    clean_niche = niche.strip()
    if not clean_niche:
        raise ValueError("Please enter or select a niche.")

    target_limit = min(50, max(1, int(max_results)))
    min_subs_threshold = max(0, int(min_subscribers))

    youtube = build("youtube", "v3", developerKey=api_key)
    leads: list[dict] = []
    seen_channel_ids: set[str] = set()
    next_page_token = None

    try:
        while len(leads) < target_limit:
            batch_size = min(50, max(10, target_limit * 2))
            search_kwargs = {
                "q": clean_niche,
                "type": "channel",
                "part": "snippet",
                "maxResults": batch_size,
                "order": "relevance",
            }
            if region_code and region_code.strip():
                search_kwargs["regionCode"] = region_code.strip().upper()
            if next_page_token:
                search_kwargs["pageToken"] = next_page_token

            search_response = youtube.search().list(**search_kwargs).execute()
            items = search_response.get("items", [])
            if not items:
                break

            channel_ids: list[str] = []
            for item in items:
                snippet_item = item.get("snippet", {})
                channel_id = snippet_item.get("channelId") or item.get("id", {}).get("channelId")
                if channel_id and channel_id not in seen_channel_ids:
                    seen_channel_ids.add(channel_id)
                    channel_ids.append(channel_id)

            if not channel_ids:
                break

            channels_response = (
                youtube.channels()
                .list(
                    part="snippet,statistics,brandingSettings",
                    id=",".join(channel_ids),
                )
                .execute()
            )

            for channel in channels_response.get("items", []):
                stats = channel.get("statistics", {})
                snippet = channel.get("snippet", {})

                if stats.get("hiddenSubscriberCount", False):
                    continue

                subscriber_count = int(stats.get("subscriberCount", 0))
                if subscriber_count < min_subs_threshold:
                    continue

                description = snippet.get("description", "")
                custom_url = snippet.get("customUrl", "")
                channel_id = channel["id"]

                if custom_url:
                    handle = custom_url if custom_url.startswith("@") else f"@{custom_url}"
                    profile_link = f"https://www.youtube.com/{handle}"
                else:
                    handle = channel_id
                    profile_link = f"https://www.youtube.com/channel/{channel_id}"

                business_email = extract_emails(description)
                linked_ig = extract_instagram_handle(description)

                leads.append(
                    {
                        "Platform": "YouTube",
                        "Creator Name": snippet.get("title", "Unknown"),
                        "Handle / ID": handle,
                        "Profile Link": profile_link,
                        "Subscribers / Followers": subscriber_count,
                        "Total Views": int(stats.get("viewCount", 0)),
                        "Total Videos / Posts": int(stats.get("videoCount", 0)),
                        "Country": snippet.get("country", "N/A"),
                        "Business Email": business_email,
                        "Linked IG Handle": linked_ig,
                        "Bio / Description": description.replace("\n", " ").strip()[:300],
                    }
                )

                if len(leads) >= target_limit:
                    break

            next_page_token = search_response.get("nextPageToken")
            if not next_page_token:
                break

    except HttpError as exc:
        reason = exc.reason if hasattr(exc, "reason") else str(exc)
        raise RuntimeError(f"YouTube API Error: {reason}") from exc

    return leads
