# Discovery generation

Select a registered frozen world and city in Tasks & Evaluation, choose Discovery
and a configured model, then start a new batch. The command-line entry point is
also available:

```sh
python -m task_module.generator --world-id YOUR_WORLD --city YOUR_CITY --types place_discovery --counts 1 --new-batch
```

Discovery fixes a character, a public starting point and a target from the
formal POIs. It compares same-type places in a local pool and selects conditions
that distinguish the target. Missing facts fail an adopted condition. The writer
turns an eligible condition set into the public task prompt.

The review page displays the selected conditions and the saved comparisons.
Approve the task, then select that batch in Test Results to run an evaluation.
MapApp searches the frozen world's formal POIs and district anchors. Route
queries can use the starting point returned by the map.
