#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict, TypeVar, cast

ROOT = Path(__file__).resolve().parents[2]
INDEX_TYPES = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
ISSUE_TITLE = "Image updates for appview"
BRANCH_PREFIX = "image-drift/"
PR_REFUSED = "not permitted to create or approve pull requests"
BOT = "app/github-actions"
WORKFLOWS = ".github/workflows/"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
PRERELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+-[a-z]+\.[0-9]+")
APPVIEW_FLOATING = "The deploy also pulls the floating `caddy:2` and `docs:latest` and recreates either one if its tag moved."


class Registry(Enum):
    DOCKER_HUB = "docker.io"
    GHCR = "ghcr.io"


class Tracking(Enum):
    PINNED_LINE = "pinned line"
    FIXED_VERSION = "fixed version"
    FLOATING = "floating"


class Change(Enum):
    DIGEST = "new build"
    PATCH = "patch"


class TokenResponse(TypedDict):
    token: str


class HubTag(TypedDict):
    name: str


class HubTagsPage(TypedDict):
    results: list[HubTag]
    next: str | None


class GhcrTagList(TypedDict):
    tags: list[str] | None


@dataclass(frozen=True)
class Source:
    files: tuple[str, ...]
    reference: re.Pattern[str]

    @property
    def bumpable(self) -> bool:
        return not any(path.startswith(WORKFLOWS) for path in self.files)


@dataclass(frozen=True)
class Image:
    name: str
    registry: Registry
    repository: str
    tracking: Tracking
    sources: tuple[Source, ...]
    version_tag: re.Pattern[str]
    release_notes: str
    container: str
    deploy: str
    effect: str


@dataclass(frozen=True)
class InUse:
    source: Source
    tag: str
    digest: str | None


@dataclass(frozen=True)
class Update:
    change: Change
    target_tag: str
    target_digest: str | None
    version: str | None


@dataclass(frozen=True)
class Finding:
    image: Image
    in_use: InUse | None
    update: Update | None
    notes: tuple[str, ...]
    error: str | None = None

    @property
    def proposal(self) -> Update | None:
        return self.update if self.in_use and self.in_use.source.bumpable else None


IMAGES: tuple[Image, ...] = (
    Image(
        name="postgres",
        registry=Registry.DOCKER_HUB,
        repository="library/postgres",
        tracking=Tracking.PINNED_LINE,
        sources=(
            Source(
                ("templates/appview/docker-compose.yml.j2",),
                re.compile(r"image: postgres:(?P<tag>[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})"),
            ),
        ),
        version_tag=re.compile(r"[0-9]+\.[0-9]+"),
        release_notes="https://www.postgresql.org/docs/release/{version}/",
        container="postgres",
        deploy="deploy-appview.yml",
        effect=f"HappyView's database restarts for a few seconds. {APPVIEW_FLOATING}",
    ),
    Image(
        name="clickhouse",
        registry=Registry.DOCKER_HUB,
        repository="clickhouse/clickhouse-server",
        tracking=Tracking.PINNED_LINE,
        sources=(
            Source(
                ("vars/clickhouse-image.yml",),
                re.compile(r'^clickhouse_image_tag: "(?P<tag>[^@"]+)@(?P<digest>sha256:[0-9a-f]{64})"$', re.M),
            ),
            Source(
                (".github/workflows/deploy-clickhouse.yml",),
                re.compile(r'clickhouse_image_tag=(?P<tag>[^@"]+)@(?P<digest>sha256:[0-9a-f]{64})'),
            ),
        ),
        version_tag=re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+"),
        release_notes="https://github.com/ClickHouse/ClickHouse/releases?q=v{version}&expanded=true",
        container="clickhouse",
        deploy="deploy-clickhouse.yml",
        effect="Analytics ingest and HappyView's ClickHouse queries fail until it answers /ping, usually seconds.",
    ),
    Image(
        name="happyview",
        registry=Registry.GHCR,
        repository="gamesgamesgamesgamesgames/happyview",
        tracking=Tracking.FIXED_VERSION,
        sources=(
            Source(
                ("vars/happyview-image.yml",),
                re.compile(r'^happyview_image_tag: "(?P<tag>[^"]+)"$', re.M),
            ),
            Source(
                (".github/workflows/deploy-appview.yml", ".github/workflows/deploy-docs.yml"),
                re.compile(r"happyview_image_tag=\$\{\{[^}]*\|\| '(?P<tag>[^']+)' \}\}"),
            ),
        ),
        version_tag=re.compile(r"[0-9]+\.[0-9]+\.[0-9]+"),
        release_notes="https://github.com/gamesgamesgamesgamesgames/happyview/releases/tag/v{version}",
        container="happyview",
        deploy="deploy-appview.yml",
        effect=f"The HappyView API is down while the new version starts and runs its migrations. {APPVIEW_FLOATING}",
    ),
    Image(
        name="caddy",
        registry=Registry.DOCKER_HUB,
        repository="library/caddy",
        tracking=Tracking.FLOATING,
        sources=(Source(("templates/appview/docker-compose.yml.j2",), re.compile(r"image: caddy:(?P<tag>\S+)")),),
        version_tag=re.compile(r"[0-9]+\.[0-9]+\.[0-9]+"),
        release_notes="https://github.com/caddyserver/caddy/releases/tag/v{version}",
        container="caddy",
        deploy="deploy-appview.yml",
        effect="Ports 80 and 443 drop while Caddy restarts.",
    ),
)


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.split("."))


