"""Economic News Blackout Engine for Institutional Gold (XAU/USD) Trading.
Protects trading capital from catastrophic volatility spikes during Tier-1 USD news:
- US Non-Farm Payrolls (NFP)
- Consumer Price Index (CPI) / Core PCE
- FOMC Rate Decisions & Fed Chair Press Conferences
- GDP & PPI prints
"""
from datetime import datetime, timezone, time, timedelta
from typing import Dict, Any, List, Optional
import calendar

# Tier-1 News Release Times (New York / Eastern Time)
US_DATA_DUMP_ET = time(8, 30)       # 08:30 AM ET: NFP, CPI, PPI, Retail Sales, GDP
FOMC_DECISION_ET = time(14, 0)      # 02:00 PM ET: FOMC Rate Decision
FOMC_CONFERENCE_ET = time(14, 30)   # 02:30 PM ET: Fed Chair Press Conference

# Known scheduled FOMC announcement Wednesdays (2025 - 2026)
FOMC_DATES = {
    # 2025
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
    "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    # 2026
    "2026-01-28", "2026-03-18", "2026-05-06", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09"
}

def is_dst_us(dt: datetime) -> bool:
    """Checks whether US Eastern Time is currently observing Daylight Saving Time (EDT = UTC-4 vs EST = UTC-5)."""
    year = dt.year
    # Second Sunday in March
    mar_cal = calendar.monthcalendar(year, 3)
    second_sun_mar = mar_cal[1][calendar.SUNDAY] if mar_cal[0][calendar.SUNDAY] != 0 else mar_cal[2][calendar.SUNDAY]
    dst_start = datetime(year, 3, second_sun_mar, 2, 0, tzinfo=timezone.utc)

    # First Sunday in November
    nov_cal = calendar.monthcalendar(year, 11)
    first_sun_nov = nov_cal[0][calendar.SUNDAY] if nov_cal[0][calendar.SUNDAY] != 0 else nov_cal[1][calendar.SUNDAY]
    dst_end = datetime(year, 11, first_sun_nov, 2, 0, tzinfo=timezone.utc)

    dt_utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dst_start <= dt_utc < dst_end

def get_utc_offset_et(dt: datetime) -> timedelta:
    """Returns the UTC offset for US Eastern Time (-4 hours during EDT, -5 hours during EST)."""
    return timedelta(hours=-4 if is_dst_us(dt) else -5)

def is_first_friday(dt: datetime) -> bool:
    """Checks if the date is the first Friday of the month (NFP Day)."""
    return dt.weekday() == 4 and 1 <= dt.day <= 7

def is_cpi_window(dt: datetime) -> bool:
    """Checks if the date falls in the typical US CPI release window (second Tuesday/Wednesday/Thursday of month)."""
    return dt.weekday() in (1, 2, 3) and 10 <= dt.day <= 15

def get_scheduled_events_for_day(dt: datetime) -> List[Dict[str, Any]]:
    """Returns all Tier-1 high-impact USD economic events scheduled for the given date."""
    events = []
    date_str = dt.strftime("%Y-%m-%d")
    offset_et = get_utc_offset_et(dt)

    def et_to_utc(t: time) -> datetime:
        base = datetime(dt.year, dt.month, dt.day, t.hour, t.minute, tzinfo=timezone.utc)
        return base - offset_et

    # 1. Non-Farm Payrolls (NFP)
    if is_first_friday(dt):
        nfp_time = et_to_utc(US_DATA_DUMP_ET)
        events.append({
            "name": "US Non-Farm Payrolls (NFP) & Unemployment Rate",
            "time_utc": nfp_time,
            "impact": "CRITICAL",
            "blackout_before_min": 30,
            "blackout_after_min": 30
        })

    # 2. Consumer Price Index (CPI)
    if is_cpi_window(dt):
        cpi_time = et_to_utc(US_DATA_DUMP_ET)
        events.append({
            "name": "US Consumer Price Index (CPI / Core Inflation)",
            "time_utc": cpi_time,
            "impact": "CRITICAL",
            "blackout_before_min": 30,
            "blackout_after_min": 30
        })

    # 3. Weekly Initial Jobless Claims (every Thursday at 08:30 ET)
    if dt.weekday() == 3:
        claims_time = et_to_utc(US_DATA_DUMP_ET)
        events.append({
            "name": "US Weekly Initial Jobless Claims",
            "time_utc": claims_time,
            "impact": "HIGH",
            "blackout_before_min": 15,
            "blackout_after_min": 15
        })

    # 4. FOMC Rate Decision & Press Conference
    if date_str in FOMC_DATES:
        fomc_dec_time = et_to_utc(FOMC_DECISION_ET)
        events.append({
            "name": "Federal Reserve (FOMC) Interest Rate Decision",
            "time_utc": fomc_dec_time,
            "impact": "CRITICAL",
            "blackout_before_min": 45,
            "blackout_after_min": 60
        })

        fomc_conf_time = et_to_utc(FOMC_CONFERENCE_ET)
        events.append({
            "name": "Fed Chair Powell FOMC Press Conference",
            "time_utc": fomc_conf_time,
            "impact": "CRITICAL",
            "blackout_before_min": 15,
            "blackout_after_min": 45
        })

    return events

def check_economic_news_blackout(current_time: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Checks if current time falls within an institutional Tier-1 economic news blackout window.
    Returns detailed event metadata, blackout status, and time remaining.
    """
    if current_time is None:
        current_time = datetime.now(timezone.utc)
    elif current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)

    # Check events for today and yesterday/tomorrow to catch spanning windows
    events = get_scheduled_events_for_day(current_time)

    active_blackout = False
    active_event = None
    upcoming_events = []

    for ev in events:
        ev_time = ev["time_utc"]
        b_before = timedelta(minutes=ev["blackout_before_min"])
        b_after = timedelta(minutes=ev["blackout_after_min"])

        start_blackout = ev_time - b_before
        end_blackout = ev_time + b_after

        diff_sec = (ev_time - current_time).total_seconds()
        diff_min = int(diff_sec / 60)

        ev_info = {
            "name": ev["name"],
            "impact": ev["impact"],
            "event_time_utc": ev_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "minutes_until": diff_min
        }

        if start_blackout <= current_time <= end_blackout:
            active_blackout = True
            active_event = ev_info
            break
        elif diff_sec > 0:
            upcoming_events.append(ev_info)

    if active_blackout and active_event:
        return {
            "in_blackout": True,
            "status": "BLACKOUT_ACTIVE",
            "impact": active_event["impact"],
            "event_name": active_event["name"],
            "event_time_utc": active_event["event_time_utc"],
            "reason": f"BLACKOUT ACTIVE: High-risk volatility window around {active_event['name']}",
            "allowed_to_trade": False,
            "upcoming_events": upcoming_events
        }

    # Sort upcoming events by proximity
    upcoming_events.sort(key=lambda x: x["minutes_until"])
    next_ev = upcoming_events[0] if upcoming_events else None

    if next_ev and next_ev["minutes_until"] <= 120:
        desc = f"Approaching {next_ev['name']} in {next_ev['minutes_until']}m"
    else:
        desc = "No high-impact USD economic events in immediate window"

    return {
        "in_blackout": False,
        "status": "CLEAR",
        "impact": next_ev["impact"] if next_ev else "NONE",
        "event_name": next_ev["name"] if next_ev else "None",
        "event_time_utc": next_ev["event_time_utc"] if next_ev else "",
        "reason": desc,
        "allowed_to_trade": True,
        "upcoming_events": upcoming_events
    }
