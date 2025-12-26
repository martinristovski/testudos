# Testudo Implementation Roadmap

## Quick Summary

Testudo is a multi-Python version testing harness that wraps `uv` and `just`. It automatically determines which Python versions to test based on:

1. **Currently supported Python versions** (from endoflife.date API)
2. **Package compatibility** (from `requires-python` in pyproject.toml)

## Implementation Phases

```mermaid
flowchart TB
    subgraph P1["Phase 1: Foundation ✅"]
        P1A["versions.py ✅"]
        P1B["config.py ✅"]
        P1C["pyproject.toml ✅"]
    end

    subgraph P2["Phase 2: Sequential Execution ✅"]
        P2A["executor.py ✅"]
        P2B["cli.py ✅"]
    end

    subgraph P3["Phase 3: Parallel Execution ✅"]
        P3A["ThreadPoolExecutor ✅"]
        P3B["--parallel flag ✅"]
    end

    subgraph P4["Phase 4: Justfile Integration ✅"]
        P4A["justfile.py ✅"]
        P4B["justfile.j2 template ✅"]
    end

    subgraph P5["Phase 5: Polish ✅"]
        P5A["Progress bars ✅"]
        P5B["Caching ✅"]
        P5C["Tests ✅"]
    end

    P1 --> P2 --> P3 --> P4 --> P5

    style P1 fill:#c8e6c9
    style P2 fill:#c8e6c9
    style P3 fill:#c8e6c9
    style P4 fill:#c8e6c9
    style P5 fill:#c8e6c9
```

### Phase 1: Foundation (Core) ✅ COMPLETE

**Files created:**
- ✅ `src/testudo/__init__.py` - Package init
- ✅ `src/testudo/versions.py` - Version resolution logic
- ✅ `src/testudo/config.py` - Configuration loading
- ✅ `pyproject.toml` - Package metadata

**Completed tasks:**
1. ✅ Fetch supported Python versions from `https://endoflife.date/api/python.json`
2. ✅ Parse `requires-python` from target package's pyproject.toml using `packaging.specifiers`
3. ✅ Compute intersection of supported and compatible versions
4. ✅ Define `TestudoConfig` dataclass for `[tool.testudo]` settings
5. ✅ API caching with TTL (24 hours)
6. ✅ Offline fallback to bundled versions

**Test with:**
```bash
python -c "from testudo.versions import resolve_test_versions; print(resolve_test_versions('.'))"
```

### Phase 2: Sequential Execution ✅ COMPLETE

**Files created:**
- ✅ `src/testudo/executor.py` - Test execution logic
- ✅ `src/testudo/cli.py` - CLI entry point

**Completed tasks:**
1. ✅ Implement `run_tests_sequential()` using `subprocess.run()`
2. ✅ Build basic CLI with `typer`: `testudo run`, `testudo versions`
3. ✅ Format output with `rich` tables
4. ✅ Fail-fast behavior (stop on first failure)
5. ✅ Check for `uv` availability

**Core command:**
```bash
uv run --isolated --python=3.11 pytest
```

**Test with:**
```bash
testudo run ./path/to/package
testudo versions
```

### Phase 3: Parallel Execution ✅ COMPLETE

**Files updated:**
- ✅ `src/testudo/executor.py` - Added parallel execution with ThreadPoolExecutor
- ✅ `src/testudo/cli.py` - Added parallel flags and Rich live progress display
- ✅ `tests/test_executor.py` - Added comprehensive parallel execution tests

**Completed tasks:**
1. ✅ Implement `run_tests_parallel()` using `ThreadPoolExecutor`
2. ✅ Handle output buffering (avoid interleaved output) with `capture_output=True`
3. ✅ Add `--parallel` / `-P` flag to CLI
4. ✅ Add `--jobs` / `-j` flag for concurrency limit
5. ✅ Rich live display showing real-time test progress with status indicators
6. ✅ Status callback system for progress updates (`TestStatus` enum)
7. ✅ Duration tracking for all test runs

**Test with:**
```bash
testudo run --parallel --jobs 4
testudo run -P -j 2
```

