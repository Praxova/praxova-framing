"""Pack lumber cuts onto stock boards to minimize the footage bought.

Plain Python, no bpy. A heuristic, not a proof of optimality: it runs a
greedy fill many times with different tie-breaking and keeps the best plan.
The random generator is seeded, so the same cuts always give the same plan.
"""

import random

KERF_IN = 0.125
_MAX_TRIALS = 300
_MIN_TRIALS = 2
_EFFORT = 200_000          # keeps large, varied cut lists from stalling the UI


def _best_fill(room, sizes, counts, rng):
    """Choose remaining cuts that best fill `room`; returns [index, ...]."""
    best = (0.0, [])
    order = [i for i, c in enumerate(counts) if c]
    # Seed with each size in turn, then top up largest first.
    for seed in order:
        left, picks, used = room, [], dict.fromkeys(order, 0)
        for i in [seed] + order:
            while used[i] < counts[i] and sizes[i] + KERF_IN <= left + 1e-6:
                left -= sizes[i] + KERF_IN
                used[i] += 1
                picks.append(i)
                if i == seed and rng.random() < 0.3:
                    break
        if room - left > best[0] + 1e-6:
            best = (room - left, picks)
    return best[1]


def _pack_once(sizes, counts, stocks, rng, noise):
    counts = list(counts)
    boards = []
    while any(counts):
        first = next(i for i, c in enumerate(counts) if c)
        counts[first] -= 1
        options = []
        for stock in stocks:
            if stock < sizes[first] - 0.001:
                continue
            fill = _best_fill(stock - sizes[first], sizes, counts, rng)
            used = sizes[first] + sum(sizes[i] + KERF_IN for i in fill)
            options.append(((stock - used) / stock + rng.random() * noise,
                            stock, [first] + fill))
        _, stock, picks = min(options)
        for i in picks[1:]:
            counts[i] -= 1
        boards.append((stock, tuple(sizes[i] for i in picks)))
    return boards


def _first_fit(cuts, stocks):
    """Fast packing for very large lists: longest first, then trim stock."""
    longest = stocks[-1]
    rows = []          # [room left, cuts]
    for cut in sorted(cuts, reverse=True):
        row = next((r for r in rows if r[0] >= cut + KERF_IN - 1e-6), None)
        if row is None:
            rows.append([longest - cut, [cut]])
        else:
            row[0] -= cut + KERF_IN
            row[1].append(cut)
    return [(min(s for s in stocks if s >= longest - room - 0.001), tuple(row))
            for room, row in rows]


def pack(cuts, stock_lengths):
    """Return [(stock_in, (cut_in, ...)), ...] covering every cut.

    Kerf is charged between cuts, so a cut may use a board's full length.
    Raises ValueError when a cut is longer than every stock length.
    """
    stocks = sorted(float(s) for s in stock_lengths)
    tally = {}
    for cut in cuts:
        tally[cut] = tally.get(cut, 0) + 1
    if not tally:
        return []
    sizes = sorted(tally, reverse=True)
    if sizes[0] > stocks[-1] + 0.001:
        raise ValueError(f'No stock fits a {sizes[0]:g}" cut')
    if len(cuts) * len(sizes) > _EFFORT:
        plan = _first_fit(cuts, stocks)
        return sorted(plan, key=lambda b: (-b[0], [-c for c in b[1]]))
    counts = [tally[s] for s in sizes]
    rng = random.Random(0)
    trials = max(_MIN_TRIALS,
                 min(_MAX_TRIALS, _EFFORT // (len(cuts) * len(sizes))))
    plans = (_pack_once(sizes, counts, stocks, rng, 0.0 if t == 0 else 0.15)
             for t in range(trials))
    best = min(plans, key=lambda p: (round(sum(s for s, _ in p), 3), len(p)))
    return sorted(best, key=lambda b: (-b[0], [-c for c in b[1]]))
