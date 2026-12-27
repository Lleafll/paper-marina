"""Gilger final sample through the Berlin lab's fitting routine (src/fit_berlin.py).

Input: `gilger_trials_final_sample.csv` (98 subjects x 3 sessions x 201 trials).
Each subject x session is one unit of the hierarchical EM in fit_berlin (294 units,
one group prior), i.e. the `DD` of fit.m holds sessions. Trials with any missing
response are dropped, as the likelihood requires.

After the fit, steps 1 and 4 of fit_gilger_lab.py build the .sav's columns: stay
probabilities per session, parameters transformed per session (with the .sav's
Omega = logistic(6 x) and Omega_logistic = logistic(x)), then the mean over the
three sessions. The result is compared with `Participant characteristics.sav`.

Outputs (data/processed/):
    gilger_berlin_fits.csv    per subject and session: x_*, posterior variance v_*,
                              bounded parameters, NLL
    gilger_berlin_final.csv   per subject: the .sav's columns (+ Omega_logistic)
    gilger_berlin_group.csv   group mu, nu (unbounded), BIC, Hess rows
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from .fit_berlin import NPAR, PAR_NAMES, bic_hess, em, _nll
from .fit_gilger_lab import (FINAL_SAV, OUT_PARAMS, STAY, X_NAMES, bound, compare,
                             load_trials, model_data, stay_probs)
from .paths import PROCESSED


def agreement(final: dict) -> None:
    import pyreadstat
    df, _ = pyreadstat.read_sav(str(FINAL_SAV))
    lab = {f"{int(r['Subject_ID']):08d}": r for r in df.to_dict("records")}
    common = sorted(set(lab) & set(final))
    print(f"\n  {'':16s} {'mean |diff|':>11s} {'within .01':>10s} {'within .05':>10s} {'Spearman':>9s}")
    from scipy.stats import spearmanr
    for name in OUT_PARAMS:
        a = np.array([final[s][name] for s in common], float)
        b = np.array([lab[s][name] for s in common], float)
        d = np.abs(a - b)
        print(f"  {name:16s} {d.mean():11.4f} {np.mean(d < .01):10.0%} {np.mean(d < .05):10.0%} "
              f"{spearmanr(a, b)[0]:9.4f}")
    all7 = [s for s in common
            if all(abs(final[s][n] - lab[s][n]) < .01 for n in OUT_PARAMS)]
    print(f"  subjects within 0.01 on all seven: {len(all7)}/{len(common)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--nstart", type=int, default=2)
    ap.add_argument("--max-em", type=int, default=500)
    ap.add_argument("--no-bic", action="store_true")
    ap.add_argument("--nsample", type=int, default=1000)
    ap.add_argument("--cold-start", action="store_true")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--seed", type=int, default=20240101)
    args = ap.parse_args(argv)

    trials = load_trials()
    keys = sorted(trials)
    data = [model_data(trials[k]) for k in keys]
    print(f"Gilger final sample: {len({s for s, _ in keys})} subjects, {len(keys)} sessions, "
          f"{sum(map(len, data))} complete trials")
    rng = np.random.default_rng(args.seed)

    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        runs = []
        for nst in range(1, args.nstart + 1):
            print(f"\nNstart={nst:2d}")
            runs.append(em(data, pool, rng.standard_normal(NPAR), rng,
                           args.cold_start, args.max_em))
        for i, r in enumerate(runs, 1):
            print(f"start {i}: sum(PL) = {r['PL'].sum():.4f}, EM iterations = {len(r['par'])}")
        best = min(runs, key=lambda r: r["PL"].sum())
        mu, nu = best["mu"], best["nu"]
        if args.no_bic:
            bic, Hess = math.nan, np.full((2, NPAR), np.nan)
        else:
            nobs = int(round(np.mean([len(D) for D in data])))
            bic, Hess = bic_hess(data, pool, mu, nu, nobs, rng, args.nsample)

    print("\ngroup mu (unbounded): " + "  ".join(f"{n}={v:.3f}" for n, v in zip(PAR_NAMES, mu)))
    print("group nu (unbounded): " + "  ".join(f"{n}={v:.3f}" for n, v in zip(PAR_NAMES, nu)))

    path = PROCESSED / "gilger_berlin_group.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["quantity"] + PAR_NAMES)
        w.writerow(["mu", *mu]); w.writerow(["nu", *nu])
        w.writerow(["hess_mu", *Hess[0]]); w.writerow(["hess_nu", *Hess[1]])
        w.writerow(["BIC", bic] + [""] * (NPAR - 1))
    print(f"  {path.name}")

    xs = dict(zip(keys, best["E"]))
    vs = dict(zip(keys, best["V"]))
    path = PROCESSED / "gilger_berlin_fits.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        bnames = list(bound(np.zeros(NPAR)))
        w.writerow(["subject_id", "session"] + [f"x_{n}" for n in X_NAMES]
                   + [f"v_{n}" for n in X_NAMES] + bnames + ["nll"])
        for k, D in zip(keys, data):
            b = bound(xs[k])
            w.writerow([*k, *xs[k], *vs[k], *(b[n] for n in bnames), _nll(xs[k], D)])
    print(f"  {path.name}")

    final: dict[str, dict] = {}
    for subject in sorted({s for s, _ in keys}):
        ks = [k for k in keys if k[0] == subject]
        bs = [bound(xs[k]) for k in ks]
        row = {n: float(np.mean([b[n] for b in bs])) for n in bs[0]}
        sp = np.array([stay_probs(trials[k]) for k in ks], float)
        for i, n in enumerate(STAY):
            row[n] = float(np.mean(sp[:, i]))
        final[subject] = row

    path = PROCESSED / "gilger_berlin_final.csv"
    fields = OUT_PARAMS + ["Omega_logistic"] + STAY
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["Subject_ID"] + fields)
        w.writeheader()
        for subject, row in final.items():
            w.writerow({"Subject_ID": subject, **{f: row[f] for f in fields}})
    print(f"  {path.name}: {len(final)} subjects")

    compare(final)
    agreement(final)
    return 0


if __name__ == "__main__":
    sys.exit(main())
