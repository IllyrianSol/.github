"""Package changed deployment files and proof; never build, commit, tag, or publish."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile


SUMMARY_START = "<!-- release-package-summary:start -->"
SUMMARY_END = "<!-- release-package-summary:end -->"
BASE_PATTERN = r"<!--\s*release-base:\s*([^\s<>]+)\s*-->"
META_PATTERN = r"<!-- release-package: (\{[^\r\n]+\}) -->"


def git(repo, *args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        capture_output=True, check=False,
    )
    if result.returncode:
        raise RuntimeError("Git read failed: " + " ".join(args[:2]))
    return result.stdout


def resolve(repo, value):
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value):
        value = "refs/tags/" + value
        git(repo, "check-ref-format", value)
    return git(repo, "rev-parse", "--verify", "--end-of-options",
               value + "^{commit}").decode().strip()


def ancestor(repo, base, target):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo),
         "merge-base", "--is-ancestor", base, target],
        capture_output=True, check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError("Cannot verify release ancestry.")
    return result.returncode == 0


def safe_path(path):
    parts = PurePosixPath(path).parts
    if (not path or path.startswith("/") or "\\" in path or ":" in path
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or any(part in (".", "..") for part in path.split("/"))):
        raise RuntimeError("Unsupported archive path.")
    return parts


def delivery_path(path):
    parts = safe_path(path)
    lower = [part.lower() for part in parts]
    if any(part in (".git", ".github", ".idea", "obj") for part in lower):
        return False
    if any(lower[index:index + 2] == ["bin", "release"]
           for index in range(len(lower) - 1)):
        return False
    debug_binary = (
        any(lower[index:index + 2] == ["bin", "debug"]
            for index in range(len(lower) - 1))
        and PurePosixPath(path).suffix.lower() in (".dll", ".pdb")
    )
    return parts[0] in ("Deploy", "Proof") or debug_binary


def changes(repo, base, target):
    fields = git(repo, "diff", "--name-status", "-z", "--no-renames",
                 base, target, "--").split(b"\0")
    if fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise RuntimeError("Unexpected Git change list.")
    result = {}
    for index in range(0, len(fields), 2):
        status = fields[index].decode("ascii")
        path = fields[index + 1].decode("utf-8")
        safe_path(path)
        result[path] = status
    return result


def tree(repo, target):
    result = {}
    for entry in git(repo, "ls-tree", "-rz", "--full-tree", target).split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split()
        result[path.decode("utf-8")] = (mode, kind, oid)
    return result


def manual_notes(body):
    if body.count(SUMMARY_START) != body.count(SUMMARY_END):
        raise RuntimeError("Release summary markers are incomplete.")
    if body.count(SUMMARY_START) > 1:
        raise RuntimeError("Release contains duplicate package summaries.")
    body = re.sub(re.escape(SUMMARY_START) + r".*?" + re.escape(SUMMARY_END),
                  "", body, flags=re.S)
    return re.sub(BASE_PATTERN, "", body).strip()


def package(repo, base, target, tag, body, repository_url, output):
    changed = changes(repo, base, target)
    selected = {path: status for path, status in changed.items()
                if delivery_path(path)}
    if not selected:
        raise RuntimeError(
            "No changed delivery files. Use Deploy/ for installation files, "
            "Proof/ for redacted evidence, or tracked bin/Debug DLL/PDB output."
        )
    entries = tree(repo, target)
    for path, status in list(selected.items()):
        if status not in ("A", "M", "D", "T"):
            raise RuntimeError("Unsupported delivery change status: " + status)
        suffix = PurePosixPath(path).suffix.lower()
        if suffix not in (".dll", ".pdb"):
            continue
        partner = str(PurePosixPath(path).with_suffix(
            ".pdb" if suffix == ".dll" else ".dll"))
        if status == "D":
            if partner in entries:
                raise RuntimeError("Deleted binary leaves an unmatched DLL/PDB: " + path)
            continue
        if partner not in entries:
            raise RuntimeError("Missing matching DLL/PDB delivery file: " + partner)
        selected.setdefault(partner, "COMPANION")

    content = {}
    seen = set()
    for path, status in sorted(selected.items()):
        safe_path(path)
        if path.casefold() in seen:
            raise RuntimeError("Delivery paths collide on Windows: " + path)
        seen.add(path.casefold())
        if status == "D":
            continue
        mode, kind, oid = entries[path]
        if mode not in ("100644", "100755") or kind != "blob":
            raise RuntimeError("Delivery files must be regular files: " + path)
        data = git(repo, "cat-file", "blob", oid)
        if data.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
            raise RuntimeError("Git LFS pointer cannot be delivered as file contents: " + path)
        content[path] = data

    compare = repository_url + "/compare/" + base + "..." + target
    rows = [
        "RELEASE DELIVERY", "Release: " + tag, "Base commit: " + base,
        "Release commit: " + target, "Compare: " + compare, "",
        "DELIVERY FILES (repository-relative paths; SHA-256)",
    ]
    for path, data in sorted(content.items()):
        rows.append(selected[path] + "  " + path)
        rows.append("   SHA256 " + hashlib.sha256(data).hexdigest())
    if not content:
        rows.append("(No file payloads; removal instructions only.)")
    removed = sorted(path for path, status in selected.items() if status == "D")
    rows.extend(["", "REMOVED PATHS (review removal during deployment; not in ZIP)"])
    rows.extend(removed or ["None"])
    excluded = sorted(set(changed) - set(selected))
    rows.extend(["", "OTHER CHANGED FILES (not packaged)"])
    rows.extend(excluded or ["None"])
    rows.extend(["", "DEPLOYMENT NOTES",
                 manual_notes(body) or "No deployment notes supplied.", ""])
    manifest = "\n".join(rows).encode("utf-8")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with (output / "release.txt").open("xb") as handle:
        handle.write(manifest)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as handle:
        for path, data in sorted({"release.txt": manifest, **content}.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            handle.writestr(info, data, compresslevel=9)
    with (output / "dist.zip").open("xb") as handle:
        handle.write(archive.getvalue())
    hashes = {name: "sha256:" + hashlib.sha256((output / name).read_bytes()).hexdigest()
              for name in ("release.txt", "dist.zip")}
    metadata = {
        "schema": 1, "base": base, "target": target, "assets": hashes,
        "notes_sha256": hashlib.sha256(manual_notes(body).encode("utf-8")).hexdigest(),
    }
    summary = [
        SUMMARY_START, "### Deployment package", "",
        "Download **release.txt** for the file list and **dist.zip** for installation files.",
        "The ZIP contains deployment files and proof only; repository paths are preserved.",
        "", "[Changed-files diff](" + compare + ")", "", "Included files:",
    ]
    summary.extend("- " + json.dumps(path, ensure_ascii=False) for path in sorted(content))
    if removed:
        summary.extend(["", "**Removed paths — review during deployment:**"])
        summary.extend("- " + json.dumps(path, ensure_ascii=False) for path in removed)
    if excluded:
        summary.extend(["", "Other changed files (excluded from the ZIP):"])
        summary.extend("- " + json.dumps(path, ensure_ascii=False) for path in excluded)
    summary.extend(["", "<!-- release-package: " +
                    json.dumps(metadata, sort_keys=True) + " -->", SUMMARY_END])
    return metadata, "\n".join(summary)


def package_metadata(body):
    matches = re.findall(META_PATTERN, body or "")
    if len(matches) > 1:
        raise RuntimeError("Duplicate release package metadata.")
    if not matches:
        return None
    value = json.loads(matches[0])
    if value.get("schema") != 1 or not all(
        re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value.get(key, ""))
        for key in ("base", "target")
    ):
        raise RuntimeError("Invalid release package metadata.")
    if set(value.get("assets", {})) != {"release.txt", "dist.zip"}:
        raise RuntimeError("Incomplete release package metadata.")
    return value


def choose_base(repo, release, releases, target, explicit):
    body = release.get("body") or ""
    markers = re.findall(BASE_PATTERN, body)
    if len(markers) > 1:
        raise RuntimeError("Supply only one release-base marker.")
    requested = explicit or (markers[0] if markers else "")
    previous_run = package_metadata(body)
    if previous_run:
        if previous_run["target"] != target:
            raise RuntimeError("Release tag moved after packaging.")
        if requested and resolve(repo, requested) != previous_run["base"]:
            raise RuntimeError("Existing package uses a different baseline.")
        return previous_run["base"]
    if requested:
        return resolve(repo, requested)
    cutoff = release.get("published_at") or release["created_at"]
    candidates = []
    for candidate in releases:
        if (candidate["id"] == release["id"] or candidate["draft"]
                or candidate["prerelease"] or not candidate.get("published_at")
                or candidate["published_at"] >= cutoff):
            continue
        metadata = package_metadata(candidate.get("body") or "")
        if not metadata:
            continue
        assets = {item["name"]: item for item in candidate.get("assets", [])}
        if not all(
            name in assets and assets[name].get("state") == "uploaded"
            and assets[name].get("digest") == digest
            for name, digest in metadata["assets"].items()
        ):
            continue
        if metadata["target"] != target and ancestor(repo, metadata["target"], target):
            candidates.append(metadata["target"])
    # Choose the most advanced delivered ancestor, not the most recent tag date.
    if candidates:
        nearest = candidates[0]
        for candidate in candidates[1:]:
            if ancestor(repo, nearest, candidate):
                nearest = candidate
            elif not ancestor(repo, candidate, nearest):
                raise RuntimeError("Release history diverges; specify release-base.")
        return nearest
    raise RuntimeError(
        "First package needs an explicit baseline. Add "
        "<!-- release-base: FULL_COMMIT_SHA_OR_TAG --> to the release notes, "
        "or supply base_ref when running the workflow manually. No full-repo fallback."
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, repository, token):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise RuntimeError("Invalid repository.")
        self.root = "https://api.github.com/repos/" + repository
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, path, method="GET", data=None, content_type="application/json"):
        url = path if path.startswith("https://") else self.root + path
        parsed = urllib.parse.urlsplit(url)
        if parsed.hostname not in ("api.github.com", "uploads.github.com"):
            raise RuntimeError("Unexpected GitHub API host.")
        headers = {"Authorization": "Bearer " + self.token,
                   "Accept": "application/vnd.github+json",
                   "Content-Type": content_type, "User-Agent": "release-delivery",
                   "X-GitHub-Api-Version": "2026-03-10"}
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError("GitHub request failed: HTTP " + str(error.code)) from None

    def pages(self, path):
        result = []
        page = 1
        while True:
            batch = self.request(path + "?per_page=100&page=" + str(page))
            result.extend(batch)
            if len(batch) < 100:
                return result
            page += 1


def attach(api, release, output, metadata, summary):
    release_id = str(release["id"])
    fresh = api.request("/releases/" + release_id)
    if hashlib.sha256(manual_notes(fresh.get("body") or "").encode("utf-8")).hexdigest() != metadata["notes_sha256"]:
        raise RuntimeError("Deployment notes changed during packaging; rerun for review.")
    assets = {item["name"]: item
              for item in api.pages("/releases/" + release_id + "/assets")}
    for name, digest in metadata["assets"].items():
        existing = assets.get(name)
        if existing and (existing.get("state") != "uploaded"
                         or existing.get("digest") != digest):
            raise RuntimeError("Existing release asset differs; refusing overwrite: " + name)
        if not existing and fresh.get("immutable"):
            raise RuntimeError(
                "Published release is immutable. Package a draft using workflow_dispatch "
                "before publishing; do not disable immutability."
            )
    upload_url = fresh["upload_url"].split("{", 1)[0]
    for name, digest in metadata["assets"].items():
        if name in assets:
            continue
        data = (Path(output) / name).read_bytes()
        uploaded = api.request(upload_url + "?name=" + urllib.parse.quote(name),
                               method="POST", data=data,
                               content_type="application/zip" if name.endswith(".zip")
                               else "text/plain; charset=utf-8")
        if uploaded.get("digest") != digest or uploaded.get("state") != "uploaded":
            raise RuntimeError("Uploaded asset verification failed: " + name)
    fresh = api.request("/releases/" + release_id)
    notes = manual_notes(fresh.get("body") or "")
    if hashlib.sha256(notes.encode("utf-8")).hexdigest() != metadata["notes_sha256"]:
        raise RuntimeError("Deployment notes changed during upload; review existing assets.")
    markers = re.findall(BASE_PATTERN, fresh.get("body") or "")
    if markers:
        notes += "\n\n<!-- release-base: " + markers[0] + " -->"
    body = (notes + "\n\n" + summary).strip()
    if body != (fresh.get("body") or ""):
        api.request("/releases/" + release_id, method="PATCH", data={"body": body})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args()
    repository = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    tag = os.environ["RELEASE_TAG"]
    base_input = os.environ.get("RELEASE_BASE", "")
    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
    branch = os.environ.get("RELEASE_BRANCH") or "main"
    api = GitHub(repository, token)
    release = api.request("/releases/tags/" + urllib.parse.quote(tag, safe=""))
    target = resolve(args.repo, tag)
    head = git(args.repo, "rev-parse", "HEAD").decode().strip()
    main_head = git(args.repo, "rev-parse", "--verify", "--end-of-options",
                    "refs/remotes/origin/" + branch + "^{commit}").decode().strip()
    if head != target or not ancestor(args.repo, target, main_head):
        raise RuntimeError("Release tag must match checkout and belong to the release branch.")
    base = choose_base(args.repo, release, api.pages("/releases"), target, base_input)
    if base == target or not ancestor(args.repo, base, target):
        raise RuntimeError("Baseline must be an earlier ancestor of the release commit.")
    output = Path(tempfile.mkdtemp(prefix="release-delivery-",
                                  dir=os.environ.get("RUNNER_TEMP")))
    metadata, summary = package(
        args.repo, base, target, tag, release.get("body") or "",
        os.environ.get("GITHUB_SERVER_URL", "https://github.com") + "/" + repository,
        output,
    )
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write("output_directory=" + str(output) + "\n")
    if not dry_run:
        attach(api, release, output, metadata, summary)
    result = "Preview only; no release edits." if dry_run else "Release assets verified."
    print(result + "\nOutput: " + str(output))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(result + "\n\n" + summary + "\n")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, KeyError, OSError) as error:
        print("ERROR: " + str(error), file=sys.stderr)
        sys.exit(1)
