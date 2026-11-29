# Research notebooks

Code that compares or evaluates the production pieces but never runs in production. The
production code (`ML/src`: connectors, garden, training set, the behavior tree and its
forecaster) is imported from here, never the other way round.

| Notebook | What it does | Writes |
|---|---|---|
| `baselines.ipynb` | persistence, FAO-56 bucket and linear quantile regression scored on the training set (pinball loss, coverage, MAE); the q10 spread the forecaster uses | `data/training/<zone>/baselines_<split>.csv` |
| `season_replay.ipynb` | a simulated bed under recorded weather, watered by the behavior tree and by the threshold baseline; README metrics and a settings sweep | `data/simulation/<zone>_<start>_<end>.json` (the season animation's input) |

Both need the training set (`ML/run.sh training-set`) and the packages in `requirements.txt`:

```bash
ML/run.sh setup --notebooks   # once
ML/run.sh baselines           # run a notebook in place, outputs saved
ML/run.sh replay
ML/run.sh jupyter             # or open them in JupyterLab
```

The checks that used to be unit tests for this code (pinball loss, feature preparation) are
`assert` cells inside `baselines.ipynb`.
