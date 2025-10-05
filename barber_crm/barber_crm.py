#!/usr/bin/env python3
from __future__ import annotations
import pdb
import argparse
import csv
import json
import os
import sys
import time
import logging

# module-level logger
logger = logging.getLogger(__name__)
# add custom TRACE level for very verbose logging (-vvv)
TRACE_LEVEL_NUM = 5
logging.addLevelName(TRACE_LEVEL_NUM, "TRACE")
def trace(self, message, *args, stacklevel: int = 1, **kwargs):
    """Log 'message' at TRACE level, reporting caller's source line."""
    if self.isEnabledFor(TRACE_LEVEL_NUM):
        # adjust stacklevel to account for this wrapper
        kwargs['stacklevel'] = stacklevel + 1
        self._log(TRACE_LEVEL_NUM, message, args, **kwargs)
logging.Logger.trace = trace  # type: ignore
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Iterable, Protocol

# -----------------------
# Domain models & parsing
# -----------------------

APPT_TIME_FORMATS = [
    # Square-like examples (based on your sample lines via `grep`)
    "%m-%d-%Y %I:%M:%S %p",  # e.g., 10-03-2025 02:00:00 PM
    "%Y-%m-%d %H:%M:%S",     # fallback ISO-ish
    "%Y-%m-%dT%H:%M:%S",     # fallback ISO T
]

@dataclass(frozen=True)
class Appointment:
    source: str
    location: str
    status: str
    created_at: Optional[datetime]
    service_name: Optional[str]
    appointment_start: Optional[datetime]
    appointment_end: Optional[datetime]
    customer_name: Optional[str]
    customer_email: Optional[str]
    customer_phone: Optional[str]
    barber_name: Optional[str]
    raw_row: Dict[str, str]

def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s or not s.strip():
        return None
    s = s.strip()
    for fmt in APPT_TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    # last resort: try fromisoformat (may need cleanup)
    try:
        return datetime.fromisoformat(s.replace("Z", ""))
    except Exception:
        return None

def _normalize_phone(phone: Optional[str]) -> Optional[str]:
    if not phone:
        return None
    # Normalize to E.164-ish: keep leading + and digits only
    p = phone.strip()
    if p.startswith("+"):
        digits = "+" + "".join(ch for ch in p[1:] if ch.isdigit())
    else:
        digits = "".join(ch for ch in p if ch.isdigit())
        if digits and not digits.startswith("+") and len(digits) == 11 and digits.startswith("1"):
            digits = "+" + digits
        elif digits and not digits.startswith("+") and len(digits) == 10:
            digits = "+1" + digits
    return digits or None

# Heuristic mapping for common Square export headers (names vary across exports).
# We’ll attempt to discover columns by a few known aliases and fall back to index if needed.
HEADER_ALIASES = {
    "status": ["status", "appointment_status"],
    "start": ["appointment_start", "start_time", "start", "start at"],
    "end": ["appointment_end", "end_time", "end", "end at"],
    "created": ["created_at", "created", "booking_created_at"],
    "service": ["service", "service_name", "item"],
    "customer_name": ["customer_name", "name", "client_name"],
    "customer_email": ["customer_email", "email", "client_email"],
    "customer_phone": ["customer_phone", "phone", "client_phone"],
    "barber_name": ["staff_name", "barber", "barber_name", "provider", "staff"],
    "location": ["location", "store_location"],
    "source": ["source", "channel"],
}

def _match_header(fieldnames: List[str]) -> Dict[str, str]:
    lowered = {f.lower(): f for f in fieldnames}
    out = {}
    for key, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            if alias in lowered:
                out[key] = lowered[alias]
                break
    return out

