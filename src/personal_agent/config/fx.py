"""The one EUR to USD rate of Seshat (FRE-1927).

The rate lives in ``config/fx/eur_usd.yaml``: the monthly average of the European Central Bank for the
last complete month. The model catalog, the dev broker and the cost ledger read it through this
module. A second rate in ``config/`` or ``src/`` fails ``tests/personal_agent/config/test_fx_eur_usd.py``.
"""

from __future__ import annotations

import functools
from decimal import Decimal
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field

from personal_agent.config.env_loader import warn_if_legacy_eur_usd_rate_set

DEFAULT_EUR_USD_PATH = Path(__file__).resolve().parents[3] / "config" / "fx" / "eur_usd.yaml"


class EurUsdRate(BaseModel):
    """The committed EUR to USD rate.

    Attributes:
        rate: USD for one EUR. A string in the file, so that the value stays exact.
        month: The month of the average, ``YYYY-MM``.
        series: The ECB series that the value comes from.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rate: Decimal = Field(gt=0, allow_inf_nan=False)
    month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    series: str = Field(min_length=1)


@functools.lru_cache(maxsize=4)
def _load(path_str: str) -> EurUsdRate:
    """Read and validate the file once for a path."""
    with Path(path_str).open(encoding="utf-8") as handle:
        return EurUsdRate.model_validate(yaml.safe_load(handle))


def load_eur_usd(path: Path = DEFAULT_EUR_USD_PATH) -> EurUsdRate:
    """Load the committed EUR to USD rate.

    Args:
        path: The YAML file.

    Returns:
        The validated, frozen rate record.

    Raises:
        pydantic.ValidationError: If a value is missing or wrong.
        FileNotFoundError: If the file is missing. There is no fallback rate.
    """
    warn_if_legacy_eur_usd_rate_set()
    return _load(str(path))


def eur_usd_rate() -> Decimal:
    """Return the one EUR to USD rate: USD for one EUR.

    Returns:
        The rate from ``config/fx/eur_usd.yaml``.
    """
    return load_eur_usd().rate
