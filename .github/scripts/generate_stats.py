#!/usr/bin/env python3
"""Generate the local SVG cards used in the GitHub Statistics section.

The workflow runs this daily and commits the refreshed cards under
``assets/stats/``. Contribution data comes from GitHub's GraphQL contribution
calendar so private contributions can be counted in aggregate when
``STATS_TOKEN`` is available; private repository names and languages are never
requested or rendered. Language data is built from public repositories only.
"""

from __future__ import annotations

import calendar
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[2]
OUTPUT_DIR = ROOT / "assets" / "stats"

DHAKA = timezone(timedelta(hours=6), "UTC+6")
DEFAULT_LOGIN = "aa-jim"
EXCLUDED_REPOS = {"deoldify", "sd-automatic1111"}
MAX_LANGUAGES = 6

# Palette shared with the banner and quest-log artwork.
BG = "#0D0B0E"
PANEL_TOP = "#171116"
BORDER = "#2E1A25"
ACCENT = "#FF4D6D"
ACCENT_SOFT = "#FF8FA3"
TEXT = "#F3E9ED"
BODY = "#C9D1D9"
MUTED = "#9A8790"
TRACK = "#261720"

FONT_SANS = "Arial, Helvetica, sans-serif"
FONT_MONO = "Consolas, 'Courier New', monospace"

LANGUAGE_COLORS = {
    "JavaScript": "#F1E05A",
    "TypeScript": "#3178C6",
    "Python": "#3572A5",
    "CSS": "#663399",
    "HTML": "#E34C26",
    "Java": "#B07219",
    "C++": "#F34B7D",
    "C": "#8C8C8C",
    "C#": "#178600",
    "Batchfile": "#C1F12E",
    "Shell": "#89E051",
    "PHP": "#4F5D95",
    "Ruby": "#701516",
    "Go": "#00ADD8",
    "Rust": "#DEA584",
    "Kotlin": "#A97BFF",
    "Swift": "#F05138",
    "Dart": "#00B4AB",
    "Lua": "#4E6BD6",
    "R": "#198CE7",
    "SCSS": "#C6538C",
    "Vue": "#41B883",
    "Svelte": "#FF3E00",
    "Jupyter Notebook": "#DA5B0B",
    "GDScript": "#355570",
    "GLSL": "#5686A5",
    "PowerShell": "#4D8BC9",
    "Dockerfile": "#5B9BD5",
    "MATLAB": "#E16737",
    "Assembly": "#9A7B4F",
    "Other": "#8B949E",
}
FALLBACK_COLORS = ["#FF4D6D", "#7AA2F7", "#F1E05A", "#73DACA", "#BB9AF7", "#FF9E64"]

USER_QUERY = """
query ProfileUser($login: String!) {
  user(login: $login) {
    createdAt
  }
}
"""

