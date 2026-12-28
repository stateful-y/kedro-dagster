"""A node that runs per key and passes an output in memory to a second node."""

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    cleaned = {key: load().dropna() for key, load in raw_sales.items()}
    # `sales_stats` has no catalog entry: it stays in memory, so `score` runs in the same run.
    stats = {key: frame["amount"].mean() for key, frame in cleaned.items()}
    return cleaned, stats


def score(clean_sales, sales_stats):
    scored = {}
    for key, load in clean_sales.items():
        frame = load()
        scored[key] = frame.assign(score=frame["amount"] / sales_stats[key])
    return scored


def register_pipelines():
    pipeline = Pipeline([
        node(clean, "raw_sales", ["clean_sales", "sales_stats"], name="clean"),
        node(score, ["clean_sales", "sales_stats"], "scored_sales", name="score"),
    ])
    return {"__default__": pipeline}
