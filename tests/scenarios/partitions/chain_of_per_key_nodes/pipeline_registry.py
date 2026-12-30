"""Two nodes that run per key, one after the other, in one run."""

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return {key: load().dropna() for key, load in raw_sales.items()}


def score(clean_sales):
    return {key: load().assign(score=lambda frame: frame["amount"] * 2) for key, load in clean_sales.items()}


def register_pipelines():
    pipeline = Pipeline([
        node(clean, "raw_sales", "clean_sales", name="clean"),
        node(score, "clean_sales", "scored_sales", name="score"),
    ])
    return {"__default__": pipeline}