CONTRIBUTIONS_QUERY = """
query ProfileContributions($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      # GitHub keeps private contributions out of the day-by-day calendar and
      # exposes only their aggregate count ("restricted" in the API).
      restrictedContributionsCount
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class Streak:
    current: int
    current_start: date | None
    current_end: date | None
    longest: int
    longest_start: date | None
    longest_end: date | None


@dataclass(frozen=True)
class ProfileStats:
    total: int
    created: date
    created_label: str
    streak: Streak
    days: dict[date, int]
    today: date
    generated_at: datetime


class GitHubError(RuntimeError):
    """Raised when GitHub returns an error we cannot recover from."""


def esc(value: Any) -> str:
    return escape(str(value), {'"': "&quot;"})


def _request_json(
    url: str,
    token: str | None,
    *,
    payload: dict[str, Any] | None = None,
    attempts: int = 3,
) -> tuple[Any, Any]:
    """Fetch JSON with a small retry loop; returns (body, headers)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "aa-jim-profile-stats",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        request = Request(url, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with urlopen(request, timeout=45) as response:
                body = json.loads(response.read().decode("utf-8"))
                return body, response.headers
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            last_error = GitHubError(f"GitHub returned HTTP {exc.code}: {detail}")
            if exc.code not in (429, 500, 502, 503, 504) or attempt == attempts:
                raise last_error from exc
        except URLError as exc:
            last_error = GitHubError(f"Could not reach GitHub: {exc.reason}")
            if attempt == attempts:
                raise last_error from exc
        time.sleep(2 * attempt)
    raise last_error or GitHubError("GitHub request failed")


def graphql(token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    body, _ = _request_json(
        "https://api.github.com/graphql",
        token,
        payload={"query": query, "variables": variables},
    )
    errors = body.get("errors") if isinstance(body, dict) else None
    if errors:
        messages = "; ".join(str(item.get("message", "unknown GraphQL error")) for item in errors)
        raise GitHubError(f"GitHub GraphQL error: {messages}")
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise GitHubError("GitHub GraphQL response did not contain data.")
    return data


def restricted_counts_for_ranges(
    login: str,
    token: str,
    ranges: list[tuple[str, str]],
) -> list[int]:
    """Return restricted (private) contribution counts for UTC date ranges.

    GitHub's contribution calendar omits private contributions and only exposes
    their totals through ``restrictedContributionsCount``. Querying that field
    for narrower ranges lets us recover the per-day private counts needed for
    an accurate streak without ever exposing repository names or details.
    """
    results: list[int] = []
    for offset in range(0, len(ranges), 31):
        chunk = ranges[offset : offset + 31]
        var_defs = ["$login: String!"]
        variables: dict[str, Any] = {"login": login}
        aliases: list[str] = []
        for index, (start, end) in enumerate(chunk):
            var_defs.append(f"$start{index}: DateTime!, $end{index}: DateTime!")
            variables[f"start{index}"] = start
            variables[f"end{index}"] = end
            aliases.append(
                f"p{index}: contributionsCollection(from: $start{index}, to: $end{index}) "
                "{ restrictedContributionsCount }"
            )
        query = (
            f"query PrivateCounts({', '.join(var_defs)}) {{ user(login: $login) {{ "
            f"{' '.join(aliases)} }} }}"
        )
        data = graphql(token, query, variables)
        user_data = data.get("user") or {}
        for index in range(len(chunk)):
            item = user_data.get(f"p{index}") or {}
            results.append(int(item.get("restrictedContributionsCount") or 0))
    return results


def fetch_private_days(login: str, token: str, year: int) -> dict[date, int]:
    """Recover the per-day private contribution counts for one calendar year."""
    month_ranges: list[tuple[str, str]] = []
    month_starts: list[date] = []
    for month in range(1, 13):
        start = date(year, month, 1)
        last_day = calendar.monthrange(year, month)[1]
        end = date(year, month, last_day)
        month_starts.append(start)
        month_ranges.append(
            (f"{start.isoformat()}T00:00:00Z", f"{end.isoformat()}T23:59:59Z")
        )

    month_counts = restricted_counts_for_ranges(login, token, month_ranges)
    private_days: dict[date, int] = {}

    for month_index, month_count in enumerate(month_counts):
        if month_count <= 0:
            continue
        start = month_starts[month_index]
        days_in_month = calendar.monthrange(year, start.month)[1]
        day_ranges: list[tuple[str, str]] = []
        for day_number in range(1, days_in_month + 1):
            day = date(year, start.month, day_number)
            day_ranges.append(
                (f"{day.isoformat()}T00:00:00Z", f"{day.isoformat()}T23:59:59Z")
            )
        day_counts = restricted_counts_for_ranges(login, token, day_ranges)
        for day_number, count in enumerate(day_counts, start=1):
            if count > 0:
                private_days[date(year, start.month, day_number)] = count

    return private_days


def fetch_contributions(login: str, token: str) -> tuple[datetime, dict[date, int]]:
    """Return account creation time and per-day contribution counts.

    Public contributions come from the contribution calendar. When the token can
    see shared private contribution counts, those aggregate counts are resolved
    to UTC days in small batches and added to the same per-day totals.
    """
    profile = graphql(token, USER_QUERY, {"login": login})
    user = profile.get("user")
    if not user or not user.get("createdAt"):
        raise GitHubError(f"GitHub user '{login}' was not found.")
    created_at = datetime.fromisoformat(user["createdAt"].replace("Z", "+00:00"))

    current_year = datetime.now(DHAKA).year
    first_year = created_at.astimezone(DHAKA).year
    day_counts: dict[date, int] = {}

    for year in range(first_year, current_year + 1):
        data = graphql(
            token,
            CONTRIBUTIONS_QUERY,
            {
                "login": login,
                "from": f"{year}-01-01T00:00:00Z",
                "to": f"{year}-12-31T23:59:59Z",
            },
        )
        user_data = data.get("user") or {}
        collection = user_data.get("contributionsCollection") or {}
        calendar_data = collection.get("contributionCalendar") or {}
        for week in calendar_data.get("weeks") or []:
            for day in week.get("contributionDays") or []:
                day_value = date.fromisoformat(day["date"])
                count = int(day.get("contributionCount") or 0)
                # Calendar weeks can overlap at year boundaries; keep the max
                # so a day is never counted twice.
                day_counts[day_value] = max(day_counts.get(day_value, 0), count)

        if int(collection.get("restrictedContributionsCount") or 0) > 0:
            for private_day, count in fetch_private_days(login, token, year).items():
                day_counts[private_day] = day_counts.get(private_day, 0) + count

    return created_at, day_counts


def _api_get(url: str, token: str | None) -> tuple[Any, Any]:
    return _request_json(url, token)


def fetch_languages(login: str, token: str | None) -> dict[str, int]:
    """Aggregate language bytes across public, non-fork repositories."""
    repositories: list[dict[str, Any]] = []
    page = 1
    while True:
        body, _ = _api_get(
            f"https://api.github.com/users/{login}/repos?type=owner&per_page=100&page={page}",
            token,
        )
        if not isinstance(body, list):
            raise GitHubError("GitHub repositories response was not a list.")
        repositories.extend(body)
        if len(body) < 100:
            break
        page += 1

    totals: dict[str, int] = {}
    for repo in repositories:
        if repo.get("fork") or repo.get("private"):
            continue
        if str(repo.get("name", "")).lower() in EXCLUDED_REPOS:
            continue
        languages_url = repo.get("languages_url")
        if not languages_url:
            continue
        languages, _ = _api_get(languages_url, token)
        if not isinstance(languages, dict):
            continue
        for language, byte_count in languages.items():
            totals[language] = totals.get(language, 0) + int(byte_count or 0)

    return {language: count for language, count in totals.items() if count > 0}


def compute_streak(day_counts: dict[date, int], today: date) -> Streak:
    active = sorted(day for day, count in day_counts.items() if count > 0 and day <= today)
    if not active:
        return Streak(0, None, None, 0, None, None)

    longest = 0
    longest_start = longest_end = None
    run_start = run_end = active[0]
    previous = active[0]

    def consider(start: date, end: date) -> None:
        nonlocal longest, longest_start, longest_end
        length = (end - start).days + 1
        if length > longest:
            longest = length
            longest_start, longest_end = start, end

    for day in active[1:]:
        if (day - previous).days == 1:
            run_end = day
        else:
            consider(run_start, run_end)
            run_start = run_end = day
        previous = day
    consider(run_start, run_end)

    active_set = set(active)
    if today in active_set:
        current_end = today
    elif today - timedelta(days=1) in active_set:
        current_end = today - timedelta(days=1)
    else:
        current_end = None

    current = 0
    current_start = None
    if current_end is not None:
        current_start = current_end
        while current_start - timedelta(days=1) in active_set:
            current_start -= timedelta(days=1)
        current = (current_end - current_start).days + 1

    return Streak(
        current=current,
        current_start=current_start,
        current_end=current_end,
        longest=longest,
        longest_start=longest_start,
        longest_end=longest_end,
    )


def build_profile_stats(
    *,
    created_at: datetime,
    day_counts: dict[date, int],
    generated_at: datetime,
) -> ProfileStats:
    local_generated = generated_at.astimezone(DHAKA)
    today = local_generated.date()
    created = created_at.astimezone(DHAKA).date()
    positive_days = {day: count for day, count in day_counts.items() if count > 0 and day <= today}
    return ProfileStats(
        total=sum(positive_days.values()),
        created=created,
        created_label=format_date(created),
        streak=compute_streak(positive_days, today),
        days=positive_days,
        today=today,
        generated_at=local_generated,
    )


def format_date(value: date) -> str:
    return f"{value.strftime('%b')} {value.day}, {value.year}"


def format_span(start: date | None, end: date | None) -> str:
    if start is None or end is None:
        return "—"
    if start == end:
        return format_date(start)
    if start.year == end.year:
        return f"{start.strftime('%b')} {start.day} – {end.strftime('%b')} {end.day}, {end.year}"
    return f"{format_date(start)} – {format_date(end)}"


def _svg_open(width: int, height: int, title: str, desc: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc" '
        f'font-family="{FONT_SANS}">\n'
        f"  <title id=\"title\">{esc(title)}</title>\n"
        f"  <desc id=\"desc\">{esc(desc)}</desc>\n"
    )


def _card_frame(width: int, height: int, gradient_id: str) -> str:
    return f"""  <defs>
    <linearGradient id="{gradient_id}" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="{PANEL_TOP}"/>
      <stop offset="1" stop-color="{BG}"/>
    </linearGradient>
  </defs>
  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="12" fill="url(#{gradient_id})" stroke="{BORDER}"/>
  <path d="M 22 1 H 72" stroke="{ACCENT}" stroke-width="3" stroke-linecap="round"/>
  <path d="M {width - 72} {height - 1} H {width - 22}" stroke="{ACCENT}" stroke-width="3" stroke-linecap="round"/>
"""


def _header(width: int, title: str, kicker: str, *, y: int = 38) -> str:
    return (
        f'  <text x="28" y="{y}" font-size="19" font-weight="700" fill="{ACCENT}">{esc(title)}</text>\n'
        f'  <text x="{width - 28}" y="{y - 1}" text-anchor="end" font-family="{FONT_MONO}" '
        f'font-size="10" letter-spacing="1.3" fill="{MUTED}">{esc(kicker)}</text>\n'
    )


def _recent_activity_cells(stats: ProfileStats, x: int, y: int) -> str:
    columns, rows = 5, 7
    cell, gap = 13, 5
    start = stats.today - timedelta(days=columns * rows - 1)
    values = [
        stats.days.get(start + timedelta(days=column * rows + row), 0)
        for column in range(columns)
        for row in range(rows)
    ]
    peak = max(values) if values else 0
    palette = ["#1D141A", "#4B1B2C", "#7D1935", "#C12D4A", ACCENT]

    parts = []
    for column in range(columns):
        for row in range(rows):
            value = values[column * rows + row]
            if value <= 0 or peak <= 0:
                level = 0
            else:
                ratio = value / peak
                level = 1 if ratio <= 0.25 else 2 if ratio <= 0.5 else 3 if ratio <= 0.75 else 4
            cell_x = x + column * (cell + gap)
            cell_y = y + row * (cell + gap)
            parts.append(
                f'    <rect x="{cell_x}" y="{cell_y}" width="{cell}" height="{cell}" '
                f'rx="3" fill="{palette[level]}"/>'
            )
    return (
        f'  <text x="{x}" y="{y - 10}" font-family="{FONT_MONO}" font-size="9.5" '
        f'letter-spacing="1.2" fill="{MUTED}">LAST 35 DAYS</text>\n'
        '  <g aria-hidden="true">\n' + "\n".join(parts) + "\n  </g>\n"
    )


def render_overview(stats: ProfileStats) -> str:
    width, height = 440, 210
    title = f"GitHub Statistics — {stats.total:,} total contributions"
    desc = f"Total GitHub contributions since {stats.created_label}."
    parts = [
        _svg_open(width, height, title, desc),
        _card_frame(width, height, "overview-bg"),
        _header(width, "GitHub Statistics", "UPDATED DAILY"),
    ]

    digits = len(str(stats.total))
    number_size = 68 if digits <= 3 else 58 if digits == 4 else 48 if digits == 5 else 40
    parts.append(
        f'  <text x="28" y="128" font-size="{number_size}" font-weight="700" '
        f'letter-spacing="-1" fill="{TEXT}">{stats.total:,}</text>\n'
        f'  <rect x="28" y="143" width="34" height="3" rx="1.5" fill="{ACCENT}"/>\n'
        f'  <text x="28" y="167" font-size="15.5" font-weight="600" fill="{TEXT}">Total Contributions</text>\n'
        f'  <text x="28" y="191" font-family="{FONT_MONO}" font-size="11.5" '
        f'fill="{MUTED}">{esc(stats.created_label)} – Present</text>\n'
    )
    parts.append(_recent_activity_cells(stats, x=327, y=68))
    parts.append("</svg>\n")
    return "".join(parts)


def language_color(language: str, index: int) -> str:
    return LANGUAGE_COLORS.get(language, FALLBACK_COLORS[index % len(FALLBACK_COLORS)])


def display_languages(totals: dict[str, int]) -> list[tuple[str, float, str]]:
    if not totals or sum(totals.values()) <= 0:
        return []
    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0].lower()))
    if len(ordered) > MAX_LANGUAGES:
        head = ordered[: MAX_LANGUAGES - 1]
        other = sum(byte_count for _, byte_count in ordered[MAX_LANGUAGES - 1 :])
        ordered = head + [("Other", other)]
    total_bytes = sum(byte_count for _, byte_count in ordered)
    return [
        (language, byte_count * 100.0 / total_bytes, language_color(language, index))
        for index, (language, byte_count) in enumerate(ordered)
    ]


