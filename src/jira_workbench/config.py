from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomlkit


DEFAULT_CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "jira-wb" / "config.toml"
# Local data store (synced issues, shadows, meta caches) -- a shared home for
# potentially several projects, so it belongs under XDG_DATA_HOME (app data)
# rather than requiring every user to pick and remember their own path, the
# same way a mail client keeps one local profile/mailbox regardless of where
# it's launched from.
DEFAULT_JIRA_DIR = Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser() / "jira-wb"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class FreshdeskSettings:
    slug: str
    domain: str
    api_key: str


@dataclass(frozen=True)
class ProjectSettings:
    key: str
    default: bool = False
    read_only: bool = False
    history_months: int | None = None
    component_field: str | None = None
    exclude_assignees: tuple[str, ...] = ()
    fix_version_single_select: bool = False


@dataclass(frozen=True)
class WorkbenchConfig:
    project: str | None = None
    component_field: str | None = None
    jira_dir: str | None = None
    jira_url: str | None = None
    jira_email: str | None = None
    jira_api_token: str | None = None
    projects: tuple[ProjectSettings, ...] = ()
    freshdesk_sources: tuple[FreshdeskSettings, ...] = ()
    sync_history_months: int | None = None
    view_project: tuple[str, ...] | None = None
    view_status: tuple[str, ...] | None = None
    view_component: tuple[str, ...] | None = None
    view_fix_version: tuple[str, ...] | None = None
    view_assignee: tuple[str, ...] | None = None
    view_board: str | None = None
    view_board_scope: str | None = None
    view_filter: str | None = None
    view_swimlane: str | None = None
    view_active: bool | None = None
    view_nerd_font: bool | None = None
    view_dev_status_field: str | None = None
    view_preview_lines: int | None = None
    view_hide_done_after_days: int | None = None
    versions_filter: str | None = None
    version_filters_by_component: dict[str, dict[str, str]] = field(default_factory=dict)
    issue_default_type: str | None = None
    host: str | None = None
    port: int | None = None
    serve_watch: bool | None = None
    serve_refresh_interval: int | None = None
    serve_full_refresh_interval: int | None = None
    serve_idle_pause: int | None = None

    def resolved_projects(self) -> tuple[ProjectSettings, ...]:
        """The multi-project `[[projects]]` list if configured, else a
        single synthetic entry for the legacy flat `project` key (fully
        read-write, implicitly default) -- the one place backward
        compatibility with a plain `project = "SAT"` config is resolved."""
        if self.projects:
            return self.projects
        if self.project:
            return (ProjectSettings(key=self.project, default=True),)
        return ()

    def default_project_key(self) -> str | None:
        projects = self.resolved_projects()
        for project in projects:
            if project.default:
                return project.key
        return projects[0].key if len(projects) == 1 else None

    def read_only_project_keys(self) -> frozenset[str]:
        return frozenset(project.key for project in self.resolved_projects() if project.read_only)

    def excluded_assignees(self, project_key: str | None) -> frozenset[str]:
        """Names to hide from the ASSIGN dropdown regardless of what Jira's
        own APIs say -- a manual, user-maintained escape hatch for people
        who've stopped actually working on a project but still hold a
        project role Jira never got cleaned up (confirmed in practice:
        neither the "assignable users" search nor Administrator/Member
        project-role membership reliably reflects this, since both depend
        on someone remembering to update Jira's own access settings)."""
        for project in self.resolved_projects():
            if project.key == project_key:
                return frozenset(name.strip().lower() for name in project.exclude_assignees)
        return frozenset()

    def fix_version_single_select_project(self, project_key: str | None) -> bool:
        """Whether this project's Fix Version field should only ever allow
        one selection at a time -- a workbench-local preference (not read
        from Jira's own field configuration, which would need an extra,
        admin-gated API call), off by default (Jira issues can genuinely
        have more than one fix version, and most projects use that)."""
        for project in self.resolved_projects():
            if project.key == project_key:
                return project.fix_version_single_select
        return False

    def effective_component_field(self, project_key: str | None) -> str | None:
        """Which Jira field holds "components" for this project -- a
        project's own `component_field` wins. Unlike `effective_history_months`,
        a [[projects]] config does NOT fall back to the top-level
        `component_field` for a project that doesn't set its own: a wrong
        custom-field id silently blanks out that project's real component
        data at sync time (see sync.py's component_slug), so leaking one
        project's custom field onto another is actively harmful, not just a
        missing default. The top-level value only still applies to the
        legacy single-project (`project = "..."`, no [[projects]] array)
        config, where there's exactly one project anyway."""
        if self.projects:
            for project in self.projects:
                if project.key == project_key:
                    return project.component_field
            return None
        return self.component_field

    def component_fields_by_project(self) -> dict[str, str | None]:
        """Every configured project's own component field (None meaning Jira's
        native `components`), for code that derives components for issues of
        several projects at once -- an index rebuild covers every synced project,
        so a single field would be wrong for all but one of them."""
        return {project.key: self.effective_component_field(project.key) for project in self.resolved_projects()}

    def component_field_for_issue(self, issue_key: str) -> str:
        """The component field of the project an issue key belongs to (a Jira issue key is always
        `<PROJECT>-<number>`), defaulting to Jira's native `components` field."""
        project_key = issue_key.rsplit("-", 1)[0] if "-" in issue_key else None
        return self.effective_component_field(project_key) or "components"

    def effective_history_months(self, project_key: str | None) -> int | None:
        """How many months of statusCategory=Done history to sync for this
        project -- None means unbounded (sync everything, today's default).
        A project's own `history_months` wins over the top-level
        `sync_history_months` fallback, so one huge project can get a
        tighter window without forcing it on every other configured one."""
        for project in self.resolved_projects():
            if project.key == project_key:
                return project.history_months if project.history_months is not None else self.sync_history_months
        return self.sync_history_months


