from enum import Enum

class Direction(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"

class OptionType(str, Enum):
    CALL = "CALL"
    PUT = "PUT"

class Regime(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"
