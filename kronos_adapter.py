"""Optional, research-only adapter for the Kronos market-candle model."""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Sequence

import pandas as pd

from desk_agents import Candle


class KronosAdapter:
    model_name = "NeoQuasar/Kronos-small"
    tokenizer_name = "NeoQuasar/Kronos-Tokenizer-base"
    max_context = 512

    def __init__(
        self,
        model_name: str | None = None,
        tokenizer_name: str | None = None,
        *,
        device: str | None = None,
        predictor=None,
    ) -> None:
        self.model_name = model_name or self.model_name
        self.tokenizer_name = tokenizer_name or self.tokenizer_name
        self._predictor = predictor
        if self._predictor is None:
            self._load(device)

    def _load(self, device: str | None) -> None:
        kronos_root = Path(__file__).resolve().parent / "Kronos"
        if not kronos_root.is_dir():
            raise FileNotFoundError(f"Kronos source directory not found: {kronos_root}")

        root = str(kronos_root)
        if root not in sys.path:
            sys.path.insert(0, root)

        from model import Kronos, KronosPredictor, KronosTokenizer

        tokenizer = KronosTokenizer.from_pretrained(self.tokenizer_name)
        model = Kronos.from_pretrained(self.model_name)
        predictor_options = {"max_context": self.max_context}
        if device is not None:
            predictor_options["device"] = device
        self._predictor = KronosPredictor(model, tokenizer, **predictor_options)

    def available(self) -> bool:
        return self._predictor is not None

    def predict_next(
        self,
        df: pd.DataFrame,
        x_timestamp: pd.Series,
        y_timestamp: pd.Series,
        pred_len: int = 1,
        **kwargs,
    ) -> pd.DataFrame:
        if self._predictor is None:
            raise RuntimeError("Kronos is not loaded.")
        return self._predictor.predict(
            df=df,
            x_timestamp=x_timestamp,
            y_timestamp=y_timestamp,
            pred_len=pred_len,
            **kwargs,
        )

    def forecast_next_close(
        self,
        candles: Sequence[Candle],
        *,
        timeframe_seconds: int,
    ) -> float:
        if timeframe_seconds <= 0:
            raise ValueError("timeframe_seconds must be positive.")
        if len(candles) < 2:
            raise ValueError("At least two candles are required for a Kronos forecast.")

        context = candles[-self.max_context :]
        candle_data = pd.DataFrame(
            [
                {
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                }
                for candle in context
            ]
        )
        timestamps = pd.Series(
            pd.to_datetime([candle.timestamp for candle in context], unit="s", utc=True)
        )
        future_timestamp = pd.Series(
            [timestamps.iloc[-1] + pd.Timedelta(seconds=timeframe_seconds)]
        )
        forecast = self.predict_next(
            candle_data,
            timestamps,
            future_timestamp,
            pred_len=1,
            sample_count=1,
            verbose=False,
        )
        if "close" not in forecast.columns or forecast.empty:
            raise ValueError("Kronos returned no forecast close.")

        predicted_close = float(forecast["close"].iloc[-1])
        if not math.isfinite(predicted_close):
            raise ValueError("Kronos returned a non-finite forecast close.")
        return predicted_close
