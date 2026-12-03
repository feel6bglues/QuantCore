"""Regression tests for chained multi-event ex-rights adjustment during trading suspensions."""

from __future__ import annotations

import numpy as np
import pandas as pd

from qcore_data.adjuster import CorporateActionAdjuster


def test_moutai_2006_suspension_two_events_chained_exact() -> None:
    """600519.SH 2006-05-19 (10转10派3) + 2006-05-24 (股改10送1.2派5.91) -> 2006-05-25 resumption."""
    gbbq = pd.DataFrame(
        [
            {"symbol": "600519.SH", "date": "2006-05-19", "cash": 0.30, "split": 1.00, "rights": 0.0, "r_price": 0.0},
            {"symbol": "600519.SH", "date": "2006-05-24", "cash": 0.591, "split": 0.12, "rights": 0.0, "r_price": 0.0},
        ]
    )
    px = pd.DataFrame(
        [
            {"date": "2006-04-25", "open": 89.0, "high": 93.2, "low": 87.61, "close": 91.41, "volume": 3_970_400.0},
            {"date": "2006-05-25", "open": 45.0, "high": 47.0, "low": 38.10, "close": 39.59, "volume": 19_811_600.0},
        ]
    )
    adjuster = CorporateActionAdjuster(gbbq)
    qfq = adjuster.adjust(px, "600519.SH", adjust_type="qfq")
    hfq = adjuster.adjust(px, "600519.SH", adjust_type="hfq")

    # Sequential exchange ex-rights chain:
    # Step 1 (2006-05-19): p1 = (91.41 - 0.30) / (1 + 1.00) = 45.555
    # Step 2 (2006-05-24): p2 = (45.555 - 0.591) / (1 + 0.12) = 40.14642857142857
    p1 = (91.41 - 0.30) / 2.0
    p2 = (p1 - 0.591) / 1.12
    expected_factor = 91.41 / p2

    assert np.isclose(float(qfq["close"].iloc[0]), p2, rtol=1e-12)
    assert np.isclose(float(qfq["close"].iloc[1]), 39.59, rtol=1e-12)
    assert np.isclose(float(hfq["adj_factor"].iloc[1]), expected_factor, rtol=1e-12)
    # Volume-price turnover invariant: close * volume == adj_close * adj_volume
    assert np.allclose(px["close"] * px["volume"], qfq["close"] * qfq["adj_volume"], rtol=1e-12)


def test_suspension_chain_resets_on_next_distinct_ex_date() -> None:
    """Chained prev_close must apply only to events mapping to the same bar, then reset."""
    gbbq = pd.DataFrame(
        [
            {"symbol": "600000.SH", "date": "2006-05-05", "cash": 0.50, "split": 0.50, "rights": 0.0, "r_price": 0.0},
            {"symbol": "600000.SH", "date": "2006-05-10", "cash": 0.20, "split": 0.20, "rights": 0.0, "r_price": 0.0},
            {"symbol": "600000.SH", "date": "2006-06-01", "cash": 0.10, "split": 0.00, "rights": 0.0, "r_price": 0.0},
        ]
    )
    px = pd.DataFrame(
        [
            {"date": "2006-04-28", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.00, "volume": 1000.0},
            {"date": "2006-05-15", "open": 5.2, "high": 5.5, "low": 5.0, "close": 5.40, "volume": 2000.0},
            {"date": "2006-06-01", "open": 5.3, "high": 5.5, "low": 5.2, "close": 5.30, "volume": 1500.0},
        ]
    )
    hfq = CorporateActionAdjuster(gbbq).adjust(px, "600000.SH", adjust_type="hfq")

    # Bar 1 (2006-05-15): chained from 10.00
    p1 = (10.00 - 0.50) / 1.50
    p2 = (p1 - 0.20) / 1.20
    f_bar1 = 10.00 / p2

    # Bar 2 (2006-06-01): resets prev_close to actual close of bar 1 (5.40)
    p3 = (5.40 - 0.10) / 1.00
    f_bar2 = f_bar1 * (5.40 / p3)

    assert np.isclose(float(hfq["adj_factor"].iloc[0]), 1.0, rtol=1e-12)
    assert np.isclose(float(hfq["adj_factor"].iloc[1]), f_bar1, rtol=1e-12)
    assert np.isclose(float(hfq["adj_factor"].iloc[2]), f_bar2, rtol=1e-12)
