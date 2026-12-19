# Build diagnostic tests

Run the focused deterministic diagnostics test suite from the repository root:

```bash
python3 -m unittest discover -s tests -p "test_build_diagnostics.py" -v
```

These tests cover diagnostic metadata fields, logd failure reporting, split/chunked
logd references, and local report generation without invoking external toolchains or
network services.
