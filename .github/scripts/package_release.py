"""Package changed CSI delivery files and diffs; never build, commit, tag, or publish."""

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
    if lower[0] not in ("deploy", "extensionclasssource"):
        return False
    excluded = {".git", ".github", ".codex", ".agents", ".idea", ".vs",
                "obj", "packages", "__pycache__", "documents", "documentation",
                "reference", "formhistory", "copy", "copies", "backup", "backups",
                "orig", "original", "originals", "temp", "tmp"}
    if any(part in excluded or part.startswith(".") for part in lower):
        return False
    if PurePosixPath(path).suffix.lower() in (
            ".md", ".txt", ".pdf", ".log", ".user", ".suo", ".cache"):
        return False
    if any(lower[index:index + 2] == ["bin", "release"]
           for index in range(len(lower) - 1)):
        return False
    return True


def changes(repo, base, target):
    fields = git(repo, "diff", "--name-status", "-z", "--find-renames",
                 base, target, "--").split(b"\0")
    if fields[-1] == b"":
        fields.pop()
    result = {}
    index = 0
    while index < len(fields):
        status = fields[index].decode("ascii")
        if index + 1 >= len(fields):
            raise RuntimeError("Unexpected Git change list.")
        path = fields[index + 1].decode("utf-8")
        safe_path(path)
        index += 2
        if status.startswith(("R", "C")):
            if index >= len(fields):
                raise RuntimeError("Incomplete Git rename or copy.")
            if status.startswith("R"):
                result[path] = "D"
            path = fields[index].decode("utf-8")
            safe_path(path)
            index += 1
        result[path] = status[0]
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
            "No changed CSI delivery files under Deploy or ExtensionClassSource "
            "after excluding documentation, references, backups, and build metadata."
        )
    entries = tree(repo, target)
    for path, status in list(selected.items()):
        if status not in ("A", "M", "C", "R", "D", "T"):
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
        if path.casefold() == "changed_files.txt":
            raise RuntimeError("CHANGED_FILES.txt is reserved for the package manifest.")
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
    manifest_name = "CHANGED_FILES.txt"
    archive_name = "dist.zip"
    with (output / manifest_name).open("xb") as handle:
        handle.write(manifest)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as handle:
        for path, data in sorted(content.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            mode = entries[path][0]
            info.external_attr = int(mode, 8) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            handle.writestr(info, data, compresslevel=9)
    with (output / archive_name).open("xb") as handle:
        handle.write(archive.getvalue())
    hashes = {name: "sha256:" + hashlib.sha256((output / name).read_bytes()).hexdigest()
              for name in (manifest_name, archive_name)}
    metadata = {
        "schema": 3, "base": base, "target": target, "assets": hashes,
        "notes_sha256": hashlib.sha256(manual_notes(body).encode("utf-8")).hexdigest(),
    }
    retained_notes = manual_notes(body)
    budget = min(24000, 120000 - len(retained_notes.encode("utf-8")))
    if budget < 4096:
        raise RuntimeError("Existing notes leave insufficient room for a release summary.")
    listing = "\n".join(selected[path] + "  " + json.dumps(path, ensure_ascii=False)
                        for path in sorted(selected))
    # Scope both displayed diffs to the delivery selection, including removals.
    # Literal paths prevent brackets or other glob characters changing the scope.
    diff_paths = [":(literal)" + path for path in sorted(selected)]
    stat = git(repo, "diff", "--stat", "--find-renames", base, target,
               "--", *diff_paths).decode("utf-8", errors="replace")
    patch = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--find-renames",
                base, target, "--", *diff_paths).decode("utf-8", errors="replace")
    allowance = (budget - 3000) // 4
    summary = "\n".join([
        SUMMARY_START, "### Changed Files & Diff Summary", "",
        "Download **" + archive_name + "** and **CHANGED_FILES.txt**.",
        "Repository paths are preserved. Removed paths are listed for review, not copied.",
        "", "[Repository comparison (all files)](" + compare + ")", "", "**Changed files:**", "",
        fenced(capped(listing, allowance, 200), "text"), "", "**Diff stat:**", "",
        fenced(capped(stat, allowance, 100), "text"), "", "**Line-level diff (capped):**", "",
        fenced(capped(patch, allowance * 2, 250), "diff"), "",
        "The manifest includes all package paths, hashes, removals, exclusions, and companion files.",
        "", "<!-- release-package: " + json.dumps(metadata, sort_keys=True) + " -->", SUMMARY_END,
    ])
    if len((retained_notes + "\n\n" + summary).encode("utf-8")) > 120000:
        raise RuntimeError("Release summary exceeds the safe size limit.")
    return metadata, summary


