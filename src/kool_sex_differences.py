"""Sex differences in the Kool et al. (2016) Daw-paradigm lab fits.

Joins `kool_lab/kool_daw_lab_results.csv` (from `fit_kool_lab.py`) to `gender` in
`kool_daw_subjects.csv` and compares female vs male on the model parameters and
the stay measures. For each measure, Shapiro-Wilk is run per sex: if both p > .05
it uses Welch's t-test (Cohen's d), otherwise a two-sided Mann-Whitney U test
(rank-biserial r). Positive effects mean female > male. p-values are
Holm-corrected separately for the parameters and for the stay measures.
Writes `kool_sex_differences.csv` next to this script.
"""
from pathlib import Path
import pandas as pd
from scipy import stats
import numpy as np


def holm(p):
    p = np.asarray(p, float); n = len(p); o = np.argsort(p)
    adj = np.maximum.accumulate((n - np.arange(n)) * p[o]).clip(max=1)
    out = np.empty(n); out[o] = adj
    return out

HERE = Path(__file__).resolve().parent
PROCESSED = HERE.parent / "data" / "processed"
res = pd.read_csv(PROCESSED / "kool_lab" / "kool_daw_lab_results.csv")
subs = pd.read_csv(PROCESSED / "kool_daw_subjects.csv")[["subject_id", "gender", "analysed"]]
df = res.merge(subs, on="subject_id", how="left")
print("gender counts:", df.gender.value_counts(dropna=False).to_dict(), "| n =", len(df))
df = df[df.gender.isin(["f", "m"])]

VARS = ["Beta1", "Beta2", "Alpha1", "Alpha2", "Lambda", "Omega", "Pi",
        "PStay_RewComm", "PStay_RewRare", "PStay_UnrewComm", "PStay_UnrewRare",
        "mf_effect", "mb_effect"]
rows = []
for v in VARS:
    f = df.loc[df.gender == "f", v].dropna()
    m = df.loc[df.gender == "m", v].dropna()
    sw_f, sw_m = stats.shapiro(f).pvalue, stats.shapiro(m).pvalue
    if sw_f > .05 and sw_m > .05:
        test = "Welch t"
        r = stats.ttest_ind(f, m, equal_var=False)
        stat, p = r.statistic, r.pvalue
        sd = ((f.var() + m.var()) / 2) ** .5
        eff = (f.mean() - m.mean()) / sd  # Cohen's d
        eff_name = "d"
    else:
        test = "Mann-Whitney U"
        r = stats.mannwhitneyu(f, m, alternative="two-sided")
        stat, p = r.statistic, r.pvalue
        eff = 1 - 2 * stat / (len(f) * len(m))  # rank-biserial (positive => m > f)
        eff = -eff  # positive => f > m, matching d
        eff_name = "r_rb"
    rows.append(dict(var=v, n_f=len(f), n_m=len(m),
                     f_mean=f.mean(), f_sd=f.std(), f_median=f.median(),
                     m_mean=m.mean(), m_sd=m.std(), m_median=m.median(),
                     SW_p_f=sw_f, SW_p_m=sw_m, test=test, stat=stat,
                     p=p, effect=eff, effect_type=eff_name))
out = pd.DataFrame(rows)
for fam in (VARS[:7], VARS[7:]):
    idx = out["var"].isin(fam)
    out.loc[idx, "p_holm"] = holm(out.loc[idx, "p"])
pd.set_option("display.width", 250)
print(out.round(4).to_string(index=False))
out.to_csv(HERE / "kool_sex_differences.csv", index=False)