def prerelease_key(tag: str) -> tuple[tuple[int, ...], str, int]:
    base, _, suffix = tag.partition("-")
    label, _, number = suffix.partition(".")
    return version_key(base), label, int(number)


def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "image-drift", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, b""


Shape = TypeVar("Shape", TokenResponse, HubTagsPage, GhcrTagList)


def get_json(url: str, shape: type[Shape], headers: dict[str, str] | None = None) -> tuple[dict[str, str], Shape]:
    status, response_headers, body = http(url, headers=headers)
    if status != 200:
        raise RuntimeError(f"{url.split('?')[0]} answered {status}")
    return response_headers, cast(Shape, json.loads(body))


class RegistryClient:
    def __init__(self) -> None:
        self.tokens: dict[tuple[Registry, str], str] = {}

    def token(self, registry: Registry, repository: str) -> str:
        key = (registry, repository)
        if key not in self.tokens:
            url = {
                Registry.DOCKER_HUB: f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repository}:pull",
                Registry.GHCR: f"https://ghcr.io/token?scope=repository:{repository}:pull",
            }[registry]
            self.tokens[key] = get_json(url, TokenResponse)[1]["token"]
        return self.tokens[key]

    def digest(self, registry: Registry, repository: str, tag: str) -> str:
        host = "registry-1.docker.io" if registry is Registry.DOCKER_HUB else "ghcr.io"
        status, headers, _ = http(
            f"https://{host}/v2/{repository}/manifests/{tag}",
            method="HEAD",
            headers={"Authorization": f"Bearer {self.token(registry, repository)}", "Accept": INDEX_TYPES},
        )
        if status != 200:
            raise RuntimeError(f"{registry.value}/{repository}:{tag} answered {status}")
        digest = headers.get("docker-content-digest", "")
        if not DIGEST.fullmatch(digest):
            raise RuntimeError(f"{registry.value}/{repository}:{tag} returned an unexpected digest {digest!r}")
        return digest

    def tags(self, registry: Registry, repository: str) -> list[str]:
        if registry is Registry.DOCKER_HUB:
            names: list[str] = []
            url: str | None = f"https://hub.docker.com/v2/repositories/{repository}/tags?page_size=100&ordering=last_updated"
            for _ in range(3):
                if not url:
                    break
                _, page = get_json(url, HubTagsPage)
                names += [result["name"] for result in page["results"]]
                url = page["next"]
            return names
        names = []
        url = f"https://ghcr.io/v2/{repository}/tags/list?n=1000"
        while url:
            headers, listing = get_json(url, GhcrTagList, {"Authorization": f"Bearer {self.token(registry, repository)}"})
            names += listing["tags"] or []
            link = re.search(r"<([^>]+)>;\s*rel=\"next\"", headers.get("link", ""))
            url = urllib.parse.urljoin("https://ghcr.io", link.group(1)) if link else None
        return names


