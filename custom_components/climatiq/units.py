"""Unit conversions for measured inputs. Standard library only."""

# Units per W and per m³/h.
POWER = {
    "mW": 1000,
    "W": 1,
    "kW": 1 / 1000,
    "MW": 1 / 1e6,
    "GW": 1 / 1e9,
    "TW": 1 / 1e12,
    "BTU/h": 1 / 0.29307107,
}
FLOW = {
    "m³/h": 1,
    "m³/min": 1 / 60,
    "m³/s": 1 / 3600,
    "L/h": 1000,
    "L/min": 1000 / 60,
    "L/s": 1000 / 3600,
    "mL/s": 1e6 / 3600,
    "ft³/min": 1 / (60 * 0.3048**3),
    "gal/h": 1 / (231 * 0.0254**3),
    "gal/min": 1 / (60 * 231 * 0.0254**3),
    "gal/d": 24 / (231 * 0.0254**3),
}


def to_celsius(value, unit):
    """Temperature in °C. Raises KeyError for an unknown unit."""
    return {
        "°C": lambda: value,
        "°F": lambda: (value - 32.0) / 1.8,
        "K": lambda: value - 273.15,
    }[unit]()
