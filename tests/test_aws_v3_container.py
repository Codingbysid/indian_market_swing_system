"""Dedicated verification tests for self-contained src.aws.* V3 production container."""

from datetime import datetime, timezone
import json
from pathlib import Path
import pytest

from src.aws.calendar_nse import IST, is_holiday, is_trading_day, is_weekend, now_ist
from src.aws.engine import (
    evaluate_regime,
    get_model_dir,
    get_universe,
    run_post_market,
    run_pre_market,
    run_signal_engine,
    score_universe_candidates,
)
from src.aws.lambda_handler import handle, lambda_handler
from src.aws.notifications import (
    buy_card,
    email_html,
    post_market_message,
    pre_market_message,
    push_parts,
    rupees,
    scan_message,
    sell_card,
)
from src.aws.state import (
    PortfolioInvalid,
    apply_fill,
    load_portfolio_state,
    validate_state,
)


def test_aws_calendar_guards():
    """Verify NSE calendar and holiday rules inside src.aws.calendar_nse."""
    now = now_ist()
    assert now.tzinfo is not None

    # Republic Day 2026 is an official NSE holiday
    republic_day = datetime(2026, 1, 26, 10, 0, tzinfo=IST)
    assert is_holiday(republic_day)
    assert not is_trading_day(republic_day)

    # Saturday
    saturday = datetime(2026, 10, 17, 10, 0, tzinfo=IST)
    assert is_weekend(saturday)
    assert not is_trading_day(saturday)

    # Normal Wednesday
    wednesday = datetime(2026, 10, 21, 10, 0, tzinfo=IST)
    assert not is_weekend(wednesday)
    assert not is_holiday(wednesday)
    assert is_trading_day(wednesday)


def test_aws_notifications_formatting():
    """Verify buy card, sell card, and rich scan message formatting."""
    buy = {
        "symbol": "FEDERALBNK",
        "qty": 10,
        "price": 350.50,
        "stop": 308.44,
        "rank": 1,
        "sector": "Financial Services",
        "debit": 3505.00,
    }
    b_card = buy_card(buy)
    assert "BUY · FEDERALBNK · 10 shares" in b_card
    assert "₹350.50" in b_card
    assert "₹3,505.00" in b_card
    assert "#1" in b_card

    sell = {
        "symbol": "INFY",
        "qty": 5,
        "ltp": 1520.0,
        "pnl_pct": 12.5,
        "trigger": "rank_buffer_exit",
    }
    s_card = sell_card(sell)
    assert "SELL · INFY · 5 shares" in s_card
    assert "Rank buffer exit" in s_card
    assert "₹1,520.00 (+12.5%)" in s_card

    result = {
        "slot_name": "09:45_IST",
        "status": "OK",
        "timestamp_ist": "2026-11-27T09:45:00+05:30",
        "regime_state": "BULL",
        "BUY": [buy],
        "SELL": [sell],
        "HOLD": [],
        "limits": {"cash": 50000.0},
    }
    msg = scan_message(result)
    assert "V3 Signals | 1 BUY, 1 SELL · 09:45_IST" in msg.title
    assert msg.priority == "high"
    assert "SHADOW / ALERT-ONLY MODE" in msg.body
    assert "₹50,000.00" in msg.body

    html = msg.html
    assert "<!doctype html>" in html
    assert "FEDERALBNK" in html


def test_aws_state_validation_and_accounting():
    """Verify S3 state schema validation and buy/sell cash accounting."""
    valid = {"cash": 100000.0, "holdings": []}
    clean = validate_state(valid)
    assert clean["status"] == "PORTFOLIO_CONFIRMED"

    with pytest.raises(PortfolioInvalid):
        validate_state({"cash": -50.0})

    with pytest.raises(PortfolioInvalid):
        validate_state({"cash": 1000.0, "holdings": [{"symbol": "TCS"}]})  # missing qty/cost

    # Apply BUY fill
    fill_buy = {
        "side": "BUY",
        "symbol": "RELIANCE",
        "qty": 10,
        "price": 2500.0,
        "fees": 20.0,
        "sector": "Energy",
    }
    state_after_buy = apply_fill(clean, fill_buy)
    assert state_after_buy["cash"] == 100000.0 - (25000.0 + 20.0)
    assert len(state_after_buy["holdings"]) == 1
    assert state_after_buy["holdings"][0]["symbol"] == "RELIANCE"
    assert state_after_buy["holdings"][0]["high_watermark"] == 2500.0

    # Apply SELL fill
    fill_sell = {
        "side": "SELL",
        "symbol": "RELIANCE",
        "qty": 10,
        "price": 2700.0,
        "fees": 20.0,
        "trigger": "rank_buffer_exit",
    }
    state_after_sell = apply_fill(state_after_buy, fill_sell)
    assert len(state_after_sell["holdings"]) == 0
    assert len(state_after_sell["closed_trades"]) == 1
    assert state_after_sell["closed_trades"][0]["pnl"] == round(10 * (2700.0 - 2500.0) - 20.0, 2)


