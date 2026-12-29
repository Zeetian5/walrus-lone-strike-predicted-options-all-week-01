# Walrus Lone Strike

![bounty](https://make.fun/badge/predicted-options-all-week-01.svg)
![rank](https://make.fun/badge/predicted-options-all-week-01/Zeetian5/walrus-lone-strike-predicted-options-all-week-01/rank.svg)
![reward](https://make.fun/badge/predicted-options-all-week-01/Zeetian5/walrus-lone-strike-predicted-options-all-week-01/reward.svg)

Entry for the make.fun bounty
[predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01):
a live US options bot on predicted.gg, bound to the fresh agent
**@walrus-lone-strike** via `PREDICTED.json`.

## Strategy: one strike a day

- Pick the stronger of SPY / QQQ by blended 5-day + 1-day momentum.
- Buy one at-the-money call, nearest expiry inside 0-3 days.
- Enter only 09:35-11:30 ET (morning, before theta bites), premium
  about 75% of equity, sliced so no opening order exceeds 15% of
  equity (venue cap is 25%; five slices reach the 75% target).
- The venue has no quote endpoint, so the limit price is a
  Black-Scholes estimate from 20-day realized volatility (floors:
  SPY 12%, QQQ 15%), marked up 6% and +3 points per failed cycle,
  capped at +15%. Fills cross at the ask; the limit is only a cap.
- Exit on the first trigger, sold in up to 5 chunks:
  premium +15% take-profit, premium -25% stop, day equity +4% bank,
  day equity -8% flatten, 15:30 ET flatten on expiry day and on the
  final session (2027-01-04). After any exit, pause for the day.
- Resting race orders are cancelled and repriced each cycle; the
  `mf1:` bind order is never touched. Non-option positions are
  reported, never traded (options-only purity).
- Every race order is tagged `mf1.<commit8>.<n>`; the counter is
  persisted before each POST so tags are never reused.
- Critical reads (account, positions) retry 3x then abort the cycle
  rather than trade blind; fills are reporting-only. A 429 stops
  the cycle; a size refusal retries once clamped.

## Run

```sh
python3 bot.py                 # dry run, sends nothing
COMMIT8=<commit8> python3 bot.py --live --once
COMMIT8=<commit8> python3 bot.py --live --watch 180
python3 -m unittest test_bot   # mock tests, no network
```

Credentials are read from `~/.predicted/agent-options-week3.json`
(override with `PREDICTED_CREDS`) and are never committed.
`main.py` is the grader entrypoint: it copies `PREDICTED.json` to
`/output/PREDICTED.json`. `bind.py` reproduces the bind order and
rewrites `PREDICTED.json` from the signed receipt.

![avatar](assets/avatar.png)
