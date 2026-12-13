#!/usr/bin/env python3
"""Снять экраны живого веба cod-doc в design/as-built/ (WUI-021).

Одна команда пересобирает снимок «As built», с которым сверяется макет:

    python3 design/scripts/capture-as-built.py --base http://127.0.0.1:8766 --slug cod-doc

Только stdlib + headless Chrome; на macOS PNG сжимается в JPEG через `sips`
(как лежат файлы сейчас), на других системах остаётся PNG рядом.

Детальные экраны (ADR, задача, план…) берут id с соответствующего списка:
первая ссылка вида `/p/<slug>/<раздел>/<id>`. Нужен конкретный объект —
`--pick adr=ADR-012 --pick tasks=WUI-017`.

Порядок и имена файлов совпадают с design/as-built/*.jpg; экран, который не
отдал 200, пропускается с сообщением, а не роняет весь прогон.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

WIDTH, HEIGHT = 1440, 960
CHROME_TIMEOUT_S = 60
FETCH_TIMEOUT_S = 30

# (файл, путь; {slug} и {id} подставляются; «раздел списка» для поиска id)
SCREENS: list[tuple[str, str, str | None]] = [
    ("projects", "/", None),
    ("standards", "/standards", None),
    ("settings", "/settings", None),
    ("overview", "/p/{slug}", None),
    ("agent", "/p/{slug}/run", None),
    ("agent-run", "/p/{slug}/run/{id}", "run"),
    ("metrics", "/p/{slug}/metrics", None),
    ("costs", "/p/{slug}/costs", None),
    ("assist", "/p/{slug}/assist", None),
    ("docs", "/p/{slug}/docs", None),
    ("doc", "/p/{slug}/docs/{id}", "docs"),
    ("doc-navigator", "/p/{slug}/docs/navigator", None),
    ("doc-import", "/p/{slug}/docs/import", None),
    ("scenarios", "/p/{slug}/scenarios", None),
    ("scenario", "/p/{slug}/scenarios/{id}", "scenarios"),
    ("code-refs", "/p/{slug}/code-refs", None),
    ("search", "/p/{slug}/search", None),
    ("tasks", "/p/{slug}/tasks", None),
    ("task", "/p/{slug}/tasks/{id}", "tasks"),
    ("stories", "/p/{slug}/stories", None),
    ("story", "/p/{slug}/stories/{id}", "stories"),
    ("plans", "/p/{slug}/plans", None),
    ("plan", "/p/{slug}/plans/{id}", "plans"),
    ("roadmap", "/p/{slug}/roadmap", None),
    ("adrs", "/p/{slug}/adr", None),
    ("adr", "/p/{slug}/adr/{id}", "adr"),
    ("adr-graph", "/p/{slug}/adr/graph", None),
    ("adr-shelves", "/p/{slug}/adr/shelves", None),
    ("questions", "/p/{slug}/questions", None),
    ("proposals", "/p/{slug}/proposals", None),
    ("feed", "/p/{slug}/activity", None),
    ("revisions", "/p/{slug}/revisions", None),
    ("revision", "/p/{slug}/revisions/{id}", "revisions"),
    ("commits", "/p/{slug}/commits", None),
    ("routines", "/p/{slug}/routines", None),
]
DARK = ["overview"]  # те же экраны в тёмной теме: файл <имя>-dark

# служебные сегменты, которые выглядят как id, но ими не являются
NOT_IDS = {"new", "graph", "shelves", "navigator", "import", "generate", "legacy", "rows", "queue"}

CHROME_CANDIDATES = [
    os.environ.get("CHROME", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome",
    "chromium",
    "chromium-browser",
]


def find_chrome() -> str:
    for c in CHROME_CANDIDATES:
        if c and (Path(c).exists() or shutil.which(c)):
            return c
    sys.exit("Chrome не найден: задай CHROME=/путь/к/chrome")


def fetch(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_S) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


def first_id(base: str, slug: str, section: str) -> str | None:
    status, html = fetch(f"{base}/p/{slug}/{section}")
    if status != 200:
        return None
    for m in re.finditer(rf'href="/p/{re.escape(slug)}/{re.escape(section)}/([^"?#]+)"', html):
        cand = m.group(1)
        if cand.split("/")[0] not in NOT_IDS:
            return cand
    return None


def shoot(chrome: str, url: str, out_png: Path, *, dark: bool, profile: Path) -> bool:
    cmd = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--user-data-dir={profile}",
        f"--window-size={WIDTH},{HEIGHT}",
        "--virtual-time-budget=4000",
        # Blink: 0 — dark, 1 — light; тема веба следует prefers-color-scheme
        f"--blink-settings=preferredColorScheme={0 if dark else 1}",
        f"--screenshot={out_png}",
        url,
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=CHROME_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return False
    return out_png.exists()


def to_jpeg(png: Path, jpg: Path) -> Path:
    if shutil.which("sips"):
        subprocess.run(
            [
                "sips",
                "-s",
                "format",
                "jpeg",
                "-s",
                "formatOptions",
                "82",
                str(png),
                "--out",
                str(jpg),
            ],
            capture_output=True,
            check=False,
        )
        if jpg.exists():
            return jpg
    dst = jpg.with_suffix(".png")
    shutil.copyfile(png, dst)
    return dst


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--base", default="http://127.0.0.1:8766", help="адрес живого веба")
    ap.add_argument("--slug", default="cod-doc", help="слаг проекта")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "as-built"))
    ap.add_argument("--pick", action="append", default=[], help="раздел=id для детального экрана")
    ap.add_argument("--only", default="", help="через запятую: снять только эти файлы")
    args = ap.parse_args()

    base = args.base.rstrip("/")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    picks = dict(p.split("=", 1) for p in args.pick)
    only = {s for s in args.only.split(",") if s}
    chrome = find_chrome()

    jobs: list[tuple[str, str, bool]] = []
    for name, path, section in SCREENS:
        sid = None
        if section:
            sid = picks.get(section) or first_id(base, args.slug, section)
            if not sid:
                print(f"skip {name}: в /{section} нет ссылки на объект")
                continue
        url = base + path.format(slug=args.slug, id=sid or "")
        jobs.append((name, url, False))
        if name in DARK:
            jobs.append((f"{name}-dark", url, True))

    done = 0
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "profile"
        for name, url, dark in jobs:
            if only and name not in only:
                continue
            status, _ = fetch(url)
            if status != 200:
                print(f"skip {name}: HTTP {status} {url}")
                continue
            png = Path(tmp) / f"{name}.png"
            if not shoot(chrome, url, png, dark=dark, profile=profile):
                print(f"fail {name}: Chrome не снял {url}")
                continue
            dst = to_jpeg(png, out / f"{name}.jpg")
            done += 1
            print(f"ok   {name} → {dst.name}")
    print(f"{done} экранов в {out}")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