def locate(image: Image) -> InUse:
    for source in image.sources:
        if not all((ROOT / path).exists() for path in source.files):
            continue
        found = {
            (match["tag"], match.groupdict().get("digest"))
            for path in source.files
            for match in source.reference.finditer((ROOT / path).read_text())
        }
        if not found:
            continue
        if len(found) != 1:
            raise RuntimeError(f"expected one reference across {source.files}, found {sorted(found)}")
        tag, digest = found.pop()
        if not TAG.fullmatch(tag):
            raise RuntimeError(f"unexpected tag {tag!r} in {source.files}")
        return InUse(source, tag, digest)
    raise RuntimeError("no reference found")


def check(image: Image, registry: RegistryClient) -> Finding:
    current = locate(image)
    tags = registry.tags(image.registry, image.repository)
    versions = sorted((tag for tag in tags if image.version_tag.fullmatch(tag)), key=version_key)
    newest = versions[-1] if versions else None
    notes: list[str] = []
    update: Update | None = None

    if image.tracking is Tracking.PINNED_LINE:
        line_digest = registry.digest(image.registry, image.repository, current.tag)
        in_line = [tag for tag in versions if tag.startswith(f"{current.tag}.")]
        version = in_line[-1] if in_line and registry.digest(image.registry, image.repository, in_line[-1]) == line_digest else None
        if line_digest != current.digest:
            update = Update(Change.DIGEST, current.tag, line_digest, version)
        if newest and not newest.startswith(f"{current.tag}."):
            notes.append(f"newer line: {newest}")
    elif image.tracking is Tracking.FIXED_VERSION:
        line = current.tag.rsplit(".", 1)[0]
        patches = [tag for tag in versions if tag.rsplit(".", 1)[0] == line and version_key(tag) > version_key(current.tag)]
        if patches:
            update = Update(Change.PATCH, patches[-1], None, patches[-1])
        if newest and newest.rsplit(".", 1)[0] != line and version_key(newest) > version_key(current.tag):
            notes.append(f"newer minor or major: {newest}")
        prereleases = [tag for tag in tags if PRERELEASE.fullmatch(tag)]
        if prereleases:
            notes.append(f"newest prerelease: {max(prereleases, key=prerelease_key)}")
    else:
        notes.append(f"unpinned tag `{current.tag}`, newest release {newest}")

    if update and not current.source.bumpable:
        notes.append("pinned in a workflow file, so the bot can't bump it")
    return Finding(image, current, update, tuple(notes))


def check_isolated(image: Image, registry: RegistryClient) -> Finding:
    try:
        return check(image, registry)
    except Exception as error:
        return Finding(image, None, None, (), f"{type(error).__name__}: {error}")


def describe_in_use(current: InUse) -> str:
    if current.digest:
        return f"`{current.tag}@{current.digest[:19]}…`"
    return f"`{current.tag}`"


def describe_update(update: Update) -> str:
    if update.change is Change.DIGEST:
        assert update.target_digest is not None
        label = f"{update.target_tag} ({update.version})" if update.version else update.target_tag
        return f"{update.change.value}: `{label}@{update.target_digest[:19]}…`"
    return f"{update.change.value}: `{update.target_tag}`"


