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

# Palette used by the original github-readme-stats / streak-stats URLs.
CARD_BG = "#0D1117"
CARD_TITLE = "#FF4D6D"
CARD_ICON = "#FF4D6D"
CARD_TEXT = "#C9D1D9"
CARD_RING = "#FF4D6D"
STREAK_NUM = "#FEFEFE"
STREAK_LABEL = "#FEFEFE"
STREAK_DATES = "#9E9E9E"
STREAK_STROKE = "#E4E2E2"

CARD_FONT = "'Segoe UI', Ubuntu, Sans-Serif"
CARD_STAT_FONT = "'Segoe UI', Ubuntu, \"Helvetica Neue\", Sans-Serif"
LANG_FONT = "'Segoe UI', Ubuntu, Sans-Serif"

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


@dataclass(frozen=True)
class ProfileDetails:
    name: str
    stars: int
    commits: int
    prs: int
    issues: int
    contributed_to: int
    reviews: int
    followers: int
    repos: int
    rank_level: str
    rank_percentile: float


STATS_QUERY = """
query ProfileDetails($login: String!) {
  user(login: $login) {
    name
    login
    followers { totalCount }
    pullRequests(first: 1) { totalCount }
    openIssues: issues(states: OPEN) { totalCount }
    closedIssues: issues(states: CLOSED) { totalCount }
    repositoriesContributedTo(
      first: 1
      contributionTypes: [COMMIT, ISSUE, PULL_REQUEST, REPOSITORY]
    ) { totalCount }
    contributionsCollection { totalPullRequestReviewContributions }
    repositories(first: 100, ownerAffiliations: OWNER, orderBy: {direction: DESC, field: STARGAZERS}) {
      totalCount
      nodes { stargazers { totalCount } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

MORE_REPOS_QUERY = """
query ProfileRepos($login: String!, $after: String) {
  user(login: $login) {
    repositories(first: 100, after: $after, ownerAffiliations: OWNER, orderBy: {direction: DESC, field: STARGAZERS}) {
      totalCount
      nodes { stargazers { totalCount } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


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


def _search_total_commits(login: str, token: str) -> int:
    body, _ = _api_get(
        f"https://api.github.com/search/commits?q=author%3A{login}&per_page=1",
        token,
    )
    if not isinstance(body, dict) or body.get("total_count") is None:
        raise GitHubError("GitHub commit search response did not contain total_count.")
    return int(body["total_count"])


def _contribution_commit_total(login: str, token: str, first_year: int, last_year: int) -> int:
    """Fallback commit count: sum contribution commits year by year."""
    var_defs = ["$login: String!"]
    variables: dict[str, Any] = {"login": login}
    aliases: list[str] = []
    for index, year in enumerate(range(first_year, last_year + 1)):
        var_defs.append(f"$from{index}: DateTime!, $to{index}: DateTime!")
        variables[f"from{index}"] = f"{year}-01-01T00:00:00Z"
        variables[f"to{index}"] = f"{year}-12-31T23:59:59Z"
        aliases.append(
            f"y{index}: contributionsCollection(from: $from{index}, to: $to{index}) "
            "{ totalCommitContributions }"
        )
    query = (
        f"query CommitTotals({', '.join(var_defs)}) {{ user(login: $login) {{ "
        f"{' '.join(aliases)} }} }}"
    )
    data = graphql(token, query, variables)
    user = data.get("user") or {}
    return sum(
        int((user.get(f"y{index}") or {}).get("totalCommitContributions") or 0)
        for index in range(len(aliases))
    )


def calculate_rank(
    *,
    commits: int,
    prs: int,
    issues: int,
    reviews: int,
    stars: int,
    followers: int,
) -> tuple[str, float]:
    """Mirror github-readme-stats' rank formula (include_all_commits=true)."""
    commits_median, commits_weight = 1000.0, 2.0
    prs_median, prs_weight = 50.0, 3.0
    issues_median, issues_weight = 25.0, 1.0
    reviews_median, reviews_weight = 2.0, 1.0
    stars_median, stars_weight = 50.0, 4.0
    followers_median, followers_weight = 10.0, 1.0
    total_weight = (
        commits_weight + prs_weight + issues_weight + reviews_weight + stars_weight + followers_weight
    )

    def exponential_cdf(x: float) -> float:
        return 1.0 - 2.0 ** (-x)

    def log_normal_cdf(x: float) -> float:
        return x / (1.0 + x)

    rank = 1.0 - (
        commits_weight * exponential_cdf(commits / commits_median)
        + prs_weight * exponential_cdf(prs / prs_median)
        + issues_weight * exponential_cdf(issues / issues_median)
        + reviews_weight * exponential_cdf(reviews / reviews_median)
        + stars_weight * log_normal_cdf(stars / stars_median)
        + followers_weight * log_normal_cdf(followers / followers_median)
    ) / total_weight

    percentile = rank * 100.0
    thresholds = [1, 12.5, 25, 37.5, 50, 62.5, 75, 87.5, 100]
    levels = ["S", "A+", "A", "A-", "B+", "B", "B-", "C+", "C"]
    level = levels[-1]
    for threshold, candidate in zip(thresholds, levels):
        if percentile <= threshold:
            level = candidate
            break
    return level, percentile


def fetch_profile_details(
    login: str,
    token: str,
    *,
    first_year: int,
    last_year: int,
) -> ProfileDetails:
    """Fetch the numbers shown on the GitHub stats card."""
    data = graphql(token, STATS_QUERY, {"login": login})
    user = data.get("user") or {}
    if not user:
        raise GitHubError(f"GitHub user '{login}' was not found.")

    repositories = user.get("repositories") or {}
    nodes = list(repositories.get("nodes") or [])
    page_info = repositories.get("pageInfo") or {}
    while page_info.get("hasNextPage") and page_info.get("endCursor"):
        page = graphql(
            token,
            MORE_REPOS_QUERY,
            {"login": login, "after": page_info["endCursor"]},
        )
        more = ((page.get("user") or {}).get("repositories")) or {}
        nodes.extend(more.get("nodes") or [])
        page_info = more.get("pageInfo") or {}

    stars = sum(
        int((node.get("stargazers") or {}).get("totalCount") or 0)
        for node in nodes
    )
    try:
        commits = _search_total_commits(login, token)
    except Exception as exc:  # noqa: BLE001 - fall back to contribution totals
        print(
            f"Warning: commit search failed ({type(exc).__name__}: {exc}); "
            "using annual contribution commit totals.",
            file=sys.stderr,
        )
        commits = _contribution_commit_total(login, token, first_year, last_year)

    prs = int((user.get("pullRequests") or {}).get("totalCount") or 0)
    issues = int((user.get("openIssues") or {}).get("totalCount") or 0) + int(
        (user.get("closedIssues") or {}).get("totalCount") or 0
    )
    contributed_to = int(
        (user.get("repositoriesContributedTo") or {}).get("totalCount") or 0
    )
    reviews = int(
        (user.get("contributionsCollection") or {}).get(
            "totalPullRequestReviewContributions"
        )
        or 0
    )
    followers = int((user.get("followers") or {}).get("totalCount") or 0)
    level, percentile = calculate_rank(
        commits=commits,
        prs=prs,
        issues=issues,
        reviews=reviews,
        stars=stars,
        followers=followers,
    )
    name = (user.get("name") or user.get("login") or login).strip()
    return ProfileDetails(
        name=name,
        stars=stars,
        commits=commits,
        prs=prs,
        issues=issues,
        contributed_to=contributed_to,
        reviews=reviews,
        followers=followers,
        repos=int(repositories.get("totalCount") or 0),
        rank_level=level,
        rank_percentile=percentile,
    )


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
        f'viewBox="0 0 {width} {height}" fill="none" role="img" '
        f'aria-labelledby="title desc">\n'
        f'  <title id="title">{esc(title)}</title>\n'
        f'  <desc id="desc">{esc(desc)}</desc>\n'
    )


def _num(value: float) -> str:
    """Format a number the way JavaScript would in SVG attributes."""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


MEASURE_WIDTHS = [
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 0, 0, 0, 0, 0.2796875, 0.2765625, 0.3546875, 0.5546875,
    0.5546875, 0.8890625, 0.665625, 0.190625, 0.3328125, 0.3328125, 0.3890625,
    0.5828125, 0.2765625, 0.3328125, 0.2765625, 0.3015625, 0.5546875, 0.5546875,
    0.5546875, 0.5546875, 0.5546875, 0.5546875, 0.5546875, 0.5546875, 0.5546875,
    0.5546875, 0.2765625, 0.2765625, 0.584375, 0.5828125, 0.584375, 0.5546875,
    1.0140625, 0.665625, 0.665625, 0.721875, 0.721875, 0.665625, 0.609375,
    0.7765625, 0.721875, 0.2765625, 0.5, 0.665625, 0.5546875, 0.8328125,
    0.721875, 0.7765625, 0.665625, 0.7765625, 0.721875, 0.665625, 0.609375,
    0.721875, 0.665625, 0.94375, 0.665625, 0.665625, 0.609375, 0.2765625,
    0.3546875, 0.2765625, 0.4765625, 0.5546875, 0.3328125, 0.5546875, 0.5546875,
    0.5, 0.5546875, 0.5546875, 0.2765625, 0.5546875, 0.5546875, 0.221875,
    0.240625, 0.5, 0.221875, 0.8328125, 0.5546875, 0.5546875, 0.5546875, 0.5546875,
    0.3328125, 0.5, 0.2765625, 0.5546875, 0.5, 0.721875, 0.5, 0.5, 0.5, 0.3546875,
    0.259375, 0.353125, 0.5890625,
]


def measure_text(text: str, font_size: float = 10) -> float:
    average = 0.5279276315789471
    total = 0.0
    for character in text:
        codepoint = ord(character)
        total += MEASURE_WIDTHS[codepoint] if codepoint < len(MEASURE_WIDTHS) else average
    return total * font_size


def k_format(value: float) -> str:
    """Compact number formatting used by github-readme-stats."""
    sign = -1 if value < 0 else 1
    absolute = abs(value)
    if absolute < 1000:
        return str(int(sign * absolute))
    rounded = math.floor(absolute / 1000.0 * 10 + 0.5) / 10
    text = f"{rounded:.1f}".rstrip("0").rstrip(".")
    prefix = "-" if sign < 0 else ""
    return f"{prefix}{text}k"


STAT_ICONS = {
    "stars": (
        '<path fill-rule="evenodd" d="M8 .25a.75.75 0 01.673.418l1.882 3.815 '
        '4.21.612a.75.75 0 01.416 1.279l-3.046 2.97.719 4.192a.75.75 0 01-1.088.791L8 '
        '12.347l-3.766 1.98a.75.75 0 01-1.088-.79l.72-4.194L.818 6.374a.75.75 0 01.416-1.28l4.21-.611L7.327.668A.75.75 '
        '0 018 .25zm0 2.445L6.615 5.5a.75.75 0 01-.564.41l-3.097.45 2.24 2.184a.75.75 0 01.216.664l-.528 '
        '3.084 2.769-1.456a.75.75 0 01.698 0l2.77 1.456-.53-3.084a.75.75 0 01.216-.664l2.24-2.183-3.096-.45a.75.75 '
        '0 01-.564-.41L8 2.694v.001z"/>'
    ),
    "commits": (
        '<path fill-rule="evenodd" d="M1.643 3.143L.427 1.927A.25.25 0 000 2.104V5.75c0 '
        '.138.112.25.25.25h3.646a.25.25 0 00.177-.427L2.715 4.215a6.5 6.5 0 11-1.18 '
        '4.458.75.75 0 10-1.493.154 8.001 8.001 0 101.6-5.684zM7.75 4a.75.75 0 01.75.75v2.992l2.028.812a.75.75 '
        '0 01-.557 1.392l-2.5-1A.75.75 0 017 8.25v-3.5A.75.75 0 017.75 4z"/>'
    ),
    "prs": (
        '<path fill-rule="evenodd" d="M7.177 3.073L9.573.677A.25.25 0 0110 .854v4.792a.25.25 '
        '0 01-.427.177L7.177 3.427a.25.25 0 010-.354zM3.75 2.5a.75.75 0 100 1.5.75.75 0 '
        '000-1.5zm-2.25.75a2.25 2.25 0 113 2.122v5.256a2.251 2.251 0 11-1.5 0V5.372A2.25 2.25 '
        '0 011.5 3.25zM11 2.5h-1V4h1a1 1 0 011 1v5.628a2.251 2.251 0 101.5 0V5A2.5 2.5 0 '
        '0011 2.5zm1 10.25a.75.75 0 111.5 0 .75.75 0 01-1.5 0zM3.75 12a.75.75 0 100 '
        '1.5.75.75 0 000-1.5z"/>'
    ),
    "issues": (
        '<path fill-rule="evenodd" d="M8 1.5a6.5 6.5 0 100 13 6.5 6.5 0 000-13zM0 8a8 8 0 '
        '1116 0A8 8 0 010 8zm9 3a1 1 0 11-2 0 1 1 0 012 0zm-.25-6.25a.75.75 0 00-1.5 '
        '0v3.5a.75.75 0 001.5 0v-3.5z"/>'
    ),
    "contribs": (
        '<path fill-rule="evenodd" d="M2 2.5A2.5 2.5 0 014.5 0h8.75a.75.75 0 '
        '01.75.75v12.5a.75.75 0 01-.75.75h-2.5a.75.75 0 110-1.5h1.75v-2h-8a1 1 0 '
        '00-.714 1.7.75.75 0 01-1.072 1.05A2.495 2.495 0 012 11.5v-9zm10.5-1V9h-8c-.356 '
        '0-.694.074-1 .208V2.5a1 1 0 011-1h8zM5 12.25v3.25a.25.25 0 00.4.2l1.45-1.087a.25.25 '
        '0 01.3 0L8.6 15.7a.25.25 0 00.4-.2v-3.25a.25.25 0 00-.25-.25h-3.5a.25.25 0 '
        '00-.25.25z"/>'
    ),
}


def render_overview(details: ProfileDetails) -> str:
    """Render the GitHub stats card in the github-readme-stats layout."""
    width, height = 467, 195
    name = details.name.strip() or DEFAULT_LOGIN
    apostrophe = "" if name.lower().endswith("s") else "s"
    title_text = f"{name}'{apostrophe} GitHub Stats"
    title = f"{title_text}, Rank: {details.rank_level}"
    rows = [
        ("stars", "Total Stars Earned", details.stars),
        ("commits", "Total Commits", details.commits),
        ("prs", "Total PRs", details.prs),
        ("issues", "Total Issues", details.issues),
        ("contribs", "Contributed to (last year)", details.contributed_to),
    ]
    desc = ", ".join(f"{label}: {value}" for _, label, value in rows)

    parts = [
        _svg_open(width, height, title, desc),
        "  <style>\n"
        f"    .header {{ font: 600 18px {CARD_FONT}; fill: {CARD_TITLE}; }}\n"
        f"    .stat {{ font: 600 14px {CARD_STAT_FONT}; fill: {CARD_TEXT}; }}\n"
        "    .bold { font-weight: 700; }\n"
        "    .not_bold { font-weight: 400; }\n"
        f"    .icon {{ fill: {CARD_ICON}; }}\n"
        f"    .rank-text {{ font: 800 24px {CARD_FONT}; fill: {CARD_TEXT}; }}\n"
        f"    .rank-circle-rim {{ stroke: {CARD_RING}; fill: none; stroke-width: 6; opacity: 0.2; }}\n"
        f"    .rank-circle {{ stroke: {CARD_RING}; fill: none; stroke-width: 6; stroke-linecap: round; opacity: 0.8; }}\n"
        "  </style>\n",
        f'  <rect data-testid="card-bg" x="0.5" y="0.5" rx="4.5" height="99%" '
        f'width="{width - 1}" fill="{CARD_BG}" stroke-opacity="0"/>\n',
        f'  <g data-testid="card-title" transform="translate(25, 35)">'
        f'<text x="0" y="0" class="header" data-testid="header">{esc(title_text)}</text></g>\n',
        '  <g data-testid="main-card-body" transform="translate(0, 55)">\n',
    ]

    # Rank ring, horizontally positioned the same way as github-readme-stats.
    circumference = 2 * math.pi * 40
    progress = 100.0 - details.rank_percentile
    dash_offset = ((100.0 - progress) / 100.0) * circumference
    rank_x = 390.5
    rank_y = height / 2 - 50
    parts.append(
        f'    <g data-testid="rank-circle" transform="translate({_num(rank_x)}, {_num(rank_y)})">\n'
        f'      <circle class="rank-circle-rim" cx="-10" cy="8" r="40"/>\n'
        f'      <circle class="rank-circle" cx="-10" cy="8" r="40" stroke-dasharray="250" '
        f'stroke-dashoffset="{dash_offset:.2f}" transform="rotate(-90 -10 8)"/>\n'
        '      <g class="rank-text">\n'
        f'        <text x="-5" y="3" alignment-baseline="central" dominant-baseline="central" '
        f'text-anchor="middle">{esc(details.rank_level)}</text>\n'
        "      </g>\n"
        "    </g>\n"
    )

    for index, (stat_id, label, value) in enumerate(rows):
        y = index * 25
        parts.append(
            f'    <g transform="translate(0, {y})">'
            f'<g transform="translate(25, 0)">'
            f'<svg data-testid="icon" class="icon" viewBox="0 0 16 16" version="1.1" '
            f'width="16" height="16">{STAT_ICONS[stat_id]}</svg>'
            f'<text class="stat bold" x="25" y="12.5">{esc(label)}:</text>'
            f'<text class="stat bold" x="219.01" y="12.5" data-testid="{stat_id}">'
            f"{esc(k_format(value))}</text></g></g>\n"
        )

    parts.append("  </g>\n</svg>\n")
    return "".join(parts)


def language_color(language: str, index: int) -> str:
    return LANGUAGE_COLORS.get(language, FALLBACK_COLORS[index % len(FALLBACK_COLORS)])


def display_languages(totals: dict[str, int]) -> list[tuple[str, float, str]]:
    """Top public languages, matching github-readme-stats' compact layout."""
    if not totals or sum(totals.values()) <= 0:
        return []
    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0].lower()))
    ordered = ordered[:MAX_LANGUAGES]
    total_bytes = sum(byte_count for _, byte_count in ordered)
    if total_bytes <= 0:
        return []
    return [
        (language, byte_count * 100.0 / total_bytes, language_color(language, index))
        for index, (language, byte_count) in enumerate(ordered)
    ]


