import io
import os
import re
from datetime import datetime, timezone
from flask import (
    Flask,
    Response,
    flash,
    redirect,
    render_template_string,
    request,
    send_file,
    url_for,
)
import pandas as pd
from dotenv import load_dotenv

from youtube_service import extract_emails, search_youtube_creators
from instagram_service import (
    InstagramServiceError,
    extract_phone_numbers,
    lookup_instagram_creators_batch,
    normalize_website_url,
)

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or os.urandom(32).hex()

# Session-level lead storage in memory
LEADS_STORE: list[dict] = []

WEBSITE_URL_REGEX = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)

def _get_youtube_api_key() -> str:
    return (os.getenv("YOUTUBE_API_KEY") or "").strip()

def _get_instagram_credentials() -> tuple[str, str, str | None]:
    access_token = (os.getenv("INSTAGRAM_ACCESS_TOKEN") or "").strip()
    business_id = (os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID") or "").strip()
    graph_version = (os.getenv("META_GRAPH_API_VERSION") or "").strip() or None
    return access_token, business_id, graph_version

def _extract_first_website(text: str) -> str:
    if not text:
        return "Not Listed"
    match = WEBSITE_URL_REGEX.search(text)
    if not match:
        return "Not Listed"
    candidate = match.group(0).rstrip(".,;)")
    return normalize_website_url(candidate) or "Not Listed"

def _normalize_lead(raw_lead: dict) -> dict:
    """
    Ensures every lead dictionary contains consistent fields for display,
    filtering, and Excel export regardless of source service.
    """
    bio = str(raw_lead.get("Bio / Description") or "").strip()
    website = str(raw_lead.get("Website") or "").strip()
    if not website or website == "Not Listed":
        website = _extract_first_website(bio)

    email = str(raw_lead.get("Business Email") or "").strip()
    if not email:
        email = extract_emails(bio)

    phone = str(raw_lead.get("Phone Number") or "").strip()
    if not phone:
        phone = extract_phone_numbers(bio)

    try:
        followers = int(raw_lead.get("Subscribers / Followers") or 0)
    except (TypeError, ValueError):
        followers = 0

    try:
        views = int(raw_lead.get("Total Views") or 0)
    except (TypeError, ValueError):
        views = 0

    try:
        posts = int(raw_lead.get("Total Videos / Posts") or 0)
    except (TypeError, ValueError):
        posts = 0

    return {
        "Platform": str(raw_lead.get("Platform") or "Unknown"),
        "Creator Name": str(raw_lead.get("Creator Name") or "Unknown"),
        "Handle / ID": str(raw_lead.get("Handle / ID") or ""),
        "Profile Link": str(raw_lead.get("Profile Link") or ""),
        "Subscribers / Followers": followers,
        "Total Views": views,
        "Total Videos / Posts": posts,
        "Country": str(raw_lead.get("Country") or "N/A"),
        "Business Email": email or "Not Listed",
        "Phone Number": phone or "Not Listed",
        "Website": website or "Not Listed",
        "Linked IG Handle": str(raw_lead.get("Linked IG Handle") or ""),
        "Bio / Description": bio,
    }

def _add_leads(raw_leads: list[dict]) -> int:
    existing_links = {
        item["Profile Link"].strip().lower()
        for item in LEADS_STORE
        if item.get("Profile Link")
    }
    added = 0
    for item in raw_leads:
        normalized = _normalize_lead(item)
        key = normalized["Profile Link"].strip().lower()
        if key and key in existing_links:
            continue
        if key:
            existing_links.add(key)
        LEADS_STORE.append(normalized)
        added += 1
    return added

def _filter_leads(
    leads: list[dict],
    platform_filter: str = "ALL",
    min_followers: int = 0,
    only_with_email: bool = False,
    only_with_phone: bool = False,
    query_text: str = "",
) -> list[dict]:
    q = query_text.strip().lower()
    plat = platform_filter.strip().upper()
    filtered: list[dict] = []

    for lead in leads:
        if plat in {"YOUTUBE", "INSTAGRAM"} and lead["Platform"].upper() != plat:
            continue
        if lead["Subscribers / Followers"] < min_followers:
            continue
        if only_with_email and lead["Business Email"] == "Not Listed":
            continue
        if only_with_phone and lead["Phone Number"] == "Not Listed":
            continue
        if q:
            haystack = " ".join(
                [
                    lead["Creator Name"],
                    lead["Handle / ID"],
                    lead["Business Email"],
                    lead["Phone Number"],
                    lead["Website"],
                    lead["Bio / Description"],
                ]
            ).lower()
            if q not in haystack:
                continue
        filtered.append(lead)

    return filtered

DASHBOARD_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>CreatorLeadGen — Video Editor Lead Dashboard</title>
  <style>
    :root {
      --bg: #0b0f17;
      --surface: #131a26;
      --surface-2: #1a2333;
      --border: #273449;
      --text: #eef2f7;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --accent-hover: #2563eb;
      --success: #10b981;
      --danger: #ef4444;
      --radius: 12px;
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 16px max(16px, env(safe-area-inset-right)) calc(36px + env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
    }

    .wrap {
      max-width: 1280px;
      margin: 0 auto;
    }

    .header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 18px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
    }

    .header h1 {
      margin: 0;
      font-size: clamp(1.35rem, 2.5vw, 1.9rem);
      letter-spacing: -0.02em;
    }

    .header p {
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 0.92rem;
    }

    .status-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }

    .pill {
      font-size: 0.78rem;
      font-weight: 600;
      padding: 5px 10px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface);
    }

    .pill.ok {
      border-color: rgba(16, 185, 129, 0.45);
      color: #6ee7b7;
    }

    .pill.warn {
      border-color: rgba(245, 158, 11, 0.45);
      color: #fcd34d;
    }

    .flash-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-bottom: 16px;
    }

    .flash {
      padding: 11px 14px;
      border-radius: var(--radius);
      font-size: 0.9rem;
      border: 1px solid var(--border);
      background: var(--surface);
    }

    .flash.success {
      border-color: rgba(16, 185, 129, 0.5);
      background: rgba(16, 185, 129, 0.12);
      color: #a7f3d0;
    }

    .flash.error {
      border-color: rgba(239, 68, 68, 0.5);
      background: rgba(239, 68, 68, 0.12);
      color: #fecaca;
    }

    .kpis {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 12px;
      margin-bottom: 18px;
    }

    @media (min-width: 768px) {
      .kpis {
        grid-template-columns: repeat(4, 1fr);
      }
    }

    .kpi {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px;
    }

    .kpi .label {
      font-size: 0.78rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }

    .kpi .value {
      font-size: 1.5rem;
      font-weight: 700;
      margin-top: 4px;
    }

    .forms-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 16px;
      margin-bottom: 18px;
    }

    @media (min-width: 960px) {
      .forms-grid {
        grid-template-columns: 1fr 1fr;
      }
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
    }

    .card h2 {
      margin: 0 0 6px;
      font-size: 1.08rem;
    }

    .card .sub {
      margin: 0 0 14px;
      font-size: 0.85rem;
      color: var(--muted);
    }

    .form-row {
      display: grid;
      grid-template-columns: 1fr;
      gap: 10px;
      margin-bottom: 10px;
    }

    @media (min-width: 600px) {
      .form-row.cols-3 {
        grid-template-columns: 1fr 1fr 1fr;
      }
    }

    label {
      display: block;
      font-size: 0.8rem;
      color: var(--muted);
      margin-bottom: 4px;
      font-weight: 600;
    }

    input[type="text"],
    input[type="number"],
    select,
    textarea {
      width: 100%;
      font-size: 16px;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
    }

    textarea {
      min-height: 84px;
      resize: vertical;
    }

    button,
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 10px 14px;
      border-radius: 10px;
      border: 1px solid transparent;
      font-size: 0.9rem;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      color: #fff;
      background: var(--accent);
      min-height: 42px;
    }

    button:hover,
    .btn:hover {
      background: var(--accent-hover);
    }

    .btn-success {
      background: var(--success);
    }

    .btn-success:hover {
      background: #059669;
    }

    .btn-muted {
      background: var(--surface-2);
      color: var(--text);
      border-color: var(--border);
    }

    .btn-muted:hover {
      background: #243147;
    }

    .btn-danger {
      background: rgba(239, 68, 68, 0.16);
      color: #fca5a5;
      border-color: rgba(239, 68, 68, 0.4);
    }

    .btn-danger:hover {
      background: rgba(239, 68, 68, 0.28);
    }

    .actions-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 10px;
    }

    .filter-card {
      margin-bottom: 18px;
    }

    .filter-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 10px;
    }

    @media (min-width: 768px) {
      .filter-grid {
        grid-template-columns: 1fr 1fr 1fr auto;
        align-items: end;
      }
    }

    .checks-row {
      display: flex;
      flex-wrap: wrap;
      gap: 18px;
      margin-top: 10px;
    }

    .check-inline {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 0.88rem;
      color: var(--text);
    }

    .check-inline input {
      width: 18px;
      height: 18px;
    }

    .toolbar-top {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
    }

    .table-wrap {
      display: none;
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
    }

    @media (min-width: 900px) {
      .table-wrap {
        display: block;
      }
      .mobile-cards {
        display: none;
      }
    }

    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.86rem;
    }

    th,
    td {
      padding: 10px 12px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
    }

    th {
      background: var(--surface-2);
      color: var(--muted);
      font-size: 0.78rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      white-space: nowrap;
    }

    tr:last-child td {
      border-bottom: none;
    }

    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 6px;
      font-size: 0.75rem;
      font-weight: 700;
      background: var(--surface-2);
      border: 1px solid var(--border);
    }

    .mobile-cards {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    .lead-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px;
    }

    .lead-card-top {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
      margin-bottom: 8px;
    }

    .lead-card-title {
      margin: 0;
      font-size: 1rem;
      font-weight: 700;
    }

    .meta-list {
      display: grid;
      grid-template-columns: 1fr;
      gap: 5px;
      font-size: 0.85rem;
      margin-bottom: 8px;
    }

    .meta-key {
      color: var(--muted);
    }

    .bio-text {
      margin: 8px 0 0;
      font-size: 0.83rem;
      color: var(--muted);
      word-break: break-word;
    }

    a {
      color: #93c5fd;
      word-break: break-word;
    }

    .empty-state {
      text-align: center;
      padding: 32px 16px;
      color: var(--muted);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <div>
        <h1>CreatorLeadGen</h1>
        <p>YouTube &amp; Instagram Creator Lead Generation for Video Editors</p>
      </div>
      <div class="status-pills">
        <span class="pill {{ 'ok' if yt_configured else 'warn' }}">
          YouTube API: {{ 'Configured' if yt_configured else 'Missing Key' }}
        </span>
        <span class="pill {{ 'ok' if ig_configured else 'warn' }}">
          Instagram API: {{ 'Configured' if ig_configured else 'Missing Creds' }}
        </span>
      </div>
    </div>

    {% with messages = get_flashed_messages(with_categories=true) %}
      {% if messages %}
        <div class="flash-list">
          {% for category, message in messages %}
            <div class="flash {{ category }}">{{ message }}</div>
          {% endfor %}
        </div>
      {% endif %}
    {% endwith %}

    <div class="kpis">
      <div class="kpi">
        <div class="label">Total Leads</div>
        <div class="value">{{ total_count }}</div>
      </div>
      <div class="kpi">
        <div class="label">Filtered View</div>
        <div class="value">{{ filtered_count }}</div>
      </div>
      <div class="kpi">
        <div class="label">With Email</div>
        <div class="value">{{ email_count }}</div>
      </div>
      <div class="kpi">
        <div class="label">With Phone</div>
        <div class="value">{{ phone_count }}</div>
      </div>
    </div>

    <div class="forms-grid">
      <div class="card">
        <h2>YouTube Creator Search</h2>
        <p class="sub">Search channels by niche using the official YouTube Data API v3.</p>
        <form action="{{ url_for('search_youtube') }}" method="POST">
          <div class="form-row">
            <div>
              <label for="yt_niche">Niche / Keyword</label>
              <input
                id="yt_niche"
                name="niche"
                type="text"
                placeholder="e.g., Gaming, Podcasts, Vlogs, Education"
                value="{{ last_niche }}"
                required
              />
            </div>
          </div>
          <div class="form-row cols-3">
            <div>
              <label for="yt_min_subs">Min Subscribers</label>
              <input id="yt_min_subs" name="min_subscribers" type="number" min="0" value="5000" />
            </div>
            <div>
              <label for="yt_max_results">Max Results (1-50)</label>
              <input id="yt_max_results" name="max_results" type="number" min="1" max="50" value="20" />
            </div>
            <div>
              <label for="yt_region">Region Code</label>
              <input id="yt_region" name="region_code" type="text" maxlength="2" placeholder="US" />
            </div>
          </div>
          <div class="actions-row">
            <button type="submit">Search YouTube</button>
          </div>
        </form>
      </div>

      <div class="card">
        <h2>Instagram Creator Lookup</h2>
        <p class="sub">Look up public Business/Creator handles or URLs via Meta Graph API Business Discovery.</p>
        <form action="{{ url_for('lookup_instagram') }}" method="POST">
          <label for="ig_identifiers">Usernames or Profile URLs (one per line)</label>
          <textarea
            id="ig_identifiers"
            name="identifiers"
            placeholder="creator_handle&#10;https://www.instagram.com/another_creator/"
            required
          ></textarea>
          <div class="actions-row">
            <button type="submit">Lookup Instagram</button>
          </div>
        </form>

        {% if linked_ig_count > 0 %}
          <form action="{{ url_for('enrich_instagram_from_youtube') }}" method="POST" style="margin-top: 8px;">
            <button type="submit" class="btn-muted">
              Lookup {{ linked_ig_count }} Linked IG Handle(s) from YouTube Leads
            </button>
          </form>
        {% endif %}
      </div>
    </div>

    <div class="card filter-card">
      <h2>Filter &amp; Export Leads</h2>
      <p class="sub">Narrow down leads by platform, audience size, contact info, or keyword.</p>
      <form action="{{ url_for('index') }}" method="GET">
        <div class="filter-grid">
          <div>
            <label for="f_platform">Platform</label>
            <select id="f_platform" name="platform">
              <option value="ALL" {% if filters.platform == 'ALL' %}selected{% endif %}>All Platforms</option>
              <option value="YOUTUBE" {% if filters.platform == 'YOUTUBE' %}selected{% endif %}>YouTube</option>
              <option value="INSTAGRAM" {% if filters.platform == 'INSTAGRAM' %}selected{% endif %}>Instagram</option>
            </select>
          </div>
          <div>
            <label for="f_min_followers">Min Followers / Subscribers</label>
            <input
              id="f_min_followers"
              name="min_followers"
              type="number"
              min="0"
              value="{{ filters.min_followers }}"
            />
          </div>
          <div>
            <label for="f_q">Keyword (Name, Email, Phone, Bio, Site)</label>
            <input
              id="f_q"
              name="q"
              type="text"
              placeholder="e.g., podcast, @gmail.com"
              value="{{ filters.q }}"
            />
          </div>
          <div>
            <button type="submit" class="btn-muted">Apply Filters</button>
          </div>
        </div>
        <div class="checks-row">
          <label class="check-inline">
            <input
              type="checkbox"
              name="only_email"
              value="1"
              {% if filters.only_email %}checked{% endif %}
            />
            Show only leads with a listed email
          </label>
          <label class="check-inline">
            <input
              type="checkbox"
              name="only_phone"
              value="1"
              {% if filters.only_phone %}checked{% endif %}
            />
            Show only leads with a listed phone number
          </label>
        </div>
      </form>

      <div class="toolbar-top" style="margin-top: 14px; margin-bottom: 0;">
        <div class="actions-row" style="margin-top: 0;">
          <a
            class="btn btn-success"
            href="{{ url_for('export_excel', platform=filters.platform, min_followers=filters.min_followers, only_email='1' if filters.only_email else '0', only_phone='1' if filters.only_phone else '0', q=filters.q) }}"
          >
            Export Filtered to Excel (.xlsx)
          </a>
          <a class="btn btn-muted" href="{{ url_for('index') }}">Reset Filters</a>
        </div>
        {% if total_count > 0 %}
          <form action="{{ url_for('clear_leads') }}" method="POST" style="margin: 0;">
            <button type="submit" class="btn-danger">Clear All Leads</button>
          </form>
        {% endif %}
      </div>
    </div>

    {% if leads %}
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Creator</th>
              <th>Platform</th>
              <th>Followers / Subs</th>
              <th>Email</th>
              <th>Phone</th>
              <th>Website</th>
              <th>Bio / Description</th>
            </tr>
          </thead>
          <tbody>
            {% for lead in leads %}
              <tr>
                <td>
                  <strong>{{ lead['Creator Name'] }}</strong><br />
                  {% if lead['Profile Link'] %}
                    <a href="{{ lead['Profile Link'] }}" target="_blank" rel="noopener noreferrer">Open Profile</a>
                  {% endif %}
                </td>
                <td><span class="badge">{{ lead['Platform'] }}</span></td>
                <td>{{ "{:,}".format(lead['Subscribers / Followers']) }}</td>
                <td>{{ lead['Business Email'] }}</td>
                <td>{{ lead['Phone Number'] }}</td>
                <td>
                  {% if lead['Website'] and lead['Website'] != 'Not Listed' %}
                    <a href="{{ lead['Website'] }}" target="_blank" rel="noopener noreferrer">{{ lead['Website'] }}</a>
                  {% else %}
                    Not Listed
                  {% endif %}
                </td>
                <td>{{ lead['Bio / Description'] or 'No bio listed' }}</td>
              </tr>
            {% endfor %}
          </tbody>
        </table>
      </div>

      <div class="mobile-cards">
        {% for lead in leads %}
          <div class="lead-card">
            <div class="lead-card-top">
              <h3 class="lead-card-title">{{ lead['Creator Name'] }}</h3>
              <span class="badge">{{ lead['Platform'] }}</span>
            </div>
            <div class="meta-list">
              <div><span class="meta-key">Followers/Subs:</span> {{ "{:,}".format(lead['Subscribers / Followers']) }}</div>
              <div><span class="meta-key">Email:</span> {{ lead['Business Email'] }}</div>
              <div><span class="meta-key">Phone:</span> {{ lead['Phone Number'] }}</div>
              <div>
                <span class="meta-key">Website:</span>
                {% if lead['Website'] and lead['Website'] != 'Not Listed' %}
                  <a href="{{ lead['Website'] }}" target="_blank" rel="noopener noreferrer">{{ lead['Website'] }}</a>
                {% else %}
                  Not Listed
                {% endif %}
              </div>
              {% if lead['Profile Link'] %}
                <div>
                  <span class="meta-key">Profile:</span>
                  <a href="{{ lead['Profile Link'] }}" target="_blank" rel="noopener noreferrer">{{ lead['Profile Link'] }}</a>
                </div>
              {% endif %}
            </div>
            {% if lead['Bio / Description'] %}
              <p class="bio-text">{{ lead['Bio / Description'] }}</p>
            {% endif %}
          </div>
        {% endfor %}
      </div>
    {% else %}
      <div class="empty-state">
        No matching creator leads yet. Use the YouTube search or Instagram lookup above to collect leads.
      </div>
    {% endif %}
  </div>
</body>
</html>
"""

@app.route("/", methods=["GET"])
def index():
    platform_filter = (request.args.get("platform") or "ALL").upper()
    if platform_filter not in {"ALL", "YOUTUBE", "INSTAGRAM"}:
        platform_filter = "ALL"

    try:
        min_followers = max(0, int(request.args.get("min_followers") or 0))
    except ValueError:
        min_followers = 0

    only_email = request.args.get("only_email") == "1"
    only_phone = request.args.get("only_phone") == "1"
    query_text = (request.args.get("q") or "").strip()

    filtered = _filter_leads(
        LEADS_STORE,
        platform_filter=platform_filter,
        min_followers=min_followers,
        only_with_email=only_email,
        only_with_phone=only_phone,
        query_text=query_text,
    )

    yt_key = _get_youtube_api_key()
    ig_token, ig_business_id, _ = _get_instagram_credentials()

    linked_ig_handles = {
        item["Linked IG Handle"].strip()
        for item in LEADS_STORE
        if item["Platform"].upper() == "YOUTUBE" and item.get("Linked IG Handle", "").strip()
    }

    return render_template_string(
        DASHBOARD_TEMPLATE,
        leads=filtered,
        total_count=len(LEADS_STORE),
        filtered_count=len(filtered),
        email_count=sum(1 for l in LEADS_STORE if l["Business Email"] != "Not Listed"),
        phone_count=sum(1 for l in LEADS_STORE if l["Phone Number"] != "Not Listed"),
        linked_ig_count=len(linked_ig_handles),
        yt_configured=bool(yt_key),
        ig_configured=bool(ig_token and ig_business_id),
        last_niche=request.args.get("niche") or "",
        filters={
            "platform": platform_filter,
            "min_followers": min_followers,
            "only_email": only_email,
            "only_phone": only_phone,
            "q": query_text,
        },
    )

@app.route("/search/youtube", methods=["POST"])
def search_youtube():
    niche = (request.form.get("niche") or "").strip()
    region_code = (request.form.get("region_code") or "").strip().upper()

    try:
        min_subscribers = max(0, int(request.form.get("min_subscribers") or 0))
        max_results = min(50, max(1, int(request.form.get("max_results") or 20)))
    except ValueError:
        flash("Minimum subscribers and max results must be valid whole numbers.", "error")
        return redirect(url_for("index", niche=niche))

    if not niche:
        flash("Please enter a YouTube niche or keyword.", "error")
        return redirect(url_for("index"))

    api_key = _get_youtube_api_key()
    if not api_key:
        flash(
            "YOUTUBE_API_KEY is not configured. Set it in your environment variables or .env file.",
            "error",
        )
        return redirect(url_for("index", niche=niche))

    try:
        results = search_youtube_creators(
            api_key=api_key,
            niche=niche,
            max_results=max_results,
            min_subscribers=min_subscribers,
            region_code=region_code,
        )
        added = _add_leads(results)
        flash(
            f"YouTube search complete: {len(results)} matching channel(s) found, {added} new lead(s) added.",
            "success",
        )
    except (ValueError, RuntimeError) as exc:
        flash(str(exc), "error")
    except Exception as exc:
        flash(f"Unexpected YouTube search error: {exc}", "error")

    return redirect(url_for("index", niche=niche))

@app.route("/lookup/instagram", methods=["POST"])
def lookup_instagram():
    raw_input = request.form.get("identifiers") or ""
    identifiers = [line.strip() for line in raw_input.splitlines() if line.strip()]

    if not identifiers:
        flash("Enter at least one Instagram username or profile URL.", "error")
        return redirect(url_for("index"))

    access_token, business_id, graph_version = _get_instagram_credentials()
    if not access_token or not business_id:
        flash(
            "INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_BUSINESS_ACCOUNT_ID must be set in environment variables.",
            "error",
        )
        return redirect(url_for("index"))

    try:
        fetched, errors = lookup_instagram_creators_batch(
            access_token=access_token,
            ig_business_id=business_id,
            identifiers=identifiers,
            graph_api_version=graph_version,
        )
        added = _add_leads(fetched)
        if added > 0:
            flash(f"Instagram lookup complete: {added} creator profile(s) added.", "success")
        if errors:
            flash(f"Some Instagram lookups could not be completed: {' | '.join(errors[:3])}", "error")
        elif added == 0:
            flash("No eligible public Instagram Business/Creator profiles were returned.", "error")
    except InstagramServiceError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        flash(f"Unexpected Instagram lookup error: {exc}", "error")

    return redirect(url_for("index"))

@app.route("/enrich/instagram", methods=["POST"])
def enrich_instagram_from_youtube():
    access_token, business_id, graph_version = _get_instagram_credentials()
    if not access_token or not business_id:
        flash(
            "INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_BUSINESS_ACCOUNT_ID must be set in environment variables.",
            "error",
        )
        return redirect(url_for("index"))

    handles = sorted(
        {
            item["Linked IG Handle"].strip()
            for item in LEADS_STORE
            if item["Platform"].upper() == "YOUTUBE" and item.get("Linked IG Handle", "").strip()
        }
    )

    if not handles:
        flash("No linked Instagram handles were found in current YouTube leads.", "error")
        return redirect(url_for("index"))

    try:
        fetched, errors = lookup_instagram_creators_batch(
            access_token=access_token,
            ig_business_id=business_id,
            identifiers=handles,
            graph_api_version=graph_version,
        )
        added = _add_leads(fetched)
        if added > 0:
            flash(f"Added {added} Instagram creator profile(s) from YouTube links.", "success")
        if errors:
            flash(f"Skipped handles: {' | '.join(errors[:3])}", "error")
    except InstagramServiceError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        flash(f"Unexpected enrichment error: {exc}", "error")

    return redirect(url_for("index"))

@app.route("/leads/clear", methods=["POST"])
def clear_leads():
    LEADS_STORE.clear()
    flash("All collected leads have been cleared.", "success")
    return redirect(url_for("index"))

@app.route("/export/excel", methods=["GET"])
def export_excel() -> Response:
    platform_filter = (request.args.get("platform") or "ALL").upper()
    if platform_filter not in {"ALL", "YOUTUBE", "INSTAGRAM"}:
        platform_filter = "ALL"

    try:
        min_followers = max(0, int(request.args.get("min_followers") or 0))
    except ValueError:
        min_followers = 0

    only_email = request.args.get("only_email") == "1"
    only_phone = request.args.get("only_phone") == "1"
    query_text = (request.args.get("q") or "").strip()

    export_rows = _filter_leads(
        LEADS_STORE,
        platform_filter=platform_filter,
        min_followers=min_followers,
        only_with_email=only_email,
        only_with_phone=only_phone,
        query_text=query_text,
    )

    if not export_rows:
        flash("No leads match the current selection for Excel export.", "error")
        return redirect(url_for("index"))

    columns = [
        "Platform",
        "Creator Name",
        "Handle / ID",
        "Profile Link",
        "Subscribers / Followers",
        "Total Views",
        "Total Videos / Posts",
        "Country",
        "Business Email",
        "Phone Number",
        "Website",
        "Bio / Description",
    ]
    dataframe = pd.DataFrame(export_rows)[columns]

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        dataframe.to_excel(writer, index=False, sheet_name="Creator Leads")
        worksheet = writer.sheets["Creator Leads"]
        for col_idx, col_name in enumerate(dataframe.columns, start=1):
            max_cell_len = max(
                [len(str(col_name))] + [len(str(val)) for val in dataframe[col_name]]
            )
            col_letter = worksheet.cell(row=1, column=col_idx).column_letter
            worksheet.column_dimensions[col_letter].width = min(max_cell_len + 4, 55)

    buffer.seek(0)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"CreatorLeadGen_Leads_{timestamp}.xlsx"

    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

if __name__ == "__main__":
    port = int(os.getenv("PORT") or "5000")
    debug_mode = (os.getenv("FLASK_DEBUG") or "").strip().lower() in {"1", "true", "yes"}
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
