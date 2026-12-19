import copy
from engine.timeline_prediction_engine import (
    build_24_month_timeline
)
from engine.horary_ten_year_engine import build_horary_ten_year_forecast
from engine.prediction_engine import (
    predict_career_horary,
    get_planet_score, get_planet_events
)
from engine.numerology_engine import (
    generate_numerology
)
from engine.house_revolve import revolve_workspace

from flask import (
    Flask,
    render_template,
    render_template_string,
    request,
    jsonify,
    session,
    redirect,
    send_file
)

from flask_cors import CORS
from datetime import (
    datetime,
    timedelta
)

from engine.dasa_decision_engine import (
    evaluate_dba, evaluate_event_dba
)

import pytz
import swisseph as swe
import re
import os
import json
import tempfile
import time
import threading
from io import BytesIO
import razorpay
import hmac
import hashlib

from geopy.geocoders import Nominatim

# Optional geographic timezone resolver. Install with:
#   pip install timezonefinder
# If unavailable, a timezone is returned automatically only when the
# country's timezone database has exactly one zone.
try:
    from timezonefinder import TimezoneFinder
    _timezone_finder = TimezoneFinder()
except Exception:
    _timezone_finder = None


from engine.transit_engine import (
    generate_transit_data
)

from engine.charts import (
    generate_charts,
    build_horary_chart,
    get_nakshatra_lord,
    get_sub_lord,
    build_kp_249_table,
    build_kp_grid,
    build_natal_cusp_house_owners,
    get_house_from_cusps,
    get_sign_num,
    _cusp_longitude
)

from flask_session import Session

# Independent Panchang module; does not modify Natal/KP/Horary calculations.
from engine.panchang_engine import generate_panchang, find_panchang_period

from engine.natal_report_engine import build_natal_report_payload

app = Flask(__name__)

CORS(
    app,
    resources={
        r"/api/profession/*": {
            "origins": [
                "https://sutrajyotish.com",
                "https://www.sutrajyotish.com",
                "http://localhost:8000",
                "http://127.0.0.1:8000"
            ]
        }
    },
    methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"]
)

DAY_LORDS = {
    "Monday": "Moon",
    "Tuesday": "Mars",
    "Wednesday": "Mercury",
    "Thursday": "Jupiter",
    "Friday": "Venus",
    "Saturday": "Saturn",
    "Sunday": "Sun",
}

def _find_planet(result, name):
    rows = result.get("planets", []) or []
    if isinstance(rows, dict):
        row = rows.get(name) or rows.get(name.title())
        return row if isinstance(row, dict) else {}
    for row in rows:
        if isinstance(row, dict) and str(row.get("planet", row.get("name", ""))).lower() == name.lower():
            return row
    return {}

def _ruling_planet_details(result, dt_local):
    """
    Return explicit LRD/STL/SL components for Asc and Moon plus Day Lord.

    IMPORTANT: SutraJyotish Natal results use ``asc_degree`` as the absolute
    zodiac longitude in some chart payloads (for example Cancer Ascendant can
    be ~112.50°). Older/other payloads may provide the degree within the sign
    (0–30°). Normalize both forms here so the R/P engine always uses the same
    Ascendant as the authoritative Natal chart.
    """
    asc_sign = int(result.get("asc_sign") or 1)
    raw_asc_deg = float(result.get("asc_degree") or 0.0)
    if 0.0 <= raw_asc_deg < 30.0:
        asc_long = ((asc_sign - 1) * 30.0 + raw_asc_deg) % 360.0
    else:
        asc_long = raw_asc_deg % 360.0
    asc_deg = raw_asc_deg
    asc_stl = get_nakshatra_lord(asc_long)
    asc_sl = get_sub_lord(asc_long, asc_stl)
    sign_lords = {1:"Mars",2:"Venus",3:"Mercury",4:"Moon",5:"Sun",6:"Mercury",7:"Venus",8:"Mars",9:"Jupiter",10:"Saturn",11:"Saturn",12:"Jupiter"}
    asc_lrd = sign_lords.get(asc_sign, "")

    moon = _find_planet(result, "Moon")
    moon_sign = int(moon.get("sign_num") or 0)
    if not moon_sign:
        sign_numbers = {"Aries":1,"Taurus":2,"Gemini":3,"Cancer":4,"Leo":5,"Virgo":6,
                        "Libra":7,"Scorpio":8,"Sagittarius":9,"Capricorn":10,"Aquarius":11,"Pisces":12}
        moon_sign = sign_numbers.get(str(moon.get("sign", "")).strip(), 0)
    moon_lrd = sign_lords.get(moon_sign, result.get("moon_sign_lord", ""))
    moon_stl = moon.get("star_lord") or moon.get("stl") or ""
    if not moon_stl:
        moon_long = moon.get("longitude")
        if moon_long is None:
            moon_long = moon.get("degree")
        if moon_long is not None:
            try:
                moon_stl = get_nakshatra_lord(float(moon_long)) or ""
            except (TypeError, ValueError):
                moon_stl = ""
    moon_sl = moon.get("sub_lord") or moon.get("sl") or ""
    if not moon_sl and moon_stl:
        moon_long = moon.get("longitude")
        if moon_long is None:
            moon_long = moon.get("degree")
        if moon_long is not None:
            try:
                moon_sl = get_sub_lord(float(moon_long), moon_stl) or ""
            except (TypeError, ValueError):
                moon_sl = ""
    day_lord = DAY_LORDS.get(dt_local.strftime("%A"), "")
    return {
        "asc_lrd": asc_lrd, "asc_stl": asc_stl, "asc_sl": asc_sl,
        "asc_sign": asc_sign, "asc_degree": asc_deg, "asc_longitude": asc_long,
        "moon_lrd": moon_lrd, "moon_stl": moon_stl, "moon_sl": moon_sl,
        "day_lord": day_lord,
        "asc_display": "/".join(x for x in (asc_lrd, asc_stl, asc_sl) if x),
        "moon_display": "/".join(x for x in (moon_lrd, moon_stl, moon_sl) if x),
    }

def _authoritative_natal_ruling(cache):
    """
    Recover the Natal/Birth Ruling Planets from the authoritative Natal chart.

    The Natal Workspace chart is the source of truth. A stale session/cache RP
    object must never override the current Natal Ascendant. When the cached RP
    carries matching Asc metadata it is reused; otherwise the current Natal
    birth datetime is recalculated through the same generate_charts() pipeline.
    This function does not alter the Natal cache or the Current-R/P selection.
    """
    cache = cache or {}
    stored = cache.get("natal_ruling_planets") or {}
    chart_asc_sign = cache.get("asc_sign")
    chart_asc_degree = cache.get("asc_degree")

    try:
        if stored and chart_asc_sign is not None and chart_asc_degree is not None:
            stored_sign = int(stored.get("asc_sign")) if stored.get("asc_sign") is not None else None
            stored_degree = float(stored.get("asc_degree")) if stored.get("asc_degree") is not None else None
            if (stored_sign == int(chart_asc_sign) and stored_degree is not None
                    and abs(stored_degree - float(chart_asc_degree)) < 1e-7):
                return stored
    except (TypeError, ValueError):
        pass

    birth_raw = str(
        cache.get("natal_original_birth_datetime")
        or cache.get("birth_datetime")
        or ""
    ).strip()
    if not birth_raw:
        return stored

    birth_dt = None
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            birth_dt = datetime.strptime(birth_raw, fmt)
            break
        except ValueError:
            continue
    if birth_dt is None:
        return stored

    try:
        lat = float(cache.get("latitude") or 0)
        lon = float(cache.get("longitude") or 0)
        timezone = cache.get("timezone") or "Asia/Kolkata"
        result = generate_charts(
            birth_dt.strftime("%d-%m-%Y"),
            birth_dt.strftime("%H:%M:%S"),
            lat, lon, timezone
        )
        ruling = _ruling_planet_details(result, birth_dt)
        ruling["datetime"] = birth_dt.strftime("%d-%m-%Y %H:%M:%S")
        return ruling
    except Exception as exc:
        print("NATAL RULING PLANET RECALC WARNING:", repr(exc))
        return stored


# -------------------------------
# RAZORPAY
# -------------------------------
razorpay_client = razorpay.Client(
    auth=(
        (os.environ.get("RAZORPAY_KEY_ID") or "").strip(),
        (os.environ.get("RAZORPAY_KEY_SECRET") or "").strip()
    )
)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.environ.get("SECRET_KEY") or os.urandom(32)

# -------------------------------
# SERVER SIDE SESSION
# -------------------------------
SESSION_DIR = os.path.join(os.getcwd(), "flask_session")
os.makedirs(SESSION_DIR, exist_ok=True)

app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_PERMANENT"] = False
app.config["SESSION_FILE_DIR"] = SESSION_DIR
app.config["SESSION_USE_SIGNER"] = True
app.config["SESSION_KEY_PREFIX"] = "sutra_"

Session(app)

SIGN_LORD_NAME = {
    "Mars": "Mars",
    "Venus": "Venus",
    "Mercury": "Mercury",
    "Moon": "Moon",
    "Sun": "Sun",
    "Jupiter": "Jupiter",
    "Saturn": "Saturn"
}

# -------------------------------
# WORKSPACE CACHE
# -------------------------------
CACHE_DIR = "workspace_cache"

# -------------------------------
# CONSULTATION STORAGE
# -------------------------------
CONSULTATION_DIR = "consultation_data"
os.makedirs(CONSULTATION_DIR, exist_ok=True)

CONSULTATION_FILE = os.path.join(CONSULTATION_DIR, "consultations.json")
if not os.path.exists(CONSULTATION_FILE):
    with open(CONSULTATION_FILE, "w", encoding="utf-8") as f:
        json.dump([], f)

os.makedirs(CACHE_DIR, exist_ok=True)

# ------------------------------------------------
# NATAL WORKSPACE CACHE — SAFE / ATOMIC I/O
# Prevents JSONDecodeError when two workspace requests
# read the cache while another request is writing it.
# ------------------------------------------------
_WORKSPACE_CACHE_FILE = "natal_workspace.json"
_WORKSPACE_CACHE_BACKUP = "natal_workspace.json.bak"
def _workspace_cache_path(name):
    return os.path.join(CACHE_DIR, name)

