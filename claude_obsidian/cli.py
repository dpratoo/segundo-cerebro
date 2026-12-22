"""Command-line interface for the portable claude-obsidian core."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .capture import (
    CaptureBudget,
    CaptureConfig,
    CaptureConflict,
    CaptureError,
    CaptureQueue,
    CaptureValidationError,
    discover_files,
    load_adapter_manifest,
    plan_external_action,
    plan_filesystem_batch,
)
from .checkpoint import checkpoint_operation
from .contracts import evaluate_capabilities, validate_contracts
from .extensions import dragonscale_bundle
from .gates import evaluate_release_gates
from .hook_adapter import emit_session_start, emit_stop_status, force_utf8_stdio
from .ledgers import LedgerValidationError, migration_bundle, strict_json_loads
from .lint_engine import lint_vault, render_markdown
from .mode_config import validate_mode_folders
from .package_validation import validate_package
from .paths import (
    VaultSelection,
    VaultSelectionError,
    assert_not_plugin_tree,
    canonical,
    assert_unaliased_directory,
    resolve_vault_root,
)
from .release import audit_artifact, build_public_artifact
from .transaction import (
    MutationLock,
    TransactionError,
    TransactionValidationError,
    _require_write_platform,
    apply_bundle,
    inspect_bundle,
    read_vault_regular,
    recover_incomplete,
    sha256_bytes,
)
from .vault_ops import VaultOperationError, build_vault_bundle, scan_vault


PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _emit(value: Any, *, pretty: bool = True) -> None:
    if isinstance(value, str):
        print(value)
        return
    print(
        json.dumps(
            value, indent=2 if pretty else None, sort_keys=True, ensure_ascii=False
        )
    )


def _approval_fields(
    vault_root: Path, operation: dict[str, Any], generated_at: str
) -> dict[str, str]:
    approval_hash = str(inspect_bundle(vault_root, operation)["approval_sha256"])
    return {
        "approved_plan_sha256": approval_hash,
        "generated_at": generated_at,
        "approval_hint": (
            "review the operation, then repeat the exact pinned command with "
            f"--approved-plan-sha256 {approval_hash} --apply"
        ),
    }


def _require_approved_plan(
    args: argparse.Namespace, vault_root: Path, operation: dict[str, Any]
) -> dict[str, Any]:
    plan = inspect_bundle(vault_root, operation)
    actual = str(plan["approval_sha256"])
    supplied = getattr(args, "approved_plan_sha256", None)
    if not supplied:
        raise TransactionValidationError(
            "PLAN_APPROVAL_REQUIRED",
            "--apply requires --approved-plan-sha256 from the reviewed dry-run",
        )
    if not hmac.compare_digest(supplied, actual):
        raise TransactionValidationError(
            "PLAN_CHANGED",
            "the regenerated transaction differs from the reviewed plan; run a new dry-run and pin its generated_at and operation_id",
        )
    return plan


def _require_approved_operation(
    args: argparse.Namespace, vault_root: Path, operation: dict[str, Any]
) -> str:
    return str(_require_approved_plan(args, vault_root, operation)["approval_sha256"])


def _add_vault_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--vault", help="Raíz explícita de la bóveda del usuario")


def _add_approval_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--approved-plan-sha256",
        metavar="SHA256",
        help="Hash canónico exacto que emitió la simulación revisada",
    )


def _selection(
    args: argparse.Namespace, *, allow_uninitialized: bool = False
) -> VaultSelection:
    return resolve_vault_root(
        args.vault,
        plugin_root=PLUGIN_ROOT,
        allow_uninitialized=allow_uninitialized,
        allow_plugin_root=False,
    )


def _plain_directory_state(path: Path) -> bool | None:
    """lstat-only: True for a plain directory, None when absent, else False."""

    try:
        assert_unaliased_directory(path)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    return True


def command_doctor(args: argparse.Namespace) -> int:
    selection = _selection(args)
    root = selection.root
    metadata = root / ".vault-meta"
    metadata_state = _plain_directory_state(metadata)
    safe_metadata = metadata_state is True
    if metadata_state is None:
        metadata_writable = os_access_writable(root)
    else:
        metadata_writable = safe_metadata and os_access_writable(metadata)
    # Every apply opens these through no-follow descriptors, so a symlinked
    # or non-directory entry fails each mutation; report it instead of "ok".
    lock_state = _plain_directory_state(metadata / "mutation.lock") if safe_metadata else None
    runtime_state_safe = metadata_state is None or (
        safe_metadata
        and _plain_directory_state(metadata / "transactions") is not False
        and lock_state is not False
    )
    checks = {
        "vault_exists": root.is_dir(),
        "obsidian_config": (root / ".obsidian").is_dir(),
        "wiki": _plain_directory_state(root / "wiki") is True,
        "raw": (root / ".raw").is_dir(),
        "meta_writable": metadata_writable,
        "runtime_state_safe": runtime_state_safe,
        "mutation_lock_held": lock_state is True,
    }
    report = {
        "schema": "claude-obsidian.doctor.v1",
        "version": __version__,
        "vault_root": str(root),
        "selection_source": selection.source,
        "legacy_layout": selection.legacy,
        "checks": checks,
        "ok": all(
            value for key, value in checks.items() if key != "mutation_lock_held"
        ),
    }
    autoingesta = _doctor_autoingesta(root) if safe_metadata else None
    if autoingesta is not None:
        report["autoingesta"] = autoingesta
    _emit(report)
    return 0 if report["ok"] else 1


def _doctor_autoingesta(root: Path) -> dict[str, Any] | None:
    """Resumen de la autoingesta; se omite en silencio si no existe la carpeta."""

    try:
        from .autoingesta import resumen_doctor

        return resumen_doctor(root)
    except Exception:
        return None


def os_access_writable(path: Path) -> bool:
    return os.access(path, os.W_OK | os.X_OK)


def command_transaction_apply(args: argparse.Namespace) -> int:
    selection = _selection(args)
    if not args.approved_plan_sha256:
        raise TransactionValidationError(
            "PLAN_APPROVAL_REQUIRED",
            "transaction apply requires --approved-plan-sha256 from transaction inspect",
        )
    result = apply_bundle(
        selection.root,
        args.bundle,
        timeout=args.timeout,
        stale_after=args.stale_after,
        approved_plan_sha256=args.approved_plan_sha256,
    )
    _emit(result)
    return 0


def command_transaction_recover(args: argparse.Namespace) -> int:
    selection = _selection(args)
    with MutationLock(
        selection.root,
        timeout=args.timeout,
        stale_after=args.stale_after,
        force_stale_lock=args.force_stale_lock,
    ) as mutation_lock:
        recovered = recover_incomplete(selection.root, mutation_lock=mutation_lock)
    _emit(
        {
            "schema": "claude-obsidian.transaction-recovery.v1",
            "recovered": recovered,
            "forced_stale_lock": bool(args.force_stale_lock),
        }
    )
    return 0


def command_transaction_inspect(args: argparse.Namespace) -> int:
    selection = _selection(args)
    _emit(inspect_bundle(selection.root, args.bundle))
    return 0


def _guarda_ejecutor_autoingesta(args: argparse.Namespace) -> None:
    """Con CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1 solo vale la aprobación por política.

    El agente sin interfaz tiene permitidos ``workflow inspect`` y ``workflow
    apply`` por prefijo. Sin esta guarda podría pedir el hash a ``workflow
    inspect`` y aprobar su propio plan con ``--approved-plan-sha256``,
    saltándose la política: los orígenes permitidos de ``content_file``, el
    solo anexar y los límites. También fija la bóveda a CLAUDE_OBSIDIAN_VAULT.
    """
    if os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR") != "1" and not _en_trabajo_del_agente():
        return
    if getattr(args, "approved_plan_sha256", None):
        raise TransactionValidationError(
            "AUTOINGESTA_POLICY_REQUIRED",
            "bajo el ejecutor de la autoingesta no se acepta --approved-plan-sha256: aplica con --policy",
        )
    accion = getattr(args, "workflow_command", None)
    if getattr(args, "command", None) != "workflow" or accion not in ("inspect", "apply"):
        return
    if getattr(args, "policy", None) is None:
        raise TransactionValidationError(
            "AUTOINGESTA_POLICY_REQUIRED",
            f"bajo el ejecutor de la autoingesta, workflow {accion} exige --policy",
        )
    esperada = os.environ.get("CLAUDE_OBSIDIAN_VAULT")
    if not esperada:
        # Falla cerrado: sin la bóveda fijada no hay con qué comparar.
        raise TransactionValidationError(
            "AUTOINGESTA_VAULT_MISMATCH",
            "bajo el ejecutor de la autoingesta falta CLAUDE_OBSIDIAN_VAULT",
        )
    # El intermediario de Windows traduce las dos; si alguna llega en forma de
    # Windows, se traduce aquí igual antes de comparar.
    from .rutas_windows import ruta_desde_windows

    fijada = canonical(ruta_desde_windows(esperada))
    vault = getattr(args, "vault", None)
    # "--vault ''" también es una ruta (la carpeta actual): se compara igual.
    if vault is not None and canonical(ruta_desde_windows(vault)) != fijada:
        raise TransactionValidationError(
            "AUTOINGESTA_VAULT_MISMATCH",
            "bajo el ejecutor de la autoingesta, --vault debe ser la bóveda de CLAUDE_OBSIDIAN_VAULT",
        )
    # La CLI usa exactamente la ruta comparada, no la que resolvería por su cuenta.
    args.vault = str(fijada)


def _en_trabajo_del_agente() -> bool:
    """True si la carpeta actual es el directorio de trabajo del agente.

    Segunda señal de la guarda por si la marca del ejecutor no llega (un
    intermediario de Windows anterior no la reenvía).
    """
    try:
        return Path.cwd().name.startswith("claude-obsidian-autoingesta-")
    except OSError:
        return False


def command_workflow_inspect(args: argparse.Namespace) -> int:
    from .workflow import freeze_bundle, inspect_workflow
    root = _selection(args).root
    if args.policy is None:
        report = inspect_workflow(root, args.bundle)
        _emit(report)
        return 0 if report['workflow_complete'] else 1
    # Ensayo sin escritura: la misma decisión que tomaría `workflow apply --policy`.
    from .autoingesta_politica import comprobar_origenes, decision_politica
    from .transaction import _load_bundle
    bundle, directory = _load_bundle(args.bundle)
    comprobar_origenes(root, bundle, directory)
    frozen = freeze_bundle(args.bundle)
    report = inspect_workflow(root, frozen)
    report['policy_decision'] = decision_politica(root, args.policy, frozen, report)
    _emit(report)
    return 0 if report['workflow_complete'] and report['policy_decision']['permitido'] else 1


def command_workflow_apply(args: argparse.Namespace) -> int:
    from .workflow import apply_workflow
    policy = getattr(args, 'policy', None)
    if not args.approved_plan_sha256 and policy is None:
        raise TransactionValidationError('PLAN_APPROVAL_REQUIRED', 'workflow apply requires --approved-plan-sha256 or --policy')
    if policy is not None:
        _emit(apply_workflow(_selection(args).root, args.bundle, policy_path=policy,
                             timeout=args.timeout, stale_after=args.stale_after))
        return 0
    _emit(apply_workflow(_selection(args).root, args.bundle,
                        approved_plan_sha256=args.approved_plan_sha256,
                        timeout=args.timeout, stale_after=args.stale_after))
    return 0


def command_capacity(args: argparse.Namespace) -> int:
    from .capacity import inspect_capacity
    report = inspect_capacity(_selection(args).root)
    _emit(report)
    return 0 if report['ok'] else 1


def command_bench(args: argparse.Namespace) -> int:
    from .retrieval_eval import EvaluationError, IndexNotReadyError, run_quality
    try:
        report = run_quality(_selection(args).root, args.queries, PLUGIN_ROOT, top_k=args.top)
    except IndexNotReadyError as exc:
        print(f'ERR RETRIEVAL_INDEX_UNAVAILABLE: {exc}', file=sys.stderr)
        return 10
    except EvaluationError as exc:
        print(f'ERR INVALID_EVALUATION: {exc}', file=sys.stderr)
        return 2
    _emit(report)
    return 0


def command_capacity_compact(args: argparse.Namespace) -> int:
    from .capacity import compaction_bundle
    root = _selection(args).root
    operation = compaction_bundle(root, operation_id=args.operation_id)
    if not operation['writes']:
        _emit({'schema': 'claude-obsidian.capacity-compaction.v1', 'status': 'noop', 'changed_paths': []})
        return 0
    if not args.apply:
        plan = inspect_bundle(root, operation)
        _emit({'schema': 'claude-obsidian.capacity-compaction.v1', 'status': 'dry-run',
               'operation': operation, 'plan': plan, 'approved_plan_sha256': plan['approval_sha256']})
        return 0
    if not args.approved_plan_sha256:
        raise TransactionValidationError('PLAN_APPROVAL_REQUIRED', 'capacity compact --apply requires the dry-run approved_plan_sha256')
    _emit(apply_bundle(root, operation, approved_plan_sha256=args.approved_plan_sha256))
    return 0


def command_hook_session_start(args: argparse.Namespace) -> int:
    return emit_session_start(plugin_root=PLUGIN_ROOT)


def command_hook_stop(args: argparse.Namespace) -> int:
    return emit_stop_status(plugin_root=PLUGIN_ROOT)


def command_hook_capture_session(args: argparse.Namespace) -> int:
    # Equivalente a la vía rápida de scripts/claude-obsidian.py: siempre 0 y sin salida.
    if (
        os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA") != "1"
        or os.environ.get("CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR") == "1"
    ):
        return 0
    from .autoingesta import capturar_desde_hook

    return capturar_desde_hook(sys.stdin, os.environ)


def _autoingesta_errores(handler: Any) -> Any:
    """Traduce ``AutoingestaError`` a ``ERR CODIGO: mensaje`` con salida 2."""

    def envoltura(args: argparse.Namespace) -> int:
        from .autoingesta import AutoingestaError

        try:
            return int(handler(args))
        except AutoingestaError as exc:
            print(f"ERR {exc.code}: {exc}", file=sys.stderr)
            return 2

    envoltura.__name__ = getattr(handler, "__name__", "autoingesta")
    return envoltura


def command_autoingesta_activar(args: argparse.Namespace) -> int:
    from .autoingesta import activar

    _require_write_platform()
    root = _selection(args).root
    _emit(
        activar(
            root,
            ejecutar_automaticamente=False if args.no_ejecutar else None,
            raices_transcripciones=args.raiz_transcripciones,
            windows=args.windows,
            proveedor=args.proveedor,
            instalar_hook=args.instalar_hook,
            agy=args.agy,
        )
    )
    return 0


def command_autoingesta_desactivar(args: argparse.Namespace) -> int:
    from .autoingesta import desactivar

    _require_write_platform()
    _emit(desactivar(_selection(args).root))
    return 0


def command_autoingesta_estado(args: argparse.Namespace) -> int:
    from .autoingesta import estado

    _emit(estado(_selection(args).root))
    return 0


def command_autoingesta_capturar(args: argparse.Namespace) -> int:
    from .autoingesta import capturar_transcripcion

    _require_write_platform()
    root = _selection(args).root
    _emit(capturar_transcripcion(root, args.transcripcion, args.session_id, args.evento, args.cwd))
    return 0


def command_autoingesta_ejecutar(args: argparse.Namespace) -> int:
    from .autoingesta import ejecutar

    _require_write_platform()
    root = _selection(args).root
    _emit(ejecutar(root, esperar=args.esperar, una_vez=args.una_vez))
    return 0


def command_autoingesta_reintentar(args: argparse.Namespace) -> int:
    from .autoingesta import reintentar

    _require_write_platform()
    _emit(reintentar(_selection(args).root, args.id))
    return 0


def command_lint(args: argparse.Namespace) -> int:
    selection = _selection(args)
    report = lint_vault(selection.root, as_of=args.as_of, exclude=args.exclude,
                        frontmatter_policy=args.frontmatter_policy)
    if args.format == "markdown":
        sys.stdout.write(render_markdown(report))
    else:
        _emit(report)
    return 1 if args.strict and report["summary"]["issues_found"] else 0


def command_contracts(args: argparse.Namespace) -> int:
    if args.check_only:
        errors = validate_contracts(PLUGIN_ROOT)
        payload = {
            "schema_version": 1,
            "valid": not errors,
            "errors": errors,
        }
        _emit(payload)
        return 0 if not errors else 2
    vault_root = None
    try:
        vault_root = _selection(args).root
    except VaultSelectionError as exc:
        implicit_absence = (
            args.vault is None
            and not os.environ.get("CLAUDE_OBSIDIAN_VAULT")
            and exc.code in {"VAULT_NOT_FOUND", "PLUGIN_ROOT_IS_NOT_VAULT"}
        )
        if not implicit_absence:
            raise
    report = evaluate_capabilities(
        PLUGIN_ROOT, vault_root=vault_root, verify=args.verify
    )
    if args.capability:
        selected = [
            item for item in report["capabilities"] if item["id"] == args.capability
        ]
        if not selected:
            report["errors"] = [
                *report["errors"],
                {
                    "code": "unknown_capability",
                    "location": "capabilities",
                    "message": f"unknown capability: {args.capability}",
                },
            ]
            report["ok"] = False
            report["valid"] = False
        report["capabilities"] = selected
    _emit(report)
    return 0 if report["ok"] else 1


def command_package_validate(args: argparse.Namespace) -> int:
    report = validate_package(PLUGIN_ROOT)
    _emit(report)
    return 0 if report["ok"] else 1


def _release_epoch(supplied: int | None) -> int:
    if supplied is not None:
        return supplied
    environment = os.environ.get("SOURCE_DATE_EPOCH")
    if environment is not None:
        try:
            return int(environment)
        except ValueError as exc:
            raise VaultOperationError("SOURCE_DATE_EPOCH must be an integer") from exc
    completed = subprocess.run(
        ["git", "-C", str(PLUGIN_ROOT), "show", "-s", "--format=%ct", "HEAD"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=10,
    )
    if completed.returncode != 0:
        raise VaultOperationError("cannot derive SOURCE_DATE_EPOCH from Git HEAD")
    try:
        return int(completed.stdout.strip())
    except ValueError as exc:
        raise VaultOperationError("Git HEAD has no valid commit timestamp") from exc


def command_release_build(args: argparse.Namespace) -> int:
    report = build_public_artifact(
        PLUGIN_ROOT,
        Path(args.output),
        _release_epoch(args.source_date_epoch),
    )
    _emit(report)
    return 0 if report["ok"] else 1


def command_release_audit(args: argparse.Namespace) -> int:
    report = audit_artifact(Path(args.artifact))
    _emit(report)
    return 0 if report["ok"] else 1


def command_release_gates(args: argparse.Namespace) -> int:
    report = evaluate_release_gates(
        PLUGIN_ROOT,
        execute=args.execute,
        selected=args.gate,
        timeout=args.timeout,
    )
    _emit(report)
    if not report["ok"]:
        return 1
    return 0 if not args.execute or report["ready"] else 1


def _capture_inputs(
    args: argparse.Namespace,
) -> tuple[Path, CaptureConfig, CaptureBudget, list[Path]]:
    root = _selection(args).root
    config = CaptureConfig.load(root, inbox=args.inbox)
    budget = CaptureBudget(
        max_items=args.max_items,
        max_total_bytes=args.max_total_bytes,
        max_file_bytes=args.max_file_bytes,
    )
    sources = [Path(value) for value in args.sources]
    if not sources:
        sources = discover_files(root, config=config, budget=budget)
    return root, config, budget, sources


def command_capture_adapters(args: argparse.Namespace) -> int:
    _emit(load_adapter_manifest())
    return 0


def command_capture_plan(args: argparse.Namespace) -> int:
    root, config, budget, sources = _capture_inputs(args)
    plans = plan_filesystem_batch(root, sources, config=config, budget=budget)
    _emit(
        {
            "schema": "claude-obsidian.capture-plan.v1",
            "status": "dry-run",
            "items": plans,
            "summary": {
                "items": len(plans),
                "would_change": sum(bool(item["would_change"]) for item in plans),
            },
        }
    )
    return 0


def command_capture_apply(args: argparse.Namespace) -> int:
    root, config, budget, sources = _capture_inputs(args)
    plans = plan_filesystem_batch(root, sources, config=config, budget=budget)
    timestamp = _timestamp_argument(args)
    writes = []
    expected_hashes: dict[str, None] = {}
    for item in plans:
        if not item["would_change"]:
            continue
        relative = item["stored_path"]
        expected_hashes[relative] = None
        writes.append(
            {
                "path": relative,
                "mode": "create",
                "content_file": str((root / item["source"]).resolve(strict=True)),
                "sha256": item["source_identity"],
            }
        )
    operation = {
        "schema": "claude-obsidian.transaction.v1",
        "operation_id": _operation_id("capture", timestamp, args.operation_id),
        "operation_type": "capture",
        "expected_hashes": expected_hashes,
        "writes": writes,
        "address_requests": [],
        "source_manifest_updates": {},
    }
    if not args.apply:
        payload = {
            "schema": "claude-obsidian.capture-plan.v1",
            "status": "dry-run" if writes else "noop",
            "items": plans,
            "operation": operation,
        }
        if writes:
            payload.update(_approval_fields(root, operation, timestamp))
        _emit(payload)
        return 0
    if writes:
        approval = _require_approved_operation(args, root, operation)
        transaction_result = apply_bundle(
            root, operation, approved_plan_sha256=approval
        )
    else:
        transaction_result = None
    results = [
        {
            "schema": "claude-obsidian.filesystem-capture.v1",
            "source_identity": item["source_identity"],
            "source": item["source"],
            "stored_path": item["stored_path"],
            "changed": bool(item["would_change"]),
            "skip_reason": item["skip_reason"],
            "metadata": item["metadata"],
        }
        for item in plans
    ]
    _emit(
        {
            "schema": "claude-obsidian.capture-result.v1",
            "status": "applied",
            "items": results,
            "transaction": transaction_result,
            "summary": {
                "items": len(results),
                "changed": sum(bool(item["changed"]) for item in results),
            },
        }
    )
    return 0


def command_capture_external_plan(args: argparse.Namespace) -> int:
    _emit(
        plan_external_action(
            args.adapter,
            args.source,
            approved_hosts=args.approved_host,
        )
    )
    return 0


def _capture_queue(args: argparse.Namespace) -> CaptureQueue:
    return CaptureQueue(
        _selection(args).root,
        timeout=args.timeout,
        stale_after=args.lock_stale_after,
        force_stale_lock=bool(getattr(args, "force_stale_lock", False)),
    )


def command_capture_queue_list(args: argparse.Namespace) -> int:
    _emit(
        {
            "schema": "claude-obsidian.capture-queue-list.v1",
            "entries": _capture_queue(args).list(state=args.state),
        }
    )
    return 0


def command_capture_queue_enqueue(args: argparse.Namespace) -> int:
    action = None
    if args.adapter != "filesystem":
        action = plan_external_action(
            args.adapter,
            args.source,
            approved_hosts=args.approved_host,
        )
    entry = _capture_queue(args).enqueue(
        args.adapter,
        args.source,
        source_sha256=args.source_sha256,
        planned_action=action,
        idempotency_key=args.idempotency_key,
    )
    _emit(entry)
    return 0


def command_capture_queue_claim(args: argparse.Namespace) -> int:
    _emit(_capture_queue(args).claim(args.item_id, worker=args.worker))
    return 0


def _json_object_argument(value: str, label: str) -> dict[str, Any]:
    try:
        decoded = strict_json_loads(value)
    except (json.JSONDecodeError, ValueError) as exc:
        raise CaptureValidationError(
            "JSON_INVALID", f"{label} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(decoded, dict):
        raise CaptureValidationError("JSON_INVALID", f"{label} must be a JSON object")
    return decoded


def command_capture_queue_complete(args: argparse.Namespace) -> int:
    result = _json_object_argument(args.result, "result")
    _emit(_capture_queue(args).complete(args.item_id, args.token, result))
    return 0


def command_capture_queue_fail(args: argparse.Namespace) -> int:
    _emit(
        _capture_queue(args).fail(
            args.item_id,
            args.token,
            args.error,
            retryable=not args.permanent,
        )
    )
    return 0


def command_capture_queue_resume(args: argparse.Namespace) -> int:
    entries = _capture_queue(args).resume(
        args.item_id,
        include_failed=not args.claimed_only,
        stale_after=args.stale_after,
        force=args.force,
    )
    _emit({"schema": "claude-obsidian.capture-queue-resume.v1", "entries": entries})
    return 0


def command_capture_queue_recover(args: argparse.Namespace) -> int:
    _emit(_capture_queue(args).recover())
    return 0


MODE_NAMES = ("generic", "lyt", "para", "zettelkasten")
ZETTEL_ID_FORMAT = "YYYYMMDDHHMMSSffffff-UUID4HEX"
DEFAULT_MODE_CONFIG: dict[str, Any] = {
    "schema_version": 1,
    "mode": "generic",
    "configured_at": None,
    "config": {
        "lyt": {"moc_folder": "wiki/mocs/", "notes_folder": "wiki/notes/"},
        "para": {
            "projects_folder": "wiki/projects/",
            "areas_folder": "wiki/areas/",
            "resources_folder": "wiki/resources/",
            "archives_folder": "wiki/archives/",
        },
        "zettelkasten": {
            "id_format": ZETTEL_ID_FORMAT,
            "no_folders": True,
            "root_folder": "wiki/",
        },
        "generic": {
            "sources_folder": "wiki/sources/",
            "entities_folder": "wiki/entities/",
            "concepts_folder": "wiki/concepts/",
            "sessions_folder": "wiki/sessions/",
            "questions_folder": "wiki/questions/",
        },
    },
}


def _load_mode_document(root: Path) -> tuple[dict[str, Any], str | None]:
    raw = read_vault_regular(root, ".vault-meta/mode.json", limit=1024 * 1024)
    if raw is None:
        return json.loads(json.dumps(DEFAULT_MODE_CONFIG)), None
    try:
        value = strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise VaultOperationError(f"cannot read existing mode config: {exc}") from exc
    digest = sha256_bytes(raw)
    if not isinstance(value, dict) or value.get("mode") not in MODE_NAMES:
        raise VaultOperationError(
            "existing mode config is invalid; repair it before changing mode"
        )
    merged = json.loads(json.dumps(DEFAULT_MODE_CONFIG))
    for key, item in value.items():
        if key != "config":
            merged[key] = item
    supplied_config = value.get("config", {})
    if not isinstance(supplied_config, dict):
        raise VaultOperationError("existing mode config has no configuration object")
    for mode_name, settings in supplied_config.items():
        if isinstance(settings, dict) and isinstance(
            merged["config"].get(mode_name), dict
        ):
            merged["config"][mode_name].update(settings)
        else:
            merged["config"][mode_name] = settings
    zettel = merged["config"].get("zettelkasten")
    if not isinstance(zettel, dict):
        raise VaultOperationError("existing Zettelkasten mode configuration is invalid")
    # Normalize the formerly descriptive legacy field to the one allocator
    # format the compatibility router actually implements. Reads stay
    # non-mutating; a reviewed mode-set transaction persists the upgrade.
    zettel["id_format"] = ZETTEL_ID_FORMAT
    try:
        validate_mode_folders(merged)
    except ValueError as exc:
        raise VaultOperationError(
            f"existing mode configuration is unsafe: {exc}"
        ) from exc
    return merged, digest


def command_mode_get(args: argparse.Namespace) -> int:
    root = _selection(args).root
    document, _ = _load_mode_document(root)
    _emit(document)
    return 0


def command_mode_set(args: argparse.Namespace) -> int:
    root = _selection(args).root
    document, expected = _load_mode_document(root)
    timestamp = _timestamp_argument(args)
    document["schema_version"] = 1
    document["mode"] = args.mode
    document["configured_at"] = timestamp
    content = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    operation = {
        "schema": "claude-obsidian.transaction.v1",
        "operation_id": _operation_id("mode", timestamp, args.operation_id),
        "operation_type": "configuration",
        "expected_hashes": {".vault-meta/mode.json": expected},
        "writes": [
            {
                "path": ".vault-meta/mode.json",
                "mode": "create" if expected is None else "replace",
                "content": content,
                "sha256": sha256_bytes(content.encode("utf-8")),
            }
        ],
        "address_requests": [],
        "source_manifest_updates": {},
    }
    plan = inspect_bundle(root, operation)
    if not args.apply:
        _emit(
            {
                "schema": "claude-obsidian.mode-plan.v1",
                "status": "dry-run",
                "mode": args.mode,
                "plan": plan,
                "operation": operation,
                **_approval_fields(root, operation, timestamp),
            }
        )
        return 0
    approval = _require_approved_operation(args, root, operation)
    _emit(apply_bundle(root, operation, approved_plan_sha256=approval))
    return 0


def command_extension_dragonscale(args: argparse.Namespace) -> int:
    root = _selection(args).root
    timestamp = _timestamp_argument(args)
    operation = dragonscale_bundle(
        root,
        operation_id=_operation_id("dragonscale", timestamp, args.operation_id),
        generated_at=timestamp,
    )
    if args.check:
        missing = [write["path"] for write in operation["writes"]]
        _emit(
            {
                "schema": "claude-obsidian.extension-check.v1",
                "extension": "dragonscale",
                "status": "ready" if not missing else "incomplete",
                "ready": not missing,
                "missing_paths": missing,
            }
        )
        return 0 if not missing else 1
    if not operation["writes"]:
        _emit(
            {
                "schema": "claude-obsidian.extension-plan.v1",
                "extension": "dragonscale",
                "status": "noop",
                "changed_paths": [],
            }
        )
        return 0
    plan = inspect_bundle(root, operation)
    if not args.apply:
        _emit(
            {
                "schema": "claude-obsidian.extension-plan.v1",
                "extension": "dragonscale",
                "status": "dry-run",
                "plan": plan,
                "operation": operation,
                **_approval_fields(root, operation, timestamp),
            }
        )
        return 0
    approval = _require_approved_operation(args, root, operation)
    _emit(apply_bundle(root, operation, approved_plan_sha256=approval))
    return 0


def _add_capture_budget_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--inbox")
    parser.add_argument("--max-items", type=int, default=100)
    parser.add_argument("--max-total-bytes", type=int, default=256 * 1024 * 1024)
    parser.add_argument("--max-file-bytes", type=int, default=64 * 1024 * 1024)


def _add_capture_queue_arguments(parser: argparse.ArgumentParser) -> None:
    _add_vault_argument(parser)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--lock-stale-after", type=float, default=3600.0)


def command_migrate(args: argparse.Namespace) -> int:
    selection = _selection(args)
    generated_at = args.generated_at or datetime.now(timezone.utc).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")
    operation_id = args.operation_id or (
        "migration-" + generated_at.replace(":", "").replace("-", "").replace("+", "")
    )
    operation = migration_bundle(
        selection.root,
        operation_id=operation_id,
        generated_at=generated_at,
    )
    if not operation["writes"]:
        _emit(
            {
                "schema": "claude-obsidian.migration-plan.v1",
                "status": "noop",
                "vault_layout": "v1",
                "changed_paths": [],
            }
        )
        return 0
    if not args.apply:
        _emit(
            {
                "schema": "claude-obsidian.migration-plan.v1",
                "status": "dry-run",
                "operation": operation,
                "changed_paths": [write["path"] for write in operation["writes"]],
                **_approval_fields(selection.root, operation, generated_at),
            }
        )
        return 0
    approval = _require_approved_operation(args, selection.root, operation)
    result = apply_bundle(selection.root, operation, approved_plan_sha256=approval)
    _emit(result)
    return 0


def _timestamp_argument(args: argparse.Namespace) -> str:
    return args.generated_at or datetime.now(timezone.utc).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")


def _operation_id(prefix: str, timestamp: str, supplied: str | None) -> str:
    return supplied or (
        prefix + "-" + timestamp.replace(":", "").replace("-", "").replace("+", "")
    )


def command_init(args: argparse.Namespace) -> int:
    destination = Path(args.path).expanduser().resolve(strict=False)
    assert_not_plugin_tree(destination, PLUGIN_ROOT)
    generated_at = _timestamp_argument(args)
    operation = build_vault_bundle(
        destination,
        operation_id=_operation_id("init", generated_at, args.operation_id),
        operation_type="setup",
        generated_at=generated_at,
        adopt=False,
        force=args.force,
    )
    scan = scan_vault(destination)
    if not operation["writes"]:
        _emit(
            {
                "schema": "claude-obsidian.initialization-plan.v1",
                "status": "noop",
                "scan": scan,
                "changed_paths": [],
            }
        )
        return 0
    if not args.apply:
        _emit(
            {
                "schema": "claude-obsidian.initialization-plan.v1",
                "status": "dry-run",
                "scan": scan,
                "changed_paths": [write["path"] for write in operation["writes"]],
                "operation": operation,
                **_approval_fields(destination, operation, generated_at),
            }
        )
        return 0
    # Refuse unsupported write platforms before creating the destination
    # directory: a failed Init root is never path-deleted (see below), so the
    # check must precede the mkdir rather than surface later in apply_bundle.
    _require_write_platform()
    reviewed_plan = _require_approved_plan(args, destination, operation)
    approval = str(reviewed_plan["approval_sha256"])
    created = False
    reviewed_identity = reviewed_plan["vault_identity"]
    reviewed_absent = reviewed_identity.get("state") == "absent"
    if reviewed_absent:
        if destination.exists():
            raise TransactionValidationError(
                "PLAN_CHANGED",
                "the reviewed absent initialization root now exists",
            )
        try:
            destination.mkdir(parents=False)
        except FileExistsError as exc:
            raise TransactionValidationError(
                "PLAN_CHANGED",
                "the reviewed absent initialization root appeared before creation",
            ) from exc
        created = True
    elif not destination.is_dir():
        raise TransactionValidationError(
            "PLAN_CHANGED", "the reviewed initialization vault no longer exists"
        )
    # Never path-delete a failed Init root: a concurrent namespace replacement
    # could make cleanup remove someone else's empty directory. The transaction
    # itself rolls back content; an empty created root may remain for inspection.
    if created:
        current_identity = inspect_bundle(destination, operation)["vault_identity"]
        result = apply_bundle(
            destination,
            operation,
            approved_plan_sha256=approval,
            reviewed_vault_identity=reviewed_identity,
            expected_current_vault_identity=current_identity,
        )
    else:
        result = apply_bundle(
            destination,
            operation,
            approved_plan_sha256=approval,
        )
    _emit(result)
    return 0


def command_adopt(args: argparse.Namespace) -> int:
    destination = Path(args.path).expanduser().resolve(strict=True)
    assert_not_plugin_tree(destination, PLUGIN_ROOT)
    if not destination.is_dir():
        raise VaultOperationError(f"not a directory: {destination}")
    generated_at = _timestamp_argument(args)
    operation = build_vault_bundle(
        destination,
        operation_id=_operation_id("adopt", generated_at, args.operation_id),
        operation_type="migration",
        generated_at=generated_at,
        adopt=True,
        force=args.force,
    )
    if not operation["writes"]:
        _emit(
            {
                "schema": "claude-obsidian.adoption-plan.v1",
                "status": "noop",
                "scan": scan_vault(destination),
                "changed_paths": [],
            }
        )
        return 0
    if not args.apply:
        _emit(
            {
                "schema": "claude-obsidian.adoption-plan.v1",
                "status": "dry-run",
                "scan": scan_vault(destination),
                "changed_paths": [write["path"] for write in operation["writes"]],
                "operation": operation,
                **_approval_fields(destination, operation, generated_at),
            }
        )
        return 0
    approval = _require_approved_operation(args, destination, operation)
    result = apply_bundle(destination, operation, approved_plan_sha256=approval)
    _emit(result)
    return 0


def command_checkpoint(args: argparse.Namespace) -> int:
    selection = _selection(args)
    result = checkpoint_operation(
        selection.root,
        args.operation_id,
        message=args.message,
        include_raw=args.include_raw,
        run_lint=not args.skip_lint,
        as_of=args.as_of,
    )
    _emit(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claude-obsidian")
    parser.add_argument("--version", action="version", version=__version__)
    subcommands = parser.add_subparsers(dest="command", required=True)

    doctor = subcommands.add_parser(
        "doctor", help="Inspecciona la selección de la bóveda y si el núcleo está listo"
    )
    _add_vault_argument(doctor)
    doctor.set_defaults(handler=command_doctor)

    transaction = subcommands.add_parser(
        "transaction", help="Aplica o recupera transacciones de la bóveda"
    )
    transaction_commands = transaction.add_subparsers(
        dest="transaction_command", required=True
    )
    apply_command = transaction_commands.add_parser(
        "apply", help="Aplica un paquete de transacción versionado"
    )
    _add_vault_argument(apply_command)
    apply_command.add_argument("bundle", type=Path)
    apply_command.add_argument("--timeout", type=float, default=10.0)
    apply_command.add_argument("--stale-after", type=float, default=3600.0)
    _add_approval_argument(apply_command)
    apply_command.set_defaults(handler=command_transaction_apply)

    recover = transaction_commands.add_parser(
        "recover", help="Revierte las operaciones interrumpidas"
    )
    _add_vault_argument(recover)
    recover.add_argument("--timeout", type=float, default=10.0)
    recover.add_argument("--stale-after", type=float, default=3600.0)
    recover.add_argument(
        "--force-stale-lock",
        action="store_true",
        help=(
            "Elimina un bloqueo antiguo y omite --stale-after solo si se "
            "confirma en este host que el PID del propietario registrado ya no "
            "está activo; si el propietario sigue activo en este host, no se "
            "puede resolver o está en otro host, aun así hay que esperar a que "
            "transcurra --stale-after. Usa esta opción solo después de confirmar "
            "que no hay ningún proceso de escritura activo"
        ),
    )
    recover.set_defaults(handler=command_transaction_recover)
    inspect = transaction_commands.add_parser(
        "inspect", help="Valida un paquete sin escribir nada"
    )
    _add_vault_argument(inspect)
    inspect.add_argument("bundle", type=Path)
    inspect.set_defaults(handler=command_transaction_inspect)

    workflow = subcommands.add_parser('workflow', help='Inspecciona si un flujo de trabajo con nombre está completo o aplica su transacción revisada')
    workflows = workflow.add_subparsers(dest='workflow_command', required=True)
    for verb, handler in [('inspect', command_workflow_inspect), ('apply', command_workflow_apply)]:
        command = workflows.add_parser(verb)
        _add_vault_argument(command)
        command.add_argument('bundle', type=Path)
        if verb == 'apply':
            command.add_argument('--timeout', type=float, default=10.0)
            command.add_argument('--stale-after', type=float, default=3600.0)
            approval = command.add_mutually_exclusive_group()
            _add_approval_argument(approval)
            approval.add_argument('--policy', type=Path, metavar='RUTA',
                                  help='Política de autoingesta (politica.json) que aprueba el plan en lugar del hash revisado')
        else:
            command.add_argument('--policy', type=Path, metavar='RUTA',
                                 help='Añade policy_decision al informe sin escribir nada')
        command.set_defaults(handler=handler)

    capacity = subcommands.add_parser('capacity', help='Inspecciona la capacidad de los registros canónicos o muestra una vista previa de la compactación de formato sin pérdida')
    _add_vault_argument(capacity)
    capacity.set_defaults(handler=command_capacity)
    capacity_commands = capacity.add_subparsers(dest='capacity_command')
    compact = capacity_commands.add_parser('compact')
    _add_vault_argument(compact)
    for action in compact._actions:
        if action.dest == 'vault':
            action.default = argparse.SUPPRESS
    compact.add_argument('--operation-id', required=True)
    compact.add_argument('--apply', action='store_true')
    _add_approval_argument(compact)
    compact.set_defaults(handler=command_capacity_compact)

    bench = subcommands.add_parser('bench', help='Mide sin conexión la búsqueda preconstruida, sin modificar ninguna bóveda')
    _add_vault_argument(bench)
    bench.add_argument('--queries', type=Path, required=True)
    bench.add_argument('--top', type=int, default=10)
    bench.set_defaults(handler=command_bench)

    hook = subcommands.add_parser("hook", help="Adaptador del ciclo de vida del host")
    hook_commands = hook.add_subparsers(dest="hook_command", required=True)
    session_start = hook_commands.add_parser("session-start")
    session_start.set_defaults(handler=command_hook_session_start)
    stop = hook_commands.add_parser("stop")
    stop.set_defaults(handler=command_hook_stop)
    capture_session = hook_commands.add_parser("capture-session")
    capture_session.set_defaults(handler=command_hook_capture_session)

    autoingesta = subcommands.add_parser(
        "autoingesta", help="Captura e ingesta automática de conversaciones de Claude Code o Antigravity (doble consentimiento)"
    )
    autoingesta_commands = autoingesta.add_subparsers(dest="autoingesta_command", required=True)
    auto_activar = autoingesta_commands.add_parser(
        "activar", help="Crea config.json y politica.json (sin sobrescribirlos) y habilita la bóveda"
    )
    _add_vault_argument(auto_activar)
    auto_activar.add_argument(
        "--no-ejecutar", action="store_true",
        help="Solo captura: no lanza el ejecutor al terminar cada sesión",
    )
    auto_activar.add_argument(
        "--raiz-transcripciones", action="append", default=[], metavar="RUTA",
        help="Añade una raíz de transcripciones a transcript_roots (repetible; acepta rutas de Windows en WSL)",
    )
    auto_activar.add_argument("--windows", action="store_true", help="Prepara el agente de Windows desde WSL")
    auto_activar.add_argument("--proveedor", choices=("claude-code", "antigravity"), default="claude-code")
    auto_activar.add_argument("--agy", help="Ruta absoluta de agy.exe para Antigravity en Windows")
    auto_activar.add_argument("--instalar-hook", action="store_true",
                              help="Añade el hook global Stop de Antigravity para esta bóveda de Windows")
    auto_activar.set_defaults(handler=_autoingesta_errores(command_autoingesta_activar))
    auto_desactivar = autoingesta_commands.add_parser("desactivar", help="Pone enabled en false")
    _add_vault_argument(auto_desactivar)
    auto_desactivar.set_defaults(handler=_autoingesta_errores(command_autoingesta_desactivar))
    auto_estado = autoingesta_commands.add_parser(
        "estado", help="Muestra conteos por estado, el último error, el ejecutor y la política"
    )
    _add_vault_argument(auto_estado)
    auto_estado.set_defaults(handler=_autoingesta_errores(command_autoingesta_estado))
    auto_capturar = autoingesta_commands.add_parser(
        "capturar", help="Captura a mano una transcripción, por el mismo camino que el hook"
    )
    _add_vault_argument(auto_capturar)
    auto_capturar.add_argument("--transcripcion", required=True, type=Path, metavar="RUTA")
    auto_capturar.add_argument("--session-id", metavar="ID")
    auto_capturar.add_argument("--evento", default="manual", choices=["manual", "SessionEnd", "PreCompact"])
    auto_capturar.add_argument("--cwd", metavar="RUTA", help="Directorio de trabajo de la sesión")
    auto_capturar.set_defaults(handler=_autoingesta_errores(command_autoingesta_capturar))
    auto_ejecutar = autoingesta_commands.add_parser(
        "ejecutar", help="Ingiere los elementos pendientes con el agente sin interfaz"
    )
    _add_vault_argument(auto_ejecutar)
    auto_ejecutar.add_argument("--esperar", type=float, default=0.0, metavar="N")
    auto_ejecutar.add_argument("--una-vez", action="store_true", help="Procesa un solo lote")
    auto_ejecutar.set_defaults(handler=_autoingesta_errores(command_autoingesta_ejecutar))
    auto_reintentar = autoingesta_commands.add_parser(
        "reintentar", help="Devuelve elementos de fallido/ o revision/ a pendiente/"
    )
    _add_vault_argument(auto_reintentar)
    auto_reintentar.add_argument("id", nargs="?", help="Identificador del elemento (24 hex)")
    auto_reintentar.set_defaults(handler=_autoingesta_errores(command_autoingesta_reintentar))

    lint = subcommands.add_parser(
        "lint", help="Inspecciona de forma determinista una bóveda de Obsidian"
    )
    _add_vault_argument(lint)
    lint.add_argument("--format", choices=("json", "markdown"), default="json")
    lint.add_argument("--as-of", help="Fecha ISO YYYY-MM-DD para evaluar la vigencia de la procedencia")
    lint.add_argument('--frontmatter-policy', choices=('presence', 'generated'), default=None,
                      help='Las comprobaciones de valores de páginas generadas se activan solo si las pides; por defecto se usa la configuración de lint de la bóveda')
    lint.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help=(
            "Excluye las rutas que coinciden con GLOB (relativas a la raíz "
            "resuelta de la bóveda; '*' también coincide con '/'); se puede repetir"
        ),
    )
    lint.add_argument(
        "--strict", action="store_true", help="Termina con código 1 si hay hallazgos"
    )
    lint.set_defaults(handler=command_lint)

    contracts = subcommands.add_parser(
        "contracts", help="Valida los contratos de capacidades y del producto"
    )
    _add_vault_argument(contracts)
    contracts.add_argument("--verify", action="store_true")
    contracts.add_argument("--check-only", action="store_true")
    contracts.add_argument("--capability")
    contracts.set_defaults(handler=command_contracts)

    package = subcommands.add_parser(
        "package", help="Valida los metadatos del paquete distribuible"
    )
    package_commands = package.add_subparsers(dest="package_command", required=True)
    package_validate = package_commands.add_parser(
        "validate", help="Valida la coherencia de las skills, los hooks y el manifiesto"
    )
    package_validate.set_defaults(handler=command_package_validate)

    release = subcommands.add_parser(
        "release",
        help="Construye o audita un artefacto público determinista sin publicarlo",
    )
    release_commands = release.add_subparsers(dest="release_command", required=True)
    release_build = release_commands.add_parser(
        "build", help="Construye un ZIP y audita el resultado"
    )
    release_build.add_argument("--output", required=True)
    release_build.add_argument("--source-date-epoch", type=int)
    release_build.set_defaults(handler=command_release_build)
    release_audit = release_commands.add_parser(
        "audit", help="Audita un ZIP sin extraerlo"
    )
    release_audit.add_argument("artifact")
    release_audit.set_defaults(handler=command_release_audit)
    release_gates = release_commands.add_parser(
        "gates", help="Planifica o ejecuta los controles de publicación declarados, sin publicar"
    )
    release_gates.add_argument("--execute", action="store_true")
    release_gates.add_argument("--gate", action="append", default=[])
    release_gates.add_argument("--timeout", type=int, default=300)
    release_gates.set_defaults(handler=command_release_gates)

    capture = subcommands.add_parser(
        "capture", help="Planifica y ejecuta la captura de fuentes, sin conexión por defecto"
    )
    capture_commands = capture.add_subparsers(dest="capture_command", required=True)
    capture_adapters = capture_commands.add_parser(
        "adapters", help="Muestra con honestidad la madurez de los adaptadores"
    )
    capture_adapters.set_defaults(handler=command_capture_adapters)
    capture_plan = capture_commands.add_parser(
        "plan", help="Verifica de antemano una captura local sin escribir nada"
    )
    _add_vault_argument(capture_plan)
    _add_capture_budget_arguments(capture_plan)
    capture_plan.add_argument("sources", nargs="*")
    capture_plan.set_defaults(handler=command_capture_plan)
    capture_apply = capture_commands.add_parser(
        "apply", help="Copia fuentes locales al almacenamiento raw inmutable"
    )
    _add_vault_argument(capture_apply)
    _add_capture_budget_arguments(capture_apply)
    capture_apply.add_argument(
        "--apply", action="store_true", help="Realiza las copias; por defecto es una simulación"
    )
    capture_apply.add_argument("--operation-id")
    capture_apply.add_argument("--generated-at")
    _add_approval_argument(capture_apply)
    capture_apply.add_argument("sources", nargs="*")
    capture_apply.set_defaults(handler=command_capture_apply)
    capture_external = capture_commands.add_parser(
        "external-plan", help="Crea un plan inerte de adaptador externo, sujeto a consentimiento"
    )
    capture_external.add_argument(
        "adapter", choices=("url", "image", "pdf", "youtube", "epub", "ocr")
    )
    capture_external.add_argument("source")
    capture_external.add_argument("--approved-host", action="append", default=[])
    capture_external.set_defaults(handler=command_capture_external_plan)

    capture_queue = capture_commands.add_parser(
        "queue", help="Opera la cola de captura persistente"
    )
    queue_commands = capture_queue.add_subparsers(dest="queue_command", required=True)
    queue_list = queue_commands.add_parser("list")
    _add_capture_queue_arguments(queue_list)
    queue_list.add_argument(
        "--state", choices=("queued", "claimed", "completed", "failed")
    )
    queue_list.set_defaults(handler=command_capture_queue_list)
    queue_enqueue = queue_commands.add_parser("enqueue")
    _add_capture_queue_arguments(queue_enqueue)
    queue_enqueue.add_argument(
        "adapter",
        choices=("filesystem", "url", "image", "pdf", "youtube", "epub", "ocr"),
    )
    queue_enqueue.add_argument("source")
    queue_enqueue.add_argument("--source-sha256")
    queue_enqueue.add_argument("--idempotency-key")
    queue_enqueue.add_argument("--approved-host", action="append", default=[])
    queue_enqueue.set_defaults(handler=command_capture_queue_enqueue)
    queue_claim = queue_commands.add_parser("claim")
    _add_capture_queue_arguments(queue_claim)
    queue_claim.add_argument("item_id", nargs="?")
    queue_claim.add_argument("--worker")
    queue_claim.set_defaults(handler=command_capture_queue_claim)
    queue_complete = queue_commands.add_parser("complete")
    _add_capture_queue_arguments(queue_complete)
    queue_complete.add_argument("item_id")
    queue_complete.add_argument("token")
    queue_complete.add_argument("result", help="Objeto JSON")
    queue_complete.set_defaults(handler=command_capture_queue_complete)
    queue_fail = queue_commands.add_parser("fail")
    _add_capture_queue_arguments(queue_fail)
    queue_fail.add_argument("item_id")
    queue_fail.add_argument("token")
    queue_fail.add_argument("error")
    queue_fail.add_argument("--permanent", action="store_true")
    queue_fail.set_defaults(handler=command_capture_queue_fail)
    queue_resume = queue_commands.add_parser("resume")
    _add_capture_queue_arguments(queue_resume)
    queue_resume.add_argument("item_id", nargs="?")
    queue_resume.add_argument("--stale-after", type=float, default=3600.0)
    queue_resume.add_argument("--claimed-only", action="store_true")
    queue_resume.add_argument("--force", action="store_true")
    queue_resume.set_defaults(handler=command_capture_queue_resume)
    queue_recover = queue_commands.add_parser("recover")
    _add_capture_queue_arguments(queue_recover)
    queue_recover.add_argument(
        "--force-stale-lock",
        action="store_true",
        help=(
            "Elimina un bloqueo antiguo de la cola y omite --lock-stale-after "
            "solo si se confirma en este host que el PID del propietario "
            "registrado ya no está activo; si el propietario sigue activo en "
            "este host, no se puede resolver o está en otro host, aun así hay "
            "que esperar a que transcurra --lock-stale-after. Usa esta opción "
            "solo después de confirmar que no hay ningún agente de la cola activo"
        ),
    )
    queue_recover.set_defaults(handler=command_capture_queue_recover)

    mode = subcommands.add_parser(
        "mode", help="Lee o configura mediante una transacción la metodología de la bóveda"
    )
    mode_commands = mode.add_subparsers(dest="mode_command", required=True)
    mode_get = mode_commands.add_parser("get")
    _add_vault_argument(mode_get)
    mode_get.set_defaults(handler=command_mode_get)
    mode_set = mode_commands.add_parser("set")
    _add_vault_argument(mode_set)
    mode_set.add_argument("mode", choices=MODE_NAMES)
    mode_set.add_argument(
        "--apply", action="store_true", help="Aplica; por defecto es una simulación"
    )
    mode_set.add_argument("--operation-id")
    mode_set.add_argument("--generated-at")
    _add_approval_argument(mode_set)
    mode_set.set_defaults(handler=command_mode_set)

    extension = subcommands.add_parser(
        "extension", help="Planifica extensiones opcionales de la bóveda"
    )
    extension_commands = extension.add_subparsers(
        dest="extension_command", required=True
    )
    dragonscale = extension_commands.add_parser(
        "dragonscale", help="Crea el estado de compatibilidad de DragonScale que falta"
    )
    _add_vault_argument(dragonscale)
    dragonscale.add_argument(
        "--check", action="store_true", help="Informa si existe todo el estado de la extensión"
    )
    dragonscale.add_argument(
        "--apply", action="store_true", help="Aplica; por defecto es una simulación"
    )
    dragonscale.add_argument("--operation-id")
    dragonscale.add_argument("--generated-at")
    _add_approval_argument(dragonscale)
    dragonscale.set_defaults(handler=command_extension_dragonscale)

    migrate = subcommands.add_parser(
        "migrate", help="Planifica o aplica una migración de la bóveda compatible con versiones anteriores"
    )
    _add_vault_argument(migrate)
    migrate.add_argument(
        "--apply", action="store_true", help="Aplica el plan; por defecto es una simulación"
    )
    migrate.add_argument("--operation-id")
    migrate.add_argument(
        "--generated-at", help="Marca de tiempo ISO fija para migraciones reproducibles"
    )
    _add_approval_argument(migrate)
    migrate.set_defaults(handler=command_migrate)

    init = subcommands.add_parser(
        "init", help="Planifica o inicializa una bóveda de usuario separada"
    )
    init.add_argument("path")
    init.add_argument(
        "--apply", action="store_true", help="Aplica el plan; por defecto es una simulación"
    )
    init.add_argument(
        "--force",
        action="store_true",
        help="Reemplaza mediante una transacción los archivos generados en conflicto",
    )
    init.add_argument("--operation-id")
    init.add_argument("--generated-at")
    _add_approval_argument(init)
    init.set_defaults(handler=command_init)

    adopt = subcommands.add_parser(
        "adopt", help="Planifica o adopta una bóveda de Obsidian existente"
    )
    adopt.add_argument("path")
    adopt.add_argument(
        "--apply", action="store_true", help="Aplica el plan; por defecto es una simulación"
    )
    adopt.add_argument(
        "--force",
        action="store_true",
        help="Reemplaza mediante una transacción los archivos generados en conflicto",
    )
    adopt.add_argument("--operation-id")
    adopt.add_argument("--generated-at")
    _add_approval_argument(adopt)
    adopt.set_defaults(handler=command_adopt)

    checkpoint = subcommands.add_parser(
        "checkpoint", help="Guarda explícitamente en un commit una operación completada de la bóveda"
    )
    _add_vault_argument(checkpoint)
    checkpoint.add_argument("operation_id")
    checkpoint.add_argument("--message")
    checkpoint.add_argument("--include-raw", action="store_true")
    checkpoint.add_argument("--skip-lint", action="store_true")
    checkpoint.add_argument(
        "--as-of", help="Fija la fecha de la auditoría de vigencia de la procedencia (YYYY-MM-DD)"
    )
    checkpoint.set_defaults(handler=command_checkpoint)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _guarda_ejecutor_autoingesta(args)
        return int(args.handler(args))
    except VaultSelectionError as exc:
        print(f"ERR {exc.code}: {exc}", file=sys.stderr)
        return 2
    except TransactionError as exc:
        print(f"ERR {exc.code}: {exc}", file=sys.stderr)
        return exc.exit_code
    except CaptureConflict as exc:
        print(f"ERR {exc.code}: {exc}", file=sys.stderr)
        return 75
    except CaptureValidationError as exc:
        print(f"ERR {exc.code}: {exc}", file=sys.stderr)
        return 2
    except CaptureError as exc:
        print(f"ERR {exc.code}: {exc}", file=sys.stderr)
        return 1
    except VaultOperationError as exc:
        print(f"ERR VAULT_OPERATION: {exc}", file=sys.stderr)
        return 2
    except LedgerValidationError as exc:
        print(f"ERR INVALID_PROVENANCE_LEDGER: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"ERR OS: {exc}", file=sys.stderr)
        return 2