def render_languages(totals: dict[str, int]) -> str:
    width, height = 440, 210
    languages = display_languages(totals)
    title = "Most Used Languages"
    desc = "Share of code by language across public repositories."
    parts = [
        _svg_open(width, height, title, desc),
        _card_frame(width, height, "languages-bg"),
        _header(width, "Most Used Languages", "PUBLIC CODE"),
    ]

    bar_x, bar_y, bar_w, bar_h = 28, 60, 384, 10
    parts.append(
        f'  <defs><clipPath id="language-bar"><rect x="{bar_x}" y="{bar_y}" '
        f'width="{bar_w}" height="{bar_h}" rx="5"/></clipPath></defs>\n'
        f'  <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5" fill="{TRACK}"/>\n'
    )

    if not languages:
        parts.append(
            f'  <text x="{bar_x}" y="105" font-size="14" fill="{BODY}">'
            "No public language data yet.</text>\n"
        )
    else:
        segments = []
        cursor = float(bar_x)
        for index, (_, percent, color) in enumerate(languages):
            segment_width = bar_w * percent / 100.0
            gap = 1.5 if index < len(languages) - 1 else 0.0
            draw_width = max(0.0, segment_width - gap)
            if draw_width > 0:
                segments.append(
                    f'    <rect x="{cursor:.2f}" y="{bar_y}" width="{draw_width:.2f}" '
                    f'height="{bar_h}" fill="{color}"/>'
                )
            cursor += segment_width
        parts.append(
            '  <g clip-path="url(#language-bar)">\n' + "\n".join(segments) + "\n  </g>\n"
        )

        column_x = [28, 228]
        row_y = [105, 131, 157]
        for index, (language, percent, color) in enumerate(languages):
            column = index % 2
            row = index // 2
            x = column_x[column]
            y = row_y[row]
            label = f"{percent:.2f}%"
            parts.append(
                f'  <g>'
                f'<title>{esc(language)} {esc(label)}</title>'
                f'<circle cx="{x + 4.5}" cy="{y - 4.5}" r="4.5" fill="{color}"/>'
                f'<text x="{x + 16}" y="{y}" font-size="13" fill="{BODY}">{esc(language)}</text>'
                f'<text x="{x + 184}" y="{y}" text-anchor="end" font-family="{FONT_MONO}" '
                f'font-size="11.5" fill="{MUTED}">{esc(label)}</text>'
                f"</g>\n"
            )

    parts.append(
        f'  <text x="28" y="191" font-family="{FONT_MONO}" font-size="10" '
        f'fill="{MUTED}">Share of code across public repositories</text>\n'
    )
    parts.append("</svg>\n")
    return "".join(parts)


