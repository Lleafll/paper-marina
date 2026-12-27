"""Gilger et al.: the lab's pipeline from trials to `Participant characteristics.sav`.

This rebuilds the 7 model parameters and the 4 stay probabilities in the lab's
final-sample table (`sources/gilger2024/data/final_sample/Participant
characteristics.sav`) from the trial table, `gilger_trials_final_sample.csv`.
The steps follow the lab's own material on the share (P:\\030):

1. **Stay probabilities.** Computed per session, then averaged over the three
   sessions. Trials that timed out at stage 1 are dropped. Each remaining trial is
   paired with the next remaining one, and a pair counts only when the earlier trial
   was answered at both stages. This rule reproduces the lab's per-session
   `TwoStep_StaySwitchProbs_final.sav` exactly in 278 of 294 sessions. Of the other 16,
   5 belong to the subjects with irregular session numbering (4863, 6582, 26416) and
   11 differ by one trial pair.

2. **Model.** The 7-parameter hybrid model in the lab's MATLAB likelihood,
   `Two_step_model_code/llm2b2alr3.m` (D. J. Schad, after Q. Huys), ported line for
   line together with its analytic gradient. Unlike the textbook Daw (2011) form:
   the model-based values use a soft maximum over Q2 (softmax with beta = 20); which
   transition is common is inferred from the transition counts so far; and the
   repetition bonus sits inside the beta1 bracket. That code indexes choices, states
   and rewards directly, so trials with any missing response must have been removed
   before fitting. Here they are dropped.

3. **Estimator.** The lab's driver and fitter are on P:\\029 (study 029, same lab,
   same output names `fitMAP_0xx_7Daw.mat`):
   `Ancillary_data/Level_2_converted_data/2Step_fMRI/Computational/fitMAP_2step/`
   `fitMAP.m` calls `emfit(llfunc, DD, Np, [], [], [], noGrad, 2)`, Huys' `emfit.m`
   (version 1.150804) with maxit = 2: an ML pass (`stats.EML`), then one MAP pass
   under the starting prior **N(0, 100 I)** (mu = 0, nui = 0.01 I), stored as
   `stats.EMAP0` and returned as `E`; the group update after it is not used. The
   lab's per-session unbounded values (`Daw_7param/2Step_Daw7params_final.sav`)
   fit this: at their estimates the likelihood gradient equals 0.01 x.
   Each session's MAP fit starts from `init = 0.1 * randn(Np, 1)`, uses fminunc's
   trust-region algorithm with the analytic gradient and default tolerances, and is
   restarted from a fresh random point until fminunc reports convergence.
   `--estimator emfit` does the same (trust-exact on a finite-difference Hessian),
   seeded so it is repeatable. The lab's draws were not seeded, so sessions with
   several optima can land on a different one. Over seeds 1, 2 and the default it
   agrees with the lab within 0.05 in 251-253 of 294 sessions; where it does not,
   the lab's value is the worse optimum in 37-38 and the better one in 4-5.
   The default, `--estimator map0` (BFGS from x = 0, plus `--starts - 1` random
   starts), agrees in 259 (29 better, 6 worse), so it stays the default: copying
   emfit's procedure cannot recover the lab's unseeded local optima.
   `--estimator em` runs emfit to convergence, which shrinks the values far more
   than the lab's. `--estimator ml` has no prior at all, and beta / lambda then run
   off on flat sessions.

4. **Transform and average.** Per session, as in "Transformation model
   parameters.txt": beta = exp(x), alpha / lambda / omega = logistic(x), pi = x.
   Then the mean over the three sessions. One exception reproduces the `.sav`:
   its **Omega is the mean of 1 / (1 + exp(-6 x))**, not of 1 / (1 + exp(-x)).
   `Statistical analysis/omega/Daw7params_final_ANOVA_OMEGAS.sav` converts every
   session's omega that way, to 1e-16. This looks like a slip in the conversion. The
   output carries both: `Omega` (as in the .sav) and `Omega_logistic` (as documented).

`--lab-unbounded PATH` skips steps 2-3 and applies step 4 to the lab's own
per-session unbounded values. That reproduces all seven `.sav` parameters to about
1e-9, which pins down step 4.

Outputs (data/processed/):
    gilger_lab_stay_sessions.csv     per subject and session: 4 stay probabilities
    gilger_lab_fits_<est>.csv        per subject and session: unbounded x1..x7,
                                     bounded parameters, NLL
    gilger_lab_final_<est>.csv       per subject: the .sav's 11 columns
                                     (+ Omega_logistic, MF / MB effects)
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

from .paths import PROCESSED, SOURCES

FINAL_SAV = SOURCES / "gilger2024" / "data" / "final_sample" / "Participant characteristics.sav"
LAB_UNBOUNDED = Path("P:/030/Ancillary_data/Level_3a_aggregated_data_and_QC/2-Step/"
                     "final_sample/Daw_7param/2Step_Daw7params_final.sav")

# Order of x in llm2b2alr3.m.
X_NAMES = ["Beta1", "Beta2", "Alpha1", "Alpha2", "Lambda", "Omega", "Pi"]
STAY = ["PStay_RewComm", "PStay_RewRare", "PStay_UnrewComm", "PStay_UnrewRare"]
OUT_PARAMS = ["Beta1", "Beta2", "Alpha1", "Alpha2", "Lambda", "Pi", "Omega"]  # .sav order

BETA_MAX = 20.0   # betaMax in llm2b2alr3.m
OMEGA_SAV_SCALE = 6.0
NP = 7
MAP0_MU, MAP0_NUI = np.zeros(NP), 0.01 * np.eye(NP)   # emfit's starting prior, N(0, 100 I)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def _num(v: str):
    return None if v == "" else int(float(v))


def load_trials(path=PROCESSED / "gilger_trials_final_sample.csv") -> dict:
    """{(subject, session): [(c1, state, c2, reward, common), ...]}, 1-based codes."""
    out: dict[tuple[str, int], list] = {}
    with path.open(newline="") as fh:
        for r in csv.DictReader(fh):
            out.setdefault((r["subject_id"], int(r["session"])), []).append(
                (_num(r["s1_choice"]), _num(r["s2_state"]), _num(r["s2_choice"]),
                 _num(r["reward"]), _num(r["transition_common"])))
    return out


# ---------------------------------------------------------------------------
# Step 1: stay probabilities
# ---------------------------------------------------------------------------

def stay_probs(trials: list) -> list[float]:
    """The lab's rule: drop stage-1 timeouts, pair consecutive remaining trials,
    count a pair when the earlier trial was answered at both stages."""
    kept = [t for t in trials if t[0] is not None]
    stays, totals = [0] * 4, [0] * 4
    for prev, cur in zip(kept, kept[1:]):
        if prev[2] is None:
            continue
        cell = (0 if prev[3] == 1 else 2) + (0 if prev[4] == 1 else 1)
        stays[cell] += prev[0] == cur[0]
        totals[cell] += 1
    return [s / n if n else math.nan for s, n in zip(stays, totals)]


# ---------------------------------------------------------------------------
# Step 2: the lab's likelihood (llm2b2alr3.m) with its analytic gradient
# ---------------------------------------------------------------------------

def model_data(trials: list) -> list[tuple[int, int, int, float]]:
    """Fully answered trials as 0-based (a1, a2, s, r), the D.a / D.s / D.r of the .m."""
    return [(c1 - 1, c2 - 1, st - 1, float(r)) for c1, st, c2, r, _ in trials
            if None not in (c1, st, c2, r)]


def _sig(v: float) -> float:
    if v >= 0:
        return 1.0 / (1.0 + math.exp(-v))
    e = math.exp(v)
    return e / (1.0 + e)


def nll_grad(x, D, mu=None, nui=None) -> tuple[float, np.ndarray]:
    """Negative log-likelihood (plus negative log Gaussian prior when mu is given)
    and its gradient, for one session. A direct port of llm2b2alr3.m."""
    x = [float(v) for v in x]
    b1, b2 = math.exp(x[0]), math.exp(x[1])
    al1, al2 = _sig(x[2]), _sig(x[3])
    lam, w = _sig(x[4]), _sig(x[5])
    rep = x[6]

    l = 0.0
    dl = [0.0] * NP

    Q1 = [0.0, 0.0]
    Q2 = [[0.0, 0.0], [0.0, 0.0]]          # Q2[action][state]
    dQ1da1 = [0.0, 0.0]; dQeda1 = [0.0, 0.0]
    dQ1da2 = [0.0, 0.0]; dQ2da2 = [[0.0, 0.0], [0.0, 0.0]]
    dQ1dl = [0.0, 0.0]; dQedl = [0.0, 0.0]
    n = [[0, 0], [0, 0]]                    # n[a1][state]
    prev = None

    for a1, a2, s, r in D:
        # --- model-based values --------------------------------------------
        if n[0][1] + n[1][0] < n[0][0] + n[1][1]:
            Tr = ((0.7, 0.3), (0.3, 0.7))   # Tr[state][a1]
        else:
            Tr = ((0.3, 0.7), (0.7, 0.3))
        pam = [[0.0, 0.0], [0.0, 0.0]]
        V = [0.0, 0.0]
        for st in (0, 1):
            m = max(Q2[0][st], Q2[1][st])
            e0 = math.exp(BETA_MAX * (Q2[0][st] - m))
            e1 = math.exp(BETA_MAX * (Q2[1][st] - m))
            pam[0][st], pam[1][st] = e0 / (e0 + e1), e1 / (e0 + e1)
            V[st] = pam[0][st] * Q2[0][st] + pam[1][st] * Q2[1][st]
        Qd = [V[0] * Tr[0][a] + V[1] * Tr[1][a] for a in (0, 1)]

        Qeff = [w * Qd[a] + (1 - w) * Q1[a] for a in (0, 1)]
        if prev is not None:
            Qeff[prev] += rep

        # --- stage 1 ----------------------------------------------------------
        z = [b1 * Qeff[0], b1 * Qeff[1]]
        zm = max(z)
        lse = zm + math.log(math.exp(z[0] - zm) + math.exp(z[1] - zm))
        l += z[a1] - lse
        pa1 = [math.exp(z[0] - lse), math.exp(z[1] - lse)]

        # --- stage 2 ----------------------------------------------------------
        u = [b2 * Q2[0][s], b2 * Q2[1][s]]
        um = max(u)
        lse2 = um + math.log(math.exp(u[0] - um) + math.exp(u[1] - um))
        l += u[a2] - lse2
        pa2 = [math.exp(u[0] - lse2), math.exp(u[1] - lse2)]

        rpe1 = Q2[a2][s] - Q1[a1]
        rpe2 = r - Q2[a2][s]

        # --- gradient (same order of updates as the .m) -----------------------
        dl[0] += b1 * (Qeff[a1] - (pa1[0] * Qeff[0] + pa1[1] * Qeff[1]))
        dl[1] += b2 * (Q2[a2][s] - (pa2[0] * Q2[0][s] + pa2[1] * Q2[1][s]))
        dl[2] += b1 * (dQeda1[a1] - (pa1[0] * dQeda1[0] + pa1[1] * dQeda1[1]))
        dQ1da1[a1] = (1 - al1) * dQ1da1[a1] + (1 - al1) * al1 * (rpe1 + lam * rpe2)
        dQeda1[a1] = (1 - w) * dQ1da1[a1]

        dVda2 = [0.0, 0.0]
        for st in (0, 1):
            sp = pam[0][st] * dQ2da2[0][st] + pam[1][st] * dQ2da2[1][st]
            dVda2[st] = sum(pam[a][st] * (dQ2da2[a][st]
                                          + BETA_MAX * Q2[a][st] * (dQ2da2[a][st] - sp))
                            for a in (0, 1))
        dQdda2 = [dVda2[0] * Tr[0][a] + dVda2[1] * Tr[1][a] for a in (0, 1)]
        dQeda2 = [w * dQdda2[a] + (1 - w) * dQ1da2[a] for a in (0, 1)]
        dl[3] += (b2 * (dQ2da2[a2][s] - (pa2[0] * dQ2da2[0][s] + pa2[1] * dQ2da2[1][s]))
                  + b1 * (dQeda2[a1] - (pa1[0] * dQeda2[0] + pa1[1] * dQeda2[1])))
        dQ1da2[a1] = (1 - al1) * dQ1da2[a1] + al1 * (1 - lam) * dQ2da2[a2][s]
        dQ2da2[a2][s] = (1 - al2) * dQ2da2[a2][s] + al2 * (1 - al2) * rpe2

        dl[4] += b1 * (dQedl[a1] - (pa1[0] * dQedl[0] + pa1[1] * dQedl[1]))
        dQ1dl[a1] = (1 - al1) * dQ1dl[a1] + al1 * lam * (1 - lam) * rpe2
        dQedl = [(1 - w) * dQ1dl[0], (1 - w) * dQ1dl[1]]

        dQedw = [w * (1 - w) * (Qd[a] - Q1[a]) for a in (0, 1)]
        dl[5] += b1 * (dQedw[a1] - (pa1[0] * dQedw[0] + pa1[1] * dQedw[1]))

        if prev is not None:
            dl[6] += b1 * ((a1 == prev) - pa1[prev])

        # --- learning -----------------------------------------------------------
        Q1[a1] += al1 * (rpe1 + lam * rpe2)
        Q2[a2][s] += al2 * rpe2
        n[a1][s] += 1
        prev = a1

    g = np.array(dl)
    if mu is not None:
        d = np.asarray(x) - mu
        sign, logdet = np.linalg.slogdet(nui)
        l += -NP / 2 * math.log(2 * math.pi) + 0.5 * logdet - 0.5 * d @ nui @ d
        g = g - nui @ d
    return -l, -g


def hessian(x, D, mu, nui, h=1e-4) -> np.ndarray:
    """Hessian of the negative log posterior by central differences of the gradient."""
    H = np.zeros((NP, NP))
    for i in range(NP):
        e = np.zeros(NP); e[i] = h
        H[:, i] = (nll_grad(x + e, D, mu, nui)[1] - nll_grad(x - e, D, mu, nui)[1]) / (2 * h)
    return (H + H.T) / 2


# ---------------------------------------------------------------------------
# Step 3: estimation
# ---------------------------------------------------------------------------

def _fit_one(job):
    """MAP (mu given) or ML fit of one session from the given starting points."""
    D, inits, mu, nui, want_hess = job
    best = None
    for x0 in inits:
        res = minimize(nll_grad, x0, args=(D, mu, nui), jac=True, method="BFGS",
                       options={"gtol": 1e-6, "maxiter": 2000})
        if best is None or res.fun < best.fun:
            best = res
    H = hessian(best.x, D, mu, nui) if want_hess else None
    return best.x, best.fun, H


def fit_fixed(data: list, pool, starts: int, seed: int, mu=None, nui=None) -> list[np.ndarray]:
    """Each session alone: ML (mu None) or MAP under a fixed N(mu, inv(nui)).
    The first start is x = 0, the rest are random."""
    rng = np.random.default_rng(seed)
    jobs = [(D, [np.zeros(NP)] + [rng.normal(0, 1, NP) for _ in range(starts - 1)],
             mu, nui, False) for D in data]
    return [x for x, _, _ in pool.map(_fit_one, jobs, chunksize=4)]


EMFIT_MAX_TRIES = 50     # emfit retries without limit; this caps a pathological session


def _fit_emfit_one(job):
    """One session as emfit's E-step fits it (emfit.m, version 1.150804): fminunc
    from init = 0.1 * randn, trust-region with the analytic gradient, defaults
    TolFun = TolX = 1e-6 and MaxIter = 400, and a fresh random start until the
    exit flag is >= 1 (`while ex < doprior`). fminunc's trust-region builds the
    Hessian by finite differences of the gradient; trust-exact is given the same."""
    D, seed, mu, nui = job
    rng = np.random.default_rng(seed)
    hess = lambda x, *a: hessian(x, D, mu, nui)  # noqa: E731
    res = None
    for tries in range(1, EMFIT_MAX_TRIES + 1):
        x0 = 0.1 * rng.standard_normal(NP)
        res = minimize(nll_grad, x0, args=(D, mu, nui), jac=True, hess=hess,
                       method="trust-exact", options={"gtol": 1e-6, "maxiter": 400})
        if res.success:
            break
    return res.x, res.fun, tries


def fit_emfit(data: list, pool, seed: int, mu, nui) -> tuple[list[np.ndarray], list[int]]:
    """Each session alone under the fixed prior N(mu, inv(nui)), started as emfit does.
    Returns the estimates and the number of starts each session needed."""
    seeds = np.random.SeedSequence(seed).spawn(len(data))
    out = list(pool.map(_fit_emfit_one, [(D, s, mu, nui) for D, s in zip(data, seeds)],
                        chunksize=4))
    return [x for x, _, _ in out], [t for _, _, t in out]


def compare_sessions(xs: dict, data: dict, mu, nui, path: Path = LAB_UNBOUNDED,
                     tol: float = 0.05) -> None:
    """Per-session agreement with the lab's unbounded values, when the share is mounted.
    Where they differ, the -log posterior says whether ours or the lab's is the
    better optimum of the same objective."""
    if not path.exists():
        print(f"\n(per-session check skipped: {path} not found)")
        return
    lab = load_lab_unbounded(path)
    common = [k for k in xs if k in lab]
    d = np.array([np.abs(xs[k] - lab[k]) for k in common])
    ok = (d < tol).all(1)
    print(f"\nAgainst the lab's per-session unbounded values ({len(common)} sessions):")
    print(f"  all seven within {tol}: {ok.sum()} / {len(common)}")
    print("  median |diff|: " + "  ".join(f"{n} {m:.2g}" for n, m in zip(X_NAMES, np.median(d, 0))))
    better = worse = 0
    for k, same in zip(common, ok):
        if same:
            continue
        ours = nll_grad(xs[k], data[k], mu, nui)[0]
        theirs = nll_grad(lab[k], data[k], mu, nui)[0]
        better += ours < theirs - 1e-6
        worse += ours > theirs + 1e-6
    print(f"  of the rest, ours has the lower -log posterior in {better}, the lab's in {worse}")


def fit_em(data: list, pool, max_iter: int, tol: float, full_cov: bool,
           seed: int) -> tuple[list[np.ndarray], np.ndarray, np.ndarray]:
    """Huys-style emfit: E-step = MAP fit per session under N(mu, nu), Laplace
    posterior covariance from the Hessian; M-step = mu, nu from the posteriors."""
    rng = np.random.default_rng(seed)
    mu = np.zeros(NP)
    nui = 0.01 * np.eye(NP)              # emfit's initial prior: variance 100
    est = [0.1 * rng.normal(size=NP) for _ in data]
    last = None
    for it in range(1, max_iter + 1):
        jobs = [(D, [x0], mu, nui, True) for D, x0 in zip(data, est)]
        out = list(pool.map(_fit_one, jobs, chunksize=4))
        est = [x for x, _, _ in out]
        post = sum(f for _, f, _ in out)
        X = np.array(est)
        VV = sum(np.linalg.inv(H) for _, _, H in out)
        mu = X.mean(0)
        nu = (X.T @ X + VV) / len(data) - np.outer(mu, mu)
        if not full_cov:
            nu = np.diag(np.diag(nu))
        nui = np.linalg.inv(nu)
        print(f"  EM {it:3d}: -log posterior {post:.4f}  mu = {np.round(mu, 3)}", flush=True)
        if last is not None and abs(last - post) < tol:
            break
        last = post
    return est, mu, nu


# ---------------------------------------------------------------------------
# Step 4: transform and average
# ---------------------------------------------------------------------------

def bound(x) -> dict:
    """Per-session bounded parameters ("Transformation model parameters.txt")."""
    return {"Beta1": math.exp(x[0]), "Beta2": math.exp(x[1]),
            "Alpha1": _sig(x[2]), "Alpha2": _sig(x[3]), "Lambda": _sig(x[4]),
            "Omega": _sig(OMEGA_SAV_SCALE * x[5]),     # as in the .sav
            "Omega_logistic": _sig(x[5]),               # as documented
            "Pi": x[6]}


def load_lab_unbounded(path: Path) -> dict:
    import pyreadstat
    df, _ = pyreadstat.read_sav(str(path))
    cols = ["b1", "b2", "a1", "a2", "lambda", "omega", "pi"]
    return {(f"{int(r['Subject_ID']):08d}", int(r["Session"])): np.array([r[c] for c in cols])
            for r in df.to_dict("records")}


def compare(final: dict) -> None:
    import pyreadstat
    df, _ = pyreadstat.read_sav(str(FINAL_SAV))
    lab = {f"{int(r['Subject_ID']):08d}": r for r in df.to_dict("records")}
    common = sorted(set(lab) & set(final))
    print(f"\nAgainst {FINAL_SAV.name} ({len(common)} subjects):")
    print(f"  {'':16s} {'max |diff|':>11s} {'Pearson r':>10s} {'ours med':>9s} {'lab med':>9s}")
    for name in OUT_PARAMS + STAY:
        a = np.array([final[s][name] for s in common], float)
        b = np.array([lab[s][name] for s in common], float)
        ok = ~(np.isnan(a) | np.isnan(b))
        r = np.corrcoef(a[ok], b[ok])[0, 1]
        print(f"  {name:16s} {np.max(np.abs(a[ok] - b[ok])):11.3g} {r:10.4f} "
              f"{np.median(a[ok]):9.4f} {np.median(b[ok]):9.4f}")


# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--estimator", choices=["map0", "emfit", "em", "ml"], default="map0",
                    help="map0: MAP under the fixed prior N(0, 100 I), as the lab, "
                         "BFGS from x = 0 (+ random starts); emfit: same prior, started "
                         "and optimised as emfit(..., maxit=2) does; "
                         "em: emfit to convergence; ml: no prior")
    ap.add_argument("--full-cov", action="store_true",
                    help="EM with a full prior covariance (default: diagonal)")
    ap.add_argument("--max-iter", type=int, default=200)
    ap.add_argument("--tol", type=float, default=1e-3,
                    help="EM stops when the summed -log posterior changes less")
    ap.add_argument("--starts", type=int, default=1,
                    help="starting points per session for map0 / ml (the first is x = 0); "
                         "emfit always uses one successful start, as the lab")
    ap.add_argument("--seed", type=int, default=20240101)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--lab-unbounded", nargs="?", const=LAB_UNBOUNDED, type=Path,
                    help="skip fitting; transform and average the lab's own per-session "
                         f"unbounded values (default path: {LAB_UNBOUNDED})")
    args = ap.parse_args(argv)

    trials = load_trials()
    keys = sorted(trials)
    print(f"Gilger final sample: {len({s for s, _ in keys})} subjects, {len(keys)} sessions")

    # Step 1
    stay = {k: stay_probs(trials[k]) for k in keys}
    path = PROCESSED / "gilger_lab_stay_sessions.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["subject_id", "session"] + STAY)
        for k in keys:
            w.writerow([*k, *stay[k]])
    print(f"  {path.name}")

    # Steps 2-3
    if args.lab_unbounded:
        tag = "labx"
        xs = load_lab_unbounded(args.lab_unbounded)
        missing = [k for k in keys if k not in xs]
        if missing:
            print(f"  note: {len(missing)} sessions not in the lab file, e.g. {missing[:3]}")
        keys_fit = [k for k in keys if k in xs]
        nll = {k: math.nan for k in keys_fit}
    else:
        tag = args.estimator
        data = [model_data(trials[k]) for k in keys]
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            if args.estimator == "emfit":
                est, tries = fit_emfit(data, pool, args.seed, MAP0_MU, MAP0_NUI)
                extra = sum(t > 1 for t in tries)
                print(f"  emfit starts: {extra} sessions needed a restart (max {max(tries)})")
            elif args.estimator == "map0":
                est = fit_fixed(data, pool, args.starts, args.seed, mu=MAP0_MU, nui=MAP0_NUI)
            elif args.estimator == "ml":
                est = fit_fixed(data, pool, args.starts, args.seed)
            else:
                est, mu, nu = fit_em(data, pool, args.max_iter, args.tol, args.full_cov, args.seed)
        xs = dict(zip(keys, est))
        nll = {k: nll_grad(xs[k], D)[0] for k, D in zip(keys, data)}
        keys_fit = keys
        if args.estimator in ("emfit", "map0"):
            compare_sessions(xs, dict(zip(keys, data)), MAP0_MU, MAP0_NUI)

    path = PROCESSED / f"gilger_lab_fits_{tag}.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        bnames = list(bound(np.zeros(NP)))
        w.writerow(["subject_id", "session"] + [f"x_{n}" for n in X_NAMES] + bnames + ["nll"])
        for k in keys_fit:
            b = bound(xs[k])
            w.writerow([*k, *xs[k], *(b[n] for n in bnames), nll[k]])
    print(f"  {path.name}")

    # Step 4
    final: dict[str, dict] = {}
    for subject in sorted({s for s, _ in keys_fit}):
        ks = [k for k in keys_fit if k[0] == subject]
        bs = [bound(xs[k]) for k in ks]
        row = {n: float(np.mean([b[n] for b in bs])) for n in bs[0]}
        sp = np.array([stay[k] for k in ks], float)
        for i, n in enumerate(STAY):
            row[n] = float(np.mean(sp[:, i]))   # NaN if a session lacks a cell
        p = [row[n] for n in STAY]
        row["mf_effect"] = (p[0] + p[1] - p[2] - p[3]) / 2
        row["mb_effect"] = (p[0] - p[1] - p[2] + p[3]) / 2
        row["n_sessions"] = len(ks)
        final[subject] = row

    path = PROCESSED / f"gilger_lab_final_{tag}.csv"
    fields = ["Subject_ID", "n_sessions"] + OUT_PARAMS + ["Omega_logistic"] + STAY + ["mf_effect", "mb_effect"]
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for subject, row in final.items():
            w.writerow({"Subject_ID": subject, **{f: row[f] for f in fields[1:]}})
    print(f"  {path.name}: {len(final)} subjects")

    compare(final)
    return 0


if __name__ == "__main__":
    sys.exit(main())
