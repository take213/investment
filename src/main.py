"""東証上場銘柄の5年間の株価を取得し、価格レンジ内の位置をCSVに出力する。"""

from datetime import date, timedelta
from pathlib import Path
import time

import pandas as pd
import yfinance as yf
from tqdm import tqdm
from curl_cffi.requests.exceptions import RequestException
from yfinance.exceptions import YFException, YFRateLimitError

PRICE_COLUMNS = ["最安値", "最高値", "現在値", "スケール(0-100)"]
MARKET_COLUMN = "市場・商品区分"
INDUSTRY_COLUMN = "33業種区分"
PER_FIELDS = {"実績PER": "trailingPE", "予想PER": "forwardPE"}
PER_BATCH_SIZE = 50
PER_BATCH_PAUSE_SECONDS = 2
PER_RATE_LIMIT_WAIT_SECONDS = (30, 60, 120)
INFO_FETCHED = "取得成功"
INFO_FETCH_FAILED = "取得失敗"
INFO_RATE_LIMITED = "レート制限で未取得"
PER_DATA_MISSING = "データなし（情報取得成功・PER項目なし）"
PER_FETCHED = "取得済み"
PER_STATUS_UNKNOWN = "判定不能（前回取得状態未記録）"
LISTING_CSV = Path(__file__).resolve().parents[1] / "data" / "data_j.csv"
OUTPUT_FILE = LISTING_CSV.with_name("investment_stats.csv")


def _as_series(value: pd.Series | pd.DataFrame | None) -> pd.Series | None:
    if isinstance(value, pd.DataFrame):
        return value.iloc[:, 0] if value.shape[1] else None
    return value


def _find_ticker_series(
    stock_df: pd.DataFrame, ticker: str, field_names: list[str]
) -> pd.Series | None:
    columns = stock_df.columns
    if isinstance(columns, pd.MultiIndex):
        for field in field_names:
            for key in ((ticker, field), (field, ticker)):
                if key in columns:
                    return _as_series(stock_df[key])
    else:
        for column in columns:
            label = str(column)
            if label.startswith(ticker) and any(
                field.casefold() in label.casefold() for field in field_names
            ):
                return _as_series(stock_df[column])
    return None


