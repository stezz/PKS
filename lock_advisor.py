"""Lock-or-float advisor for a Finnish electricity contract.

Combines
  * your own hourly consumption + spot history (the PKS Live cache/*.pkl files
    written by pks_api.py), and
  * a forward curve (Nasdaq/EEX Finnish baseload futures, monthly/quarterly/yearly)
to answer: "given how *I* consume, is the fixed price on offer worth it, and how
much of next year should I lock?"

Units follow PKS Live: prices in EUR/MWh (the API client divides by 10 to get c/kWh),
consumption in MWh. Everything here is excl. VAT.

Honest caveat: futures are roughly efficient, so nothing here predicts the market.
What it does do is (1) price the forward curve at *your* load shape, (2) size the
risk you carry if you stay on spot, and (3) turn that into a lock share and a ladder.

Usage:
    python lock_advisor.py --cache cache --forward forwards.csv --offer 9.5 \
        --months 12 --risk-budget 400
"""
from __future__ import annotations

import argparse
import glob
import os
import re
from dataclasses import dataclass

import numpy as np
import pandas as pd

TZ = "Europe/Helsinki"
SNAPSHOTS = "forward_history.csv"  # one row per (date, period) every time you run with --record


# --------------------------------------------------------------------------- history
def load_history(cache_dir: str = "cache") -> pd.DataFrame:
    """Concatenate all cached invoicing periods into one hourly frame (Helsinki time)."""
    files = sorted(glob.glob(os.path.join(cache_dir, "*-cache.pkl")))
    if not files:
        raise FileNotFoundError(f"No *-cache.pkl in {cache_dir!r}; run pks_api.py first")
    df = pd.concat([pd.read_pickle(f) for f in files], ignore_index=True)
    ts = pd.to_datetime(df["TimeStamp"], utc=True).dt.tz_convert(TZ)
    df = df.assign(ts=ts).drop_duplicates("ts").set_index("ts").sort_index()
    return df[["Consumption", "SpotPrice"]].astype(float)


@dataclass
class LoadProfile:
    month_share: pd.Series      # share of annual consumption per calendar month (sums to 1)
    annual_mwh: float
    shape_factor: pd.Series     # consumption-weighted spot / simple-average spot, per calendar month
    seasonal_price: pd.Series   # mean spot per calendar month, EUR/MWh
    sigma_month: float          # log-residual std of monthly spot vs its seasonal mean
    n_months: int


def build_profile(df: pd.DataFrame) -> LoadProfile:
    m = df.resample("MS")
    cons = m["Consumption"].sum()
    spot = m["SpotPrice"].mean()
    wspot = (df["Consumption"] * df["SpotPrice"]).resample("MS").sum() / cons
    full = cons[cons > 0]
    spot, wspot = spot[full.index], wspot[full.index]

    cal = full.index.month
    month_share = full.groupby(cal).mean()
    month_share = (month_share / month_share.sum()).reindex(range(1, 13)).fillna(1 / 12)
    annual = float(full.groupby(full.index.year).sum().mean()) if len(full) >= 12 else float(full.mean() * 12)

    shape = (wspot / spot).groupby(cal).mean().reindex(range(1, 13))
    shape = shape.fillna(shape.mean() if shape.notna().any() else 1.0)
    seasonal = spot.groupby(cal).mean().reindex(range(1, 13))
    seasonal = seasonal.fillna(spot.mean())

    resid = np.log(spot.clip(lower=1) / seasonal[cal].to_numpy())
    # With <2 years the seasonal mean eats the variance, so fall back to a sane prior
    sigma = float(resid.std(ddof=1)) if len(full) >= 24 else 0.30
    return LoadProfile(month_share, annual, shape, seasonal, max(sigma, 0.10), len(full))


