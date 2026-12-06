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
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from zoneinfo import ZoneInfo

import python_weather
import colorbrewer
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


# weatherIndex buckets for the Pixelblaze pattern, keyed by wttr.in / python_weather Kind code.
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


async def get_weather() -> None:
    pixelblazes = list(Pixelblaze.EnumerateAddresses(timeout=5000))
    clock_ipaddress = None
    for ipAddress in pixelblazes:
        with Pixelblaze(ipAddress) as pb:
            logger.info(f"Checking to see if '{ipAddress}' is the correct one...")
            config = pb.getConfigSettings()
            if config["name"] == "rafa_binary_clock":
                clock_ipaddress = ipAddress
                logger.info(f"Found rafa_binary_clock at '{clock_ipaddress}'")
                break
    if clock_ipaddress is None:
        logger.info("Rebooting due to rafa_binary_clock not found on the network")
        #os.system("sudo reboot")
    while True:
        async with python_weather.Client(unit=python_weather.IMPERIAL) as client:
            try:
                brightness = seasonal_brightness(LOC, TZ, datetime.datetime.now(TZ))

                logger.info("Getting weather update...")
                # weather = await client.get('San+Luis+Obispo')
                weather = await client.get('Oakland')

                hour = datetime.datetime.now().time().hour
                current_daily_forecast = None
                current_forecast = None
                for forecast in weather.daily_forecasts[0].hourly_forecasts:
                    if forecast.time.hour >= hour + 6:
                        current_daily_forecast = weather.daily_forecasts[0]
                        current_forecast = forecast
                        break
                if not current_forecast:
                    for forecast in weather.daily_forecasts[1].hourly_forecasts:
                        if forecast.time.hour >= hour - 18:
                            current_daily_forecast = weather.daily_forecasts[1]
                            current_forecast = forecast
                            break
                if not current_forecast:
                    logger.info(f"\tCurrent forecast logic failed")
                    current_daily_forecast = weather.daily_forecasts[0]
                    current_forecast = weather.daily_forecasts[0].hourly_forecasts[0]
                logger.info(f"\tForecast for: {current_daily_forecast.date.strftime('%Y-%m-%d')} @ {current_forecast.time.strftime('%H:%M')}")

                temp_bucket = -max(0, min(10, int((weather.daily_forecasts[0].highest_temperature - LOWER_TEMP_BOUND) /
                                                  (UPPER_TEMP_BOUND - LOWER_TEMP_BOUND) * 10))) + 10
                color = colorbrewer.diverging["RdBu"][11][temp_bucket]
                red = color.split(",")[0].split("(")[1]
                green = color.split(",")[1]
                blue = color.split(",")[2].split(")")[0]
                pattern_name = "binary clock - shooting star"
                logger.info(f"\tPattern name: {pattern_name}")
                logger.info(f"\tMoon phase: {weather.daily_forecasts[0].moon_phase.name}")
                logger.info(f"\tToday Weather: {weather.daily_forecasts[0].hourly_forecasts[4].kind.name}")
                logger.info(f"\tTomorrow Weather: {weather.daily_forecasts[1].hourly_forecasts[4].kind.name}")
                logger.info(f"\tWeather in 6 Hours: {current_forecast.kind.name}")
                logger.info(f"\tBrightness: {brightness:.2f}")
                with Pixelblaze(clock_ipaddress) as pb:
                    logger.info(f"\tSetting parameters for: {ipAddress}")
                    try:
                        pb.setActivePatternByName(pattern_name)
                        pb.setActiveControls({"sliderTempRed": float(red) / 256.0})
                        pb.setActiveControls({"sliderTempGreen": float(green) / 256.0})
                        pb.setActiveControls({"sliderTempBlue": float(blue) / 256.0})
                        pb.setActiveVariables({"moonIndex": float(MOON_PHASES[weather.daily_forecasts[0].moon_phase.name])})
                        pb.setBrightnessSlider(brightness)
                        if current_forecast.kind.value in WEATHER_KIND:
                            pb.setActiveVariables({"weatherIndex": float(WEATHER_KIND[current_forecast.kind.value])})
                        else:
                            pb.setActiveVariables({"weatherIndex": -1.0})
                    except Exception as e:
                        logger.info(f"Exception during setting variables {e}")
                        os.system("sudo reboot")
                logger.info("Complete")
            except Exception as e:
                logger.info(f"Exception during setting weather and variables {e}")
                #os.system("sudo reboot")
            await asyncio.sleep(900)


if __name__ == '__main__':
    asyncio.run(get_weather())
