"""One node that runs per week and reads the seven days of its week."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def aggregate(clean_sales):
    week = min(clean_sales)
    return {week: pd.concat(load() for load in clean_sales.values())}


def register_pipelines():
    pipeline = Pipeline([node(aggregate, "clean_sales", "weekly_sales", name="aggregate")])
    return {"__default__": pipeline}
