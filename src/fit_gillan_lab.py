"""Gillan et al. (2016), studies 1 and 2, through the Gilger lab's pipeline.

Applies `fit_gilger_lab.py` unchanged to `gillan_trials.csv` (both studies stacked,
with a `study` column): its stay-probability rule (step 1), its port of
`llm2b2alr3.m` (step 2), MAP under the fixed prior N(0, 100 I) (step 3), and its
per-session transform (step 4). Each Gillan subject has a single session, so there
is no averaging over sessions.

Data choices:
- Stage-1 choice = `s1_stim` (stimulus identity, not side); stage-2 state =
  `s2_state` recoded 2/3 -> 1/2; stage-2 choice = `s2_stim`; reward and
  transition_common as recorded.
- Timeouts become missing, as in harmonize.py: on a stage-1 timeout the raw file
  still carries s1_stim = 2 and on a stage-2 timeout s2_stim = 2, so those are
  blanked by the `s1_timeout` / `s2_timeout` flags. A stage-2 timeout keeps the
  stage-1 choice, state and transition. Trials with any missing response are dropped
  from the model fit, as the lab's likelihood requires.
- All subjects in the task files are fitted (649 + 1712). `in_selfreport` = 1 marks
  the analysed samples of the paper (548 + 1413); filter on it for the paper's N.
- 3 starting points per subject (x = 0 plus 2 random), as in fit_kool_lab.py.
- On a few subjects BFGS tries a step where exp(beta) overflows, which crashes the
  lab's objective. Such a point is scored as 1e12 here, so the line search backs
  off; `overflow_steps` counts how often that happened per subject. The likelihood
  itself is unchanged.
- `Omega_logistic` is the documented transform, 1 / (1 + exp(-x)). `Omega` keeps
  the x6 conversion of the Gilger .sav for comparability only.

`--trials` fits another trial file of the same format instead, e.g. the
final sample written by exclude_gillan.py; the output name takes its suffix
(gillan_trials_final_sample.csv -> gillan_lab_results_final_sample.csv).

Output (data/processed/gillan_lab/):
    gillan_lab_results.csv   per subject: 4 stay probabilities, MF / MB stay
                             effects, unbounded x_*, bounded parameters, NLL
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from scipy.optimize import minimize

from .fit_gilger_lab import NP, STAY, X_NAMES, bound, model_data, nll_grad, stay_probs
from .paths import PROCESSED

OUT_DIR = PROCESSED / "gillan_lab"
GUARD = 1e12   # objective returned where exp() overflows, so the line search backs off


def _guarded(x, D, mu, nui, hits):
    try:
        return nll_grad(x, D, mu, nui)
    except OverflowError:
        hits[0] += 1
        return GUARD, np.zeros(NP)


def _fit_one(job):
    """As fit_gilger_lab._fit_one (BFGS, same options), but a step into a region
    where exp() overflows is scored as GUARD instead of crashing the fit."""
    D, inits, mu, nui = job
    best, hits = None, [0]
    for x0 in inits:
        res = minimize(_guarded, x0, args=(D, mu, nui, hits), jac=True, method="BFGS",
                       options={"gtol": 1e-6, "maxiter": 2000})
        if best is None or res.fun < best.fun:
            best = res
    return best.x, best.fun, hits[0]


def fit_fixed(data, pool, starts, seed, mu, nui):
    """As fit_gilger_lab.fit_fixed: first start x = 0, the rest random."""
    rng = np.random.default_rng(seed)
    jobs = [(D, [np.zeros(NP)] + [rng.normal(0, 1, NP) for _ in range(starts - 1)], mu, nui)
            for D in data]
    out = list(pool.map(_fit_one, jobs, chunksize=4))
    return [x for x, _, _ in out], [h for _, _, h in out]


def load_trials(path=None) -> tuple[dict[tuple[int, str], list], pd.DataFrame]:
    """{(study, subject_id): [(c1, state, c2, reward, common), ...]} in the lab
    script's coding, plus the subject tables (for `in_selfreport` and factors)."""
    d = pd.read_csv(path or PROCESSED / "gillan_trials.csv", dtype={"subject_id": str})
    d = d.sort_values(["study", "subject_id", "trial_num"], kind="stable")

    trials = {}
    for (study, sid), g in d.groupby(["study", "subject_id"], sort=False):
        rows = []
        for r in g.itertuples():
            if r.s1_timeout == 1:
                rows.append((None, None, None, None, None))
                continue
            answered2 = r.s2_timeout == 0
            rows.append((int(r.s1_stim), int(r.s2_state) - 1,
                         int(r.s2_stim) if answered2 else None,
                         int(r.reward) if answered2 else None,
                         int(r.transition_common)))
        trials[(int(study), sid)] = rows

    subs = pd.concat(
        [pd.read_csv(PROCESSED / f"gillan_study{s}_subjects.csv", dtype={"subject_id": str})
         .assign(study=s) for s in (1, 2)], ignore_index=True)
    return trials, subs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--starts", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20240101)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--trials", type=Path, default=PROCESSED / "gillan_trials.csv",
                    help="trial CSV in gillan_trials.csv format, e.g. "
                         "gillan_trials_final_sample.csv from exclude_gillan.py")
    args = ap.parse_args(argv)

    trials, subs = load_trials(args.trials)
    keys = list(trials)
    for s in (1, 2):
        print(f"Gillan study {s}: {sum(k[0] == s for k in keys)} subjects")

    stay = {k: stay_probs(trials[k]) for k in keys}
    data = [model_data(trials[k]) for k in keys]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        est, hits = fit_fixed(data, pool, args.starts, args.seed,
                              mu=np.zeros(NP), nui=0.01 * np.eye(NP))

    rows = []
    for k, x, D, h in zip(keys, est, data, hits):
        p = stay[k]
        rows.append({"study": k[0], "subject_id": k[1], "n_model_trials": len(D),
                     "overflow_steps": h,
                     **dict(zip(STAY, p)),
                     "mf_effect": (p[0] + p[1] - p[2] - p[3]) / 2,
                     "mb_effect": (p[0] - p[1] - p[2] + p[3]) / 2,
                     **{f"x_{n}": v for n, v in zip(X_NAMES, x)}, **bound(x),
                     "nll": nll_grad(x, D)[0]})
    df = pd.DataFrame(rows)
    df = df.merge(subs[["study", "subject_id", "in_selfreport"]], on=["study", "subject_id"],
                  how="left", validate="one_to_one")
    df.insert(2, "in_selfreport", df.pop("in_selfreport"))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    suffix = args.trials.stem.removeprefix("gillan_trials")
    path = OUT_DIR / f"gillan_lab_results{suffix}.csv"
    df.to_csv(path, index=False)
    print(f"  {path.relative_to(PROCESSED.parent.parent)}")
    cols = STAY + ["mf_effect", "mb_effect", "Beta1", "Beta2", "Alpha1", "Alpha2",
                   "Lambda", "Omega_logistic", "Pi", "nll"]
    for s in (1, 2):
        sub = df[(df.study == s) & (df.in_selfreport == 1)]
        print(f"\nStudy {s}, analysed sample (n = {len(sub)}):")
        print(sub[cols].describe().T[["mean", "std", "25%", "50%", "75%"]].round(3).to_string())

    # Sanity check against the paper: compulsivity (Factor2, study 2) goes with less
    # model-based control.
    f = subs[subs.study == 2][["subject_id", "Factor2"]]
    m = df[(df.study == 2) & (df.in_selfreport == 1)].merge(f, on="subject_id")
    print("\nStudy 2, Spearman with Factor2 (compulsivity):")
    for c in ["mb_effect", "Omega_logistic", "mf_effect"]:
        print(f"  {c:15s} rho = {m[c].corr(m['Factor2'], method='spearman'):.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
