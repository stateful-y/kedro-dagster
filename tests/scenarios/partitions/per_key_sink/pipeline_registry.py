"""One node that reads the partition of the run's key and writes no dataset."""

from kedro.pipeline import Pipeline, node


def publish(clean_sales, partition_key):
    frame = clean_sales[partition_key]()
    print(f"Publishing {len(frame)} sales of {partition_key}")


def register_pipelines():
    pipeline = Pipeline([node(publish, ["clean_sales", "params:partition_key"], None, name="publish")])
    return {"__default__": pipeline}