def summary(findings: list[Finding]) -> str:
    rows = [
        "## Image drift: appview",
        "",
        "| Image | In use | Update | Information only |",
        "|---|---|---|---|",
    ]
    for finding in findings:
        if finding.in_use is None:
            rows.append(f"| {finding.image.name} | ? | check failed | {finding.error} |")
            continue
        update = describe_update(finding.update) if finding.update else "none"
        rows.append(f"| {finding.image.name} | {describe_in_use(finding.in_use)} | {update} | {'; '.join(finding.notes)} |")
    return "\n".join(rows) + "\n"


def replace_group(match: re.Match[str], group: str, value: str) -> str:
    start, end = match.span(group)
    text = match.group(0)
    return text[: start - match.start()] + value + text[end - match.start() :]


def rewrite(finding: Finding) -> dict[str, str]:
    current, update = finding.in_use, finding.proposal
    assert current is not None and update is not None
    group, value = ("digest", update.target_digest) if update.change is Change.DIGEST else ("tag", update.target_tag)
    assert value is not None
    changed: dict[str, str] = {}
    for path in current.source.files:
        if path.startswith(WORKFLOWS):
            raise RuntimeError(f"refusing to edit {path}")
        text = (ROOT / path).read_text()
        new = current.source.reference.sub(lambda match: replace_group(match, group, value), text)
        if new != text:
            changed[path] = new
    if not changed:
        raise RuntimeError("the update changed no files")
    return changed


def pr_title(finding: Finding) -> str:
    update = finding.update
    assert update is not None
    if update.change is Change.DIGEST:
        label = update.version or f"the latest {update.target_tag} build"
        return f"fix: update appview's {finding.image.name} to {label}"
    return f"fix: update appview's {finding.image.name} to {update.target_tag}"


def pr_body(finding: Finding) -> str:
    image, current, update = finding.image, finding.in_use, finding.update
    assert current is not None and update is not None
    notes = image.release_notes.format(version=update.version) if update.version else None
    lines = [
        f"`{image.name}` in use: {describe_in_use(current)}",
        f"Registry now: {describe_update(update)}",
        "",
        f"Release notes: {notes}" if notes else "Release notes: no single version for this build; check the registry.",
        "",
        f"**Merging deploys.** `{image.deploy}` runs on merge and recreates the `{image.container}` container. {image.effect}",
        "",
        f"Opened by the image-drift workflow, which only reads registries and doesn't merge or deploy anything. "
        f"`{BRANCH_PREFIX}{image.name}` belongs to the workflow and is force-pushed on each run.",
    ]
    return "\n".join(lines) + "\n"


def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result


class PullRequestsRefused(Exception):
    pass


class Author(TypedDict):
    login: str


class PullRequest(TypedDict):
    number: int
    isCrossRepository: bool
    author: Author


class Issue(TypedDict):
    number: int
    title: str
    author: Author


def open_pr(branch: str) -> str | None:
    found = cast(
        list[PullRequest],
        json.loads(run("gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,isCrossRepository,author").stdout),
    )
    own = [pr for pr in found if not pr["isCrossRepository"] and pr["author"]["login"] == BOT]
    return str(own[0]["number"]) if own else None


def ensure_unchanged(finding: Finding) -> None:
    if locate(finding.image) != finding.in_use:
        raise RuntimeError("the base branch's value differs from the one checked; skipping until the next run")