def secure_config_permissions(path: Path) -> bool:
    """Tighten an overly permissive config file to 0600 -- it may hold a Jira API token.

    Returns True if permissions were changed, False if they were already
    restrictive enough (or on non-POSIX platforms, where this is a no-op --
    Windows doesn't use these permission bits).
    """
    if os.name != "posix":
        return False
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        path.chmod(0o600)
        return True
    return False


def load_config(path: Path) -> WorkbenchConfig:
    expanded = path.expanduser()
    if not expanded.exists():
        return WorkbenchConfig()
    try:
        data = tomllib.loads(expanded.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid config file {expanded}: {exc}") from exc
    if not isinstance(data, dict):
        return WorkbenchConfig()

    serve = data.get("serve", {})
    if serve is None:
        serve = {}
    if not isinstance(serve, dict):
        raise ConfigError(f"invalid config file {expanded}: [serve] must be a table")
    view = data.get("view", {})
    if view is None:
        view = {}
    if not isinstance(view, dict):
        raise ConfigError(f"invalid config file {expanded}: [view] must be a table")
    versions = data.get("versions", {})
    if versions is None:
        versions = {}
    if not isinstance(versions, dict):
        raise ConfigError(f"invalid config file {expanded}: [versions] must be a table")
    issue = data.get("issue", {})
    if issue is None:
        issue = {}
    if not isinstance(issue, dict):
        raise ConfigError(f"invalid config file {expanded}: [issue] must be a table")

    config = WorkbenchConfig(
        project=optional_string(data, "project", expanded),
        component_field=optional_string(data, "component_field", expanded),
        jira_dir=optional_string(data, "jira_dir", expanded),
        jira_url=optional_string(data, "jira_url", expanded),
        jira_email=optional_string(data, "jira_email", expanded),
        jira_api_token=optional_string(data, "jira_api_token", expanded),
        projects=parse_projects(data.get("projects"), expanded),
        freshdesk_sources=parse_freshdesk_sources(data.get("sources"), expanded),
        sync_history_months=optional_positive_int(data, "sync_history_months", expanded),
        view_project=optional_string_tuple(view, "project", expanded),
        view_status=optional_string_tuple(view, "status", expanded),
        view_component=optional_string_tuple(view, "component", expanded),
        view_fix_version=optional_string_tuple(view, "fix_version", expanded),
        view_assignee=optional_string_tuple(view, "assignee", expanded),
        view_board=optional_string(view, "board", expanded),
        view_board_scope=optional_string(view, "board_scope", expanded),
        view_filter=optional_string(view, "filter", expanded),
        view_swimlane=optional_string(view, "swimlane", expanded),
        view_active=optional_bool(view, "active", expanded),
        view_nerd_font=optional_bool(view, "nerd_font", expanded),
        view_dev_status_field=optional_string(view, "dev_status_field", expanded),
        view_preview_lines=optional_int(view, "preview_lines", expanded),
        view_hide_done_after_days=optional_int(view, "hide_done_after_days", expanded),
        versions_filter=optional_string(versions, "filter", expanded),
        version_filters_by_component=parse_version_filters_by_component(versions.get("by_component"), expanded),
        issue_default_type=optional_string(issue, "default_type", expanded),
        host=optional_string(serve, "host", expanded),
        port=optional_int(serve, "port", expanded),
        serve_watch=optional_bool(serve, "watch", expanded),
        serve_refresh_interval=optional_positive_int(serve, "refresh_interval", expanded),
        serve_full_refresh_interval=optional_positive_int(serve, "full_refresh_interval", expanded),
        serve_idle_pause=optional_positive_int(serve, "idle_pause", expanded),
    )
    reject_freshdesk_key_collision(config, expanded)
    return config


def reject_freshdesk_key_collision(config: WorkbenchConfig, path: Path) -> None:
    """A Jira project keyed FD would produce issue keys such as FD-123 that are identical to a
    Freshdesk ticket's key, so the item list, detail pages and API could not tell them apart."""
    if not config.freshdesk_sources:
        return
    keys = [config.project or ""] + [project.key for project in config.projects]
    if any(key.strip().upper() == FRESHDESK_KEY_PREFIX for key in keys):
        raise ConfigError(
            f"invalid config file {path}: Jira project key {FRESHDESK_KEY_PREFIX!r} conflicts with "
            f"Freshdesk ticket keys ({FRESHDESK_KEY_PREFIX}-<id>) while a Freshdesk source is configured"
        )


# Slugs the local index already uses for its own sources (db.DEFAULT_SOURCE_SLUG). A Freshdesk
# source sharing one would take over that source's rows, and each reindex would delete the other's
# items.
RESERVED_SOURCE_SLUGS = frozenset({"jira"})

# Freshdesk tickets are indexed and served as FD-<id> (freshdesk.ticket_key).
FRESHDESK_KEY_PREFIX = "FD"


def parse_projects(value: Any, path: Path) -> tuple[ProjectSettings, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError(f"invalid config file {path}: [[projects]] must be an array of tables")
    projects = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ConfigError(f"invalid config file {path}: each [[projects]] entry must be a table")
        key = entry.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"invalid config file {path}: each [[projects]] entry needs a non-empty key")
        default = entry.get("default", False)
        if not isinstance(default, bool):
            raise ConfigError(f"invalid config file {path}: projects.default must be a boolean")
        read_only = entry.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ConfigError(f"invalid config file {path}: projects.read_only must be a boolean")
        history_months = entry.get("history_months")
        if history_months is not None and (not isinstance(history_months, int) or history_months <= 0):
            raise ConfigError(f"invalid config file {path}: projects.history_months must be a positive integer")
        component_field = optional_string(entry, "component_field", path)
        exclude_assignees_raw = entry.get("exclude_assignees", [])
        if not isinstance(exclude_assignees_raw, list) or not all(isinstance(item, str) for item in exclude_assignees_raw):
            raise ConfigError(f"invalid config file {path}: projects.exclude_assignees must be an array of strings")
        fix_version_single_select = entry.get("fix_version_single_select", False)
        if not isinstance(fix_version_single_select, bool):
            raise ConfigError(f"invalid config file {path}: projects.fix_version_single_select must be a boolean")
        projects.append(
            ProjectSettings(
                key=key,
                default=default,
                read_only=read_only,
                history_months=history_months,
                component_field=component_field,
                exclude_assignees=tuple(exclude_assignees_raw),
                fix_version_single_select=fix_version_single_select,
            )
        )
    if sum(1 for p in projects if p.default) > 1:
        raise ConfigError(f"invalid config file {path}: only one [[projects]] entry may set default = true")
    return tuple(projects)


def parse_freshdesk_sources(value: Any, path: Path) -> tuple[FreshdeskSettings, ...]:
    """`[[sources]]` -- currently the only supported `kind` is "freshdesk";
    an unrecognized kind raises rather than being silently ignored, since a
    typo'd kind would otherwise look like a working config with a source
    that just never syncs anything. `slug` defaults to `kind` (today that
    means "freshdesk").

    At most one Freshdesk source is accepted: every Freshdesk source shares
    the `jira_dir/freshdesk/` cache (sync cursor, tickets, agents, groups)
    and its tickets are keyed `FD-<id>` without the slug, so two accounts
    would overwrite each other's cursor and collide on ticket keys.
    Per-source storage and keys are future work (issue #60)."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError(f"invalid config file {path}: [[sources]] must be an array of tables")
    if len(value) > 1:
        raise ConfigError(
            f"invalid config file {path}: only one [[sources]] Freshdesk entry is supported "
            f"(got {len(value)}); multiple Freshdesk accounts would share one freshdesk/ cache "
            "and collide on FD-<id> ticket keys"
        )
    sources = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ConfigError(f"invalid config file {path}: each [[sources]] entry must be a table")
        kind = entry.get("kind")
        if kind != "freshdesk":
            raise ConfigError(
                f"invalid config file {path}: sources.kind must be \"freshdesk\" (got {kind!r})"
            )
        slug = optional_string(entry, "slug", path) or kind
        domain = optional_string(entry, "domain", path)
        if not domain:
            raise ConfigError(f"invalid config file {path}: sources entry {slug!r} needs a non-empty domain")
        domain = normalize_freshdesk_domain(domain, slug=slug, path=path)
        api_key = optional_string(entry, "api_key", path)
        if not api_key:
            raise ConfigError(f"invalid config file {path}: sources entry {slug!r} needs a non-empty api_key")
        if slug in RESERVED_SOURCE_SLUGS:
            raise ConfigError(f"invalid config file {path}: sources slug {slug!r} is reserved for Jira")
        sources.append(FreshdeskSettings(slug=slug, domain=domain, api_key=api_key))
    return tuple(sources)


def normalize_freshdesk_domain(domain: str, *, slug: str, path: Path) -> str:
    """Accepts what someone would naturally paste in -- a bare subdomain
    ("acme"), a full <name>.freshdesk.com hostname, or either with an
    accidental http(s):// scheme/trailing path -- and reduces it to the
    bare subdomain FreshdeskClient builds its base URL from.

    Freshdesk's REST API documents that it "works only via Freshdesk
    domains and not via custom CNAMEs" -- a support portal fronted by a
    custom domain (e.g. support.company.com) still requires the account's
    real <name>.freshdesk.com hostname for API calls, so a value that looks
    like a custom domain (contains a "." and doesn't end in
    ".freshdesk.com") is rejected here with a clear explanation instead of
    silently building an unreachable "<value>.freshdesk.com" URL --
    without this check, that mistake previously surfaced only as a
    NameResolutionError deep inside requests, with a URL mangled beyond
    recognition if the pasted value also included a scheme.
    """
    value = domain.strip()
    for scheme in ("https://", "http://"):
        if value.lower().startswith(scheme):
            value = value[len(scheme) :]
            break
    value = value.split("/", 1)[0].strip()
    if value.lower().endswith(".freshdesk.com"):
        value = value[: -len(".freshdesk.com")]
    if not value or "." in value:
        raise ConfigError(
            f"invalid config file {path}: sources entry {slug!r} has domain {domain!r}, which doesn't look like "
            "a bare Freshdesk subdomain. Freshdesk's API only works via <subdomain>.freshdesk.com, even if your "
            "support portal itself uses a custom domain -- set domain to just the subdomain part (e.g. \"acme\" "
            "for acme.freshdesk.com), not a custom CNAME like \"support.yourcompany.com\"."
        )
    return value


def optional_string(data: dict[str, Any], key: str, path: Path) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"invalid config file {path}: {key} must be a non-empty string")
    return value


def parse_version_filters_by_component(value: Any, path: Path) -> dict[str, dict[str, str]]:
    """`[versions.by_component.<PROJECT>]` -- a regex fix-version filter per
    component, scoped per project (the same component name can mean
    completely different things -- and be versioned completely differently
    -- across two different configured projects), used by the fix-version
    picker (see view.py's version_options). A component with no entry here
    instead falls back to strict project scoping (see version_options' own
    docstring), not to this being empty vs. missing -- so an empty table and
    a missing key behave identically.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"invalid config file {path}: versions.by_component must be a table")
    result: dict[str, dict[str, str]] = {}
    for project, components in value.items():
        if not isinstance(project, str) or not project.strip():
            raise ConfigError(f"invalid config file {path}: versions.by_component keys must be non-empty project keys")
        if not isinstance(components, dict):
            raise ConfigError(f"invalid config file {path}: versions.by_component.{project} must be a table")
        project_filters: dict[str, str] = {}
        for component, pattern in components.items():
            if not isinstance(component, str) or not component.strip():
                raise ConfigError(
                    f"invalid config file {path}: versions.by_component.{project} keys must be non-empty strings"
                )
            if not isinstance(pattern, str) or not pattern.strip():
                raise ConfigError(
                    f"invalid config file {path}: versions.by_component.{project}[{component!r}] must be a non-empty string"
                )
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ConfigError(
                    f"invalid config file {path}: versions.by_component.{project}[{component!r}] is not a valid regex: {exc}"
                ) from exc
            project_filters[component] = pattern
        result[project] = project_filters
    return result


def optional_string_tuple(data: dict[str, Any], key: str, path: Path) -> tuple[str, ...] | None:
    """A `[view]` field that accepts either a bare string (kept backward
    compatible with every pre-multi-select config.toml, wrapped as a
    1-tuple) or an array of strings (the new multi-select form)."""
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            raise ConfigError(f"invalid config file {path}: {key} must be a non-empty string")
        return (value,)
    if isinstance(value, list):
        if not value:
            raise ConfigError(f"invalid config file {path}: {key} must not be an empty array")
        if not all(isinstance(item, str) and item.strip() for item in value):
            raise ConfigError(f"invalid config file {path}: {key} array entries must be non-empty strings")
        return tuple(value)
    raise ConfigError(f"invalid config file {path}: {key} must be a string or array of strings")


def optional_int(data: dict[str, Any], key: str, path: Path) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, int):
        raise ConfigError(f"invalid config file {path}: {key} must be an integer")
    return value


