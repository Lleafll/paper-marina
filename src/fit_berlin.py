"""Python port of the Berlin lab's `scripts_beh/fit.m` + `fitfunc_bic2.m` (D. J. Schad, 2013/14).

Source (P:\\030\\from_N-Drive\\Projekte\\Analysis\\StuffFromDavid\\FromRepo\\2step\\
scripts\\scripts_berlin): `scripts_beh/fit.m`, `scripts_beh/fitfunc_bic2.m`,
`models/llm2b2alr.m`.

What it does, as in the MATLAB:

1. Load `basicData_<samp>_<dat>_SEL<choose>.mat` (struct array `DD` with fields
   `a` [nt x 2 choices], `s` [stage-2 state], `r` [reward], all 1-based, and `sjind`).
2. Fit the 7-parameter hybrid model `m2b2alr` with Huys-style EM (`fitfunc_bic2`):
   E-step = per-subject MAP under N(mu, diag(nu)); posterior variance = 1/diag(Hessian);
   M-step = mu, nu from the posteriors. Nstart = 2 EM runs from random mu, the one with
   the lowest summed -log posterior is kept.
3. Integrated BIC and the 2nd derivatives of the log marginal likelihood w.r.t. the
   prior means / variances, by importance sampling (1000 samples per subject).
4. Transform (beta = exp, alpha / lambda / w = logistic, rep = x), write
   `<oFile>.mat` (`par`, `DD`) and `<oFile>.txt` (id, EE, EEt, VV; tab-separated).

The likelihood is `fit_gilger_lab.nll_grad`, the line-for-line port of the lab's
`llm2b2alr3.m`. `llm2b2alr.m` is the same model with the same analytic gradient
(soft-max MB values with betaMax = 20, transitions inferred from counts, repetition
bonus inside beta1), so it is reused instead of ported a second time.

Deliberate differences from the MATLAB (see also --cold-start):
- The E-step warm-starts each subject from its previous estimate. fitfunc_bic2
  restarted fminunc from 0.01*randn in every EM iteration, which costs many more
  optimizer iterations for the same fixed point. `--cold-start` restores that.
- The posterior variance uses a finite-difference Hessian of the analytic gradient,
  not fminunc's quasi-Newton approximation (which can be far from the true Hessian).
  It is still 1/diag(H), as in the original, not diag(inv(H)).
- The "did not converge" retry is capped (MATLAB: `while ex<0`, unbounded), and EM
  is capped at --max-em iterations (MATLAB: `while 1`).
- A prior variance clamped to 0 is floored at 1e-8 so inv(diag(nu)) stays finite.
- The importance-sampling sums use log-sum-exp (MATLAB: log(sum(exp(-LL))), which
  underflows to log(0) once a subject's NLL exceeds ~745), and are vectorised.
- Trials with a missing choice / state / reward are dropped (the MATLAB would crash
  indexing with NaN).
- No workspace dumps to mat/fit_*.mat after every start.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from scipy.io import loadmat, savemat
from scipy.optimize import minimize
from scipy.special import expit, logsumexp

from .fit_gilger_lab import hessian, nll_grad

NPAR = 7
FF = "m2b2alr"
PAR_NAMES = ["beta1", "beta2", "alpha1", "alpha2", "lambda", "w", "rep"]
DATA_DIR = Path(r"F:\SeSyN\028\2014_NicotinePaper\ProcData_20140426\VD_P1P2_nicotine_proc")
GUARD = 1e12           # objective where exp(beta) overflows, so the line search backs off
MAX_RETRY = 5          # re-runs of a subject's E-step when the optimizer reports failure
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def matlab_date(d: _dt.date | None = None) -> str:
    """`dt = date; dt = dt([8:11 7 4:6 3 1:2])` -> e.g. '2026-Dec-01'."""
    d = d or _dt.date.today()
    return f"{d.year}-{_MONTHS[d.month - 1]}-{d.day:02d}"


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def to_model_data(sj) -> list[tuple[int, int, int, float]]:
    """One DD(i) struct -> 0-based (a1, a2, s, r) tuples, complete trials only."""
    a = np.atleast_2d(np.asarray(sj.a, float))
    s = np.atleast_1d(np.asarray(sj.s, float)).ravel()
    r = np.atleast_1d(np.asarray(sj.r, float)).ravel()
    ok = ~(np.isnan(a).any(1) | np.isnan(s) | np.isnan(r))
    return [(int(a1) - 1, int(a2) - 1, int(st) - 1, float(rw))
            for (a1, a2), st, rw in zip(a[ok], s[ok], r[ok])]


def load_dd(path: Path):
    """Returns (subject data, n trials per subject as in D.r, sjind, raw DD for re-saving)."""
    m = loadmat(str(path), squeeze_me=True, struct_as_record=False)
    DD = np.atleast_1d(m["DD"])
    data = [to_model_data(sj) for sj in DD]
    nobs = [np.atleast_1d(sj.r).size for sj in DD]
    dropped = sum(n - len(d) for n, d in zip(nobs, data))
    if dropped:
        print(f"note: dropped {dropped} incomplete trials")
    sjind = np.atleast_1d(m["sjind"]).ravel()
    raw = loadmat(str(path))["DD"]          # record-array form, which savemat writes back
    return data, nobs, sjind, raw


# ---------------------------------------------------------------------------
# Objective (llm2b2alr) with an overflow guard
# ---------------------------------------------------------------------------

def _obj(x, D, mu, nui):
    try:
        return nll_grad(x, D, mu, nui)
    except OverflowError:
        return GUARD, np.zeros(NPAR)


def _nll(x, D) -> float:
    """-log likelihood without prior (doprior = 0)."""
    return _obj(x, D, None, None)[0]


# ---------------------------------------------------------------------------
# fitfunc_bic2: EM
# ---------------------------------------------------------------------------

def _estep_one(job):
    """fminunc(@(x) ll(x, D, Z, 1), x0) for one subject; returns E, PL, LL, V."""
    D, x0, mu, nui, seed = job
    rng = np.random.default_rng(seed)
    for _ in range(MAX_RETRY):
        res = minimize(_obj, x0, args=(D, mu, nui), jac=True, method="BFGS",
                       options={"gtol": 1e-6, "maxiter": 2000})
        if res.success or res.status == 2:       # 2 = precision loss at the optimum
            break
        x0 = 0.01 * rng.standard_normal(NPAR)
    H = hessian(res.x, D, mu, nui)
    d = np.diag(H)
    V = np.where(d > 0, 1.0 / np.where(d > 0, d, 1.0), np.nan)
    return res.x, res.fun, _nll(res.x, D), V


def em(data, pool, mu0, rng, cold_start, max_em, verbose=True):
    """One EM run of fitfunc_bic2 from prior mean mu0, prior variance 100."""
    nsj = len(data)
    mu = mu0.copy()
    nui = 0.01 * np.eye(NPAR)
    nu = np.diag(np.linalg.inv(nui))
    E = 0.01 * rng.standard_normal((nsj, NPAR))
    par = []                                     # rows: [sum LL, sum PL, mu, nu]
    for emit in range(1, max_em + 1):
        if verbose:
            print(f"EMit={emit:2d} mu =" + "".join(f" {v:5.2f}" for v in mu)
                  + ",  nu =" + "".join(f" {v:5.2f}" for v in nu), end="", flush=True)
        starts = (0.01 * rng.standard_normal((nsj, NPAR))) if cold_start else E
        seeds = rng.integers(2**31, size=nsj)
        jobs = [(D, starts[i], mu, nui, seeds[i]) for i, D in enumerate(data)]
        out = list(pool.map(_estep_one, jobs, chunksize=max(1, nsj // 32)))
        E = np.array([o[0] for o in out])
        PL = np.array([o[1] for o in out])
        LL = np.array([o[2] for o in out])
        V = np.array([o[3] for o in out])
        if verbose:
            print(f", sum(PL)={PL.sum():10.5f}")
        par.append(np.concatenate([[LL.sum(), PL.sum()], mu, nu]))

        # M step (factorised posterior)
        mu = E.mean(0)
        nu = (E**2 + V).sum(0) / nsj - mu**2
        if np.any(nu < 0):
            if verbose:
                print("** n < 0 **")
            nu[nu < 0] = 0
        nui = np.diag(1.0 / np.maximum(nu, 1e-8))

        # Convergence, as in fitfunc_bic2. The second rule's column 9:end is
        # hard-coded there; with Npar = 7 it covers mu(7) and nu, not just nu.
        P = np.array(par)
        if emit > 1 and np.abs(P[-1, 1:] - P[-2, 1:]).sum() < 1e-3:
            break
        itc = 8
        if emit > itc and np.abs(P[-itc:, 8:].mean(0) - P[-itc - 1:-1, 8:].mean(0)).sum() < 0.1:
            break
    else:
        print(f"warning: EM stopped at --max-em={max_em} without converging")
    if verbose:
        print(" *** converged ***")
    return dict(mu=mu, nu=nu, E=E, V=V, PL=PL, LL=LL, par=np.array(par))


# ---------------------------------------------------------------------------
# fitfunc_bic2: BIC and prior-parameter Hessian by importance sampling
# ---------------------------------------------------------------------------

def _sample_ll(job):
    D, X = job
    return np.array([_nll(x, D) for x in X])


def bic_hess(data, pool, mu, nu, nobs_mean, rng, nsample=1000, verbose=True):
    nsj = len(data)
    dx = 0.05
    if nu.min() < dx:
        dx = nu.min() / 2
        print(f"dx changed to {dx:10.8f}", file=sys.stderr)
    if dx <= 0:
        raise ValueError("a prior variance is 0; the finite-difference Hessian is undefined")

    # samples from the fitted prior, and -log likelihood of each (the costly part)
    X = rng.standard_normal((nsj, nsample, NPAR)) * np.sqrt(nu) + mu
    sampLL = np.array(list(pool.map(_sample_ll, zip(data, X), chunksize=1)))   # (nsj, nsample)

    log_ml = -sampLL                                   # log p(a_i | h_s)
    LP = (logsumexp(log_ml, axis=1) - math.log(nsample)).sum()
    bic = -2 * LP + NPAR * math.log(nsj * nobs_mean)

    def reweighted(lp_new, lp_old):
        """sum_sj log sum_s p(a|h_s) w_s, w = normalised p_new/p_old."""
        lw = lp_new - lp_old
        lw = lw - logsumexp(lw, axis=1, keepdims=True)
        return logsumexp(log_ml + lw, axis=1).sum()

    Hess = np.zeros((2, NPAR))
    for k in range(NPAR):
        xk = X[:, :, k]
        lp = -0.5 * (xk - mu[k])**2 / nu[k]
        # prior mean
        P = reweighted(-0.5 * (xk - mu[k] - dx)**2 / nu[k], lp)
        N = reweighted(-0.5 * (xk - mu[k] + dx)**2 / nu[k], lp)
        Hess[0, k] = (P + N - 2 * LP) / dx**2
        # prior variance (as in the .m, only the exponent changes, not the normaliser)
        P = reweighted(-0.5 * (xk - mu[k])**2 / (nu[k] + dx), lp)
        N = reweighted(-0.5 * (xk - mu[k])**2 / (nu[k] - dx), lp)
        Hess[1, k] = (P + N - 2 * LP) / dx**2
    if verbose:
        print(f"BIC = {bic:.3f}")
    return bic, Hess


# ---------------------------------------------------------------------------
# fit.m
# ---------------------------------------------------------------------------

def transform(x: np.ndarray) -> np.ndarray:
    """Rows/first axis in PAR_NAMES order; beta = exp, alpha/lambda/w = logistic."""
    t = np.array(x, float, copy=True)
    t[0:2] = np.exp(t[0:2])
    t[2:6] = expit(t[2:6])
    return t


def plot(mu, EE, mut):
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(1, 3, figsize=(15, 4))
    axes[0].bar(PAR_NAMES, mu); axes[0].set_title("mu (unbounded)")
    axes[1].plot(PAR_NAMES, EE, ".:"); axes[1].plot(PAR_NAMES, EE.mean(1), "k+-", lw=5)
    axes[1].set_title("subject estimates (unbounded)")
    axes[2].bar(PAR_NAMES, mut); axes[2].set_title("mu (transformed)")
    plt.tight_layout(); plt.show()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--samp", default="P1P2_nicotine")
    ap.add_argument("--dat", default="2014-Apr-27")
    ap.add_argument("--choose", default="finalmatch")
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--nstart", type=int, default=2, help="EM runs (Nstart in fitfunc_bic2)")
    ap.add_argument("--max-em", type=int, default=500)
    ap.add_argument("--no-bic", action="store_true", help="doBIC = 0")
    ap.add_argument("--nsample", type=int, default=1000)
    ap.add_argument("--cold-start", action="store_true",
                    help="restart each E-step from 0.01*randn, as fitfunc_bic2 did")
    ap.add_argument("--workers", type=int, default=None, help="processes (nrCores)")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--plot", action="store_true")
    args = ap.parse_args(argv)

    stem = f"basicData_{args.samp}_{args.dat}_SEL{args.choose}"
    ifile = args.data_dir / f"{stem}.mat"
    ofile = args.data_dir / f"{stem}_mod{matlab_date()}"

    data, nobs, sjind, raw_dd = load_dd(ifile)
    ndat = {"sj": len(data), "obs": int(round(np.mean(nobs)))}
    rng = np.random.default_rng(args.seed)

    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        runs = []
        for nst in range(1, args.nstart + 1):
            print(f"\nNstart={nst:2d}")
            runs.append(em(data, pool, rng.standard_normal(NPAR), rng,
                           args.cold_start, args.max_em))
        best = min(runs, key=lambda r: r["PL"].sum())
        mu, nu, EE, VV = best["mu"], best["nu"], best["E"].T, best["V"].T   # (Npar, nsj)
        if args.no_bic:
            bic, Hess = math.nan, np.full((2, NPAR), np.nan)
        else:
            bic, Hess = bic_hess(data, pool, mu, nu, ndat["obs"], rng, args.nsample)

    EEt, mut = transform(EE), transform(mu)
    if args.plot:
        plot(mu, EE, mut)

    par = {"sjind": sjind, "mu": mu, "mut": mut, "nu": nu, "EE": EE, "EEt": EEt,
           "VV": VV, "LL": best["LL"], "BIC": bic, "Hess": Hess, "ff": FF, "ndat": ndat}
    savemat(f"{ofile}.mat", {"par": par, "DD": raw_dd})

    header = "id\t" + "".join(f"{n}{suf}\t" for suf in "FTS" for n in PAR_NAMES)
    out = np.column_stack([sjind, EE.T, EEt.T, VV.T])
    np.savetxt(f"{ofile}.txt", out, fmt="%f", delimiter="\t",
               header=header[:-1], comments="")
    print(f"wrote {ofile}.mat and {ofile}.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