def parse_appointments(csv_path: Path, target_barber: str) -> List[Appointment]:
    logger.debug("Parsing CSV %s for barber '%s'", csv_path, target_barber)
    appts: List[Appointment] = []
    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        sniffer = csv.Sniffer()
        sample = f.read(4096)
        f.seek(0)
        dialect = sniffer.sniff(sample) if sample else csv.excel
        reader = csv.DictReader(f, dialect=dialect)
        if not reader.fieldnames:
            raise ValueError(f"No header row detected in {csv_path}")
        header_map = _match_header(reader.fieldnames)
        logger.debug("Detected CSV header fields: %s", reader.fieldnames)
        logger.trace("Header mapping: %s", header_map)
        total_rows = 0

        # If some essential columns missing, we’ll still attempt to build rows using whatever we have.
        for row in reader:
            total_rows += 1
            status = (row.get(header_map.get("status", ""), "") or "").strip().lower()
            if status != "accepted":
                logger.trace("Skipping row %d: status '%s' not 'accepted'", total_rows, status)
                continue

            barber_name = (row.get(header_map.get("barber_name", ""), "") or "").strip()
            if barber_name.lower() != target_barber.strip().lower():
                logger.trace("Skipping row %d: barber '%s' does not match target", total_rows, barber_name)
                continue

            appt = Appointment(
                source=(row.get(header_map.get("source", ""), "") or "").strip(),
                location=(row.get(header_map.get("location", ""), "") or "").strip(),
                status=status,
                created_at=_parse_dt(row.get(header_map.get("created", ""), "")),
                service_name=(row.get(header_map.get("service", ""), "") or "").strip() or None,
                appointment_start=_parse_dt(row.get(header_map.get("start", ""), "")),
                appointment_end=_parse_dt(row.get(header_map.get("end", ""), "")),
                customer_name=(row.get(header_map.get("customer_name", ""), "") or "").strip() or None,
                customer_email=(row.get(header_map.get("customer_email", ""), "") or "").strip() or None,
                customer_phone=_normalize_phone(row.get(header_map.get("customer_phone", ""), "")),
                barber_name=barber_name or None,
                raw_row=row,
            )
            # Only consider rows that have a phone number
            if appt.customer_phone:
                appts.append(appt)
                logger.trace("Accepted appointment: %s", appt)
    logger.debug("Processed %d total rows, found %d matching appointments", total_rows, len(appts))
    return appts

# -----------------------
# State persistence
# -----------------------

OPTOUT_FILE = "opt_outs.txt"
MESSAGE_FILE_DEFAULT = "message.txt"
SENT_LOG_FILE = "sent_log.csv"

@dataclass
class State:
    # Map phone -> last_message_at (iso string)
    last_message_at: Dict[str, str]

    @staticmethod
    def load(path: Path) -> "State":
        if not path.exists():
            return State(last_message_at={})
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return State(last_message_at=data.get("last_message_at", {}))

    def save(self, path: Path) -> None:
        tmp = {"last_message_at": self.last_message_at}
        path.write_text(json.dumps(tmp, indent=2), encoding="utf-8")

def load_opt_outs(path: Path) -> set[str]:
    if not path.exists():
        return set()
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
    return { _normalize_phone(ln) for ln in lines if _normalize_phone(ln) }

def load_message_text(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"Message file not found: {path}")
    msg = path.read_text(encoding="utf-8").strip()
    if not msg:
        raise ValueError(f"Message file {path} is empty.")
    return msg

# -----------------------
# Business logic
# -----------------------

@dataclass
class CustomerHistory:
    phone: str
    name: Optional[str]
    email: Optional[str]
    visits: List[Appointment]  # sorted descending by appointment_start
    last_visit: Optional[datetime]
    last_created: Optional[datetime]

def build_histories(appts: List[Appointment]) -> Dict[str, CustomerHistory]:
    logger.debug("Building customer histories from %d appointments", len(appts))
    bucket: Dict[str, List[Appointment]] = {}
    for a in appts:
        if not a.customer_phone:
            continue
        bucket.setdefault(a.customer_phone, []).append(a)

    logger.trace("Grouped visits per customer: %s", {phone: len(rows) for phone, rows in bucket.items()})
    histories: Dict[str, CustomerHistory] = {}
    for phone, rows in bucket.items():
        rows_sorted = sorted(
            rows,
            key=lambda r: (r.appointment_start or datetime.min),
            reverse=True
        )
        last = rows_sorted[0] if rows_sorted else None
        histories[phone] = CustomerHistory(
            phone=phone,
            name=last.customer_name if last else None,
            email=last.customer_email if last else None,
            visits=rows_sorted,
            last_visit=rows_sorted[0].appointment_start if rows_sorted and rows_sorted[0].appointment_start else None,
            last_created=rows_sorted[0].created_at if rows_sorted and rows_sorted[0].created_at else None,
        )
    logger.debug("Built %d customer histories", len(histories))
    logger.trace("Customer histories detail: %s", histories)
    return histories

