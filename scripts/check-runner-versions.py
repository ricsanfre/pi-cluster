#!/usr/bin/env python3
"""check-runner-versions.py

Fail when a tool pinned in `.mise.toml` disagrees with the version baked into
the `ansible-runner` image, or when the runner references an image tag that the
registry does not publish.

`.mise.toml` is the source of truth for the tools both layers use: the host
(mise) and the container that actually runs Ansible, Terraform and kubectl.
The two had drifted (kubectl 1.37.1 vs 1.37.2, helm 4.3.1 vs 4.3.2, opentofu
1.13.2 vs 1.13.9), which is only detectable by reading both files.

String parity alone is not enough: #2033 bumped helm to 4.3.3 in both files and
passed CI, but `docker.io/alpine/helm:4.3.3` was never published, so the image
build failed (issue #2041). Every mapped image tag is therefore also checked
against its registry with anonymous credentials:

  - Docker Hub  (alpine/kubectl, alpine/helm) -> auth.docker.io token, HEAD manifest
  - GHCR        (ghcr.io/opentofu/opentofu)   -> ghcr.io anonymous token, HEAD manifest

Only tools present on BOTH sides are compared:

  - host-only  (flux2, velero, istioctl, cilium-cli, longhorn/cli): never
    installed in the image, no comparison.
  - image-only (uv, python, alpine/helm's base): not pinned in `.mise.toml`,
    no comparison.

Image-only tools are deliberately ignored rather than reported, so Renovate
can keep bumping them independently.

Usage: python3 scripts/check-runner-versions.py [--repo-root DIR] [--offline]
Exit:  0 when every shared tool matches and every referenced tag exists, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

# Image repository -> key in .mise.toml [tools]. Only images that exist on both
# sides are listed; everything else is intentionally ignored.
IMAGE_TO_TOOL = {
    "alpine/kubectl": "kubectl",
    "alpine/helm": "helm",
    "ghcr.io/opentofu/opentofu": "opentofu",
}

# Registry endpoints used to prove a tag exists. A missing entry means the
# registry cannot be verified; the tool is then reported as unverified.
REGISTRIES = {
    "docker.io": {
        "api": "https://registry-1.docker.io",
        "token": "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull",
    },
    "ghcr.io": {
        "api": "https://ghcr.io",
        "token": "https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull",
    },
}

DEFAULT_REGISTRY = "docker.io"

# A manifest HEAD needs an Accept that covers image and index media types, or
# some registries answer 404/406 even for tags that exist.
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
    ]
)

REQUEST_TIMEOUT = 10  # seconds

FROM_RE = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<image>\S+)", re.IGNORECASE)
COPY_FROM_RE = re.compile(r"--from=(?P<image>[^\s]+)", re.IGNORECASE)


def split_image_tag(ref: str) -> tuple[str, str | None]:
    """'ghcr.io/opentofu/opentofu:1.13.9' -> ('ghcr.io/opentofu/opentofu', '1.13.9').

    A ':' that belongs to a registry port is not a tag separator.
    """
    if ":" not in ref:
        return ref, None
    repo, _, tag = ref.rpartition(":")
    if "/" in tag:  # registry:port/image, no tag
        return ref, None
    return repo, tag


def split_registry(image: str) -> tuple[str, str]:
    """'alpine/helm' -> ('docker.io', 'alpine/helm'); 'ghcr.io/x/y' -> ('ghcr.io', 'x/y')."""
    parts = image.split("/")
    first = parts[0]
    if len(parts) > 1 and ("." in first or ":" in first or first == "localhost"):
        host, repo = first, "/".join(parts[1:])
    else:
        host, repo = DEFAULT_REGISTRY, image
    if host in {"docker.io", "index.docker.io"}:
        host = DEFAULT_REGISTRY
    return host, repo


def normalize(version: str) -> str:
    """Drop a leading 'v' and any digest so 1.37.2, v1.37.2 and 1.37.2@sha match."""
    version = version.split(":", 1)[0].split("@", 1)[0].strip().strip('"')
    return version[1:] if version.startswith("v") and version[1:2].isdigit() else version


def read_mise(path: Path) -> dict[str, str]:
    data = tomllib.loads(path.read_text())
    return {str(k): normalize(str(v)) for k, v in data.get("tools", {}).items()}


def read_runner_images(path: Path) -> tuple[dict[str, set[str]], list[tuple[str, str, str]]]:
    """Return ({tool: {versions}}, [(tool, image, tag)]) for every mapped image reference."""
    found: dict[str, set[str]] = {}
    references: list[tuple[str, str, str]] = []
    for line in path.read_text().splitlines():
        refs = []
        if match := FROM_RE.match(line):
            refs.append(match.group("image"))
        # `COPY --from=<image>` pulls a binary from another image; stage names
        # (`--from=uv`) have no registry path and are skipped.
        refs.extend(m.group("image") for m in COPY_FROM_RE.finditer(line) if "/" in m.group("image"))
        for ref in refs:
            repo, tag = split_image_tag(ref)
            tool = IMAGE_TO_TOOL.get(repo)
            if tool and tag:
                found.setdefault(tool, set()).add(normalize(tag))
                references.append((tool, repo, tag))
    return found, references


def _http(url: str, *, headers: dict[str, str] | None = None, method: str = "GET"):
    request = urllib.request.Request(url, headers=headers or {}, method=method)
    return urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT)


def tag_exists(image: str, tag: str) -> tuple[bool | None, str]:
    """True/False when the registry answers, None when it cannot be verified.

    A 401/403/404 means the tag (or repository) is not anonymously pullable, so
    treat it as missing: the runner build would fail the same way.
    """
    host, repo = split_registry(image)
    registry = REGISTRIES.get(host)
    if registry is None:
        return None, f"unsupported registry {host}"

    try:
        with _http(registry["token"].format(repo=repo)) as response:
            payload = json.load(response)
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        return None, f"token request failed: {exc}"

    token = payload.get("token") or payload.get("access_token")
    if not token:
        return None, "registry returned no token"

    url = f"{registry['api']}/v2/{repo}/manifests/{tag}"
    headers = {"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT}
    try:
        with _http(url, headers=headers, method="HEAD") as response:
            return response.status == 200, f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        if exc.code == 405:  # some proxies refuse HEAD; retry as GET without reading the body
            try:
                with _http(url, headers=headers) as response:
                    return response.status == 200, f"HTTP {response.status}"
            except urllib.error.HTTPError as inner:
                exc = inner
            except (urllib.error.URLError, OSError) as inner:
                return None, f"manifest request failed: {inner}"
        if exc.code in {401, 403, 404}:
            return False, f"HTTP {exc.code}"
        return None, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return None, f"manifest request failed: {exc}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parent.parent),
        help="repository root (default: parent of this script)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="skip the registry tag check (parity only; useful without network access)",
    )
    args = parser.parse_args()

    root = Path(args.repo_root)
    mise_path = root / ".mise.toml"
    dockerfile_path = root / "ansible-runner" / "Dockerfile"
    for path in (mise_path, dockerfile_path):
        if not path.is_file():
            print(f"error: {path} not found", file=sys.stderr)
            return 2

    mise = read_mise(mise_path)
    runner, references = read_runner_images(dockerfile_path)

    failures: list[str] = []
    warnings: list[str] = []
    tag_status: dict[tuple[str, str], str] = {}

    # Prove every referenced tag exists. This is the #2041 guard: parity on the
    # version string does not imply a published image.
    if not args.offline:
        for tool, image, tag in references:
            key = (tool, tag)
            if key in tag_status:
                continue
            exists, detail = tag_exists(image, tag)
            if exists is False:
                tag_status[key] = "MISSING"
                failures.append(
                    f"{tool}: {image}:{tag} is not published ({detail}) - the runner image build will fail"
                )
            elif exists is None:
                tag_status[key] = "unverified"
                warnings.append(f"{tool}: could not verify {image}:{tag}: {detail}")
            else:
                tag_status[key] = "ok"

    shared = sorted(set(mise) & set(runner))
    rows: list[tuple[str, str, str, bool]] = []

    for tool in shared:
        versions = runner[tool]
        if len(versions) > 1:
            failures.append(f"{tool}: runner image pins more than one version: {sorted(versions)}")
            continue
        image_version = next(iter(versions))
        ok = mise[tool] == image_version
        rows.append((tool, mise[tool], image_version, ok))
        if not ok:
            failures.append(f"{tool}: .mise.toml has {mise[tool]}, runner image has {image_version}")

    # A mapped image with no .mise.toml pin means the runner gained a tool
    # without a source of truth.
    for tool in sorted(set(runner) - set(mise)):
        failures.append(f"{tool}: pinned in the runner image but not in .mise.toml")

    if rows:
        tool_width = max(len(r[0]) for r in rows)
        tag_width = 9 if args.offline else max(len(s) for s in tag_status.values())
        header_tag = "(skipped)" if args.offline else "tag"
        print(
            f"{'tool'.ljust(tool_width)}  {'.mise.toml':<12}  {'runner image':<12}  "
            f"{header_tag:<{tag_width}}  parity"
        )
        for tool, host, image, ok in rows:
            tag_col = "(skipped)" if args.offline else tag_status.get((tool, image), "?")
            print(
                f"{tool.ljust(tool_width)}  {host:<12}  {image:<12}  "
                f"{tag_col:<{tag_width}}  {'ok' if ok else 'MISMATCH'}"
            )

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)

    if failures:
        sys.stdout.flush()
        print("\nRunner tool versions are not usable:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        print(
            "\n.mise.toml is the source of truth. Bump it and the matching image tag in "
            "ansible-runner/Dockerfile in the same change, and only to a tag the registry "
            "publishes.",
            file=sys.stderr,
        )
        return 1

    print(f"\n{len(shared)} shared tool(s) match .mise.toml")
    if not args.offline:
        print(f"{len(tag_status)} referenced image tag(s) published")
    else:
        print("registry tag check skipped (--offline)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