def test_aws_engine_v3_inference():
    """Verify V3 models, pre-market, signal evaluation, and post-market execution."""
    pre = run_pre_market()
    assert pre["status"] == "OK"
    assert pre["universe_count"] == 150
    assert pre["regime_state"] in ("BULL", "SIDEWAYS", "BEAR_HIGH_VOL")

    sig = run_signal_engine("09:45_IST")
    assert sig["status"] == "OK"
    assert sig["slot_name"] == "09:45_IST"
    assert isinstance(sig["signals"], list)
    assert isinstance(sig["BUY"], list)
    assert isinstance(sig["SELL"], list)
    assert isinstance(sig["HOLD"], list)

    # Option A+ HardCap constraint assertions
    # Max 2 new buys per week
    assert len(sig["BUY"]) <= 2

    # Sector constraint: no two buys in the exact same sector
    buy_sectors = [b["sector"] for b in sig["BUY"]]
    assert len(buy_sectors) == len(set(buy_sectors))

    post = run_post_market()
    assert post["status"] == "OK"
    assert "v2/state/latest.json" in post["s3_artifact_uri"]


def test_aws_lambda_handler_all_slots():
    """Verify all 5 scheduled slots execute cleanly in self-contained AWS Lambda handler."""
    slots = [
        {"job_type": "PRE_MARKET", "slot_name": "09:05_IST", "dry_run": True, "ignore_holiday": True},
        {"job_type": "SIGNAL_RUN", "slot_name": "09:45_IST", "dry_run": True, "ignore_holiday": True},
        {"job_type": "SIGNAL_RUN", "slot_name": "12:45_IST", "dry_run": True, "ignore_holiday": True},
        {"job_type": "SIGNAL_RUN", "slot_name": "15:10_IST", "dry_run": True, "ignore_holiday": True},
        {"job_type": "POST_MARKET", "slot_name": "19:30_IST", "dry_run": True, "ignore_holiday": True},
    ]

    for event in slots:
        response = lambda_handler(event, None)
        assert response["ok"] is True
        assert response["result"]["status"] == "OK"
        assert response["email_preview_html"] is not None
        assert "<!doctype html>" in response["email_preview_html"]


def test_lambda_handler_legacy_action_aliases_and_holiday_skip(monkeypatch):
    """Legacy action names map into job_type; holidays skip unless ignore_holiday."""
    # Holiday without override
    monkeypatch.setattr("src.aws.lambda_handler._is_holiday_guard", lambda: True)
    holiday = lambda_handler({"job_type": "SIGNAL_RUN", "slot_name": "12:45_IST", "dry_run": True}, None)
    assert holiday["ok"] is True
    assert holiday["result"]["status"] == "HOLIDAY"
    assert holiday["email_sent"] is False

    # Alias: recommender -> SIGNAL_RUN
    monkeypatch.setattr("src.aws.lambda_handler._is_holiday_guard", lambda: False)
    rec = lambda_handler(
        {"action": "recommender", "dry_run": True, "suppress_alerts": True, "ignore_holiday": True},
        None,
    )
    assert rec["ok"] is True
    assert rec["job_type"] == "SIGNAL_RUN"
    assert rec["result"]["status"] == "OK"

    # Alias: scraper -> PRE_MARKET
    pre = lambda_handler(
        {"action": "scraper", "dry_run": True, "suppress_alerts": True, "ignore_holiday": True},
        None,
    )
    assert pre["job_type"] == "PRE_MARKET"
    assert pre["result"]["status"] == "OK"


def test_notification_html_escape_and_push_chunking():
    """Migrated from legacy message contracts: HTML escape + UTF-8 push chunk integrity."""
    html = email_html("<script>alert(1)</script>", "BUY · <img src=x>\nStop: ₹485.25 & fees")
    assert "<script>" not in html and "<img" not in html
    assert "&lt;img src=x&gt;" in html and "₹485.25 &amp; fees" in html
    assert "width=device-width" in html

    cards = [f"SELL · NAME{i} · 5 shares\nLimit ₹5,373.25\nConfirm fill." for i in range(150)]
    body = "\n\n".join(cards)
    parts = push_parts(body)
    assert len(parts) > 1
    assert all(len(p.encode("utf-8")) <= 3800 for p in parts)
    assert "\n\n".join(parts) == body