@dataclass
class Candidate:
    phone: str
    name: Optional[str]
    email: Optional[str]
    last_visit: Optional[datetime]
    last_messaged_at: Optional[datetime]
    reason: str

def _iso_to_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None
def _average_interval(visits: List[Appointment]) -> Optional[timedelta]:
    """
    Given visits sorted DESC by appointment_start, compute the average gap
    (timedelta) between consecutive visits. Requires at least 3 visits to be meaningful.
    Returns None if fewer than 3 usable timestamps.
    """
    # collect datetimes for visits that have appointment_start
    times = [v.appointment_start for v in visits if v.appointment_start]
    if len(times) < 3:
        return None
    # visits are DESC; compute gaps between consecutive items
    gaps: List[timedelta] = []
    for i in range(len(times) - 1):
        newer = times[i]
        older = times[i + 1]
        gaps.append(newer - older)
    if not gaps:
        return None
    # arithmetic mean
    avg = sum((g.total_seconds() for g in gaps), 0.0) / len(gaps)
    return timedelta(seconds=avg)

def compute_due_candidates(
    histories: Dict[str, CustomerHistory],
    state: State,
    opt_outs: set[str],
    now: Optional[datetime] = None,
) -> List[Candidate]:
    """
    Rules:
      - Exclude if phone in opt_outs.
      - Require >= 3 accepted visits in history.
      - Compute average interval between consecutive visits; due when:
            (now - last_visit) >= 0.8 * average_interval
      - If previously messaged, only re-message if they have booked since that message
        (i.e., last_visit > last_messaged_at).
    """
    now = now or datetime.now()
    logger.debug("Computing due candidates at %s", now.isoformat())
    logger.debug("Customer histories count: %d, opt-outs count: %d", len(histories), len(opt_outs))
    out: List[Candidate] = []

    for phone, hist in histories.items():
        logger.trace("Evaluating customer %s: %s", phone, hist)
        if phone in opt_outs:
            logger.trace("Skipping %s: opted out", phone)
            continue
        if not hist.last_visit or len([v for v in hist.visits if v.appointment_start]) < 3:
            logger.trace("Skipping %s: insufficient visit history (%d visits)", phone, len(hist.visits))
            continue

        last_visit = hist.last_visit
        avg_gap = _average_interval(hist.visits)
        if not avg_gap:
            logger.trace("Skipping %s: unable to compute average gap", phone)
            continue

        threshold = avg_gap * 0.8
        if (now - last_visit) < threshold:
            logger.trace(
                "Skipping %s: not yet due (%s since last visit < threshold %s)",
                phone, now - last_visit, threshold
            )
            continue

        last_msg_dt = _iso_to_dt(state.last_message_at.get(phone))
        if last_msg_dt and (last_visit <= last_msg_dt):
            logger.trace(
                "Skipping %s: already messaged at %s and no new visit", phone, last_msg_dt
            )
            continue

        reason_parts = [
            f"Last visit: {last_visit.strftime('%Y-%m-%d %H:%M')}",
            f"Avg gap: ~{int(avg_gap.total_seconds() // 86400)} days",
            f"80% threshold: ~{int(threshold.total_seconds() // 86400)} days",
            f"Elapsed since last: ~{int((now - last_visit).total_seconds() // 86400)} days",
        ]
        if last_msg_dt:
            reason_parts.append(f"Last messaged: {last_msg_dt.strftime('%Y-%m-%d %H:%M')}")
            reason_parts.append("Booked since last message: YES" if last_visit > last_msg_dt else "NO")

        reason = " | ".join(reason_parts)
        out.append(
            Candidate(
                phone=phone,
                name=hist.name,
                email=hist.email,
                last_visit=last_visit,
                last_messaged_at=last_msg_dt,
                reason=reason,
            )
        )
        logger.debug("Adding due candidate %s: %s", phone, reason)

    # Oldest last_visit first (most overdue)
    logger.debug("Found %d due candidates", len(out))
    out.sort(key=lambda c: c.last_visit or datetime.min)
    return out