def _read_workspace_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def save_workspace_cache(data):
    """
    Thread-safe/Windows-safe Natal workspace cache write.

    The previous implementation moved the live cache to the backup BEFORE
    replacing the target. On Windows, a second request, antivirus scanner,
    editor, or another process can briefly hold the JSON file open, causing
    os.replace() to raise WinError 5 and making /workspace_data return HTTP 500.

    This version keeps the existing target intact until the new file has been
    successfully prepared, retries transient Windows locks, and never raises a
    cache-write exception into the workspace request.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)

    target = _workspace_cache_path(_WORKSPACE_CACHE_FILE)
    backup = _workspace_cache_path(_WORKSPACE_CACHE_BACKUP)
    tmp_path = None

    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix="natal_workspace_",
            suffix=".tmp",
            dir=CACHE_DIR
        )

        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(
                data,
                f,
                ensure_ascii=False,
                default=str,
                separators=(",", ":")
            )
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass

        # Windows can transiently lock the destination. Retry the atomic
        # replacement rather than failing the whole workspace request.
        last_error = None
        replaced = False
        for attempt in range(8):
            try:
                os.replace(tmp_path, target)
                replaced = True
                tmp_path = None
                break
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.08 * (attempt + 1))
            except OSError as exc:
                last_error = exc
                time.sleep(0.08 * (attempt + 1))

        if not replaced:
            # Final non-atomic fallback. This is intentionally last resort;
            # it preserves workspace availability when Windows refuses an
            # atomic replace for a short-lived file lock.
            for attempt in range(3):
                try:
                    with open(tmp_path, "r", encoding="utf-8") as src:
                        content = src.read()
                    with open(target, "w", encoding="utf-8") as dst:
                        dst.write(content)
                        dst.flush()
                        try:
                            os.fsync(dst.fileno())
                        except OSError:
                            pass
                    os.remove(tmp_path)
                    tmp_path = None
                    replaced = True
                    break
                except (PermissionError, OSError) as exc:
                    last_error = exc
                    time.sleep(0.12 * (attempt + 1))

        if not replaced:
            # Do not break /workspace_data because of a cache lock. The old
            # valid target, if present, remains available to load_workspace_cache.
            print("WORKSPACE CACHE SAVE WARNING: Windows file lock; keeping existing cache:", repr(last_error))
            return False

        # Only after the new target is safely in place, refresh the recovery copy.
        try:
            with open(target, "r", encoding="utf-8") as src:
                new_content = src.read()
            fd_bak, backup_tmp = tempfile.mkstemp(
                prefix="natal_workspace_backup_",
                suffix=".tmp",
                dir=CACHE_DIR
            )
            with os.fdopen(fd_bak, "w", encoding="utf-8") as bf:
                bf.write(new_content)
                bf.flush()
                try:
                    os.fsync(bf.fileno())
                except OSError:
                    pass
            try:
                os.replace(backup_tmp, backup)
            except OSError:
                try:
                    os.remove(backup_tmp)
                except OSError:
                    pass
        except OSError as exc:
            print("WORKSPACE CACHE BACKUP WARNING:", repr(exc))

        return True

    except Exception as exc:
        # Cache persistence must never turn an otherwise valid Natal workspace
        # calculation into a 500 response.
        print("WORKSPACE CACHE SAVE WARNING:", repr(exc))
        return False

    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

def load_workspace_cache():
    target = _workspace_cache_path(_WORKSPACE_CACHE_FILE)
    backup = _workspace_cache_path(_WORKSPACE_CACHE_BACKUP)

    if os.path.exists(target):
        try:
            return _read_workspace_json(target)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            print("WORKSPACE CACHE WARNING: corrupt/incomplete cache:", exc)

    # Recover the last known-good cache when the primary file is corrupt.
    if os.path.exists(backup):
        try:
            recovered = _read_workspace_json(backup)
            print("WORKSPACE CACHE RECOVERED FROM BACKUP")
            # Restore the recovered cache atomically for subsequent requests.
            save_workspace_cache(recovered)
            return recovered
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            print("WORKSPACE CACHE BACKUP WARNING:", exc)

    print("WORKSPACE CACHE: no valid cache available")
    return {}

# ------------------------------------------------
# HORARY CACHE
# Keep Horary state separate from the Natal Workspace.
# ------------------------------------------------
HORARY_CACHE_FILE = "horary_workspace.json"

def save_horary_cache(data):
    with open(
        os.path.join(CACHE_DIR, HORARY_CACHE_FILE),
        "w",
        encoding="utf-8"
    ) as f:
        json.dump(data, f, ensure_ascii=False, default=str)

def load_horary_cache():
    path = os.path.join(CACHE_DIR, HORARY_CACHE_FILE)
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

geolocator = Nominatim(user_agent="sutrajyotish")


def _format_local_sidereal_time(birth_dt_str, latitude, longitude, timezone="Asia/Kolkata", standard_time=False):
    """Calculate local sidereal time for the supplied local birth time.

    When standard_time=True, use the location's standard UTC offset rather
    than applying historical DST, matching HoraSoft's Standard Time mode.
    """
    try:
        raw = str(birth_dt_str or "").strip()
        dt = None
        for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            return ""
        tz = pytz.timezone(timezone or "Asia/Kolkata")
        if standard_time:
            try:
                probe = tz.localize(datetime(dt.year, 1, 15, 12, 0, 0), is_dst=False)
                offset = probe.utcoffset()
                dt_utc = (dt - offset).replace(tzinfo=pytz.utc)
            except Exception:
                dt_utc = tz.localize(dt, is_dst=False).astimezone(pytz.utc)
        else:
            dt_utc = tz.localize(dt).astimezone(pytz.utc)
        hour = dt_utc.hour + dt_utc.minute / 60.0 + dt_utc.second / 3600.0 + dt_utc.microsecond / 3600000000.0
        jd_ut = swe.julday(dt_utc.year, dt_utc.month, dt_utc.day, hour)
        gst = float(swe.sidtime(jd_ut))
        lst = (gst + float(longitude) / 15.0) % 24.0
        hh = int(lst)
        mm_float = (lst - hh) * 60.0
        mm = int(mm_float)
        ss = int(round((mm_float - mm) * 60.0))
        if ss >= 60:
            ss = 0; mm += 1
        if mm >= 60:
            mm = 0; hh = (hh + 1) % 24
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    except Exception as exc:
        print("SIDEREAL TIME FALLBACK ERROR:", exc)
        return ""


def _has_value(value):
    return str(value or "").strip() not in ("", "-", "—", "None", "null")


def _derive_birth_place(place, latitude, longitude):
    """Recover a display place when only coordinates were supplied."""
    if str(place or "").strip() and str(place).strip() != "-":
        return str(place).strip()
    try:
        lat = float(latitude); lon = float(longitude)
        if abs(lat - 28.6138954) <= 0.20 and abs(lon - 77.2090057) <= 0.20:
            return "NEW DELHI"
    except Exception:
        pass
    return str(place or "").strip()

# -------------------------------
# LMT CORRECTION
# -------------------------------
def apply_lmt(dt_naive, lon):
    try:
        lon = float(lon)
        IST_REF = 82.5
        diff_deg = lon - IST_REF
        diff_minutes = diff_deg * 4
        return dt_naive - timedelta(minutes=diff_minutes)
    except Exception as e:
        print("LMT Error:", e)
        return dt_naive

# -------------------------------
# GEOCODER
# -------------------------------
# ------------------------------------------------------------
# COORDINATE PARSER — HoraSoft-style latitude/longitude input
# Coordinate-only compatibility layer.
# Does NOT change Natal/Horary/Transit astronomical calculations.
# ------------------------------------------------------------
def _parse_coordinate(value, kind="latitude"):
    """Parse decimal, DMS, DM and HoraSoft compact D.M hemisphere formats.

    Examples accepted:
      25°57′N, 25°57'N, 25 57 N, 25:57N
      25.57N   -> HoraSoft compact degrees.minutes (25°57')
      25.950000N -> decimal degrees
      81°50′E, 81:50E, 81.50E -> 81°50'
      25.950000, 81.833333 -> decimal degrees

    Bare decimal values remain decimal degrees. The compact D.M form is
    recognized when a hemisphere is supplied and the fractional component is
    exactly two digits (e.g. 25.57N), matching the historical astrology
    software convention the user is targeting.
    """
    raw = str(value or "").strip().upper()
    if not raw:
        raise ValueError(f"{kind.title()} is required.")

    # Normalize Unicode prime/degree symbols and common separators.
    text = (raw
            .replace("º", "°")
            .replace("˚", "°")
            .replace("′", "'")
            .replace("’", "'")
            .replace("″", '"')
            .replace("“", '"')
            .replace("”", '"')
            .replace(",", " "))

    hemi = None
    m = re.search(r"([NSEW])\s*$", text)
    if m:
        hemi = m.group(1)
        text = text[:m.start()].strip()
    else:
        m = re.match(r"^\s*([NSEW])\s*", text)
        if m:
            hemi = m.group(1)
            text = text[m.end():].strip()

    # Remove labels and normalize d/m/s spellings.
    text = re.sub(r"\b(DEG|DEGREE|DEGREES|D)\b", "°", text)
    text = re.sub(r"\b(MIN|MINUTE|MINUTES|M)\b", "'", text)
    text = re.sub(r"\b(SEC|SECOND|SECONDS|S)\b", '"', text)

    nums = re.findall(r"[-+]?\d+(?:\.\d+)?", text)
    if not nums:
        raise ValueError(f"Invalid {kind} coordinate: {value!r}")

    # Explicit DMS/DM notation.
    has_symbols = any(ch in text for ch in ("°", "'", '"', ":"))
    try:
        if len(nums) >= 3:
            deg = float(nums[0]); minute = float(nums[1]); second = float(nums[2])
            if minute < 0 or minute >= 60 or second < 0 or second >= 60:
                raise ValueError
            sign = -1.0 if deg < 0 else 1.0
            result = sign * (abs(deg) + minute / 60.0 + second / 3600.0)
        elif len(nums) == 2:
            deg = float(nums[0]); minute = float(nums[1])
            if minute < 0 or minute >= 60:
                raise ValueError
            sign = -1.0 if deg < 0 else 1.0
            result = sign * (abs(deg) + minute / 60.0)
        else:
            token = nums[0]
            numeric = float(token)
            # HoraSoft compact DM: 25.57N means 25°57' when hemisphere is
            # present and the fractional part has exactly two digits.
            if hemi and "." in token:
                frac = token.split(".", 1)[1]
                if len(frac) == 2 and int(frac) <= 59:
                    deg = int(float(token))
                    minute = int(frac)
                    sign = -1.0 if deg < 0 else 1.0
                    result = sign * (abs(deg) + minute / 60.0)
                else:
                    result = numeric
            else:
                result = numeric
    except (ValueError, OverflowError):
        raise ValueError(f"Invalid {kind} coordinate: {value!r}")

    if hemi in ("S", "W"):
        result = -abs(result)
    elif hemi in ("N", "E"):
        result = abs(result)

    limit = 90.0 if kind.lower().startswith("lat") else 180.0
    if abs(result) > limit:
        raise ValueError(f"{kind.title()} must be between {-limit:g} and {limit:g} degrees.")

    # Reject impossible degree/minute values after parsing.
    if abs(result) == limit and len(nums) >= 2:
        if float(nums[1]) != 0 or (len(nums) >= 3 and float(nums[2]) != 0):
            raise ValueError(f"Invalid {kind} coordinate: {value!r}")
    return float(result)


def _format_horasoft_coordinate(value, kind="latitude"):
    """Display decimal coordinate as HoraSoft-style DD.MM{hemisphere} (DM)."""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return ""
    hemi = ("N" if x >= 0 else "S") if kind.lower().startswith("lat") else ("E" if x >= 0 else "W")
    x = abs(x)
    deg = int(x)
    minute = int(round((x - deg) * 60.0))
    if minute >= 60:
        deg += 1
        minute = 0
    width = 3 if kind.lower().startswith("lon") else 3
    return f"{deg:0{width}d}.{minute:02d}{hemi}"


def _format_coordinate_dms(value, kind="latitude"):
    """Format decimal coordinates as degrees/minutes/seconds with hemisphere.

    Display-only helper. The original decimal coordinate remains the value
    used by Swiss Ephemeris and all house calculations.
    """
    try:
        x = float(value)
    except (TypeError, ValueError):
        return ""
    hemi = ("N" if x >= 0 else "S") if kind.lower().startswith("lat") else ("E" if x >= 0 else "W")
    absolute = abs(x)
    degrees = int(absolute)
    minute_float = (absolute - degrees) * 60.0
    minutes = int(minute_float)
    seconds = int(round((minute_float - minutes) * 60.0))
    if seconds >= 60:
        seconds = 0
        minutes += 1
    if minutes >= 60:
        minutes = 0
        degrees += 1
    return f"{degrees:02d}°{minutes:02d}′{seconds:02d}″ {hemi}"


def _coordinate_pair_from_request(lat_raw, lon_raw):
    lat = _parse_coordinate(lat_raw, "latitude")
    lon = _parse_coordinate(lon_raw, "longitude")
    return lat, lon

def get_lat_lon_from_place(place):
    if not place or len(place.strip()) < 2:
        return None, None
    try:
        location = geolocator.geocode(place)
        if location:
            return (
                float(location.latitude),
                float(location.longitude)
            )
    except Exception as e:
        print("Geocode error:", e)
    return None, None

# -------------------------------
# HORARY PLACE LOOKUP
# -------------------------------
# Horary landing-page helper.  This exposes the existing server-side
# Nominatim geocoder to the Horary form so Latitude/Longitude are populated
# immediately after the user enters a place.  It does not alter Natal or
# Transit calculation paths.
@app.get("/natal_geocode")
def natal_geocode():
    """Resolve a city within an optional country to coordinates and IANA timezone."""
    place = (request.args.get("place") or "").strip()
    country = (request.args.get("country") or "").strip()
    if len(place) < 2:
        return jsonify({"success": False, "error": "Enter a city or place name"}), 400

    query = ", ".join(part for part in (place, country) if part)
    location = None
    try:
        # Include country in the query to disambiguate cities with the same name.
        location = geolocator.geocode(query, addressdetails=True, exactly_one=True, timeout=10)
        # Preserve the previous India convenience only when no country was supplied.
        if location is None and not country:
            location = geolocator.geocode(f"{place}, India", addressdetails=True,
                                           exactly_one=True, timeout=10)
    except Exception as exc:
        print("Natal geocode error:", repr(exc))

    if location is None:
        return jsonify({"success": False, "error": "City not found. Check the country and city name."}), 404

    lat, lon = float(location.latitude), float(location.longitude)
    address = getattr(location, "raw", {}).get("address", {}) or {}
    resolved_country = address.get("country") or country
    country_code = (address.get("country_code") or "").upper()
    timezone = None

    # Exact timezone based on the resolved coordinates, including countries
    # with multiple timezones and daylight-saving regions.
    if _timezone_finder is not None:
        try:
            timezone = _timezone_finder.timezone_at(lat=lat, lng=lon)
        except Exception as exc:
            print("Natal timezone lookup warning:", repr(exc))

    # Safe fallback only when the country has one known timezone. Do not guess
    # for large/multi-zone countries such as the USA, Canada, Russia or Australia.
    if not timezone and country_code:
        try:
            zones = pytz.country_timezones.get(country_code.lower(), [])
            if len(zones) == 1:
                timezone = zones[0]
        except Exception:
            pass

    payload = {
        "success": True,
        "place": place,
        "country": resolved_country,
        "country_code": country_code,
        "latitude": lat,
        "longitude": lon,
        "latitude_display": _format_horasoft_coordinate(lat, "latitude"),
        "longitude_display": _format_horasoft_coordinate(lon, "longitude"),
        "coordinate_format": "HORASOFT_DM",
        "timezone": timezone,
        "timezone_resolved": bool(timezone)
    }
    return jsonify(payload)


@app.get("/horary_geocode")
def horary_geocode():
    place = (request.args.get("place") or "").strip()
    if len(place) < 2:
        return jsonify({"success": False, "error": "Enter a place name"}), 400

    lat, lon = get_lat_lon_from_place(place)
    if lat is None or lon is None:
        return jsonify({"success": False, "error": "Place not found"}), 404

    return jsonify({
        "success": True,
        "place": place,
        "latitude": float(lat),
        "longitude": float(lon),
        "latitude_dms": _format_coordinate_dms(lat, "latitude"),
        "longitude_dms": _format_coordinate_dms(lon, "longitude"),
        "latitude_display": _format_horasoft_coordinate(lat, "latitude"),
        "longitude_display": _format_horasoft_coordinate(lon, "longitude"),
        "coordinate_format": "DMS_DISPLAY_DECIMAL_CALCULATION"
    })

# -------------------------------
# SAVED CONSULTATION / CHART LIBRARY
# -------------------------------
CHART_LIBRARY_FILE = os.path.join(CONSULTATION_DIR, "saved_charts.json")

# Serialize chart-library read/modify/write operations in this Flask process.
# RLock is intentional: API handlers hold this lock across the complete
# read -> modify -> write transaction, while the helpers also guard themselves.
_CHART_LIBRARY_LOCK = threading.RLock()

if not os.path.exists(CHART_LIBRARY_FILE):
    try:
        # Exclusive creation avoids two startup threads racing to initialize it.
        with open(CHART_LIBRARY_FILE, "x", encoding="utf-8") as f:
            json.dump([], f)
    except FileExistsError:
        pass

def _load_saved_charts():
    with _CHART_LIBRARY_LOCK:
        try:
            with open(CHART_LIBRARY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            print("SAVED CHART LIBRARY READ WARNING:", repr(exc))
            return []

def _write_saved_charts(data):
    """Write the chart library using a unique same-directory temp file.

    A fixed ``saved_charts.json.tmp`` name allowed simultaneous requests to
    overwrite or replace one another's temporary file on Windows (WinError 32).
    A unique temp file plus a short retry window prevents that collision and
    tolerates transient antivirus/indexer/file-viewer locks on the destination.
    """
    with _CHART_LIBRARY_LOCK:
        directory = os.path.dirname(os.path.abspath(CHART_LIBRARY_FILE))
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix="saved_charts_",
            suffix=".tmp",
            dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, default=str)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass

            last_error = None
            for attempt in range(10):
                try:
                    os.replace(tmp_path, CHART_LIBRARY_FILE)
                    tmp_path = None
                    return True
                except (PermissionError, OSError) as exc:
                    last_error = exc
                    time.sleep(0.10 * (attempt + 1))

            raise OSError(
                f"Unable to replace saved chart library after retries: {last_error}"
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

def _chart_summary(workspace, payload):
    if workspace == "natal":
        return (payload.get("data", {}) or {}).get("birth_datetime", "Natal chart")
    if workspace == "horary":
        horary_data = payload.get("data", payload.get("payload", payload)) or {}
        if isinstance(horary_data, dict) and isinstance(horary_data.get("data"), dict):
            horary_data = horary_data["data"]
        return horary_data.get("question", "Horary consultation") if isinstance(horary_data, dict) else "Horary consultation"
    if workspace == "numerology":
        return payload.get("birth_date", "Numerology")
    if workspace == "sutracard":
        return payload.get("question", "Sutra Card consultation")
    if workspace == "transit":
        transit_date = payload.get("transit_date") or payload.get("transitDate") or ""
        transit_time = payload.get("transit_time") or payload.get("transitTime") or ""
        summary = " ".join(str(value).strip() for value in (transit_date, transit_time) if str(value).strip())
        return summary or "Transit Workspace"
    return "Consultation"

@app.get("/api/charts")
def list_saved_charts():
    workspace = (request.args.get("workspace") or "").strip().lower()
    allowed = {"natal", "horary", "sutracard", "numerology", "transit"}
    if workspace not in allowed:
        return jsonify({"success": False, "error": "Invalid workspace"}), 400
    with _CHART_LIBRARY_LOCK:
        rows = [x for x in _load_saved_charts() if x.get("workspace") == workspace]
        rows.sort(key=lambda x: x.get("updated_at", x.get("created_at", "")), reverse=True)
        public = [{
            "id": x.get("id"), "workspace": x.get("workspace"),
            "title": x.get("title"), "client_name": x.get("client_name"),
            "category": x.get("category") or "Others",
            "service_description": x.get("service_description") or "",
            "details": x.get("details") or x.get("title") or "",
            "created_at": x.get("created_at"), "updated_at": x.get("updated_at"),
            "summary": x.get("summary")
        } for x in rows]
    return jsonify({"success": True, "charts": public})

@app.post("/api/charts/save")
def save_saved_chart():
    try:
        body = request.get_json(silent=True) or {}
        workspace = str(body.get("workspace", "")).strip().lower()
        payload = body.get("payload") or {}
        allowed = {"natal", "horary", "sutracard", "numerology", "transit"}
        if workspace not in allowed:
            return jsonify({"success": False, "error": "Invalid workspace"}), 400
        if not isinstance(payload, dict):
            return jsonify({"success": False, "error": "Invalid chart payload"}), 400

        with _CHART_LIBRARY_LOCK:
            now = datetime.now().isoformat(timespec="seconds")
            chart_id = hashlib.sha256(f"{workspace}|{now}|{os.urandom(8).hex()}".encode()).hexdigest()[:16]
            rows = _load_saved_charts()
            rows.append({
                "id": chart_id, "workspace": workspace,
                "title": str(payload.get("title") or "Consultation"),
                "client_name": str(payload.get("client_name") or ""),
                "category": str(payload.get("category") or "Others"),
                "service_description": str(payload.get("service_description") or ""),
                "details": str(payload.get("details") or payload.get("title") or ""),
                "created_at": now, "updated_at": now,
                "summary": _chart_summary(workspace, payload), "payload": payload
            })
            _write_saved_charts(rows)
        return jsonify({"success": True, "id": chart_id})
    except Exception as e:
        app.logger.exception("Saved chart write failed")
        return jsonify({"success": False, "error": str(e)}), 500

@app.get("/api/charts/<chart_id>")
def get_saved_chart(chart_id):
    workspace = (request.args.get("workspace") or "").strip().lower()
    with _CHART_LIBRARY_LOCK:
        item = next((x for x in _load_saved_charts() if x.get("id") == chart_id and x.get("workspace") == workspace), None)
    if not item:
        return jsonify({"success": False, "error": "Saved consultation not found"}), 404
    return jsonify({"success": True, "chart": item})

@app.delete("/api/charts/<chart_id>")
def delete_saved_chart(chart_id):
    workspace = (request.args.get("workspace") or "").strip().lower()
    with _CHART_LIBRARY_LOCK:
        rows = _load_saved_charts()
        new_rows = [x for x in rows if not (x.get("id") == chart_id and x.get("workspace") == workspace)]
        if len(new_rows) == len(rows):
            return jsonify({"success": False, "error": "Saved consultation not found"}), 404
        _write_saved_charts(new_rows)
    return jsonify({"success": True})

@app.post("/api/charts/restore/natal")
def restore_saved_natal():
    """
    Restore a saved Natal workspace payload for the existing /workspace flow.

    This endpoint is intentionally Natal-only. It writes the selected chart to
    the existing Natal workspace cache and repopulates the session fields used
    by /workspace_data. It does not recalculate chart positions or modify
    Horary, Transit, Numerology, or SutraCard state.
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not data:
            return jsonify({"success": False, "error": "No Natal chart data"}), 400

        # Detach the request object and preserve all saved chart fields exactly.
        data = json.loads(json.dumps(data, ensure_ascii=False, default=str))

        # A saved Natal record must contain actual chart/workspace content.
        required_groups = (
            "birth_datetime", "planets", "natal_table",
            "lagna_chart_workspace", "bhav_chart", "cusps", "kp_grid"
        )
        if not any(key in data for key in required_groups):
            return jsonify({
                "success": False,
                "error": "Saved record does not contain Natal workspace chart data."
            }), 400

        if not save_workspace_cache(data):
            return jsonify({
                "success": False,
                "error": "Unable to write the selected Natal chart to the workspace cache."
            }), 500

        # Keep the legacy session bridge in sync with the restored cache.
        session["natal_workspace_ready"] = True
        session["natal_birth_datetime"] = data.get("birth_datetime", "")
        session["natal_original_birth_datetime"] = data.get("birth_datetime", "")
        session["natal_planets"] = data.get("planets", [])
        session["natal_horosoft_planets"] = data.get("horosoft_planets", [])
        session["natal_table"] = data.get("natal_table", data.get("planets", []))
        session["natal_chart"] = data.get("natal_chart", {})
        session["natal_lagna_chart_workspace"] = data.get("lagna_chart_workspace", {})
        session["natal_bhav_chart"] = data.get("bhav_chart", {})
        session["natal_cusps"] = data.get("cusps", [])
        session["natal_kp249"] = data.get("kp_249", [])
        session["natal_kp_grid"] = data.get("kp_grid", [])
        session["natal_numerology"] = data.get("numerology", {})
        session["natal_current_dasa"] = data.get("current_dasa", {})
        session["person_name"] = data.get("person_name", "")
        session["gender"] = data.get("gender", "")

        return jsonify({"success": True})
    except Exception as exc:
        app.logger.exception("Saved Natal chart restore failed")
        return jsonify({"success": False, "error": str(exc)}), 500



@app.post("/api/charts/restore/horary")
def restore_saved_horary():
    """
    Restore a saved Horary consultation into the active Horary workspace.

    This route is deliberately Horary-only: it writes the selected consultation
    to the Horary cache and Horary session keys. It does not touch Natal or
    Transit caches, sessions, routes, or calculation engines.
    """
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body:
            return jsonify({
                "success": False,
                "error": "No Horary consultation data was supplied."
            }), 400

        # The chart-library API stores the workspace under payload.data in
        # some versions and directly under payload in others. Unwrap only
        # known dictionary wrappers and retain the actual workspace object.
        data = body
        for wrapper in ("chart", "payload"):
            if isinstance(data.get(wrapper), dict):
                data = data[wrapper]

        if not any(key in data for key in (
            "planets", "cusps", "kp_grid", "lagna_chart_workspace",
            "bhav_chart", "lagna_chart", "natal_chart",
            "horary_number", "horary_datetime", "horary_result"
        )) and isinstance(data.get("data"), dict):
            data = data["data"]

        # A saved library payload can have one additional data wrapper.
        if not any(key in data for key in (
            "planets", "cusps", "kp_grid", "lagna_chart_workspace",
            "bhav_chart", "lagna_chart", "natal_chart",
            "horary_number", "horary_datetime", "horary_result"
        )) and isinstance(data.get("data"), dict):
            data = data["data"]

        if not isinstance(data, dict) or not data:
            return jsonify({
                "success": False,
                "error": "The saved Horary consultation is empty or invalid."
            }), 400

        chart_keys = (
            "planets", "cusps", "kp_grid", "lagna_chart_workspace",
            "bhav_chart", "lagna_chart", "natal_chart", "horary_result"
        )
        input_keys = ("horary_number", "number", "horary_datetime", "birth_datetime", "question")

        if not any(key in data for key in chart_keys + input_keys):
            return jsonify({
                "success": False,
                "error": "The selected record does not contain Horary consultation data."
            }), 400

        # Make a detached JSON-safe copy before persisting it.
        workspace = json.loads(json.dumps(
            data, ensure_ascii=False, default=str
        ))

        # Persist only to the Horary cache.
        save_horary_cache(workspace)

        # Rebuild the Horary session bridge used by the workspace and
        # House Revolve. No Natal or Transit session values are modified.
        session["horary_workspace"] = copy.deepcopy(workspace)
        session["horary_workspace_ready"] = True
        session["horary_original_workspace"] = copy.deepcopy(workspace)
        session["horary_mode"] = True
        session["horary_chart"] = workspace.get(
            "lagna_chart", workspace.get("natal_chart", {})
        )
        session["horary_kp_grid"] = workspace.get("kp_grid", [])
        session["horary_saved_consultation_id"] = workspace.get("id", "")

        return jsonify({
            "success": True,
            "message": "Horary consultation restored successfully."
        })

    except Exception as exc:
        app.logger.exception("Saved Horary consultation restore failed")
        return jsonify({
            "success": False,
            "error": str(exc)
        }), 500


# SUTRA LOCAL FILE MANAGER RESTORE ENDPOINTS
@app.post("/api/charts/restore/numerology")
def restore_saved_numerology():
    data = request.get_json(silent=True) or {}
    if not data:
        return jsonify({"success": False, "error": "No Numerology data"}), 400
    session["numerology_workspace"] = data
    session["numerology_workspace_ready"] = True
    return jsonify({"success": True})

@app.post("/api/charts/restore/sutracard")
def restore_saved_sutracard():
    data = request.get_json(silent=True) or {}
    if not data:
        return jsonify({"success": False, "error": "No SutraCard data"}), 400
    session["sutracard_workspace"] = data
    session["sutracard_workspace_ready"] = True
    return jsonify({"success": True})

# -------------------------------
# HOME
# -------------------------------
@app.route("/")
def home():
    return render_template("index.html")

# ============================================================
# SUTRAJYOTISH V2 MASTER DASHBOARD — additive navigation layer
# Existing workspace routes and calculation engines are preserved.
# ============================================================
@app.get("/api/dashboard/summary")
def v2_dashboard_summary():
    """Read-only dashboard summary backed by the existing saved-chart library."""
    allowed = {"natal", "horary", "sutracard", "numerology", "transit"}
    with _CHART_LIBRARY_LOCK:
        rows = [x for x in _load_saved_charts() if x.get("workspace") in allowed]
        rows.sort(key=lambda x: x.get("updated_at", x.get("created_at", "")), reverse=True)
        recent = [{
            "id": x.get("id"), "workspace": x.get("workspace"),
            "title": x.get("title") or "Consultation",
            "client_name": x.get("client_name") or "",
            "category": x.get("category") or "Others",
            "updated_at": x.get("updated_at") or x.get("created_at") or "",
            "summary": x.get("summary") or ""
        } for x in rows[:8]]
        counts = {key: sum(1 for x in rows if x.get("workspace") == key) for key in allowed}
    return jsonify({"success": True, "total_saved": len(rows), "counts": counts, "recent": recent})

@app.get("/dashboard")
@app.get("/v2")
def v2_master_dashboard():
    return render_template("master_dashboard.html")



# ============================================================
# PANCHANG WORKSPACE — independent additive module
# ============================================================
@app.get("/panchang")
def panchang_workspace():
    return render_template("panchang_workspace.html")


@app.post("/panchang_api")
def panchang_api():
    try:
        payload = request.get_json(silent=True) or {}
        mode = str(payload.get("mode") or "date").strip().lower()
        raw_date = str(payload.get("date") or "").strip()
        start_date = None
        if mode == "date":
            try:
                start_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError:
                return jsonify({"success": False, "error": "Select a valid start date."}), 400

        place = str(payload.get("place") or "").strip()
        timezone_name = str(payload.get("timezone") or "Asia/Kolkata").strip()
        if not place:
            return jsonify({"success": False, "error": "City/place is required."}), 400
        ayanamsha = str(payload.get("ayanamsha") or "KP").strip()
        if ayanamsha.lower() not in ("kp", "lahiri"):
            return jsonify({"success": False, "error": "Select KP/Nadi approximation or Lahiri ayanamsha."}), 400
        try:
            latitude = float(payload.get("latitude"))
            longitude = float(payload.get("longitude"))
            days = int(payload.get("days") or 1) if mode == "date" else 1
            pytz.timezone(timezone_name)
        except (TypeError, ValueError, pytz.UnknownTimeZoneError):
            return jsonify({"success": False, "error": "Enter valid coordinates, day count and timezone."}), 400

        if mode == "samvat":
            rows = find_panchang_period(
                payload.get("vikram_samvat"),
                str(payload.get("hindu_month") or ""),
                str(payload.get("paksha") or "Both"),
                latitude, longitude, timezone_name, place, ayanamsha
            )
        else:
            rows = generate_panchang(
                start_date, days, latitude, longitude, timezone_name, place, ayanamsha
            )
        return jsonify({
            "success": True,
            "place": place,
            "timezone": timezone_name,
            "ayanamsha": "KP (Nadi approximation)" if ayanamsha.lower() == "kp" else "Lahiri",
            "hindu_month_system": "Amanta",
            "rows": rows
        })
    except Exception as exc:
        app.logger.exception("Panchang calculation failed")
        return jsonify({"success": False, "error": str(exc)}), 500

@app.route("/natal")
def natal_entry():
    # Separate Natal entry page. Existing Natal workspace remains unchanged.
    return render_template("natal_entry.html")

@app.route("/horary_entry")
def horary_entry():
    # Horary-only entry route. Keep it independent of Natal and Transit routes.
    # Always pass the KP-249 variable expected by horary_entry.html; if the
    # optional preview table cannot be built, render the page with an empty list
    # instead of returning Flask HTTP 500.
    try:
        kp_249_rows = build_kp_249_table() or []
    except Exception:
        app.logger.exception("Horary entry: unable to build KP-249 preview rows")
        kp_249_rows = []
    return render_template("horary_entry.html", kp_249_rows=kp_249_rows)

@app.route("/software")
def software():
    return render_template("software.html")

@app.route("/software_demo_request", methods=["POST"])
def software_demo_request():
    try:
        data = request.json
        lead_file = os.path.join(CONSULTATION_DIR, "software_leads.json")
        if os.path.exists(lead_file):
            with open(lead_file, "r", encoding="utf-8") as f:
                leads = json.load(f)
        else:
            leads = []
        leads.append({
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "name": data.get("name", ""),
            "email": data.get("email", ""),
            "mobile": data.get("mobile", ""),
            "city": data.get("city", ""),
            "software": data.get("software", "")
        })
        with open(lead_file, "w", encoding="utf-8") as f:
            json.dump(leads, f, indent=2, ensure_ascii=False)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})

