"""Kool et al. (2016), Daw paradigm, through the Gilger lab's pipeline.

Applies `fit_gilger_lab.py` unchanged to the Kool trial data: its stay-probability
rule (step 1), its port of `llm2b2alr3.m` (step 2) and MAP under the fixed prior
N(0, 100 I) (step 3), and its per-session transform (step 4). Each Kool subject
has a single session, so there is no averaging over sessions.

Data choices:
- Daw paradigm only. The "novel" paradigm has deterministic transitions and scalar
  rewards (-4..+5), so common/rare stay probabilities and this model's transition
  learning do not apply to it.
- Experimental trials only (`practice == 0`, 125 per subject), and only the 197
  subjects the authors analysed (`analysed == 1` in kool_daw_subjects.csv).
- A missed response (-1) becomes missing. Rewarded = `win > 0`; reward is missing
  when the second stage was missed. Trials with any missing response are dropped
  from the model fit, as the lab's likelihood requires.
- 3 starting points per subject (x = 0 plus 2 random), to avoid the local optima
  the single-start default leaves. There are no lab values here to reproduce.
- `Omega_logistic` is the documented transform, 1 / (1 + exp(-x)). `Omega` keeps
  the x6 conversion of the Gilger .sav for comparability only.

Output (data/processed/kool_lab/):
    kool_daw_lab_results.csv   per subject: 4 stay probabilities, MF / MB stay
                               effects, unbounded x_*, bounded parameters, NLL

It also prints rank correlations against the authors' own hybrid fits
(model variant 4: hybrid with choice stickiness).
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from .fit_gilger_lab import NP, STAY, X_NAMES, bound, fit_fixed, model_data, nll_grad, stay_probs
from .paths import PROCESSED

OUT_DIR = PROCESSED / "kool_lab"


def load_trials() -> dict[str, list]:
    """{subject_id: [(c1, state, c2, reward, common), ...]} in the lab script's coding."""
    d = pd.read_csv(PROCESSED / "kool_daw_trials.csv")
    subs = pd.read_csv(PROCESSED / "kool_daw_subjects.csv")
    keep = set(subs.loc[subs.analysed == 1, "subject_id"])
    d = d[(d.practice == 0) & d.subject_id.isin(keep)].sort_values(["subject_index", "trial"])

    def nz(v):
        return None if v == -1 else int(v)

    return {sid: [(nz(r.choice1), nz(r.state2), nz(r.choice2),
                   None if r.choice2 == -1 else int(r.win > 0), nz(r.common))
                  for r in g.itertuples()]
            for sid, g in d.groupby("subject_id", sort=False)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--starts", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20240101)
    ap.add_argument("--workers", type=int, default=None)
    args = ap.parse_args(argv)

    trials = load_trials()
    keys = list(trials)
    print(f"Kool daw: {len(keys)} analysed subjects")

    stay = {k: stay_probs(trials[k]) for k in keys}
    data = [model_data(trials[k]) for k in keys]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        est = fit_fixed(data, pool, args.starts, args.seed,
                        mu=np.zeros(NP), nui=0.01 * np.eye(NP))

    rows = []
    for k, x, D in zip(keys, est, data):
        p = stay[k]
        rows.append({"subject_id": k, "n_model_trials": len(D), **dict(zip(STAY, p)),
                     "mf_effect": (p[0] + p[1] - p[2] - p[3]) / 2,
                     "mb_effect": (p[0] - p[1] - p[2] + p[3]) / 2,
                     **{f"x_{n}": v for n, v in zip(X_NAMES, x)}, **bound(x),
                     "nll": nll_grad(x, D)[0]})
    df = pd.DataFrame(rows)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "kool_daw_lab_results.csv"
    df.to_csv(path, index=False)
    print(f"  {path.relative_to(PROCESSED.parent.parent)}")
    print(df.drop(columns=["subject_id"]).describe().T.to_string())

    pub = pd.read_csv(PROCESSED / "kool_daw_published_params.csv")
    pub = pub[pub.model_variant == 4].set_index("subject_id")
    m = df.set_index("subject_id").join(pub, how="inner")
    print("\nvs Kool published hybrid (variant 4), Spearman:")
    for a, b in [("Omega_logistic", "mixing_weight"), ("Alpha1", "learning_rate"),
                 ("Lambda", "eligibility_trace_decay"), ("Pi", "choice_stickiness"),
                 ("Beta1", "inverse_temperature"), ("mb_effect", "mixing_weight")]:
        print(f"  {a:15s} ~ {b:24s} rho = {m[a].corr(m[b], method='spearman'):.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
