# tests/tests.py
from __future__ import annotations

import csv
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import List

import pytest

# Import units under test
from barber_crm import (
    Appointment,
    parse_appointments,
    build_histories,
    compute_due_candidates,
    State,
    load_opt_outs,
    _normalize_phone,  # internal helper, but worth testing
    find_most_recent_csv,
)

# ---------- Helpers ----------

SQUARE_HEADER = [
    "source",
    "location",
    "status",
    "created_at",
    "service",
    "appointment_start",
    "appointment_end",
    "customer_name",
    "customer_email",
    "customer_phone",
    "staff_name",
]

def write_csv(path: Path, rows: List[List[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(SQUARE_HEADER)
        w.writerows(rows)

def dt(s: str) -> datetime:
    # Our parser supports "%m-%d-%Y %I:%M:%S %p"
    return datetime.strptime(s, "%m-%d-%Y %I:%M:%S %p")

def mk_row(
    *,
    status="accepted",
    staff="Dylan Goodrich",
    name="Tyler Galdes",
    email="tgaldes@example.com",
    phone="+16502246665",
    start="09-01-2025 02:00:00 PM",
    end="09-01-2025 02:30:00 PM",
    created="08-31-2025 09:00:00 AM",
    service="Haircut",
    source="premises",
    location="Venice",
):
    return [
        source, location, status, created, service, start, end, name, email, phone, staff
    ]

def prepare_dir(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    # minimally required files for CLI runs (message + opt_outs/state created/used per test)
    (tmp_path / "message.txt").write_text("Hello from Dylan. Ready for your next cut?", encoding="utf-8")
    return tmp_path

# ---------- Unit-ish tests for core helpers ----------

def test_normalize_phone_variants():
    assert _normalize_phone("(650) 224-6665") == "+16502246665"
    assert _normalize_phone("+1 650 224 6665") == "+16502246665"
    assert _normalize_phone("6502246665") == "+16502246665"
    assert _normalize_phone("16502246665") == "+16502246665"

def test_parse_and_filter_by_barber_and_status(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_parse")
    csv1 = d / "a.csv"
    write_csv(csv1, [
        mk_row(status="accepted", staff="Dylan Goodrich", phone="+15550000001"),
        mk_row(status="canceled", staff="Dylan Goodrich", phone="+15550000002"),  # should be ignored
        mk_row(status="accepted", staff="Other Barber",  phone="+15550000003"),  # other barber
    ])
    appts = parse_appointments(csv1, target_barber="Dylan Goodrich")
    phones = {a.customer_phone for a in appts}
    assert phones == {"+15550000001"}  # only accepted + target barber

# ---------- Due rule tests (3+ visits, 80% of average interval) ----------

def test_due_requires_three_visits_and_80pct(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_due_80pct")
    csv1 = d / "visits.csv"

    # Visits at: Day 0, Day -50, Day -100 (consistent 50-day interval)
    now = datetime(2025, 10, 4, 12, 0, 0)
    v0 = now - timedelta(days=0)     # last visit is "today" -> not due
    v1 = now - timedelta(days=50)
    v2 = now - timedelta(days=100)

    rows = [
        mk_row(phone="+15550000001", start=v0.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000001", start=v1.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000001", start=v2.strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    write_csv(csv1, rows)

    appts = parse_appointments(csv1, "Dylan Goodrich")
    histories = build_histories(appts)
    state = State(last_message_at={})
    opt_outs = set()

    # With last visit today, elapsed=0 < 0.8*50 => NOT due
    cand = compute_due_candidates(histories, state, opt_outs, now=now)
    assert len(cand) == 0

    # Advance time to day 41 (80% of 50 = 40). At day 41, elapsed since v0 is 41 -> due
    cand = compute_due_candidates(histories, state, opt_outs, now=now + timedelta(days=41))
    assert {c.phone for c in cand} == {"+15550000001"}

def test_not_due_with_only_two_visits(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_two_visits")
    csv1 = d / "visits.csv"

    now = datetime(2025, 10, 4, 12, 0, 0)
    v0 = now - timedelta(days=60)
    v1 = now - timedelta(days=120)
    rows = [
        mk_row(phone="+15550000002", start=v0.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000002", start=v1.strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    write_csv(csv1, rows)

    appts = parse_appointments(csv1, "Dylan Goodrich")
    histories = build_histories(appts)
    state = State(last_message_at={})
    opt_outs = set()

    cand = compute_due_candidates(histories, state, opt_outs, now=now)
    assert len(cand) == 0  # fewer than 3 visits -> never due

def test_already_messaged_without_new_booking_is_filtered(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_last_msg")
    csv1 = d / "visits.csv"

    now = datetime(2025, 10, 4, 12, 0, 0)
    # three visits 50 days apart, last one 41 days ago (so due)
    v0 = now - timedelta(days=41)
    v1 = now - timedelta(days=91)
    v2 = now - timedelta(days=141)
    rows = [
        mk_row(phone="+15550000003", start=v0.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000003", start=v1.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000003", start=v2.strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    write_csv(csv1, rows)

    appts = parse_appointments(csv1, "Dylan Goodrich")
    histories = build_histories(appts)

    # We messaged them AFTER the last visit -> they haven't booked since -> should be filtered out
    state = State(last_message_at={"+15550000003": (v0 + timedelta(hours=1)).isoformat()})
    opt_outs = set()

    cand = compute_due_candidates(histories, state, opt_outs, now=now)
    assert len(cand) == 0

def test_opt_out_filtered(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_opt_out")
    csv1 = d / "visits.csv"

    now = datetime(2025, 10, 4, 12, 0, 0)
    v0 = now - timedelta(days=41)
    v1 = now - timedelta(days=91)
    v2 = now - timedelta(days=141)
    phone = "+15550000004"

    rows = [
        mk_row(phone=phone, start=v0.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone=phone, start=v1.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone=phone, start=v2.strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    write_csv(csv1, rows)

    appts = parse_appointments(csv1, "Dylan Goodrich")
    histories = build_histories(appts)
    state = State(last_message_at={})
    # write opt-outs file and load it
    (d / "opt_outs.txt").write_text(f"{phone}\n", encoding="utf-8")
    opt_outs = load_opt_outs(d / "opt_outs.txt")

    cand = compute_due_candidates(histories, state, opt_outs, now=now)
    assert len(cand) == 0  # opted out -> no candidate

def test_only_accepted_appointments_count_toward_history(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_status")
    csv1 = d / "visits.csv"

    now = datetime(2025, 10, 4, 12, 0, 0)
    # two accepted, one canceled (should not be parsed into history at all)
    rows = [
        mk_row(phone="+15550000005", status="accepted", start=(now - timedelta(days=41)).strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000005", status="accepted", start=(now - timedelta(days=91)).strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000005", status="canceled", start=(now - timedelta(days=141)).strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    write_csv(csv1, rows)

    appts = parse_appointments(csv1, "Dylan Goodrich")
    histories = build_histories(appts)
    # With only 2 accepted in history, not enough for due rule
    state = State(last_message_at={})
    opt_outs = set()
    cand = compute_due_candidates(histories, state, opt_outs, now=now)
    assert len(cand) == 0

def test_filter_specific_barber(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_barber")
    csv1 = d / "visits.csv"

    now = datetime(2025, 10, 4, 12, 0, 0)
    # Three visits for Dylan; Three for Other Barber
    rows_dylan = [
        mk_row(staff="Dylan Goodrich", phone="+15550000006", start=(now - timedelta(days=41)).strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(staff="Dylan Goodrich", phone="+15550000006", start=(now - timedelta(days=91)).strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(staff="Dylan Goodrich", phone="+15550000006", start=(now - timedelta(days=141)).strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    rows_other = [
        mk_row(staff="Other Barber", phone="+15550000006", start=(now - timedelta(days=41)).strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(staff="Other Barber", phone="+15550000006", start=(now - timedelta(days=91)).strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(staff="Other Barber", phone="+15550000006", start=(now - timedelta(days=141)).strftime("%m-%d-%Y %I:%M:%S %p")),
    ]

    # Write both sets into the SAME file once (no overwrite on second pass)
    write_csv(csv1, rows_dylan + rows_other)

    # Parse only Dylan's accepted
    appts = parse_appointments(csv1, "Dylan Goodrich")
    assert all(a.barber_name == "Dylan Goodrich" for a in appts)
    histories = build_histories(appts)
    assert len(histories) == 1  # only Dylan's customer bucketed

def test_find_most_recent_csv(tmp_path: Path):
    d = prepare_dir(tmp_path / "case_recent")
    # Two CSVs with different mtimes
    csv_old = d / "old.csv"
    csv_new = d / "newer.csv"
    write_csv(csv_old, [mk_row(phone="+15550000007")])
    write_csv(csv_new, [mk_row(phone="+15550000008")])
    os.utime(csv_old, (1, 1))
    os.utime(csv_new, (2, 2))
    found = find_most_recent_csv(d)
    assert found.name == "newer.csv"

# ---------- “Integration-ish” end-to-end of deciding exactly one candidate ----------

def test_end_to_end_one_candidate(tmp_path: Path, monkeypatch):
    """
    This test runs the core data path end-to-end up to the candidate decision.
    We don’t call the interactive CLI; instead we check that the computed candidates
    include exactly one person under the rule.
    """
    d = prepare_dir(tmp_path / "case_e2e_one")
    csv1 = d / "visits.csv"

    now = datetime(2025, 10, 4, 12, 0, 0)
    # Person A: exactly due
    a0 = now - timedelta(days=41)
    a1 = now - timedelta(days=91)
    a2 = now - timedelta(days=141)
    # Person B: not due (last visit too recent)
    b0 = now - timedelta(days=10)
    b1 = now - timedelta(days=60)
    b2 = now - timedelta(days=110)

    rows = [
        mk_row(phone="+15550000011", start=a0.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000011", start=a1.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000011", start=a2.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000012", start=b0.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000012", start=b1.strftime("%m-%d-%Y %I:%M:%S %p")),
        mk_row(phone="+15550000012", start=b2.strftime("%m-%d-%Y %I:%M:%S %p")),
    ]
    write_csv(csv1, rows)

    appts = parse_appointments(csv1, "Dylan Goodrich")
    histories = build_histories(appts)
    state = State(last_message_at={})
    opt_outs = set()

    cand = compute_due_candidates(histories, state, opt_outs, now=now)
    phones = [c.phone for c in cand]
    assert phones == ["+15550000011"]