@app.route("/sutracard")
def sutracard():
    return render_template("sutracard.html")

@app.route("/numerology")
def numerology():
    return render_template("numerology.html")

@app.route("/transit_workspace")
def transit_workspace():
    return render_template("transit_workspace.html")

@app.route("/workspace_horasoft")
def workspace_horasoft():
    return render_template("workspace_horasoft.html")

# -------------------------------
# WORKSPACE
# -------------------------------

# ============================================================
# SUTRA MATCH MAKING V1
# ADDITIVE MODULE ONLY
# Existing Natal / Transit / Horary engines remain frozen.
# ============================================================


# ============================================================
# END SUTRA MATCH MAKING V1
# ============================================================

@app.route("/workspace")
def workspace():
    data = load_workspace_cache()
    if not data:
        return redirect("/")

    # Current R/P baseline = the moment this workspace is generated.
    # It is deliberately independent of the natal/BTR birth datetime.
    timezone = session.get("natal_timezone") or data.get("timezone") or "Asia/Kolkata"
    tz = pytz.timezone(timezone)
    session["transit_workspace_generated_at"] = datetime.now(tz).strftime("%d-%m-%Y %H:%M:%S")
    return render_template("workspace.html")

@app.route("/kp_249_table")
def kp_249_table():
    """Display the live KP-249 table generated by the shared chart engine."""
    rows = build_kp_249_table()
    return render_template("kp_249_table.html", rows=rows)


@app.route("/horary_workspace")
def horary_workspace():
    data = load_horary_cache()
    if not data:
        return redirect("/")
    return render_template("horary_workspace.html")

@app.route("/horary_workspace_data")
def horary_workspace_data():
    data = load_horary_cache() or {}

    # HORARY-ONLY GRID REFRESH:
    # Rebuild the grid from the saved Horary inputs on every workspace-data
    # request. Older horary_workspace.json files may contain a pre-patch kp_grid;
    # returning that cached list unchanged would leave the UI showing old values.
    # This deliberately uses only the saved Horary number, local date/time,
    # timezone and coordinates. It never reads or changes the Natal cache.
    refresh_error = None
    try:
        number = int(data.get("horary_number") or data.get("number") or 0)
        lat = float(data.get("latitude"))
        lon = float(data.get("longitude"))
        timezone_name = str(data.get("timezone") or "Asia/Kolkata")
        raw_dt = str(
            data.get("horary_datetime")
            or data.get("birth_datetime")
            or ""
        ).strip()

        parsed_dt = None
        for fmt in (
            "%d-%m-%Y %H:%M:%S",
            "%d-%m-%Y %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ):
            try:
                parsed_dt = datetime.strptime(raw_dt, fmt)
                break
            except ValueError:
                continue

        if not (1 <= number <= 249):
            raise ValueError("Saved Horary number is missing or invalid.")
        if parsed_dt is None:
            raise ValueError("Saved Horary date/time is missing or invalid.")
        if not (-90 < lat < 90) or not (-180 <= lon <= 180):
            raise ValueError("Saved Horary coordinates are missing or invalid.")

        local_tz = pytz.timezone(timezone_name)
        try:
            localized_dt = local_tz.localize(parsed_dt, is_dst=None)
        except pytz.AmbiguousTimeError:
            localized_dt = local_tz.localize(parsed_dt, is_dst=False)
        except pytz.NonExistentTimeError:
            raise ValueError(
                "Saved Horary local time does not exist in its timezone."
            )

        dt_utc = localized_dt.astimezone(pytz.utc).replace(tzinfo=None)
        fresh_result = build_horary_chart(number, dt_utc, lat, lon)
        fresh_grid = fresh_result.get("kp_grid")

        if not isinstance(fresh_grid, list) or not fresh_grid:
            raise ValueError("Horary engine returned an empty Sutra Grid.")

        # Update only the cached grid and its refresh metadata. Other saved
        # chart payloads are left untouched; the same saved inputs are used.
        data["kp_grid"] = fresh_grid
        data["horary_grid_engine_refresh"] = "dynamic"
        data["horary_grid_refresh_error"] = ""
        save_horary_cache(data)
        session["horary_workspace"] = data
        session["horary_kp_grid"] = fresh_grid
        print(
            "HORARY SUTRA GRID REFRESHED:",
            {"number": number, "rows": len(fresh_grid), "datetime": raw_dt}
        )
    except Exception as exc:
        refresh_error = str(exc)
        # Preserve the saved chart if an old record lacks enough metadata to
        # recalculate. Make the reason visible instead of silently pretending
        # stale rows are freshly calculated.
        print("HORARY SUTRA GRID REFRESH WARNING:", repr(exc))

    # Display metadata is derived from this Horary record's own coordinates.
    # Never borrow Natal coordinates or Natal Sutra Grid rows.
    if data.get("latitude") is not None and data.get("longitude") is not None:
        data.setdefault("latitude_dms", _format_coordinate_dms(data["latitude"], "latitude"))
        data.setdefault("longitude_dms", _format_coordinate_dms(data["longitude"], "longitude"))
        data.setdefault("latitude_display", _format_horasoft_coordinate(data["latitude"], "latitude"))
        data.setdefault("longitude_display", _format_horasoft_coordinate(data["longitude"], "longitude"))
        data.setdefault("coordinate_format", "DMS_DISPLAY_DECIMAL_CALCULATION")

    if refresh_error:
        data["horary_grid_warning"] = (
            "Sutra Grid could not be recalculated from the saved Horary inputs: "
            + refresh_error
        )
    elif not isinstance(data.get("kp_grid"), list) or not data.get("kp_grid"):
        data["horary_grid_warning"] = (
            "Horary Sutra Grid is missing. Regenerate the Horary chart."
        )
    else:
        data.pop("horary_grid_warning", None)

    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response

def _repair_natal_rahu_grid_row(rows, planet_rows):
    """Repair only Rahu's Natal planet_houses field from canonical Rasi signs.

    The workspace cache may contain a pre-fix grid. When Rahu and another
    planet share the same canonical Rasi sign, Rahu inherits that planet's
    current planet_houses. This is Natal workspace response shaping only;
    it does not alter the Horary cache, Horary builder, Ketu row, or other
    Rahu columns (star/sub significations).
    """
    if not isinstance(rows, list) or not isinstance(planet_rows, list):
        return rows

    def house_set(value):
        if isinstance(value, (list, tuple, set)):
            items = value
        else:
            items = str(value or "").split(",")
        result = set()
        for item in items:
            try:
                house = int(str(item).strip())
                if 1 <= house <= 12:
                    result.add(house)
            except (TypeError, ValueError):
                continue
        return result

    signs = {}
    for item in planet_rows:
        if not isinstance(item, dict):
            continue
        name = str(item.get("planet") or item.get("name") or "").strip()
        try:
            sign = int(item.get("sign_num"))
        except (TypeError, ValueError):
            continue
        if name and 1 <= sign <= 12:
            signs[name.casefold()] = sign

    rahu_sign = signs.get("rahu")
    if rahu_sign is None:
        return rows

    grid_by_name = {
        str(row.get("planet", "")).strip().casefold(): row
        for row in rows if isinstance(row, dict)
    }
    rahu_row = grid_by_name.get("rahu")
    if rahu_row is None:
        return rows

    houses = house_set(rahu_row.get("planet_houses"))
    for name, sign in signs.items():
        if name in ("rahu", "ketu") or sign != rahu_sign:
            continue
        conjunct_row = grid_by_name.get(name)
        if conjunct_row:
            houses.update(house_set(conjunct_row.get("planet_houses")))

    rahu_row["planet_houses"] = ",".join(str(h) for h in sorted(houses))
    return rows


@app.route("/workspace_data")
def workspace_data():

    cache = load_workspace_cache() or {}

    # Recover optional person profile captured on the landing page.
    # These fields are descriptive only and never participate in calculations.
    if "person_name" not in cache:
        cache["person_name"] = session.get("person_name", "")
    if "gender" not in cache:
        cache["gender"] = session.get("gender", "")

    # Recover Natal data from the current Flask session if an older
    # cache is missing fields. This is the critical bridge for the
    # Planets and Numerology panels.
    birth_dt = cache.get("birth_datetime") or session.get(
        "natal_birth_datetime", ""
    )

    planets = (
        cache.get("planets")
        or cache.get("natal_table")
        or session.get("natal_planets", [])
        or []
    )

    # Separate Horosoft-compatible display payload. Never overwrite the
    # frozen Natal/Lahiri `planets` payload.
    horosoft_planets = (
        cache.get("horosoft_planets")
        or session.get("natal_horosoft_planets", [])
        or []
    )
    if not cache.get("horosoft_planets") and horosoft_planets:
        cache["horosoft_planets"] = horosoft_planets

    if not cache.get("birth_datetime") and birth_dt:
        cache["birth_datetime"] = birth_dt

    if not cache.get("planets"):
        cache["planets"] = planets

    if not cache.get("natal_table"):
        cache["natal_table"] = planets

    if not cache.get("natal_chart"):
        cache["natal_chart"] = session.get("natal_chart", {})

    if not cache.get("lagna_chart_workspace"):
        cache["lagna_chart_workspace"] = session.get(
            "natal_lagna_chart_workspace", {}
        )

    if not cache.get("bhav_chart"):
        cache["bhav_chart"] = session.get(
            "natal_bhav_chart", {}
        )

    if not cache.get("cusps"):
        cache["cusps"] = session.get("natal_cusps", [])

    if not cache.get("kp_249"):
        cache["kp_249"] = session.get("natal_kp249", [])

    if not cache.get("kp_grid"):
        cache["kp_grid"] = session.get("natal_kp_grid", [])

    # Keep the Sutra Grid explicitly recoverable even when older cache
    # records contain an empty horosoft_kp_grid.
    if not cache.get("horosoft_kp_grid") and cache.get("kp_grid"):
        cache["horosoft_kp_grid"] = cache.get("kp_grid")

    if not cache.get("running_dasa"):
        cache["running_dasa"] = session.get(
            "natal_running_dasa", ""
        )

    if not cache.get("current_dasa"):
        cache["current_dasa"] = session.get(
            "natal_current_dasa", {}
        )

    if not cache.get("asc_ruling"):
        cache["asc_ruling"] = session.get(
            "natal_asc_ruling", ""
        )

    if not cache.get("moon_ruling"):
        cache["moon_ruling"] = session.get(
            "natal_moon_ruling", ""
        )

    if not cache.get("day_lord"):
        cache["day_lord"] = session.get(
            "natal_day_lord", ""
        )

    # Preserve/recover the established Numerology calculation.
    numerology = cache.get("numerology") or session.get(
        "natal_numerology", {}
    )

    # Natal R/P must always follow the authoritative Natal chart. This also
    # repairs older caches whose R/P object was generated with a stale Ascendant.
    authoritative_natal_ruling = _authoritative_natal_ruling(cache)
    if authoritative_natal_ruling:
        cache["natal_ruling_planets"] = authoritative_natal_ruling
        cache["asc_ruling"] = authoritative_natal_ruling.get("asc_display", cache.get("asc_ruling", ""))
        cache["moon_ruling"] = authoritative_natal_ruling.get("moon_display", cache.get("moon_ruling", ""))
        cache["moon_sign_lord"] = authoritative_natal_ruling.get("moon_lrd", cache.get("moon_sign_lord", ""))
        cache["day_lord"] = authoritative_natal_ruling.get("day_lord", cache.get("day_lord", ""))
        session["natal_ruling_planets"] = authoritative_natal_ruling
        session["natal_asc_ruling"] = cache["asc_ruling"]
        session["natal_moon_ruling"] = cache["moon_ruling"]
        session["natal_day_lord"] = cache["day_lord"]

    birth_date = ""
    birth_time = ""

    if birth_dt:
        parts = str(birth_dt).strip().split()
        if parts:
            birth_date = parts[0]
        if len(parts) >= 2:
            birth_time = parts[1]

    # Recover missing Birth Details display fields from the existing canonical
    # birth datetime and coordinates. These values do not alter calculations.
    cache_lat = cache.get("latitude", session.get("natal_latitude", ""))
    cache_lon = cache.get("longitude", session.get("natal_longitude", ""))
    existing_place = cache.get("place") if _has_value(cache.get("place")) else session.get("natal_place", "")
    birth_place = _derive_birth_place(existing_place, cache_lat, cache_lon)
    existing_timezone = cache.get("timezone") if _has_value(cache.get("timezone")) else session.get("natal_timezone", "")
    birth_timezone = existing_timezone if _has_value(existing_timezone) else "Asia/Kolkata"
    if birth_place and not cache.get("place"):
        cache["place"] = birth_place
    if not cache.get("timezone"):
        cache["timezone"] = birth_timezone

    sidereal_time = (
        cache.get("sidereal_time") if _has_value(cache.get("sidereal_time"))
        else session.get("natal_sidereal_time", "")
    )
    if not sidereal_time and birth_dt and str(cache_lat).strip() and str(cache_lon).strip():
        sidereal_time = _format_local_sidereal_time(
            birth_dt, cache_lat, cache_lon, birth_timezone
        )
        if sidereal_time:
            cache["sidereal_time"] = sidereal_time
            session["natal_sidereal_time"] = sidereal_time

    if not numerology and birth_date:
        try:
            numerology = generate_numerology(
                dob=birth_date,
                start_year=datetime.now().year,
                end_year=datetime.now().year + 5
            )
            cache["numerology"] = numerology
            session["natal_numerology"] = numerology
        except Exception as e:
            print("WORKSPACE NUMEROLOGY RECOVERY:", e)
            numerology = {}

    # Persist only the recovered Natal state.
    if cache:
        save_workspace_cache(cache)

    planets = cache.get("planets") or cache.get("natal_table") or []

    print("WORKSPACE CACHE LOADED:", cache.keys())
    print(
        "WORKSPACE DATA RECOVERY:",
        {
            "birth_datetime": birth_dt,
            "birth_date": birth_date,
            "birth_time": birth_time,
            "planets_count": (
                len(planets)
                if isinstance(planets, list)
                else 0
            ),
            "numerology_present": bool(numerology)
        }
    )

    # Rebuild the Natal Sutra Grid from the current cached chart inputs rather
    # than trusting potentially stale grid rows from an older app version.
    # This is a grid-only refresh: it does not recalculate planet positions,
    # cusps, charts, or any Transit/Horary state.
    sutra_grid = []
    try:
        raw_cusps = cache.get("cusps") or session.get("natal_cusps") or []
        raw_asc_sign = cache.get("asc_sign") or session.get("natal_asc_sign")
        if isinstance(raw_cusps, (list, tuple)) and len(raw_cusps) >= 12 and raw_asc_sign:
            cusps_for_grid = [_cusp_longitude(c) for c in raw_cusps[:12]]
            asc_sign_for_grid = int(raw_asc_sign)
            internal_planets = {}
            sign_house_for_grid = {}
            cusp_house_for_grid = {}
            planet_rows = planets.values() if isinstance(planets, dict) else planets
            for row in planet_rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("planet") or row.get("name") or "").strip()
                if not name:
                    continue
                raw_long = row.get("longitude", row.get("long"))
                if raw_long is None:
                    continue
                longitude = float(raw_long) % 360.0
                sign_num = int(row.get("sign_num") or get_sign_num(longitude))
                internal_planets[name] = {
                    "long": longitude,
                    "sign_num": sign_num,
                    "star": row.get("star") or row.get("star_lord") or row.get("stl"),
                    "sub": row.get("sub") or row.get("sub_lord") or row.get("sl"),
                }
                sign_house_for_grid[name] = ((sign_num - asc_sign_for_grid) % 12) + 1
                cusp_house_for_grid[name] = get_house_from_cusps(longitude, cusps_for_grid)
            if internal_planets:
                owners_for_grid = build_natal_cusp_house_owners(cusps_for_grid)
                sutra_grid = build_kp_grid(
                    internal_planets,
                    sign_house_for_grid,
                    cusp_house_for_grid,
                    owners_for_grid,
                    asc_sign_for_grid,
                    cusps=cusps_for_grid,
                )
    except Exception as exc:
        print("WORKSPACE SUTRA GRID REBUILD FAILED:", repr(exc))

    # Fallback only when older cache data lacks enough chart inputs to rebuild.
    if not sutra_grid:
        sutra_grid = (
            cache.get("kp_grid")
            or session.get("natal_kp_grid", [])
            or cache.get("horosoft_kp_grid")
            or []
        )
    # Keep all grid aliases on the same freshly generated rows.
    if sutra_grid:
        cache["kp_grid"] = sutra_grid
        cache["natal_kp_grid"] = sutra_grid
        cache["horosoft_kp_grid"] = sutra_grid
        session["natal_kp_grid"] = sutra_grid
        save_workspace_cache(cache)

    return jsonify({
        **cache,

        # Explicit aliases used by Numerology.
        "birth_date": birth_date,
        "birthDate": birth_date,
        "dob": birth_date,

        "birth_time": birth_time,
        "birthTime": birth_time,

        "birth_datetime": birth_dt,
        "birthDatetime": birth_dt,
        "birth_datetime_display": birth_dt,

        # Complete Birth Details panel fields.
        "place": birth_place or "—",
        "birth_place": birth_place or "—",
        "pob": birth_place or "—",
        "timezone": birth_timezone or "Asia/Kolkata",
        "time_zone": birth_timezone or "Asia/Kolkata",
        "sidereal_time": sidereal_time or "—",
        "siderealTime": sidereal_time or "—",

        # Optional profile aliases used by all workspace UIs.
        "person_name": cache.get("person_name") or session.get("person_name", ""),
        "gender": cache.get("gender") or session.get("gender", ""),

        # Current R/P baseline is the Natal chart generation timestamp.
        "natal_generated_at": (
            session.get("natal_generated_at")
            or cache.get("natal_generated_at")
            or ""
        ),

        # Explicit aliases used by Planets panel.
        "planets": planets,
        "natal_table": cache.get("natal_table") or planets,
        "horosoft_planets": cache.get("horosoft_planets") or horosoft_planets,

        # Dasa compatibility aliases remain separate from the canonical
        # Sutra Grid. The grid aliases are assigned once below from sutra_grid.
        "dasa_tree": cache.get("horosoft_dasa_tree") or cache.get("dasa_tree", []),
        "vimshottari_rows": cache.get("horosoft_vimshottari_rows") or cache.get("vimshottari_rows", []),
        "current_dasa": cache.get("horosoft_current_dasa") or cache.get("current_dasa", {}),
        "horosoft_dasa_tree": cache.get("horosoft_dasa_tree", []),
        "horosoft_vimshottari_rows": cache.get("horosoft_vimshottari_rows", []),
        "horosoft_current_dasa": cache.get("horosoft_current_dasa", {}),

        "latitude": float(cache.get("latitude", 0) or 0),
        "longitude": float(cache.get("longitude", 0) or 0),

        # Keep the corrected Horosoft Dasa as the primary workspace source,
        # but always fall back to the frozen Natal Dasa payload when the
        # Horosoft cache is empty.
        "dasa_tree": (
            cache.get("horosoft_dasa_tree")
            or cache.get("dasa_tree")
            or session.get("natal_dasa_tree", [])
        ),
        "vimshottari_rows": (
            cache.get("horosoft_vimshottari_rows")
            or cache.get("vimshottari_rows")
            or session.get("natal_vimshottari_rows", [])
        ),
        "current_dasa": (
            cache.get("horosoft_current_dasa")
            or cache.get("current_dasa")
            or session.get("natal_current_dasa", {})
        ),

        # Canonical Sutra Grid aliases. Both frontend paths receive the
        # same non-empty authoritative rows.
        "kp_grid": sutra_grid,
        "horosoft_kp_grid": sutra_grid,
        "natal_kp_grid": sutra_grid,

        "numerology": numerology or {}
    })