def _ring_arc(cx: float, cy: float, radius: float, gap_half_angle: float = 34.0) -> str:
    start_angle = -90.0 + gap_half_angle
    end_angle = 270.0 - gap_half_angle
    start_x = cx + radius * math.cos(math.radians(start_angle))
    start_y = cy + radius * math.sin(math.radians(start_angle))
    end_x = cx + radius * math.cos(math.radians(end_angle))
    end_y = cy + radius * math.sin(math.radians(end_angle))
    return (
        f"M {start_x:.2f} {start_y:.2f} A {radius} {radius} 0 1 1 "
        f"{end_x:.2f} {end_y:.2f}"
    )


def render_streak(stats: ProfileStats) -> str:
    width, height = 880, 234
    streak = stats.streak
    title = (
        f"Contribution Streak — {streak.current} day current, "
        f"{streak.longest} day longest"
    )
    desc = (
        f"Total contributions: {stats.total:,}. Current streak: {streak.current} days. "
        f"Longest streak: {streak.longest} days."
    )
    updated = stats.generated_at.astimezone(DHAKA)
    updated_label = f"UPDATED {updated.strftime('%d %b %Y').upper()} · {updated.strftime('%H:%M')} UTC+6"

    parts = [
        _svg_open(width, height, title, desc),
        _card_frame(width, height, "streak-bg"),
        _header(width, "Contribution Streak", updated_label),
        f'  <path d="M 293 66 V 206" stroke="{BORDER}" stroke-width="1.5"/>\n',
        f'  <path d="M 587 66 V 206" stroke="{BORDER}" stroke-width="1.5"/>\n',
    ]

    # Total contributions, left column.
    total_size = 54 if len(str(stats.total)) <= 4 else 44
    parts.append(
        f'  <g text-anchor="middle">'
        f'<text x="158" y="128" font-size="{total_size}" font-weight="700" fill="{TEXT}">{stats.total:,}</text>'
        f'<text x="158" y="164" font-size="14.5" font-weight="600" fill="{BODY}">Total Contributions</text>'
        f'<text x="158" y="190" font-family="{FONT_MONO}" font-size="11.5" fill="{MUTED}">'
        f"{esc(stats.created_label)} – Present</text></g>\n"
    )

    # Current streak, centre hero with the gap ring and flame.
    ring_cx, ring_cy, ring_radius = 440.0, 122.0, 35.0
    value_size = 30 if streak.current < 100 else 24
    if streak.current > 0:
        current_label = format_span(streak.current_start, streak.current_end)
    else:
        current_label = "Start a streak today"
    parts.append(
        f'  <g text-anchor="middle">'
        f'<circle cx="{ring_cx}" cy="{ring_cy}" r="{ring_radius}" fill="none" '
        f'stroke="{TRACK}" stroke-width="6"/>'
        f'<path d="{_ring_arc(ring_cx, ring_cy, ring_radius)}" fill="none" '
        f'stroke="{ACCENT}" stroke-width="6" stroke-linecap="round"/>'
        f'<g transform="translate({ring_cx} 80)" aria-hidden="true">'
        f'<path d="M0 -11 C4 -6 8 -1 8 5 C8 10 4 13 0 13 C-4 13 -8 10 -8 5 '
        f'C-8 0 -4 -3 -2 -6 C-2 -3 0 -1 1 0 C1 -4 0 -8 0 -11 Z" fill="{ACCENT}"/>'
        f'<path d="M0 1 C2 4 3 6 3 8 C3 10 1.5 11.5 0 11.5 C-1.5 11.5 -3 10 -3 8 '
        f'C-3 6 -1 4 0 1 Z" fill="{BG}" opacity="0.55"/>'
        f"</g>"
        f'<text x="{ring_cx}" y="132" font-size="{value_size}" font-weight="700" fill="{TEXT}">'
        f"{streak.current}</text>"
        f'<text x="{ring_cx}" y="181" font-size="14" font-weight="700" fill="{ACCENT_SOFT}">'
        "Current Streak</text>"
        f'<text x="{ring_cx}" y="202" font-family="{FONT_MONO}" font-size="11" fill="{MUTED}">'
        f"{esc(current_label)}</text></g>\n"
    )

    # Longest streak, right column.
    longest_label = format_span(streak.longest_start, streak.longest_end) if streak.longest else "No contributions yet"
    parts.append(
        f'  <g text-anchor="middle">'
        f'<text x="722" y="128" font-size="54" font-weight="700" fill="{TEXT}">{streak.longest}</text>'
        f'<text x="722" y="164" font-size="14.5" font-weight="600" fill="{BODY}">Longest Streak</text>'
        f'<text x="722" y="190" font-family="{FONT_MONO}" font-size="11.5" fill="{MUTED}">'
        f"{esc(longest_label)}</text></g>\n"
    )

    parts.append("</svg>\n")
    return "".join(parts)