def capped(text, byte_limit, line_limit):
    limited = "\n".join(text.splitlines()[:line_limit])
    if len(text.splitlines()) > line_limit or len(limited.encode("utf-8")) > byte_limit:
        limited = limited.encode("utf-8")[:max(0, byte_limit - 100)].decode("utf-8", errors="ignore")
        return limited + "\n[Truncated; use the full comparison and manifest for complete details.]"
    return limited or "No changes."


def fenced(text, language):
    fence = "`" * max(3, 1 + max((len(match) for match in re.findall(r"`+", text)), default=0))
    return fence + language + "\n" + text + "\n" + fence


def package_metadata(body):
    matches = re.findall(META_PATTERN, body or "")
    if len(matches) > 1:
        raise RuntimeError("Duplicate release package metadata.")
    if not matches:
        return None
    value = json.loads(matches[0])
    if value.get("schema") not in (1, 2, 3) or not all(
        re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value.get(key, ""))
        for key in ("base", "target")
    ):
        raise RuntimeError("Invalid release package metadata.")
    names = set(value.get("assets", {}))
    valid = names == {"release.txt", "dist.zip"} if value["schema"] == 1 else (
        len(names) == 2 and "CHANGED_FILES.txt" in names
        and any(re.fullmatch(r"[A-Za-z0-9._-]+-changed-files\.zip", name) for name in names)
    )
    if value["schema"] == 3:
        valid = names == {"CHANGED_FILES.txt", "dist.zip"}
    if not valid:
        raise RuntimeError("Incomplete release package metadata.")
    return value


def choose_base(repo, release, releases, target, explicit, require_explicit=False):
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
    if require_explicit:
        raise RuntimeError(
            "Select the last confirmed live baseline using base_ref or a "
            "release-base marker before packaging this release.")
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
    return previous_base(repo, target)


def previous_base(repo, target):
    same_commit_tags = git(repo, "tag", "--points-at", target).decode().splitlines()
    excludes = ["--exclude=" + tag.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]")
                for tag in same_commit_tags]
    previous = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), "describe", "--tags", "--abbrev=0", *excludes, target],
        capture_output=True, text=True, check=False,
    )
    if previous.returncode == 0:
        return resolve(repo, previous.stdout.strip())
    parent = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), "rev-parse", "--verify", target + "^1"],
        capture_output=True, text=True, check=False,
    )
    if parent.returncode == 0:
        return parent.stdout.strip()
    raise RuntimeError("No earlier baseline exists. Tag a baseline before making delivery changes; no full-repo fallback.")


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


def check_release(api, release, metadata):
    release_id = str(release["id"])
    fresh = api.request("/releases/" + release_id)
    if fresh.get("tag_name") != release.get("tag_name"):
        raise RuntimeError("Release tag changed during packaging; review the draft before retrying.")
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
    return fresh, assets


def release_body(body, summary):
    notes = manual_notes(body)
    markers = re.findall(BASE_PATTERN, body or "")
    if markers:
        notes += "\n\n<!-- release-base: " + markers[0] + " -->"
    result = (notes + "\n\n" + summary).strip()
    if len(result.encode("utf-8")) > 120000:
        raise RuntimeError("Combined release notes exceed the safe size limit.")
    return result