# ---------------------------------------------------------------
# CLIENT-FACING NATAL BIRTH REPORT
# ---------------------------------------------------------------
@app.route("/natal_report")
def natal_report():
    cache = load_workspace_cache() or {}
    if not cache and not session.get("natal_workspace_ready"):
        return redirect("/")
    report = build_natal_report_payload(cache, session)
    return render_template(
        "natal_report.html",
        report=report,
        autoprint=request.args.get("autoprint", "0") == "1"
    )


@app.route("/natal_report_pdf")
def natal_report_pdf():
    cache = load_workspace_cache() or {}
    if not cache and not session.get("natal_workspace_ready"):
        return redirect("/")
    report = build_natal_report_payload(cache, session)
    try:
        from weasyprint import HTML
        html = render_template("natal_report.html", report=report, autoprint=False)
        pdf_bytes = HTML(
            string=html,
            base_url=app.root_path
        ).write_pdf()
        safe_name = (report.get("person_name") or "Birth_Chart").strip().replace(" ", "_")
        return send_file(
            BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{safe_name}_SutraJyotish_Birth_Chart.pdf"
        )
    except ImportError:
        return jsonify({
            "success": False,
            "error": "WeasyPrint is not installed. Use Print / Save PDF from the report page."
        }), 503
    except Exception as exc:
        print("NATAL REPORT PDF ERROR:", exc)
        return jsonify({"success": False, "error": str(exc)}), 500


# -------------------------------
# GENERATE  ← BUG FIX: all chart code now correctly inside natal block
# -------------------------------
@app.route("/generate", methods=["POST"])
def generate():
    try:
        mode = request.form.get("mode", "natal").strip().lower()

        print("=" * 60)
        print("MODE =", mode)
        print("=" * 60)

        # -----------------------------------------------
        # NATAL MODE
        # -----------------------------------------------
        if mode == "natal":
            # Optional client profile. Stored once in session/cache so it is
            # available to Natal, Transit and other downstream workspaces.
            # It is intentionally excluded from all astronomical calculations.
            person_name = request.form.get("person_name", "").strip()
            gender = request.form.get("gender", "").strip()
            session["person_name"] = person_name
            session["gender"] = gender

            dob = request.form.get("dob", "")
            tob = request.form.get("tob", "")
            place = request.form.get("place", "")
            lat = request.form.get("lat", "")
            lon = request.form.get("lon", "")

            coordinate_source = "city"
            if lat and lon:
                lat, lon = _coordinate_pair_from_request(lat, lon)
                coordinate_source = "manual"
            else:
                geo_lat, geo_lon = get_lat_lon_from_place(place)
                if geo_lat is not None and geo_lon is not None:
                    lat = float(geo_lat)
                    lon = float(geo_lon)
                else:
                    raise ValueError("Please enter either Place or Lat/Lon")

            timezone = request.form.get("timezone")
            if not timezone:
                timezone = "Asia/Kolkata"

            # HoraSoft-compatible Natal clock mode. The Natal form defaults
            # to Standard Time, which uses the location's standard UTC offset
            # rather than applying daylight-saving time to the historical date.
            time_mode = (request.form.get("time_mode") or "standard").strip().lower()
            standard_time = (time_mode == "standard")

            # Recover a client-facing place label when coordinates are supplied
            # but Place is blank; coordinates themselves remain authoritative.
            place = _derive_birth_place(place, lat, lon)
            latitude_display = _format_horasoft_coordinate(lat, "latitude")
            longitude_display = _format_horasoft_coordinate(lon, "longitude")
            print("COORDINATE SOURCE =", coordinate_source)
            print("LATITUDE HORASOFT =", latitude_display)
            print("LONGITUDE HORASOFT =", longitude_display)

            if not tob:
                raise ValueError("Time of Birth is required")

            # --------------------------------------------------
            # INPUT NORMALIZATION (NATAL)
            # --------------------------------------------------
            # The UI may submit DD/MM/YYYY (for example 26/10/1972),
            # while the frozen chart engine uses DD-MM-YYYY. Normalize
            # the date here so ALL existing downstream Natal logic keeps
            # receiving the canonical format. Accept ISO as well.
            dob = str(dob or "").strip()
            tob = str(tob or "").strip()

            _date_value = None
            _last_date_error = None
            for _dfmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
                try:
                    _date_value = datetime.strptime(dob, _dfmt)
                    break
                except ValueError as _exc:
                    _last_date_error = _exc

            if _date_value is None:
                raise ValueError(
                    f"Unsupported birth date: {dob!r}. "
                    "Use DD/MM/YYYY, DD-MM-YYYY or YYYY-MM-DD."
                ) from _last_date_error

            dob = _date_value.strftime("%d-%m-%Y")

            _time_value = None
            _last_time_error = None
            for _tfmt in ("%H:%M:%S", "%H:%M"):
                try:
                    _time_value = datetime.strptime(tob, _tfmt)
                    break
                except ValueError as _exc:
                    _last_time_error = _exc

            if _time_value is None:
                raise ValueError(
                    f"Unsupported birth time: {tob!r}. "
                    "Use HH:MM or HH:MM:SS in 24-hour format."
                ) from _last_time_error

            tob = (
                _time_value.strftime("%H:%M:%S")
                if len(tob.split(":")) == 3
                else _time_value.strftime("%H:%M")
            )

            print("FINAL DOB =", dob)
            print("FINAL TOB =", tob)
            print("LAT SENT =", lat)
            print("LON SENT =", lon)

            # Compatibility with both engine signatures:
            # newer engine versions accept standard_time; older deployed
            # copies accept only (dob, tob, lat, lon, timezone).
            try:
                result = generate_charts(
                    dob, tob, lat, lon, timezone,
                    standard_time=standard_time
                )
            except TypeError as _engine_type_error:
                if "unexpected keyword argument 'standard_time'" not in str(_engine_type_error):
                    raise
                print("ENGINE COMPAT: generate_charts does not accept standard_time; retrying with legacy signature")
                result = generate_charts(dob, tob, lat, lon, timezone)
            sidereal_time = result.get("sidereal_time", "") or _format_local_sidereal_time(
                f"{dob} {tob}", lat, lon, timezone, standard_time=standard_time
            )
            result["sidereal_time"] = sidereal_time
            result["latitude_display"] = latitude_display
            result["longitude_display"] = longitude_display
            result["coordinate_source"] = coordinate_source
            # Exact local timestamp at which the successful NATAL chart was generated.
            natal_generated_at = datetime.now(pytz.timezone(timezone)).strftime("%d-%m-%Y %H:%M:%S")
            birth_dt_local = datetime.strptime(f"{dob} {tob}", "%d-%m-%Y %H:%M:%S") if len(tob.split(":")) == 3 else datetime.strptime(f"{dob} {tob}", "%d-%m-%Y %H:%M")
            ruling = _ruling_planet_details(result, birth_dt_local)

            # CURRENT R/P baseline: the exact local date/time at which this
            # Natal chart was generated.  This is intentionally different from
            # Natal/Birth R/P, which is calculated from the birth datetime.
            generated_dt_local = datetime.strptime(natal_generated_at, "%d-%m-%Y %H:%M:%S")
            current_ruling_at_generation = _ruling_planet_details(
                generate_charts(
                    generated_dt_local.strftime("%d-%m-%Y"),
                    generated_dt_local.strftime("%H:%M:%S"),
                    lat, lon, timezone
                ),
                generated_dt_local
            )
            current_ruling_at_generation["datetime"] = natal_generated_at

            print("ASC SIGN =", result.get("asc_sign"))
            print("ASC DEGREE =", result.get("asc_degree"))
            print("================================")
            print("PLACE =", request.form.get("place"))
            print("LAT =", request.form.get("lat"))
            print("LON =", request.form.get("lon"))
            print("TZ =", request.form.get("timezone"))
            print("================================")
            print("RESULT KEYS:", result.keys())
            print("LAGNA:", result.get("lagna_chart"))
            print("WORKSPACE LAGNA:", result.get("lagna_chart_workspace"))
            print("BHAV:", result.get("bhav_chart"))

            current_dasa = result.get("current_dasa", {})
            if isinstance(current_dasa, dict):
                session["natal_running_dasa"] = " ".join([
                    str(current_dasa.get("maha", "")),
                    str(current_dasa.get("antar", "")),
                    str(current_dasa.get("pratyantar", ""))
                ]).strip()
            else:
                session["natal_running_dasa"] = str(current_dasa)

            # SESSION STORAGE
            session["natal_planets"] = result.get("planets", [])
            session["natal_horosoft_planets"] = result.get("horosoft_planets", [])
            session["natal_chart"] = result.get("lagna_chart", {})
            session["natal_lagna_chart_workspace"] = result.get("lagna_chart_workspace", {})
            session["natal_table"] = result.get("planets", [])
            session["natal_cusps"] = result.get("cusps", [])
            session["natal_kp249"] = result.get("kp_249", [])
            session["natal_bhav_chart"] = result.get("bhav_chart", {})
            session["natal_kp_grid"] = result.get("kp_grid", [])
            session["transit_chart"] = result.get("lagna_chart_workspace", {})
            session["natal_birth_datetime"] = f"{dob} {tob}"
            # Immutable original birth datetime used by the Natal/Birth R/P header.
            # BTR Time Tool may change natal_birth_datetime, but must not change this value.
            session["natal_original_birth_datetime"] = f"{dob} {tob}"
            session["natal_generated_at"] = natal_generated_at
            session["natal_latitude"] = lat
            session["natal_longitude"] = lon
            session["natal_latitude_display"] = latitude_display
            session["natal_longitude_display"] = longitude_display
            session["natal_coordinate_source"] = coordinate_source
            session["natal_place"] = place
            session["natal_timezone"] = timezone
            session["natal_sidereal_time"] = sidereal_time
            # Transit Workspace needs the natal Ascendant explicitly. Keep this
            # transit-session field separate from all Natal/Horary calculations.
            session["natal_asc_sign"] = result.get("asc_sign")

            session["natal_ruling_planets"] = ruling
            # Keep Current R/P anchored to the actual Natal chart generation
            # timestamp. Navigator controls may subsequently move this value.
            session["current_ruling_planets"] = current_ruling_at_generation
            session["natal_asc_ruling"] = ruling["asc_display"]
            session["natal_moon_ruling"] = ruling["moon_display"]
            session["natal_day_lord"] = ruling["day_lord"]
            session["natal_numerology_birth_date"] = dob
            session["natal_workspace_ready"] = True

            # --------------------------------------------------
            # NUMEROLOGY ENGINE
            # --------------------------------------------------
            current_year = datetime.now().year

            numerology = generate_numerology(
                dob=dob,
                start_year=current_year,
                end_year=current_year + 5
            )
            session["natal_numerology"] = numerology
            session["natal_current_dasa"] = result.get("current_dasa", {})
            session["natal_dasa_tree"] = (
                result.get("horosoft_dasa_tree")
                or result.get("dasa_tree", [])
            )
            session["natal_vimshottari_rows"] = (
                result.get("horosoft_vimshottari_rows")
                or result.get("vimshottari_rows", [])
            )
            workspace_payload = {
                "birth_datetime": f"{dob} {tob}",
                "natal_generated_at": natal_generated_at,
                "latitude": lat,
                "longitude": lon,
                "place": place,
                "timezone": timezone,
                "time_mode": time_mode,
                "standard_time": standard_time,
                "sidereal_time": sidereal_time,
                "natal_chart": result.get("lagna_chart", {}),
                "lagna_chart_workspace": result.get("lagna_chart_workspace", {}),
                "bhav_chart": result.get("bhav_chart", {}),
                "planets": result.get("planets", []),
                "natal_table": result.get("planets", []),
                "horosoft_planets": result.get("horosoft_planets", []),
                "horosoft_kp_grid": result.get("horosoft_kp_grid") or result.get("kp_grid", []),
                "horosoft_dasa_tree": result.get("horosoft_dasa_tree", []),
                "horosoft_vimshottari_rows": result.get("horosoft_vimshottari_rows", []),
                "horosoft_current_dasa": result.get("horosoft_current_dasa", {}),
                "cusps": result.get("cusps", []),
                "kp_249": result.get("kp_249", []),
                "kp_grid": result.get("kp_grid", []),
                "running_dasa": session.get("natal_running_dasa", ""),
                "current_dasa": result.get("current_dasa", {}),
                "asc_ruling": ruling["asc_display"],
                "moon_ruling": ruling["moon_display"],
                "moon_sign_lord": ruling["moon_lrd"],
                "day_lord": ruling["day_lord"],
                "natal_ruling_planets": ruling,
                # Current R/P starts at the exact time this Natal chart was
                # generated. The navigator can subsequently move it by time.
                "current_ruling_planets": current_ruling_at_generation,
                "vimshottari_rows": result.get("vimshottari_rows", []),
                "dasa_tree": result.get("dasa_tree", []),
                # Extra stat-pill fields
                "asc_sign": result.get("asc_sign", ""),

                "house_signs": result.get("house_signs", {}),

                "asc_degree": result.get("asc_degree", 0),
                "moon_sign": result.get("moon_sign", ""),
                "moon_nakshatra": result.get("moon_nakshatra", ""),
                "sun_sign": result.get("sun_sign", ""),
                "ayanamsa_value": result.get("ayanamsa_value", ""),
                # Optional profile fields captured at entry; non-astronomical.
                "person_name": person_name,
                "gender": gender,
                "numerology": numerology
            }
            save_workspace_cache(workspace_payload)

            # IMPORTANT: /generate is the Natal calculation endpoint.
            # The commercial landing page is served only by /. After a
            # successful Natal generation, continue to the existing Natal
            # workspace so the calculated session/cache data is rendered by
            # the unchanged workspace flow.
            return redirect("/workspace")

        # -----------------------------------------------
        # NUMEROLOGY MODE
        # -----------------------------------------------
        elif mode == "numerology":

            print("=" * 60)
            print("RUNNING NUMEROLOGY")
            print("=" * 60)

            # Version 5.1
            # Open the existing Numerology page.
            return redirect("/numerology")

        # -----------------------------------------------
        # HORARY MODE
        # -----------------------------------------------
        elif mode == "horary":

            question = request.form.get("question", "")
            value = str(request.form.get("horary_number", "")).strip() 
            if not value:
                raise ValueError("Please enter Horary Number (1-249)")

            number = int(value)
            place = request.form.get("horary_place", "")

            geo_lat, geo_lon = get_lat_lon_from_place(place)
            if geo_lat is None:
                raise ValueError("Unable to detect place")

            lat = geo_lat
            lon = geo_lon

            horary_timezone = request.form.get("horary_timezone")
            if not horary_timezone:
                horary_timezone = "Asia/Kolkata"

            horary_dob = request.form.get("horary_dob")
            horary_time = request.form.get("horary_time")

            LOCAL_TZ = pytz.timezone(horary_timezone)

            # HORARY TIME FIX: the Horary form now uses HH:MM:SS.
            # Accept both HH:MM:SS and the older HH:MM format so existing
            # clients remain compatible.
            horary_dob = str(horary_dob or "").strip()
            horary_time = str(horary_time or "").strip()
            if not horary_dob:
                raise ValueError("Horary date is required. Use DD-MM-YYYY.")
            if not horary_time:
                raise ValueError("Horary time is required. Use HH:MM:SS in 24-hour format.")

            dt_local = None
            last_error = None
            for time_fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
                try:
                    dt_local = datetime.strptime(
                        f"{horary_dob} {horary_time}", time_fmt
                    )
                    break
                except ValueError as exc:
                    last_error = exc

            if dt_local is None:
                raise ValueError(
                    "Invalid Horary date/time. Use DD-MM-YYYY HH:MM:SS in 24-hour format."
                ) from last_error
            dt_localized = LOCAL_TZ.localize(dt_local)
            dt_utc = dt_localized.astimezone(pytz.utc).replace(tzinfo=None)

            result = build_horary_chart(number, dt_utc, lat, lon)
            session["horary_workspace"] = result

            session["horary_mode"] = True
            session["horary_chart"] = result.get("lagna_chart", {})
            session["horary_kp_grid"] = result.get("kp_grid", [])

            result["horary_result"] = {
                "question": question,
                "number": number,
                "sign": result["asc_sign"],
                "degree": result["asc_degree"]
            }

            # Persist the COMPLETE Horary engine result, not a hand-picked subset.
            # This keeps KP grids, Vimshottari tree/rows, ruling metadata, chart
            # aliases, and future engine fields available when reopening a save.
            horary_payload = {
                **result,
                "question": question,
                "horary_number": number,
                "place": place,
                "horary_place": place,
                "birth_datetime": f"{horary_dob} {horary_time}",
                "horary_datetime": f"{horary_dob} {horary_time}",
                "timezone": horary_timezone,
                "latitude": float(lat),
                "longitude": float(lon),
                "latitude_dms": _format_coordinate_dms(lat, "latitude"),
                "longitude_dms": _format_coordinate_dms(lon, "longitude"),
                "latitude_display": _format_horasoft_coordinate(lat, "latitude"),
                "longitude_display": _format_horasoft_coordinate(lon, "longitude"),
                "coordinate_format": "DMS_DISPLAY_DECIMAL_CALCULATION",
                "horary_engine_version": "2026-10-21-grid-coordinate-fix-v1",
                "natal_chart": result.get("lagna_chart", {}),
                "lagna_chart_workspace": result.get("lagna_chart_workspace", {}),
                "bhav_chart": result.get("bhav_chart", {}),
                "planets": result.get("planets", []),
                "natal_table": result.get("planets", []),
                "cusps": result.get("cusps", []),
                "kp_249": result.get("kp_249", []),
                "kp_grid": result.get("kp_grid", []),
                "current_dasa": result.get("current_dasa", {}),
                "moon_sign_lord": result.get("moon_sign_lord", ""),
                "vimshottari_rows": result.get("vimshottari_rows", []),
                "dasa_tree": result.get("dasa_tree", []),
                "asc_sign": result.get("asc_sign", ""),
                "house_signs": result.get("house_signs", {})
            }
            save_horary_cache(horary_payload)
            session["horary_workspace"] = horary_payload
            session["horary_workspace_ready"] = True
            session["horary_original_workspace"] = horary_payload

            # Keep Horary generation separate from the commercial landing
            # page. The existing Horary workspace consumes the saved cache.
            return redirect("/horary_workspace")

    except Exception as e:
        import traceback
        traceback.print_exc()
        return render_template("index.html", error=str(e))

