"""HotelOps: rate-limited, event-driven hotel operations controller."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
LOG = logging.getLogger("hotel")
CAPACITY = {"single": 1, "double": 2, "family": 3}
ORDINALS = {"ground": 1, "first": 1, "second": 2, "third": 3, "fourth": 4, "top": 4}
FLOOR_WORD = r"([1-4](?:st|nd|rd|th)?|ground|first|second|third|fourth|top)"
ACTIVE = {"staying", "checked_in", "checkedin", "occupied", "in_house", "inhouse"}
INACTIVE = {"cancelled", "canceled", "checked_out", "departed", "left", "no_show", "expired"}


def key(value):
    return "" if value is None else str(value).strip()


def truth(value):
    return value is True or value == 1 or str(value).lower() in {"true", "yes", "1"}


def minute(value):
    if isinstance(value, (int, float)) and 0 <= value <= 1440:
        return int(value)
    m = re.search(r"(?:^|[T\s])(\d{1,2}):(\d{2})(?:\s*([ap])\.?m\.?)?", str(value or ""), re.I)
    if not m:
        return None
    hour, mins = int(m[1]), int(m[2])
    if m[3]:
        if not 1 <= hour <= 12: return None
        hour = hour % 12 + (12 if m[3].lower() == "p" else 0)
    return hour * 60 + mins if 0 <= hour <= 23 and 0 <= mins <= 59 else None


def normal(value):
    return re.sub(r"[\s-]+", "_", str(value or "").strip().lower())


def floor_number(word):
    return ORDINALS.get(word, int(word[0]) if word and word[0].isdigit() else 0)


def room_floor(room):
    return int(room.get("floor") or str(room.get("room", "0"))[0])


def room_rank(room):
    typ = normal(room.get("type"))
    if typ in CAPACITY:
        return CAPACITY[typ]
    last = str(room.get("room", "0"))[-1:]
    return 1 if last in "12" else 2 if last in "34" else 3


def booking_rank(booking):
    return CAPACITY.get(normal(booking.get("room_type")), 99)


def list_data(payload, field):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for name in (field, "data", "results", "items"):
        value = payload.get(name)
        if isinstance(value, list):
            return value
        if isinstance(value, dict) and value is not payload:
            result = list_data(value, field)
            if result:
                return result
    return []


BOOKING_FIELDS = {"guest","room_type","children","step_free","nights","status","room","comment","arrival_time","checkout_due"}
ALIASES = {"bookingId":"booking_id", "roomType":"room_type", "stepFree":"step_free",
           "arrivalTime":"arrival_time", "checkoutDue":"checkout_due"}

def booking_record(record):
    if not isinstance(record,dict): return {}
    result = dict(record)
    for name in ("booking","details","attributes"):
        nested=record.get(name)
        if isinstance(nested,dict):
            result={**nested,**result}
    for alias, field in ALIASES.items():
        if field not in result and alias in result: result[field]=result[alias]
    if "room_type" not in result and normal(result.get("type")) in CAPACITY:
        result["room_type"]=result["type"]
    if not result.get("booking_id") and result.get("id") and BOOKING_FIELDS.intersection(result):
        result["booking_id"]=result["id"]
    return result

def booking_records(payload):
    """Collect records from all report sections, nested envelopes, or ID-keyed maps."""
    records=[]
    def visit(node, hint=None):
        if isinstance(node,str) and node.lstrip().startswith(("[","{")):
            try: visit(json.loads(node),hint)
            except (ValueError,TypeError): pass
        elif isinstance(node, list):
            for item in node: visit(item)
        elif isinstance(node, dict):
            record=booking_record(node)
            if not record.get("booking_id") and hint and BOOKING_FIELDS.intersection(record):
                record["booking_id"]=hint
            if record.get("booking_id") and BOOKING_FIELDS.intersection(record):
                records.append({k:v for k,v in record.items() if k in BOOKING_FIELDS or k=="booking_id"})
            for name, child in node.items():
                if isinstance(child,(dict,list,str)):
                    nested_hint=name if re.fullmatch(r"[Bb]\d+",str(name)) else (record.get("booking_id") if name in ("booking","details","attributes") else None)
                    visit(child,nested_hint)
    visit(payload)
    return records

def merge_booking(previous, incoming):
    """Partial report rows must not erase known capacity/accessibility or comments."""
    result=dict(previous)
    for field,value in incoming.items():
        if field=="room_type" and normal(value) not in CAPACITY: continue
        if field=="step_free" and not access_known(value): continue
        if value is None and field in {"guest","children","nights","arrival_time","comment"}: continue
        result[field]=value
    return result

def access_known(value):
    return isinstance(value,bool) or str(value).strip().lower() in {"0","1","true","false","yes","no"}

def allocation_booking(booking):
    """Conservative requirements for unknown fields; no guessed capacity/accessibility."""
    result=dict(booking)
    if booking_rank(result)==99: result["room_type"]="family"
    if not access_known(result.get("step_free")): result["step_free"]=True
    comment=str(result.get("comment") or "").lower()
    if re.search(r"wheelchair|step[- ]free|cannot (?:use|climb) stairs|can't (?:use|climb) stairs|no stairs",comment):
        result["step_free"]=True
    return result

def data_dict(payload):
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return {**payload, **payload["data"]}
    return payload if isinstance(payload, dict) else {}


def read_key():
    direct = os.environ.get("HOTEL_API_KEY", "").strip()
    if direct:
        return direct
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            if line.strip().startswith("HOTEL_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("Set HOTEL_API_KEY in .env (copy .env.example). Never commit .env.")


class APIError(Exception):
    def __init__(self, code, message):
        super().__init__(f"HTTP/API {code}: {message}")
        self.code = code


class HotelAPI:
    def __init__(self, token, base=BASE, interval=0.24):
        self.base = base.rstrip("/")
        self.token = token
        self.interval = max(0.22, interval)
        self.next_request = 0.0
        self.hotel_time = None

    def request(self, method, path, payload=None):
        time.sleep(max(0, self.next_request - time.monotonic()))
        self.next_request = time.monotonic() + self.interval
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=body, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=2) as response:
                raw = response.read()
                result = json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    delay = float(exc.headers.get("Retry-After", "1"))
                except ValueError:
                    delay = 1.0
                self.next_request = time.monotonic() + min(max(delay, 1), 10)
            detail = exc.read(300).decode(errors="replace").replace(self.token, "[REDACTED]")
            raise APIError(exc.code, detail) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise APIError("network", type(exc).__name__) from None
        if isinstance(result, dict):
            self.hotel_time = result.get("hotel_time", (result.get("data") or {}).get("hotel_time", self.hotel_time) if isinstance(result.get("data"), dict) else self.hotel_time)
            if result.get("success") is False or result.get("ok") is False or (method == "POST" and result.get("error")):
                raise APIError("rejected", str(result.get("error") or result.get("message") or "request rejected").replace(self.token, "[REDACTED]"))
        return result

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, **payload):
        return self.request("POST", path, payload)


def preference(booking, room, rooms=None, bookings=None):
    """Soft score for explicit comments. Lower is better. Never overrides hard constraints."""
    c = str(booking.get("comment") or "").lower()
    floor = room_floor(room)
    num = str(room.get("room"))
    score = 0
    # Explicit floor requests, including ordinal words and alternatives.
    requested = set()
    excluded = set()
    for match in re.finditer(rf"\b{FLOOR_WORD}\s+floor\b|\bfloor\s+{FLOOR_WORD}\b", c):
        value = floor_number(match.group(1) or match.group(2))
        before = c[max(0, match.start()-24):match.start()]
        if re.search(r"(?:not|avoid|no|away from)\s+(?:the\s+)?$", before):
            excluded.add(value)
        else:
            requested.add(value)
    if requested and floor not in requested:
        score += 80
    if floor in excluded:
        score += 100
    if re.search(r"\b(?:low(?:er|est)? floor|near (?:the )?ground|ground level|no stairs|cannot (?:use|climb) stairs|can't (?:use|climb) stairs|wheelchair|mobility|step[- ]free)\b", c):
        score += (floor-1)*25
    if re.search(r"\b(?:high(?:er|est)? floor|upper floor|top floor|highest floor)\b", c):
        score += (4-floor)*22
    if re.search(r"\b(?:not above|nothing above|no higher than|at most|up to)\s+(?:the\s+)?(?:floor\s+)?"+FLOOR_WORD, c):
        m = re.search(r"\b(?:not above|nothing above|no higher than|at most|up to)\s+(?:the\s+)?(?:floor\s+)?"+FLOOR_WORD, c)
        if floor > floor_number(m[1]):
            score += 100
    for m in re.finditer(r"\broom\s+([1-4]0[1-5])\b", c):
        target = m[1]
        preceding = c[max(0,m.start()-25):m.start()]
        if re.search(r"(?:avoid|not|no|away from)\s+(?:the\s+)?$", preceding):
            if num == target: score += 120
        elif re.search(r"(?:near|next to|adjacent to|close to|same floor as)\s+(?:the\s+)?$", preceding):
            score += 45 if floor != int(target[0]) else abs(int(num)-int(target))*5
        elif num != target:
            score += 90
    # Named booking or guest requests for proximity (when a known room exists).
    if rooms and bookings and re.search(r"\b(?:near|next to|adjacent|close to|same floor|together|connecting)\b", c):
        for other_id, other in bookings.items():
            if key(other_id) == key(booking.get("booking_id")):
                continue
            name = str(other.get("guest") or "").lower().strip()
            other_room = other.get("room")
            if other_room and ((len(name)>=4 and name in c) or (len(other_id)>=3 and other_id.lower() in c)):
                target = str(other_room)
                if target.isdigit() and num.isdigit():
                    score += 60 if floor != int(target[0]) else 5*abs(int(num)-int(target))
    # Quiet is a modest heuristic, not a known acoustic property.
    if re.search(r"\b(?:quiet|peaceful|light sleeper|away from noise)\b", c):
        score += (4-floor)*3
    return score


def suitable(booking, room, blocked):
    return (key(room.get("room")) not in blocked
            and not room.get("occupied_by")
            and truth(room.get("clean"))
            and not truth(room.get("cleaner_inside"))
            and booking_rank(booking) <= room_rank(room)
            and (not truth(booking.get("step_free")) or room_floor(room) == 1))


def classify(message):
    """Multi-label classifier; safety is intentionally conservative."""
    text = str(message or "").lower().replace("’", "'")
    def match(pattern): return bool(re.search(pattern, text, re.I))
    topics = []
    refund = match(r"\b(?:refund\w*|money back|reimburs\w*|compensation|compensate|return (?:my|our|the) money|reverse (?:the |my )?charge|waive (?:the |my )?(?:fee|charge)|chargeback)\b")
    safety = match(r"\b(?:fire|smoke|burning|sparks?|electrocut\w*|electric shock|exposed (?:wire|wiring)|gas leak|smell (?:of )?gas|scald\w*|electrical hazard|flood\w*|injur\w*|bleed\w*|unconscious|medical emergency|danger\w*|unsafe|slipp?ery|broken glass|shattered glass|threat\w*|stalk\w*|assault\w*|trapped|cannot breathe|can't breathe|water (?:is )?(?:pouring|coming|dripping|leaking) (?:through|from) (?:the )?ceiling|ceiling (?:is )?(?:leaking|collapsing)|(?:door|window|lock).{0,22}(?:won't lock|will not lock|doesn't lock|does not lock|broken lock)|(?:locked out|can't get in|cannot get in).{0,45}(?:child|baby|medicine|insulin)|security (?:issue|concern))\b")
    problem = match(r"\b(?:water (?:is )?(?:pouring|coming|dripping|leaking) (?:through|from) (?:the )?ceiling|broken|not working|doesn't work|does not work|won't work|will not work|out of order|faulty|leak\w*|dripp\w*|flood\w*|clog\w*|blocked|no (?:hot water|water|heating|air conditioning|power|electricity|light)|(?:air conditioning|a/c|ac|heater|heating|fan|tv|television|shower|toilet|sink|tap|light|lamp|socket|outlet|lock|door|window|wifi|wi-fi|internet|fridge|refrigerator|kettle|hairdryer).{0,24}(?:cold|hot|failed|stopped|not|won't|can't|cannot|broken|stuck|loose|damaged|dead|fault|slow)|(?:can't|cannot|unable to) (?:open|close|lock|unlock)|dirty|unclean|stain\w*|smell\w*|mould|mold|cockroach\w*)\b")
    noise = match(r"\b(?:noise|noisy|loud|shouting|banging|music|party|partying|disturb\w*|can't sleep|cannot sleep)\b")
    late = match(r"\b(?:late arrival|arriv\w* (?:very |a bit )?late|late check[- ]?in|delayed|running late|flight delay|after midnight|check[- ]?in (?:after|late))\b")
    early = match(r"\b(?:early check[- ]?in|check[- ]?in early|arriv\w* early|before check[- ]?in|room before)\b")
    lost = match(r"\b(?:lost|left behind|forgot|missing|misplaced|left (?:my|our|a|the).{0,50}(?:in|at|on) |handed it in|lost property)\b")
    problem = problem or match(r"no funciona|no hay agua|poca agua|averiad|roto|ne fonctionne pas|kaputt|funktioniert nicht")
    lost = lost or match(r"left (?:my|our|a|the).{0,60}(?:in|at|on)\b|handed it in|he perdido|j'ai perdu")
    for condition, name in [(problem,"room_problem"),(noise,"noise"),(late,"late_arrival"),(early,"early_checkin"),(refund,"refund"),(lost,"lost_property"),(safety,"safety")]:
        if condition: topics.append(name)
    if not topics or match(r"\b(?:breakfast|parking|checkout time|check[- ]?out time|wi-?fi password|restaurant hours|pool hours|where is|what time|how much|directions|luggage storage)\b"):
        topics.append("question")
    return topics


def needs_repair(message, topics):
    text = str(message).lower()
    if "room_problem" not in topics and "safety" not in topics:
        return False
    if re.search(r"no funciona|poca agua|averiad|roto|ne fonctionne pas|kaputt|funktioniert nicht|burning smell|burnt smell", text):
        return True
    # Do not send a technician for purely housekeeping or noise complaints.
    if re.search(r"\b(?:water (?:is )?(?:pouring|coming|dripping|leaking) (?:through|from) (?:the )?ceiling|broken|not working|doesn't work|does not work|won't|failed|stopped|leak\w*|drip\w*|flood\w*|clog\w*|blocked|fault\w*|stuck|sparks?|exposed|damaged|no (?:hot water|water|power|heating|electricity)|can't (?:open|close|lock|unlock)|cannot (?:open|close|lock|unlock))\b", text):
        return True
    return False


def reply_text(message, topics):
    t = str(message).lower()
    parts = ["Thank you for letting us know."]
    if "safety" in topics:
        parts.append("Your safety comes first. Please move away from the hazard if you can do so safely and contact reception immediately; I am escalating this to the manager for urgent assistance.")
        if re.search(r"\b(?:fire|smoke|gas leak|medical emergency|cannot breathe|unconscious)\b", t):
            parts.append("If there is immediate danger, contact the local emergency services.")
    if "refund" in topics:
        parts.append("I am sorry about the inconvenience. I have escalated your refund request to the manager for review; only the manager can approve any reimbursement.")
    if "room_problem" in topics:
        if needs_repair(message, topics):
            parts.append("I will arrange maintenance to investigate the reported problem as soon as possible.")
        else:
            parts.append("I will flag the room issue to the hotel team so it can be addressed appropriately.")
    if "noise" in topics:
        parts.append("I am sorry about the disturbance. We will investigate the noise and ask the relevant guests or staff to keep the area quiet.")
    if "late_arrival" in topics:
        parts.append("Thank you for the arrival update. Please let reception know your expected arrival time so we can prepare for your check-in.")
    if "early_checkin" in topics:
        parts.append("We will try to accommodate early check-in, subject to a clean and available suitable room. Please check with reception when you arrive.")
    if "lost_property" in topics:
        parts.append("Please tell us the item description and where you last saw it so the hotel team can check lost property.")
    if "question" in topics:
        parts.append("Reception can confirm the requested hotel information; we do not want to give you inaccurate details.")
    return " ".join(parts)


class Controller:
    def __init__(self, api):
        self.api = api
        self.cursor = 0
        self.seen = set()
        self.rooms = {}
        self.bookings = {}
        self.event_changes = defaultdict(dict)
        self.arrivals = {}
        self.expired_arrivals = set()
        self.pending_messages = {}
        self.replied = set()
        self.repair_queue = {}
        self.repair_active = None
        self.clean_started = {}
        self.dirty_since = {}
        self.blocked = set()
        self.evacuate = set()
        self.clean_priority = set()
        self.notice_until = {}
        self.report_signature = None
        self.report_digest = None
        self.report_generation = None
        self.report_pages = {}
        self.report_expected = set()
        self.report_complete_logged = False
        self.report_attempt = 0.0
        self.pause = False
        self.last_report = 0
        self.last_status = 0
        self.last_heartbeat = 0
        self.stats = defaultdict(int)
        self.warned = set()
        self.cmd_offset = 0
        self.restart_repair_guard = 0
        self.force_report = True
        self.finished = False

    @property
    def now(self):
        return minute(self.api.hotel_time) or 360

    def say(self, text, *args, level=logging.INFO):
        LOG.log(level, "[%s] "+text, self.api.hotel_time or "--:--", *args)

    def warn_once(self, tag, text, *args):
        if tag not in self.warned:
            self.warned.add(tag)
            self.say(text, *args, level=logging.WARNING)

    def merge_report_page(self,payload):
        records=booking_records(payload)
        for record in records:
            bid=key(record.get("booking_id"))
            if bid:
                previous=self.bookings.get(bid,{})
                self.bookings[bid]=merge_booking(merge_booking(previous,record),self.event_changes.get(bid,{}))
        return records

    def refresh_bookings(self):
        """Fetch all pages of an hourly report and retry only pages not yet obtained.
        The API returns page, pages and report_time. Never trust an ignored page query
        or combine different hourly report generations.
        """
        self.report_attempt=time.monotonic()
        first=self.api.get("/bookings")
        envelope=data_dict(first)
        first_records=self.merge_report_page(first)
        try:
            start=int(envelope.get("page",1))
            count=int(envelope.get("pages",1))
        except (ValueError,TypeError):
            start,count=1,1
            self.warn_once("pagination-invalid","Unexpected page/pages values; inspect booking report.")
        if start not in (0,1) or count<0 or count>100:
            self.warn_once("pagination-range","Unexpected first page=%s or pages=%s; inspect report.",start,count)
            count=1
        count=max(1,count)
        snapshot=envelope.get("report_time")
        # The returned report_time is stable throughout each hotel-hour snapshot.
        # If absent, use the first-page content as a conservative generation key.
        generation=(str(snapshot) if snapshot is not None else hashlib.sha256(json.dumps(first_records,sort_keys=True,default=str).encode()).hexdigest(),start,count)
        if generation!=self.report_generation:
            self.report_generation=generation
            self.report_pages={}
            self.report_expected=set(range(start,start+count))
            self.report_complete_logged=False
            self.say("Booking report snapshot %s: %d page(s), first page %d",snapshot or "unknown",count,start)
        self.report_pages[start]=first
        # Bounded scan per tick: keep event polling responsive even for a large report.
        for page in sorted(self.report_expected-self.report_pages.keys())[:12]:
            try:
                payload=self.api.get("/bookings?page="+str(page))
            except APIError as exc:
                if exc.code not in (429,500,502,503,504,"network"): raise
                self.say("Booking page %d temporarily unavailable: %s; will retry",page,exc,level=logging.WARNING)
                if exc.code==429: break
                continue
            meta=data_dict(payload)
            try: returned=int(meta.get("page",-1))
            except (ValueError,TypeError): returned=-1
            if returned!=page:
                self.warn_once(("pagination-ignored",page),"Requested booking page %d but API returned page %s; check pagination query",page,meta.get("page"))
                break
            if snapshot is not None and str(meta.get("report_time"))!=str(snapshot):
                self.say("Booking report refreshed during pagination; restart next cycle",level=logging.WARNING)
                break
            rows=self.merge_report_page(payload)
            self.report_pages[page]=payload
            self.say("Booking page %d/%d loaded: %d rows",page-start+1,count,len(rows))
        complete=self.report_expected.issubset(self.report_pages)
        all_rows={}
        for payload in self.report_pages.values():
            for row in booking_records(payload):
                bid=key(row.get("booking_id"))
                if bid: all_rows[bid]=merge_booking(all_rows.get(bid,{}),row)
        signature=(len(all_rows),len(self.bookings),sum(booking_rank(b)!=99 for b in self.bookings.values()),len(self.report_pages),count)
        if signature!=self.report_signature:
            self.report_signature=signature
            self.say("Booking report: %d unique rows, %d cached, %d known room types; pages %d/%d",*signature)
        if complete and not self.report_complete_logged:
            self.report_complete_logged=True
            self.say("BOOKING PAGINATION COMPLETE: %d/%d pages; %d unique bookings",len(self.report_pages),count,len(all_rows))
        RUNTIME.mkdir(exist_ok=True)
        diagnostic={"report_time":snapshot,"pages_expected":count,"pages_received":sorted(self.report_pages),"complete":complete,"bookings":list(all_rows.values()),"responses":list(self.report_pages.values())}
        (RUNTIME/"booking_report.json").write_text(json.dumps(diagnostic,indent=2,default=str),encoding="utf-8")
        fingerprint=hashlib.sha256(json.dumps(list(all_rows.values()),sort_keys=True,default=str).encode()).hexdigest()
        if self.report_digest!=fingerprint:
            self.report_digest=fingerprint
            with (RUNTIME/"booking_reports.jsonl").open("a",encoding="utf-8") as f:
                f.write(json.dumps({"hotel_time":self.api.hotel_time,"report":diagnostic},default=str)+"\n")
        self.last_report=time.monotonic()
        self.force_report=not complete

    def refresh_rooms(self):
        records = list_data(self.api.get("/rooms"), "rooms")
        if not records:
            self.warn_once("rooms-empty", "No rooms in response. Verify API schema using inspect.")
            return
        self.rooms = {key(r["room"]): dict(r) for r in records if "room" in r}
        for rid, room in self.rooms.items():
            if truth(room.get("clean")):
                self.dirty_since.pop(rid, None)
            elif not room.get("occupied_by"):
                self.dirty_since.setdefault(rid, self.now)
            if truth(room.get("cleaner_inside")):
                self.clean_started.setdefault(rid, self.now)
            elif rid in self.clean_started:
                # A new snapshot may lag briefly. Keep accepted jobs reserved.
                if truth(room.get("clean")) or self.now-self.clean_started[rid] >= 35:
                    self.clean_started.pop(rid, None)
        for bid in list(self.arrivals):
            if self.occupied_room(bid):
                self.arrivals.pop(bid, None)

    def occupied_room(self, bid):
        return next((r for r in self.rooms.values() if key(r.get("occupied_by")) == key(bid)), None)

    def room_for(self, bid):
        live = self.occupied_room(bid)
        if live: return key(live["room"])
        b = self.bookings.get(key(bid), {})
        rid = key(b.get("room"))
        room = self.rooms.get(rid)
        # Fallback for APIs using guest name as occupied_by.
        if room and room.get("occupied_by") and key(room.get("occupied_by")) == key(b.get("guest")):
            return rid
        return ""

    def process_event(self, event):
        eid = key(event.get("event_id"))
        if eid and eid in self.seen: return
        if eid: self.seen.add(eid)
        typ = event.get("type")
        d = event.get("data") or {}
        if not isinstance(d, dict): d = {"text": str(d)}
        if isinstance(d.get("booking"), dict):
            d = {**d, **d["booking"]}
        if typ in {"booking.created", "booking.changed", "guest.arrived"}:
            self.say("Booking event %s: %s", typ, d)
        if isinstance(d.get("details"), dict): d = {**d, **d["details"]}
        d=booking_record(d)
        bid = key(d.get("booking_id"))
        rid = key(d.get("room"))
        if typ in {"booking.created", "booking.changed"} and bid:
            changes = d.get("changes", d.get("changed", {}))
            changes = changes if isinstance(changes, dict) else {}
            if d.get("field") and ("new_value" in d or "value" in d):
                changes = {**changes, d["field"]:d.get("new_value",d.get("value"))}
            fields = {"guest","room_type","children","step_free","nights","status","room","comment","arrival_time","checkout_due"}
            patch = {k:v for k,v in d.items() if k in fields}
            for k,v in changes.items():
                if k in fields:
                    patch[k] = v.get("new", v.get("to", v.get("new_value", v))) if isinstance(v, dict) else v
            self.event_changes[bid]=merge_booking(self.event_changes[bid],patch)
            self.bookings[bid]=merge_booking(self.bookings.get(bid,{"booking_id":d["booking_id"]}),patch)
            self.force_report = True
        elif typ == "booking.cancelled" and bid:
            self.event_changes[bid]["status"] = "cancelled"
            self.bookings.setdefault(bid, {"booking_id":d["booking_id"]})["status"] = "cancelled"
            self.arrivals.pop(bid, None)
            self.force_report = True
        elif typ == "guest.arrived" and bid:
            self.expired_arrivals.discard(bid)
            self.arrivals.setdefault(bid, minute(event.get("occurred_at")) or self.now)
            arrival_patch={k:v for k,v in d.items() if k in {"guest","room_type","children","step_free","nights","comment","arrival_time","room"}}
            self.bookings[bid]=merge_booking(self.bookings.get(bid,{"booking_id":d["booking_id"]}),arrival_patch)
            self.event_changes[bid]=merge_booking(self.event_changes[bid],arrival_patch)
            self.event_changes[bid]["status"] = "arrived"
            self.force_report = True
            self.say("Arrival: %s", bid)
        elif typ == "guest.checked_out":
            self.arrivals.pop(bid, None)
            self.expired_arrivals.add(bid)
            if bid:
                self.event_changes[bid]["status"] = "checked_out"
                self.event_changes[bid]["room"] = None
                self.bookings.setdefault(bid, {"booking_id":d["booking_id"]}).update(status="checked_out", room=None)
            if rid: self.dirty_since[rid] = minute(event.get("occurred_at")) or self.now
        elif typ == "message.received":
            mid = key(d.get("message_id"))
            if mid and mid not in self.replied:
                self.pending_messages[mid] = {**d, "_at": minute(event.get("occurred_at")) or self.now}
                self.say("Message %s: %s", mid, str(d.get("text",""))[:250])
        elif typ == "cleaning.finished":
            self.clean_started.pop(rid, None)
            self.dirty_since.pop(rid, None)
        elif typ == "repair.finished":
            if self.repair_active and self.repair_active[0] == rid:
                self.repair_active = None
        elif typ == "notice":
            self.notice(str(d.get("text") or d.get("message") or d))
        else:
            self.say("Event: %s", typ, level=logging.DEBUG)

    def fetch_events(self):
        # Consume at most 8 pages in a tick, without skipping a full page.
        for _ in range(8):
            result = data_dict(self.api.get("/events?after="+urllib.parse.quote(str(self.cursor))))
            events = list_data(result, "events")
            for event in events: self.process_event(event)
            next_cursor = result.get("next", result.get("next_after", result.get("cursor")))
            if next_cursor is None and events:
                next_cursor = events[-1].get("event_id")
            if next_cursor is None or str(next_cursor) == str(self.cursor): break
            self.cursor = next_cursor
            if len(events) < 50: break

    def notice(self, body):
        self.stats["notices"] += 1
        self.say("!!! NOTICE — READ AND CHECK DEADLINE !!! %s", body, level=logging.CRITICAL)
        RUNTIME.mkdir(exist_ok=True)
        with (RUNTIME/"notices.txt").open("a", encoding="utf-8") as f:
            f.write(f"{self.api.hotel_time}: {body}\n")
        # Only automate unambiguous operational commands; never execute notice text as code.
        c = body.lower()
        targets = set(re.findall(r"\b[1-4]0[1-5]\b", c))
        floors = {floor_number(m.group(1) or m.group(2)) for m in re.finditer(rf"\b{FLOOR_WORD}\s+floor\b|\bfloor\s+{FLOOR_WORD}\b", c)}
        for f in floors:
            targets.update(str(f*100+n) for n in range(1,6))
        closure = re.search(r"\b(?:evacuat\w*|vacat\w*|must be empty|must be vacant|no guests (?:may|can|should|must)|out of service|closed to guests|uninhabitable|move all guests)\b", c)
        if targets and closure:
            previous_blocks=set(self.blocked)
            self.blocked.update(targets)
            self.evacuate.update(targets)
            # Release only for an explicit timed hold, not an indefinite closure.
            hold = re.search(r"(?:stay|remain|keep).{0,35}?(?:for)\s+(one|two|three|\d+)\s*(hours?|minutes?)",c)
            deadline = re.search(r"(?:by|at)\s+(\d{1,2}:\d{2}(?:\s*[ap]m)?)",c)
            if hold and deadline:
                n={"one":1,"two":2,"three":3}.get(hold[1],int(hold[1]) if hold[1].isdigit() else 0)
                start=minute(deadline[1])
                if start is not None:
                    end=start+n*(60 if hold[2].startswith("hour") else 1)
                    for target in targets:
                        if target not in previous_blocks or target in self.notice_until:
                            self.notice_until[target]=max(end,self.notice_until.get(target,0))
                    self.say("Explicit inspection hold through %02d:%02d",end//60,end%60)
            self.say("Notice closure detected; blocking and relocating occupants from %s", sorted(targets), level=logging.WARNING)
        if targets and re.search(r"\b(?:must be clean|must be cleaned|empty and clean|vacant and clean|clean all|clean every|deep clean)\b", c):
            self.clean_priority.update(targets)
            self.say("Notice cleaning priority: %s", sorted(targets))
        if len(targets)==1 and re.search(r"\b(?:repair|fix|maintenance)\b", c) and not closure:
            rid = next(iter(targets))
            self.repair_queue[rid] = (0, self.now)
            self.say("Notice repair priority: %s", rid)
        self.say("Review full notice. If needed issue commands from a SECOND terminal (see README).", level=logging.WARNING)

    def action(self, endpoint, **payload):
        try:
            self.api.post("/"+endpoint, **payload)
            self.stats[endpoint] += 1
            self.say("OK %s %s", endpoint, payload if endpoint != "reply" else {"message_id":payload["message_id"], "topics":payload["topics"], "escalate":payload["escalate"]})
            return True
        except APIError as e:
            self.say("FAILED %s: %s", endpoint, e, level=logging.WARNING)
            if endpoint=="reply" and re.search(r"already (?:been )?(?:replied|answered)|already has a reply", str(e), re.I):
                return True
            if e.code in (401,403,429,"network"): raise
            return False

    def wire_room(self, rid):
        return self.rooms.get(key(rid), {}).get("room", int(rid) if key(rid).isdigit() else rid)

    def wire_booking(self, bid):
        return self.bookings.get(key(bid), {}).get("booking_id", bid)

    def ranked_rooms(self, booking, excluded=()):
        booking=allocation_booking(booking)
        blocked=self.blocked | set(excluded)
        candidates=[r for r in self.rooms.values() if suitable(booking,r,blocked)]
        def cost(r):
            base=preference(booking,r,self.rooms,self.bookings)
            base+=(room_rank(r)-booking_rank(booking))*12
            if room_floor(r)==1 and not truth(booking.get("step_free")): base+=18
            # Preserve scarce rooms for known imminent bookings, including accessibility comments.
            for other_id,other in self.bookings.items():
                if key(other_id)==key(booking.get("booking_id")) or normal(other.get("status")) in ACTIVE|INACTIVE or self.occupied_room(other_id):
                    continue
                at=minute(other.get("arrival_time"))
                if at is None or not (self.now<=at<=self.now+150): continue
                if booking_rank(other)==99: continue
                other=allocation_booking(other)
                if suitable(other,r,blocked):
                    available=sum(suitable(other,x,blocked) for x in self.rooms.values())
                    if available<=2: base+=24//max(1,available)
            return base,room_floor(r),key(r["room"])
        return sorted(candidates,key=cost)

    def choose_room(self, booking, excluded=()):
        candidates=self.ranked_rooms(booking,excluded)
        return candidates[0] if candidates else None

    def arrival_plan(self, waiting):
        """Maximize feasible simultaneous allocations by augmenting a bipartite matching.
        Only plans free rooms; never moves an already staying guest."""
        options={bid:[key(r["room"]) for r in self.ranked_rooms(b)] for bid,b in waiting.items()}
        ordered=sorted(waiting,key=lambda bid:(len(options[bid]),self.arrivals[bid],bid))
        owner={}
        def match(bid,visited):
            for rid in options[bid]:
                if rid in visited: continue
                visited.add(rid)
                if rid not in owner or match(owner[rid],visited):
                    owner[rid]=bid
                    return True
            return False
        # Prefer existing matches first; only displace where necessary.
        for bid in ordered:
            free=next((rid for rid in options[bid] if rid not in owner),None)
            if free is not None: owner[free]=bid
            else: match(bid,set())
        return {bid:rid for rid,bid in owner.items()}

    def assign(self,bid,rid):
        bid,rid = key(bid),key(rid)
        if self.action("assign",booking_id=self.wire_booking(bid),room=self.wire_room(rid)):
            old = self.rooms.get(self.room_for(bid))
            if old and key(old["room"])!=rid:
                old.update(occupied_by=None,clean=False)
                self.dirty_since[key(old["room"])]=self.now
            self.rooms[rid]["occupied_by"]=self.wire_booking(bid)
            self.bookings.setdefault(bid,{"booking_id":self.wire_booking(bid)}).update(room=self.wire_room(rid),status="staying")
            self.event_changes[bid].update(room=self.wire_room(rid),status="staying")
            self.arrivals.pop(bid,None)
            return True
        return False

    def handle_arrivals(self):
        for bid,b in self.bookings.items():
            if bid not in self.expired_arrivals and normal(b.get("status")) in {"arrived","waiting","waiting_for_room","awaiting_room"} and not self.room_for(bid):
                at=minute(b.get("arrival_time"))
                if at is None or 0<=self.now-at<30:
                    self.arrivals.setdefault(bid,self.now if at is None else at)
        waiting={}
        for bid,at in list(self.arrivals.items()):
            if self.room_for(bid):
                self.arrivals.pop(bid,None); continue
            b=self.bookings.get(bid,{"booking_id":bid})
            if normal(b.get("status")) in INACTIVE or self.now-at>=30:
                self.arrivals.pop(bid,None); self.expired_arrivals.add(bid); continue
            if booking_rank(b)==99 or not access_known(b.get("step_free")):
                self.warn_once(("booking",bid),"Incomplete booking metadata: %s; cache=%d; see runtime/booking_report.json",bid,len(self.bookings))
                self.force_report=True
                # Allow time for the hourly report to recover; at 18 hotel minutes
                # make a safe assignment if one exists, with 12 minutes to retry.
                if self.now-at<18: continue
            waiting[bid]=b
        plan=self.arrival_plan(waiting)
        for bid in sorted(plan,key=lambda bid:(self.arrivals[bid],bid)):
            rid=plan[bid]
            if bid not in self.arrivals or self.now-self.arrivals[bid]>=30: continue
            if not suitable(allocation_booking(waiting[bid]),self.rooms[rid],self.blocked): continue
            if booking_rank(waiting[bid])==99 or not access_known(waiting[bid].get("step_free")):
                self.say("Conservative fallback for %s to %s",bid,rid)
            self.assign(bid,rid)
        for bid in waiting.keys()-plan.keys():
            self.warn_once(("wait",bid),"No safely compatible clean room for %s; retrying",bid)

    def release_notices(self):
        for rid,end in list(self.notice_until.items()):
            if self.now<end: continue
            r=self.rooms.get(rid,{})
            if not r or r.get("occupied_by") or not truth(r.get("clean")) or truth(r.get("cleaner_inside")):
                self.warn_once(("hold",rid),"Inspection hold elapsed but room %s is not ready; keep blocked",rid)
                continue
            self.blocked.discard(rid)
            self.evacuate.discard(rid)
            self.clean_priority.discard(rid)
            self.notice_until.pop(rid,None)
            self.say("Timed inspection hold completed; reopened room %s",rid)

    def handle_evacuations(self):
        for rid in sorted(self.evacuate):
            room=self.rooms.get(rid,{})
            occupant=key(room.get("occupied_by"))
            if not occupant: continue
            bid=occupant if occupant in self.bookings else next((b for b,v in self.bookings.items() if key(v.get("guest"))==occupant), "")
            b=self.bookings.get(bid,{})
            if not b or booking_rank(b)==99:
                self.warn_once(("evac-meta",rid),"Cannot automatically relocate room %s: missing booking metadata",rid)
                continue
            target=self.choose_room(b)
            if target:
                self.assign(bid,key(target["room"]))
            else:
                self.warn_once(("evac",rid),"No suitable room for evacuation from %s",rid)

    def handle_messages(self):
        indexed=[]
        for mid,m in self.pending_messages.items():
            topics=classify(m.get("text",""))
            indexed.append((m["_at"]+(30 if "safety" in topics else 120),mid,m,topics))
        for _,mid,m,topics in sorted(indexed):
            text=m.get("text","")
            bid=key(m.get("booking_id"))
            rid=self.room_for(bid)
            if needs_repair(text,topics):
                if rid:
                    if not self.repair_active or self.repair_active[0]!=rid:
                        self.repair_queue.setdefault(rid,(0 if "safety" in topics else 1,m["_at"]))
                        if "safety" in topics:
                            self.repair_queue[rid]=(0,min(self.repair_queue[rid][1],m["_at"]))
                else:
                    self.warn_once(("repair-room",mid),"Repair message %s has no identifiable occupied room; review manually",mid)
            escalate="safety" in topics or "refund" in topics
            if self.action("reply",message_id=m["message_id"],text=reply_text(text,topics),topics=topics,escalate=escalate):
                self.replied.add(mid)
                self.pending_messages.pop(mid,None)

    def handle_cleaning(self):
        active = {rid for rid,r in self.rooms.items() if truth(r.get("cleaner_inside"))} | set(self.clean_started)
        candidates=[]
        for rid,r in self.rooms.items():
            if r.get("occupied_by") or truth(r.get("clean")) or rid in active:
                continue
            # Prioritize notice tasks, near-term arrivals, then oldest dirt.
            demand=sum(1 for bid in self.arrivals if booking_rank(self.bookings.get(bid,{}))<=room_rank(r)
                       and (not truth(self.bookings.get(bid,{}).get("step_free")) or room_floor(r)==1))
            candidates.append((rid not in self.clean_priority, -demand, self.dirty_since.get(rid,self.now),rid))
        for _,__,___,rid in sorted(candidates)[:max(0,2-len(active))]:
            if self.action("clean",room=self.wire_room(rid)):
                self.clean_started[rid]=self.now
                self.rooms[rid]["cleaner_inside"]=True

    def handle_repairs(self):
        if self.repair_active:
            if self.now-self.repair_active[1]<45: return
            self.repair_active=None
        if not self.repair_queue: return
        for rid,(priority,at) in sorted(self.repair_queue.items(),key=lambda it:it[1]):
            if self.action("repair",room=self.wire_room(rid)):
                self.repair_active=(rid,self.now)
                self.repair_queue.pop(rid,None)
            return

    def commands(self):
        path=RUNTIME/"commands.jsonl"
        if not path.exists(): return
        with path.open(encoding="utf-8-sig") as f:
            f.seek(self.cmd_offset)
            while True:
                start=f.tell()
                line=f.readline()
                if not line or not line.endswith("\n"): self.cmd_offset=start; break
                self.cmd_offset=f.tell()
                try:
                    c=json.loads(line)
                    op=c["op"]
                    rid=key(c.get("room"))
                    if op=="pause": self.pause=True
                    elif op=="resume": self.pause=False
                    elif op in ("block","evacuate","unblock"):
                        self.update_block(op,c)
                    elif op=="clean": self.clean_priority.add(rid)
                    elif op=="repair": self.repair_queue[rid]=(0,self.now)
                    elif op=="assign":
                        bid=key(c["booking_id"])
                        r=self.rooms.get(rid)
                        b=self.bookings.get(bid,{})
                        if r and b and suitable(allocation_booking(b),r,self.blocked):
                            self.assign(bid,rid)
                        else:
                            self.say("Manual assignment rejected: unavailable, incompatible, blocked, or unknown room/booking",level=logging.WARNING)
                    elif op=="reply":
                        mid=key(c["message_id"])
                        topics=c["topics"]
                        if not c.get("text") or not isinstance(topics,list) or not set(topics)<=set(["room_problem","noise","late_arrival","early_checkin","refund","lost_property","safety","question"]): raise ValueError("invalid reply")
                        pending=self.pending_messages.get(mid,{})
                        if mid not in self.replied and self.action("reply",message_id=pending.get("message_id",c["message_id"]),text=c["text"],topics=topics,escalate=bool({"refund","safety"}&set(topics))):
                            self.replied.add(mid); self.pending_messages.pop(mid,None)
                    else: raise ValueError("unknown operation")
                    self.say("Command processed: %s",op)
                except (ValueError,KeyError,TypeError) as e:
                    self.say("Invalid command: %s",e,level=logging.WARNING)

    def update_block(self,op,c):
        if "floor" in c:
            targets={str(int(c["floor"])*100+n) for n in range(1,6)}
        else:
            targets={key(c["room"])}
        for target in targets: self.notice_until.pop(target,None)
        if op=="unblock":
            self.blocked.difference_update(targets); self.evacuate.difference_update(targets)
        else:
            self.blocked.update(targets)
            if op=="evacuate": self.evacuate.update(targets)

    def check_status(self):
        s=data_dict(self.api.get("/status"))
        self.last_status=time.monotonic()
        state=normal(s.get("status",s.get("state",s.get("day_status"))))
        self.finished=any(truth(s.get(k)) for k in ["finished","day_finished","is_finished","complete","completed"]) or state in {"finished","completed","ended","closed","done","day_finished"}
        if state in {"not_started","idle","waiting_to_start","inactive"}:
            self.say("Day has not started. Click START PRACTICE/FINAL on the assessment page, then the controller will begin.")
            return False
        return not self.finished

    def heartbeat(self):
        if time.monotonic()-self.last_heartbeat<8: return
        self.last_heartbeat=time.monotonic()
        free=sum(1 for rid,r in self.rooms.items() if not r.get("occupied_by") and truth(r.get("clean")) and not truth(r.get("cleaner_inside")) and rid not in self.blocked)
        self.say("STATUS free_clean=%d waiting=%d messages=%d repairs=%d cleaning=%d actions=%s",free,len(self.arrivals),len(self.pending_messages),len(self.repair_queue),len(self.clean_started),dict(self.stats))
        RUNTIME.mkdir(exist_ok=True)
        (RUNTIME/"state.json").write_text(json.dumps({"hotel_time":self.api.hotel_time,"rooms":list(self.rooms.values()),"bookings":list(self.bookings.values()),"waiting":self.arrivals,"messages":self.pending_messages,"blocked":sorted(self.blocked),"repair_queue":self.repair_queue,"stats":dict(self.stats)},indent=2,default=str),encoding="utf-8")

    def save_checkpoint(self):
        values = {
            "cursor":self.cursor,"seen":sorted(self.seen),
            "bookings":self.bookings,"event_changes":dict(self.event_changes),
            "arrivals":self.arrivals,"expired_arrivals":sorted(self.expired_arrivals),
            "pending_messages":self.pending_messages,"replied":sorted(self.replied),
            "repair_queue":self.repair_queue,"repair_active":self.repair_active,
            "dirty_since":self.dirty_since,"clean_started":self.clean_started,
            "blocked":sorted(self.blocked),"evacuate":sorted(self.evacuate),
            "clean_priority":sorted(self.clean_priority),"notice_until":self.notice_until,"stats":dict(self.stats),
            "cmd_offset":self.cmd_offset,"hotel_time":self.api.hotel_time,
        }
        target=RUNTIME/"checkpoint.json"
        temp=RUNTIME/"checkpoint.tmp"
        temp.write_text(json.dumps(values,default=str),encoding="utf-8")
        temp.replace(target)

    def load_checkpoint(self):
        target=RUNTIME/"checkpoint.json"
        if not target.exists():
            raise SystemExit("No checkpoint exists. Run without --resume for a fresh day.")
        data=json.loads(target.read_text(encoding="utf-8"))
        for name in ("cursor","bookings","arrivals","pending_messages","repair_queue","repair_active","dirty_since","clean_started","cmd_offset"):
            setattr(self,name,data[name])
        for name in ("seen","expired_arrivals","replied","blocked","evacuate","clean_priority"):
            setattr(self,name,set(data[name]))
        self.notice_until=data.get("notice_until",{})
        self.event_changes=defaultdict(dict,data["event_changes"])
        self.stats=defaultdict(int,data["stats"])
        self.say("Resumed from checkpoint at %s. Only use --resume within the SAME day.",data.get("hotel_time"))

    def run(self,resume=False):
        self.say("HotelOps V4 controller started. API key hidden. Press Ctrl+C to stop.")
        # Ignore stale local commands from previous practice days.
        path=RUNTIME/"commands.jsonl"
        if resume:
            self.load_checkpoint()
        elif path.exists(): self.cmd_offset=path.stat().st_size
        errors=0
        while not self.finished:
            try:
                if time.monotonic()-self.last_status>=6 or not self.last_status:
                    if not self.check_status():
                        if self.finished: break
                        time.sleep(1); continue
                self.fetch_events()
                if (self.force_report or time.monotonic()-self.last_report>=6) and time.monotonic()-self.report_attempt>=1.0:
                    try:
                        self.refresh_bookings()
                    except APIError as e:
                        if e.code not in (503,502,504,"network"): raise
                        self.say("Booking report temporarily unavailable: %s", e, level=logging.WARNING)
                self.refresh_rooms()
                self.release_notices()
                self.commands()
                if not self.pause:
                    self.handle_evacuations()
                    self.handle_arrivals()
                    self.handle_messages()
                    self.handle_cleaning()
                    self.handle_repairs()
                self.heartbeat()
                self.save_checkpoint()
                errors=0
                time.sleep(0.20)
            except APIError as e:
                if e.code==410:
                    self.finished=True
                    break
                if e.code in (401,403):
                    self.say("Authentication rejected. Verify your private key.",level=logging.ERROR)
                    return 1
                errors+=1
                self.say("API issue, retrying: %s",e,level=logging.WARNING)
                time.sleep(min(1,0.15*errors))
            except KeyboardInterrupt:
                self.say("Stopped by operator.")
                return 0
        self.say("DAY FINISHED. Actions: %s",dict(self.stats))
        return 0


def setup_logging():
    RUNTIME.mkdir(exist_ok=True)
    logfile=RUNTIME/("run-"+time.strftime("%Y%m%d-%H%M%S")+".log")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)-8s %(message)s",handlers=[logging.StreamHandler(sys.stdout),logging.FileHandler(logfile,encoding="utf-8")])


def main():
    parser=argparse.ArgumentParser(description="HotelOps autonomous controller")
    parser.add_argument("mode",nargs="?",default="run",choices=["run","inspect","command"])
    parser.add_argument("payload",nargs="?",help="Command name or JSON object")
    parser.add_argument("--resume",action="store_true",help="Resume same-day checkpoint (not a new simulation)")
    parser.add_argument("--room",type=int)
    parser.add_argument("--floor",type=int,choices=range(1,5))
    parser.add_argument("--booking")
    parser.add_argument("--message")
    parser.add_argument("--topics",help="Comma-separated topics")
    parser.add_argument("--text")

    args=parser.parse_args()
    if args.mode=="command":
        if not args.payload: parser.error("command requires a JSON object")
        try:
            if args.payload.startswith("{"):
                value=json.loads(args.payload)
            else:
                value={"op":args.payload}
                for field,argument in (("room",args.room),("floor",args.floor),("booking_id",args.booking),("message_id",args.message),("text",args.text)):
                    if argument is not None: value[field]=argument
                if args.topics is not None: value["topics"]=[x.strip() for x in args.topics.split(",")]
            if not isinstance(value,dict) or "op" not in value: raise ValueError("include op")
            if value["op"] not in {"pause","resume","block","unblock","evacuate","clean","repair","assign","reply"}: raise ValueError("unknown operation")
            if value["op"] in {"block","unblock","evacuate"} and not ("room" in value or "floor" in value): raise ValueError("provide --room or --floor")
            if value["op"] in {"assign","clean","repair"} and "room" not in value: raise ValueError("provide --room")
            if value["op"]=="assign" and "booking_id" not in value: raise ValueError("provide --booking")
            if value["op"]=="reply" and not all(x in value for x in ["message_id","topics","text"]): raise ValueError("provide --message, --topics, --text")
        except ValueError as e: parser.error(str(e))
        RUNTIME.mkdir(exist_ok=True)
        with (RUNTIME/"commands.jsonl").open("a",encoding="utf-8") as f: f.write(json.dumps(value)+"\n")
        print("Command queued for the running controller:",value["op"])
        return 0
    api=HotelAPI(read_key())
    if args.mode=="inspect":
        for endpoint in ("/status","/rooms","/bookings","/events?after=0"):
            try:
                print(endpoint,json.dumps(api.get(endpoint),indent=2))
            except APIError as e: print(endpoint,e)
        return 0
    setup_logging()
    return Controller(api).run(resume=args.resume)


if __name__=="__main__":
    raise SystemExit(main())
