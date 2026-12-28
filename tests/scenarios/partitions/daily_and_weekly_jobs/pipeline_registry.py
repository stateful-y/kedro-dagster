"""A daily job and a weekly job: one job per group of nodes."""

import pandas as pd
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return {key: load().dropna() for key, load in raw_sales.items()}


def aggregate(clean_sales):
    week = min(clean_sales)
    return {week: pd.concat(load() for load in clean_sales.values())}


def register_pipelines():
    daily = Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])
    weekly = Pipeline([node(aggregate, "clean_sales", "weekly_sales", name="aggregate")])
    return {"__default__": daily + weekly, "daily": daily, "weekly": weekly}
