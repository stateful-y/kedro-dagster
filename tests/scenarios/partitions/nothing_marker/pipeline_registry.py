"""Markers that order two nodes with no data between them, in a keyed job and in a job with no key."""

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    # The second output is the marker `sales_checked`: it carries no data.
    return {key: load().dropna() for key, load in raw_sales.items()}, None


def publish(clean_sales, sales_checked):
    return {key: load() for key, load in clean_sales.items()}


def export(archive):
    return archive, None


def register_pipelines():
    sales = Pipeline([
        node(clean, "raw_sales", ["clean_sales", "sales_checked"], name="clean"),
        node(publish, ["clean_sales", "sales_checked"], "published_sales", name="publish"),
    ])
    export_pipeline = Pipeline([node(export, "archive", ["archive_copy", "archive_exported"], name="export")])
    return {"__default__": sales + export_pipeline, "sales": sales, "export": export_pipeline}
