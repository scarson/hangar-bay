# ABOUTME: Reads single samples out of the process-global Prometheus registry.
# ABOUTME: Shared by tests that assert exact counter, gauge and histogram-count deltas.
from prometheus_client import REGISTRY


def metric_value(name: str, **labels: str) -> float:
    """One sample's current value; a series nothing has touched yet reads as 0."""
    value = REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else value


def label_values(name: str, label: str) -> set[str]:
    """Every value `label` has taken on any sample called `name`."""
    return {
        sample.labels[label]
        for metric in REGISTRY.collect()
        for sample in metric.samples
        if sample.name == name
    }
