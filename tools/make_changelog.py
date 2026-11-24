"""Сборка CHANGELOG.md: теги версий из комментариев кода + git-история.

Лежит в <repo>/tools/, поэтому корнем считается каталог репозитория.
Запуск из корня репозитория:
    python tools\\make_changelog.py

Источники:
  * комментарии вида «# ... (v1.7.45) ...» в camsys/**/*.py;
  * git log (коммит без номера версии относится к ближайшей версии ниже).
"""
import pathlib
import re
import subprocess

REPO = pathlib.Path(__file__).resolve().parents[1]
OUT = REPO / "CHANGELOG.md"
TMP = REPO / ".gitlog.tmp"

VER_RE = re.compile(r"\bv?(1\.\d{1,2}\.\d{1,2})\b")


def parse_versions(text):
    return [m.group(1) for m in VER_RE.finditer(text)]


def vkey(v):
    return tuple(int(p) for p in v.split("."))


def read_gitlog():
    if not TMP.exists():
        return []
    commits = []
    try:
        for line in TMP.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                commits.append({"hash": parts[0].strip(), "date": parts[1].strip(),
                                "subject": parts[2].strip()})
    finally:
        TMP.unlink(missing_ok=True)
    return commits


def attach_versions(commits):
    current = None
    for c in reversed(commits):
        found = parse_versions(c["subject"])
        if found:
            current = found[-1]
        c["version"] = current
    return commits


def scan_tags():
    entries = []
    for path in sorted(REPO.glob("camsys/**/*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO).as_posix()
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for i, raw in enumerate(lines, start=1):
            if not raw.lstrip().startswith("#"):
                continue
            versions = parse_versions(raw)
            if not versions:
                continue
            text = re.sub(r"\s+", " ", raw.lstrip("# ").strip())
            if len(text) < 10:
                continue
            for v in versions:
                entries.append({"version": v, "file": rel, "line": i, "text": text})
    return entries


def main():
    with TMP.open("w", encoding="utf-8") as fh:
        subprocess.run(["git", "-C", str(REPO), "log", "--pretty=%h|%ad|%s", "--date=short"],
                       stdout=fh, check=False)

    commits = attach_versions(read_gitlog())
    entries = scan_tags()

    by_version = {}
    for c in commits:
        if c.get("version"):
            slot = by_version.setdefault(c["version"], {"commits": [], "tags": [], "date": c["date"]})
            slot["commits"].append(c)
    for e in entries:
        slot = by_version.setdefault(e["version"], {"commits": [], "tags": [], "date": ""})
        slot["tags"].append(e)

    versions = sorted(by_version, key=vkey, reverse=True)
    doc = ["# CHANGELOG — CAMSYS\n",
           "Собран автоматически из комментариев кода (теги `vX.Y.Z`) и истории git.",
           "Пересобрать: `python tools\\make_changelog.py`.\n",
           f"- версий: **{len(versions)}**",
           f"- упоминаний версий в коде: **{len(entries)}**",
           f"- коммитов: **{len(commits)}**"]
    if versions:
        doc.append(f"- диапазон: **{versions[-1]} … {versions[0]}**")
    doc += ["", "В каждом разделе: коммиты с этой версией и комментарии в коде, где она "
                "упоминается — то есть где именно изменение живёт.", "", "---", ""]

    for v in versions:
        slot = by_version[v]
        if slot["date"]:
            doc.append(f"## {v} — {slot['date']}\n")
        else:
            doc.append(f"## {v}\n")
            doc.append("*Отдельного коммита с этой версией нет — упоминание только в коде.*\n")
        for c in slot["commits"]:
            doc.append(f"- `{c['hash']}` {c['subject']}")
        if slot["commits"]:
            doc.append("")
        if slot["tags"]:
            seen = set()
            doc.append("**В коде:**\n")
            for e in slot["tags"]:
                key = (e["file"], e["text"])
                if key in seen:
                    continue
                seen.add(key)
                doc.append(f"- `{e['file'].replace('camsys/', '')}:{e['line']}` — {e['text']}")
            doc.append("")

    OUT.write_text("\n".join(doc).rstrip() + "\n", encoding="utf-8")
    print(f"CHANGELOG_OK {OUT} versions={len(versions)} tags={len(entries)} commits={len(commits)}")


if __name__ == "__main__":
    main()
