#!/usr/bin/env python3
"""Compare appview's container images with their registries.

Reads registries only. With --publish it opens or updates one draft PR per
image that has an update, falling back to a single issue when Actions may not
create PRs. It never merges, deploys, or touches a host.
"""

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


@dataclass(frozen=True)
class Image:
    name: str
    registry: Registry
    repository: str
    tracking: Tracking
    files: tuple[str, ...]
    reference: re.Pattern[str]
    version_tag: re.Pattern[str]
    release_notes: str
    container: str
    deploy: str
    effect: str


@dataclass(frozen=True)
class InUse:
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
    in_use: InUse
    update: Update | None
    notes: tuple[str, ...]


IMAGES: tuple[Image, ...] = (
    Image(
        name="postgres",
        registry=Registry.DOCKER_HUB,
        repository="library/postgres",
        tracking=Tracking.PINNED_LINE,
        files=("templates/appview/docker-compose.yml.j2",),
        reference=re.compile(r"image: postgres:(?P<tag>[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})"),
        version_tag=re.compile(r"^\d+\.\d+$"),
        release_notes="https://www.postgresql.org/docs/release/{version}/",
        container="postgres",
        deploy="deploy-appview.yml",
        effect="HappyView's database restarts for a few seconds. The deploy also pulls the floating `caddy:2` and `docs:latest` and recreates either one if its tag moved.",
    ),
    Image(
        name="clickhouse",
        registry=Registry.DOCKER_HUB,
        repository="clickhouse/clickhouse-server",
        tracking=Tracking.PINNED_LINE,
        files=(".github/workflows/deploy-clickhouse.yml",),
        reference=re.compile(r"clickhouse_image_tag=(?P<tag>[^@\"]+)@(?P<digest>sha256:[0-9a-f]{64})"),
        version_tag=re.compile(r"^\d+\.\d+\.\d+\.\d+$"),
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
        files=(".github/workflows/deploy-appview.yml", ".github/workflows/deploy-docs.yml"),
        reference=re.compile(r"happyview_image_tag=\$\{\{[^}]*\|\| '(?P<tag>[^']+)' \}\}"),
        version_tag=re.compile(r"^\d+\.\d+\.\d+$"),
        release_notes="https://github.com/gamesgamesgamesgamesgames/happyview/releases/tag/v{version}",
        container="happyview",
        deploy="deploy-appview.yml",
        effect="The HappyView API is down while the new version starts and runs its migrations. The deploy also pulls the floating `caddy:2` and `docs:latest` and recreates either one if its tag moved.",
    ),
    Image(
        name="caddy",
        registry=Registry.DOCKER_HUB,
        repository="library/caddy",
        tracking=Tracking.FLOATING,
        files=("templates/appview/docker-compose.yml.j2",),
        reference=re.compile(r"image: caddy:(?P<tag>\S+)"),
        version_tag=re.compile(r"^\d+\.\d+\.\d+$"),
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
    return version_key(base), label, int(number) if number.isdigit() else -1


def get_json(url: str, headers: dict[str, str] | None = None) -> tuple[dict[str, str], dict]:
    status, response_headers, body = http(url, headers=headers)
    if status != 200:
        raise RuntimeError(f"{url.split('?')[0]} answered {status}")
    return response_headers, json.loads(body)


def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "image-drift", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, b""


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
            self.tokens[key] = get_json(url)[1]["token"]
        return self.tokens[key]

    def digest(self, registry: Registry, repository: str, tag: str) -> str | None:
        host = "registry-1.docker.io" if registry is Registry.DOCKER_HUB else "ghcr.io"
        status, headers, _ = http(
            f"https://{host}/v2/{repository}/manifests/{tag}",
            method="HEAD",
            headers={"Authorization": f"Bearer {self.token(registry, repository)}", "Accept": INDEX_TYPES},
        )
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"{registry.value}/{repository}:{tag} answered {status}")
        return headers["docker-content-digest"]

    def tags(self, registry: Registry, repository: str) -> list[str]:
        if registry is Registry.DOCKER_HUB:
            names: list[str] = []
            url: str | None = f"https://hub.docker.com/v2/repositories/{repository}/tags?page_size=100&ordering=last_updated"
            for _ in range(3):
                if not url:
                    break
                _, page = get_json(url)
                names += [result["name"] for result in page["results"]]
                url = page.get("next")
            return names
        names = []
        url = f"https://ghcr.io/v2/{repository}/tags/list?n=1000"
        while url:
            headers, page = get_json(url, {"Authorization": f"Bearer {self.token(registry, repository)}"})
            names += page.get("tags") or []
            link = re.search(r"<([^>]+)>;\s*rel=\"next\"", headers.get("link", ""))
            url = urllib.parse.urljoin("https://ghcr.io", link.group(1)) if link else None
        return names


def in_use(image: Image) -> InUse:
    found = {
        (match["tag"], match.groupdict().get("digest"))
        for path in image.files
        for match in image.reference.finditer((ROOT / path).read_text())
    }
    if len(found) != 1:
        raise RuntimeError(f"{image.name}: expected one reference across {image.files}, found {sorted(found)}")
    tag, digest = found.pop()
    return InUse(tag, digest)


def check(image: Image, registry: RegistryClient) -> Finding:
    current = in_use(image)
    tags = registry.tags(image.registry, image.repository)
    versions = sorted((tag for tag in tags if image.version_tag.match(tag)), key=version_key)
    newest = versions[-1] if versions else None
    notes: list[str] = []
    update: Update | None = None

    if image.tracking is Tracking.PINNED_LINE:
        line_digest = registry.digest(image.registry, image.repository, current.tag)
        in_line = [tag for tag in versions if tag.startswith(f"{current.tag}.")]
        version = in_line[-1] if in_line and registry.digest(image.registry, image.repository, in_line[-1]) == line_digest else None
        if line_digest and line_digest != current.digest:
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
        prereleases = [tag for tag in tags if re.match(r"^\d+\.\d+\.\d+-", tag)]
        if prereleases:
            notes.append(f"newest prerelease: {max(prereleases, key=prerelease_key)}")
    else:
        notes.append(f"unpinned tag `{current.tag}`, newest release {newest}")

    return Finding(image, current, update, tuple(notes))


def describe_in_use(finding: Finding) -> str:
    if finding.in_use.digest:
        return f"`{finding.in_use.tag}@{finding.in_use.digest[:19]}…`"
    return f"`{finding.in_use.tag}`"


def describe_update(update: Update) -> str:
    if update.change is Change.DIGEST:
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
        update = describe_update(finding.update) if finding.update else "none"
        notes = "; ".join(finding.notes) or ""
        rows.append(f"| {finding.image.name} | {describe_in_use(finding)} | {update} | {notes} |")
    return "\n".join(rows) + "\n"


def rewrite(finding: Finding) -> dict[str, str]:
    image, current, update = finding.image, finding.in_use, finding.update
    assert update is not None
    changed: dict[str, str] = {}
    for path in image.files:
        text = (ROOT / path).read_text()

        def replace(match: re.Match[str]) -> str:
            old = match.group(0)
            if update.change is Change.DIGEST:
                return old.replace(current.digest or "", update.target_digest or "")
            return old.replace(f"'{current.tag}'", f"'{update.target_tag}'")

        new = image.reference.sub(replace, text)
        if new != text:
            changed[path] = new
    return changed


def pr_title(finding: Finding) -> str:
    update = finding.update
    assert update is not None
    if update.change is Change.DIGEST:
        label = update.version or f"the latest {update.target_tag} build"
        return f"fix: update appview's {finding.image.name} to {label}"
    return f"fix: update appview's {finding.image.name} to {update.target_tag}"


def pr_body(finding: Finding) -> str:
    image, update = finding.image, finding.update
    assert update is not None
    notes = image.release_notes.format(version=update.version) if update.version else None
    lines = [
        f"`{image.name}` in use: {describe_in_use(finding)}",
        f"Registry now: {describe_update(update)}",
        "",
        f"Release notes: {notes}" if notes else "Release notes: no single version for this build; check the registry.",
        "",
        f"**Merging deploys.** `{image.deploy}` runs on merge and recreates the `{image.container}` container. {image.effect}",
        "",
        "Opened by the image-drift workflow, which only reads registries. It doesn't merge or deploy anything.",
    ]
    return "\n".join(lines) + "\n"


def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result


class PullRequestsRefused(Exception):
    pass


def publish_pr(finding: Finding, base: str) -> str:
    branch = f"{BRANCH_PREFIX}{finding.image.name}"
    run("git", "fetch", "-q", "--depth=1", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    start = run("git", "rev-parse", "HEAD").stdout.strip()
    run("git", "checkout", "-q", "-B", branch, f"origin/{base}")
    for path, text in rewrite(finding).items():
        (ROOT / path).write_text(text)
    run("git", "commit", "-q", "-s", "-a", "-m", pr_title(finding))
    remote = run("git", "ls-remote", "--heads", "origin", branch).stdout.strip()
    if remote:
        run("git", "fetch", "-q", "origin", branch)
    if not remote or run("git", "diff", "--quiet", "FETCH_HEAD", "HEAD", check=False).returncode != 0:
        run("git", "push", "-q", "--force", "origin", f"HEAD:{branch}")
    run("git", "checkout", "-q", "--detach", start)

    existing = json.loads(run("gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number").stdout)
    if existing:
        number = str(existing[0]["number"])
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
        raise RuntimeError(created.stderr)
    return created.stdout.strip()


def close_stale_prs(findings: list[Finding]) -> None:
    current = {f"{BRANCH_PREFIX}{finding.image.name}" for finding in findings if finding.update}
    open_prs = json.loads(run("gh", "pr", "list", "--state", "open", "--json", "number,headRefName").stdout)
    for pr in open_prs:
        if pr["headRefName"].startswith(BRANCH_PREFIX) and pr["headRefName"] not in current:
            run("gh", "pr", "close", str(pr["number"]), "--comment", "main already has this image's latest build.")


def open_issue() -> int | None:
    issues = json.loads(run("gh", "issue", "list", "--state", "open", "--search", f'in:title "{ISSUE_TITLE}"', "--json", "number,title").stdout)
    return next((item["number"] for item in issues if item["title"] == ISSUE_TITLE), None)


def publish_issue(findings: list[Finding], table: str) -> None:
    lines = [table, "Actions can't open pull requests in this repo, so the updates are listed here.", ""]
    for finding in findings:
        if finding.update:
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="open or update PRs, or the fallback issue")
    parser.add_argument("--base", default="main")
    args = parser.parse_args()

    registry = RegistryClient()
    findings = [check(image, registry) for image in IMAGES]
    table = summary(findings)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as handle:
            handle.write(table)
    print(table)

    for finding in findings:
        if not finding.update:
            continue
        print(f"--- {pr_title(finding)}\n{pr_body(finding)}")

    if not args.publish:
        return 0

    refused = False
    for finding in findings:
        if finding.update:
            try:
                print(f"{finding.image.name}: {publish_pr(finding, args.base)}")
            except PullRequestsRefused:
                refused = True
    close_stale_prs(findings)
    if refused:
        publish_issue(findings, table)
    else:
        close_issue()
    return 0


if __name__ == "__main__":
    sys.exit(main())