# -------------------------------
# KP HORARY
# -------------------------------
@app.route("/horary", methods=["POST"])
def horary():
    try:
        question = request.form["question"]
        number = int(request.form["horary_number"])
        place = request.form.get("place", "")

        lat, lon = get_lat_lon_from_place(place)
        if lat is None or lon is None:
            raise ValueError("Unable to detect place")

        IST = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(IST)
        dt_utc = now_ist.astimezone(pytz.utc).replace(tzinfo=None)

        result = build_horary_chart(number, dt_utc, lat, lon)

        horary_result = {
            "question": question,
            "number": number,
            "degree": result["asc_degree"],
            "sign": result["asc_sign"]
        }

        return render_template(
            "index.html",
            horary_result=horary_result,
            lagna_chart=result["lagna_chart"],
            bhav_chart=result["bhav_chart"],
            kp_grid=result["kp_grid"],
            planets=result["planets"],
            cusps=result["cusps"],
            kp_249=result["kp_249"],
            asc_sign=result["asc_sign"],
            asc_degree=result["asc_degree"]
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        return render_template("index.html", error=str(e))

@app.post("/horary_revolve")
def horary_revolve():
    """Always revolve from the ORIGINAL Horary chart baseline."""
    try:
        payload = request.get_json(silent=True) or {}
        try:
            asc_house = int(payload.get("house", 1))
        except (TypeError, ValueError):
            return jsonify({
                "success": False,
                "error": "House must be an integer from 1 to 12."
            }), 400

        if asc_house < 1 or asc_house > 12:
            return jsonify({
                "success": False,
                "error": "House must be between 1 and 12."
            }), 400

        # The current workspace may already be revolved. Never use it as the
        # source for another revolution. Prefer the session baseline, then the
        # persisted cache (written when the original Horary chart is generated).
        baseline = session.get("horary_original_workspace")
        if not isinstance(baseline, dict) or not baseline:
            baseline = load_horary_cache()

        if not isinstance(baseline, dict) or not baseline:
            return jsonify({
                "success": False,
                "error": (
                    "Original Horary chart is unavailable. Please generate "
                    "the Horary chart again, then retry House Revolve."
                )
            }), 400

        # Work only on copies: revolve_workspace must not mutate the baseline.
        baseline = copy.deepcopy(baseline)
        if asc_house == 1:
            # House 1 is an exact restore of the original generated chart.
            workspace = copy.deepcopy(baseline)
        else:
            # Every selected house is computed from the same original chart.
            workspace = revolve_workspace(copy.deepcopy(baseline), asc_house)

        session["horary_workspace"] = workspace
        session["horary_workspace_ready"] = True
        # Do NOT overwrite horary_original_workspace or the original cache.
        return jsonify({"success": True, "workspace": workspace})

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500

# -----------------------------------------------------------------------------
# Transit V20.4.7 — exact Natal Vimshottari DBA resolver
# This reads the already-generated natal dasa_tree from workspace_cache. It does
# not recalculate or alter the Natal engine.
# -----------------------------------------------------------------------------
def _parse_dasa_dt(value):
    if isinstance(value, datetime):
        return value
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    ):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None

def _find_exact_transit_dba(dasa_tree, transit_local_dt):
    """Return the exact Maha/Bhukti/Antar containing transit_local_dt."""
    target = _parse_dasa_dt(transit_local_dt)
    if target is None or not isinstance(dasa_tree, list):
        return {}
    for maha in dasa_tree:
        if not isinstance(maha, dict):
            continue
        ms, me = _parse_dasa_dt(maha.get("start")), _parse_dasa_dt(maha.get("end"))
        if ms and me and not (ms <= target <= me):
            continue
        maha_lord = maha.get("lord", "")
        for bhukti in maha.get("bhukti", []) or []:
            if not isinstance(bhukti, dict):
                continue
            bs, be = _parse_dasa_dt(bhukti.get("start")), _parse_dasa_dt(bhukti.get("end"))
            if bs and be and not (bs <= target <= be):
                continue
            bhukti_lord = bhukti.get("lord", "")
            for antar in bhukti.get("antar", []) or []:
                if not isinstance(antar, dict):
                    continue
                astart, aend = _parse_dasa_dt(antar.get("start")), _parse_dasa_dt(antar.get("end"))
                if astart and aend and astart <= target <= aend:
                    fmt = lambda x: x.strftime("%d-%m-%Y %H:%M:%S") if isinstance(x, datetime) else str(x or "")
                    return {
                        "maha": maha_lord,
                        "bhukti": bhukti_lord,
                        "antar": antar.get("lord", ""),
                        "maha_start": fmt(ms), "maha_end": fmt(me),
                        "bhukti_start": fmt(bs), "bhukti_end": fmt(be),
                        "antar_start": fmt(astart), "antar_end": fmt(aend),
                        "transit_datetime": target.strftime("%d-%m-%Y %H:%M:%S"),
                    }
    return {}

# --------------------------------
# TRANSIT API  ← BUG FIX: removed duplicate keys
# --------------------------------
def _normalize_transit_planet_rows(*sources):
    """Merge all available planet projections without dropping Jupiter.

    The Transit Engine is authoritative for current transit rows.  Natal rows
    fall back to the frozen workspace cache when an older session contains a
    reduced planet list.  This is Transit Workspace only; natal calculation
    itself is not changed.
    """
    order = [
        "Sun", "Moon", "Mars", "Mercury", "Jupiter", "Venus",
        "Saturn", "Rahu", "Ketu", "Uranus", "Neptune", "Pluto"
    ]
    aliases = {
        "sun":"Sun", "moon":"Moon", "mars":"Mars", "mercury":"Mercury",
        "jupiter":"Jupiter", "venus":"Venus", "saturn":"Saturn",
        "rahu":"Rahu", "ketu":"Ketu", "uranus":"Uranus",
        "neptune":"Neptune", "pluto":"Pluto",
        "sat-r":"Saturn", "rah-r":"Rahu", "ket-r":"Ketu"
    }
    merged = {}
    for source in sources:
        if isinstance(source, dict):
            rows = []
            for key, value in source.items():
                if isinstance(value, dict):
                    rows.append({**value, "planet": value.get("planet") or value.get("name") or key})
        elif isinstance(source, list):
            rows = source
        else:
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw = str(row.get("planet") or row.get("name") or row.get("body") or "").strip()
            if not raw:
                continue
            name = aliases.get(raw.lower(), raw)
            if name not in merged:
                merged[name] = dict(row)
                merged[name]["planet"] = name
            else:
                for k, v in row.items():
                    if merged[name].get(k) in (None, "") and v not in (None, ""):
                        merged[name][k] = v
                merged[name]["planet"] = name
    return [merged[name] for name in order if name in merged] + [
        row for name, row in merged.items() if name not in order
    ]

# --------------------------------
# TRANSIT API  ← BUG FIX: removed duplicate keys
# --------------------------------

