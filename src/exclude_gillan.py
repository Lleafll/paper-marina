"""Apply the Gillan et al. (2016) exclusion criteria to `gillan_trials.csv`.

The paper's criteria (Methods), applied sequentially and per experiment:

  1. Missed > 10% of trials.                         paper: Exp1 n=11, Exp2 n=62
  2. Same key on > 95% of trials with a response.    paper: Exp1 n=46, Exp2 n=85
  3. Implausibly fast RTs, +/- 2 SD from the mean.   paper: Exp1 n=9,  Exp2 n=18
  4. Failed the questionnaire catch item.            paper: Exp1 n=0,  Exp2 n=6
  5. No IQ question answered correctly.              paper: Exp1 n=32, Exp2 n=87

The paper does not say which stage, key or RT summary it used. The readings below
were chosen because they reproduce the paper's counts:

  1. "missed" = a timeout at either stage (`timeout`); exact (11 / 62). Stage-1
     timeouts alone give 10 / 54.
  2. "key" = the stage-1 response side, over the trials with a stage-1 response;
     46 / 84 (paper 46 / 85). No other reading matches both experiments better.
  3. Per subject, the median stage-1 RT over trials with no timeout; excluded if
     below the mean - 2 SD of those medians, taken over the subjects still in after
     step 2. Exact (9 / 18). "Implausibly fast" is read as the lower tail only: the
     two-sided cut excludes 31 / 77.

Steps 4-5 cannot be applied from the data. The OSF self-report files hold only the
final samples (548 / 1413), so catch-item and IQ responses of excluded subjects are
not published. Instead, subjects who pass steps 1-3 but have no self-report record
are labelled `catch_or_iq` (step 4+5 together); the final sample is `in_selfreport`.
The OSF task files also hold more subjects than the paper says submitted data
(649 vs 646, 1712 vs 1671), so that group is larger than 32 / 93.

Outputs (data/processed/):
    gillan_exclusions.csv          one row per subject: the statistics behind each
                                   criterion, the step that excluded it, `included`
    gillan_trials_final_sample.csv gillan_trials.csv restricted to included subjects
"""

from __future__ import annotations

import pandas as pd

from .paths import PROCESSED

MISS_MAX = 0.10
SAME_KEY_MAX = 0.95
RT_SD = 2.0

PAPER = {  # study -> step -> n, from the paper
    1: {"missed": 11, "same_key": 46, "fast_rt": 9, "catch_or_iq": 0 + 32, "final": 548},
    2: {"missed": 62, "same_key": 85, "fast_rt": 18, "catch_or_iq": 6 + 87, "final": 1413},
}


def subject_stats(trials: pd.DataFrame) -> pd.DataFrame:
    g = trials.groupby(["study", "subject_id"])
    s1 = trials[trials.s1_timeout == 0]
    resp = s1.groupby(["study", "subject_id"]).s1_response
    ok = trials[trials.timeout == 0]
    return pd.DataFrame({
        "n_trials": g.size(),
        "frac_missed": g.timeout.mean(),
        "frac_same_key": resp.agg(lambda v: v.value_counts(normalize=True).max()),
        "median_s1_rt": ok.groupby(["study", "subject_id"]).s1_rt.median(),
    }).reset_index()


def classify(stats: pd.DataFrame, in_selfreport: pd.Series) -> pd.DataFrame:
    out = []
    for study, d in stats.groupby("study"):
        d = d.copy()
        d["excluded_by"] = pd.NA
        d.loc[d.frac_missed > MISS_MAX, "excluded_by"] = "missed"
        rest = d.excluded_by.isna()
        d.loc[rest & (d.frac_same_key > SAME_KEY_MAX), "excluded_by"] = "same_key"
        rest = d.excluded_by.isna()
        m, s = d.loc[rest, "median_s1_rt"].mean(), d.loc[rest, "median_s1_rt"].std()
        d["rt_cutoff"] = m - RT_SD * s
        d.loc[rest & (d.median_s1_rt < d.rt_cutoff), "excluded_by"] = "fast_rt"
        out.append(d)
    d = pd.concat(out)
    d["in_selfreport"] = [in_selfreport.get((st, sid), 0) for st, sid in zip(d.study, d.subject_id)]
    rest = d.excluded_by.isna()
    d.loc[rest & (d.in_selfreport == 0), "excluded_by"] = "catch_or_iq"
    d["included"] = d.excluded_by.isna().astype(int)
    return d


def main() -> None:
    trials = pd.read_csv(PROCESSED / "gillan_trials.csv", dtype={"subject_id": str})
    sr = pd.concat(
        pd.read_csv(PROCESSED / f"gillan_study{st}_subjects.csv", dtype={"subject_id": str},
                    usecols=["subject_id", "in_selfreport"]).assign(study=st)
        for st in (1, 2)
    ).set_index(["study", "subject_id"]).in_selfreport

    d = classify(subject_stats(trials), sr)

    bad = d[(d.in_selfreport == 1) & (d.excluded_by.notna())]
    if len(bad):
        print(f"WARNING: {len(bad)} subjects in the paper's sample are excluded here:")
        print(bad[["study", "subject_id", "excluded_by"]].to_string(index=False))

    print(f"{'step':<12}{'Exp1':>6}{'paper':>7}{'Exp2':>8}{'paper':>7}")
    for step in ["missed", "same_key", "fast_rt", "catch_or_iq", "final"]:
        row = f"{step:<12}"
        for st in (1, 2):
            x = d[d.study == st]
            n = x.included.sum() if step == "final" else (x.excluded_by == step).sum()
            row += f"{n:>{6 if st == 1 else 8}}{PAPER[st][step]:>7}"
        print(row)
    print(f"{'submitted':<12}{(d.study == 1).sum():>6}{646:>7}{(d.study == 2).sum():>8}{1671:>7}")

    d.to_csv(PROCESSED / "gillan_exclusions.csv", index=False)
    keep = d.loc[d.included == 1, ["study", "subject_id"]]
    final = trials.merge(keep, on=["study", "subject_id"])
    final.to_csv(PROCESSED / "gillan_trials_final_sample.csv", index=False)
    print(f"wrote gillan_exclusions.csv and gillan_trials_final_sample.csv "
          f"({final.subject_id.nunique()} subjects, {len(final)} trials)")


if __name__ == "__main__":
    main()
