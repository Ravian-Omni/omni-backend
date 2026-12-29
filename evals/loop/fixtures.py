"""The data files the file tasks attach, made from a fixed seed, and each task's right answer computed from the same rows."""

import csv
import io
import json
import random
from collections import Counter
from pathlib import Path

DIR = Path(__file__).resolve().parent / "fixtures"
SEED = 7
REVENUE = str(DIR / "e2_companies.csv")
CONTACTS = str(DIR / "e3_contacts.json")
INDUSTRIES = str(DIR / "h5_accounts.csv")
CITIES = ("Austin", "Dallas", "Denver", "Houston", "Phoenix", "Tulsa")


def revenue_rows() -> list[dict]:
    rng = random.Random(SEED)
    return [{"company": f"Company {i:03d}", "city": rng.choice(CITIES), "revenue": rng.randrange(5, 4000) * 1000 + 500} for i in range(1, 201)]


def contact_rows() -> list[dict]:
    rng = random.Random(SEED + 1)
    return [{"name": f"Contact {i:02d}", "email": f"contact{i:02d}@example.com", "city": rng.choice(CITIES)} for i in range(1, 38)]


def industry_rows() -> list[dict]:
    rng = random.Random(SEED + 2)
    industries = ("Healthcare", "Construction", "Retail", "Manufacturing", "Logistics")
    return [{"account": f"Account {i:03d}", "industry": rng.choice(industries), "employees": rng.randrange(5, 500)} for i in range(1, 121)]


def over_a_million() -> int:
    """E2's answer; no revenue is exactly 1,000,000, so "above" cannot be read two ways."""
    return sum(r["revenue"] > 1_000_000 for r in revenue_rows())


def industry_counts() -> dict[str, int]:
    return dict(sorted(Counter(r["industry"] for r in industry_rows()).items()))


def _csv(rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def write() -> None:
    """Write the three files; the same bytes every time."""
    DIR.mkdir(exist_ok=True)
    for path, text in ((REVENUE, _csv(revenue_rows())), (CONTACTS, json.dumps(contact_rows(), indent=2) + "\n"), (INDUSTRIES, _csv(industry_rows()))):
        Path(path).write_bytes(text.encode())


if __name__ == "__main__":
    write()