def optional_positive_int(data: dict[str, Any], key: str, path: Path) -> int | None:
    value = optional_int(data, key, path)
    if value is not None and value <= 0:
        raise ConfigError(f"invalid config file {path}: {key} must be a positive integer")
    return value


def optional_bool(data: dict[str, Any], key: str, path: Path) -> bool | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ConfigError(f"invalid config file {path}: {key} must be a boolean")
    return value


def choose(
    flag: str | int | None, configured: str | int | tuple[str, ...] | None
) -> str | int | tuple[str, ...] | None:
    return flag if flag is not None else configured


def resolve_jira_dir(cli_value: str | None, config_value: str | None) -> Path:
    """An explicit --jira-dir/JIRA_DIR/config value always wins; otherwise
    falls back to the shared default data directory rather than requiring
    every user to configure one (see DEFAULT_JIRA_DIR)."""
    return Path(choose(cli_value, config_value) or str(DEFAULT_JIRA_DIR))


def save_view_defaults(path: Path, updates: dict[str, str | bool | list[str] | None]) -> None:
    """Persist `updates` into the `[view]` table of `path`, preserving comments/formatting.

    A None, empty-string, or empty-list value removes that key entirely, so
    saving a filter that's currently unset clears any previously saved
    default rather than leaving a stale value behind. A non-empty list is
    written as a native TOML array (tomlkit serializes lists as-is).
    """
    expanded = path.expanduser()
    if expanded.exists():
        try:
            document = tomlkit.parse(expanded.read_text())
        except tomlkit.exceptions.ParseError as exc:
            raise ConfigError(f"invalid config file {expanded}: {exc}") from exc
    else:
        expanded.parent.mkdir(parents=True, exist_ok=True)
        document = tomlkit.document()

    view = document.get("view")
    if not isinstance(view, dict):
        view = tomlkit.table()
        document["view"] = view

    for key, value in updates.items():
        if value is None or value == "" or value == []:
            view.pop(key, None)
        else:
            view[key] = value

    expanded.write_text(tomlkit.dumps(document))
    secure_config_permissions(expanded)