# -----------------------
# SMS sending (DI-friendly)
# -----------------------

class SMSProvider(Protocol):
    def send(self, to_number: str, body: str) -> Tuple[bool, Optional[str]]:
        """
        Returns (success, provider_message_id_or_error).
        """

class ConsoleSMSProvider:
    """Testing stub: prints to stdout, never actually sends."""
    def __init__(self, from_number: Optional[str] = None):
        self.from_number = from_number

    def send(self, to_number: str, body: str) -> Tuple[bool, Optional[str]]:
        logger.info("[DRY SEND] To: %s\n%s\n", to_number, body)
        # Simulate a provider message id
        return True, f"console-{int(time.time())}"

class TwilioSMSProvider:
    def __init__(self, from_number: str):
        # Lazy import to keep module importable w/o Twilio installed
        try:
            from twilio.rest import Client  # type: ignore
        except Exception as e:
            raise RuntimeError("Twilio library not installed. `pip install twilio`") from e
        self._Client = Client
        self.from_number = from_number

        # Credentials from env
        sid = os.environ.get("TWILIO_ACCOUNT_SID")
        token = os.environ.get("TWILIO_AUTH_TOKEN")
        if not sid or not token:
            raise RuntimeError("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set in environment.")
        self.client = self._Client(sid, token)

    def send(self, to_number: str, body: str) -> Tuple[bool, Optional[str]]:
        try:
            msg = self.client.messages.create(
                to=to_number,
                from_=self.from_number,
                body=body
            )
            return True, getattr(msg, "sid", None)
        except Exception as e:
            return False, str(e)

def build_provider(kind: str, from_number: Optional[str]) -> SMSProvider:
    kind = kind.lower().strip()
    if kind == "console":
        return ConsoleSMSProvider(from_number=from_number)
    elif kind == "twilio":
        if not from_number:
            raise RuntimeError("--from-number is required for provider=twilio")
        return TwilioSMSProvider(from_number=from_number)
    else:
        raise RuntimeError(f"Unknown provider: {kind}")

# -----------------------
# Utilities
# -----------------------

def find_most_recent_csv(csv_dir: Path) -> Path:
    candidates = sorted(csv_dir.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise FileNotFoundError(f"No CSV files found in {csv_dir}")
    return candidates[0]

def append_sent_log(path: Path, ts: datetime, phone: str, name: str | None, message_id: str | None) -> None:
    exists = path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["sent_at_iso", "phone", "name", "provider_message_id"])
        w.writerow([ts.isoformat(), phone, name or "", message_id or ""])

def load_sent_log_map(path: Path) -> Dict[str, str]:
    """
    Read the sent_log CSV and return a map of phone -> most recent sent_at_iso.
    """
    if not path.exists():
        return {}
    last: Dict[str, str] = {}
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            phone = _normalize_phone(row.get("phone", "") or "")
            sent_at = row.get("sent_at_iso")
            if not phone or not sent_at:
                continue
            prev = last.get(phone)
            if not prev or sent_at > prev:
                last[phone] = sent_at
    return last

# -----------------------
# CLI / main flow
# -----------------------

