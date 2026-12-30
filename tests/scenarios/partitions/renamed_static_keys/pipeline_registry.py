"""One node that reads a static definition whose keys have other names."""

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return {key.removeprefix("region_"): load().dropna() for key, load in raw_sales.items()}


def register_pipelines():
    pipeline = Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])
    return {"__default__": pipeline}
