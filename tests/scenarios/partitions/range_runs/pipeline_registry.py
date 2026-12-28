"""Nodes that opt in to range runs: each call receives every key of a time window."""

# --8<-- [start:load]
import pandas as pd
from kedro.pipeline import Pipeline, node


def load_sales(raw_sales, start, end):
    # One call for the whole window: `raw_sales` holds a loader per key of the range.
    cleaned = {key: load().dropna() for key, load in raw_sales.items()}
    report = pd.DataFrame({"start": [start], "end": [end], "keys": [len(cleaned)]})
    # The third output is the marker `sales_loaded`: it carries no data.
    return cleaned, report, None


load = Pipeline([
    node(
        load_sales,
        ["raw_sales", "params:partition_start", "params:partition_end"],
        ["clean_sales", "load_report", "sales_loaded"],
        name="load_sales",
        tags=["kedro_dagster.range"],
    ),
])
# --8<-- [end:load]


# --8<-- [start:scoring]
def measure(clean_sales):
    # `sales_stats` has no catalog entry: it stays in memory, so `score` runs in the same run.
    return {key: load()["amount"].mean() for key, load in clean_sales.items()}


def score(clean_sales, sales_stats):
    return {key: load().assign(score=sales_stats[key]) for key, load in clean_sales.items()}


scoring = Pipeline([
    node(measure, "clean_sales", "sales_stats", name="measure", tags=["kedro_dagster.range"]),
    node(score, ["clean_sales", "sales_stats"], "scored_sales", name="score", tags=["kedro_dagster.range"]),
])
# --8<-- [end:scoring]


def audit(clean_sales):
    return {key: len(load()) for key, load in clean_sales.items()}


def publish_audit(clean_sales, audit_counts):
    return {key: load().assign(rows=audit_counts[key]) for key, load in clean_sales.items()}


# `publish_audit` carries no tag, so `audit` and `publish_audit` run one key per run.
audit_pipeline = Pipeline([
    node(audit, "clean_sales", "audit_counts", name="audit", tags=["kedro_dagster.range"]),
    node(publish_audit, ["clean_sales", "audit_counts"], "audited_sales", name="publish_audit"),
])


def clean_regions(raw_regions):
    return {key: load().dropna() for key, load in raw_regions.items()}


regions = Pipeline([node(clean_regions, "raw_regions", "clean_regions", name="clean_regions")])


def summarize(clean_sales):
    return pd.DataFrame({"keys": [len(clean_sales)]})


# `summarize` reads every key and runs with no key, so it cannot run over a range.
summary = Pipeline([node(summarize, "clean_sales", "sales_summary", name="summarize")])


def register_pipelines():
    return {
        "__default__": load + scoring + audit_pipeline + regions + summary,
        "load": load,
        "scoring": scoring,
        "audit": audit_pipeline,
        "regions": regions,
        "summary": summary,
    }
