"""
Retra Configuration
Loads settings from TOML config file with sensible defaults.
"""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Optional

CONFIG_DIR = Path(__file__).parent
PROJECT_ROOT = CONFIG_DIR.parent

# Load .env file if present (for background processes that don't inherit shell env)
_env_file = PROJECT_ROOT / ".env"
if _env_file.exists():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip().strip('"').strip("'")
            if key and val and key not in os.environ:
                os.environ[key] = val
DATA_DIR = PROJECT_ROOT / "data"
SCREENSHOTS_DIR = DATA_DIR / "screenshots"
DB_PATH = DATA_DIR / "retra.db"
HEARTBEAT_PATH = DATA_DIR / "daemon.heartbeat"
PID_PATH = DATA_DIR / "daemon.pid"
PIPELINE_STATUS_PATH = DATA_DIR / "pipeline_status.json"


@dataclass
class CaptureConfig:
    poll_interval: int = 3
    screenshot_interval: int = 180
    idle_threshold: int = 300
    screenshot_quality: int = 40
    max_title_length: int = 500


@dataclass
class PrivacyConfig:
    blocked_apps: list[str] = field(default_factory=lambda: ["1Password", "Keychain Access"])
    blocked_url_patterns: list[str] = field(default_factory=lambda: ["bank", "chase.com"])
    # Still tracked as activity, but never screenshotted (private conversations).
    screenshot_skip_apps: list[str] = field(default_factory=lambda: [
        "Messages", "WhatsApp", "Signal", "Telegram", "FaceTime",
        "Passwords", "System Settings",
    ])
    blur_screenshots: bool = False
    # Screenshot images only. Their text is kept as activity (event_retention_days).
    retention_days: int = 2
    event_retention_days: int = 0  # events/URLs/sessions/screen text; 0 = keep forever


