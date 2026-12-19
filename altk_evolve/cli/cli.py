"""Evolve CLI for managing entities and namespaces."""

import importlib.resources
import json
import platform
import sys
import zipfile
from pathlib import Path
from typing import Annotated, Any, Optional, cast

import typer
from rich.console import Console
from rich.table import Table

from altk_evolve.cli.processing import profiles_app, processors_app, processing_app
from altk_evolve.frontend.client.evolve_client import EvolveClient
from altk_evolve.cli.retention import register_retention_commands
from altk_evolve.schema.core import Entity
from altk_evolve.schema.exceptions import (
    EvolveException,
    NamespaceAlreadyExistsException,
    NamespaceNotFoundException,
)

app = typer.Typer(help="Evolve CLI - Manage entities and namespaces")
namespaces_app = typer.Typer(help="Namespace management commands")
entities_app = typer.Typer(help="Entity management commands")
sync_app = typer.Typer(help="Sync commands")
skills_app = typer.Typer(help="Skill management commands")
viz_app = typer.Typer(help="Visualization commands")
hooks_app = typer.Typer(help="Hook seam management commands")
retention_app = typer.Typer(help="Retention policies, schedules, and execution", no_args_is_help=True)
prompts_app = typer.Typer(help="Guideline-generation prompts: list them and show their templates", no_args_is_help=True)

app.add_typer(namespaces_app, name="namespaces")
app.add_typer(entities_app, name="entities")
app.add_typer(sync_app, name="sync")
app.add_typer(skills_app, name="skills")
app.add_typer(viz_app, name="viz")
app.add_typer(hooks_app, name="hooks")
app.add_typer(retention_app, name="retention")
app.add_typer(prompts_app, name="prompts")


app.add_typer(profiles_app, name="processing-profiles")
app.add_typer(processors_app, name="processors")
app.add_typer(processing_app, name="processing")

console = Console()
err_console = Console(stderr=True)


def get_client() -> EvolveClient:
    """Get a EvolveClient instance."""
    return EvolveClient()


register_retention_commands(retention_app, lambda: get_client())


@app.callback()
def _global_options(
    local: Annotated[
        bool,
        typer.Option(
            "--local",
            help="Use one home directory: settings from <home>/config.env, data and database under <home>. "
            "Give it before the command, as `evolve --local entities list ...`. On whenever $EVOLVE_HOME is set.",
        ),
    ] = False,
    home: Annotated[
        Optional[str],
        typer.Option(
            "--home", metavar="DIR", help="The home directory for --local (default: $EVOLVE_HOME, else ~/.evolve). Implies --local."
        ),
    ] = None,
) -> None:
    # Applied by the `evolve` command (altk_evolve.launch) before this module was imported, since
    # Evolve's settings objects are built at import. Here they only show in --help, unless this app
    # was run some other way, when they can't take effect.
    import os

    from altk_evolve.local import HOME_ENV

    if (local or home) and not os.environ.get(HOME_ENV):
        err_console.print("[yellow]--local and --home take effect only through the `evolve` command.[/yellow]")


# =============================================================================
# Server
# =============================================================================


@app.command("serve")
def serve(
    transport: Annotated[str, typer.Option(help="MCP transport: stdio or sse.")] = "stdio",
    host: Annotated[str, typer.Option(help="Host for the SSE transport.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port for the SSE transport.")] = 8201,
    dashboard: Annotated[
        Optional[bool],
        typer.Option(
            "--dashboard/--no-dashboard",
            help="With stdio, also serve the web UI and REST API on 127.0.0.1:8000 (default: on; EVOLVE_DASHBOARD=false turns it off). "
            "The API has no authentication.",
        ),
    ] = None,
) -> None:
    """Run the Evolve MCP server: the same server as `evolve-mcp`, which stays for MCP client configs."""
    from altk_evolve.frontend.mcp.__main__ import main as mcp_main

    argv = ["--transport", transport, "--host", host, "--port", str(port)]
    if dashboard is not None:
        argv.append("--dashboard" if dashboard else "--no-dashboard")
    mcp_main(argv)


# =============================================================================
# Namespace Commands
# =============================================================================


@namespaces_app.command("list")
def list_namespaces(
    limit: Annotated[int, typer.Option(help="Maximum number of namespaces to list")] = 10,
):
    """List all namespaces."""
    client = get_client()
    namespaces = client.all_namespaces(limit=limit)

    if not namespaces:
        console.print("[yellow]No namespaces found.[/yellow]")
        return

    table = Table(title="Namespaces")
    table.add_column("ID", style="cyan")
    table.add_column("Entities", justify="right")
    table.add_column("Created At", style="dim")

    for ns in namespaces:
        table.add_row(
            ns.id,
            str(ns.num_entities) if ns.num_entities is not None else "-",
            ns.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        )

    console.print(table)


