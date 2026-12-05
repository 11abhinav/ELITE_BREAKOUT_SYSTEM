import threading
from datetime import datetime
from unittest.mock import MagicMock
import pandas as pd

from app.market_data.services.fetch_coordinator import FetchCoordinator
from app.market_data.core.models import NormalizedMarketData, DataProvenance
from app.live_wealth_monitor import DataHealthGate, DataHealthStatus


def test_fetch_coordinator_waiter_receives_result():
    barrier = threading.Event()
    expected = NormalizedMarketData(
        symbol="INFY",
        timeframe="1d",
        dataframe=pd.DataFrame({"Close": [1500.0]}),
        provenance=DataProvenance("UPSTOX", datetime.now(), 10.0, 1),
    )

    def slow_fetch(symbol, tf, r_from, r_to):
        barrier.wait(timeout=2.0)
        return expected

    provider = MagicMock()
    provider.fetch_ohlcv.side_effect = slow_fetch
    pm = MagicMock()
    pm.get_best_provider.return_value = provider

    coord = FetchCoordinator(pm)
    results = [None, None]

    def run_req(idx):
        results[idx] = coord.fetch_delta("INFY", "1d", datetime(2026, 1, 1), datetime(2026, 1, 2))

    t1 = threading.Thread(target=run_req, args=(0,))
    t2 = threading.Thread(target=run_req, args=(1,))
    t1.start()
    t2.start()
    threading.Timer(0.1, barrier.set).start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results[0] is expected
    assert results[1] is expected


def test_data_health_gate_accepts_lowercase_columns():
    df = pd.DataFrame({
        "open": [100.0] * 60,
        "high": [105.0] * 60,
        "low": [95.0] * 60,
        "close": [102.0] * 60,
        "volume": [10000] * 60,
    })
    status, reason = DataHealthGate.check_health("INFY", df)
    assert status == DataHealthStatus.GREEN
    assert reason is None