def render_languages(totals: dict[str, int]) -> str:
    """Render the compact Most Used Languages card."""
    width = 300
    languages = display_languages(totals)
    count = len(languages)
    height = 90 + math.floor(count / 2 + 0.5) * 25
    title = "Most Used Languages"
    desc = "Share of code by language across public repositories."

    parts = [
        _svg_open(width, height, title, desc),
        "  <style>\n"
        f"    .header {{ font: 600 18px {CARD_FONT}; fill: {CARD_TITLE}; }}\n"
        f"    .stat {{ font: 600 14px {CARD_STAT_FONT}; fill: {CARD_TEXT}; }}\n"
        "    .bold { font-weight: 700; }\n"
        f"    .lang-name {{ font: 400 11px {LANG_FONT}; fill: {CARD_TEXT}; }}\n"
        "  </style>\n",
        f'  <rect data-testid="card-bg" x="0.5" y="0.5" rx="4.5" height="99%" '
        f'width="{width - 1}" fill="{CARD_BG}" stroke-opacity="0"/>\n',
        f'  <g data-testid="card-title" transform="translate(25, 35)">'
        f'<text x="0" y="0" class="header" data-testid="header">{esc(title)}</text></g>\n',
        '  <g data-testid="main-card-body" transform="translate(0, 55)">\n',
        '    <svg data-testid="lang-items" x="25">\n',
    ]

    if not languages:
        parts.append(
            '      <text x="0" y="11" class="stat bold" fill="#C9D1D9">No languages data.</text>\n'
        )
    else:
        padding_right = 50
        offset_width = width - padding_right
        cursor = 0.0
        bars: list[str] = []
        for _, percent, color in languages:
            segment = round(percent * offset_width / 100.0, 2)
            bar_width = segment + 10 if segment < 10 else segment
            bars.append(
                f'        <rect mask="url(#rect-mask)" data-testid="lang-progress" '
                f'x="{_num(cursor)}" y="0" width="{_num(bar_width)}" height="8" fill="{color}"/>'
            )
            cursor += segment
        parts.append(
            '      <mask id="rect-mask">\n'
            f'        <rect x="0" y="0" width="{offset_width}" height="8" fill="white" rx="5"/>\n'
            "      </mask>\n"
            + "\n".join(bars)
            + "\n"
        )

        longest = max(languages, key=lambda item: len(item[0]))
        longest_label = f"{longest[0]} {longest[1]:.2f}%"
        gap = max(150.0, 20.0 + measure_text(longest_label, 11))
        split = math.ceil(count / 2)
        columns = [languages[:split], languages[split:]]

        parts.append('      <g transform="translate(0, 25)">\n')
        for column_index, column in enumerate(columns):
            if not column:
                continue
            column_x = 0.0 if column_index == 0 else gap
            parts.append(f'        <g transform="translate({_num(column_x)}, 0)">\n')
            for row_index, (language, percent, color) in enumerate(column):
                parts.append(
                    f'          <g transform="translate(0, {row_index * 25})">'
                    f'<circle cx="5" cy="6" r="5" fill="{color}"/>'
                    f'<text data-testid="lang-name" x="15" y="10" class="lang-name">'
                    f"{esc(language)} {percent:.2f}%</text></g>\n"
                )
            parts.append("        </g>\n")
        parts.append("      </g>\n")

    parts.append("    </svg>\n  </g>\n</svg>\n")
    return "".join(parts)