def compute_ticker_stats(stock_df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    if isinstance(stock_df.columns, pd.MultiIndex):
        tickers = sorted({str(column[0]) for column in stock_df.columns})
    else:
        tickers = sorted(
            {str(column).split()[0].split("_")[0] for column in stock_df.columns}
        )

    for ticker in tickers:
        high_series = _find_ticker_series(stock_df, ticker, ["High", "HIGH"])
        low_series = _find_ticker_series(stock_df, ticker, ["Low", "LOW"])
        close_series = _find_ticker_series(
            stock_df, ticker, ["Close", "Adj Close", "Adj_Close"]
        )
        if high_series is None or low_series is None or close_series is None:
            continue

        close_series = close_series.dropna()
        if close_series.empty:
            continue

        high = high_series.max()
        low = low_series.min()
        current = close_series.iloc[-1]
        scaled = (
            (current - low) / (high - low) * 100
            if pd.notna(high) and pd.notna(low) and high > low
            else float("nan")
        )
        rows.append(
            {
                "ticker": ticker,
                "最安値": low,
                "最高値": high,
                "現在値": current,
                "スケール(0-100)": scaled,
            }
        )

    if not rows:
        return pd.DataFrame(
            columns=PRICE_COLUMNS,
            index=pd.Index([], name="ticker"),
        )
    return pd.DataFrame(rows).set_index("ticker")


def add_listing_metadata(
    stats_df: pd.DataFrame, listing_df: pd.DataFrame
) -> pd.DataFrame:
    catalog = listing_df.drop_duplicates("コード").copy()
    catalog["コード"] = catalog["コード"].astype(str)
    catalog = catalog.set_index("コード")

    result = stats_df.copy()
    codes = result.index.to_series().astype(str).str.split(".", n=1).str[0]
    result["銘柄名"] = codes.map(catalog["銘柄名"])
    if MARKET_COLUMN in catalog.columns:
        result[MARKET_COLUMN] = codes.map(catalog[MARKET_COLUMN])
    else:
        result[MARKET_COLUMN] = None
    if INDUSTRY_COLUMN in catalog.columns:
        result[INDUSTRY_COLUMN] = codes.map(catalog[INDUSTRY_COLUMN])
    else:
        result[INDUSTRY_COLUMN] = None

    metadata_columns = ["銘柄名", MARKET_COLUMN, INDUSTRY_COLUMN]
    columns = metadata_columns + [
        column for column in result.columns if column not in metadata_columns
    ]
    return result[columns]


def fetch_yfinance_info(
    tickers: list[str],
) -> tuple[dict[str, dict[str, object]], dict[str, str]]:
    info_by_ticker: dict[str, dict[str, object]] = {}
    status_by_ticker: dict[str, str] = {}
    failures: dict[str, str] = {}
    pending = tickers.copy()
    rate_limit_retries = 0
    hide_exceptions = yf.config.debug.hide_exceptions
    yf.config.debug.hide_exceptions = False

    try:
        with tqdm(total=len(tickers), desc="PER情報取得", unit="銘柄") as progress:
            while pending:
                batch = pending[:PER_BATCH_SIZE]
                remaining = pending[PER_BATCH_SIZE:]
                for index, ticker in enumerate(batch):
                    try:
                        info = yf.Ticker(ticker).get_info()
                    except YFRateLimitError:
                        pending = batch[index:] + remaining
                        if rate_limit_retries >= len(PER_RATE_LIMIT_WAIT_SECONDS):
                            for pending_ticker in pending:
                                status_by_ticker[pending_ticker] = INFO_RATE_LIMITED
                            print(
                                "レート制限が継続したためPER取得を中断します。"
                                f"未処理: {len(pending)} 銘柄"
                            )
                            pending = []
                            break

                        wait_seconds = PER_RATE_LIMIT_WAIT_SECONDS[
                            rate_limit_retries
                        ]
                        rate_limit_retries += 1
                        print(
                            f"Yahoo Financeのレート制限。{wait_seconds} 秒待って"
                            f"未処理 {len(pending)} 銘柄から再開します "
                            f"({rate_limit_retries}/{len(PER_RATE_LIMIT_WAIT_SECONDS)})。"
                        )
                        time.sleep(wait_seconds)
                        break
                    except (YFException, RequestException) as error:
                        status_by_ticker[ticker] = INFO_FETCH_FAILED
                        failures[ticker] = f"{type(error).__name__}: {error}"
                        progress.update(1)
                        rate_limit_retries = 0
                    else:
                        info_by_ticker[ticker] = info
                        status_by_ticker[ticker] = INFO_FETCHED
                        progress.update(1)
                        rate_limit_retries = 0
                else:
                    pending = remaining
                    if pending:
                        time.sleep(PER_BATCH_PAUSE_SECONDS)
    finally:
        yf.config.debug.hide_exceptions = hide_exceptions

    if failures:
        print(f"PER情報取得失敗: {len(failures)} 銘柄")
        for ticker, error in list(failures.items())[:10]:
            print(f"  {ticker}: {error}")

    return info_by_ticker, status_by_ticker


def add_yfinance_per(stats_df: pd.DataFrame) -> pd.DataFrame:
    result = stats_df.copy()
    tickers = result.index.astype(str).tolist()
    if tickers:
        info_by_ticker, fetch_status_by_ticker = fetch_yfinance_info(tickers)
    else:
        info_by_ticker = {}
        fetch_status_by_ticker = {}

    for column, field in PER_FIELDS.items():
        values = {}
        statuses = {}
        for ticker in tickers:
            fetch_status = fetch_status_by_ticker.get(ticker, PER_STATUS_UNKNOWN)
            if fetch_status != INFO_FETCHED:
                statuses[ticker] = fetch_status
                continue

            value = info_by_ticker[ticker].get(field)
            if value is None or pd.isna(value):
                statuses[ticker] = PER_DATA_MISSING
            else:
                values[ticker] = value
                statuses[ticker] = PER_FETCHED

        result[column] = pd.Series(values, dtype="object").reindex(result.index)
        status_column = f"{column}取得状態"
        result[status_column] = pd.Series(statuses, dtype="object").reindex(
            result.index
        )
        print(f"{status_column}: {result[status_column].value_counts().to_dict()}")

    per_columns = [
        item
        for column in PER_FIELDS
        for item in (column, f"{column}取得状態")
    ]
    metadata_columns = [
        "銘柄名",
        MARKET_COLUMN,
        INDUSTRY_COLUMN,
        *per_columns,
    ]
    columns = metadata_columns + [
        column for column in result.columns if column not in metadata_columns
    ]
    return result[columns]


def download_batch(
    batch: list[str],
    start_date: date,
    end_date: date,
    ticker_data: dict[str, pd.DataFrame],
) -> int:
    batch_df = yf.download(
        batch,
        start=start_date,
        end=end_date,
        group_by="ticker",
        threads=False,
        progress=False,
    )
    if batch_df.empty:
        return 0

    downloaded = 0
    for ticker in batch:
        if isinstance(batch_df.columns, pd.MultiIndex):
            if ticker in batch_df.columns.get_level_values(0):
                ticker_df = batch_df[ticker]
            elif ticker in batch_df.columns.get_level_values(1):
                ticker_df = batch_df.xs(ticker, axis=1, level=1)
            else:
                continue
        elif len(batch) == 1:
            ticker_df = batch_df
        else:
            continue

        close_series = _as_series(ticker_df.get("Close"))
        if close_series is not None and close_series.notna().any():
            if ticker not in ticker_data:
                downloaded += 1
            ticker_data[ticker] = ticker_df
    return downloaded


def download_batches(
    tickers: list[str],
    start_date: date,
    end_date: date,
    ticker_data: dict[str, pd.DataFrame],
    progress: tqdm,
    batch_size: int = 50,
    pause_seconds: int = 2,
) -> None:
    for start in range(0, len(tickers), batch_size):
        batch = tickers[start : start + batch_size]
        progress.update(download_batch(batch, start_date, end_date, ticker_data))
        if start + batch_size < len(tickers):
            time.sleep(pause_seconds)


def main() -> None:
    listing_df = pd.read_csv(
        LISTING_CSV, encoding="utf-8-sig", dtype={"コード": str}
    )
    print("columns:", listing_df.columns.tolist())
    print(listing_df.head(3).to_string(index=False))

    tickers = [f"{code}.T" for code in listing_df["コード"].to_list()]
    print("日本株ティッカー例:", tickers[:5])
    tickers = list(dict.fromkeys(tickers))

    today = date.today()
    start_date = today - timedelta(days=365 * 5)
    retry_wait_seconds = [30, 60]
    ticker_data: dict[str, pd.DataFrame] = {}

    with tqdm(total=len(tickers), desc="株価取得", unit="銘柄") as progress:
        download_batches(tickers, start_date, today, ticker_data, progress)
        for retry_number, wait_seconds in enumerate(retry_wait_seconds, start=1):
            failed_tickers = [ticker for ticker in tickers if ticker not in ticker_data]
            if not failed_tickers:
                break
            print(
                f"未取得 {len(failed_tickers)} 銘柄。{wait_seconds} 秒待って再試行します "
                f"({retry_number}/{len(retry_wait_seconds)})。"
            )
            progress.set_description(
                f"株価取得・再試行 {retry_number}/{len(retry_wait_seconds)}"
            )
            time.sleep(wait_seconds)
            download_batches(failed_tickers, start_date, today, ticker_data, progress)
            progress.set_description("株価取得")

    failed_tickers = [ticker for ticker in tickers if ticker not in ticker_data]
    stock_df = pd.concat(ticker_data, axis=1) if ticker_data else pd.DataFrame()
    print(
        f"日本株ダウンロード完了。成功: {len(ticker_data)}/{len(tickers)} 銘柄、"
        f"失敗: {len(failed_tickers)} 銘柄"
    )
    if failed_tickers:
        print("失敗銘柄の先頭30件:", failed_tickers[:30])

    stats_df = compute_ticker_stats(stock_df)
    stats_df = add_listing_metadata(stats_df, listing_df)
    stats_df = add_yfinance_per(stats_df)
    df_sorted = stats_df.sort_values("スケール(0-100)", ascending=True).copy()
    df_sorted.loc[:, PRICE_COLUMNS] = df_sorted[PRICE_COLUMNS].round(2)
    df_sorted.to_csv(OUTPUT_FILE, encoding="utf-8-sig", index_label="ticker")
    print(f"CSV出力先: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