def prompt_yes_no(prompt: str) -> bool:
    try:
        ans = input(f"{prompt} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Minimal CRM: find due customers and send SMS reminders."
    )
    parser.add_argument("--csv-dir", required=True, help="Directory containing Square CSV exports and message.txt")
    parser.add_argument("--barber", required=True, help="Exact name of the barber to filter on (e.g., 'Dylan Goodrich')")
    parser.add_argument("--cadence-days", type=int, default=30, help="Days since last visit to consider someone due")
    parser.add_argument("--max-messages", type=int, default=5, help="Maximum messages to send this run")
    parser.add_argument("--provider", choices=["console", "twilio"], default="console", help="SMS provider to use")
    parser.add_argument("--from-number", help="From phone number (E.164). Required for Twilio.")
    parser.add_argument("--message-file", help="Message file name (default: message.txt in csv-dir)")
    parser.add_argument("--optout-file", help="Override opt-out filename (default: opt_outs.txt)")
    parser.add_argument("--sent-log-file", help="Override sent log filename (default: sent_log.csv)")
    parser.add_argument("-v", "--verbose", action="count", default=0,
                        help="Increase verbosity (use -v, -vv, -vvv)")
    args = parser.parse_args(argv)

    # Configure logging based on verbosity level (supports -v, -vv, -vvv)
    level_map = {
        0: logging.WARNING,
        1: logging.INFO,
        2: logging.DEBUG,
        3: TRACE_LEVEL_NUM,
    }
    log_level = level_map.get(min(args.verbose, 3))
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(filename)s:%(lineno)d: %(message)s"
    )
    logger.trace("Parsed arguments: %s", args)

    csv_dir = Path(args.csv_dir).expanduser().resolve()
    optout_path = csv_dir / (args.optout_file or OPTOUT_FILE)
    sent_log_path = csv_dir / (args.sent_log_file or SENT_LOG_FILE)
    message_path = csv_dir / (args.message_file or MESSAGE_FILE_DEFAULT)

    # Load data
    try:
        latest_csv = find_most_recent_csv(csv_dir)
    except Exception as e:
        logger.error("%s", e)
        return 2

    try:
        appts = parse_appointments(latest_csv, args.barber)
    except Exception as e:
        logger.error("Parsing CSV %s failed: %s", latest_csv.name, e)
        return 3

    histories = build_histories(appts)
    opt_outs = load_opt_outs(optout_path)
    # derive last_message_at mapping from sent_log, eliminating separate state file
    state = State(last_message_at=load_sent_log_map(sent_log_path))
    try:
        message_text = load_message_text(message_path)
    except Exception as e:
        logger.error("Loading message failed: %s", e)
        return 4

    # Compute candidates
    candidates = compute_due_candidates(
        histories=histories,
        state=state,
        opt_outs=opt_outs,
    )

    if not candidates:
        logger.info("No customers are currently due based on the rules.")
        return 0

    provider = build_provider(args.provider, args.from_number)

    sent_count = 0
    now = datetime.now()

    logger.info("Most recent CSV: %s", latest_csv.name)
    logger.info("Barber: %s", args.barber)
    logger.info("Opt-outs loaded: %d", len(opt_outs))
    logger.info("Candidates found: %d", len(candidates))

    for cand in candidates:
        if sent_count >= args.max_messages:
            break

        # Display rationale for human approval
        logger.info("------------------------------------------------------------")
        logger.info("Name:  %s", cand.name or "(unknown)")
        logger.info("Phone: %s", cand.phone)
        if cand.email:
            logger.info("Email: %s", cand.email)
        logger.info("Why:   %s", cand.reason)
        logger.info("Message preview:")
        logger.info("------------------------------------------------------------")
        logger.info("%s", message_text)
        logger.info("------------------------------------------------------------")

        if not prompt_yes_no("Send this text?"):
            continue

        success, info = provider.send(cand.phone, message_text)
        if success:
            sent_count += 1
            state.last_message_at[cand.phone] = now.isoformat()
            append_sent_log(sent_log_path, now, cand.phone, cand.name, info)
            logger.info("✅ Sent to %s (msg id: %s)", cand.phone, info)
        else:
            logger.error("❌ Failed to send to %s: %s", cand.phone, info)

    logger.info(
        "Done. Sent %d message(s). Log at %s.",
        sent_count, sent_log_path.name,
    )
    return 0

if __name__ == "__main__":
    sys.exit(main())
