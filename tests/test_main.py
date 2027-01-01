import unittest
from unittest.mock import patch

from curl_cffi.requests.exceptions import RequestException
import pandas as pd
from yfinance.exceptions import YFRateLimitError

from src import main


class FetchYfinanceInfoTests(unittest.TestCase):
    def test_add_yfinance_per_maps_both_fields(self) -> None:
        stats = pd.DataFrame(
            {
                "銘柄名": ["銘柄A", "銘柄B", "銘柄C", "銘柄D"],
                "市場・商品区分": ["プライム", "スタンダード", "グロース", "PRO"],
                "33業種区分": ["水産・農林業", "食料品", "機械", "サービス業"],
                "現在値": [100, 200, 300, 400],
            },
            index=pd.Index(
                ["1301.T", "1302.T", "1303.T", "1304.T"], name="ticker"
            ),
        )
        info = {
            "1301.T": {"trailingPE": 12.5, "forwardPE": 10.2},
            "1302.T": {"trailingPE": None},
        }
        fetch_status = {
            "1301.T": main.INFO_FETCHED,
            "1302.T": main.INFO_FETCHED,
            "1303.T": f"{main.INFO_FETCH_FAILED}: RequestException: connection failed",
            "1304.T": main.INFO_RATE_LIMITED,
        }

        with patch.object(
            main, "fetch_yfinance_info", return_value=(info, fetch_status)
        ):
            result = main.add_yfinance_per(stats)

        self.assertEqual(
            result.columns[3:5].tolist(),
            [
                "実績PER",
                "予想PER",
            ],
        )
        self.assertNotIn("実績PER取得状態", result.columns)
        self.assertNotIn("予想PER取得状態", result.columns)
        self.assertEqual(result.loc["1301.T", "実績PER"], 12.5)
        self.assertEqual(result.loc["1301.T", "予想PER"], 10.2)
        self.assertTrue(pd.isna(result.loc["1302.T", "実績PER"]))
        self.assertTrue(pd.isna(result.loc["1302.T", "予想PER"]))
        self.assertEqual(
            result.loc["1303.T", "実績PER"],
            "取得失敗: RequestException: connection failed",
        )
        self.assertEqual(
            result.loc["1303.T", "予想PER"],
            "取得失敗: RequestException: connection failed",
        )
        self.assertEqual(
            result.loc["1304.T", "実績PER"], main.INFO_RATE_LIMITED
        )
        self.assertEqual(
            result.loc["1304.T", "予想PER"], main.INFO_RATE_LIMITED
        )

    def test_rate_limit_waits_and_resumes_at_unprocessed_ticker(self) -> None:
        attempts: dict[str, int] = {}
        call_order: list[str] = []

        class FakeTicker:
            def __init__(self, symbol: str) -> None:
                self.symbol = symbol

            def get_info(self) -> dict:
                call_order.append(self.symbol)
                attempts[self.symbol] = attempts.get(self.symbol, 0) + 1
                if self.symbol == "1302.T" and attempts[self.symbol] == 1:
                    raise YFRateLimitError()
                return {"symbol": self.symbol}

        with (
            patch.object(main.yf, "Ticker", side_effect=FakeTicker),
            patch.object(main.time, "sleep") as sleep,
            patch.object(main, "PER_BATCH_SIZE", 2),
            patch.object(main, "PER_BATCH_PAUSE_SECONDS", 0),
            patch.object(main, "PER_RATE_LIMIT_WAIT_SECONDS", (30,)),
        ):
            result = main.fetch_yfinance_info(["1301.T", "1302.T", "1303.T"])

        self.assertEqual(call_order, ["1301.T", "1302.T", "1302.T", "1303.T"])
        sleep.assert_called_once_with(30)
        info_by_ticker, status_by_ticker = result
        self.assertEqual(set(info_by_ticker), {"1301.T", "1302.T", "1303.T"})
        self.assertTrue(
            all(status == main.INFO_FETCHED for status in status_by_ticker.values())
        )

    def test_records_request_errors_as_failed(self) -> None:
        class FakeTicker:
            def __init__(self, symbol: str) -> None:
                self.symbol = symbol

            def get_info(self) -> dict:
                if self.symbol == "1302.T":
                    raise RequestException("connection failed")
                return {}

        with patch.object(main.yf, "Ticker", side_effect=FakeTicker):
            info_by_ticker, status_by_ticker = main.fetch_yfinance_info(
                ["1301.T", "1302.T"]
            )

        self.assertEqual(info_by_ticker, {"1301.T": {}})
        self.assertEqual(status_by_ticker["1301.T"], main.INFO_FETCHED)
        self.assertEqual(
            status_by_ticker["1302.T"],
            "取得失敗: RequestException: connection failed",
        )

    def test_stops_after_configured_rate_limit_retries(self) -> None:
        class RateLimitedTicker:
            def __init__(self, symbol: str) -> None:
                self.symbol = symbol

            def get_info(self) -> dict:
                raise YFRateLimitError()

        with (
            patch.object(main.yf, "Ticker", side_effect=RateLimitedTicker),
            patch.object(main.time, "sleep") as sleep,
            patch.object(main, "PER_BATCH_SIZE", 2),
            patch.object(main, "PER_RATE_LIMIT_WAIT_SECONDS", (30,)),
        ):
            result = main.fetch_yfinance_info(["1301.T", "1302.T"])

        info_by_ticker, status_by_ticker = result
        self.assertEqual(info_by_ticker, {})
        self.assertEqual(
            status_by_ticker,
            {
                "1301.T": main.INFO_RATE_LIMITED,
                "1302.T": main.INFO_RATE_LIMITED,
            },
        )
        sleep.assert_called_once_with(30)


if __name__ == "__main__":
    unittest.main()
