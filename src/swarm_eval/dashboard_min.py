"""DuckDB + SciPy paired statistical dashboard for Swarm-rocket (Fix B14)."""

from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import duckdb
import numpy as np
import pandas as pd
from scipy import stats


PAIR_KEYS: Tuple[str, ...] = ("scenario_id", "seed", "clock_mode", "knowledge_regime")


def holm_adjust(pvals: Sequence[float]) -> np.ndarray:
    """Holm-Bonferroni step-down adjusted p-values."""
    m = len(pvals)
    if m == 0:
        return np.array([], dtype=float)
    arr = np.asarray(pvals, dtype=float)
    order = np.argsort(arr)
    adj = np.empty(m, dtype=float)
    prev = 0.0
    for rank, idx in enumerate(order):
        val = min(1.0, max(prev, float(arr[idx]) * (m - rank)))
        adj[idx] = val
        prev = val
    return adj


def hodges_lehmann(diff: np.ndarray) -> float:
    """Hodges-Lehmann pseudomedian: median of all pairwise Walsh averages (x_i + x_j)/2, i <= j."""
    arr = np.asarray(diff, dtype=float)
    n = len(arr)
    if n == 0:
        return 0.0
    if n == 1:
        return float(arr[0])
    if np.ptp(arr) == 0.0:
        return float(arr[0])
    if n <= 2500:
        idx_i, idx_j = np.triu_indices(n)
        walsh = 0.5 * (arr[idx_i] + arr[idx_j])
        return float(np.median(walsh))
    # Fallback for very large n
    return float(np.median(arr))


def bca_ci(
    diff: np.ndarray,
    n_resamples: int = 5000,
    confidence_level: float = 0.95,
    random_state: int = 42,
) -> Tuple[float, float]:
    """Compute 95% BCa bootstrap CI on mean(diff) with zero-variance & NaN guards (Fix B14)."""
    arr = np.asarray(diff, dtype=float)
    if len(arr) == 0:
        return 0.0, 0.0
    mean_val = float(np.mean(arr))
    if len(arr) < 2 or np.ptp(arr) == 0.0:
        return mean_val, mean_val

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = stats.bootstrap(
            (arr,),
            np.mean,
            n_resamples=n_resamples,
            confidence_level=confidence_level,
            method="BCa",
            random_state=random_state,
        )
        low = float(res.confidence_interval.low)
        high = float(res.confidence_interval.high)
        if math.isnan(low) or math.isnan(high):
            res_pct = stats.bootstrap(
                (arr,),
                np.mean,
                n_resamples=n_resamples,
                confidence_level=confidence_level,
                method="percentile",
                random_state=random_state,
            )
            low = float(res_pct.confidence_interval.low)
            high = float(res_pct.confidence_interval.high)
        if math.isnan(low) or math.isnan(high):
            return mean_val, mean_val
        return low, high


def _describe_columns(con: duckdb.DuckDBPyConnection, jsonl_path: str) -> set[str]:
    esc = jsonl_path.replace("'", "''")
    cols_df = con.execute(f"DESCRIBE SELECT * FROM read_json_auto('{esc}')").df()
    return {str(c) for c in cols_df["column_name"].tolist()}


def _worst_case_expr(col: str, cond_sql: str, default_sql: str = "0") -> str:
    return f"CASE WHEN {cond_sql} THEN {default_sql} ELSE COALESCE({col}, {default_sql}) END"


