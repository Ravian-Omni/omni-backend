import asyncio
import json
from pathlib import Path

import httpx
import pytest

from evals.loop import gaia, planner_cases
from src.database import current_truths
from tests.unit.test_leads import temp_db  # noqa: F401 - the temp_db fixture


def row(task_id, level=1, tools="1. calculator", file_name="", answer="42"):
    return {"task_id": task_id, "Question": f"Made-up question {task_id}", "Level": level, "Final answer": answer,
            "file_name": file_name, "Annotator Metadata": {"Tools": tools}}


def ids(rows):
    return [r["task_id"] for r in rows]


def test_a_question_that_needs_to_see_or_hear_something_is_dropped():
    tools = ["Image recognition", "a picture viewer", "Computer vision", "OCR", "audio player", "speech to text", "Videos", "YouTube"]
    rows = [row(f"media-{i}", tools=t) for i, t in enumerate(tools)] + [row("keep", tools="long division, a revision log")]
    assert ids(gaia.select(rows, (20, 0, 0))) == ["keep"]


def test_a_question_with_an_attachment_we_cannot_read_is_dropped():
    kept = [row(f"ok-{ext}", file_name=f"a.{ext}") for ext in ["csv", "XLSX", "xls", "json", "jsonl", "txt", "md", "pdf", "docx"]]
    dropped = [row(f"no-{ext}", file_name=f"a.{ext}") for ext in ["png", "mp3", "zip", "pptx", "py"]]
    assert sorted(ids(gaia.select(kept + dropped, (20, 0, 0)))) == sorted(ids(kept))


def test_each_level_gets_its_own_count_and_the_same_seed_gives_the_same_picks():
    rows = [row(f"L{level}-{i:02d}", level=level) for level in (1, 2, 3) for i in range(20)]
    picks = gaia.select(rows)
    assert [r["Level"] for r in picks] == [1] * 6 + [2] * 6 + [3] * 3
    assert ids(gaia.select(rows[::-1])) == ids(picks)
    assert ids(gaia.select(rows, seed=8)) != ids(picks)


def test_two_level_two_picks_have_an_attachment_when_that_many_exist():
    plain = [row(f"plain-{i:02d}", level=2) for i in range(40)]
    attached = [row(f"file-{i}", level=2, file_name=f"{i}.csv") for i in range(3)]
    for seed in range(20):
        picks = gaia.select(plain + attached, (0, 6, 0), seed)
        assert len(picks) == 6 and len(set(ids(picks))) == 6
        assert sum(bool(r["file_name"]) for r in picks) >= 2
    assert "file-0" in ids(gaia.select(plain + attached[:1], (0, 6, 0)))


