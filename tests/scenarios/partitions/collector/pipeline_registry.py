"""One node that runs with no key and reads every stored partition."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def summarize(clean_sales):
    return pd.DataFrame({"key": list(clean_sales), "total": [load()["amount"].sum() for load in clean_sales.values()]})


def register_pipelines():
    pipeline = Pipeline([node(summarize, "clean_sales", "sales_summary", name="summarize")])
    return {"__default__": pipeline}