### Phase 4: Justfile Generation ✅ COMPLETE

**Files created:**
- ✅ `src/testudo/justfile.py` - Justfile generation logic
- ✅ `src/testudo/templates/justfile.j2` - Jinja2 template

**Completed tasks:**
1. ✅ Create Jinja2 template for Justfile
2. ✅ Generate per-version recipes (`test-311`, `test-312`, etc.)
3. ✅ Add `test-all` recipe with `[parallel]` attribute option
4. ✅ Implement `testudo init` command
5. ✅ Add `--force` / `-f` flag to overwrite existing Justfile
6. ✅ Add `--parallel` / `--no-parallel` flags to override config
7. ✅ Comprehensive tests for justfile generation (`tests/test_justfile.py`)

**Test with:**
```bash
testudo init
testudo init --parallel
testudo init --force
cat justfile
just test-all
just --list
```

### Phase 5: Polish ✅ COMPLETE

**Files created:**
- ✅ `tests/test_cli.py` - Comprehensive CLI tests
- ✅ `tests/test_integration.py` - Integration and end-to-end tests

**Completed tasks:**
1. ✅ Progress bars for parallel execution (ParallelProgressDisplay with Rich Live)
2. ✅ Error messages are clear and actionable
3. ✅ Add `--verbose` / `-v` flag with detailed output
4. ✅ Cache endoflife.date response (24-hour TTL already in Phase 1)
5. ✅ Handle offline mode gracefully (fallback to cache and bundled versions)
6. ✅ Write comprehensive tests:
   - CLI tests (33 tests)
   - Integration tests (20 tests)
   - Total: 129 tests covering all functionality

**Test coverage:**
```bash
# Run the full test suite
uv run pytest -v

# Results: 129 passed, 5 warnings
```

**What was completed:**
- **Progress Display**: Rich live progress display shows real-time status for parallel execution
- **Verbose Mode**: `--verbose` flag shows test commands, working directory, and detailed output
- **Comprehensive Testing**: Full test coverage including CLI, integration, unit tests
- **Error Handling**: Clear, actionable error messages throughout
- **Caching**: 24-hour TTL cache for API responses with offline fallback

---

## File Structure (Final)

```mermaid
flowchart TB
    subgraph root["testudo/"]
        pyproject["pyproject.toml"]
        readme["README.md"]
        justfile["justfile"]

        subgraph src["src/testudo/"]
            init["__init__.py"]
            cli["cli.py"]
            config["config.py"]
            versions["versions.py"]
            executor["executor.py"]
            jf["justfile.py"]

            subgraph templates["templates/"]
                j2["justfile.j2"]
            end
        end

        subgraph tests["tests/"]
            tv["test_versions.py"]
            tc["test_config.py"]
            te["test_executor.py"]
            tj["test_justfile.py"]
            tcli["test_cli.py"]
            tint["test_integration.py"]
        end

        subgraph docs["docs/"]
            arch["ARCHITECTURE.md"]
            roadmap["IMPLEMENTATION_ROADMAP.md"]
        end
    end

    cli --> config
    cli --> versions
    cli --> executor
    cli --> jf
    jf --> j2
    versions --> config

    style src fill:#e8f5e9
    style tests fill:#fff3e0
    style docs fill:#e3f2fd
```

```
testudo/
├── pyproject.toml
├── README.md
├── justfile                 # For developing testudo itself (generated)
├── src/
│   └── testudo/
│       ├── __init__.py
│       ├── cli.py           # typer CLI
│       ├── config.py        # TestudoConfig
│       ├── versions.py      # Version resolution
│       ├── executor.py      # Sequential/parallel runners
│       ├── justfile.py      # Justfile generation
│       └── templates/
│           ├── __init__.py
│           └── justfile.j2  # Jinja2 template for Justfile
├── tests/
│   ├── test_versions.py
│   ├── test_config.py
│   ├── test_executor.py
│   ├── test_justfile.py
│   ├── test_cli.py
│   └── test_integration.py
└── docs/
    ├── ARCHITECTURE.md
    ├── DESIGN_DECISIONS.md
    └── IMPLEMENTATION_ROADMAP.md
```