# --------------------------------------------------------------------------- forwards
def load_forward(path: str, start: pd.Timestamp, months: int) -> pd.Series:
    """Read a forward curve CSV (period,price_eur_mwh) into monthly prices.

    period may be '2027-03', '2027-Q2' or '2027'; the finest granularity wins.
    """
    raw = pd.read_csv(path)
    raw.columns = [c.strip().lower() for c in raw.columns]
    idx = pd.date_range(start, periods=months, freq="MS")
    out = pd.Series(np.nan, index=idx)
    rank = {"y": 0, "q": 1, "m": 2}
    best = pd.Series(-1, index=idx)
    for _, r in raw.iterrows():
        p, price = str(r["period"]).strip(), float(r["price_eur_mwh"])
        if re.fullmatch(r"\d{4}", p):
            span, k = [m for m in idx if m.year == int(p)], "y"
        elif (q := re.fullmatch(r"(\d{4})-?Q([1-4])", p, re.I)):
            y, qn = int(q[1]), int(q[2])
            span, k = [m for m in idx if m.year == y and (m.month - 1) // 3 + 1 == qn], "q"
        else:
            span, k = [m for m in idx if m == pd.Timestamp(p + "-01")], "m"
        for m in span:
            if rank[k] > best[m]:
                out[m], best[m] = price, rank[k]
    if out.isna().any():
        raise ValueError(f"Forward curve missing for: {[d.strftime('%Y-%m') for d in out.index[out.isna()]]}")
    return out


def record_snapshot(fwd: pd.Series, path: str = SNAPSHOTS) -> None:
    """Append today's curve so later runs can say whether prices are cheap vs. your own history."""
    row = pd.DataFrame({"date": pd.Timestamp.today().normalize(), "year_avg": [fwd.mean()]})
    row.to_csv(path, mode="a", header=not os.path.exists(path), index=False)


def timing_percentile(current: float, path: str = SNAPSHOTS) -> float | None:
    if not os.path.exists(path):
        return None
    hist = pd.read_csv(path)["year_avg"]
    return None if len(hist) < 8 else float((hist < current).mean() * 100)


# --------------------------------------------------------------------------- analysis
@dataclass
class Advice:
    expected_spot_cost: float
    fixed_cost: float
    premium_pct: float
    p_spot_beats_fixed: float
    p95_overrun: float
    lock_share: float
    timing_pct: float | None
    reasons: list[str]


def advise(profile: LoadProfile, fwd: pd.Series, offer_c_kwh: float, spot_margin_c_kwh: float = 0.0,
           risk_budget_eur: float | None = None, max_premium_pct: float = 8.0,
           rho: float = 0.5, n_sims: int = 20000, seed: int = 0) -> Advice:
    """Compare locking at `offer_c_kwh` against staying on spot for the months in `fwd`.

    spot_margin_c_kwh: your supplier's margin on spot (the fixed offer is all-in energy price).
    rho: share of monthly price variance that is common across months (a whole bad year).
    """
    cal = fwd.index.month
    vol_mwh = profile.annual_mwh * profile.month_share[cal].to_numpy()          # MWh per month
    exp_price = fwd.to_numpy() * profile.shape_factor[cal].to_numpy()           # profile-adjusted
    spot_margin = spot_margin_c_kwh * 10                                          # EUR/MWh

    rng = np.random.default_rng(seed)
    s = profile.sigma_month
    z = np.sqrt(rho) * rng.standard_normal((n_sims, 1)) + np.sqrt(1 - rho) * rng.standard_normal((n_sims, len(fwd)))
    prices = exp_price * np.exp(s * z - s * s / 2)                                # mean-preserving
    spot_cost = (vol_mwh * (prices + spot_margin)).sum(axis=1)

    expected = float((vol_mwh * (exp_price + spot_margin)).sum())
    fixed = float((vol_mwh * offer_c_kwh * 10).sum())
    premium = (fixed - expected) / expected * 100
    p95_over = float(np.percentile(spot_cost, 95) - expected)
    p_beats = float((spot_cost < fixed).mean())

    reasons = []
    budget = risk_budget_eur if risk_budget_eur is not None else 0.10 * expected
    share = float(np.clip(1 - budget / p95_over, 0, 1)) if p95_over > 0 else 0.0
    reasons.append(f"Risk: in a bad (95th pct) year spot costs {p95_over:,.0f} EUR more than expected; "
                   f"your tolerance is {budget:,.0f} EUR -> lock >= {share:.0%} to stay inside it")

    if premium > max_premium_pct:
        cut = min(share, (premium - max_premium_pct) / 10)
        share -= cut
        reasons.append(f"Price: offer is {premium:+.1f}% vs. expected spot cost, above your {max_premium_pct:.0f}% "
                       f"insurance limit -> lock {cut:.0%} less")
    elif premium < 0:
        share = max(share, min(1.0, 0.5 + abs(premium) / 20))
        reasons.append(f"Price: offer is {premium:+.1f}% BELOW expected spot cost -> locking is cheaper AND safer")
    else:
        reasons.append(f"Price: offer is {premium:+.1f}% vs. expected spot cost (the 'insurance premium')")

    pct = timing_percentile(float(fwd.mean()))
    if pct is None:
        reasons.append(f"Timing: need >= 8 recorded forward snapshots ({SNAPSHOTS}); using a flat ladder instead")
    elif pct <= 25:
        share = min(1.0, share + 0.15)
        reasons.append(f"Timing: forward is cheap vs. its own history ({pct:.0f}th pct) -> lock 15% more now")
    elif pct >= 75:
        share = max(0.0, share - 0.15)
        reasons.append(f"Timing: forward is expensive vs. its own history ({pct:.0f}th pct) -> hold back 15%")
    else:
        reasons.append(f"Timing: forward is mid-range vs. its own history ({pct:.0f}th pct)")

    raw = float(np.clip(share, 0, 1))
    # PKS only offers 0%, 50% or 100% locks, so snap the ideal share to the nearest allowed step
    snapped = 0.0 if raw < 0.25 else 0.5 if raw < 0.75 else 1.0
    reasons.append(f"Ideal lock share {raw:.0%} -> snapped to {snapped:.0%} (PKS allows only 0/50/100%)")
    return Advice(expected, fixed, premium, p_beats, p95_over, snapped, pct, reasons)


def report(a: Advice) -> str:
    action = {0.0: "Stay on spot for now.",
              0.5: "Lock 50% now; revisit the other half when the forward curve moves or the next offer arrives.",
              1.0: "Lock 100%."}[a.lock_share]
    lines = [
        f"Expected cost on spot : {a.expected_spot_cost:>9,.0f} EUR",
        f"Cost at fixed offer   : {a.fixed_cost:>9,.0f} EUR  ({a.premium_pct:+.1f}%)",
        f"P(spot cheaper)       : {a.p_spot_beats_fixed:>9.0%}",
        f"Bad-year overrun (P95): {a.p95_overrun:>9,.0f} EUR",
        "",
        *[f" - {r}" for r in a.reasons],
        "",
        f"=> {action}",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cache", default="cache")
    ap.add_argument("--forward", required=True, help="CSV: period,price_eur_mwh (2027 | 2027-Q1 | 2027-03)")
    ap.add_argument("--offer", type=float, required=True, help="fixed price offered, c/kWh excl. VAT")
    ap.add_argument("--spot-margin", type=float, default=0.0, help="supplier margin on spot, c/kWh")
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--start", default=None, help="YYYY-MM, default: next month")
    ap.add_argument("--risk-budget", type=float, default=None, help="max EUR overrun you can stomach")
    ap.add_argument("--record", action="store_true", help="store today's curve in forward_history.csv")
    args = ap.parse_args()

    start = pd.Timestamp(args.start + "-01") if args.start else (pd.Timestamp.today().normalize() + pd.offsets.MonthBegin(1))
    profile = build_profile(load_history(args.cache))
    fwd = load_forward(args.forward, start, args.months)
    print(f"History: {profile.n_months} months, {profile.annual_mwh:,.1f} MWh/yr, monthly vol {profile.sigma_month:.2f}")
    print(f"Forward: {fwd.mean():.1f} EUR/MWh baseload avg -> {fwd.mean() * profile.shape_factor[fwd.index.month].mean() / 10:.2f} c/kWh at your load shape\n")
    print(report(advise(profile, fwd, args.offer, args.spot_margin, args.risk_budget)))
    if args.record:
        record_snapshot(fwd)


if __name__ == "__main__":
    main()
