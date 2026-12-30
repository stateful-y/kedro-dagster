"""One node that cleans the partition of the run's key."""

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return {key: load().dropna() for key, load in raw_sales.items()}


def register_pipelines():
    pipeline = Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])
    return {"__default__": pipeline}