def write_cache(cache, rows):
    split = cache / gaia.SPLIT_DIR
    split.mkdir(parents=True)
    (split / "metadata.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    for r in rows:
        if r.get("file_name"):
            (split / r["file_name"]).write_text("a,b\n1,2\n")


def test_a_complete_cache_is_read_without_downloading_anything(tmp_path, monkeypatch):
    write_cache(tmp_path, [row("a", tools="A web browser", file_name="a.csv"), row("b", level=2, tools="Search engine"),
                           row("c", level=3, answer="red, blue")])
    calls = []
    monkeypatch.setattr(gaia, "download", lambda *args: calls.append(args))
    tasks = gaia.load_tasks(cache_dir=tmp_path)
    assert calls == []
    assert [(t.id, t.tier, t.source, t.needs) for t in tasks] == [
        ("a", "easy", "gaia", ["obscura"]), ("b", "hard", "gaia", ["obscura"]), ("c", "complex", "gaia", [])]
    assert tasks[0].files == [str((tmp_path / gaia.SPLIT_DIR / "a.csv").resolve())] and tasks[1].files == []
    assert tasks[0].request == "Made-up question a" and tasks[2].expected == "red, blue"


def test_what_the_cache_lacks_is_downloaded_once_with_the_token(tmp_path, monkeypatch):
    calls = []

    def fake(path, dest, token):
        calls.append((path, token))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if path == gaia.METADATA_PARQUET:  # the hub's own format, read back through the real parquet reader
            gaia.pd.DataFrame([row("a", file_name="a.txt")]).to_parquet(dest)
        else:
            dest.write_text("text")

    monkeypatch.setattr(gaia, "download", fake)
    monkeypatch.setenv("HF_TOKEN", "from-env")
    gaia.load_tasks(cache_dir=tmp_path)
    gaia.load_tasks(cache_dir=tmp_path)
    assert calls == [(gaia.METADATA_PARQUET, "from-env"), (f"{gaia.SPLIT_DIR}/a.txt", "from-env")]


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_download_says_what_to_do_and_caches_nothing(tmp_path, monkeypatch, status):
    seen = []

    def get(url, headers, **kwargs):
        seen.append((url, headers))
        return httpx.Response(status, request=httpx.Request("GET", url))

    monkeypatch.setattr(gaia.httpx, "get", get)
    with pytest.raises(RuntimeError, match="accept the dataset's terms.*set HF_TOKEN"):
        gaia.load_tasks(cache_dir=tmp_path, token="t0k")
    assert seen == [(f"{gaia.BASE_URL}/{gaia.METADATA_PARQUET}", {"Authorization": "Bearer t0k"})]
    assert not list(tmp_path.rglob("*.*"))


def test_a_layout_that_does_not_match_names_the_paths_tried(tmp_path, monkeypatch):
    monkeypatch.setattr(gaia.httpx, "get", lambda url, **kwargs: httpx.Response(404, request=httpx.Request("GET", url)))
    with pytest.raises(RuntimeError, match="metadata.parquet nor .*metadata.jsonl"):
        gaia.load_tasks(cache_dir=tmp_path)
    write_cache(tmp_path, [{"task_id": "a"}])
    with pytest.raises(RuntimeError, match="Unexpected layout in .*metadata.jsonl"):
        gaia.load_tasks(cache_dir=tmp_path)


def test_parquet_without_a_reader_fails_with_a_clear_message(tmp_path, monkeypatch):
    file = tmp_path / gaia.METADATA_PARQUET
    file.parent.mkdir(parents=True)
    file.write_bytes(b"PAR1")

    def no_engine(path):
        raise ImportError("no engine")

    monkeypatch.setattr(gaia.pd, "read_parquet", no_engine)
    with pytest.raises(RuntimeError, match="no parquet reader"):
        gaia.load_tasks(cache_dir=Path(tmp_path))


def test_the_final_answer_is_the_first_line_after_the_last_marker():
    assert gaia.final_answer("FINAL ANSWER: 1\nmore\nfinal Answer:  Paris  \nthanks") == "Paris"
    assert gaia.final_answer("Done.\nFINAL ANSWER:\n42") == "42"
    assert gaia.final_answer("The answer is 42") == ""
    assert gaia.final_answer("FINAL ANSWER:   ") == ""
    assert gaia.final_answer("**FINAL ANSWER: 42**") == "42"  # bold or code around the line is not part of the answer
    assert gaia.final_answer("**Final answer:** `Paris`") == "Paris"


def test_numbers_are_compared_as_numbers():
    assert gaia.score("$1,200", "1200")
    assert gaia.score("45%", "45")
    assert gaia.score("3.50", "3.5")
    assert not gaia.score("1201", "1200")
    assert not gaia.score("about 1200", "1200")
    assert not gaia.score("", "0")


def test_lists_are_compared_in_order_and_element_by_element():
    assert gaia.score("Red; 2.0, blue", "red, 2, Blue")
    assert gaia.score("$5, 10%", "5; 10")
    assert not gaia.score("blue, red", "red, blue")
    assert not gaia.score("red", "red, blue")
    assert not gaia.score("red, blue, green", "red, blue")
    assert not gaia.score("red, two", "red, 2")
    assert not gaia.score("a.b, c", "ab, c")  # GAIA's scorer keeps punctuation inside a list's elements


def test_strings_ignore_case_spaces_and_punctuation():
    assert gaia.score("  new-york  City. ", "New York city")
    assert gaia.score("a.b", "ab")
    assert not gaia.score("New York", "New York City")
    assert not gaia.score("", "Paris")


def test_the_eight_planner_cases_are_added_once(temp_db):  # noqa: F811
    async def scenario():
        added = await planner_cases.seed()
        return added, await planner_cases.seed(), await current_truths()

    added, again, truths = asyncio.run(scenario())
    assert len(added) == len(set(added)) == 8 and again == []
    stored = {t["request"]: t for t in truths}
    assert len(truths) == 8 and {t["author"] for t in truths} == {"loop-review"}
    assert stored["Find 20 HVAC companies in Denver and their owners"]["expected_agents"] == ["lead_finder", "buyer_finder"]
    assert stored["Book me a flight to Denver"]["expected_agents"] == []