def attach(api, release, output, metadata, summary):
    fresh, assets = check_release(api, release, metadata)
    release_id = str(release["id"])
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
    if fresh.get("tag_name") != release.get("tag_name"):
        raise RuntimeError("Release tag changed during upload; review the draft before retrying.")
    notes = manual_notes(fresh.get("body") or "")
    if hashlib.sha256(notes.encode("utf-8")).hexdigest() != metadata["notes_sha256"]:
        raise RuntimeError("Deployment notes changed during upload; review existing assets.")
    body = release_body(fresh.get("body") or "", summary)
    if body != (fresh.get("body") or ""):
        updated = api.request("/releases/" + release_id, method="PATCH",
                              data={"tag_name": fresh["tag_name"], "body": body})
        if updated.get("tag_name") != fresh["tag_name"]:
            raise RuntimeError("Release tag changed after notes update; review the draft before retrying.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--verify-output")
    args = parser.parse_args()
    repository = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    tag = os.environ["RELEASE_TAG"]
    base_input = os.environ.get("RELEASE_BASE", "")
    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
    branch = os.environ.get("RELEASE_BRANCH") or "main"
    api = GitHub(repository, token)
    # The by-tag endpoint only returns published releases. List releases so
    # manual previews and uploads can also resolve a saved draft by exact tag.
    releases = api.pages("/releases")
    matches = [item for item in releases if item.get("tag_name") == tag]
    if not matches:
        raise RuntimeError("No visible release matches this tag; save a draft first and check token access.")
    if len(matches) != 1:
        raise RuntimeError("Multiple releases match this tag; select a unique release before packaging.")
    release = matches[0]
    if args.verify_output:
        output = Path(args.verify_output)
        metadata = json.loads((output / "package-metadata.json").read_text(encoding="utf-8"))
        fresh, assets = check_release(api, release, metadata)
        for name, digest in metadata["assets"].items():
            if name not in assets or assets[name].get("digest") != digest:
                raise RuntimeError("Release asset verification failed: " + name)
        expected = (output / "release-body.md").read_bytes().decode("utf-8")
        if (fresh.get("body") or "") != expected:
            raise RuntimeError("Release body verification failed; review the notes.")
        print("Release assets and notes verified.")
        return
    target = resolve(args.repo, tag)
    head = git(args.repo, "rev-parse", "HEAD").decode().strip()
    main_head = git(args.repo, "rev-parse", "--verify", "--end-of-options",
                    "refs/remotes/origin/" + branch + "^{commit}").decode().strip()
    if head != target or not ancestor(args.repo, target, main_head):
        raise RuntimeError("Release tag must match checkout and belong to the release branch.")
    require_baseline = os.environ.get("REQUIRE_LIVE_BASELINE", "false").lower() == "true"
    base = choose_base(args.repo, release, releases, target, base_input,
                       require_explicit=require_baseline)
    if base == target or not ancestor(args.repo, base, target):
        raise RuntimeError("Baseline must be an earlier ancestor of the release commit.")
    output = Path(tempfile.mkdtemp(prefix="release-delivery-",
                                  dir=os.environ.get("RUNNER_TEMP")))
    metadata, summary = package(
        args.repo, base, target, tag, release.get("body") or "",
        os.environ.get("GITHUB_SERVER_URL", "https://github.com") + "/" + repository,
        output,
    )
    # The workflow uses softprops/action-gh-release for the actual release writes.
    # Keep direct attachment available for existing standalone callers.
    fresh = release
    if args.prepare_only and not dry_run:
        fresh, _ = check_release(api, release, metadata)
    body_path = output / "release-body.md"
    body_path.write_text(release_body(fresh.get("body") or "", summary), encoding="utf-8", newline="")
    (output / "package-metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write("output_directory=" + str(output) + "\n")
            handle.write("body_path=" + body_path.as_posix() + "\n")
            handle.write("manifest_path=" + (output / "CHANGED_FILES.txt").as_posix() + "\n")
            zip_name = next(name for name in metadata["assets"] if name.endswith(".zip"))
            handle.write("zip_path=" + (output / zip_name).as_posix() + "\n")
            handle.write("draft=" + str(bool(fresh.get("draft"))).lower() + "\n")
            handle.write("prerelease=" + str(bool(fresh.get("prerelease"))).lower() + "\n")
    if not dry_run and not args.prepare_only:
        attach(api, release, output, metadata, summary)
    result = ("Preview only; no release edits." if dry_run else
              "Package prepared; release upload follows." if args.prepare_only else
              "Release assets verified.")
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

