"""One Kedro pipeline that holds a per-key node and a collector."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return {key: load().dropna() for key, load in raw_sales.items()}


def summarize(clean_sales):
    return pd.DataFrame({"key": list(clean_sales), "total": [load()["amount"].sum() for load in clean_sales.values()]})


def register_pipelines():
    pipeline = Pipeline(
        [
            node(clean, "raw_sales", "clean_sales", name="clean"),
            node(summarize, "clean_sales", "sales_summary", name="summarize"),
        ]
    )
    return {"sales": pipeline, "__default__": pipeline}
