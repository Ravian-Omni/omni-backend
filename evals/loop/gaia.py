"""The GAIA part of the loop evaluation: fetch a fixed slice of the validation split and grade answers the way GAIA does.

The dataset is gated and its authors ask that questions not be republished, so everything fetched is cached outside the
repository and no question, answer or attachment is ever written into it. See orchestrator/LOOP_REVIEW.md, section 5.3.
"""

import json
import os
import random
import re
import string
from pathlib import Path

import httpx
import pandas as pd

from evals.loop.schema import Task

BASE_URL = "https://huggingface.co/datasets/gaia-benchmark/GAIA/resolve/main"
SPLIT_DIR = "2023/validation"
METADATA_JSONL = f"{SPLIT_DIR}/metadata.jsonl"
METADATA_PARQUET = f"{SPLIT_DIR}/metadata.parquet"
CACHE_DIR = "~/.cache/daxagent-evals/gaia"

TIERS = ("easy", "hard", "complex")  # GAIA levels 1, 2 and 3
ATTACHMENT_TYPES = {"csv", "xlsx", "xls", "json", "jsonl", "txt", "md", "pdf", "docx"}
# Matched at the start of a word, so "division" and "revision" are not taken for "vision".
MEDIA_TOOLS = re.compile(r"\b(image|picture|vision|ocr|audio|speech|video|youtube)", re.I)
WEB_TOOLS = re.compile(r"browser|search engine|web search", re.I)
FIELDS = {"task_id", "Question", "Level", "Final answer", "file_name", "Annotator Metadata"}


def download(path: str, dest: Path, token: str | None) -> None:
    """Fetch one dataset file into the cache; a half-written file never counts as cached."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    # httpx drops the Authorization header when the redirect leaves huggingface.co for the file store.
    response = httpx.get(f"{BASE_URL}/{path}", headers=headers, follow_redirects=True, timeout=120)
    if response.status_code in (401, 403):
        raise RuntimeError(f"Hugging Face refused {path} ({response.status_code}). Sign in, accept the dataset's terms at "
                           "https://huggingface.co/datasets/gaia-benchmark/GAIA, then set HF_TOKEN to a token of that account.")
    if response.status_code == 404:
        raise FileNotFoundError(f"The GAIA dataset has no file at {BASE_URL}/{path}")
    response.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(response.content)
    part.replace(dest)


def _fetch(path: str, cache: Path, token: str | None) -> Path:
    dest = cache / path
    if not dest.exists():
        download(path, dest, token)
    return dest


def _metadata_file(cache: Path, token: str | None) -> Path:
    """The split's metadata: parquet on the hub (checked 2026-12-29: the folder holds no metadata.jsonl), jsonl accepted too."""
    for path in (METADATA_PARQUET, METADATA_JSONL):
        if (cache / path).exists():
            return cache / path
    try:
        return _fetch(METADATA_PARQUET, cache, token)
    except FileNotFoundError:
        pass
    try:
        return _fetch(METADATA_JSONL, cache, token)
    except FileNotFoundError:
        raise RuntimeError(f"GAIA's layout has changed: neither {METADATA_PARQUET} nor {METADATA_JSONL} exists under {BASE_URL}") from None


def _read_metadata(file: Path) -> list[dict]:
    if file.suffix == ".parquet":
        try:
            rows = pd.read_parquet(file).to_dict("records")
        except ImportError as e:
            raise RuntimeError(f"Cannot read {file}: pandas has no parquet reader here. Install pyarrow, "
                               f"or put a metadata.jsonl beside it. ({e})") from e
    else:
        rows = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows or any(FIELDS - row.keys() for row in rows):
        raise RuntimeError(f"Unexpected layout in {file}: every row needs {', '.join(sorted(FIELDS))}")
    return rows


def _tools(row: dict) -> str:
    return str((row["Annotator Metadata"] or {}).get("Tools") or "")


def _usable(row: dict) -> bool:
    name = row["file_name"]
    return not MEDIA_TOOLS.search(_tools(row)) and (not name or Path(name).suffix.lower().lstrip(".") in ATTACHMENT_TYPES)


def select(rows: list[dict], per_level: tuple[int, int, int] = (6, 6, 3), seed: int = 7) -> list[dict]:
    """The selection rule: text-only questions, a seeded sample per level, and two level-2 picks with a file when there are two."""
    rng = random.Random(seed)
    picked = []
    for level, count in enumerate(per_level, start=1):
        pool = sorted((r for r in rows if int(r["Level"]) == level and _usable(r)), key=lambda r: r["task_id"])
        attached = [r for r in pool if r["file_name"]]
        first = rng.sample(attached, min(2, count, len(attached))) if level == 2 else []
        rest = [r for r in pool if r not in first]
        picked += sorted(first + rng.sample(rest, min(count - len(first), len(rest))), key=lambda r: r["task_id"])
    return picked


def _task(row: dict, cache: Path, token: str | None) -> Task:
    name = row["file_name"]
    files = [str(_fetch(f"{SPLIT_DIR}/{Path(name).name}", cache, token).resolve())] if name else []
    return Task(id=row["task_id"], tier=TIERS[int(row["Level"]) - 1], source="gaia", request=row["Question"], files=files,
                expected=str(row["Final answer"]), needs=["obscura"] if WEB_TOOLS.search(_tools(row)) else [])


def load_tasks(per_level: tuple[int, int, int] = (6, 6, 3), seed: int = 7, cache_dir: str | os.PathLike | None = None,
               token: str | None = None) -> list[Task]:
    """The GAIA tasks to run, downloading what the cache lacks; a complete cache needs neither network nor token."""
    cache = Path(cache_dir or CACHE_DIR).expanduser()
    token = token or os.environ.get("HF_TOKEN")
    rows = _read_metadata(_metadata_file(cache, token))
    return [_task(row, cache, token) for row in select(rows, per_level, seed)]


def final_answer(text: str) -> str:
    """The answer a summary ends on: what follows the last "FINAL ANSWER:", first line only."""
    parts = re.split(r"final answer:", text, flags=re.I)
    lines = parts[-1].strip().splitlines() if len(parts) > 1 else []
    return lines[0].strip("*_` \t") if lines else ""  # a summary may put the line in bold or code


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _plain(text: str, keep_punct: bool = False) -> str:
    text = re.sub(r"\s", "", text).lower()
    return text if keep_punct else text.translate(str.maketrans("", "", string.punctuation))


def _matches(answer: str, expected: str, in_list: bool = False) -> bool:
    """One value against one expected value, as numbers when the expected one is a number. GAIA's scorer keeps the
    punctuation of a list's elements and drops it from a single string."""
    number = _number(expected)
    if number is None:
        return _plain(answer, in_list) == _plain(expected, in_list)
    return _number(re.sub(r"[$%,]", "", answer)) == number


def score(answer: str, expected: str) -> bool:
    """GAIA's near-exact match (the leaderboard's scorer.py): a number, a list compared element by element, or a string
    without case, spaces or punctuation."""
    if _number(expected) is None and re.search(r"[,;]", expected):
        got, want = re.split(r"[,;]", answer), re.split(r"[,;]", expected)
        return len(got) == len(want) and all(_matches(g, w, True) for g, w in zip(got, want))
    return _matches(answer, expected)