@namespaces_app.command("create")
def create_namespace(
    namespace_id: Annotated[str, typer.Argument(help="ID for the new namespace")],
):
    """Create a new namespace."""
    client = get_client()
    try:
        ns = client.create_namespace(namespace_id)
        console.print(f"[green]Created namespace:[/green] {ns.id}")
    except NamespaceAlreadyExistsException:
        console.print(f"[red]Namespace '{namespace_id}' already exists.[/red]")
        raise typer.Exit(1)


@namespaces_app.command("delete")
def delete_namespace(
    namespace_id: Annotated[str, typer.Argument(help="ID of the namespace to delete")],
    force: Annotated[bool, typer.Option("--force", "-f", help="Skip confirmation")] = False,
):
    """Delete a namespace and all its entities."""
    client = get_client()

    try:
        ns = client.get_namespace_details(namespace_id)
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace_id}' not found.[/red]")
        raise typer.Exit(1)

    if not force:
        entity_count = ns.num_entities or 0
        confirm = typer.confirm(f"Delete namespace '{namespace_id}' with {entity_count} entities?")
        if not confirm:
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(0)

    client.delete_namespace(namespace_id)
    console.print(f"[green]Deleted namespace:[/green] {namespace_id}")


@namespaces_app.command("info")
def namespace_info(
    namespace_id: Annotated[str, typer.Argument(help="ID of the namespace")],
):
    """Show details about a namespace."""
    client = get_client()
    try:
        ns = client.get_namespace_details(namespace_id)
        console.print(f"[bold]Namespace:[/bold] {ns.id}")
        console.print(f"[bold]Entities:[/bold] {ns.num_entities or 'unknown'}")
        console.print(f"[bold]Created:[/bold] {ns.created_at.strftime('%Y-%m-%d %H:%M:%S')}")
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace_id}' not found.[/red]")
        raise typer.Exit(1)


# =============================================================================
# Entity Commands
# =============================================================================


@entities_app.command("list")
def list_entities(
    namespace: Annotated[str, typer.Argument(help="Namespace to list entities from")],
    type_filter: Annotated[Optional[str], typer.Option("--type", "-t", help="Filter by entity type")] = None,
    limit: Annotated[int, typer.Option(help="Maximum number of entities to list")] = 100,
):
    """List all entities in a namespace."""
    client = get_client()

    try:
        filters = {"type": type_filter} if type_filter else None
        entities = client.get_all_entities(namespace, filters=filters, limit=limit)
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)

    if not entities:
        console.print("[yellow]No entities found.[/yellow]")
        return

    table = Table(title=f"Entities in '{namespace}'")
    table.add_column("ID", style="cyan", max_width=20)
    table.add_column("Type", style="magenta")
    table.add_column("Content", max_width=60)
    table.add_column("Created At", style="dim")

    for entity in entities:
        content = entity.content
        content_str = str(content)

        if len(content_str) > 60:
            content_str = content_str[:57] + "..."
        table.add_row(
            str(entity.id),
            entity.type,
            content_str,
            entity.created_at.strftime("%Y-%m-%d %H:%M"),
        )

    console.print(table)
    console.print(f"\n[dim]Total: {len(entities)} entities[/dim]")


@entities_app.command("add")
def add_entity(
    namespace: Annotated[str, typer.Argument(help="Namespace to add entity to")],
    content: Annotated[str, typer.Option("--content", "-c", help="Entity content")] = "",
    entity_type: Annotated[str, typer.Option("--type", "-t", help="Entity type")] = "guideline",
    metadata: Annotated[Optional[str], typer.Option("--metadata", "-m", help="JSON metadata")] = None,
    no_conflict_resolution: Annotated[bool, typer.Option("--no-conflict-resolution", help="Disable conflict resolution")] = False,
):
    """Add a new entity to a namespace."""
    client = get_client()

    # If no content provided, prompt for it
    if not content:
        content = typer.prompt("Entity content")

    # Parse metadata if provided
    parsed_metadata = {}
    if metadata:
        try:
            parsed_metadata = json.loads(metadata)
        except json.JSONDecodeError:
            err_console.print("[red]Invalid JSON metadata.[/red]")
            raise typer.Exit(1)
        # pydantic rejects a non-object metadata later with a raw traceback; refuse it here
        # with the same message MCP gives (mcp_server.py: "metadata must be a JSON object").
        if not isinstance(parsed_metadata, dict):
            err_console.print("[red]metadata must be a JSON object.[/red]")
            raise typer.Exit(1)
    # merged_from is consolidation's record of what a guideline absorbed, and its entries
    # skip redaction, so a caller can't set it (the REST and MCP create paths drop it too).
    if "merged_from" in parsed_metadata:
        parsed_metadata = {k: v for k, v in parsed_metadata.items() if k != "merged_from"}
        err_console.print("[yellow]Ignoring metadata.merged_from: it is managed by consolidation.[/yellow]")

    # Ensure namespace exists
    if not client.namespace_exists(namespace):
        create = typer.confirm(f"Namespace '{namespace}' doesn't exist. Create it?")
        if create:
            client.create_namespace(namespace)
            console.print(f"[green]Created namespace:[/green] {namespace}")
        else:
            raise typer.Exit(1)

    entity = Entity(
        content=content,
        type=entity_type,
        metadata=parsed_metadata,
    )

    try:
        results = client.update_entities(
            namespace,
            [entity],
            enable_conflict_resolution=not no_conflict_resolution,
        )
        if results:
            result = results[0]
            console.print(f"[green]Entity {result.event}:[/green] ID={result.id}")
        else:
            console.print("[yellow]No entity was added (possibly filtered by conflict resolution).[/yellow]")
    except EvolveException as e:
        console.print(f"[red]Error adding entity: {e}[/red]")
        raise typer.Exit(1)
    except Exception as e:
        error_msg = str(e).lower()
        if "api_key" in error_msg or "authentication" in error_msg:
            console.print("[red]Error: Conflict resolution requires an LLM API key.[/red]")
            console.print("[yellow]Either:[/yellow]")
            console.print("  1. Set OPENAI_API_KEY environment variable")
            console.print("  2. Use --no-conflict-resolution flag to skip LLM-based deduplication")
            raise typer.Exit(1)
        raise


