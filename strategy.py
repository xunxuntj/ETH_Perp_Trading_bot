"""
Backward-compatible module alias pointing to the archived A1/V1 SuperTrend engine
(`archive/a1_v1_supertrend/strategy_a1_v1.py`).

Keeping this lightweight alias at the repository root guarantees:
  1. Zero-code 5-second hot rollback via `STRATEGY_MODE=v1_supertrend`
  2. 100% backward compatibility with all historical V1 unit tests and monkeypatches
"""

import sys
from archive.a1_v1_supertrend import strategy_a1_v1 as _a1_strategy_module

sys.modules[__name__] = _a1_strategy_module
