# Future Enhancement Issue Descriptions

This document contains issue descriptions for planned future enhancements to testudo.

---

## Issue: Migrate to Async Execution

### Title
Migrate parallel test execution from ThreadPoolExecutor to asyncio

### Labels
- enhancement
- performance
- good first issue

### Description

#### Summary
Replace the current `ThreadPoolExecutor`-based parallel execution with `asyncio` for improved performance and better resource utilization.

#### Current Implementation
The current parallel test execution in `executor.py` uses `ThreadPoolExecutor` with synchronous `subprocess.run()`:

```python
with ThreadPoolExecutor(max_workers=workers) as executor:
    future_to_version = {
        executor.submit(run_single, version): version for version in versions
    }
```

#### Proposed Change
Migrate to `asyncio` with `asyncio.create_subprocess_exec()`:

```python
async def run_single_test_async(
    version: str,
    test_command: str,
    test_args: list[str],
    working_dir: Path | None = None,
) -> TestResult:
    cmd = _build_test_command(version, test_command, test_args, working_dir)

    start_time = time.time()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=working_dir,
    )
    stdout, stderr = await proc.communicate()
    duration = time.time() - start_time

    return TestResult(
        version=version,
        success=proc.returncode == 0,
        return_code=proc.returncode,
        output=stdout.decode() if stdout else None,
        error=stderr.decode() if stderr else None,
        duration=duration,
    )


async def run_tests_parallel_async(
    versions: list[str],
    test_command: str,
    test_args: list[str],
    working_dir: Path | None = None,
    max_concurrent: int | None = None,
) -> dict[str, TestResult]:
    semaphore = asyncio.Semaphore(max_concurrent or len(versions))

    async def run_with_semaphore(version: str) -> tuple[str, TestResult]:
        async with semaphore:
            result = await run_single_test_async(version, test_command, test_args, working_dir)
            return version, result

    tasks = [run_with_semaphore(v) for v in versions]
    results = await asyncio.gather(*tasks)
    return dict(results)
```

#### Benefits
1. **Lower memory overhead**: Async tasks are lighter than threads
2. **Better cancellation support**: `asyncio.Task.cancel()` provides clean cancellation
3. **More idiomatic**: Modern Python async patterns
4. **Better streaming**: Can stream stdout/stderr in real-time with `StreamReader`
5. **Simpler status callbacks**: Can use async iterators for progress updates

#### Migration Strategy
1. Add async variants of execution functions (keep sync for backwards compatibility)
2. Update CLI to use async execution via `asyncio.run()`
3. Optionally deprecate sync parallel execution in future version

#### Considerations
- Maintain backwards compatibility with existing sync API
- Update Rich Live display to work with async
- Consider using `anyio` for broader async runtime support

#### Acceptance Criteria
- [ ] Implement `run_single_test_async()` function
- [ ] Implement `run_tests_parallel_async()` function
- [ ] Update CLI to use async execution
- [ ] Add tests for async execution
- [ ] Benchmark performance improvement
- [ ] Update documentation

---

## Issue: Coverage Aggregation Across Python Versions

### Title
Add coverage aggregation across Python versions

### Labels
- enhancement
- feature
- help wanted

### Description

#### Summary
Add the ability to collect and aggregate test coverage data from all tested Python versions into a single combined report.

#### Motivation
When running tests across multiple Python versions, each version generates its own coverage data. Users often want to see combined coverage to understand overall test coverage regardless of Python version.

#### Proposed Implementation

##### New Configuration Options
Add new configuration options in `[tool.testudo]`:

```toml
[tool.testudo]
coverage = true                     # Enable coverage collection
coverage-combine = true             # Combine coverage from all versions
coverage-report = ["html", "xml"]   # Report formats to generate
coverage-fail-under = 80            # Fail if coverage below threshold
```

##### New CLI Options
```
testudo run --coverage              # Enable coverage collection
testudo run --coverage-report html  # Generate HTML report
testudo run --coverage-fail-under 80
testudo coverage combine            # Manually combine coverage files
testudo coverage report             # Generate combined report
```

##### Implementation Details

1. **Coverage Collection**: Modify test command to include coverage:
   ```bash
   uv run --isolated --python=3.11 coverage run -m pytest
   ```

2. **Coverage Data Storage**: Store coverage data per version:
   ```
   .testudo/
   └── coverage/
       ├── .coverage.3.11
       ├── .coverage.3.12
       └── .coverage.3.13
   ```

3. **Coverage Combination**: Use `coverage combine` to merge:
   ```python
   async def combine_coverage(coverage_files: list[Path]) -> Path:
       """Combine multiple coverage data files."""
       # Use coverage.py's combine functionality
       pass
   ```

4. **Report Generation**: Generate unified report:
   ```python
   def generate_coverage_report(
       combined_data: Path,
       formats: list[str],
   ) -> dict[str, Path]:
       """Generate coverage reports in specified formats."""
       pass
   ```

##### Example Workflow
```bash
# Run tests with coverage
$ testudo run --coverage --parallel

Testing Python versions: 3.11, 3.12, 3.13 (parallel)

Results:
┌─────────┬────────┬──────────┐
│ Version │ Status │ Duration │
├─────────┼────────┼──────────┤
│ 3.11    │ PASSED │ 4.2s     │
│ 3.12    │ PASSED │ 3.8s     │
│ 3.13    │ PASSED │ 3.9s     │
└─────────┴────────┴──────────┘

Coverage Summary:
┌─────────────────┬──────────┐
│ Metric          │ Value    │
├─────────────────┼──────────┤
│ Lines covered   │ 1,234    │
│ Lines total     │ 1,456    │
│ Coverage        │ 84.8%    │
└─────────────────┴──────────┘

Coverage report: htmlcov/index.html
```

#### New Module Structure
```
src/testudo/
├── coverage.py         # Coverage collection and combination
└── templates/
    └── coverage.j2     # Coverage report template (optional)
```

#### Dependencies
- Requires `coverage` package (optional dependency)
- Consider adding as extra: `pip install testudo[coverage]`

#### Acceptance Criteria
- [ ] Add `--coverage` flag to `testudo run`
- [ ] Collect coverage data per Python version
- [ ] Combine coverage data across versions
- [ ] Generate HTML and XML reports
- [ ] Add `--coverage-fail-under` threshold option
- [ ] Display coverage summary in terminal
- [ ] Add `testudo coverage` subcommand for manual operations
- [ ] Document coverage feature in README
- [ ] Add tests for coverage functionality