# Fields a caller can't set: consolidation's record of what a guideline absorbed, whose
# entries skip redaction (the add command and the REST and MCP create paths drop it too).
_IMPORT_DROPPED_METADATA = ("merged_from",)


def _read_entities_file(path: Path, default_type: str) -> tuple[list[Entity], int]:
    """Entities from an export file, a {"entities": [...]} or {"guidelines": [...]} object, or a
    bare list. An entry is the content as a string, or an object with content and optional
    type and metadata. Also returns how many entries had metadata dropped.

    The whole file is checked before anything is written, so a malformed entry leaves the
    namespace untouched."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"Can't read {path}: {e}") from e
    if isinstance(data, dict):
        data = data.get("entities", data.get("guidelines"))
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a list of entities, or an object with an 'entities' or 'guidelines' list")
    entities = []
    dropped = 0
    for index, row in enumerate(data, 1):
        if isinstance(row, str):
            row = {"content": row}
        if not isinstance(row, dict) or not str(row.get("content") or "").strip():
            raise ValueError(f"{path}: entry {index} needs non-empty content")
        metadata = row.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError(f"{path}: entry {index} has metadata that is not a JSON object")
        if any(k in metadata for k in _IMPORT_DROPPED_METADATA):
            dropped += 1
            metadata = {k: v for k, v in metadata.items() if k not in _IMPORT_DROPPED_METADATA}
        entities.append(Entity(content=row["content"], type=row.get("type") or default_type, metadata=metadata))
    return entities, dropped


@entities_app.command("import")
def import_entities(
    namespace: Annotated[str, typer.Argument(help="Namespace to load the entities into")],
    file: Annotated[Path, typer.Argument(help="JSON file: an export, or a list of entities or guideline strings")],
    entity_type: Annotated[str, typer.Option("--type", "-t", help="Type for entries that don't name one")] = "guideline",
    replace: Annotated[bool, typer.Option("--replace", help="Replace the namespace's entities of the imported types with these")] = False,
    append: Annotated[bool, typer.Option("--append", help="Keep the namespace's existing entities and add these")] = False,
):
    """Load entities, such as a reviewed set of guidelines, from a JSON file.

    Entities are written as they are, without LLM conflict resolution: an import is usually a
    set someone already reviewed. Refuses a namespace that already has entities of the imported
    types unless --replace or --append is given. Creates the namespace if it doesn't exist.
    """
    if replace and append:
        err_console.print("[red]Use --replace or --append, not both.[/red]")
        raise typer.Exit(1)
    try:
        entities, dropped = _read_entities_file(file, entity_type)
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    if not entities:
        console.print("[yellow]The file has no entities.[/yellow]")
        return
    if dropped:
        err_console.print(f"[yellow]Dropped 'merged_from' from {dropped} entries: consolidation manages it, as with entities add.[/yellow]")

    client = get_client()
    try:
        if not client.namespace_exists(namespace):
            client.create_namespace(namespace)
            console.print(f"[green]Created namespace:[/green] {namespace}")
        types = sorted({e.type for e in entities})
        existing = [e for t in types for e in client.get_all_entities(namespace, filters={"type": t}, limit=100000)]
        if existing and not (replace or append):
            err_console.print(
                f"[red]'{namespace}' already has {len(existing)} {'/'.join(types)} entities; use --replace or --append.[/red]"
            )
            raise typer.Exit(1)
        # Write first and delete after, so a failed write leaves the old entities in place.
        results = client.update_entities(namespace, entities, enable_conflict_resolution=False)
        if replace:
            for entity in existing:
                client.delete_entity_by_id(namespace, entity.id)
            console.print(f"Replaced {len(existing)} entities in '{namespace}'")
    except EvolveException as e:
        err_console.print(f"[red]Error importing entities: {e}[/red]")
        raise typer.Exit(1)

    table = Table(title=f"Imported into '{namespace}'")
    table.add_column("ID", style="cyan")
    table.add_column("Event", style="green")
    table.add_column("Content", max_width=80)
    for result in results:
        content = str(result.content)
        table.add_row(str(result.id), result.event, content if len(content) <= 80 else content[:77] + "...")
    console.print(table)


@entities_app.command("export")
def export_entities(
    namespace: Annotated[str, typer.Argument(help="Namespace to export")],
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="File to write; standard output when omitted")] = None,
    type_filter: Annotated[Optional[str], typer.Option("--type", "-t", help="Only entities of this type")] = "guideline",
    limit: Annotated[int, typer.Option(help="Most entities to export")] = 100000,
):
    """Write a namespace's entities to JSON, in the format import reads."""
    client = get_client()
    try:
        filters = {"type": type_filter} if type_filter else None
        entities = client.get_all_entities(namespace, filters=filters, limit=limit)
    except NamespaceNotFoundException:
        err_console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)
    except EvolveException as e:
        err_console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    document = {
        "namespace": namespace,
        "entities": [{"id": e.id, "type": e.type, "content": e.content, "metadata": e.metadata} for e in entities],
    }
    text = json.dumps(document, indent=2, ensure_ascii=False, default=str) + "\n"
    if output is None:
        sys.stdout.write(text)
        return
    try:
        output.write_text(text)
    except OSError as e:
        err_console.print(f"[red]Can't write {output}: {e}[/red]")
        raise typer.Exit(1)
    err_console.print(f"Wrote {len(entities)} entities to {output}")


