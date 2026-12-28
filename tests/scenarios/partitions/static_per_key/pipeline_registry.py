"""One node that cleans each partition of a static definition."""

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return raw_sales.dropna()


def register_pipelines():
    pipeline = Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])
    return {"__default__": pipeline}
