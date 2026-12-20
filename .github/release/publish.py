"""Verify prebuilt Netsync assets. Publish the release before switching the updater index."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request
import zipfile


REPO = "tdclmf/AnomalyTogether"
API = f"repos/{REPO}/releases"
BASE = f"https://github.com/{REPO}/releases/download"
BUILD = os.environ["BUILD_ID"]
TAG = f"build-{BUILD}"
CHECKSUM = os.environ["CHECKSUM"].lower()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def gh(*args):
    return subprocess.check_output(["gh", *args])


def listing(path):
    pages = json.loads(gh("api", "--paginate", "--slurp", path + "?per_page=100"))
    return [item for page in pages for item in page]


def releases():
    items = listing(API)
    result = {item["tag_name"]: item for item in items}
    require(len(items) == len(result) and TAG in result, "Expected exactly one matching build draft")
    require("at-index" in result or not any(r["tag_name"] != TAG and not r["draft"] and
            r["tag_name"].startswith("build-") for r in items), "Existing releases have no index")
    return result


def assets(release):
    files = listing(f"{API}/{release['id']}/assets")
    result = {a["name"]: a for a in files}
    require(len(files) == len(result), "Duplicate asset names")
    return result


def download(asset):
    data = gh("api", f"{API}/assets/{asset['id']}", "-H", "Accept: application/octet-stream")
    require(asset["digest"] == "sha256:" + sha(data), "GitHub digest mismatch")
    return data


def matches(asset, digest):
    return asset["state"] == "uploaded" and asset["digest"] == "sha256:" + digest


def save(name, value):
    Path(name).write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def inventory(archive):
    seen = set()
    files = []
    with zipfile.ZipFile(archive) as z:
        require(sum(f.file_size for f in z.infolist()) < 2**31, "Oversized archive")
        for item in z.infolist():
            name = item.filename
            parts = name.split("/")
            require(len(name.encode()) <= 240 and len(parts) > 1 and parts[0] in ("bin", "gamedata")
                    and not re.search(r'[<>:"\\|?*\x00-\x1f]', name)
                    and not re.search(r'/(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:[./]|$)', name, re.I)
                    and all(not p.endswith((" ", ".")) and p for p in parts)
                    and name.casefold() not in seen, "Invalid or duplicate archive path")
            seen.add(name.casefold())
            require(Path(name).suffix.lower() in {".exe", ".dll", ".txt", ".onnx", ".script", ".ltx",
                    ".lua", ".ini", ".ogg", ".xml", ".dds", ".s", ".omf"}, "Unexpected file type")
            content = z.read(item)
            if name.lower().endswith(".exe"):
                require(name in ("bin/AnomalyDX11.exe", "bin/AnomalyDX11AVX.exe", "bin/AnomalyDX12.exe",
                                 "bin/ATUpdater.exe"), "Unexpected executable")
                if name != "bin/ATUpdater.exe":
                    require(BUILD.encode() + b"\0" in content, "Wrong engine build")
            digest = sha(content)
            if content:
                Path("blobs", digest).write_bytes(content)
            target = "game_root" if parts[0] == "bin" else "mod_root"
            files.append(dict(path=name, size=len(content), sha256=digest, target=target,
                              url=f"{BASE}/{TAG}/{digest}"))
    digests = {f["path"]: f["sha256"] for f in files}
    require({"bin/AnomalyDX11.exe", "bin/AnomalyDX11AVX.exe", "bin/ATUpdater.exe", "bin/AnomalyDX12.exe",
             "gamedata/scripts/MPMain_STOGETHER.script"} <= digests.keys(), "Incomplete Netsync build")
    require(digests["bin/AnomalyDX11.exe"] == digests["bin/AnomalyDX11AVX.exe"], "Different AVX engine")
    return files


def prepare():
    current = releases()
    release = current[TAG]
    attached = assets(release)
    sums = download(attached["SHA256SUMS.txt"])
    require(sha(sums) == CHECKSUM, "Wrong SHA256SUMS.txt")
    expected = {"SHA256SUMS.txt": CHECKSUM}
    for line in sums.decode("ascii").splitlines():
        digest, name = line.split("  ")
        require(re.fullmatch("[a-f0-9]{64}", digest) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name)
                and name not in expected and matches(attached[name], digest), "Unexpected file or checksum")
        expected[name] = digest
    names = set(expected) - {"SHA256SUMS.txt", "CHANGELOG_RU.txt", "CHANGELOG_EN.txt"}
    require(len(names) == 4 and all(sum(n.endswith(s) for n in names) == 1
            for s in (".zip", "_Setup.exe", "_WebSetup.exe", "_Linux.7z")), "Expected the three packages and Netsync ZIP")
    archive = next(n for n in names if n.endswith(".zip"))
    match = re.fullmatch(r"AnomalyTogether-((?:test-v)?[0-9]+(?:\.[0-9]+)*)-" + re.escape(BUILD) + r"\.zip", archive)
    require(match, "Wrong Netsync ZIP version or build ID")
    notes = {lang: download(attached[f"CHANGELOG_{lang.upper()}.txt"]).decode("utf-8-sig").strip()
             for lang in ("ru", "en")}
    for value in notes.values():
        require(value and "\0" not in value and value.encode("cp1251"), "Unusable changelog")
    Path(archive).write_bytes(download(attached[archive]))
    Path("blobs").mkdir()
    files = inventory(archive)
    blobs = {f["sha256"] for f in files if f["size"]}
    require(attached.keys() <= expected.keys() | blobs | {"manifest.json"}, "Unexpected draft assets")
    info = dict(version=match[1], build_id=BUILD, channel="stable")
    save("files.json", dict(info, format=1, files=files))
    save("entry.json", dict(info, date=release["created_at"], size=sum(f["size"] for f in files),
                            changelog=notes["en"], changelogs=notes))
    if "manifest.json" in attached:
        Path("manifest.json").write_bytes(download(attached["manifest.json"]))
    if "at-index" in current:
        old = current["at-index"]
        previous = assets(old)
        if "index.json" in previous:
            name = "draft-index.json" if old["draft"] else "previous.json"
            Path(name).write_bytes(download(previous["index.json"]))
        else:
            require(old["draft"] and not previous, "Missing live index. Inspect the index release first")
    save("approved.json", {"release": release["id"], "expected": expected})
    print(f"Validated {TAG}: {len(files)} files, {len(blobs)} unique blobs")


def upload_build(release, approved):
    paths = {p.name: p for p in sorted(Path("blobs").iterdir())}
    expected = {**approved, **{name: name for name in paths}}
    paths["manifest.json"] = Path("manifest.json")
    expected["manifest.json"] = sha(paths["manifest.json"].read_bytes())
    require(len(expected) <= 1000, "Too many assets for one GitHub release")
    waits = 0
    while True:
        remote = assets(release)
        require(approved.keys() <= remote.keys() <= expected.keys(), "Draft assets changed")
        for name, asset in list(remote.items()):
            if release["draft"] and name in paths and asset["state"] == "starter":
                gh("api", "-X", "DELETE", f"{API}/assets/{asset['id']}")
                del remote[name]
                continue
            require(matches(asset, expected[name]), "Incomplete or different asset. Inspect the draft")
        missing = [str(p) for name, p in paths.items() if name not in remote]
        if not missing:
            return
        require(release["draft"], "Cannot modify an already published build")
        # Bound creation requests and re-list after a partial upload.
        batch = missing[:16]
        result = subprocess.run(["gh", "release", "upload", TAG, "--repo", REPO, *batch], capture_output=True)
        if result.returncode:
            require(b"rate limit" in result.stderr.lower() and waits < 18, "Upload failed. Inspect and retry the draft")
            waits += 1
            time.sleep(300)
        else:
            print(f"{len(missing)-len(batch)} assets remaining", flush=True)
            time.sleep(22)


def public_check(tag, filename, digest):
    for delay in (0, 5, 15, 30, 60):
        time.sleep(delay)
        try:
            with urllib.request.urlopen(f"{BASE}/{tag}/{filename}", timeout=90) as response:
                if hashlib.sha256(response.read()).hexdigest() == digest:
                    return
        except OSError:
            pass
    raise RuntimeError(f"Anonymous verification failed for {filename}")


def make_public(release):
    gh("api", "-X", "PATCH", f"{API}/{release['id']}", "-F", "draft=false", "-f", "make_latest=false")


def switch_index():
    current = releases()
    if "at-index" not in current:
        require(not Path("previous.json").exists(), "Index release disappeared")
        gh("release", "create", "at-index", "--repo", REPO, "--verify-tag", "--draft", "--title", "Anomaly Together builds",
           "--notes", "Signed Netsync update index")
        current = releases()
    release = current["at-index"]
    remote = assets(release)
    old = remote.get("index.json")
    digest = sha(Path("index.json").read_bytes())
    if Path("draft-index.json").exists():
        require(release["draft"] and old and matches(old, digest), "First index changed during upload")
        make_public(release)
        public_check("at-index", "index.json", digest)
        return
    if Path("previous.json").exists():
        require(not release["draft"] and old and matches(old, sha(Path("previous.json").read_bytes())), "Index changed during upload")
    else:
        require(release["draft"] and not remote, "Unexpected existing index")
    if not old:
        gh("release", "upload", "at-index", "--repo", REPO, "index.json")
        require(matches(assets(release)["index.json"], digest), "Failed to verify first index")
    else:
        pending = f"next-{BUILD}.json"
        Path(pending).write_bytes(Path("index.json").read_bytes())
        gh("release", "upload", "at-index", "--repo", REPO, pending)
        remote = assets(release)
        require(matches(remote[pending], digest) and remote["index.json"]["id"] == old["id"], "Stale index")
        def rename(asset, name):
            gh("api", "-X", "PATCH", f"{API}/assets/{asset['id']}", "-f", "name=" + name)
        rename(old, f"before-{BUILD}.json")
        try:
            rename(remote[pending], "index.json")
        except Exception:
            rename(old, "index.json")
            raise
    if release["draft"]:
        make_public(release)
    public_check("at-index", "index.json", digest)


def publish():
    state = json.loads(Path("approved.json").read_bytes())
    release = releases()[TAG]
    require(release["id"] == state["release"], "Build draft was replaced")
    upload_build(release, state["expected"])
    if release["draft"]:
        make_public(release)
    public_check(TAG, "manifest.json", sha(Path("manifest.json").read_bytes()))
    for name, digest in state["expected"].items():
        if name.endswith(".zip"):
            public_check(TAG, name, digest)
    switch_index()
    print(f"Verified public stable index for {TAG}")


if __name__ == "__main__":
    require(re.fullmatch(r"[0-9]{8}\.[0-9]{3}", BUILD) and re.fullmatch("[0-9a-f]{64}", CHECKSUM), "Invalid inputs")
    work = Path(os.environ["RUNNER_TEMP"]) / "netsync-release"
    if sys.argv[1] == "prepare":
        work.mkdir()
    os.chdir(work)
    {"prepare": prepare, "publish": publish}[sys.argv[1]]()