@entities_app.command("delete")
def delete_entity(
    namespace: Annotated[str, typer.Argument(help="Namespace containing the entity")],
    entity_id: Annotated[str, typer.Argument(help="ID of the entity to delete")],
):
    """Delete an entity by ID."""
    client = get_client()

    try:
        client.delete_entity_by_id(namespace, entity_id)
        console.print(f"[green]Deleted entity:[/green] {entity_id}")
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)
    except EvolveException as e:
        console.print(f"[red]Error deleting entity: {e}[/red]")
        raise typer.Exit(1)


@entities_app.command("search")
def search_entities(
    namespace: Annotated[str, typer.Argument(help="Namespace to search in")],
    query: Annotated[str, typer.Argument(help="Search query (semantic search)")],
    type_filter: Annotated[Optional[str], typer.Option("--type", "-t", help="Filter by entity type")] = None,
    limit: Annotated[int, typer.Option(help="Maximum number of results")] = 10,
):
    """Search for entities using semantic similarity."""
    client = get_client()

    try:
        filters = {"type": type_filter} if type_filter else None
        entities = client.search_entities(namespace, query=query, filters=filters, limit=limit)
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)

    if not entities:
        console.print("[yellow]No matching entities found.[/yellow]")
        return

    table = Table(title=f"Search results for '{query}'")
    table.add_column("ID", style="cyan", max_width=20)
    table.add_column("Type", style="magenta")
    table.add_column("Content", max_width=60)
    table.add_column("Created At", style="dim")

    for entity in entities:
        content = entity.content
        content_str = str(content)

        if len(content_str) > 60:
            content_str = content_str[:57] + "..."
        table.add_row(
            str(entity.id),
            entity.type,
            content_str,
            entity.created_at.strftime("%Y-%m-%d %H:%M"),
        )

    console.print(table)
    console.print(f"\n[dim]Found: {len(entities)} entities[/dim]")


@entities_app.command("show")
def show_entity(
    namespace: Annotated[str, typer.Argument(help="Namespace containing the entity")],
    entity_id: Annotated[str, typer.Argument(help="ID of the entity to show")],
):
    """Show full details of an entity."""
    client = get_client()

    try:
        # Search with a broad query and filter by ID
        entities = client.get_all_entities(namespace, limit=1000)
        entity = next((e for e in entities if str(e.id) == entity_id), None)

        if not entity:
            console.print(f"[red]Entity '{entity_id}' not found.[/red]")
            raise typer.Exit(1)

        console.print(f"[bold]ID:[/bold] {entity.id}")
        console.print(f"[bold]Type:[/bold] {entity.type}")
        console.print(f"[bold]Created:[/bold] {entity.created_at.strftime('%Y-%m-%d %H:%M:%S')}")
        console.print(f"[bold]Content:[/bold]\n{entity.content}")
        if entity.metadata:
            console.print(f"[bold]Metadata:[/bold]\n{json.dumps(entity.metadata, indent=2)}")

    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)


