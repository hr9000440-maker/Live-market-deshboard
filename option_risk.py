"""Market-derived option risk helpers. Uses live Greeks first, then an IV-based Black-Scholes delta estimate."""
from datetime import datetime, timezone
import math

_MONTHS = {name: index for index, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1
)}


def _expiry_utc(value, contract=""):
    value = str(value or "").strip().upper()
    if not value:
        parts = str(contract or "").split("-")
        value = parts[1].upper() if len(parts) > 1 else ""
    for fmt in ("%d%b%y", "%Y-%m-%d", "%Y%m%d", "%d%b%Y"):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed.replace(hour=8, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        number = int(value)
        if number > 10**12:
            return datetime.fromtimestamp(number / 1000, timezone.utc)
        if number > 10**9:
            return datetime.fromtimestamp(number, timezone.utc)
    except ValueError:
        pass
    return None


def resolve_option_delta(row, underlying, now=None):
    """Return absolute option delta and its source; fail closed without Greeks or usable IV."""
    try:
        live_delta = abs(float(row.get("delta")))
        if math.isfinite(live_delta) and 0 < live_delta <= 1:
            return {"delta": live_delta, "source": "LIVE_GREEKS"}
    except (TypeError, ValueError):
        pass

    try:
        spot = float(underlying)
        strike = float(row.get("strike") or str(row.get("instrument_name") or "").split("-")[2])
        iv = float(row.get("mark_iv") or row.get("iv") or 0)
    except (TypeError, ValueError, IndexError):
        return None
    if iv > 3:
        iv /= 100.0
    if not (math.isfinite(spot) and math.isfinite(strike) and math.isfinite(iv)
            and spot > 0 and strike > 0 and 0 < iv <= 5):
        return None

    expiry = _expiry_utc(row.get("expiry"), row.get("instrument_name"))
    current = now or datetime.now(timezone.utc)
    if expiry is None:
        return None
    years = (expiry - current).total_seconds() / (365.25 * 24 * 60 * 60)
    if years <= 0:
        return None
    sigma_root_t = iv * math.sqrt(years)
    if sigma_root_t <= 0:
        return None
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * years) / sigma_root_t
    call_delta = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
    option_type = str(row.get("option_type") or "").upper()
    contract = str(row.get("instrument_name") or "").upper()
    is_call = option_type in ("C", "CALL") or contract.endswith("-C") or contract.endswith("-CALL")
    is_put = option_type in ("P", "PUT") or contract.endswith("-P") or contract.endswith("-PUT")
    if is_call:
        delta = call_delta
    elif is_put:
        delta = 1.0 - call_delta
    else:
        return None
    if not (math.isfinite(delta) and 0 < delta <= 1):
        return None
    return {"delta": delta, "source": "IV_BLACK_SCHOLES_ESTIMATE"}