@dataclass
class CategoryConfig:
    coding: list[str] = field(default_factory=lambda: [
        "VS Code", "Code", "Xcode", "Terminal", "iTerm", "PyCharm",
        "IntelliJ", "WebStorm", "Cursor", "Warp", "Alacritty", "Vim", "Neovim"
    ])
    communication: list[str] = field(default_factory=lambda: [
        "Slack", "Discord", "Messages", "Zoom", "Teams", "Telegram", "WhatsApp"
    ])
    browsing: list[str] = field(default_factory=lambda: [
        "Safari", "Chrome", "Firefox", "Arc", "Brave", "Edge"
    ])
    entertainment: list[str] = field(default_factory=lambda: [
        "Spotify", "Music", "VLC", "IINA", "Podcasts"
    ])
    writing: list[str] = field(default_factory=lambda: [
        "Obsidian", "Notion", "Bear", "Notes", "Craft", "Pages", "Word"
    ])
    learning: list[str] = field(default_factory=lambda: [
        "Anki", "Kindle", "Books"
    ])

    # Domain-to-category mapping for URL-based categorization
    DOMAIN_CATEGORIES: ClassVar[dict[str, str]] = {
        # Entertainment
        "youtube.com": "entertainment", "netflix.com": "entertainment",
        "twitch.tv": "entertainment", "reddit.com": "entertainment",
        "twitter.com": "entertainment", "x.com": "entertainment",
        "instagram.com": "entertainment", "tiktok.com": "entertainment",
        "facebook.com": "entertainment", "9gag.com": "entertainment",
        "news.ycombinator.com": "entertainment", "imgur.com": "entertainment",
        "spotify.com": "entertainment", "soundcloud.com": "entertainment",
        # Coding
        "github.com": "coding", "gitlab.com": "coding",
        "stackoverflow.com": "coding", "stackexchange.com": "coding",
        "npmjs.com": "coding", "pypi.org": "coding",
        "crates.io": "coding", "docs.python.org": "coding",
        "developer.mozilla.org": "coding", "devdocs.io": "coding",
        "pkg.go.dev": "coding", "docs.rs": "coding",
        "vercel.com": "coding", "netlify.com": "coding",
        "hub.docker.com": "coding", "bitbucket.org": "coding",
        # AI Tools (productive work)
        "claude.ai": "coding", "chat.openai.com": "coding",
        "chatgpt.com": "coding", "gemini.google.com": "coding",
        "copilot.microsoft.com": "coding", "perplexity.ai": "coding",
        "anthropic.com": "coding", "openai.com": "learning",
        "huggingface.co": "coding", "replicate.com": "coding",
        # Professional / Outreach / Work tools
        "linkedin.com": "communication", "angel.co": "communication",
        "wellfound.com": "communication", "indeed.com": "communication",
        "glassdoor.com": "communication", "lever.co": "communication",
        "greenhouse.io": "communication", "workable.com": "communication",
        # Project management & productivity
        "linear.app": "coding", "jira.atlassian.com": "coding",
        "trello.com": "coding", "asana.com": "coding",
        "clickup.com": "coding", "monday.com": "coding",
        "figma.com": "coding", "miro.com": "coding",
        "whimsical.com": "coding", "excalidraw.com": "coding",
        # Learning
        "coursera.org": "learning", "udemy.com": "learning",
        "khanacademy.org": "learning", "edx.org": "learning",
        "arxiv.org": "learning", "scholar.google.com": "learning",
        "wikipedia.org": "learning", "en.wikipedia.org": "learning",
        "medium.com": "learning", "substack.com": "learning",
        "dev.to": "learning", "hashnode.dev": "learning",
        "leetcode.com": "learning", "hackerrank.com": "learning",
        # Communication
        "mail.google.com": "communication", "outlook.live.com": "communication",
        "slack.com": "communication", "discord.com": "communication",
        "teams.microsoft.com": "communication", "zoom.us": "communication",
        "calendar.google.com": "communication",
        # Writing
        "notion.so": "writing", "docs.google.com": "writing",
        "obsidian.md": "writing", "coda.io": "writing",
        "airtable.com": "writing",
        # Cloud / DevOps (productive)
        "console.aws.amazon.com": "coding", "cloud.google.com": "coding",
        "portal.azure.com": "coding", "dashboard.heroku.com": "coding",
        "app.supabase.com": "coding", "firebase.google.com": "coding",
    }

    # Categories that count as productive/focus work
    PRODUCTIVE_CATEGORIES: ClassVar[set[str]] = {
        "coding", "writing", "learning",
    }

    def categorize_domain(self, domain: str) -> Optional[str]:
        """Categorize by domain. Returns None if unknown."""
        domain = domain.lower()
        if domain in self.DOMAIN_CATEGORIES:
            return self.DOMAIN_CATEGORIES[domain]
        # Check parent domain (e.g. en.wikipedia.org -> wikipedia.org)
        parts = domain.split(".")
        if len(parts) > 2:
            parent = ".".join(parts[-2:])
            if parent in self.DOMAIN_CATEGORIES:
                return self.DOMAIN_CATEGORIES[parent]
        return None

    def categorize(self, app_name: str, window_title: str = "", url: str = "") -> str:
        """Determine category for an app + window title + optional URL combo."""
        app_lower = app_name.lower()
        title_lower = window_title.lower()

        # Browser sub-categorization — prefer URL over window title
        browser_apps = [b.lower() for b in self.browsing]
        if app_lower in browser_apps or any(b in app_lower for b in browser_apps):
            # If we have a URL, use domain-based categorization first
            if url:
                try:
                    domain = url.split("://", 1)[1].split("/")[0].split(":")[0]
                    if domain.startswith("www."):
                        domain = domain[4:]
                    cat = self.categorize_domain(domain)
                    if cat:
                        return cat
                except (IndexError, AttributeError):
                    pass

            # Fall back to title-based heuristics
            entertainment_signals = [
                "youtube", "netflix", "twitch", "reddit", "twitter",
                "instagram", "tiktok", "hacker news", "9gag"
            ]
            learning_signals = [
                "coursera", "udemy", "khan academy", "documentation",
                "tutorial", "docs.", "arxiv", "paper", "lecture",
                "lesson", "course", "leetcode", "hackerrank"
            ]
            coding_signals = [
                "github", "gitlab", "stackoverflow", "stack overflow",
                "npm", "pypi", "crates.io", "docs.python", "claude",
                "chatgpt", "copilot", "pull request", "merge request",
                "pipeline", "deploy", "build", "jira", "linear",
                "figma", "supabase", "firebase", "vercel", "aws console"
            ]
            communication_signals = [
                "linkedin", "gmail", "outlook", "email", "inbox",
                "slack", "discord", "messages"
            ]
            writing_signals = [
                "notion", "google docs", "obsidian", "coda",
                "airtable", "confluence"
            ]
            if any(s in title_lower for s in entertainment_signals):
                return "entertainment"
            if any(s in title_lower for s in coding_signals):
                return "coding"
            if any(s in title_lower for s in writing_signals):
                return "writing"
            if any(s in title_lower for s in learning_signals):
                return "learning"
            if any(s in title_lower for s in communication_signals):
                return "communication"
            return "browsing"

        # Direct app matching
        for category, apps in [
            ("coding", self.coding),
            ("communication", self.communication),
            ("entertainment", self.entertainment),
            ("writing", self.writing),
            ("learning", self.learning),
        ]:
            if any(a.lower() in app_lower or app_lower in a.lower() for a in apps):
                return category

        return "other"