def compute_dashboard_stats(
    jsonl_path: str | Path,
    baseline: str = "V1_RULES_FSM",
    expected_cells: Optional[Iterable[Tuple[str, int, str, str]]] = None,
    n_resamples: int = 5000,
) -> Dict[str, Any]:
    """Load episodes.jsonl via DuckDB and compute summary table + paired contrasts (Fix B14)."""
    path_str = str(Path(jsonl_path))
    con = duckdb.connect()
    try:
        cols = _describe_columns(con, path_str)
        esc = path_str.replace("'", "''")

        cache_expr = "COALESCE(CAST(cache_phase AS VARCHAR), 'cold')" if "cache_phase" in cols else "'cold'"
        clk_expr = "COALESCE(CAST(clock_mode AS VARCHAR), 'sim_clock')" if "clock_mode" in cols else "'sim_clock'"
        know_expr = "COALESCE(CAST(knowledge_regime AS VARCHAR), 'known')" if "knowledge_regime" in cols else "'known'"
        status_expr = "COALESCE(CAST(status AS VARCHAR), 'OK')" if "status" in cols else "'OK'"
        err_flag_expr = "COALESCE(CAST(error_flag AS INTEGER), 0)" if "error_flag" in cols else "0"
        bad_cond = f"({status_expr} IN ('ERROR', 'NO_RESULT') OR {err_flag_expr} = 1)"

        comp_expr = _worst_case_expr("CAST(completed AS DOUBLE)", bad_cond, "0.0") if "completed" in cols else "0.0"
        mile_expr = _worst_case_expr("CAST(final_milestone AS DOUBLE)", bad_cond, "0.0") if "final_milestone" in cols else "0.0"
        score_expr = _worst_case_expr("CAST(internal_score AS DOUBLE)", bad_cond, "0.0") if "internal_score" in cols else "0.0"

        cold_expr = "COALESCE(CAST(decision_latency_cold_ms AS DOUBLE), 0.0)" if "decision_latency_cold_ms" in cols else "0.0"
        warm50_expr = "COALESCE(CAST(decision_latency_warm_p50_ms AS DOUBLE), 0.0)" if "decision_latency_warm_p50_ms" in cols else "0.0"
        warm95_expr = "COALESCE(CAST(decision_latency_warm_p95_ms AS DOUBLE), 0.0)" if "decision_latency_warm_p95_ms" in cols else "0.0"
        cost_expr = "COALESCE(CAST(cost_usd AS DOUBLE), 0.0)" if "cost_usd" in cols else "0.0"

        con.execute(
            f"""
            CREATE TEMP VIEW episodes_norm AS
            SELECT
                CAST(variant_id AS VARCHAR) AS variant_id,
                CAST(scenario_id AS VARCHAR) AS scenario_id,
                CAST(seed AS BIGINT) AS seed,
                {clk_expr} AS clock_mode,
                {know_expr} AS knowledge_regime,
                {cache_expr} AS cache_phase,
                {status_expr} AS status,
                {comp_expr} AS completed,
                {mile_expr} AS final_milestone,
                {score_expr} AS internal_score,
                {cold_expr} AS decision_latency_cold_ms,
                {warm50_expr} AS decision_latency_warm_p50_ms,
                {warm95_expr} AS decision_latency_warm_p95_ms,
                {cost_expr} AS cost_usd
            FROM read_json_auto('{esc}')
            WHERE {cache_expr} != 'warmup'
            """
        )

        summary = con.execute(
            """
            SELECT
                variant_id,
                COUNT(*) AS n_eps,
                ROUND(100.0 * AVG(completed), 2) AS comp_pct,
                MEDIAN(final_milestone) AS med_m,
                ROUND(AVG(internal_score), 2) AS mean_score,
                ROUND(MEDIAN(internal_score), 2) AS med_score,
                ROUND(QUANTILE_CONT(decision_latency_cold_ms, 0.95), 1) AS cold_p95_ms,
                ROUND(MEDIAN(decision_latency_warm_p50_ms), 1) AS warm_p50_ms,
                ROUND(QUANTILE_CONT(decision_latency_warm_p95_ms, 0.95), 1) AS warm_p95_ms,
                ROUND(SUM(cost_usd), 2) AS total_usd,
                SUM(CASE WHEN status != 'OK' THEN 1 ELSE 0 END) AS non_ok
            FROM episodes_norm
            GROUP BY variant_id
            ORDER BY mean_score DESC, variant_id ASC
            """
        ).df()

        scenario_summary = con.execute(
            """
            SELECT
                scenario_id,
                variant_id,
                COUNT(*) AS n_eps,
                ROUND(100.0 * AVG(completed), 2) AS comp_pct,
                ROUND(AVG(internal_score), 2) AS mean_score,
                ROUND(MEDIAN(decision_latency_warm_p50_ms), 1) AS warm_p50_ms,
                ROUND(QUANTILE_CONT(decision_latency_warm_p95_ms, 0.95), 1) AS warm_p95_ms,
                ROUND(QUANTILE_CONT(decision_latency_cold_ms, 0.95), 1) AS cold_p95_ms
            FROM episodes_norm
            GROUP BY scenario_id, variant_id
            ORDER BY scenario_id ASC, mean_score DESC, variant_id ASC
            """
        ).df()

        df = con.execute(
            """
            SELECT
                scenario_id,
                seed,
                clock_mode,
                knowledge_regime,
                variant_id,
                completed,
                final_milestone,
                internal_score
            FROM episodes_norm
            """
        ).df()
    finally:
        con.close()

    if df.empty:
        return {
            "summary": summary,
            "scenario_summary": scenario_summary,
            "markdown_table": summary.to_markdown(index=False) if not summary.empty else "",
            "contrasts": [],
            "baseline": baseline,
        }

    # Pair strictly on (scenario_id, seed, clock_mode, knowledge_regime) using pivot_table(aggfunc="mean")
    piv_s = df.pivot_table(
        index=list(PAIR_KEYS),
        columns="variant_id",
        values="internal_score",
        aggfunc="mean",
    )
    piv_c = df.pivot_table(
        index=list(PAIR_KEYS),
        columns="variant_id",
        values="completed",
        aggfunc="mean",
    )

    if expected_cells is not None:
        full_index = pd.MultiIndex.from_tuples(list(expected_cells), names=list(PAIR_KEYS))
        full_index = piv_s.index.union(full_index)
    else:
        full_index = piv_s.index

    # Never dropna() on paired differences: reindex to full cell grid & impute missing/crashed to worst case (0.0)
    piv_s = piv_s.reindex(full_index).fillna(0.0)
    piv_c = piv_c.reindex(full_index).fillna(0.0)

    if baseline not in piv_s.columns:
        piv_s[baseline] = 0.0
        piv_c[baseline] = 0.0

    cands = [str(c) for c in piv_s.columns if str(c) != baseline]
    raw_rows: List[Dict[str, Any]] = []
    for cand in cands:
        cand_scores = piv_s[cand].to_numpy(dtype=float)
        base_scores = piv_s[baseline].to_numpy(dtype=float)
        diff = cand_scores - base_scores

        cand_comp = (piv_c[cand].to_numpy(dtype=float) >= 0.5).astype(int)
        base_comp = (piv_c[baseline].to_numpy(dtype=float) >= 0.5).astype(int)
        b = int(((cand_comp == 1) & (base_comp == 0)).sum())
        c = int(((cand_comp == 0) & (base_comp == 1)).sum())
        mcn_p = float(stats.binomtest(b, b + c, 0.5).pvalue) if (b + c) > 0 else 1.0

        nz = diff[diff != 0.0]
        if len(nz) >= 1:
            wilc_p = float(stats.wilcoxon(nz).pvalue)
        else:
            wilc_p = 1.0

        ci_low, ci_high = bca_ci(diff, n_resamples=n_resamples, random_state=42)
        hl = hodges_lehmann(diff)
        raw_rows.append(
            {
                "variant_id": cand,
                "baseline": baseline,
                "n_pairs": int(len(diff)),
                "delta_mean": float(np.mean(diff)) if len(diff) else 0.0,
                "bca_low": float(ci_low),
                "bca_high": float(ci_high),
                "hodges_lehmann": float(hl),
                "mcnemar_b": b,
                "mcnemar_c": c,
                "mcnemar_p": mcn_p,
                "wilcoxon_p": wilc_p,
                "wins": int((diff > 0.0).sum()),
                "losses": int((diff < 0.0).sum()),
                "ties": int((diff == 0.0).sum()),
            }
        )

    m_adj = holm_adjust([r["mcnemar_p"] for r in raw_rows])
    w_adj = holm_adjust([r["wilcoxon_p"] for r in raw_rows])
    for i, r in enumerate(raw_rows):
        r["mcnemar_p_holm"] = float(m_adj[i])
        r["wilcoxon_p_holm"] = float(w_adj[i])

    return {
        "summary": summary,
        "scenario_summary": scenario_summary,
        "markdown_table": summary.to_markdown(index=False),
        "contrasts": raw_rows,
        "baseline": baseline,
    }