def push_branch(finding: Finding, branch: str, base: str) -> None:
    run("git", "fetch", "-q", "--depth=1", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    start = run("git", "rev-parse", "HEAD").stdout.strip()
    try:
        run("git", "checkout", "-q", "-f", "-B", branch, f"origin/{base}")
        ensure_unchanged(finding)
        for path, text in rewrite(finding).items():
            (ROOT / path).write_text(text)
        run("git", "commit", "-q", "-s", "-a", "-m", pr_title(finding))
        remote = run("git", "ls-remote", "--heads", "origin", branch).stdout.strip()
        if remote:
            run("git", "fetch", "-q", "origin", branch)
        if not remote or run("git", "diff", "--quiet", "FETCH_HEAD", "HEAD", check=False).returncode != 0:
            run("git", "push", "-q", "--force", "origin", f"HEAD:{branch}")
    finally:
        run("git", "checkout", "-q", "-f", "--detach", start)


def publish_pr(finding: Finding, base: str) -> str:
    branch = f"{BRANCH_PREFIX}{finding.image.name}"
    push_branch(finding, branch, base)
    number = open_pr(branch)
    if number:
        run("gh", "pr", "edit", number, "--title", pr_title(finding), "--body", pr_body(finding))
        return number
    created = run(
        "gh", "pr", "create", "--draft", "--base", base, "--head", branch,
        "--title", pr_title(finding), "--body", pr_body(finding),
        check=False,
    )
    if created.returncode != 0:
        if PR_REFUSED in created.stderr:
            raise PullRequestsRefused
        raise RuntimeError(created.stderr.strip())
    return created.stdout.strip()


def close_stale_pr(finding: Finding) -> None:
    number = open_pr(f"{BRANCH_PREFIX}{finding.image.name}")
    if not number:
        return
    reason = (
        "This image is pinned in a workflow file now, so the bot can't update it."
        if finding.update
        else "main already has the newest build of this image's tag."
    )
    run("gh", "pr", "close", number, "--comment", reason)


def open_issue() -> int | None:
    issues = cast(
        list[Issue],
        json.loads(
            run(
                "gh", "issue", "list", "--state", "open", "--author", BOT,
                "--search", f'in:title "{ISSUE_TITLE}"', "--json", "number,title,author",
            ).stdout
        ),
    )
    return next((item["number"] for item in issues if item["title"] == ISSUE_TITLE and item["author"]["login"] == BOT), None)


def publish_issue(findings: list[Finding], table: str) -> None:
    lines = [table, "Actions can't open pull requests in this repo, so the updates are listed here.", ""]
    for finding in findings:
        if finding.proposal:
            lines += [
                f"### {pr_title(finding)}",
                f"Branch `{BRANCH_PREFIX}{finding.image.name}` has the change.",
                "",
                pr_body(finding),
            ]
    body = "\n".join(lines)
    number = open_issue()
    if number:
        run("gh", "issue", "edit", str(number), "--body", body)
    else:
        run("gh", "issue", "create", "--title", ISSUE_TITLE, "--body", body)


def close_issue() -> None:
    number = open_issue()
    if number:
        run("gh", "issue", "close", str(number), "--comment", "Nothing to list here now: every update has a pull request, or there are none.")


def publish(findings: list[Finding], table: str, base: str) -> list[str]:
    errors: list[str] = []
    refused = False
    for finding in findings:
        if finding.error:
            errors.append(f"{finding.image.name}: {finding.error}")
            continue
        try:
            if finding.proposal:
                print(f"{finding.image.name}: {publish_pr(finding, base)}")
            else:
                close_stale_pr(finding)
        except PullRequestsRefused:
            refused = True
        except Exception as error:
            errors.append(f"{finding.image.name}: {error}")
    try:
        if refused:
            publish_issue(findings, table)
        else:
            close_issue()
    except Exception as error:
        errors.append(f"issue: {error}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--publish", action="store_true", help="open or update PRs, or the fallback issue")
    parser.add_argument("--base", default="main")
    args = parser.parse_args()

    registry = RegistryClient()
    findings = [check_isolated(image, registry) for image in IMAGES]
    table = summary(findings)
    print(table)
    for finding in findings:
        if finding.proposal:
            print(f"--- {pr_title(finding)}\n{pr_body(finding)}")

    errors = publish(findings, table, args.base) if args.publish else [f"{f.image.name}: {f.error}" for f in findings if f.error]
    report = table + ("\n**Errors**\n\n" + "\n".join(f"- {error}" for error in errors) + "\n" if errors else "")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as handle:
            handle.write(report)
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
