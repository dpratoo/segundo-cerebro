"""Aprobación por política de la autoingesta: evaluación pura y `workflow apply --policy`."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from claude_obsidian.autoingesta import config_por_defecto, escribir_json_atomico  # noqa: E402
from claude_obsidian.autoingesta_politica import (  # noqa: E402
    POLICY_SCHEMA, approval_basis, cargar_politica, decision_politica, evaluar_politica,
    politica_por_defecto,
)
from claude_obsidian.page_schema import ROUTABLE_TYPES  # noqa: E402
from claude_obsidian.transaction import (  # noqa: E402
    BUNDLE_SCHEMA, TransactionError, TransactionValidationError, inspect_bundle,
)
from claude_obsidian.workflow import apply_workflow, freeze_bundle, inspect_workflow  # noqa: E402

CLI = ROOT / 'scripts' / 'claude-obsidian.py'
RAW = '.raw/conversaciones/claude-code/2026-12-03-abcdef12-p1-0123abcd.md'
PAGE = 'wiki/concepts/Decision de ejemplo.md'
ITEM = '0123456789abcdef01234567'
RAW_CONTENT = '---\ntype: source\nsource_kind: conversation\n---\n\n# Conversación\n\nTexto.\n'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PoliticaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.vault = self.base / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)
        (self.vault / '.obsidian').mkdir()
        ledgers = self.vault / 'wiki/meta/ledgers'
        ledgers.mkdir(parents=True)
        self.ledgers = {}
        for name, field in (('source', 'sources'), ('claim', 'claims')):
            path = f'wiki/meta/ledgers/{name}-ledger.json'
            content = json.dumps({'schema': f'claude-obsidian.{name}-ledger.v1',
                                  'generated_at': '2026-12-01T00:00:00Z', field: {}})
            (self.vault / path).write_text(content, encoding='utf-8')
            self.ledgers[path] = content
        self.policy_path = self.vault / '.vault-meta/autoingesta/politica.json'
        self.policy_path.parent.mkdir(parents=True)
        self.policy_path.write_text(json.dumps(politica_por_defecto()), encoding='utf-8')
        self.politica, self.sha = cargar_politica(self.policy_path)
        self.meta_dir = self.policy_path.parent
        escribir_json_atomico(self.meta_dir, 'config.json', config_por_defecto())
        # El paquete corresponde a un elemento del ejecutor en procesando/.
        self.elemento = {
            'schema': 'claude-obsidian.autoingesta-item.v1', 'id': ITEM, 'proveedor': 'claude-code',
            'session_id': 'sesion-1', 'parte': 1, 'capturado_en': '2026-12-03T10:00:00Z',
            'sha256_markdown': _sha(RAW_CONTENT.encode('utf-8')), 'destino_raw': RAW,
            'intentos': 0, 'ultimo_error': None,
        }
        (self.meta_dir / 'procesando').mkdir()
        escribir_json_atomico(self.meta_dir / 'procesando', ITEM + '.json', self.elemento)

    def bundle(self, *, basis: bool = True) -> dict:
        writes = [
            {'path': RAW, 'mode': 'create', 'content': RAW_CONTENT},
            {'path': PAGE, 'mode': 'create',
             'content': '---\ntype: concept\n---\n\n# Decisión de ejemplo\n\nSe eligió la opción A.\n'},
            {'path': 'wiki/index.md', 'mode': 'create',
             'content': '# Índice\n\n[[wiki/concepts/Decision de ejemplo]]\n'},
            {'path': 'wiki/log.md', 'mode': 'create',
             'content': '## [2026-12-03] ingest | Conversación\n\nIngerida.\n'},
            {'path': 'wiki/hot.md', 'mode': 'create',
             'content': '# Reciente\n\n[[wiki/concepts/Decision de ejemplo]]\n'},
        ]
        for path, content in self.ledgers.items():
            writes.append({'path': path, 'mode': 'replace',
                           'content': content.replace('2026-12-01T00:00:00Z', '2026-12-03T00:00:00Z')})
        expected = {w['path']: None for w in writes}
        for path, content in self.ledgers.items():
            expected[path] = _sha(content.encode('utf-8'))
        bundle = {'schema': BUNDLE_SCHEMA, 'operation_id': 'autoingesta-' + ITEM,
                  'operation_type': 'ingest', 'workflow': {'catalogs': ['wiki/index.md']},
                  'expected_hashes': expected, 'writes': writes}
        if basis:
            bundle['approval_basis'] = approval_basis(self.sha)
        return bundle

    def evaluate(self, bundle: dict, politica: dict | None = None, **kwargs) -> dict:
        frozen = freeze_bundle(bundle)
        report = inspect_workflow(self.vault, frozen)
        kwargs.setdefault('elemento', self.elemento)
        # Los registros siempre se comparan con su contenido actual.
        anteriores = {path: (self.vault / path).read_bytes() for path in self.ledgers}
        anteriores.update(kwargs.get('anteriores') or {})
        kwargs['anteriores'] = anteriores
        return evaluar_politica(politica or self.politica, self.sha, frozen, report, **kwargs)

    def write(self, bundle: dict, path: str) -> dict:
        return next(w for w in bundle['writes'] if w['path'] == path)

    def add(self, bundle: dict, write: dict, expected: str | None = None) -> None:
        bundle['writes'].append(write)
        bundle['expected_hashes'][write['path']] = expected

    # --- carga -------------------------------------------------------------

    def test_default_policy_loads_and_hash_is_of_file_bytes(self) -> None:
        self.assertEqual(POLICY_SCHEMA, self.politica['schema'])
        self.assertEqual(_sha(self.policy_path.read_bytes()), self.sha)
        self.assertIsNot(politica_por_defecto(), politica_por_defecto())

    def test_invalid_policy_is_rejected(self) -> None:
        bad = self.base / 'bad.json'
        cases = [
            '{"schema": "otra"}',
            '{"a": 1, "a": 2}',
            'no es json',
            json.dumps(dict(politica_por_defecto(), max_paginas_nuevas=True)),
            json.dumps(dict(politica_por_defecto(), prefijo_raw='.raw/../wiki/')),
            json.dumps(dict(politica_por_defecto(), prefijo_raw='wiki/')),
            json.dumps(dict(politica_por_defecto(), permitir_anexar='si')),
        ]
        for text in cases:
            with self.subTest(text=text[:40]):
                bad.write_text(text, encoding='utf-8')
                with self.assertRaises(TransactionValidationError) as caught:
                    cargar_politica(bad)
                self.assertEqual('INVALID_AUTOINGESTA_POLICY', caught.exception.code)
        link = self.base / 'enlace.json'
        link.symlink_to(self.policy_path)
        with self.assertRaises(TransactionValidationError) as caught:
            cargar_politica(link)
        self.assertEqual('INVALID_AUTOINGESTA_POLICY', caught.exception.code)

    def test_unknown_policy_keys_are_tolerated(self) -> None:
        extra = self.base / 'extra.json'
        extra.write_text(json.dumps(dict(politica_por_defecto(), futura=1)), encoding='utf-8')
        self.assertEqual(1, cargar_politica(extra)[0]['futura'])

    # --- evaluación ----------------------------------------------------------

    def test_valid_bundle_is_accepted(self) -> None:
        decision = self.evaluate(self.bundle())
        self.assertEqual({'permitido': True, 'motivos': []}, decision)

    def test_evaluation_is_deterministic(self) -> None:
        bundle = self.bundle(basis=False)
        self.assertEqual(self.evaluate(bundle), self.evaluate(bundle))

    def test_missing_or_wrong_approval_basis_is_rejected(self) -> None:
        for basis in (None, approval_basis('0' * 64), dict(approval_basis(self.sha), kind='human')):
            with self.subTest(basis=basis):
                bundle = self.bundle(basis=False)
                if basis is not None:
                    bundle['approval_basis'] = basis
                decision = self.evaluate(bundle)
                self.assertFalse(decision['permitido'])
                self.assertTrue(any('approval_basis' in m for m in decision['motivos']), decision)

    def test_operation_not_allowed_is_rejected(self) -> None:
        politica = dict(self.politica, operaciones=['save'])
        decision = self.evaluate(self.bundle(), politica)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any("'ingest'" in m for m in decision['motivos']), decision)

    def test_disallowed_or_missing_type_is_rejected(self) -> None:
        for header in ('---\ntype: comparison\n---\n', '---\ntype: decision\n---\n', '', '---\ntype: concept\ntype: concept\n---\n'):
            with self.subTest(header=header):
                bundle = self.bundle()
                self.write(bundle, PAGE)['content'] = header + '\n# Decisión\n'
                decision = self.evaluate(bundle)
                self.assertFalse(decision['permitido'])
                self.assertTrue(any('tipo' in m for m in decision['motivos']), decision)

    def test_too_many_new_pages_is_rejected(self) -> None:
        politica = dict(self.politica, max_paginas_nuevas=1)
        bundle = self.bundle()
        self.add(bundle, {'path': 'wiki/concepts/Otra.md', 'mode': 'create',
                          'content': '---\ntype: concept\n---\n\n# Otra\n'})
        self.write(bundle, 'wiki/index.md')['content'] += '[[wiki/concepts/Otra]]\n'
        self.assertTrue(self.evaluate(bundle)['permitido'])
        decision = self.evaluate(bundle, politica)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('páginas nuevas' in m for m in decision['motivos']), decision)

    def test_oversized_page_is_rejected(self) -> None:
        politica = dict(self.politica, max_bytes_pagina=40)
        decision = self.evaluate(self.bundle(), politica)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('bytes' in m for m in decision['motivos']), decision)

    def existing_page_bundle(self, new_body: str) -> tuple[dict, bytes]:
        old = '---\ntype: concept\naddress: c-000001\n---\n\n# Decisión de ejemplo\n\nTexto previo.\n\n'
        target = self.vault / PAGE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(old, encoding='utf-8')
        bundle = self.bundle()
        page = self.write(bundle, PAGE)
        page['mode'] = 'replace'
        page['content'] = '---\ntype: concept\naddress: c-000001\n---\n\n' + new_body
        bundle['expected_hashes'][PAGE] = _sha(old.encode('utf-8'))
        return bundle, old.encode('utf-8')

    def test_append_only_replace_is_accepted(self) -> None:
        bundle, old = self.existing_page_bundle('# Decisión de ejemplo\n\nTexto previo.\n\nTexto anexado.\n')
        decision = self.evaluate(bundle, anteriores={PAGE: old})
        self.assertEqual({'permitido': True, 'motivos': []}, decision)
        # Sin el contenido anterior no se puede verificar el anexado.
        self.assertFalse(self.evaluate(bundle)['permitido'])
        # Un contenido anterior que no coincide con expected_hashes no sirve.
        self.assertFalse(self.evaluate(bundle, anteriores={PAGE: old + b'x'})['permitido'])

    def test_non_append_replace_is_rejected(self) -> None:
        bundle, old = self.existing_page_bundle('# Decisión de ejemplo\n\nTexto reescrito.\n')
        decision = self.evaluate(bundle, anteriores={PAGE: old})
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('anexar' in m for m in decision['motivos']), decision)

    def test_replace_when_appending_is_disabled_is_rejected(self) -> None:
        bundle, old = self.existing_page_bundle('# Decisión de ejemplo\n\nTexto previo.\n\nMás.\n')
        decision = self.evaluate(bundle, dict(self.politica, permitir_anexar=False), anteriores={PAGE: old})
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('no permite reemplazar' in m for m in decision['motivos']), decision)

    def test_raw_outside_prefix_or_replace_is_rejected(self) -> None:
        bundle = self.bundle()
        self.write(bundle, RAW)['path'] = '.raw/articulos/x.md'
        bundle['expected_hashes']['.raw/articulos/x.md'] = bundle['expected_hashes'].pop(RAW)
        decision = self.evaluate(bundle)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('.raw/articulos/x.md' in m for m in decision['motivos']), decision)
        # Un replace bajo el prefijo también se rechaza (solo create).
        frozen = freeze_bundle(self.bundle())
        report = inspect_workflow(self.vault, frozen)
        next(w for w in frozen['writes'] if w['path'] == RAW)['mode'] = 'replace'
        decision = evaluar_politica(self.politica, self.sha, frozen, report)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any(RAW in m for m in decision['motivos']), decision)

    def test_wiki_meta_and_overview_writes_are_rejected(self) -> None:
        for path in ('wiki/meta/dashboard.md', 'wiki/overview.md'):
            with self.subTest(path=path):
                bundle = self.bundle()
                self.add(bundle, {'path': path, 'mode': 'create', 'content': '---\ntype: meta\n---\n\n# X\n'})
                decision = self.evaluate(bundle)
                self.assertFalse(decision['permitido'])
                self.assertTrue(any(path in m and 'wiki/meta' in m for m in decision['motivos']), decision)

    def test_replace_outside_whitelist_and_writes_outside_wiki_are_rejected(self) -> None:
        (self.vault / 'wiki/datos.base').write_text('views: []\n', encoding='utf-8')
        bundle = self.bundle()
        self.add(bundle, {'path': 'wiki/datos.base', 'mode': 'replace', 'content': 'views: []\nfilters: []\n'},
                 _sha(b'views: []\n'))
        decision = self.evaluate(bundle)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('lista blanca' in m for m in decision['motivos']), decision)
        # El motor ya limita ingest a wiki/ y .raw/; la política lo exige también por sí sola.
        frozen = freeze_bundle(self.bundle())
        report = inspect_workflow(self.vault, frozen)
        frozen['writes'].append({'path': 'notas.md', 'mode': 'create', 'content': '# Notas\n'})
        decision = evaluar_politica(self.politica, self.sha, frozen, report)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('notas.md' in m and 'fuera de wiki/' in m for m in decision['motivos']), decision)

    def test_changed_paths_outside_declared_writes_are_rejected(self) -> None:
        frozen = freeze_bundle(self.bundle())
        report = inspect_workflow(self.vault, frozen)
        report = copy.deepcopy(report)
        report['plan']['changed_paths'].append('wiki/sorpresa.md')
        decision = evaluar_politica(self.politica, self.sha, frozen, report)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('wiki/sorpresa.md' in m for m in decision['motivos']), decision)

    def test_incomplete_workflow_is_rejected(self) -> None:
        bundle = self.bundle()
        bundle['writes'] = [w for w in bundle['writes'] if w['path'] != 'wiki/hot.md']
        bundle['expected_hashes'].pop('wiki/hot.md')
        decision = self.evaluate(bundle)
        self.assertFalse(decision['permitido'])
        self.assertTrue(any('no está completo' in m for m in decision['motivos']), decision)

    def test_reserved_autoingest_directory_cannot_be_written(self) -> None:
        bundle = self.bundle()
        self.add(bundle, {'path': '.vault-meta/autoingesta/config.json', 'mode': 'create', 'content': '{}'})
        with self.assertRaises(TransactionError):
            inspect_bundle(self.vault, bundle)

    # --- apply_workflow ------------------------------------------------------

    def test_apply_workflow_with_policy_applies_and_reports_basis(self) -> None:
        bundle = self.bundle()
        result = apply_workflow(self.vault, bundle, policy_path=self.policy_path)
        self.assertEqual(approval_basis(self.sha), result['approval_basis'])
        self.assertIn(PAGE, result['changed_paths'])
        self.assertTrue((self.vault / RAW).is_file())
        # Repetir la misma operación completada devuelve el mismo recibo.
        self.assertEqual(result, apply_workflow(self.vault, bundle, policy_path=self.policy_path))

    def test_apply_workflow_requires_exactly_one_approval(self) -> None:
        with self.assertRaises(TransactionValidationError) as caught:
            apply_workflow(self.vault, self.bundle())
        self.assertEqual('PLAN_APPROVAL_REQUIRED', caught.exception.code)
        with self.assertRaises(TransactionValidationError) as caught:
            apply_workflow(self.vault, self.bundle(), approved_plan_sha256='0' * 64, policy_path=self.policy_path)
        self.assertEqual('PLAN_APPROVAL_CONFLICT', caught.exception.code)
        self.assertFalse((self.vault / PAGE).exists())

    def test_apply_workflow_policy_rejection_writes_nothing(self) -> None:
        with self.assertRaises(TransactionValidationError) as caught:
            apply_workflow(self.vault, self.bundle(basis=False), policy_path=self.policy_path)
        self.assertEqual('POLICY_REJECTED', caught.exception.code)
        self.assertEqual(2, caught.exception.exit_code)
        self.assertFalse((self.vault / PAGE).exists())
        self.assertFalse((self.vault / '.vault-meta/transactions').exists())

    def test_decision_politica_reads_previous_content(self) -> None:
        bundle, _old = self.existing_page_bundle('# Decisión de ejemplo\n\nTexto previo.\n\nAnexo.\n')
        frozen = freeze_bundle(bundle)
        decision = decision_politica(self.vault, self.policy_path, frozen, inspect_workflow(self.vault, frozen))
        self.assertTrue(decision['permitido'], decision)
        self.assertEqual(self.sha, decision['policy_sha256'])

    # --- CLI ------------------------------------------------------------------

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, '-B', str(CLI), *args], capture_output=True,
                              text=True, timeout=60)

    def snapshot(self) -> dict:
        return {p.relative_to(self.vault).as_posix(): p.read_bytes()
                for p in sorted(self.vault.rglob('*')) if p.is_file()}

    def save_bundle(self, bundle: dict, name: str = 'bundle.json') -> Path:
        path = self.base / name
        path.write_text(json.dumps(bundle), encoding='utf-8')
        return path

    def test_cli_workflow_apply_with_policy(self) -> None:
        path = self.save_bundle(self.bundle())
        inspected = self.cli('workflow', 'inspect', str(path), '--vault', str(self.vault),
                             '--policy', str(self.policy_path))
        self.assertEqual(0, inspected.returncode, inspected.stderr)
        report = json.loads(inspected.stdout)
        self.assertTrue(report['policy_decision']['permitido'], report['policy_decision'])
        self.assertFalse((self.vault / PAGE).exists())
        run = self.cli('workflow', 'apply', str(path), '--vault', str(self.vault),
                       '--policy', str(self.policy_path))
        self.assertEqual(0, run.returncode, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(approval_basis(self.sha), result['approval_basis'])
        self.assertEqual(self.write(self.bundle(), PAGE)['content'].split('\n# ')[1],
                         (self.vault / PAGE).read_text(encoding='utf-8').split('\n# ')[1])

    def test_cli_policy_rejection_exits_2_without_changes(self) -> None:
        path = self.save_bundle(self.bundle(basis=False))
        before = self.snapshot()
        inspected = self.cli('workflow', 'inspect', str(path), '--vault', str(self.vault),
                             '--policy', str(self.policy_path))
        self.assertEqual(1, inspected.returncode, inspected.stderr)
        self.assertFalse(json.loads(inspected.stdout)['policy_decision']['permitido'])
        run = self.cli('workflow', 'apply', str(path), '--vault', str(self.vault),
                       '--policy', str(self.policy_path))
        self.assertEqual(2, run.returncode, run.stderr)
        self.assertIn('ERR POLICY_REJECTED:', run.stderr)
        self.assertNotIn('Traceback', run.stderr)
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.vault / '.vault-meta/transactions').exists())

    def test_cli_without_hash_or_policy_requires_approval(self) -> None:
        path = self.save_bundle(self.bundle())
        before = self.snapshot()
        run = self.cli('workflow', 'apply', str(path), '--vault', str(self.vault))
        self.assertEqual(2, run.returncode, run.stderr)
        self.assertIn('ERR PLAN_APPROVAL_REQUIRED:', run.stderr)
        self.assertEqual(before, self.snapshot())

    def test_cli_hash_and_policy_are_mutually_exclusive(self) -> None:
        path = self.save_bundle(self.bundle())
        run = self.cli('workflow', 'apply', str(path), '--vault', str(self.vault),
                       '--approved-plan-sha256', '0' * 64, '--policy', str(self.policy_path))
        self.assertEqual(2, run.returncode)
        self.assertIn('not allowed with argument', run.stderr)
        self.assertFalse((self.vault / PAGE).exists())

    def test_cli_invalid_policy_exits_2(self) -> None:
        path = self.save_bundle(self.bundle())
        self.policy_path.write_text('{"schema": "otra"}', encoding='utf-8')
        run = self.cli('workflow', 'apply', str(path), '--vault', str(self.vault), '--policy', str(self.policy_path))
        self.assertEqual(2, run.returncode, run.stderr)
        self.assertIn('ERR INVALID_AUTOINGESTA_POLICY:', run.stderr)
        self.assertFalse((self.vault / PAGE).exists())

    # --- CLI bajo el ejecutor de la autoingesta ----------------------------------

    def cli_ejecutor(self, *args: str, marca: bool = True, vault: bool = True,
                     cwd: Path | None = None) -> subprocess.CompletedProcess:
        """La CLI como la llama el agente: CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR=1 y la bóveda fijada."""
        env = {k: v for k, v in os.environ.items() if not k.startswith('CLAUDE_OBSIDIAN_')}
        if marca:
            env['CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR'] = '1'
        if vault:
            env['CLAUDE_OBSIDIAN_VAULT'] = str(self.vault)
        return subprocess.run([sys.executable, '-B', str(CLI), *args], capture_output=True,
                              text=True, timeout=60, env=env, cwd=cwd)

    def test_cli_under_executor_rejects_self_approved_plans(self) -> None:
        # Sin la guarda, el agente podía pedir el hash a workflow inspect y
        # aprobar su propio plan, saltándose la política (aquí, un paquete que
        # la política rechaza por no traer approval_basis).
        path = self.save_bundle(self.bundle(basis=False))
        before = self.snapshot()
        inspected = self.cli('workflow', 'inspect', str(path), '--vault', str(self.vault))
        self.assertEqual(0, inspected.returncode, inspected.stderr)
        plan = json.loads(inspected.stdout)['approval_sha256']
        for args in (('workflow', 'apply', str(path), '--vault', str(self.vault), '--approved-plan-sha256', plan),
                     ('workflow', 'apply', str(path), '--approved-plan-sha256', plan),
                     ('transaction', 'apply', str(path), '--vault', str(self.vault), '--approved-plan-sha256', plan),
                     ('workflow', 'inspect', str(path), '--vault', str(self.vault)),
                     ('workflow', 'apply', str(path), '--vault', str(self.vault))):
            run = self.cli_ejecutor(*args)
            self.assertEqual(2, run.returncode, (args, run.stdout, run.stderr))
            self.assertIn('ERR AUTOINGESTA_POLICY_REQUIRED:', run.stderr, args)
            self.assertNotIn('Traceback', run.stderr)
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.vault / '.vault-meta/transactions').exists())
        # Fuera del ejecutor, la aprobación humana por hash sigue funcionando.
        run = self.cli('workflow', 'apply', str(path), '--vault', str(self.vault), '--approved-plan-sha256', plan)
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertTrue((self.vault / PAGE).exists())

    def test_cli_under_executor_applies_with_policy_only_in_its_vault(self) -> None:
        path = self.save_bundle(self.bundle())
        otra = self.base / 'otra'
        (otra / '.obsidian').mkdir(parents=True)
        for accion in ('inspect', 'apply'):
            run = self.cli_ejecutor('workflow', accion, str(path), '--vault', str(otra),
                                    '--policy', str(self.policy_path))
            self.assertEqual(2, run.returncode, run.stderr)
            self.assertIn('ERR AUTOINGESTA_VAULT_MISMATCH:', run.stderr)
        self.assertFalse((self.vault / PAGE).exists())
        self.assertFalse((otra / '.vault-meta').exists())
        # La misma bóveda escrita de otra forma (ruta resuelta) se acepta.
        inspected = self.cli_ejecutor('workflow', 'inspect', str(path), '--vault', str(self.vault.resolve()),
                                      '--policy', str(self.policy_path))
        self.assertEqual(0, inspected.returncode, inspected.stderr)
        self.assertTrue(json.loads(inspected.stdout)['policy_decision']['permitido'])
        run = self.cli_ejecutor('workflow', 'apply', str(path), '--vault', str(self.vault) + '/',
                                '--policy', str(self.policy_path))
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertEqual(approval_basis(self.sha), json.loads(run.stdout)['approval_basis'])
        self.assertTrue((self.vault / PAGE).exists())

    def test_cli_guard_has_no_empty_or_missing_vault_bypass(self) -> None:
        # Una bóveda falsa en el directorio de trabajo del agente: "--vault ''" y
        # "--vault=" resolvían la carpeta actual y la CLI aplicaba allí.
        path = self.save_bundle(self.bundle())
        trabajo = self.base / 'claude-obsidian-autoingesta-x'
        (trabajo / '.obsidian').mkdir(parents=True)
        for forma in (['--vault', ''], ['--vault=']):
            run = self.cli_ejecutor('workflow', 'apply', str(path), *forma, '--policy', str(self.policy_path),
                                    cwd=trabajo)
            self.assertEqual(2, run.returncode, run.stderr)
            self.assertIn('ERR AUTOINGESTA_VAULT_MISMATCH:', run.stderr)
        # Sin CLAUDE_OBSIDIAN_VAULT falla cerrado.
        run = self.cli_ejecutor('workflow', 'inspect', str(path), '--policy', str(self.policy_path), vault=False)
        self.assertEqual(2, run.returncode, run.stderr)
        self.assertIn('ERR AUTOINGESTA_VAULT_MISMATCH:', run.stderr)
        # Sin la marca (intermediario antiguo), el directorio de trabajo del
        # agente basta para activar la guarda.
        run = self.cli_ejecutor('workflow', 'apply', str(path), '--vault', str(self.vault),
                                '--approved-plan-sha256', '0' * 64, marca=False, cwd=trabajo)
        self.assertEqual(2, run.returncode, run.stderr)
        self.assertIn('ERR AUTOINGESTA_POLICY_REQUIRED:', run.stderr)
        self.assertFalse((trabajo / '.vault-meta').exists())
        self.assertFalse((self.vault / PAGE).exists())
        # Sin --vault se usa exactamente la bóveda fijada.
        run = self.cli_ejecutor('workflow', 'apply', str(path), '--policy', str(self.policy_path), cwd=trabajo)
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertTrue((self.vault / PAGE).exists())

    # --- regresiones de la revisión ----------------------------------------------

    def test_default_policy_types_are_routable(self) -> None:
        self.assertTrue(set(politica_por_defecto()['tipos_permitidos']) <= set(ROUTABLE_TYPES))

    def test_policy_only_allows_ingest(self) -> None:
        bad = self.base / 'save.json'
        bad.write_text(json.dumps(dict(politica_por_defecto(), operaciones=['ingest', 'save'])), encoding='utf-8')
        with self.assertRaises(TransactionValidationError) as caught:
            cargar_politica(bad)
        self.assertEqual('INVALID_AUTOINGESTA_POLICY', caught.exception.code)

    def test_policy_outside_vault_is_not_accepted(self) -> None:
        mia = self.base / 'mia.json'
        mia.write_text(json.dumps(dict(politica_por_defecto(), max_paginas_nuevas=10000)), encoding='utf-8')
        _, sha = cargar_politica(mia)
        bundle = self.bundle(basis=False)
        bundle['approval_basis'] = approval_basis(sha)
        with self.assertRaises(TransactionValidationError) as caught:
            apply_workflow(self.vault, bundle, policy_path=mia)
        self.assertEqual('POLICY_PATH_NOT_ALLOWED', caught.exception.code)
        self.assertFalse((self.vault / PAGE).exists())

    def test_policy_requires_enabled_autoingest(self) -> None:
        escribir_json_atomico(self.meta_dir, 'config.json', dict(config_por_defecto(), enabled=False))
        with self.assertRaises(TransactionValidationError) as caught:
            apply_workflow(self.vault, self.bundle(), policy_path=self.policy_path)
        self.assertEqual('AUTOINGESTA_DISABLED', caught.exception.code)
        self.assertFalse((self.vault / PAGE).exists())

    def test_bundle_must_match_the_processing_item(self) -> None:
        # Sin elemento en procesando/ no hay aprobación.
        decision = self.evaluate(self.bundle(), elemento=None)
        self.assertFalse(decision['permitido'])
        # Otro operation_id.
        bundle = self.bundle()
        bundle['operation_id'] = 'otra-operacion'
        self.assertTrue(any('operation_id' in m for m in self.evaluate(bundle)['motivos']))
        # Un sufijo de reintento es válido.
        bundle = self.bundle()
        bundle['operation_id'] = 'autoingesta-' + ITEM + '-r2'
        self.assertEqual({'permitido': True, 'motivos': []}, self.evaluate(bundle))
        # Otra ruta bajo el prefijo, otro contenido o una segunda fuente.
        bundle = self.bundle()
        otra = '.raw/conversaciones/claude-code/otra.md'
        self.write(bundle, RAW)['path'] = otra
        bundle['expected_hashes'][otra] = bundle['expected_hashes'].pop(RAW)
        self.assertTrue(any('exactamente una fuente' in m for m in self.evaluate(bundle)['motivos']))
        bundle = self.bundle()
        self.write(bundle, RAW)['content'] = RAW_CONTENT + 'secreto sin redactar\n'
        self.assertTrue(any('sha256' in m for m in self.evaluate(bundle)['motivos']))
        bundle = self.bundle()
        self.add(bundle, {'path': '.raw/conversaciones/claude-code/extra.md', 'mode': 'create', 'content': 'x\n'})
        self.assertTrue(any('exactamente una fuente' in m for m in self.evaluate(bundle)['motivos']))
        # Por la ruta completa: el elemento debe estar en procesando/.
        (self.meta_dir / 'procesando' / (ITEM + '.json')).unlink()
        with self.assertRaises(TransactionValidationError) as caught:
            apply_workflow(self.vault, self.bundle(), policy_path=self.policy_path)
        self.assertEqual('POLICY_REJECTED', caught.exception.code)

    def test_append_requires_line_break_and_keeps_frontmatter(self) -> None:
        bundle, old = self.existing_page_bundle('# Decisión de ejemplo\n\nTexto previo.000\n')
        decision = self.evaluate(bundle, anteriores={PAGE: old})
        self.assertTrue(any('anexar' in m for m in decision['motivos']), decision)
        bundle, old = self.existing_page_bundle('# Decisión de ejemplo\n\nTexto previo.\n\nMás.\n')
        page = self.write(bundle, PAGE)
        page['content'] = page['content'].replace('address: c-000001\n', 'address: c-000001\nstatus: superseded\n')
        self.assertTrue(self.evaluate(bundle, anteriores={PAGE: old})['permitido'])
        page['content'] = page['content'].replace('type: concept\n', 'type: entity\n')
        decision = self.evaluate(bundle, anteriores={PAGE: old})
        self.assertTrue(any('frontmatter' in m for m in decision['motivos']), decision)

    def existing_index_bundle(self, new_index: str) -> tuple[dict, bytes]:
        old = '# Índice\n\n- [[wiki/concepts/Uno]]\n- [[wiki/concepts/Dos]]\n'
        (self.vault / 'wiki/index.md').write_text(old, encoding='utf-8')
        bundle = self.bundle()
        index = self.write(bundle, 'wiki/index.md')
        index['mode'] = 'replace'
        index['content'] = new_index
        bundle['expected_hashes']['wiki/index.md'] = _sha(old.encode('utf-8'))
        return bundle, old.encode('utf-8')

    def test_index_only_accepts_inserted_lines(self) -> None:
        bundle, old = self.existing_index_bundle(
            '# Índice\n\n- [[wiki/concepts/Uno]]\n- [[wiki/concepts/Decision de ejemplo]]\n- [[wiki/concepts/Dos]]\n')
        self.assertEqual({'permitido': True, 'motivos': []},
                         self.evaluate(bundle, anteriores={'wiki/index.md': old}))
        bundle, old = self.existing_index_bundle('# Índice\n\n- [[wiki/concepts/Decision de ejemplo]]\n')
        decision = self.evaluate(bundle, anteriores={'wiki/index.md': old})
        self.assertTrue(any('wiki/index.md' in m and 'catálogo' in m for m in decision['motivos']), decision)

    def test_declared_catalog_cannot_rewrite_an_existing_page(self) -> None:
        importante = 'wiki/concepts/Importante.md'
        old = '---\ntype: concept\n---\n\n# Importante\n\nContenido valioso.\n'
        (self.vault / 'wiki/concepts').mkdir(parents=True)
        (self.vault / importante).write_text(old, encoding='utf-8')
        bundle = self.bundle()
        bundle['workflow'] = {'catalogs': ['wiki/index.md', importante]}
        self.add(bundle, {'path': importante, 'mode': 'replace', 'content': '# borrado\n'}, _sha(old.encode('utf-8')))
        frozen = freeze_bundle(bundle)
        decision = decision_politica(self.vault, self.policy_path, frozen, inspect_workflow(self.vault, frozen))
        self.assertFalse(decision['permitido'])
        self.assertTrue(any(importante in m for m in decision['motivos']), decision)
        with self.assertRaises(TransactionValidationError):
            apply_workflow(self.vault, bundle, policy_path=self.policy_path)
        self.assertEqual(old, (self.vault / importante).read_text(encoding='utf-8'))

    def test_ledgers_only_accept_new_entries(self) -> None:
        source = 'wiki/meta/ledgers/source-ledger.json'
        previo = json.dumps({'schema': 'claude-obsidian.source-ledger.v1',
                             'generated_at': '2026-12-01T00:00:00Z', 'sources': {'src-a': {'title': 'A'}}})
        bundle = self.bundle()
        write = self.write(bundle, source)
        write['content'] = json.dumps({'schema': 'claude-obsidian.source-ledger.v1',
                                       'generated_at': '2026-12-03T00:00:00Z', 'sources': {}})
        bundle['expected_hashes'][source] = _sha(previo.encode('utf-8'))
        frozen = freeze_bundle(self.bundle())
        report = inspect_workflow(self.vault, frozen)
        decision = evaluar_politica(self.politica, self.sha, freeze_bundle(bundle), report,
                                    anteriores={source: previo.encode('utf-8')}, elemento=self.elemento)
        self.assertTrue(any('registro solo admite' in m for m in decision['motivos']), decision)


if __name__ == '__main__':
    unittest.main()
