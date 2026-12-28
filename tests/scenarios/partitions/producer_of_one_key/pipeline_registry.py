"""One node that writes the partition of the key it receives as a parameter."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def fetch_sales(partition_key):
    return {partition_key: pd.DataFrame({"day": [partition_key], "amount": [1.0]})}


def register_pipelines():
    pipeline = Pipeline([node(fetch_sales, "params:partition_key", "raw_sales", name="fetch_sales")])
    return {"__default__": pipeline}
