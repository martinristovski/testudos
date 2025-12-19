# Testudo Implementation Roadmap

## Quick Summary

Testudo is a multi-Python version testing harness that wraps `uv` and `just`. It automatically determines which Python versions to test based on:

1. **Currently supported Python versions** (from endoflife.date API)
2. **Package compatibility** (from `requires-python` in pyproject.toml)

## Implementation Phases

### Phase 1: Foundation (Core)

**Files to create:**
- `src/testudo/__init__.py` - Package init
- `src/testudo/versions.py` - Version resolution logic
- `src/testudo/config.py` - Configuration loading
- `pyproject.toml` - Package metadata

**Key tasks:**
1. Fetch supported Python versions from `https://endoflife.date/api/python.json`
2. Parse `requires-python` from target package's pyproject.toml using `packaging.specifiers`
3. Compute intersection of supported and compatible versions
4. Define `TestudoConfig` dataclass for `[tool.testudo]` settings

**Test with:**
```bash
python -c "from testudo.versions import resolve_test_versions; print(resolve_test_versions('.'))"
```

### Phase 2: Sequential Execution

**Files to create:**
- `src/testudo/executor.py` - Test execution logic
- `src/testudo/cli.py` - CLI entry point

**Key tasks:**
1. Implement `run_tests_sequential()` using `subprocess.run()`
2. Build basic CLI with `typer`: `testudo run`, `testudo versions`
3. Format output with `rich` tables

**Core command:**
```bash
uv run --isolated --python=3.11 pytest
```

**Test with:**
```bash
testudo run ./path/to/package
testudo versions
```

### Phase 3: Parallel Execution

**Update:** `src/testudo/executor.py`

**Key tasks:**
1. Implement `run_tests_parallel()` using `ThreadPoolExecutor`
2. Handle output buffering (avoid interleaved output)
3. Add `--parallel` / `-P` flag to CLI
4. Add `--jobs` / `-j` flag for concurrency limit

**Test with:**
```bash
testudo run --parallel --jobs 4
```

### Phase 4: Justfile Generation

**Files to create:**
- `src/testudo/justfile.py` - Justfile generation
- `templates/justfile.j2` - Jinja2 template

**Key tasks:**
1. Create Jinja2 template for Justfile
2. Generate per-version recipes (`test-310`, `test-311`, etc.)
3. Add `test-all` recipe with `[parallel]` attribute option
4. Implement `testudo init` command

**Test with:**
```bash
testudo init
cat justfile
just test-all
```

### Phase 5: Polish

**Key tasks:**
1. Add progress bars for parallel execution
2. Improve error messages
3. Add `--verbose` / `-v` flag
4. Cache endoflife.date response (with TTL)
5. Handle offline mode gracefully
6. Write comprehensive tests

---

## File Structure (Final)

```
testudo/
├── pyproject.toml
├── README.md
├── justfile                 # For developing testudo itself
├── src/
│   └── testudo/
│       ├── __init__.py
│       ├── cli.py           # typer CLI
│       ├── config.py        # TestudoConfig
│       ├── versions.py      # Version resolution
│       ├── executor.py      # Sequential/parallel runners
│       └── justfile.py      # Justfile generation
├── templates/
│   └── justfile.j2
├── tests/
│   ├── test_versions.py
│   ├── test_config.py
│   ├── test_executor.py
│   └── test_justfile.py
└── docs/
    ├── ARCHITECTURE.md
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

## CLI Reference (Planned)

```
testudo run [PATH] [OPTIONS]
    Run tests across multiple Python versions

    Options:
      -p, --python TEXT    Python version(s) to test (can repeat)
      -P, --parallel       Run tests in parallel
      -j, --jobs INT       Max parallel jobs
      -v, --verbose        Verbose output
      --help               Show help

testudo versions [PATH]
    Show Python versions that would be tested

testudo init [PATH] [OPTIONS]
    Initialize testudo for a project

    Options:
      --justfile / --no-justfile   Generate Justfile (default: yes)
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
