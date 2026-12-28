# predicted-forex-week-01

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Halimcuk/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Halimcuk/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

A two-pair conviction desk for the predicted.gg forex week. Like boats on
the Kapuas river in rainy season, it only stacks onto the two currents
already proven to flow the same way, and it beaches everything while the
river is closed for New Year: flat before the 31 Dec 2026 17:00 New York
close, nothing held over the New Year and weekend gap, resume only after
3 Jan 17:00 New York, and the final flatten finished 6 hours before the
5 Jan 2027 05:00 WIB deadline.

The bot scans the five registered pairs (EUR-USD.KRAKEN, GBP-USD.KRAKEN,
AUD-USD.KRAKEN, USD-CAD.KRAKEN, USD-CHF.KRAKEN; shorting supported) and
keeps only pairs whose 4-hour and 24-hour momentum agree. Among those
trending pairs it picks at most 2 with the lowest realised volatility and
goes long or short with the momentum direction. Notional is 60% of equity
per pair with total gross capped at 120%: a first tranche of 40% of
equity, then the remaining 20% only after price moves at least 0.25% in
our favour. It never averages down. Exits are a 0.6% stop from entry,
half taken off at +0.8%, and a 0.35% trailing stop behind the favourable
peak for the rest.

Risk gates: losing 2.5% of equity inside one split day (split at 17:00
New York) bans new entries until the next split; a 6% drawdown from peak
equity flattens everything, pauses 24 hours, and halves size afterwards;
no orders at all when the price feed is stale by more than 180 seconds.
Orders are split into chunks of at most 20% of equity under the API's 25%
per-order cap, targeting 14-26 fills for the week. `bot.py` runs the desk
on a 5-minute cycle (`BOT_MODE=dry` by default, `BOT_MODE=live` to trade);
`main.py` is the offline harness that copies the bound `PREDICTED.json`
into the output directory.

## Run it

```bash
python3 main.py
```

---

Built for [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · join with referral code `jcrs26fr`: https://make.fun/?ref=jcrs26fr&utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01