def test_notification_delivery_mocked(monkeypatch):
    """ntfy + SMTP delivery path on src.aws.notifications (no live network)."""
    from unittest.mock import MagicMock

    import src.aws.notifications as notif

    mock_post = MagicMock()
    mock_smtp = MagicMock()
    monkeypatch.setenv("NTFY_TOPIC", "test-swing-topic")
    monkeypatch.setenv("GMAIL_ADDRESS", "fixture@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "fake-app-password")
    monkeypatch.setenv("ALERT_FROM_EMAIL", "fixture@gmail.com")
    monkeypatch.setenv("ALERT_TO_EMAIL", "fixture@gmail.com")
    monkeypatch.setattr(notif.requests, "post", mock_post)
    monkeypatch.setattr(notif.boto3, "client", MagicMock(side_effect=Exception("no ses")))
    monkeypatch.setattr(notif.smtplib, "SMTP_SSL", mock_smtp)

    result = notif.send_push_and_email(
        title="Test Alert",
        message_body="Sample notification body text",
        email_subject="Test Alert",
        priority="default",
    )
    assert result["ntfy"] == "sent"
    assert result["email"] == "sent_smtp"
    assert mock_post.call_count == 1
    assert mock_smtp.call_count == 1


def test_fetch_nse_indices_close_parsing_and_date_guard(monkeypatch):
    """NSE Indices CSV parser extracts Nifty 50 & India VIX and rejects stale dates."""
    from datetime import date
    from unittest.mock import MagicMock

    import src.aws.eod_pipeline as eod

    csv_ok = (
        "Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,"
        "Closing Index Value,Points Change,Change(%)\n"
        "Nifty 50,01-12-2026,26032.95,26077.15,25864.35,25893.25,-257.3,-.98\n"
        "India VIX,01-12-2026,16.155,16.205,15.0375,15.77,-0.38,-2.37\n"
    )
    resp = MagicMock(status_code=200, text=csv_ok)
    monkeypatch.setattr(eod.requests, "get", lambda *a, **kw: resp)

    nifty, vix = eod.fetch_nse_indices_close(date(2026, 12, 1))
    assert nifty == 25893.25
    assert vix == 15.77

    # Mismatched internal Index Date must be rejected
    stale_nifty, stale_vix = eod.fetch_nse_indices_close(date(2026, 12, 2))
    assert stale_nifty is None
    assert stale_vix is None


def test_fetch_yahoo_close_429_host_rotation(monkeypatch):
    """HTTP 429 on query1 rotates to query2 without crashing."""
    from unittest.mock import MagicMock

    import src.aws.eod_pipeline as eod

    monkeypatch.setattr(eod.time, "sleep", lambda _s: None)
    calls: list[str] = []

    def fake_get(url, **_kw):
        calls.append(url)
        if "query1.finance.yahoo.com" in url:
            r = MagicMock(status_code=429)
            return r
        r = MagicMock(status_code=200)
        r.raise_for_status = MagicMock()
        r.json.return_value = {
            "chart": {"result": [{"indicators": {"quote": [{"close": [25800.0, 25893.25]}]}}]}
        }
        return r

    monkeypatch.setattr(eod.requests, "get", fake_get)
    px = eod.fetch_yahoo_close("^NSEI")
    assert px == 25893.25
    assert len(calls) == 2
    assert "query1.finance.yahoo.com" in calls[0]
    assert "query2.finance.yahoo.com" in calls[1]


def test_update_macro_tail_prefers_nse_csv_over_yahoo_429(tmp_path, monkeypatch):
    """update_macro_tail uses NSE Indices CSV first even when Yahoo 429s."""
    from datetime import date
    import pandas as pd

    import src.aws.eod_pipeline as eod

    macro_file = tmp_path / "nifty_vix_10y.parquet"
    pd.DataFrame(
        [{"date": pd.Timestamp("2026-11-30"), "nifty_close": 26150.55, "india_vix": 16.16}]
    ).to_parquet(macro_file, index=False)

    monkeypatch.setattr(eod, "fetch_nse_indices_close", lambda d: (25893.25, 15.77))
    monkeypatch.setattr(
        eod,
        "fetch_yahoo_close",
        lambda _sym: (_ for _ in ()).throw(AssertionError("Yahoo should not be called")),
    )
    monkeypatch.setattr(eod, "_s3_upload", lambda *_a, **_kw: "s3://mock/macro.parquet")

    out = eod.update_macro_tail(macro_path=macro_file, day=date(2026, 12, 1))
    assert len(out) == 2
    last = out.iloc[-1]
    assert pd.Timestamp(last["date"]).strftime("%Y-%m-%d") == "2026-12-01"
    assert float(last["nifty_close"]) == 25893.25
    assert float(last["india_vix"]) == 15.77