@entities_app.command("consolidate")
def consolidate_entities(
    namespace: Annotated[str, typer.Argument(help="Namespace to consolidate entities in")],
    threshold: Annotated[Optional[float], typer.Option("--threshold", "-t", help="Cosine similarity threshold (0-1)")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run/--no-dry-run", help="Show clusters without modifying anything")] = True,
    cluster_key: Annotated[
        Optional[str],
        typer.Option("--cluster-key", help="What to cluster on: task_description or guideline_text (default: config)"),
    ] = None,
    max_cluster_size: Annotated[
        Optional[int],
        typer.Option("--max-cluster-size", min=2, help="Split larger clusters into chunks of at most this size (default: config)"),
    ] = None,
    max_rounds: Annotated[
        Optional[int],
        typer.Option("--max-rounds", min=1, help="Re-cluster and merge up to this many times (default: config)"),
    ] = None,
):
    """Cluster similar guideline entities by task description or guideline text similarity."""
    from altk_evolve.config.evolve import evolve_config
    from altk_evolve.llm.guidelines.clustering import CLUSTERING_KEYS, ClusteringKey

    if cluster_key is not None and cluster_key not in CLUSTERING_KEYS:
        console.print(f"[red]Invalid --cluster-key '{cluster_key}'. Choose: {', '.join(CLUSTERING_KEYS)}[/red]")
        raise typer.Exit(1)

    client = get_client()

    effective_threshold = threshold if threshold is not None else evolve_config.clustering_threshold
    effective_key = cast(ClusteringKey, cluster_key or evolve_config.clustering_key)
    effective_max_size = max_cluster_size if max_cluster_size is not None else evolve_config.consolidation_max_cluster_size
    effective_rounds = max_rounds if max_rounds is not None else evolve_config.consolidation_max_rounds

    console.print(f"[bold]Clustering entities in '{namespace}'[/bold]")
    console.print(f"  Threshold: {effective_threshold}")
    console.print(f"  Cluster key: {effective_key}")
    console.print(f"  Max cluster size: {effective_max_size if effective_max_size is not None else 'unbounded'}")
    console.print(f"  Dry run: {dry_run}")
    console.print()

    try:
        clusters = client.cluster_guidelines(
            namespace, threshold=effective_threshold, key=effective_key, max_cluster_size=effective_max_size
        )
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]Clustering unavailable:[/red] {e}")
        console.print("[yellow]Configure the embedding model/backend before clustering guidelines.[/yellow]")
        raise typer.Exit(1)

    if not clusters:
        what = "guideline texts" if effective_key == "guideline_text" else "task descriptions"
        console.print(f"[yellow]No clusters found. Guidelines have dissimilar {what}.[/yellow]")
        return

    console.print(f"[green]Found {len(clusters)} cluster(s)[/green]\n")

    for i, cluster in enumerate(clusters, 1):
        table = Table(title=f"Cluster {i} ({len(cluster)} entities)")
        table.add_column("ID", style="cyan", max_width=20)
        table.add_column("Task Description", max_width=40)
        table.add_column("Content", max_width=50)

        for entity in cluster:
            task_desc = (entity.metadata or {}).get("task_description", "")
            if len(task_desc) > 40:
                task_desc = task_desc[:37] + "..."
            content_str = str(entity.content)
            if len(content_str) > 50:
                content_str = content_str[:47] + "..."
            table.add_row(str(entity.id), task_desc, content_str)

        console.print(table)
        console.print()

    total_entities = sum(len(c) for c in clusters)
    console.print(f"[dim]Total: {total_entities} entities in {len(clusters)} clusters[/dim]")

    if dry_run:
        if effective_rounds > 1:
            console.print(f"[dim]Showing round 1 only; consolidation may run up to {effective_rounds} rounds.[/dim]")
        console.print("\n[yellow]Dry run — no changes made. Use --no-dry-run to consolidate.[/yellow]")
        return

    console.print("\n[bold]Consolidating clusters...[/bold]")
    try:
        result = client.consolidate_guidelines(
            namespace,
            threshold=effective_threshold,
            key=effective_key,
            max_cluster_size=effective_max_size,
            max_rounds=effective_rounds,
        )
        console.print("[green]Consolidation complete:[/green]")
        console.print(f"  Rounds: {result.rounds}")
        console.print(f"  Clusters combined: {result.clusters_found}")
        console.print(f"  Guidelines before: {result.guidelines_before}")
        console.print(f"  Guidelines after: {result.guidelines_after}")
    except EvolveException as e:
        console.print(f"[red]Consolidation failed: {e}[/red]")
        raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]Consolidation unavailable:[/red] {e}")
        console.print("[yellow]Configure the embedding model/backend before consolidating guidelines.[/yellow]")
        raise typer.Exit(1)


