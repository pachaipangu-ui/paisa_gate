"""Quick Samco connection test. Run:  py -3.14 samco_test.py
Prints what each Samco call returns (no key/secret is printed)."""
import datetime as dt, traceback
import nifty_signal_bot_samco as bot

def step(name, fn):
    print(f"\n--- {name} ---", flush=True)
    try:
        r = fn(); print("OK:", r); return r
    except Exception as e:
        print("FAILED:", e)

api = bot.Samco(bot.API_KEY, bot.API_SECRET)
fut = step("Futures chain", lambda: {k: v for k, v in api.nifty_future().items() if k in ("tradingSymbol", "expiryDate", "lastTradedPrice", "openInterest")})
if fut:
    sym = fut["tradingSymbol"]
    step("1-min candles", lambda: (lambda d: f"{len(d)} candles, first {d.index[0]}, last {d.index[-1]}")(api.candles_1m(sym, 5)))
    step("Quote", lambda: api.quotes([sym]))
step("Option chain", lambda: (lambda d: f"{len(d)} rows, expiry {d['expiry'].iloc[0]}, strikes {d['strike'].min()}-{d['strike'].max()}")(api.option_chain()))
print("\nDone.")
