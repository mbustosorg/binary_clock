"""
 Copyright (C) 2025 Mauricio Bustos (m@bustos.org)
 This program is free software: you can redistribute it and/or modify
 it under the terms of the GNU General Public License as published by
 the Free Software Foundation, either version 3 of the License, or
 (at your option) any later version.
 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 GNU General Public License for more details.
 You should have received a copy of the GNU General Public License
 along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

import asyncio
import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import urllib.request
from zoneinfo import ZoneInfo

import colorbrewer
import websocket
from astral import LocationInfo
from astral.sun import sun
from pixelblaze import Pixelblaze

FORMAT = "%(asctime)s-%(module)s-%(lineno)d-%(message)s"
logger = logging.getLogger("binary-clock")

logging.basicConfig(level=logging.INFO,
                    format=FORMAT,
                    handlers=[
                        RotatingFileHandler("binary-clock.log", maxBytes=40000, backupCount=5),
                        logging.StreamHandler()
                    ])

WEATHER_URL = "https://wttr.in/Oakland?format=j1"
UPDATE_SECONDS = 900

CLOCK_NAME = "rafa_binary_clock"
PATTERN_NAME = "binary clock - shooting star"

# Push a phone notification via ntfy.sh after this many failed or degraded
# updates (weather or Pixelblaze) in a row (4 x 15 min = 1 hour). The topic comes from the environment
# so it stays out of the repo; alerts are skipped when it is unset.
NTFY_TOPIC = os.environ.get("NTFY_TOPIC")
ALERT_AFTER_FAILURES = 4

LOWER_TEMP_BOUND = 30.0
UPPER_TEMP_BOUND = 90.0

# Twilight location for brightness ramps (Oakland, CA — matches the weather
# location). astral handles DST and the exact longitude offset.
TZ = ZoneInfo("America/Los_Angeles")
LOC = LocationInfo(latitude=37.80, longitude=-122.27, timezone=str(TZ))

# Brightness curve endpoints. Seasonality only shifts *when* the ramps happen,
# not how bright the ends are.
NIGHT_BRIGHTNESS = 0.04  # floor, deep night
DAY_BRIGHTNESS = 0.25    # plateau, full daylight
BRIGHTNESS_GAMMA = 1.0   # set ~2.2 for perceptual smoothing of the low end

# Cache of today's twilight times so the astronomy runs once per day, not per frame.
_sun_cache = {}


def smoothstep(a, b, x):
    """Hermite ramp from 0 at x<=a to 1 at x>=b."""
    if a == b:
        return 0.0 if x < a else 1.0
    t = max(0.0, min(1.0, (x - a) / (b - a)))
    return t * t * (3.0 - 2.0 * t)


def _hours(dt):
    """Fractional hours-of-day for a datetime."""
    return dt.hour + dt.minute / 60.0 + dt.second / 3600.0


def sun_today(loc, tz, day):
    """(dawn, sunrise, sunset, dusk) in fractional hours for `day`, cached per day.

    Returns None at high latitudes where the sun never crosses the relevant
    angle and astral cannot compute twilight (polar day/night)."""
    if day not in _sun_cache:
        _sun_cache.clear()
        try:
            s = sun(loc.observer, date=day, tzinfo=tz)
        except ValueError:
            # No dawn/dusk today (far enough toward a pole) — fall back upstream.
            return None
        _sun_cache[day] = (_hours(s["dawn"]), _hours(s["sunrise"]),
                           _hours(s["sunset"]), _hours(s["dusk"]))
    return _sun_cache[day]


def seasonal_brightness(loc, tz, now):
    """Brightness for `now`, ramping up over dawn→sunrise and down over sunset→dusk.

    Civil twilight *is* the transition period, so the ramps line up with the
    sky getting light and dark. The bright window widens in summer and narrows
    in winter automatically as the twilight times shift with the date."""
    times = sun_today(loc, tz, now.date())
    if times is None:
        # Polar day/night — hold the night floor rather than guessing.
        return NIGHT_BRIGHTNESS ** BRIGHTNESS_GAMMA
    dawn, sunrise, sunset, dusk = times
    t = _hours(now)
    day_factor = smoothstep(dawn - 2, sunrise + 2, t) * (1.0 - smoothstep(sunset - 2, dusk + 2, t))
    return (NIGHT_BRIGHTNESS + (DAY_BRIGHTNESS - NIGHT_BRIGHTNESS) * day_factor) ** BRIGHTNESS_GAMMA

moonIndex = 2
MOON_PHASES = {"NEW_MOON" : 0,
    "WAXING_CRESCENT": 1,
    "FIRST_QUARTER": 2,
    "WAXING_GIBBOUS": 3,
    "FULL_MOON": 4,
    "WANING_GIBBOUS": 5,
    "LAST_QUARTER": 6,
    "WANING_CRESCENT": 7}


# weatherIndex buckets for the Pixelblaze pattern, keyed by wttr.in weatherCode.
# Codes not listed here send -1 (unknown) and are reported as a problem.
WEATHER_KIND = {
    # 0: sunny
    113: 0,
    # 1: partly cloudy
    116: 1,
    # 2: cloudy
    119: 2,
    # 3: overcast, haze, smoke, dust, mist, fog
    122: 3, 125: 3, 128: 3, 131: 3, 134: 3, 137: 3, 140: 3, 143: 3, 146: 3,
    149: 3, 152: 3, 155: 3, 158: 3, 161: 3, 248: 3, 260: 3,
    # 4: drizzle, rain, sleet, ice pellets, thundery rain
    176: 4, 182: 4, 185: 4, 200: 4, 263: 4, 266: 4, 281: 4, 284: 4, 293: 4,
    296: 4, 299: 4, 302: 4, 305: 4, 308: 4, 311: 4, 314: 4, 317: 4, 320: 4,
    350: 4, 353: 4, 356: 4, 359: 4, 362: 4, 365: 4, 374: 4, 377: 4, 386: 4,
    389: 4,
    # 5: snow, blizzard, thundery snow
    179: 5, 227: 5, 230: 5, 323: 5, 326: 5, 329: 5, 332: 5, 335: 5, 338: 5,
    368: 5, 371: 5, 392: 5, 395: 5,
}


def fetch_weather():
    """Raw wttr.in JSON. Raises on network errors or a body that isn't JSON."""
    request = urllib.request.Request(WEATHER_URL, headers={"User-Agent": "binary-clock"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def parse_weather(data, now):
    """Pull out only the fields the clock uses, each independently.

    Returns (weather, problems). A missing or unexpected field leaves its value
    as None (or -1 for weatherIndex) and adds a line to problems, so the rest
    of the update still goes through."""
    problems = []
    weather = {"high_f": None, "moon_index": None, "weather_index": -1,
               "forecast_label": None, "description": None}

    days = data.get("weather") if isinstance(data, dict) else None
    if not days:
        problems.append("no daily forecasts in response")
        return weather, problems

    try:
        weather["high_f"] = float(days[0]["maxtempF"])
    except (KeyError, TypeError, ValueError) as e:
        problems.append(f"high temperature unreadable: {e!r}")

    try:
        phase = days[0]["astronomy"][0]["moon_phase"].strip().upper().replace(" ", "_")
        if phase in MOON_PHASES:
            weather["moon_index"] = MOON_PHASES[phase]
        else:
            problems.append(f"unknown moon phase {phase!r}")
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        problems.append(f"moon phase unreadable: {e!r}")

    # Forecast for ~6 hours from now: wttr.in gives 3-hourly slots per day,
    # with time as "0", "300", ... "2100".
    target = now + datetime.timedelta(hours=6)
    chosen = None
    for day in days:
        try:
            if datetime.date.fromisoformat(day["date"]) < target.date():
                continue
            for slot in day["hourly"]:
                if datetime.date.fromisoformat(day["date"]) > target.date() or int(slot["time"]) // 100 >= target.hour:
                    chosen = (day["date"], slot)
                    break
        except (KeyError, TypeError, ValueError) as e:
            problems.append(f"hourly forecast unreadable: {e!r}")
            break
        if chosen:
            break
    if chosen is None:
        problems.append("no hourly forecast for 6 hours from now")
        return weather, problems

    date, slot = chosen
    try:
        code = int(slot["weatherCode"])
        weather["description"] = f"{code} {slot.get('weatherDesc', [{}])[0].get('value', '?').strip()}"
        weather["forecast_label"] = f"{date} @ {int(slot['time']) // 100:02d}:00"
        if code in WEATHER_KIND:
            weather["weather_index"] = WEATHER_KIND[code]
        else:
            problems.append(f"unknown weather code {weather['description']}; add it to WEATHER_KIND")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
        problems.append(f"weather code unreadable: {e!r}")
    return weather, problems


def notify(message):
    """Best-effort phone notification; never raises."""
    if not NTFY_TOPIC:
        return
    try:
        request = urllib.request.Request(f"https://ntfy.sh/{NTFY_TOPIC}", data=message.encode(),
                                         headers={"Title": "Binary clock"})
        urllib.request.urlopen(request, timeout=15).close()
    except Exception:
        logger.exception("Could not send notification")


def temperature_rgb(high_f):
    """RdBu colour (0-255 strings) for today's high temperature."""
    temp_bucket = -max(0, min(10, int((high_f - LOWER_TEMP_BOUND) /
                                      (UPPER_TEMP_BOUND - LOWER_TEMP_BOUND) * 10))) + 10
    color = colorbrewer.diverging["RdBu"][11][temp_bucket]
    red = color.split(",")[0].split("(")[1]
    green = color.split(",")[1]
    blue = color.split(",")[2].split(")")[0]
    return red, green, blue


class PixelblazeClient:
    """Minimal websocket client for the few commands the clock needs.

    pixelblaze-client (1.1.7 and 1.1.8) crashes with "No active exception to
    reraise" when a Pixelblaze on firmware 4.0 sends message types it doesn't
    know. This sends the same JSON commands and ignores any message it isn't
    waiting for."""

    PROGRAM_LIST = 7     # binary message type for listPrograms replies
    FRAME_LAST = 4       # binary frame flag: last frame of a message

    def __init__(self, ip, timeout=5):
        self.ip = ip
        self.ws = websocket.create_connection(f"ws://{ip}:81", timeout=timeout)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.ws.close()

    def send(self, command):
        self.ws.send(json.dumps(command))

    def _receive_until(self, done, seconds):
        """Read frames until done(opcode, data) returns a value, or time runs out."""
        deadline = datetime.datetime.now() + datetime.timedelta(seconds=seconds)
        while datetime.datetime.now() < deadline:
            try:
                opcode, data = self.ws.recv_data()
            except websocket.WebSocketTimeoutException:
                continue
            result = done(opcode, data)
            if result is not None:
                return result
        raise TimeoutError(f"no reply from Pixelblaze at {self.ip}")

    def config(self):
        self.send({"getConfig": True})

        def is_config(opcode, data):
            if opcode == websocket.ABNF.OPCODE_TEXT and data.startswith(b'{"name"'):
                return json.loads(data)
        return self._receive_until(is_config, 10)

    def pattern_id(self, name):
        self.send({"listPrograms": True})
        listing = bytearray()

        def is_last_listing_frame(opcode, data):
            if opcode == websocket.ABNF.OPCODE_BINARY and len(data) >= 2 and data[0] == self.PROGRAM_LIST:
                listing.extend(data[2:])
                if data[1] & self.FRAME_LAST:
                    return True
        self._receive_until(is_last_listing_frame, 10)
        for line in listing.decode(errors="replace").splitlines():
            pattern_id, _, pattern_name = line.partition("\t")
            if pattern_name == name:
                return pattern_id
        raise LookupError(f"pattern {name!r} not found on Pixelblaze at {self.ip}")

    def set_pattern(self, pattern_id):
        self.send({"activeProgramId": pattern_id, "save": False})

        # Wait for the switch so the controls below apply to the new pattern.
        def is_active(opcode, data):
            if opcode == websocket.ABNF.OPCODE_TEXT and data.startswith(b'{"activeProgram"'):
                return True
        self._receive_until(is_active, 5)

    def set_brightness(self, brightness):
        self.send({"brightness": max(0.0, min(1.0, brightness)), "save": False})

    def set_controls(self, controls):
        self.send({"setControls": controls, "save": False})

    def set_variables(self, variables):
        self.send({"setVars": variables})


def find_clock():
    """IP of the Pixelblaze named CLOCK_NAME, or None. Never raises."""
    try:
        addresses = list(Pixelblaze.EnumerateAddresses(timeout=5000))
    except Exception:
        logger.exception("Pixelblaze discovery failed")
        return None
    for ip in addresses:
        logger.info(f"Checking to see if '{ip}' is the correct one...")
        try:
            with PixelblazeClient(ip) as pb:
                if pb.config().get("name") == CLOCK_NAME:
                    logger.info(f"Found {CLOCK_NAME} at '{ip}'")
                    return ip
        except Exception as e:
            logger.warning(f"\tCould not read config from '{ip}': {e!r}")
    logger.warning(f"{CLOCK_NAME} not found among {addresses}")
    return None


def update_clock(ip, brightness, weather):
    with PixelblazeClient(ip) as pb:
        pb.set_pattern(pb.pattern_id(PATTERN_NAME))
        pb.set_brightness(brightness)
        if weather and weather["high_f"] is not None:
            red, green, blue = temperature_rgb(weather["high_f"])
            pb.set_controls({"sliderTempRed": float(red) / 256.0,
                             "sliderTempGreen": float(green) / 256.0,
                             "sliderTempBlue": float(blue) / 256.0})
        if weather and weather["moon_index"] is not None:
            pb.set_variables({"moonIndex": float(weather["moon_index"])})
        if weather:
            pb.set_variables({"weatherIndex": float(weather["weather_index"])})


async def get_weather() -> None:
    clock_ip = None
    failures = 0
    alerted = False
    while True:
        now = datetime.datetime.now(TZ)
        # Brightness needs only the clock and astral, so it is set every
        # cycle even when the weather can't be fetched.
        brightness = seasonal_brightness(LOC, TZ, now)
        logger.info(f"\tBrightness: {brightness:.2f}")

        weather, problems = None, []
        try:
            logger.info("Getting weather update...")
            data = await asyncio.to_thread(fetch_weather)
            weather, problems = parse_weather(data, now)
        except Exception as e:
            logger.exception("Weather fetch failed")
            problems = [f"fetch failed: {e!r}"]
        for problem in problems:
            logger.warning(f"\tWeather problem: {problem}")
        if weather:
            logger.info(f"\tForecast for: {weather['forecast_label']}: {weather['description']}")
            logger.info(f"\tHigh: {weather['high_f']}  Moon index: {weather['moon_index']}  "
                        f"Weather index: {weather['weather_index']}")

        if clock_ip is None:
            clock_ip = await asyncio.to_thread(find_clock)
        if clock_ip is None:
            problems.append(f"{CLOCK_NAME} not found on the network")
        else:
            logger.info(f"\tSetting parameters for: {clock_ip}")
            try:
                await asyncio.to_thread(update_clock, clock_ip, brightness, weather)
            except Exception as e:
                logger.exception("Exception during setting variables")
                problems.append(f"could not update Pixelblaze: {e!r}")
                clock_ip = None  # look for it again next cycle, in case its address changed

        if problems:
            failures += 1
            if failures >= ALERT_AFTER_FAILURES and not alerted:
                notify(f"Clock updates failing for {failures * UPDATE_SECONDS // 60} min: {problems[0]}")
                alerted = True
        else:
            if alerted:
                notify("Clock updates working again")
            failures, alerted = 0, False
            logger.info("Complete")
        await asyncio.sleep(UPDATE_SECONDS)


if __name__ == '__main__':
    asyncio.run(get_weather())