def format_dashboard_markdown(stats_bundle: Dict[str, Any]) -> str:
    lines: List[str] = []
    md_table = stats_bundle.get("markdown_table", "")
    if md_table:
        lines.append(md_table)
    baseline = stats_bundle.get("baseline", "V1_RULES_FSM")
    for r in stats_bundle.get("contrasts", []):
        lines.append(
            f"{r['variant_id']} vs {baseline}: "
            f"Δscore={r['delta_mean']:+.2f} 95%BCa[{r['bca_low']:+.2f},{r['bca_high']:+.2f}] "
            f"HL={r['hodges_lehmann']:+.2f} "
            f"McNemar p_holm={r['mcnemar_p_holm']:.4g} (b={r['mcnemar_b']},c={r['mcnemar_c']}) "
            f"Wilc p_holm={r['wilcoxon_p_holm']:.4g} "
            f"flips(W/L/T)={r['wins']}/{r['losses']}/{r['ties']}"
        )
    scen_df = stats_bundle.get("scenario_summary")
    if isinstance(scen_df, pd.DataFrame) and not scen_df.empty:
        lines.append("")
        lines.append("### Per-Scenario Breakdown")
        lines.append(scen_df.to_markdown(index=False))
    return "\n".join(lines)


def build_min_dashboard(
    jsonl_path: str | Path,
    baseline: str = "V1_RULES_FSM",
    expected_cells: Optional[Iterable[Tuple[str, int, str, str]]] = None,
    print_output: bool = True,
) -> Dict[str, Any]:
    bundle = compute_dashboard_stats(
        jsonl_path=jsonl_path,
        baseline=baseline,
        expected_cells=expected_cells,
    )
    rendered = format_dashboard_markdown(bundle)
    bundle["rendered"] = rendered
    if print_output and rendered:
        print(rendered)
    return bundle


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(argv) if argv is not None else sys.argv[1:]
    if not args:
        print("Usage: python -m swarm_eval.dashboard_min <episodes.jsonl> [baseline]", file=sys.stderr)
        return 2
    jsonl_path = args[0]
    baseline = args[1] if len(args) > 1 else "V1_RULES_FSM"
    build_min_dashboard(jsonl_path, baseline=baseline, print_output=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
