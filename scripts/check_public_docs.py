"""Validate relative Markdown links against the Git index, including case on Windows."""
from pathlib import PurePosixPath
import posixpath
import re
import subprocess
from urllib.parse import unquote, urlsplit


def git(*args):
    return subprocess.check_output(["git", *args]).decode("utf-8")


def main():
    names = set(git("ls-files", "-z").strip("\0").split("\0"))
    targets = names | {str(parent) for name in names for parent in PurePosixPath(name).parents}
    errors = []
    forbidden = ("docs/benchmarks/", "docs/plans/", "docs/history/", "docs/superpowers/")
    docs = sorted(n for n in names if n.endswith(".md") and ("/" not in n or n.startswith("docs/")))
    texts = {n: git("show", ":" + n) for n in docs}
    links = {}
    for name, body in texts.items():
        links[name] = set()
        resources = re.findall(r"\]\(([^()\s]+)\)", body)
        resources.extend(re.findall(r'<img[^>]+src="([^"]+)"', body))
        for link in resources:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                continue
            path = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(url.path))) if url.path else name
            links[name].add(path)
            if path not in targets:
                errors.append(f"{name} links to missing {path}")
            elif url.fragment == "demo" and 'id="demo"' not in texts.get(path, ""):
                errors.append(f"{name} links to missing demo anchor in {path}")
    pages = {"README.md", "README.zh-CN.md"}
    if not pages <= links.keys() or links["README.md"] - pages != links["README.zh-CN.md"] - pages:
        errors.append("README local resources differ across languages")
    errors.extend(f"Internal document tracked: {n}" for n in names if n.startswith(forbidden))
    notice = "THIRD_PARTY_NOTICES.txt"
    if git("show", f":frontend/public/{notice}") != git("show", f":src/memory_hub/web_dist/{notice}"):
        errors.append("Packaged web notices differ from the frontend source")
    if errors:
        raise SystemExit("\n".join(errors))
    print(f"Checked {len(docs)} public Markdown files against the Git index.")


if __name__ == "__main__":
    main()