def write_svg(path: Path, content: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding="utf-8") == content:
        print(f"{path.relative_to(ROOT)}: unchanged")
        return False
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    print(f"{path.relative_to(ROOT)}: updated")
    return True


def main() -> int:
    login = os.environ.get("PROFILE_USERNAME", DEFAULT_LOGIN).strip() or DEFAULT_LOGIN
    stats_token = os.environ.get("STATS_TOKEN", "").strip()
    default_token = os.environ.get("GITHUB_TOKEN", "").strip()

    if not stats_token:
        print(
            "::warning::STATS_TOKEN is not set; contribution totals may exclude private activity.",
            file=sys.stderr,
        )
        print("STATS_TOKEN is not set; falling back to public contribution data.", file=sys.stderr)

    contribution_token = stats_token or default_token
    if not contribution_token:
        print(
            "A GitHub token is required to read contribution data. Set STATS_TOKEN "
            "(recommended) or GITHUB_TOKEN.",
            file=sys.stderr,
        )
        return 1

    created_at, day_counts = fetch_contributions(login, contribution_token)
    generated_at = datetime.now(DHAKA)
    stats = build_profile_stats(
        created_at=created_at,
        day_counts=day_counts,
        generated_at=generated_at,
    )
    print(f"Fetched contribution calendar for {login}.")

    languages_path = OUTPUT_DIR / "languages.svg"
    languages: dict[str, int] | None = None
    try:
        # Only the default token is used here, and private repositories are
        # explicitly skipped by fetch_languages(), so private languages never
        # reach this card.
        languages = fetch_languages(login, default_token or None)
    except Exception as exc:  # noqa: BLE001 - keep the other cards refreshing
        print(
            f"Warning: could not refresh language data ({type(exc).__name__}: {exc}).",
            file=sys.stderr,
        )
        if not languages_path.exists():
            raise

    write_svg(OUTPUT_DIR / "overview.svg", render_overview(stats))
    if languages is not None:
        write_svg(languages_path, render_languages(languages))
    else:
        print(f"{languages_path.relative_to(ROOT)}: kept previous version")
    write_svg(OUTPUT_DIR / "streak.svg", render_streak(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