# SUTRA_TRANSIT_DATETIME_FIX_V20_5_1
def _parse_natal_birth_datetime(value):
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Natal birth datetime is empty.")
    for fmt in (
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            pass
    raise ValueError(
        "Invalid natal birth datetime: "
        f"{raw!r}. Expected DD-MM-YYYY HH:MM or DD-MM-YYYY HH:MM:SS."
    )

@app.route("/transit_api", methods=["POST"])
def transit_api():
    try:
        data = request.get_json()

        print("TRANSIT REQUEST:", data)

        lat = float(data.get("lat"))
        lon = float(data.get("lon"))

        timezone = data.get("timezone", "Asia/Kolkata")
        dt_str = data.get("datetime")

        local_tz = pytz.timezone(timezone)

        dt_local = datetime.strptime(
            dt_str,
            "%Y-%m-%d %H:%M:%S"
        )

        dt_localized = local_tz.localize(dt_local)
        dt_utc = dt_localized.astimezone(
            pytz.utc
        ).replace(tzinfo=None)

        birth_str = session.get("natal_birth_datetime")

        if not birth_str:
            return jsonify({
                "success": False,
                "error": "Please generate the natal chart first."
            }), 400

        natal_datetime = _parse_natal_birth_datetime(birth_str)

        # The Event selector is authoritative.  Significator houses are resolved
        # in the Transit engine from the selected event; the client does not need
        # to send house numbers.  This also prevents the old "generic" value
        # from falling back to Marriage accidentally.
        event_name = data.get("event_name") or "Marriage"
        from engine.transit_engine import EVENT_SIGNIFICATOR_HOUSES, _normalize_event_key, _canonical_event_name
        event_key = _normalize_event_key(event_name)
        event_name = _canonical_event_name(event_name)
        event_significator_houses = data.get("event_significator_houses")
        if not event_significator_houses:
            event_significator_houses = EVENT_SIGNIFICATOR_HOUSES.get(event_key, EVENT_SIGNIFICATOR_HOUSES["marriage"])

        workspace_cache = load_workspace_cache() or {}
        # Exact Dasa/Bhukti/Antar for the SELECTED TRANSIT local date/time.
        exact_transit_dba = _find_exact_transit_dba(
            workspace_cache.get("dasa_tree", []),
            dt_local
        )
        cached_natal_planets = workspace_cache.get("planets", [])
        session_natal_planets = session.get("natal_planets", [])
        natal_planets_source = _normalize_transit_planet_rows(
            session_natal_planets,
            session.get("natal_table", []),
            cached_natal_planets,
            workspace_cache.get("natal_table", [])
        )

        result = generate_transit_data(
            dt_utc,
            lat,
            lon,
            natal_planets_source,
            natal_datetime,
            natal_cusps=session.get("natal_cusps", []) or workspace_cache.get("cusps", []),
            event_name=event_name,
            event_significator_houses=event_significator_houses,
            natal_asc_sign=(
                workspace_cache.get("asc_sign")
                or session.get("natal_asc_sign")
                or ""
            ),
            # Transit eligibility must use the existing Natal KP/Sutra Grid,
            # not infer significators from simple natal house placement.
            kp_grid=(
                workspace_cache.get("natal_kp_grid")
                or session.get("natal_kp_grid")
                or workspace_cache.get("kp_grid")
                or workspace_cache.get("kp_249")
                or []
            ),
            selected_significator_planets=data.get("selected_significator_planets"),
            rule_orb=data.get("rule_orb", 1.0)
        )

        session["transit_datetime"] = dt_str
        session["transit_chart"] = result.get("transit_chart", {})

        if result.get("running_dasa"):
            session["transit_running_dasa"] = result["running_dasa"]

        result["success"] = True

        result["lagna_chart_workspace"] = session.get(
            "natal_lagna_chart_workspace",
            {}
        )

        result["natal_chart"] = result["lagna_chart_workspace"]

        # Prefer the full engine/cache projection.  Older sessions may hold an
        # 8-planet projection; merge with the workspace cache so Jupiter and the
        # outer planets are restored without recalculating the natal chart.
        result["natal_table"] = _normalize_transit_planet_rows(
            result.get("natal_table", []),
            result.get("natal_planets", []),
            natal_planets_source
        )

        result["natal_planets"] = list(result["natal_table"])

        result["transit_table"] = _normalize_transit_planet_rows(
            result.get("transit_table", []),
            result.get("transit_planets", []),
            result.get("planets", [])
        )
        result["transit_planets"] = list(result["transit_table"])

        # Explicit natal context used by the Transit Workspace overlay/status.
        result["natal_asc_sign"] = (
            workspace_cache.get("asc_sign")
            or session.get("natal_asc_sign")
            or ""
        )
        result["natal_cusps"] = (
            session.get("natal_cusps", [])
            or workspace_cache.get("cusps", [])
        )

        # Override any legacy approximate transit-Dasa values with the exact
        # period selected from the authoritative Natal dasa_tree.
        if exact_transit_dba:
            result["transit_dasa_context"] = exact_transit_dba
            result["current_dasa"] = exact_transit_dba["maha"]
            result["current_bhukti"] = exact_transit_dba["bhukti"]
            result["current_pratyantar"] = exact_transit_dba["antar"]
            result["running_dasa"] = (
                f"{exact_transit_dba['maha']} → "
                f"{exact_transit_dba['bhukti']} → "
                f"{exact_transit_dba['antar']}"
            )
        else:
            result["transit_dasa_context"] = {}

        if "transit_chart" in result:
            result["transit_chart_workspace"] = result["transit_chart"]

        print("=" * 60)
        print("TRANSIT API RESPONSE")
        print("=" * 60)
        print("Lagna Workspace:")
        print(result.get("lagna_chart_workspace"))
        print("Transit Workspace:")
        print(result.get("transit_chart_workspace"))
        print("Transit Table:", len(result.get("transit_table", [])), [r.get("planet") for r in result.get("transit_table", [])])
        print("Natal Table:", len(result.get("natal_table", [])), [r.get("planet") for r in result.get("natal_table", [])])
        print("=" * 60)

        return jsonify(result)

    except Exception as e:
        import traceback
        traceback.print_exc()

        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

# --------------------------------
# RECTIFICATION API
# --------------------------------
@app.route("/rectification_api", methods=["POST"])
def rectification_api():
    try:
        data = request.json
        dt = datetime.strptime(data["datetime"], "%Y-%m-%d %H:%M:%S")
        lat = float(data["lat"])
        lon = float(data["lon"])

        result = generate_transit_data(
            dt, lat, lon,
            session.get("natal_planets", [])
        )
        return jsonify(result)

    except Exception as e:
        print("RECTIFICATION ERROR:", e)
        return jsonify({"error": str(e)})

# -------------------------------
# WORKSPACE TIME SHIFT API
# -------------------------------
@app.route("/workspace_time_adjust", methods=["POST"])
def workspace_time_adjust():
    try:
        data = request.json or {}
        raw = str(data.get("birth_datetime", "") or "").strip()
        if not raw:
            raw = str(session.get("natal_birth_datetime") or load_workspace_cache().get("birth_datetime") or "").strip()

        birth_dt = None
        for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y"):
            try:
                birth_dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                pass
        if birth_dt is None:
            raise ValueError("Invalid birth date/time. Use DD-MM-YYYY HH:MM:SS")
        if len(raw.split()) == 1:
            existing = str(session.get("natal_birth_datetime") or load_workspace_cache().get("birth_datetime") or "")
            for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
                try:
                    t = datetime.strptime(existing, fmt).time(); birth_dt = datetime.combine(birth_dt.date(), t); break
                except ValueError: pass

        seconds = int(data.get("seconds", 0))
        updated_dt = birth_dt + timedelta(seconds=seconds)
        cache = load_workspace_cache()
        lat = float(cache.get("latitude") or session.get("natal_latitude") or data.get("latitude") or 0)
        lon = float(cache.get("longitude") or session.get("natal_longitude") or data.get("longitude") or 0)
        timezone = session.get("natal_timezone") or "Asia/Kolkata"

        result = generate_charts(updated_dt.strftime("%d-%m-%Y"), updated_dt.strftime("%H:%M:%S"), lat, lon, timezone)
        current_ruling = _ruling_planet_details(result, updated_dt)

        # The Time Tool is a NATAL birth-time rectification tool.  Therefore the
        # newly calculated chart becomes the new Natal/Birth chart, and its four
        # Natal R/P values must follow the adjusted birth datetime.  The separate
        # Current R/P navigator remains independent and is NOT moved by BTR.
        natal_ruling = current_ruling
        session["natal_ruling_planets"] = natal_ruling
        session["natal_asc_ruling"] = natal_ruling.get("asc_display", "")
        session["natal_moon_ruling"] = natal_ruling.get("moon_display", "")
        session["natal_day_lord"] = natal_ruling.get("day_lord", "")
        session["natal_original_birth_datetime"] = updated_dt.strftime("%d-%m-%Y %H:%M:%S")
        previous_num_date = session.get("natal_numerology_birth_date") or cache.get("numerology_birth_date") or birth_dt.strftime("%d-%m-%Y")
        updated_date = updated_dt.strftime("%d-%m-%Y")
        if updated_date != previous_num_date:
            numerology = generate_numerology(dob=updated_date, start_year=datetime.now().year, end_year=datetime.now().year + 5)
            session["natal_numerology_birth_date"] = updated_date
        else:
            numerology = cache.get("numerology") or session.get("natal_numerology", {})
        session["natal_numerology"] = numerology

        current_dasa = result.get("current_dasa", {}) or {}
        running_str = " ".join(str(current_dasa.get(k, "")) for k in ("maha", "antar", "pratyantar")).strip()
        updated_str = updated_dt.strftime("%d-%m-%Y %H:%M:%S")

        # Keep an explicit date-only contract for Numerology.  The Time Tool
        # datetime is DD-MM-YYYY HH:MM:SS, while the Numerology renderer
        # deliberately consumes a birth DATE.
        updated_date = updated_dt.strftime("%d-%m-%Y")
        updated_time = updated_dt.strftime("%H:%M:%S")

        payload = {
            "success": True,
            "birth_datetime": updated_str,
            "birth_date": updated_date,
            "birthDate": updated_date,
            "dob": updated_date,
            "birth_time": updated_time,
            "birthTime": updated_time,
            "birthDatetime": updated_str,
            "birth_datetime_display": updated_str,
            "latitude": lat, "longitude": lon,
            "timezone": timezone,
            "place": cache.get("place") or session.get("natal_place") or "-",
            "sidereal_time": result.get("sidereal_time", ""),
            "natal_chart": result.get("lagna_chart", {}),
            "lagna_chart_workspace": result.get("lagna_chart_workspace", {}),
            "bhav_chart": result.get("bhav_chart", {}),
            "planets": result.get("planets", []), "natal_table": result.get("planets", []),
            "horosoft_planets": result.get("horosoft_planets", cache.get("horosoft_planets", [])),
            "horosoft_kp_grid": result.get("horosoft_kp_grid") or result.get("kp_grid") or cache.get("kp_grid", cache.get("horosoft_kp_grid", [])),
            "horosoft_dasa_tree": result.get("horosoft_dasa_tree", cache.get("horosoft_dasa_tree", [])),
            "horosoft_vimshottari_rows": result.get("horosoft_vimshottari_rows", cache.get("horosoft_vimshottari_rows", [])),
            "horosoft_current_dasa": result.get("horosoft_current_dasa", cache.get("horosoft_current_dasa", {})),
            "cusps": result.get("cusps", []), "kp_249": result.get("kp_249", []), "kp_grid": result.get("kp_grid", []),
            "running_dasa": running_str, "current_dasa": current_dasa,
            "vimshottari_rows": result.get("vimshottari_rows", []), "dasa_tree": result.get("dasa_tree", []),
            "asc_sign": result.get("asc_sign", ""), "house_signs": result.get("house_signs", {}), "asc_degree": result.get("asc_degree", 0),
            "moon_sign": result.get("moon_sign", ""), "moon_nakshatra": result.get("moon_nakshatra", ""), "sun_sign": result.get("sun_sign", ""),
            "ayanamsa_value": result.get("ayanamsa_value", ""), "numerology": numerology,
            "asc_ruling": current_ruling["asc_display"], "moon_ruling": current_ruling["moon_display"],
            "moon_sign_lord": current_ruling["moon_lrd"], "day_lord": current_ruling["day_lord"],
            "natal_ruling_planets": natal_ruling,
            "natal_birth_datetime": updated_str,
            # Current R/P is independent from BTR. Preserve the navigator's
            # selected value; the browser will re-fetch it after this refresh.
            "current_ruling_planets": (
                cache.get("current_ruling_planets")
                or session.get("current_ruling_planets")
                or {}
            ),
            "natal_generated_at": (
                session.get("natal_generated_at")
                or cache.get("natal_generated_at")
                or ""
            ),
            "numerology_birth_date": session.get("natal_numerology_birth_date", previous_num_date),
        }

        cache.update(payload)
        cache["birth_datetime"] = updated_str
        cache["birth_date"] = updated_date
        cache["birth_time"] = updated_time
        cache["numerology"] = numerology
        cache["natal_ruling_planets"] = natal_ruling
        cache["natal_original_birth_datetime"] = updated_str
        # IMPORTANT: natal_generated_at remains the timestamp of the original
        # successful Natal generation. It is the independent Current R/P base.
        save_workspace_cache(cache)

        # The Time Tool creates a new authoritative NATAL calculation. Keep all
        # session-backed consumers (including Transit) synchronized with it.
        session["natal_birth_datetime"] = updated_str
        session["natal_original_birth_datetime"] = updated_str
        session["natal_planets"] = result.get("planets", [])
        session["natal_horosoft_planets"] = result.get("horosoft_planets", cache.get("horosoft_planets", []))
        session["natal_chart"] = result.get("lagna_chart", {})
        session["natal_lagna_chart_workspace"] = result.get("lagna_chart_workspace", {})
        session["natal_table"] = result.get("planets", [])
        session["natal_cusps"] = result.get("cusps", [])
        session["natal_kp249"] = result.get("kp_249", [])
        session["natal_bhav_chart"] = result.get("bhav_chart", {})
        session["natal_kp_grid"] = result.get("kp_grid", [])
        session["transit_chart"] = result.get("lagna_chart_workspace", {})
        session["natal_latitude"] = lat
        session["natal_longitude"] = lon
        session["natal_sidereal_time"] = result.get("sidereal_time", "")
        session["natal_ruling_planets"] = natal_ruling
        session["natal_current_dasa"] = current_dasa
        return jsonify(payload)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 400

# -----------------------------------------------------------------------------
# RULING PLANET NAVIGATOR
# Independent from the BTR / Natal Time Tool.
# It changes ONLY the current R/P timestamp and ruling-planet calculation.
# It never changes natal birth datetime, natal charts, numerology, KP grid,
# or the BTR workspace cache.
# -----------------------------------------------------------------------------
@app.route("/ruling_planet_time_adjust", methods=["POST"])
def ruling_planet_time_adjust():
    try:
        data = request.json or {}
        cache = load_workspace_cache()

        if not cache:
            return jsonify({
                "success": False,
                "error": "Natal workspace cache is not available. Please generate the natal chart again."
            }), 400

        lat = float(cache.get("latitude") or session.get("natal_latitude") or data.get("latitude") or 0)
        lon = float(cache.get("longitude") or session.get("natal_longitude") or data.get("longitude") or 0)
        timezone = cache.get("timezone") or session.get("natal_timezone") or data.get("timezone") or "Asia/Kolkata"
        tz = pytz.timezone(timezone)

        # The navigator now changes the Natal/Birth R/P reference time.
        # Its initial value is the actual natal birth datetime; subsequent
        # clicks move only this temporary R/P calculation, never the saved chart.
        raw = str(data.get("ruling_datetime", "") or "").strip()
        if raw:
            nav_dt = None
            for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    naive = datetime.strptime(raw, fmt)
                    nav_dt = tz.localize(naive)
                    break
                except ValueError:
                    pass
            if nav_dt is None:
                raise ValueError("Invalid Natal R/P date/time. Use DD-MM-YYYY HH:MM:SS")
        else:
            birth_raw = str(
                cache.get("natal_original_birth_datetime")
                or cache.get("birth_datetime")
                or session.get("natal_original_birth_datetime")
                or session.get("natal_birth_datetime")
                or ""
            ).strip()
            nav_dt = None
            for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    naive = datetime.strptime(birth_raw, fmt)
                    nav_dt = tz.localize(naive)
                    break
                except ValueError:
                    pass
            if nav_dt is None:
                raise ValueError("Natal birth date/time is unavailable. Please generate the Natal chart again.")

        seconds = int(data.get("seconds", 0) or 0)
        nav_dt = nav_dt + timedelta(seconds=seconds)
        nav_local = nav_dt.replace(tzinfo=None)

        # Recalculate only the displayed Natal/Birth R/P for the navigator's
        # selected time. Do not mutate the natal chart, birth details or cache.
        nav_result = generate_charts(
            nav_local.strftime("%d-%m-%Y"),
            nav_local.strftime("%H:%M:%S"),
            lat, lon, timezone
        )
        natal_ruling = _ruling_planet_details(nav_result, nav_local)
        nav_str = nav_local.strftime("%d-%m-%Y %H:%M:%S")
        natal_ruling["datetime"] = nav_str

        # Current R/P is independent and FIXED at the timestamp captured when
        # the Natal workspace was generated. Prefer the persisted baseline.
        current_ruling = (
            cache.get("current_ruling_planets")
            or session.get("current_ruling_planets")
            or {}
        )
        if not current_ruling:
            generated_raw = str(
                cache.get("natal_generated_at")
                or session.get("natal_generated_at")
                or ""
            ).strip()
            generated_dt = None
            for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
                        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    generated_dt = datetime.strptime(generated_raw, fmt)
                    break
                except ValueError:
                    pass
            if generated_dt is not None:
                fixed_result = generate_charts(
                    generated_dt.strftime("%d-%m-%Y"),
                    generated_dt.strftime("%H:%M:%S"),
                    lat, lon, timezone
                )
                current_ruling = _ruling_planet_details(fixed_result, generated_dt)
                current_ruling["datetime"] = generated_dt.strftime("%d-%m-%Y %H:%M:%S")
            else:
                # Last-resort fixed value: calculate once, then retain in session.
                fixed_now = datetime.now(tz).replace(tzinfo=None)
                fixed_result = generate_charts(
                    fixed_now.strftime("%d-%m-%Y"),
                    fixed_now.strftime("%H:%M:%S"),
                    lat, lon, timezone
                )
                current_ruling = _ruling_planet_details(fixed_result, fixed_now)
                current_ruling["datetime"] = fixed_now.strftime("%d-%m-%Y %H:%M:%S")
            session["current_ruling_planets"] = current_ruling

        # Keep the navigator's selected Natal/Birth time separate from Current R/P.
        session["natal_rp_navigation_datetime"] = nav_str

        natal_birth_datetime = (
            cache.get("natal_original_birth_datetime")
            or cache.get("birth_datetime")
            or session.get("natal_original_birth_datetime")
            or session.get("natal_birth_datetime")
            or ""
        )
        current_str = (
            current_ruling.get("datetime")
            or cache.get("natal_generated_at")
            or session.get("natal_generated_at")
            or ""
        )

        return jsonify({
            "success": True,
            # ruling_datetime now belongs to the navigated Natal/Birth R/P.
            "ruling_datetime": nav_str,
            "natal_ruling_planets": natal_ruling,
            "current_ruling_planets": current_ruling,
            "natal_birth_datetime": natal_birth_datetime,
            "natal_generated_at": current_str,
            "latitude": lat,
            "longitude": lon,
            "timezone": timezone,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 400

# -------------------------------
# RESET WORKFLOW
# -------------------------------
@app.route("/reset_workflow", methods=["POST"])
def reset_workflow():
    try:
        session.clear()
        import shutil
        if os.path.exists(CACHE_DIR):
            shutil.rmtree(CACHE_DIR, ignore_errors=True)
        os.makedirs(CACHE_DIR, exist_ok=True)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})

def _horary_all_24_month_periods(kp_grid, vimshottari_rows):
    """Classify each DBA period using SutraJyotish's existing DBA decision engine.

    Critical rule: BAD Maha + GOOD Bhukti + GOOD Pratyantar is a temporary
    favourable event/benefit, but it does not produce a lasting status rise.
    A major positive period requires all three DBA scores to classify GOOD.
    """
    now = datetime.utcnow()
    horizon_end = now + timedelta(days=730)
    periods = []

    for row in (vimshottari_rows or []):
        try:
            start = datetime.strptime(str(row.get("start", "")), "%d-%m-%Y %H:%M")
            end = datetime.strptime(str(row.get("end", "")), "%d-%m-%Y %H:%M")
        except Exception:
            continue
        if end < now or start > horizon_end:
            continue

        maha = str(row.get("maha", "") or "")
        bhukti = str(row.get("antar", "") or "")
        antara = str(row.get("pratyantar", "") or "")

        strength_rows = []
        scores = []
        for planet in (maha, bhukti, antara):
            info = get_planet_score(kp_grid, planet) or {}
            try:
                score = float(info.get("score", 0) or 0)
            except (TypeError, ValueError):
                score = 0.0
            scores.append(score)
            strength_rows.append({
                "planet": planet,
                "strength": str(info.get("strength", "NEUTRAL") or "NEUTRAL").upper(),
                "score": score,
            })

        # Use the established DBA engine as the authority for the combined
        # Maha/Bhukti/Pratyantar result (its GOOD/BAD thresholds are preserved).
        dba_decision = evaluate_dba(scores[0], scores[1], scores[2])
        dba_status = str(dba_decision.get("status", "MIXED")).upper()

        event_result = evaluate_event_dba(
            get_planet_events(kp_grid, maha),
            get_planet_events(kp_grid, bhukti),
            get_planet_events(kp_grid, antara),
        )
        event = str(event_result.get("event", "NONE")).upper()
        confidence = str(event_result.get("confidence", "LOW")).upper()

        # Strict final classification, including the temporary-benefit rule.
        if dba_status == "MAJOR_RISE":
            status = "POSITIVE"
            explanation = "Maha, Bhukti and Pratyantar are all GOOD: a favourable event with potential for lasting career/status improvement."
        elif dba_status == "NO_STATUS_RISE":
            status = "TEMPORARY_FAVOURABLE"
            event = "TEMPORARY_FAVOURABLE_EVENT"
            confidence = "MEDIUM"
            explanation = "Maha is BAD while Bhukti and Pratyantar are GOOD: a favourable event or benefit may occur temporarily, but lasting professional status improvement is not indicated."
        elif dba_status == "STATUS_RETAINED":
            status = "MIXED"
            explanation = "Maha is GOOD while Bhukti and Pratyantar are BAD: existing status may be retained, but financial or professional pressure is indicated."
        elif dba_status == "NO_IMPROVEMENT":
            status = "MIXED"
            explanation = "Maha and Bhukti are BAD while Pratyantar is GOOD: temporary support may occur, but major progress is not indicated."
        elif dba_status == "STAGNANT":
            status = "MIXED"
            explanation = "Maha and Pratyantar are GOOD but Bhukti is BAD: some relief is possible, without a clear major advancement."
        elif dba_status == "INVESTMENT_PHASE":
            status = "MIXED"
            explanation = "Maha and Bhukti are GOOD but Pratyantar is BAD: expenditure, investment or expansion may dominate; wait for a more supportive Pratyantar."
        elif all(score <= -120 for score in scores):
            status = "NEGATIVE"
            explanation = "Maha, Bhukti and Pratyantar are all BAD: the period is adverse for the career matter."
        else:
            status = "MIXED"
            explanation = "The combined DBA result is mixed; the period does not meet the rules for a major positive or a defined temporary favourable result."

        visible_start = max(start, now)
        visible_end = min(end, horizon_end)
        periods.append({
            "start": visible_start.strftime("%d-%m-%Y %H:%M"),
            "end": visible_end.strftime("%d-%m-%Y %H:%M"),
            "maha": maha,
            "bhukti": bhukti,
            "antara": antara,
            "event": event,
            "confidence": confidence,
            "status": status,
            "explanation": explanation,
            "dba_status": dba_status,
            "income": dba_decision.get("income", "MIXED"),
            "dba_timeline": dba_decision.get("timeline", ""),
            "dba_score": sum(scores),
            "planet_strengths": [x["strength"] for x in strength_rows],
        })

    periods.sort(key=lambda x: datetime.strptime(x["start"], "%d-%m-%Y %H:%M"))
    return periods


def _horary_final_interpretation(severity, periods):
    counts = {key: sum(1 for p in periods if p["status"] == key)
              for key in ("POSITIVE", "TEMPORARY_FAVOURABLE", "MIXED", "NEGATIVE")}
    total = len(periods)
    if not total:
        return ("Chart-level career indication: " + str(severity).replace("_", " ") +
                ". No usable saved Vimshottari DBA periods overlap the next 24 months, "
                "so dated event periods cannot be classified from the available data.")
    parts = []
    if counts["POSITIVE"]:
        parts.append(f'{counts["POSITIVE"]} major positive period(s), where all three DBA levels are GOOD')
    if counts["TEMPORARY_FAVOURABLE"]:
        parts.append(f'{counts["TEMPORARY_FAVOURABLE"]} temporary favourable period(s), where Maha is BAD but Bhukti and Pratyantar are GOOD; benefits may occur without lasting status rise')
    if counts["MIXED"]:
        parts.append(f'{counts["MIXED"]} mixed period(s), where the combined DBA does not support a clear major rise')
    if counts["NEGATIVE"]:
        parts.append(f'{counts["NEGATIVE"]} negative period(s), where all three DBA levels are BAD')
    return ("Final interpretation: " + "; ".join(parts) +
            ". The dated schedule below is the controlling timing interpretation; "
            "a temporary favourable period must not be described as a permanent career/status rise.")


def _horary_career_report_data(question="CAREER", workspace_override=None):
    """Create report data from a supplied Horary workspace or the internal active Horary cache.

    Public customer reports pass a private customer workspace; internal Horary
    reports continue to use the existing active Horary cache unchanged.
    """
    workspace = (workspace_override if workspace_override is not None else load_horary_cache()) or {}
    kp_grid = workspace.get("kp_grid") or []
    vimshottari_rows = workspace.get("vimshottari_rows") or []
    if not isinstance(kp_grid, list) or not kp_grid:
        raise ValueError("No active Horary Sutra Grid found. Generate or open a Horary consultation first.")
    question_text = str(question or "CAREER").strip().upper().replace("-", "_").replace(" ", "_")
    supported = {"CAREER", "PROFESSION", "CAREER_PROFESSION", "JOB_CHANGE", "PROMOTION", "EMPLOYMENT", "NEW_JOB"}
    if question_text not in supported:
        raise ValueError("The existing prediction engine currently supports Career / Profession, Job Change, Promotion and Employment reports only.")
    question_type = "JOB_CHANGE" if "CHANGE" in question_text else ("EMPLOYMENT" if "EMPLOYMENT" in question_text or "NEW_JOB" in question_text else "PROMOTION")
    prediction = predict_career_horary(kp_grid)
    timeline = build_24_month_timeline(kp_grid, vimshottari_rows, question_type=question_type)
    all_periods = _horary_all_24_month_periods(kp_grid, vimshottari_rows)
    timeline["all_periods"] = all_periods
    # Add the ten-year Horary schedule without changing the legacy 24-month API.
    ten_year_forecast = build_horary_ten_year_forecast(
        kp_grid, vimshottari_rows, years=10,
        planet_positions=workspace.get("planets") or workspace.get("natal_table") or [],
    )
    timeline["ten_year_forecast"] = ten_year_forecast
    score = prediction.get("career_score", 0) or 0
    pos = prediction.get("positive_hits", 0) or 0
    neg = prediction.get("negative_hits", 0) or 0
    # Do not convert the engine's weighted career score into a percentage:
    # its scale is not calibrated as a probability or success percentage.
    severity = str(prediction.get("severity", "NEUTRAL")).upper()
    severity_ratings = {
        "EXTREME_POSITIVE": (5, "VERY STRONG POSITIVE"),
        "MAJOR_POSITIVE": (4, "STRONG POSITIVE"),
        "POSITIVE": (3, "POSITIVE"),
        "NEUTRAL": (3, "MIXED / NEUTRAL"),
        "NEGATIVE": (2, "ADVERSE"),
        "MAJOR_NEGATIVE": (1, "STRONGLY ADVERSE"),
        "EXTREME_NEGATIVE": (1, "EXTREMELY ADVERSE"),
    }
    grade, performance = severity_ratings.get(severity, (3, "MIXED / NEUTRAL"))
    difficulty_score = 0
    for row in kp_grid:
        houses = set()
        for field in ("planet_houses", "star_houses", "sub_houses"):
            value = row.get(field, "")
            values = value if isinstance(value, (list, tuple, set)) else str(value or "").split(",")
            for item in values:
                try: houses.add(int(str(item).strip()))
                except (TypeError, ValueError): pass
        if {5, 8, 12}.issubset(houses): difficulty_score += 3
        elif {8, 12}.issubset(houses) or {6, 8}.issubset(houses) or {6, 12}.issubset(houses): difficulty_score += 2
        elif 8 in houses or 12 in houses: difficulty_score += 1
    difficulty = "VERY LOW" if difficulty_score <= 2 else "LOW" if difficulty_score <= 5 else "MODERATE" if difficulty_score <= 8 else "HIGH" if difficulty_score <= 12 else "VERY HIGH"
    # Temporal probability is derived only from the 24-month DBA timeline,
    # not from the natal/horary promise score.
    timeline_confidence = str(timeline.get("confidence", "LOW")).upper()
    probability = timeline_confidence if timeline_confidence in {"HIGH", "MEDIUM", "LOW"} else "LOW"
    adverse_events = {"ADVERSE_WORK_ENVIRONMENT", "STRESSED_SERVICE", "VALUE_DESTRUCTION", "RESIGNATION", "TERMINATION"}
    positive_events = {"COMPLETE_CAREER_SUCCESS", "CAREER_RISE", "STATUS_AND_RECOGNITION", "GAIN_FROM_OPPOSITION", "INCOME_GAIN", "GAIN", "PROFESSIONAL_PROGRESS", "EMPLOYMENT_SUCCESS", "EMPLOYMENT", "PROFESSION", "EARNINGS"}
    found_events = set(prediction.get("events", []))
    has_positive = bool(found_events & positive_events)
    has_adverse = bool(found_events & adverse_events)
    period_statuses = {x.get("status") for x in all_periods}
    if "POSITIVE" in period_statuses and "NEGATIVE" in period_statuses:
        overall_status = "MIXED"
    elif "POSITIVE" in period_statuses and "MIXED" not in period_statuses:
        overall_status = "POSITIVE"
    elif "NEGATIVE" in period_statuses and "POSITIVE" not in period_statuses and "MIXED" not in period_statuses:
        overall_status = "NEGATIVE"
    elif "TEMPORARY_FAVOURABLE" in period_statuses and not ("POSITIVE" in period_statuses or "NEGATIVE" in period_statuses):
        overall_status = "TEMPORARY FAVOURABLE — NO STATUS RISE"
    elif period_statuses:
        overall_status = "MIXED"
    else:
        overall_status = "NOT CLASSIFIED — DBA DATA UNAVAILABLE"
    income_status = "MIXED" if ("INCOME_GAIN" in found_events or "EARNINGS" in found_events) and has_adverse else ("GAIN INDICATED" if ("INCOME_GAIN" in found_events or "EARNINGS" in found_events) else "NOT CLEARLY INDICATED")
    ten_periods = ten_year_forecast.get("periods", [])
    ten_counts = {key: sum(1 for period in ten_periods if period.get("status") == key)
                  for key in ("POSITIVE", "TEMPORARY_FAVOURABLE", "MIXED", "NEGATIVE")}
    if not ten_periods:
        ten_year_interpretation = ("The Horary chart-level career assessment is " + severity.replace("_", " ") + ". "
                                   "No usable saved Vimshottari DBA periods cover the ten-year horizon, so dated career periods cannot be classified.")
    else:
        ten_parts = []
        if ten_counts["POSITIVE"]: ten_parts.append(str(ten_counts["POSITIVE"]) + " major positive DBA period(s)")
        if ten_counts["TEMPORARY_FAVOURABLE"]: ten_parts.append(str(ten_counts["TEMPORARY_FAVOURABLE"]) + " temporary favourable period(s), without lasting status-rise indication")
        if ten_counts["MIXED"]: ten_parts.append(str(ten_counts["MIXED"]) + " mixed period(s)")
        if ten_counts["NEGATIVE"]: ten_parts.append(str(ten_counts["NEGATIVE"]) + " adverse period(s)")
        ten_year_interpretation = ("Across the saved ten-year Horary DBA schedule: " + "; ".join(ten_parts) + ". "
                                   + "Saved-period coverage is " + str(ten_year_forecast.get("coverage_percent", 0)) + "%. "
                                   + "Uncovered dates are not assigned predictions; the annual and period tables provide the detailed timing evidence.")
    return {
        "meta": {
            "date_time": workspace.get("horary_datetime") or workspace.get("birth_datetime") or "",
            "place": workspace.get("place") or workspace.get("location") or "",
            "horary_number": workspace.get("horary_number") or workspace.get("number") or "",
            "latitude": workspace.get("latitude", ""), "longitude": workspace.get("longitude", ""),
            "question": question_text.replace("_", " "), "current_dasa": workspace.get("current_dasa") or {},
        },
        "prediction": prediction, "timeline": timeline, "career_score": score,
        "grade": grade, "performance": performance, "difficulty": difficulty, "probability": probability, "positive_hits": pos, "negative_hits": neg,
        "status": overall_status, "income": income_status,
        "has_positive_events": has_positive, "has_adverse_events": has_adverse,
        "final_interpretation": ten_year_interpretation,
        "ten_year_forecast": ten_year_forecast,
    }


@app.route("/horary_report")
def horary_report():
    """Render a printable HTML report for the currently active Horary chart."""
    from html import escape
    try:
        r = _horary_career_report_data(request.args.get("event", "career"))
        m, p, t = r["meta"], r["prediction"], r["timeline"]
        def safe(v):
            if isinstance(v, (list, tuple, set)): v = ", ".join(str(x) for x in v)
            return escape(str(v if v not in (None, "") else "—"))
        def items(values):
            if not isinstance(values, (list, tuple)): values = [values]
            return "".join("<li>" + safe(x) + "</li>" for x in values if x) or "<li>Not provided by the current engine.</li>"
        dasa = m.get("current_dasa") or {}
        dasa_text = " / ".join(str(dasa.get(k)) for k in ("maha", "antar", "pratyantar") if dasa.get(k)) or "Not recorded"
        cards = [
            ("Final Chart Assessment", p.get("severity", "UNDER ANALYSIS").replace("_", " ")),
            ("Overall Indication", r["status"]),
            ("10-Year Timing", f'{t.get("ten_year_forecast", {}).get("period_count", 0)} DBA periods assessed'),
        ]
        card_html = "".join(f'<div class="tile"><small>{safe(k)}</small><strong>{safe(v)}</strong></div>' for k,v in cards)
        html = """<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>SutraJyotish Horary Report</title>
<style>body{margin:0;background:#f3f5f8;color:#172033;font:15px/1.55 Arial,sans-serif}.wrap{max-width:1000px;margin:28px auto;padding:0 16px}.sheet{background:#fff;border:1px solid #dbe2ea;border-radius:12px;padding:28px;box-shadow:0 4px 18px #10204012}.head{display:flex;justify-content:space-between;gap:15px;align-items:center;border-bottom:2px solid #c8a44d;padding-bottom:15px}.brand{font-size:23px;font-weight:800;color:#14233f}.sub,small{color:#64748b}.actions{display:flex;gap:8px}.actions a,.actions button{border:1px solid #cbd5e1;border-radius:7px;background:#fff;padding:9px 13px;color:#174a91;text-decoration:none;cursor:pointer;font-weight:700}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:18px 0}.tile{background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:12px}.tile small{display:block;margin-bottom:4px}.tile strong{font-size:16px}.section{margin-top:22px}.section h2{font-size:17px;border-bottom:1px solid #e5e7eb;padding-bottom:7px}.note{color:#64748b;font-size:12px;margin-top:24px;border-top:1px solid #e5e7eb;padding-top:12px}@media(max-width:650px){.head{align-items:flex-start;flex-direction:column}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.sheet{padding:17px}}@media print{body{background:#fff}.wrap{margin:0;max-width:none}.sheet{border:0;box-shadow:none;padding:0}.actions{display:none}}</style></head><body><main class='wrap'><article class='sheet'><header class='head'><div><div class='brand'>🔱 SutraJyotish</div><div class='sub'>Horary Prediction Report</div></div><div class='actions'><a href='/horary_workspace'>Back to Workspace</a><button onclick='window.print()'>Print / Save PDF</button></div></header>"""
        html += f"<h1>{safe(m['question'])} Report</h1><div class='sub'>Generated from the active saved Horary consultation and existing SutraJyotish prediction engine.</div>"
        meta_cards = [("Horary Number",m["horary_number"]),("Date & Time",m["date_time"]),("Place",m["place"]),("Latitude",m["latitude"]),("Longitude",m["longitude"]),("Current Dasa / Bhukti / Antar",dasa_text)]
        html += "<div class='grid'>" + "".join(f'<div class="tile"><small>{safe(k)}</small><strong>{safe(v)}</strong></div>' for k,v in meta_cards) + "</div>"
        html += "<section class='section'><h2>Prediction Overview</h2><div class='grid'>" + card_html + "</div></section>"
        html += "<section class='section'><h2>Final Interpretation</h2><p style='font-size:16px;line-height:1.7'>" + safe(r.get("final_interpretation")) + "</p></section>"
        forecast = t.get("ten_year_forecast") or {}
        html += "<section class='section'><h2>10-Year Horary Career Forecast</h2><p class='sub'>This forecast uses only the active Horary KP Grid and saved Vimshottari Maha / Bhukti / Pratyantar periods. It does not use Natal or Transit calculations. Coverage: " + safe(forecast.get("coverage_percent", 0)) + "% (" + safe(forecast.get("period_count", 0)) + " DBA periods).</p>"
        annual_rows = forecast.get("annual_outlook") or []
        if annual_rows:
            headers = ("Forecast Year", "Period", "Annual Outlook", "Evidence", "DBA Periods", "Job Change Windows", "Interpretation")
            html += "<div style='overflow-x:auto'><table style='width:100%;border-collapse:collapse;font-size:13px'><thead><tr>" + "".join(f"<th style='text-align:left;background:#eef2f7;padding:9px;border:1px solid #dbe2ea'>{h}</th>" for h in headers) + "</tr></thead><tbody>"
            for yr in annual_rows:
                vals = ("Year " + str(yr.get("year_number")), str(yr.get("start", "")) + " to " + str(yr.get("end", "")), yr.get("outlook"), yr.get("evidence_strength"), yr.get("period_count"), yr.get("job_change_period_count", 0), yr.get("note"))
                html += "<tr>" + "".join(f'<td style="padding:9px;border:1px solid #dbe2ea;vertical-align:top">{safe(v)}</td>' for v in vals) + "</tr>"
            html += "</tbody></table></div>"
        else:
            html += "<p>No usable saved Horary Vimshottari DBA periods were available for the 10-year horizon.</p>"
        if not forecast.get("coverage_complete", False):
            html += "<p><strong>Coverage limitation:</strong> The saved Vimshottari rows do not cover the complete 10-year horizon. Uncovered dates are not assigned predictions.</p>"
        html += "</section>"
        ten_periods = forecast.get("periods") or []
        if ten_periods:
            headers = ("Start", "End", "Maha", "Bhukti", "Pratyantar", "Classification", "Score", "Career Event", "Job Change Rule", "Interpretation")
            html += "<section class='section'><h2>Detailed Maha / Bhukti / Pratyantar Periods — 10 Years</h2><div style='overflow-x:auto'><table style='width:100%;border-collapse:collapse;font-size:13px'><thead><tr>" + "".join(f"<th style='text-align:left;background:#eef2f7;padding:9px;border:1px solid #dbe2ea'>{h}</th>" for h in headers) + "</tr></thead><tbody>"
            for item in ten_periods:
                job_rule = item.get("job_change") or {}
                job_text = str(job_rule.get("event", item.get("job_change_event", "UNASSESSED"))) + " / " + str(job_rule.get("confidence", "LOW"))
                if job_rule.get("reason"):
                    job_text += ": " + str(job_rule.get("reason"))
                vals = (item.get("start"), item.get("end"), item.get("maha"), item.get("bhukti"), item.get("antara"), item.get("status"), item.get("dba_score"), str(item.get("event", "")) + " / " + str(item.get("confidence", "")), job_text, item.get("explanation"))
                html += "<tr>" + "".join(f'<td style="padding:8px;border:1px solid #dbe2ea;vertical-align:top">{safe(v)}</td>' for v in vals) + "</tr>"
            html += "</tbody></table></div></section>"
        html += "<div class='note'>This 10-year report reflects only the active Horary KP Grid and saved Vimshottari DBA periods. Astrological interpretation is decision-support guidance, not a guarantee of outcomes.</div></article></main></body></html>"
        return html
    except Exception as exc:
        return ("<!doctype html><html><body style='font:16px Arial;padding:30px'><h2>Horary Report Not Available</h2><p>" + escape(str(exc)) + "</p><p><a href='/horary_workspace'>Return to Horary Workspace</a></p></body></html>"), 400


@app.route("/api/prediction/career", methods=["POST"])
def api_prediction_career():
    try:
        data = request.json or {}
        horary_workspace = load_horary_cache() or {}
        kp_grid = horary_workspace.get("kp_grid") or []
        current_dasa = horary_workspace.get("current_dasa") or data.get("current_dasa", {})
        if not kp_grid:
            return jsonify({"error": "No active Horary Sutra Grid found. Open or generate a Horary consultation first."}), 400

        print("KP GRID SAMPLE:")
        print("=" * 80)
        print("KP GRID")
        print(kp_grid)
        print("=" * 80)

        prediction = predict_career_horary(kp_grid)
        vimshottari_rows = horary_workspace.get("vimshottari_rows", [])
        timeline24 = build_24_month_timeline(kp_grid, vimshottari_rows)
        # Add the 10-year Horary forecast while preserving the legacy 24-month
        # response fields. This engine reads only Horary KP + saved Vimshottari DBA.
        ten_year_forecast = build_horary_ten_year_forecast(
            kp_grid, vimshottari_rows, years=10,
            planet_positions=horary_workspace.get("planets") or horary_workspace.get("natal_table") or [],
        )

        maha = current_dasa.get("maha", "")
        bhukti = current_dasa.get("antar", "")
        antara = current_dasa.get("pratyantar", "")

        maha_info = {}
        bhukti_info = {}
        antara_info = {}

        try:
            maha_info = get_planet_score(kp_grid, maha)
            bhukti_info = get_planet_score(kp_grid, bhukti)
            antara_info = get_planet_score(kp_grid, antara)

            maha_score = maha_info["score"] if isinstance(maha_info, dict) else maha_info
            bhukti_score = bhukti_info["score"] if isinstance(bhukti_info, dict) else bhukti_info
            antara_score = antara_info["score"] if isinstance(antara_info, dict) else antara_info

            # FIX: evaluate_dba now called correctly (was inside except)
            timeline = evaluate_dba(maha_score, bhukti_score, antara_score)

        except Exception as e:
            print("DBA scoring error:", e)
            maha_score = bhukti_score = antara_score = 0

        if prediction["positive_hits"] > prediction["negative_hits"]:
            status = "POSITIVE"
            income = "GAIN"
        else:
            status = "MIXED"
            income = "MIXED"

        timeline_text = (
            f"Most likely manifestation window: "
            f"{timeline24.get('best_window', 'Under Analysis')}"
        )
        prediction["prediction_summary"] = prediction.get("prediction_summary", [])

        prediction.update({
            "status": status,
            "income": income,
            "timeline": timeline_text,
            "best_window": timeline24.get("best_window", "Under Analysis"),
            "risk_window": timeline24.get("risk_window", "Under Analysis"),
            "timeline_event": timeline24.get("event", "NONE"),
            "timeline_confidence": timeline24.get("confidence", "LOW"),
            "dba": timeline24.get("dba", ""),
            "outlook_10_year": ten_year_forecast.get("annual_outlook", []),
            "outlook_10_year_periods": ten_year_forecast.get("periods", []),
            "ten_year_forecast": ten_year_forecast,
            "ten_year_coverage_percent": ten_year_forecast.get("coverage_percent", 0),
            "maha_strength": (
                maha_info.get("strength", "") if isinstance(maha_info, dict) else ""
            ),
            "bhukti_strength": (
                bhukti_info.get("strength", "") if isinstance(bhukti_info, dict) else ""
            ),
            "antara_strength": (
                antara_info.get("strength", "") if isinstance(antara_info, dict) else ""
            ),
        })

        return jsonify(prediction)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e)})

