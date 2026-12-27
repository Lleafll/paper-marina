"""Sex differences in the Gillan et al. (2016) lab fits (studies 1 and 2).

Joins `gillan_lab/gillan_lab_results.csv` (from `fit_gillan_lab.py`) to
`task_gender` in `gillan_study{1,2}_subjects.csv` on (study, subject_id).
`task_gender` is recorded for every subject and agrees exactly with the
self-report `gender` (-1 = Female, 1 = Male) wherever the latter exists.
Only the paper's analysed samples are used (`in_selfreport` == 1; 548 + 1413).

Same procedure as `kool_sex_differences.py`: for each measure, Shapiro-Wilk is
run per sex; if both p > .05 it uses Welch's t-test (Cohen's d), otherwise a
two-sided Mann-Whitney U test (rank-biserial r). Positive effects mean
female > male. p-values are Holm-corrected separately for the parameters and
for the stay measures, within each sample (study 1, study 2, pooled).
Writes `gillan_sex_differences.csv` next to this script.

An optional argument picks another results file in `gillan_lab/`; its suffix carries
over, e.g. `gillan_lab_results_final_sample.csv` -> `gillan_sex_differences_final_sample.csv`.
"""
import sys
from pathlib import Path
import numpy as np
import pandas as pd
from scipy import stats


def holm(p):
    p = np.asarray(p, float); n = len(p); o = np.argsort(p)
    adj = np.maximum.accumulate((n - np.arange(n)) * p[o]).clip(max=1)
    out = np.empty(n); out[o] = adj
    return out


HERE = Path(__file__).resolve().parent
PROCESSED = HERE.parent / "data" / "processed"
RES = Path(sys.argv[1]) if len(sys.argv) > 1 else PROCESSED / "gillan_lab" / "gillan_lab_results.csv"
SUFFIX = RES.stem.removeprefix("gillan_lab_results")
res = pd.read_csv(RES)
subs = pd.concat([
    pd.read_csv(PROCESSED / f"gillan_study{s}_subjects.csv")[["subject_id", "task_gender"]]
      .assign(study=s) for s in (1, 2)])
df = res.merge(subs, on=["study", "subject_id"], how="left", validate="1:1")
df = df[df.in_selfreport == 1]
df["sex"] = df.task_gender.map({"Female": "f", "Male": "m"})
print("sex counts by study:\n", pd.crosstab(df.study, df.sex.fillna("NA")))

PARAMS = ["Beta1", "Beta2", "Alpha1", "Alpha2", "Lambda", "Omega", "Pi"]
STAY = ["PStay_RewComm", "PStay_RewRare", "PStay_UnrewComm", "PStay_UnrewRare",
        "mf_effect", "mb_effect"]
VARS = PARAMS + STAY


def compare(d, sample):
    rows = []
    for v in VARS:
        f = d.loc[d.sex == "f", v].dropna()
        m = d.loc[d.sex == "m", v].dropna()
        sw_f, sw_m = stats.shapiro(f).pvalue, stats.shapiro(m).pvalue
        if sw_f > .05 and sw_m > .05:
            test, eff_name = "Welch t", "d"
            r = stats.ttest_ind(f, m, equal_var=False)
            stat, p = r.statistic, r.pvalue
            eff = (f.mean() - m.mean()) / (((f.var() + m.var()) / 2) ** .5)
        else:
            test, eff_name = "Mann-Whitney U", "r_rb"
            r = stats.mannwhitneyu(f, m, alternative="two-sided")
            stat, p = r.statistic, r.pvalue
            eff = 2 * stat / (len(f) * len(m)) - 1  # positive => f > m
        rows.append(dict(sample=sample, var=v, n_f=len(f), n_m=len(m),
                         f_mean=f.mean(), f_sd=f.std(), f_median=f.median(),
                         m_mean=m.mean(), m_sd=m.std(), m_median=m.median(),
                         SW_p_f=sw_f, SW_p_m=sw_m, test=test, stat=stat,
                         p=p, effect=eff, effect_type=eff_name))
    out = pd.DataFrame(rows)
    for fam in (PARAMS, STAY):
        idx = out["var"].isin(fam)
        out.loc[idx, "p_holm"] = holm(out.loc[idx, "p"])
    return out


out = pd.concat([compare(df[df.study == 1], "study1"),
                 compare(df[df.study == 2], "study2"),
                 compare(df, "pooled")], ignore_index=True)
pd.set_option("display.width", 250)
print(out.round(4).to_string(index=False))
out.to_csv(HERE / f"gillan_sex_differences{SUFFIX}.csv", index=False)