@entities_app.command("select")
def select_entities(
    namespace: Annotated[str, typer.Argument(help="Namespace to select guidelines from")],
    task: Annotated[str, typer.Option("--task", "-q", help="Task instruction to retrieve guidelines for")],
    top_k: Annotated[Optional[int], typer.Option("--top-k", "-k", help="Max task-specific guidelines beyond the core")] = None,
    core_support: Annotated[Optional[int], typer.Option("--core-support", "-c", help="Support threshold for the always-on core")] = None,
):
    """Select an always-on core plus the top-k task-relevant guidelines (dosage-aware retrieval)."""
    client = get_client()

    try:
        selection = client.select_guidelines(namespace, task, top_k=top_k, core_support=core_support)
    except NamespaceNotFoundException:
        console.print(f"[red]Namespace '{namespace}' not found.[/red]")
        raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]Retrieval unavailable:[/red] {e}")
        console.print("[yellow]Configure the embedding model/backend before selecting guidelines.[/yellow]")
        raise typer.Exit(1)

    if not selection.all:
        console.print("[yellow]No guidelines found for this task.[/yellow]")
        return

    console.print(f"[bold]Core ({len(selection.core)}):[/bold]")
    for entity in selection.core:
        console.print(f"  • {entity.content}")
    console.print(f"\n[bold]Retrieved ({len(selection.retrieved)}):[/bold]")
    for entity in selection.retrieved:
        console.print(f"  • {entity.content}")
    console.print(
        f"\n[dim]Total: {len(selection.all)} guidelines ({len(selection.core)} core + {len(selection.retrieved)} retrieved)[/dim]"
    )


# =============================================================================
# Sync Commands
# =============================================================================


@sync_app.command("phoenix")
def sync_phoenix(
    phoenix_url: Annotated[Optional[str], typer.Option("--url", "-u", help="Phoenix server URL")] = None,
    namespace: Annotated[Optional[str], typer.Option("--namespace", "-n", help="Target namespace")] = None,
    project: Annotated[Optional[str], typer.Option("--project", "-p", help="Phoenix project name")] = None,
    limit: Annotated[int, typer.Option(help="Maximum number of spans to fetch")] = 100,
    include_errors: Annotated[bool, typer.Option("--include-errors", help="Include failed/error spans")] = False,
    guidelines_mode: Annotated[
        Optional[str],
        typer.Option("--guidelines-mode", help="Guideline generation mode: standard, consistency, or all"),
    ] = None,
    consistency_method: Annotated[
        Optional[str],
        typer.Option("--consistency-method", help="Consistency pipeline: fast (LLM self-judged, default) or accurate (resampling)"),
    ] = None,
    processing_profile: Annotated[Optional[str], typer.Option("--processing-profile")] = None,
    profile_revision: Annotated[Optional[int], typer.Option("--profile-revision", min=1)] = None,
):
    """Sync trajectories from Arize Phoenix and generate guidelines."""
    from altk_evolve.config.guidelines import guidelines_settings
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    if processing_profile is not None and (guidelines_mode is not None or consistency_method is not None):
        raise typer.BadParameter("Profile selection cannot be combined with guideline mode flags")
    if profile_revision is not None and processing_profile is None:
        raise typer.BadParameter("--profile-revision requires --processing-profile")

    if guidelines_mode is not None:
        if guidelines_mode not in ("standard", "consistency", "all"):
            console.print(f"[red]Invalid --guidelines-mode '{guidelines_mode}'. Choose: standard, consistency, all.[/red]")
            raise typer.Exit(1)
        guidelines_settings.guidelines_mode = guidelines_mode

    if consistency_method is not None:
        if consistency_method not in ("accurate", "fast"):
            console.print(f"[red]Invalid --consistency-method '{consistency_method}'. Choose: accurate, fast.[/red]")
            raise typer.Exit(1)
        guidelines_settings.consistency_method = consistency_method

    profile_options: dict[str, Any] = (
        {"processing_profile": processing_profile, "profile_revision": profile_revision} if processing_profile is not None else {}
    )
    try:
        syncer = PhoenixSync(
            phoenix_url=phoenix_url,
            namespace_id=namespace,
            project=project,
            **profile_options,
        )

        console.print("[bold]Syncing from Phoenix[/bold]")
        console.print(f"  URL: {syncer.phoenix_url}")
        console.print(f"  Project: {syncer.project}")
        console.print(f"  Namespace: {syncer.namespace_id}")
        console.print(f"  Limit: {limit}")
        console.print(f"  Guidelines mode: {guidelines_settings.guidelines_mode}")
        if guidelines_settings.guidelines_mode in ("consistency", "all"):
            console.print(f"  Consistency method: {guidelines_settings.consistency_method}")
        console.print()

        result = syncer.sync(limit=limit, include_errors=include_errors)

        table = Table(title="Sync Results")
        table.add_column("Metric", style="cyan")
        table.add_column("Count", justify="right")

        table.add_row("Trajectories processed", str(result.processed))
        table.add_row("Trajectories skipped (already synced)", str(result.skipped))
        table.add_row("Guidelines generated", str(result.guidelines_generated))
        table.add_row("Errors", str(len(result.errors)))

        console.print(table)

        if result.errors:
            console.print("\n[red]Errors:[/red]")
            for error in result.errors:
                console.print(f"  - {error}")

    except Exception as e:
        console.print(f"[red]Sync failed: {e}[/red]")
        raise typer.Exit(1)


