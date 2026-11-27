# Official Plugins Guide

Eva ships four official plugins. Each is a separate package; install only what
you need.

---

## Installing

```sh
pip install eva-postgres
pip install eva-otlp
pip install eva-a2a
pip install eva-mcp
```

EE-only plugins (requires `eva-ee`):

```sh
pip install eva-agntcy
```

---

## eva-postgres

PostgreSQL storage adapter — replaces the default SQLite backend.

### Config

```python
from eva_postgres.adapter import PostgresStorageAdapter

adapter = PostgresStorageAdapter(url="postgresql://user:pass@host/dbname")
adapter.setup()        # creates tables, migrates older ones (idempotent)
adapter.save_run(run)
run = adapter.get_run("run_id")
```

The plugin uses psycopg2. A plain `postgresql://` URL is connected with it;
a URL that names a driver (`postgresql+<driver>://`) is used as given.

### Environment

No dedicated env var. Pass `url` directly, or read from `DATABASE_URL`:

```python
import os
adapter = PostgresStorageAdapter(url=os.environ["DATABASE_URL"])
```

### Tables

Single table `eva_runs` with columns: `run_id`, `dataset`, `target`,
`started_at`, `duration_ms`, `passed`, `results_json`, `skipped_json`
(nullable JSON list of the run's skip messages; rows from before it read
back as `[]`).

### Schema versions

The stored schema version is separate from the plugin release version and is
a row in table `eva_schema_versions`:

| Schema version | Change |
|----------------|--------|
| `1.0.0` | `eva_runs` without `skipped_json` |
| `1.1.0` | Adds `eva_runs.skipped_json` |

`setup()` creates missing tables, then brings an older database to the
current version; later calls do nothing. A new database is created at the
current version without a migration. Several processes calling `setup()` on
one older database apply the migration once: the others wait on a database
advisory lock, then find nothing to do.

The version check needs a connection pool of at least two connections (the
SQLAlchemy default of five is fine); with a pool of one, `setup()` raises
`StorageMigrationError`.

Eva does not back up PostgreSQL; take a backup yourself before upgrading a
production database. The migration is a single `ALTER TABLE ... ADD COLUMN`
in one transaction, so a failure leaves the table unchanged. `setup()` then
raises `StorageMigrationError` naming the database and the step, and nothing
continues on a half-migrated store; fix the cause and call `setup()` again.

### Timestamps

Run timestamps are stored and returned in UTC.

Tables created with sqlmodel 0.0.45 or newer use `timestamp with time zone`
for `started_at` and need nothing further. `setup()` creates missing tables and adds
missing columns through the schema migration above; it never changes the type
of an existing column, so a table created earlier may still have
`timestamp without time zone`. Check:

```sql
SELECT data_type FROM information_schema.columns
WHERE table_name = 'eva_runs' AND column_name = 'started_at';
```

For a `timestamp without time zone` column, the connection's session time zone
must be UTC. Otherwise values are stored as local wall-clock time and read
back as UTC, so the instant is off by the session's offset. Force UTC for the
connection with a URL option:

```python
adapter = PostgresStorageAdapter(
    url="postgresql://user:pass@host/dbname?options=-c%20timezone=UTC"
)
```

---

## eva-otlp

OTLP trace exporter — pipes Eva spans to any OTEL-compatible backend
(Jaeger, Datadog, Grafana Tempo).

### Config

```python
from eva_otlp.exporter import OtlpExporter

exporter = OtlpExporter(endpoint="http://collector:4317")
exporter.setup()   # installs global TracerProvider; call once at startup
```

### Endpoint

Pass `OtlpExporter(endpoint=...)`; no environment variable is read.
Default endpoint: `http://localhost:4317` (gRPC).

### Integration

Call `exporter.setup()` before `eva serve` starts (e.g. in a startup hook or
custom entrypoint). Eva emits spans under the `eva.*` namespace.

---

## eva-a2a

Import A2A Agent Cards as Eva contract YAML files.

### CLI

```sh
eva-a2a convert agent-card.json --output-dir ./contracts
```

- `agent-card.json`: path to A2A Agent Card JSON file.
- `--output-dir`: destination for generated YAML files (default: `contracts/`).
- One YAML file produced per skill in `card["skills"]`.
- Contract named `<agent-name>.<skill-name>`.

### Programmatic

```python
from eva_a2a.importer import import_agent_card, contracts_to_yaml

card = json.loads(Path("agent-card.json").read_text())
contracts = import_agent_card(card)
paths = contracts_to_yaml(contracts, output_dir=Path("contracts"))
```

### See Also

Full integration workflow: [A2A + MCP Integration Guide](a2a-mcp-guide.md).

---

## eva-mcp

Import MCP server manifests as Eva contract YAML files.

### CLI

```sh
eva-mcp convert mcp-manifest.json --output-dir ./contracts
```

- `mcp-manifest.json`: path to MCP server manifest JSON file.
- `--output-dir`: destination for generated YAML files (default: `contracts/`).
- One YAML file produced per tool in `manifest["tools"]`.
- Contract named `<server-name>.<tool-name>`.

### Programmatic

```python
from eva_mcp.importer import import_mcp_manifest, contracts_to_yaml

manifest = json.loads(Path("mcp-manifest.json").read_text())
contracts = import_mcp_manifest(manifest)
paths = contracts_to_yaml(contracts, output_dir=Path("contracts"))
```

### See Also

Full integration workflow: [A2A + MCP Integration Guide](a2a-mcp-guide.md).

---

## Plugin Authoring

Build custom evaluators and storage adapters as Eva plugins.

See: [Plugin Authoring Guide](plugin-authoring-guide.md).