def _streak_date(value: date | None, today: date) -> str:
    if value is None:
        return "-"
    if value.year == today.year:
        return f"{value.strftime('%b')} {value.day}"
    return f"{value.strftime('%b')} {value.day}, {value.year}"


def _streak_range(start: date | None, end: date | None, today: date) -> str:
    if start is None or end is None:
        return "-"
    first = _streak_date(start, today)
    if start == end:
        return first
    return f"{first} - {_streak_date(end, today)}"


def render_streak(stats: ProfileStats) -> str:
    """Render the GitHub Streak card in the streak-stats layout."""
    width, height = 495, 195
    streak = stats.streak
    title = "GitHub Streak"
    desc = (
        f"Total contributions: {stats.total:,}. Current streak: {streak.current} days. "
        f"Longest streak: {streak.longest} days."
    )
    total_range = f"{_streak_date(stats.created, stats.today)} - Present"
    current_range = _streak_range(streak.current_start, streak.current_end, stats.today)
    longest_range = _streak_range(streak.longest_start, streak.longest_end, stats.today)
    columns = [82.5, 247.5, 412.5]
    font = "'Segoe UI', Ubuntu, sans-serif"

    parts = [
        _svg_open(width, height, title, desc),
        "  <defs>\n"
        '    <clipPath id="outer_rectangle">\n'
        f'      <rect width="{width}" height="{height}" rx="4.5"/>\n'
        "    </clipPath>\n"
        '    <mask id="mask_out_ring_behind_fire">\n'
        f'      <rect width="{width}" height="{height}" fill="white"/>\n'
        f'      <ellipse id="mask-ellipse" cx="{_num(columns[1])}" cy="32" rx="13" ry="18" fill="black"/>\n'
        "    </mask>\n"
        "  </defs>\n",
        '  <g clip-path="url(#outer_rectangle)">\n',
        '    <rect stroke="#000000" stroke-opacity="0" fill="#0D1117" rx="4.5" x="0.5" y="0.5" '
        f'width="{width - 1}" height="{height - 1}"/>\n',
        '    <g>\n'
        f'      <line x1="165" y1="28" x2="165" y2="170" stroke-width="1" stroke="{STREAK_STROKE}"/>\n'
        f'      <line x1="330" y1="28" x2="330" y2="170" stroke-width="1" stroke="{STREAK_STROKE}"/>\n'
        "    </g>\n",
    ]

    # Total contributions (left column).
    parts.append(
        f'    <g transform="translate({_num(columns[0])}, 48)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_NUM}" font-family="{font}" '
        f'font-weight="700" font-size="28" stroke-width="0">{stats.total:,}</text></g>\n'
        f'    <g transform="translate({_num(columns[0])}, 84)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_LABEL}" font-family="{font}" '
        f'font-weight="400" font-size="14" stroke-width="0">Total Contributions</text></g>\n'
        f'    <g transform="translate({_num(columns[0])}, 114)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_DATES}" font-family="{font}" '
        f'font-weight="400" font-size="12" stroke-width="0">{esc(total_range)}</text></g>\n'
    )

    # Current streak (centre column) with ring and flame.
    ring_cx = columns[1]
    parts.append(
        f'    <g transform="translate({_num(ring_cx)}, 108)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{CARD_RING}" font-family="{font}" '
        f'font-weight="700" font-size="14" stroke-width="0">Current Streak</text></g>\n'
        f'    <g transform="translate({_num(ring_cx)}, 145)">'
        f'<text x="0" y="21" text-anchor="middle" fill="{STREAK_DATES}" font-family="{font}" '
        f'font-weight="400" font-size="12" stroke-width="0">{esc(current_range)}</text></g>\n'
        f'    <g mask="url(#mask_out_ring_behind_fire)">'
        f'<circle cx="{_num(ring_cx)}" cy="71" r="40" fill="none" stroke="{CARD_RING}" '
        f'stroke-width="5"/></g>\n'
        f'    <g transform="translate({_num(ring_cx)}, 19.5)">'
        '<path d="M -12 -0.5 L 15 -0.5 L 15 23.5 L -12 23.5 L -12 -0.5 Z" fill="none"/>'
        '<path d="M 1.5 0.67 C 1.5 0.67 2.24 3.32 2.24 5.47 C 2.24 7.53 0.89 9.2 -1.17 9.2 C '
        '-3.23 9.2 -4.79 7.53 -4.79 5.47 L -4.76 5.11 C -6.78 7.51 -8 10.62 -8 13.99 C -8 '
        '18.41 -4.42 22 0 22 C 4.42 22 8 18.41 8 13.99 C 8 8.6 5.41 3.79 1.5 0.67 Z M -0.29 '
        '19 C -2.07 19 -3.51 17.6 -3.51 15.86 C -3.51 14.24 -2.46 13.1 -0.7 12.74 C 1.07 '
        '12.38 2.9 11.53 3.92 10.16 C 4.31 11.45 4.51 12.81 4.51 14.2 C 4.51 16.85 2.36 19 '
        f'-0.29 19 Z" fill="{CARD_RING}"/></g>\n'
        f'    <g transform="translate({_num(ring_cx)}, 48)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_NUM}" font-family="{font}" '
        f'font-weight="700" font-size="28" stroke-width="0">{streak.current}</text></g>\n'
    )

    # Longest streak (right column).
    parts.append(
        f'    <g transform="translate({_num(columns[2])}, 48)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_NUM}" font-family="{font}" '
        f'font-weight="700" font-size="28" stroke-width="0">{streak.longest}</text></g>\n'
        f'    <g transform="translate({_num(columns[2])}, 84)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_LABEL}" font-family="{font}" '
        f'font-weight="400" font-size="14" stroke-width="0">Longest Streak</text></g>\n'
        f'    <g transform="translate({_num(columns[2])}, 114)">'
        f'<text x="0" y="32" text-anchor="middle" fill="{STREAK_DATES}" font-family="{font}" '
        f'font-weight="400" font-size="12" stroke-width="0">{esc(longest_range)}</text></g>\n'
    )

    parts.append("  </g>\n</svg>\n")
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

    details: ProfileDetails | None = None
    try:
        details = fetch_profile_details(
            login,
            contribution_token,
            first_year=stats.created.year,
            last_year=stats.today.year,
        )
    except Exception as exc:  # noqa: BLE001 - keep the other cards refreshing
        print(
            f"Warning: could not refresh GitHub stats ({type(exc).__name__}: {exc}).",
            file=sys.stderr,
        )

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

    overview_path = OUTPUT_DIR / "overview.svg"
    if details is not None:
        write_svg(overview_path, render_overview(details))
    elif overview_path.exists():
        print(f"{overview_path.relative_to(ROOT)}: kept previous version")
    else:
        print(f"{overview_path.relative_to(ROOT)}: skipped (stats unavailable)", file=sys.stderr)
    if languages is not None:
        write_svg(languages_path, render_languages(languages))
    else:
        print(f"{languages_path.relative_to(ROOT)}: kept previous version")
    write_svg(OUTPUT_DIR / "streak.svg", render_streak(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