# -----------------------------------------------------------------------------
# PUBLIC PROFESSION PREDICTION CUSTOMER FLOW (ISOLATED FROM WORKSPACE CACHE)
# -----------------------------------------------------------------------------
# Each paid consultation is stored in its own JSON file. These endpoints never
# read from or write to load_horary_cache()/save_horary_cache().
import secrets
from pathlib import Path

# Production default is ₹599. For local-only testing, set
# PROFESSION_PRICE_PAISE=100 in the local CMD environment (₹1).
# Never set the test override in the production hosting environment.
try:
    PROFESSION_PRICE_PAISE = int(os.environ.get("PROFESSION_PRICE_PAISE", "59900"))
except (TypeError, ValueError):
    PROFESSION_PRICE_PAISE = 59900
if PROFESSION_PRICE_PAISE <= 0:
    PROFESSION_PRICE_PAISE = 59900
PROFESSION_CURRENCY = "INR"
PROFESSION_JOB_DIR = os.environ.get("PROFESSION_JOB_DIR") or os.path.join(CACHE_DIR, "profession_customer_jobs")
os.makedirs(PROFESSION_JOB_DIR, exist_ok=True)
_PROFESSION_JOB_LOCK = threading.RLock()


def _profession_job_path(order_id):
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", str(order_id or ""))
    if not safe_id or safe_id != str(order_id):
        raise ValueError("Invalid order reference")
    return os.path.join(PROFESSION_JOB_DIR, safe_id + ".json")


def _profession_job_read(order_id):
    path = _profession_job_path(order_id)
    if not os.path.isfile(path):
        return None
    with _PROFESSION_JOB_LOCK, open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _profession_job_write(job):
    path = _profession_job_path(job["order_id"])
    tmp = path + ".tmp"
    with _PROFESSION_JOB_LOCK:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(job, fh, ensure_ascii=False, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)


def _profession_access_job():
    token = (request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
             or str((request.get_json(silent=True) or {}).get("access_token", "")).strip())
    if not token:
        return None
    # Token is an opaque 256-bit random secret; compare against stored digest.
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    for filename in os.listdir(PROFESSION_JOB_DIR):
        if not filename.endswith(".json"):
            continue
        try:
            with open(os.path.join(PROFESSION_JOB_DIR, filename), "r", encoding="utf-8") as fh:
                job = json.load(fh)
            if hmac.compare_digest(str(job.get("access_token_hash", "")), digest):
                return job
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    return None


def _profession_job_is_active(job):
    try:
        expiry = datetime.fromisoformat(job.get("access_expires_at", ""))
        return job.get("payment_status") == "verified" and datetime.utcnow() < expiry
    except Exception:
        return False


def _profession_public_result(report):
    p, t = report["prediction"], report["timeline"]
    # Do not expose uncalibrated weighted scores as success percentages.
    return {
        "success": True,
        "prediction": p.get("severity", "NEUTRAL"),
        "career_score": report.get("career_score", 0),
        "career_mode": p.get("career_mode", "SERVICE"),
        "positive_hits": report.get("positive_hits", 0),
        "negative_hits": report.get("negative_hits", 0),
        "status": report.get("status", "MIXED"),
        "income": report.get("income", "NOT CLEARLY INDICATED"),
        "career_promise": "Career indicators are assessed from this customer's Horary KP Grid.",
        "current_outlook": "Interpretation is based on the customer's independently generated Horary chart and saved Vimshottari periods.",
        "positive_indicators": p.get("positive_hits", 0),
        "challenges": p.get("negative_hits", 0),
        "outlook_24_month": t.get("best_window", "Under Analysis"),
        "best_window": t.get("best_window", "Under Analysis"),
        "risk_window": t.get("risk_window", "Under Analysis"),
        "outlook_10_year": t.get("ten_year_forecast", {}).get("annual_outlook", []),
        "outlook_10_year_periods": t.get("ten_year_forecast", {}).get("periods", []),
        "ten_year_forecast": t.get("ten_year_forecast", {}),
        "ten_year_coverage_percent": t.get("ten_year_forecast", {}).get("coverage_percent", 0),
        "difficulty_level": report.get("difficulty", "NOT ASSESSED"),
        "grade": report.get("grade", 3),
        "performance_rating": report.get("performance", "MIXED / NEUTRAL"),
        "event_probability": report.get("probability", "LOW"),
        "summary": p.get("prediction_summary", []),
        "events": p.get("events", []),
        "event_descriptions": p.get("event_descriptions", []),
        "final_interpretation": report.get("final_interpretation", ""),
        "horary_metadata": report.get("meta", {}),
    }


@app.post("/api/profession/order")
def profession_create_order():
    """Create the authoritative ₹599 Razorpay order for a profession report."""
    try:
        data = request.get_json(silent=True) or {}
        name = str(data.get("name", "")).strip()[:120]
        email = str(data.get("email", "")).strip()[:254]
        mobile = str(data.get("mobile", "")).strip()[:25]
        question = str(data.get("question", "")).strip()[:300]
        if not name or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email) or len(re.sub(r"\D", "", mobile)) < 10 or not question:
            return jsonify({"success": False, "error": "Enter a valid name, email, mobile number and career question."}), 400
        key_id = (os.environ.get("RAZORPAY_KEY_ID") or "").strip()
        key_secret = (os.environ.get("RAZORPAY_KEY_SECRET") or "").strip()
        # Reject instructional placeholders; they are not usable Razorpay credentials.
        placeholders = ("YOUR_KEY", "YOUR_TEST", "YOUR_SECRET", "YOUR_LIVE", "PASTE_")
        if (not key_id or not key_secret
                or any(token in key_id.upper() or token in key_secret.upper() for token in placeholders)):
            return jsonify({"success": False, "error": "Razorpay credentials are not configured. Please contact SutraJyotish support."}), 503
        receipt = "sjcareer_" + secrets.token_hex(8)
        order = razorpay_client.order.create({
            "amount": PROFESSION_PRICE_PAISE,
            "currency": PROFESSION_CURRENCY,
            "receipt": receipt,
            "notes": {"product": "Profession Prediction Engine", "customer_email": email}
        })
        job = {
            "order_id": order["id"], "receipt": receipt,
            "customer": {"name": name, "email": email, "mobile": mobile, "question": question},
            "amount": PROFESSION_PRICE_PAISE, "currency": PROFESSION_CURRENCY,
            "payment_status": "created", "created_at": datetime.utcnow().isoformat(),
            "report_status": "not_started"
        }
        _profession_job_write(job)
        return jsonify({"success": True, "order_id": order["id"], "amount": PROFESSION_PRICE_PAISE,
                        "currency": PROFESSION_CURRENCY, "key_id": os.environ["RAZORPAY_KEY_ID"],
                        "name": "SutraJyotish", "description": "Profession Prediction Engine — 10-Year Horary Career Report"})
    except Exception as exc:
        print("PROFESSION ORDER ERROR:", repr(exc))
        return jsonify({"success": False, "error": "Unable to create payment order. Please try again."}), 500