@dataclass
class AIConfig:
    provider: str = "claude"  # "claude", "ollama" or "openai" (see export/llm.py)
    claude_model: str = "claude-sonnet-5-5"
    claude_api_key: Optional[str] = None
    ollama_model: str = "llama3.1:8b"
    ollama_url: str = "http://localhost:11434"
    # Any OpenAI-compatible endpoint (vLLM, LM Studio, a self-hosted Qwen).
    # The key is read from the env var named here, never from this file.
    openai_base_url: str = ""
    openai_model: str = ""
    openai_api_key_env: str = "OPENAI_API_KEY"
    # A provider per job, where it differs from `provider`:
    # summary, commitments, wiki.
    tasks: dict = field(default_factory=dict)


@dataclass
class ObsidianConfig:
    vault_path: str = "~/Documents/Obsidian/MyVault"
    daily_notes_folder: str = "Retra"
    template: str = "default"

    @property
    def resolved_vault_path(self) -> Path:
        return Path(self.vault_path).expanduser()

    @property
    def output_dir(self) -> Path:
        return self.resolved_vault_path / self.daily_notes_folder


@dataclass
class DashboardConfig:
    port: int = 5173
    auto_open: bool = True


@dataclass
class SourcesConfig:
    # Claude Code session logs: what was asked, decided and changed per project.
    claude_code: bool = True
    claude_code_dir: str = "~/.claude/projects"
    # Commits of local git repos: what shipped and why (squash-merged PRs
    # carry their description). Read with `git log`, never pushed anywhere.
    git_commits: bool = True
    # Events from macOS Calendar (every account synced into Calendar.app):
    # who, when, the meeting link. Read on-device with EventKit.
    calendar: bool = True
    # Meeting transcripts, one entry per place (see capture/transcripts.py):
    # {"kind": "google_drive", "account": "you@work.com"} or
    # {"kind": "folder", "path": "~/Dropbox/Transcripts"}.
    transcripts: list = field(default_factory=list)
    # Commitments ledger (export/commitments.py): every few hours, new
    # transcripts, sessions, mail/chat screen text and event notes are read
    # by headless Claude Code (`claude -p`, on your subscription), or by
    # the model named under [ai.tasks] commitments.
    commitments: bool = True

    @property
    def resolved_claude_code_dir(self) -> Path:
        return Path(self.claude_code_dir).expanduser()


@dataclass
class TodosConfig:
    # Calendar (its title in macOS Calendar, e.g. a Google account's
    # address) that timed todos become events in. Empty: no events, and the
    # menubar reminds you instead. Set it in config/settings.local.toml.
    calendar: str = ""
    reminder_minutes: int = 10
    default_minutes: int = 30
    suggestions: bool = True


@dataclass
class Settings:
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)
    categories: CategoryConfig = field(default_factory=CategoryConfig)
    ai: AIConfig = field(default_factory=AIConfig)
    obsidian: ObsidianConfig = field(default_factory=ObsidianConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    todos: TodosConfig = field(default_factory=TodosConfig)


def _apply(settings: "Settings", raw: dict):
    for section, values in raw.items():
        target = getattr(settings, section, None)
        if target is None or not isinstance(values, dict):
            continue
        for k, v in values.items():
            if hasattr(target, k):
                setattr(target, k, v)
    if not settings.ai.claude_api_key:
        settings.ai.claude_api_key = os.environ.get("ANTHROPIC_API_KEY")


def load_settings(config_path: Optional[str] = None) -> Settings:
    """Load settings from TOML file, falling back to defaults."""
    path = Path(config_path) if config_path else CONFIG_DIR / "settings.toml"

    if not path.exists():
        return Settings()

    with open(path, "rb") as f:
        raw = tomllib.load(f)

    settings = Settings()

    _apply(settings, raw)
    # Personal values (emails, calendar names) that shouldn't go in the
    # tracked settings.toml: config/settings.local.toml, gitignored.
    local = path.with_name("settings.local.toml")
    if config_path is None and local.exists():
        with open(local, "rb") as f:
            _apply(settings, tomllib.load(f))
    return settings


# Singleton
_settings: Optional[Settings] = None

def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings
