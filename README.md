# HS classifier test

Sends each product in `test-data/test_products.json` to the `hscode_manager` agent, scores the returned HS code, and logs the results to MLflow.

Needs Linux (or WSL) with Python 3.10: the pyarrow wheel in `wheels/` is built for that.

## Steps

1. Set up once. This creates `.venv`, installs the wheels in `wheels/` and the rest, and creates `.env`.
   ```
   ./setup.sh
   ```
2. Edit `.env` if needed. The defaults call the dev agent once over the whole test set.
3. Run:
   ```
   source .venv/bin/activate
   python run_test.py
   ```

Results go to MLflow and to `results/`, which each run overwrites.

With `STAGE_REPORT_ENABLED=true` the run also writes `results/stage-report.html` and logs it to MLflow: for each product the agent got wrong or returned no code for, the classifier stage where the right code's branch was lost. To build it from saved results instead:
```
python stage_report.py results/classification-results-run1.csv [more runs...] [-o out.html]
```

To send a single request to the agent by hand, edit and run `request-example/request-manager.py`. It writes the response to `tmp.json`.