# =============================================================================
# Skills Commands
# =============================================================================


@skills_app.command("package")
def package_skills(
    source: Annotated[Path, typer.Option("--source", "-s", help="Source skills directory")] = Path("plugins/evolve/skills"),
    output: Annotated[Path, typer.Option("--output", "-o", help="Output directory for .skill files")] = Path("dist"),
    clean: Annotated[bool, typer.Option("--clean", help="Remove existing .skill files before packaging")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be packaged without creating files")] = False,
):
    """Package plugin skills into .skill files for distribution."""
    # Validate source directory
    if not source.exists():
        console.print(f"[red]Source directory not found: {source}[/red]")
        raise typer.Exit(1)

    if not source.is_dir():
        console.print(f"[red]Source is not a directory: {source}[/red]")
        raise typer.Exit(1)

    # Find valid skill directories (those containing SKILL.md)
    skill_dirs: list[tuple[str, Path]] = []
    for item in sorted(source.iterdir()):
        if item.is_dir():
            skill_md = item / "SKILL.md"
            if skill_md.exists():
                skill_dirs.append((item.name, item))

    if not skill_dirs:
        console.print(f"[yellow]No skills found in {source}[/yellow]")
        console.print("[dim]Skills must contain a SKILL.md file[/dim]")
        raise typer.Exit(0)

    # Display found skills
    console.print(f"[bold]Found {len(skill_dirs)} skill(s) in {source}[/bold]\n")

    table = Table(title="Skills to Package")
    table.add_column("Skill", style="cyan")
    table.add_column("Files", justify="right")
    table.add_column("Output", style="dim")

    for skill_name, skill_path in skill_dirs:
        file_count = sum(1 for _ in skill_path.rglob("*") if _.is_file())
        output_file = output / f"{skill_name}.skill"
        table.add_row(skill_name, str(file_count), str(output_file))

    console.print(table)
    console.print()

    if dry_run:
        console.print("[yellow]Dry run - no files created[/yellow]")
        return

    # Create output directory if needed
    output.mkdir(parents=True, exist_ok=True)

    # Clean existing .skill files if requested
    if clean:
        existing_skills = list(output.glob("*.skill"))
        if existing_skills:
            console.print(f"[dim]Removing {len(existing_skills)} existing .skill file(s)...[/dim]")
            for skill_file in existing_skills:
                skill_file.unlink()

    # Package each skill
    packaged = 0
    failed = 0
    for skill_name, skill_path in skill_dirs:
        output_file = output / f"{skill_name}.skill"

        try:
            with zipfile.ZipFile(output_file, "w", zipfile.ZIP_DEFLATED) as zf:
                for file_path in skill_path.rglob("*"):
                    if file_path.is_file():
                        # Archive path includes skill name as top-level directory
                        arcname = f"{skill_name}/{file_path.relative_to(skill_path)}"
                        zf.write(file_path, arcname)

            console.print(f"[green]Packaged:[/green] {skill_name} -> {output_file}")
            packaged += 1

        except (OSError, PermissionError, zipfile.LargeZipFile, zipfile.BadZipFile, ValueError) as e:
            console.print(f"[red]Failed to package {skill_name}: {e}[/red]")
            failed += 1

    if failed == 0:
        console.print(f"\n[bold green]Successfully packaged {packaged}/{len(skill_dirs)} skill(s)[/bold green]")
    else:
        console.print(f"\n[bold yellow]Packaged {packaged}/{len(skill_dirs)} skill(s); {failed} failed[/bold yellow]")
        sys.exit(1)


# =============================================================================
# Viz Commands
# =============================================================================


@viz_app.command("serve")
def serve_viz(
    evolve_dir: Annotated[Path, typer.Option("--evolve-dir", "-d", help="Path to .evolve directory")] = Path(".evolve"),
    port: Annotated[int, typer.Option("--port", "-p", help="Port to serve on")] = 7891,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Don't open browser automatically")] = False,
):
    """Serve the Evolve Viz web interface for browsing entities and trajectories."""
    from altk_evolve.viz.server import serve

    serve(evolve_dir=evolve_dir.resolve(), port=port, open_browser=not no_browser)


# =============================================================================
# Hooks Commands
# =============================================================================


def _load_hooks_template() -> str:
    """Read the bundled default hooks config template (READI active, regex
    commented). Packaged as data so `evolve hooks init` works from an install."""
    return importlib.resources.files("altk_evolve.cli.templates").joinpath("hooks.yaml").read_text(encoding="utf-8")


def hooks_init_platform_note(system: str) -> str:
    """Platform-specific guidance printed after `evolve hooks init`.

    ``system`` is ``platform.system()`` (e.g. "Darwin", "Linux", "Windows").
    Kept as a pure function so the macOS vs non-macOS message can be unit-tested
    without spoofing the host OS.
    """
    if system == "Darwin":
        return (
            "macOS note: READI's transformer model runs on Apple-Silicon MPS, which binds to the "
            "first thread that touches it. The hook seam dispatches on a worker thread when an event "
            "loop is already running, so the model can raise 'Placeholder storage has not been "
            "allocated on MPS device!' and — because it is fail-closed (on_error: fail) — BLOCK writes. "
            "For local dev on macOS, uncomment the regex block (and comment READI), or run READI on "
            "CPU/Linux. See docs/guides/pii-redaction.md 'Known limitations'."
        )
    return "Once '[pii-semantic]' is installed, READI works out of the box (weights download on first use)."


@hooks_app.command("init")
def hooks_init(
    path: Annotated[Path, typer.Option("--path", "-p", help="Where to write the hooks config")] = Path("evolve.hooks.yaml"),
    force: Annotated[bool, typer.Option("--force", "-f", help="Overwrite an existing file")] = False,
):
    """Scaffold a default hooks config (`./evolve.hooks.yaml`).

    The scaffolded file ships the READI SEMANTIC PII plugin ACTIVE and the regex
    PII plugin commented out (both `mode: sequential`, `on_error: fail`). Evolve
    auto-discovers `./evolve.hooks.yaml`, so no further wiring is needed.
    """
    if path.exists() and not force:
        console.print(f"[red]Refusing to overwrite existing file:[/red] {path}")
        console.print("[yellow]Pass --force to overwrite.[/yellow]")
        raise typer.Exit(1)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_load_hooks_template(), encoding="utf-8")
    except OSError as e:
        console.print(f"[red]Could not write {path}: {e}[/red]")
        raise typer.Exit(1)

    console.print(f"[green]Wrote hooks config:[/green] {path}")
    console.print("[dim]Evolve auto-discovers ./evolve.hooks.yaml — no further wiring needed.[/dim]\n")
    console.print("[bold]READI semantic PII redaction is enabled by default.[/bold] Install it with:")
    # markup=False so the "[pii-semantic]" extra is not parsed as rich markup, and
    # highlight=False so rich's bracket *highlighter* does not split the extra with
    # ANSI color codes under a TTY — the extras must render literally everywhere.
    console.print("  pip install 'altk-evolve[pii-semantic]'", markup=False, highlight=False)
    console.print("[dim](the NER model downloads on first use, ~460MB for en_core_web_trf)[/dim]\n")
    console.print(hooks_init_platform_note(platform.system()), style="yellow", markup=False, highlight=False)


