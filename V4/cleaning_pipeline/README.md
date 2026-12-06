# V4 Dataset Audit, Cleansing & Repair Pipeline

Deterministic tooling for auditing, staging micro-batch linguistic repairs, committing approved batches atomically, and reconciling `old_data_error_phrase_counts.json` with zero external API calls.

## Commands

Run from workspace root using `V4\.venv\Scripts\python.exe`:

```powershell
V4\.venv\Scripts\python.exe V4\cleaning_pipeline\clean_tool.py audit-dataset
V4\.venv\Scripts\python.exe V4\cleaning_pipeline\clean_tool.py prepare-batch --batch-size 100 --priority flagged_first
V4\.venv\Scripts\python.exe V4\cleaning_pipeline\clean_tool.py validate-microbatch --batch-id batch_001 --input-file path\to\microbatch.json
V4\.venv\Scripts\python.exe V4\cleaning_pipeline\clean_tool.py commit-batch --batch-id batch_001 --approve
V4\.venv\Scripts\python.exe V4\cleaning_pipeline\clean_tool.py reconcile-counts
V4\.venv\Scripts\python.exe V4\cleaning_pipeline\clean_tool.py status
```

## Tests

```powershell
V4\.venv\Scripts\python.exe -m unittest discover -s V4\cleaning_pipeline\tests -v
```