---

## Dependencies

```toml
[project]
name = "testudo"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = [
    "typer>=0.9.0",
    "rich>=13.0.0",
    "httpx>=0.25.0",
    "packaging>=23.0",
    "jinja2>=3.0.0",
]

[project.scripts]
testudo = "testudo.cli:app"
```

---

## Key Design Decisions

```mermaid
flowchart TD
    subgraph D1["Decision 1: Environment Isolation"]
        Q1{"How to isolate<br/>test environments?"}
        O1A["Persistent .venv-*"]
        O1B["uv run --isolated"]
        Q1 --> O1A
        Q1 --> O1B
        O1B --> C1["✓ Chosen"]
        style C1 fill:#c8e6c9
    end

    subgraph D2["Decision 2: Parallel Strategy"]
        Q2{"How to run<br/>tests in parallel?"}
        O2A["Just [parallel]"]
        O2B["ThreadPoolExecutor"]
        O2C["Both"]
        Q2 --> O2A
        Q2 --> O2B
        Q2 --> O2C
        O2C --> C2["✓ Chosen"]
        style C2 fill:#c8e6c9
    end

    subgraph D3["Decision 3: Version Source"]
        Q3{"Where to get<br/>supported versions?"}
        O3A["Hardcoded list"]
        O3B["endoflife.date API"]
        O3C["API + fallback"]
        Q3 --> O3A
        Q3 --> O3B
        Q3 --> O3C
        O3C --> C3["✓ Chosen"]
        style C3 fill:#c8e6c9
    end
```

### 1. Use `uv run --isolated` vs persistent venvs

**Chosen: `--isolated`**

Rationale:
- Simpler mental model (no leftover `.venv-*` directories)
- uv's caching makes this nearly as fast
- Avoids version conflicts between test runs

### 2. Parallel strategy: Just `[parallel]` vs Python ThreadPoolExecutor

**Chosen: Both**

- ThreadPoolExecutor for `testudo run --parallel` (better control)
- Just `[parallel]` in generated Justfile (for users who prefer just)

### 3. Version source: endoflife.date vs hardcoded list

**Chosen: endoflife.date API with fallback**

Rationale:
- Always up-to-date
- Fallback to cached/hardcoded list if offline

---

## CLI Reference

### Implemented Commands

```
testudo run [PATH] [OPTIONS]
    Run tests across multiple Python versions

    Arguments:
      PATH                 Path to the Python package (default: .)

    Options:
      -p, --python TEXT    Python version(s) to test (can repeat)
      -f, --fail-fast      Stop immediately when a test fails (default, sequential only)
      -F, --no-fail-fast   Continue running tests after failures (sequential only)
      -P, --parallel       Run tests in parallel across Python versions
      -j, --jobs INT       Maximum number of parallel jobs (default: number of versions)
      -v, --verbose        Show verbose output
      --help               Show help

testudo versions [PATH]
    Show Python versions that would be tested

    Arguments:
      PATH                 Path to the Python package (default: .)
```

### Init Command (Phase 4) ✅

```
testudo init [PATH] [OPTIONS]
    Initialize testudo for a project

    Arguments:
      PATH                     Path to the Python package (default: .)

    Options:
      -P, --parallel           Use parallel execution in generated Justfile
      --no-parallel            Use sequential execution in generated Justfile
      -f, --force              Overwrite existing Justfile
      --help                   Show help
```

---

## Testing Strategy

1. **Unit tests**: Mock httpx for API calls, use temp directories for config
2. **Integration tests**: Test against real small package
3. **Dogfooding**: Use testudo to test testudo itself

---

## Future Enhancements

- [ ] Generate GitHub Actions workflow (`testudo init --github-actions`)
- [ ] Support for tox.ini migration (`testudo migrate-from-tox`)
- [ ] Watch mode (`testudo run --watch`)
- [ ] Coverage aggregation across versions
- [ ] Pre-commit hook integration