# =============================================================================
# Guideline Prompt Commands
# =============================================================================


def _guidelines_prompts():
    from altk_evolve.config.guideline_prompts import available_guidelines_prompts

    try:
        return available_guidelines_prompts()
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}", markup=True, highlight=False)
        raise typer.Exit(1)


@prompts_app.command("list")
def list_prompts():
    """List the guideline-generation prompts EVOLVE_GUIDELINES_PROMPT can name.

    Prompts shipped with Evolve, then those in EVOLVE_GUIDELINES_PROMPTS_DIR. The one this
    environment selects is marked with *. If it can't be used (an unknown name, or a template the
    generator would reject), says why and exits 1, before the first sync would fail on it.
    """
    from altk_evolve.config.evolve import evolve_config
    from altk_evolve.config.guideline_prompts import resolve_guidelines_prompt

    selected = evolve_config.guidelines_prompt
    try:
        resolve_guidelines_prompt(selected)
        problem = None
    except ValueError as e:
        problem = str(e)
    table = Table(title="Guideline prompts")
    table.add_column("Name", style="cyan")
    table.add_column("Source")
    table.add_column("Description", style="dim")
    for prompt in _guidelines_prompts().values():
        mark = " *" if prompt.name == selected and problem is None else ""
        table.add_row(prompt.name + mark, prompt.source, prompt.description)
    console.print(table)
    if problem is not None:
        err_console.print(f"[red]Error:[/red] EVOLVE_GUIDELINES_PROMPT={selected!r} can't be used: {problem}", markup=True, highlight=False)
        raise typer.Exit(1)


@prompts_app.command("show")
def show_prompt(name: Annotated[str, typer.Argument(help="Prompt name")]):
    """Print a prompt's template, for example to start your own from a copy of it."""
    prompt = _guidelines_prompts().get(name)
    if prompt is None:
        err_console.print(f"[red]Error:[/red] unknown prompt {name!r}. Run: evolve prompts list", markup=True, highlight=False)
        raise typer.Exit(1)
    sys.stdout.write(prompt.path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    app()