@app.post("/api/profession/verify-payment")
def profession_verify_payment():
    """Verify Razorpay's signed checkout response on the server."""
    try:
        data = request.get_json(silent=True) or {}
        order_id = str(data.get("razorpay_order_id", "")).strip()
        payment_id = str(data.get("razorpay_payment_id", "")).strip()
        signature = str(data.get("razorpay_signature", "")).strip()
        job = _profession_job_read(order_id)
        if not job:
            return jsonify({"success": False, "error": "Payment order was not found."}), 404
        if not payment_id or not signature:
            return jsonify({"success": False, "error": "Missing payment verification details."}), 400
        # Always validate the signed checkout response and authoritative payment
        # record, including retries after a previously verified callback. Knowing
        # an order ID and payment ID alone must never re-issue a bearer token.
        razorpay_client.utility.verify_payment_signature({
            "razorpay_order_id": order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": signature
        })
        payment = razorpay_client.payment.fetch(payment_id)
        if (str(payment.get("order_id")) != order_id or int(payment.get("amount", 0)) != PROFESSION_PRICE_PAISE
                or str(payment.get("currency", "")).upper() != PROFESSION_CURRENCY
                or payment.get("status") not in ("captured", "authorized")):
            return jsonify({"success": False, "error": "Payment details do not match this order."}), 400
        if job.get("payment_status") == "verified":
            if job.get("payment_id") != payment_id:
                return jsonify({"success": False, "error": "This order has already been verified against another payment."}), 409
            # Re-issue a fresh two-hour bearer token only after re-verifying the
            # signed checkout response and matching Razorpay payment record.
            access_token = secrets.token_urlsafe(32)
            job["access_token_hash"] = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
            job["access_expires_at"] = (datetime.utcnow() + timedelta(hours=2)).isoformat()
            _profession_job_write(job)
            return jsonify({"success": True, "payment_id": payment_id, "access_token": access_token,
                            "message": "Payment already verified. Continue your consultation."})
        # If authorized but not captured, capture before granting report access.
        if payment.get("status") == "authorized":
            payment = razorpay_client.payment.capture(payment_id, PROFESSION_PRICE_PAISE)
            if payment.get("status") != "captured":
                return jsonify({"success": False, "error": "Payment is not yet captured. Please contact support."}), 409
        access_token = secrets.token_urlsafe(32)
        job.update({"payment_status": "verified", "payment_id": payment_id,
                    "payment_verified_at": datetime.utcnow().isoformat(),
                    "access_token_hash": hashlib.sha256(access_token.encode("utf-8")).hexdigest(),
                    # The raw token is returned once; only its hash is persisted.
                    "access_expires_at": (datetime.utcnow() + timedelta(hours=2)).isoformat()})
        _profession_job_write(job)
        return jsonify({"success": True, "payment_id": payment_id, "access_token": access_token,
                        "access_expires_in_seconds": 7200})
    except razorpay.errors.SignatureVerificationError:
        return jsonify({"success": False, "error": "Payment signature verification failed."}), 400
    except Exception as exc:
        print("PROFESSION PAYMENT VERIFY ERROR:", repr(exc))
        return jsonify({"success": False, "error": "Payment verification could not be completed. Please contact support with your order reference."}), 500


@app.post("/api/profession/generate")
def profession_generate_customer_report():
    """Generate a one-time report using only this paid customer's Horary chart."""
    try:
        job = _profession_access_job()
        if not job or not _profession_job_is_active(job):
            return jsonify({"success": False, "error": "Paid session not found or expired. Please contact support."}), 401
        # Capture the submission instant immediately on API entry, before city lookup.
        submitted_at_utc = datetime.now(pytz.utc)
        data = request.get_json(silent=True) or {}
        try:
            number = int(data.get("horary_number"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "Select a Horary number from 1 to 249."}), 400
        if number < 1 or number > 249:
            return jsonify({"success": False, "error": "Horary number must be between 1 and 249."}), 400
        place = str(data.get("place", "")).strip()[:180]
        if len(place) < 2:
            return jsonify({"success": False, "error": "Enter your city or town."}), 400
        if job.get("report_status") == "complete":
            if int(job.get("horary_number", -1)) == number:
                return jsonify(job.get("public_report") or {})
            return jsonify({"success": False, "error": "This paid session has already generated its one report."}), 409
        if job.get("report_status") == "generating":
            try:
                generating_at = datetime.fromisoformat(job.get("generating_at", ""))
            except Exception:
                generating_at = datetime.utcnow()
            if (datetime.utcnow() - generating_at).total_seconds() < 600:
                return jsonify({"success": False, "error": "Your report is already being generated. Please wait a moment."}), 409
        lat, lon = get_lat_lon_from_place(place)
        if lat is None or lon is None:
            return jsonify({"success": False, "error": "We could not locate that city or town. Please enter a more specific place, including state and country."}), 422
        # Claim the single report slot only after validating the city. Serialize
        # concurrent requests so one paid order cannot create two reports.
        with _PROFESSION_JOB_LOCK:
            latest_job = _profession_job_read(job["order_id"])
            if latest_job.get("report_status") == "complete":
                return jsonify(latest_job.get("public_report") or {}) if int(latest_job.get("horary_number", -1)) == number else (jsonify({"success": False, "error": "This paid session has already generated its one report."}), 409)
            if latest_job.get("report_status") == "generating":
                try:
                    generating_at = datetime.fromisoformat(latest_job.get("generating_at", ""))
                except Exception:
                    generating_at = datetime.utcnow()
                if (datetime.utcnow() - generating_at).total_seconds() < 600:
                    return jsonify({"success": False, "error": "Your report is already being generated. Please wait a moment."}), 409
            job = latest_job
            job["report_status"] = "generating"
            job["generating_at"] = datetime.utcnow().isoformat()
            _profession_job_write(job)
        # Convert the captured submission instant into the location's local time.
        timezone_name = None
        if _timezone_finder is not None:
            try:
                timezone_name = _timezone_finder.timezone_at(lat=float(lat), lng=float(lon))
            except Exception:
                timezone_name = None
        if not timezone_name:
            # India-only fallback; never silently assign Indian time to another country.
            if 6.0 <= float(lat) <= 38.0 and 68.0 <= float(lon) <= 98.0:
                timezone_name = "Asia/Kolkata"
            else:
                raise ValueError("Could not resolve the local timezone for this place. Please enter a more specific city.")
        local_tz = pytz.timezone(timezone_name)
        now_local = submitted_at_utc.astimezone(local_tz)
        dt_utc = submitted_at_utc.astimezone(pytz.utc).replace(tzinfo=None)
        result = build_horary_chart(number, dt_utc, float(lat), float(lon))
        horary_workspace = {
            **result,
            "question": job["customer"]["question"], "horary_number": number,
            "number": number, "place": place, "horary_place": place,
            "horary_datetime": now_local.strftime("%d-%m-%Y %H:%M:%S"),
            "birth_datetime": now_local.strftime("%d-%m-%Y %H:%M:%S"),
            "timezone": timezone_name, "latitude": float(lat), "longitude": float(lon),
            "customer_name": job["customer"]["name"],
            "customer_email": job["customer"]["email"],
            "customer_mobile": job["customer"]["mobile"],
            "payment_order_id": job["order_id"], "payment_id": job["payment_id"],
            "horary_result": {"question": job["customer"]["question"], "number": number,
                              "sign": result.get("asc_sign"), "degree": result.get("asc_degree")}
        }
        customer_question = job["customer"]["question"]
        q_upper = customer_question.upper()
        engine_question = ("PROMOTION" if "PROMOT" in q_upper else
                           "JOB_CHANGE" if "CHANGE" in q_upper else
                           "NEW_JOB" if "NEW JOB" in q_upper else "CAREER")
        report = _horary_career_report_data(engine_question, workspace_override=horary_workspace)
        report["meta"]["question"] = customer_question
        public_report = _profession_public_result(report)
        job.update({"report_status": "complete", "horary_number": number, "place": place,
                    "horary_timestamp_local": now_local.isoformat(), "timezone": timezone_name,
                    "latitude": float(lat), "longitude": float(lon),
                    "horary_workspace": horary_workspace, "public_report": public_report,
                    "report_generated_at": datetime.utcnow().isoformat()})
        _profession_job_write(job)
        return jsonify(public_report)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        try:
            failed_job = _profession_access_job()
            if failed_job and failed_job.get("report_status") == "generating":
                failed_job["report_status"] = "not_started"
                _profession_job_write(failed_job)
        except Exception:
            pass
        return jsonify({"success": False, "error": "Report generation failed. Your verified payment remains linked to your order; please retry or contact support."}), 500


@app.get("/api/profession/report")
def profession_get_customer_report():
    job = _profession_access_job()
    if not job or not _profession_job_is_active(job):
        return jsonify({"success": False, "error": "Paid session not found or expired."}), 401
    if job.get("report_status") != "complete":
        return jsonify({"success": False, "error": "Report has not been generated yet."}), 404
    return jsonify(job.get("public_report") or {})


# -------------------------------
# HEALTH
# -------------------------------
@app.route("/health")
def health():
    return jsonify({"status": "ok"})

@app.route("/palmistry")
def palmistry():
    return render_template("palmistry.html")

@app.route("/api/profession_prediction", methods=["POST"])
def api_profession_prediction():
    """Backward-compatible JSON endpoint using the active saved Horary chart."""
    try:
        data = request.get_json(silent=True) or {}
        r = _horary_career_report_data(data.get("question", "CAREER"))
        p, t = r["prediction"], r["timeline"]
        return jsonify({
            "success": True, "prediction": p.get("severity", "NEUTRAL"),
            "career_score": r["career_score"], "career_mode": p.get("career_mode", "SERVICE"),
            "positive_hits": r["positive_hits"], "negative_hits": r["negative_hits"],
            "status": r["status"], "income": r["income"],
            "career_promise": "Career indicators are assessed from the active Horary Sutra Grid.",
            "current_outlook": "Interpretation is based on the active Horary chart and existing Career rules.",
            "positive_indicators": p.get("positive_hits", 0), "challenges": p.get("negative_hits", 0),
            "outlook_24_month": t.get("best_window", "Under Analysis"),
            "outlook_10_year": t.get("ten_year_forecast", {}).get("annual_outlook", []),
            "outlook_10_year_periods": t.get("ten_year_forecast", {}).get("periods", []),
            "ten_year_forecast": t.get("ten_year_forecast", {}),
            "ten_year_coverage_percent": t.get("ten_year_forecast", {}).get("coverage_percent", 0),
            "difficulty_level": r["difficulty"],
            "grade": r["grade"], "performance_rating": r["performance"],
            "event_probability": r["probability"], "best_window": t.get("best_window", "Under Analysis"),
            "risk_window": t.get("risk_window", "Under Analysis"),
            "summary": p.get("prediction_summary", []), "events": p.get("events", []),
            "event_descriptions": p.get("event_descriptions", []),
        })
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(exc)}), 400

# SUTRA NEW NATAL ENTRY ROUTE
# ------------------------------------------------------------
# Platform -> Natal starts a fresh Natal birth-details workflow.
# IMPORTANT: render index.html with natal_entry=True directly.
# Do NOT redirect to "/" because "/" is the platform landing page.
# ------------------------------------------------------------
@app.route(
    "/natal_entry",
    methods=["GET"],
    endpoint="sutra_natal_entry"
)
def sutra_natal_entry():
    try:
        session.clear()

        import shutil as _shutil

        if os.path.exists(CACHE_DIR):
            _shutil.rmtree(
                CACHE_DIR,
                ignore_errors=True
            )

        os.makedirs(
            CACHE_DIR,
            exist_ok=True
        )

        response = app.make_response(render_template(
            "index.html",
            natal_entry=True
        ))
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    except Exception as e:
        import traceback
        traceback.print_exc()

        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

# SUTRA MATCH MAKING V1.1 ROUTES
# Additive module; existing workspaces are not replaced.

# SUTRA MATCH MAKING GEOCODE V1
# Match Making only. Does not alter Natal, Horary, Transit, or other workspaces.


# ============================================================
# SUTRA MATCH MAKING V1.2
# Additive module only — existing workspaces remain frozen.
# ============================================================


# ============================================================
# END SUTRA MATCH MAKING V1.2
# ============================================================

# ============================================================
# SUTRA MATCH MAKING V1.2
# SINGLE CANONICAL ROUTE BLOCK
# Existing Natal / Horary / Transit / Numerology / SutraCard
# workspaces are intentionally untouched.
# ============================================================

def _mm_normalize_dob(value):
    value = str(value or "").strip()
    if not value:
        raise ValueError("Date of Birth is required.")

    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(value, fmt).strftime("%d-%m-%Y")
        except ValueError:
            pass

    raise ValueError("Invalid Date of Birth. Use DD-MM-YYYY.")


def _mm_normalize_tob(value):
    value = str(value or "").strip()
    if not value:
        raise ValueError("Time of Birth is required.")

    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(value, fmt).strftime("%H:%M:%S")
        except ValueError:
            pass

    raise ValueError("Invalid Time of Birth. Use 24-hour HH:MM:SS.")


def _mm_float(value, field_name):
    try:
        text = str(value).strip().upper()
        return float(
            text.replace("N", "")
                .replace("S", "")
                .replace("E", "")
                .replace("W", "")
                .strip()
        )
    except (TypeError, ValueError):
        raise ValueError(f"Invalid {field_name}.")


def _mm_person_from_payload(data, key, default_name):
    person = data.get(key) or {}

    if not isinstance(person, dict):
        raise ValueError(f"Invalid {default_name} data.")

    dob = _mm_normalize_dob(person.get("dob"))
    tob = _mm_normalize_tob(person.get("tob"))

    name = str(person.get("name") or default_name).strip()
    place = str(person.get("place") or "").strip()
    timezone = str(person.get("timezone") or "Asia/Kolkata").strip()

    lat_raw = person.get("lat")
    lon_raw = person.get("lon")

    if lat_raw not in (None, "") and lon_raw not in (None, ""):
        lat = _mm_float(lat_raw, "latitude")
        lon = _mm_float(lon_raw, "longitude")
    else:
        if not place:
            raise ValueError(f"Place is required for {default_name}.")

        lat, lon = get_lat_lon_from_place(place)

        if lat is None or lon is None:
            raise ValueError(
                f"Unable to resolve the place for {default_name}."
            )

    return {
        "name": name,
        "dob": dob,
        "tob": tob,
        "place": place,
        "latitude": lat,
        "longitude": lon,
        "timezone": timezone,
    }


def _mm_generate_person(person):
    result = generate_charts(
        person["dob"],
        person["tob"],
        person["latitude"],
        person["longitude"],
        person["timezone"],
    )

    return {
        "name": person["name"],
        "birth_date": person["dob"],
        "birth_time": person["tob"],
        "place": person["place"],
        "latitude": person["latitude"],
        "longitude": person["longitude"],
        "timezone": person["timezone"],
        "lagna_chart": result.get("lagna_chart", {}),
        "lagna_chart_workspace": result.get("lagna_chart_workspace", {}),
        "bhav_chart": result.get("bhav_chart", {}),
        "planets": result.get("planets", []),
        "natal_table": result.get("natal_table", result.get("planets", [])),
        "horosoft_planets": result.get("horosoft_planets", []),
        "cusps": result.get("cusps", []),
        "kp_grid": result.get("kp_grid", []),
        "kp_249": result.get("kp_249", []),
        "current_dasa": result.get("current_dasa", {}),
        "running_dasa": result.get("running_dasa", ""),
        "vimshottari_rows": result.get("vimshottari_rows", []),
        "dasa_tree": result.get("dasa_tree", []),
        "asc_sign": result.get("asc_sign", ""),
        "asc_degree": result.get("asc_degree", 0),
        "asc_ruling": result.get("asc_ruling", ""),
        "moon_ruling": result.get("moon_ruling", ""),
        "day_lord": result.get("day_lord", ""),
        "numerology": result.get("numerology", {}),
    }


@app.route("/match_making", methods=["GET"])
def match_making():
    return render_template("match_making.html")


@app.route("/match_making_geocode", methods=["GET"])
def match_making_geocode():
    try:
        place = str(request.args.get("place") or "").strip()

        if len(place) < 2:
            return jsonify({
                "success": False,
                "error": "Enter a valid place."
            }), 400

        lat, lon = get_lat_lon_from_place(place)

        if lat is None or lon is None:
            try:
                lat, lon = get_lat_lon_from_place(f"{place}, India")
            except Exception:
                lat = lon = None

        if lat is None or lon is None:
            return jsonify({
                "success": False,
                "error": "Place not found. Please enter a more specific city/place."
            }), 404

        return jsonify({
            "success": True,
            "place": place,
            "latitude": float(lat),
            "longitude": float(lon)
        }), 200

    except Exception as exc:
        import traceback
        traceback.print_exc()
        return jsonify({
            "success": False,
            "error": str(exc)
        }), 500


@app.route("/match_making_api", methods=["POST"])
def match_making_api():
    """Match Making-only API; accepts both flat and nested V1 payloads."""
    try:
        data = request.get_json(silent=True) or {}
        nested_a = data.get("person_a") if isinstance(data.get("person_a"), dict) else None
        nested_b = data.get("person_b") if isinstance(data.get("person_b"), dict) else None

        if nested_a is not None or nested_b is not None:
            if nested_a is None or nested_b is None:
                return jsonify({"success": False, "error": "Both Person A and Person B birth details are required."}), 400
            result_a = _match_making_generate_one(nested_a)
            if result_a.get("success") is False:
                return jsonify(result_a), 400
            result_b = _match_making_generate_one(nested_b)
            if result_b.get("success") is False:
                return jsonify(result_b), 400
            return jsonify({"success": True, "person_a": result_a, "person_b": result_b})

        result = _match_making_generate_one(data)
        return jsonify(result), (400 if result.get("success") is False else 200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


def _match_making_normalize_date(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%d-%m-%Y")
        except ValueError:
            pass
    return raw


def _match_making_normalize_time(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(raw, fmt).strftime("%H:%M:%S")
        except ValueError:
            pass
    return raw


def _match_making_generate_one(data):
    if not isinstance(data, dict):
        return {"success": False, "error": "Invalid Match Making birth profile."}

    dob = _match_making_normalize_date(data.get("dob") or data.get("birth_date") or data.get("birthDate"))
    tob = _match_making_normalize_time(data.get("tob") or data.get("birth_time") or data.get("birthTime"))
    place = str(data.get("place") or "").strip()

    if not dob:
        return {"success": False, "error": "Date of Birth is required."}
    if not tob:
        return {"success": False, "error": "Time of Birth is required."}

    lat = data.get("lat", data.get("latitude"))
    lon = data.get("lon", data.get("longitude"))

    if lat not in (None, "") and lon not in (None, ""):
        lat = float(str(lat).replace("N", "").replace("S", "").strip())
        lon = float(str(lon).replace("E", "").replace("W", "").strip())
    else:
        lat, lon = get_lat_lon_from_place(place)
        if lat is None or lon is None:
            return {"success": False, "error": "Unable to resolve the place. Enter Latitude and Longitude."}

    timezone = str(data.get("timezone") or "Asia/Kolkata").strip()
    result = generate_charts(dob, tob, lat, lon, timezone)

    return {
        "success": True,
        "name": data.get("name", ""),
        "birth_date": dob,
        "birth_time": tob,
        "birth_details": {
            "dob": dob, "tob": tob, "place": place,
            "latitude": lat, "longitude": lon, "timezone": timezone
        },
        "lagna_chart": result.get("lagna_chart", {}),
        "lagna_chart_workspace": result.get("lagna_chart_workspace", {}),
        "bhav_chart": result.get("bhav_chart", {}),
        "planets": result.get("planets", []),
        "natal_table": result.get("natal_table", result.get("planets", [])),
        "cusps": result.get("cusps", []),
        "kp_grid": result.get("kp_grid", []),
        "kp_249": result.get("kp_249", []),
        "current_dasa": result.get("current_dasa", {}),
        "running_dasa": result.get("running_dasa", ""),
        "vimshottari_rows": result.get("vimshottari_rows", []),
        "dasa_tree": result.get("dasa_tree", []),
        "asc_sign": result.get("asc_sign", ""),
        "asc_degree": result.get("asc_degree", 0),
        "asc_ruling": result.get("asc_ruling", ""),
        "moon_ruling": result.get("moon_ruling", ""),
        "day_lord": result.get("day_lord", ""),
        "numerology": result.get("numerology", {})
    }
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
