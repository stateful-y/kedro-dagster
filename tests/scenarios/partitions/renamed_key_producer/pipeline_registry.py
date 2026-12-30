"""One node that writes the partition of the key it receives as the parameter `run_date`."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def fetch_sales(run_date):
    return {run_date: pd.DataFrame({"day": [run_date], "amount": [1.0]})}


def register_pipelines():
    pipeline = Pipeline([node(fetch_sales, "params:run_date", "raw_sales", name="fetch_sales")])
    return {"__default__": pipeline}
