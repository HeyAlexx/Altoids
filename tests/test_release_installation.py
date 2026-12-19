import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import install_prepared_release as installer
import prepare_code_release as release
import test_code_release_preparation as preparation_tests
import release_identity as identity


class ReleaseInstallationTests(unittest.TestCase):
    setup_workspace = preparation_tests.CodeReleasePreparationTests.setup_workspace

    def candidate(self):
        workspace, source, production = self.setup_workspace()
        (source / 'server-router.php').write_bytes(b'<?php // approved new router\n')
        (source / 'api/new.php').write_bytes(b'<?php // new file\n')
        release.git(source, 'add', 'server-router.php', 'api/new.php')
        release.git(source, 'commit', '-qm', 'approved candidate')
        commit = release.git(source, 'rev-parse', 'HEAD').decode().strip()
        plan, _ = release.prepare(workspace, source, commit)
        return workspace, production, plan, commit

    def test_install_preserves_data_local_unrelated_code_and_git_identity(self):
        workspace, production, plan, commit = self.candidate()
        before = release.protected_hashes(workspace, production)
        head = release.git(production, 'rev-parse', 'HEAD')
        report = installer.install(workspace, plan, commit)
        self.assertEqual(report['status'], 'CODE_INSTALLED_DATA_UNCHANGED')
        self.assertEqual(release.protected_hashes(workspace, production), before)
        self.assertEqual(release.git(production, 'rev-parse', 'HEAD'), head)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // approved new router\n')
        self.assertEqual((Path(report['operation']) / 'originals/server-router.php').read_bytes(), b'<?php // committed-router\n')

    def test_stale_data_blocks_every_code_write(self):
        workspace, production, plan, commit = self.candidate()
        (production / 'data/usuarios.json').write_text('[]')
        with self.assertRaisesRegex(ValueError, 'protegido'):
            installer.install(workspace, plan, commit)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // committed-router\n')

    def test_changed_release_receipt_blocks_every_code_write(self):
        workspace, production, plan, commit = self.candidate()
        receipt = production / identity.RELATIVE_PATH
        receipt.parent.mkdir()
        receipt.write_text('{"external":"new receipt"}')
        with self.assertRaisesRegex(ValueError, 'comprobante'):
            installer.install(workspace, plan, commit)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // committed-router\n')

    def test_failure_after_first_receipt_write_recovers_receipt_and_code(self):
        workspace, production, plan, commit = self.candidate()
        replace = installer.replace_bytes
        failed = False
        def fail_after_write(path, payload):
            nonlocal failed
            replace(path, payload)
            if path == production / identity.RELATIVE_PATH and not failed:
                failed = True
                raise OSError('simulated failure after receipt rename')
        with patch.object(installer, 'replace_bytes', side_effect=fail_after_write):
            with self.assertRaises(OSError):
                installer.install(workspace, plan, commit)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // committed-router\n')
        self.assertFalse((production / identity.RELATIVE_PATH).exists())
        operation = next(plan.glob('deployment-*'))
        self.assertTrue((operation / 'added-files-retained' / identity.RELATIVE_PATH).is_file())
        self.assertEqual(json.loads((operation / 'report.json').read_text())['status'], 'CODE_ROLLED_BACK')

    def test_failure_after_updating_existing_receipt_restores_previous_identity(self):
        workspace, production, plan, commit = self.candidate()
        installer.install(workspace, plan, commit)
        previous = (production / identity.RELATIVE_PATH).read_bytes()
        source = workspace / 'Desarrollo/Aplication'
        (source / 'server-router.php').write_bytes(b'<?php // second release\n')
        release.git(source, 'add', 'server-router.php')
        release.git(source, 'commit', '-qm', 'second candidate')
        next_commit = release.git(source, 'rev-parse', 'HEAD').decode().strip()
        next_plan, _ = release.prepare(workspace, source, next_commit)
        replace = installer.replace_bytes
        failed = False
        def fail_after_write(path, payload):
            nonlocal failed
            replace(path, payload)
            if path == production / identity.RELATIVE_PATH and not failed:
                failed = True
                raise OSError('simulated receipt update failure')
        with patch.object(installer, 'replace_bytes', side_effect=fail_after_write):
            with self.assertRaises(OSError):
                installer.install(workspace, next_plan, next_commit, commit)
        self.assertEqual((production / identity.RELATIVE_PATH).read_bytes(), previous)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // approved new router\n')
        self.assertEqual(identity.status(production)['commit'], commit)

    def test_mid_install_outside_scope_drift_is_preserved_and_never_certified(self):
        workspace, production, plan, commit = self.candidate()
        source = workspace / 'Desarrollo/Aplication'
        base = release.git(source, 'rev-parse', commit + '^').decode().strip()
        replace = installer.replace_bytes
        def external_edit(path, payload):
            replace(path, payload)
            if path == production / 'server-router.php':
                (production / 'api/local.php').write_bytes(b'external edit outside scope')
        with patch.object(installer, 'replace_bytes', side_effect=external_edit):
            with self.assertRaisesRegex(RuntimeError, 'Cambió código'):
                installer.install(workspace, plan, commit, base)
        self.assertEqual((production / 'api/local.php').read_bytes(), b'external edit outside scope')
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // committed-router\n')
        self.assertFalse((production / identity.RELATIVE_PATH).exists())

    def test_tampered_package_and_wrong_commit_are_rejected(self):
        workspace, production, plan, commit = self.candidate()
        with self.assertRaises(ValueError):
            installer.install(workspace, plan, '0' * 40)
        (plan / 'code/server-router.php').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'paquete'):
            installer.install(workspace, plan, commit)

    def test_code_drift_is_not_overwritten(self):
        workspace, production, plan, commit = self.candidate()
        (production / 'server-router.php').write_bytes(b'new external edit')
        with self.assertRaisesRegex(ValueError, 'Cambió un archivo'):
            installer.install(workspace, plan, commit)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'new external edit')

    def test_normal_failure_rolls_back_code_and_retains_added_files(self):
        workspace, production, plan, commit = self.candidate()
        replace = installer.replace_bytes
        failed = False
        def fail_once(path, payload):
            nonlocal failed
            if path == production / 'server-router.php' and not failed:
                failed = True
                raise OSError('simulated install failure')
            replace(path, payload)
        with patch.object(installer, 'replace_bytes', side_effect=fail_once):
            with self.assertRaises(OSError):
                installer.install(workspace, plan, commit)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // committed-router\n')
        self.assertFalse((production / 'api/new.php').exists())
        operation = next(plan.glob('deployment-*'))
        self.assertEqual(json.loads((operation / 'report.json').read_text())['status'], 'CODE_ROLLED_BACK')
        self.assertTrue((operation / 'added-files-retained/api/new.php').is_file())

    def test_scoped_install_preserves_earlier_unrelated_difference(self):
        """Un despliegue del PR no incorpora diferencias anteriores de otro archivo."""
        workspace, source, production = self.setup_workspace()
        (source / 'api/local.php').write_bytes(b'<?php // older unrelated main change\n')
        release.git(source, 'add', 'api/local.php')
        release.git(source, 'commit', '-qm', 'earlier unrelated change')
        base = release.git(source, 'rev-parse', 'HEAD').decode().strip()
        (source / 'server-router.php').write_bytes(b'<?php // scoped candidate\n')
        release.git(source, 'add', 'server-router.php')
        release.git(source, 'commit', '-qm', 'scoped candidate')
        commit = release.git(source, 'rev-parse', 'HEAD').decode().strip()
        plan, _ = release.prepare(workspace, source, commit)
        before = release.protected_hashes(workspace, production)
        report = installer.install(workspace, plan, commit, base)
        self.assertEqual((production / 'api/local.php').read_bytes(), b'<?php // base\n')
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // scoped candidate\n')
        self.assertEqual(report['changedPaths'], ['server-router.php'])
        self.assertEqual(report['preservedOutsideScope'], ['api/local.php'])
        self.assertEqual(release.protected_hashes(workspace, production), before)

    def test_scoped_install_rejects_mobile_ref_before_writes(self):
        """La base de alcance es inmutable; no se aceptan ramas moviles."""
        workspace, production, plan, commit = self.candidate()
        with self.assertRaisesRegex(ValueError, 'SHA completo'):
            installer.install(workspace, plan, commit, 'main')
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // committed-router\n')

    def test_persistent_report_write_failure_does_not_block_code_and_receipt_rollback(self):
        workspace, production, plan, commit = self.candidate()
        installer.install(workspace, plan, commit)
        previous_receipt = (production / identity.RELATIVE_PATH).read_bytes()
        (production / 'api/local.php').write_bytes(b'<?php // unrelated local edit\n')

        source = workspace / 'Desarrollo/Aplication'
        (source / 'server-router.php').write_bytes(b'<?php // second candidate router\n')
        (source / 'api/second-new.php').write_bytes(b'<?php // second new file\n')
        release.git(source, 'add', 'server-router.php', 'api/second-new.php')
        release.git(source, 'commit', '-qm', 'second candidate with new file')
        next_commit = release.git(source, 'rev-parse', 'HEAD').decode().strip()
        next_plan, _ = release.prepare(workspace, source, next_commit)

        real_atomic = installer.atomic_json
        real_replace = installer.replace_bytes
        written_targets = set()

        def track_replace(path, payload):
            real_replace(path, payload)
            written_targets.add(path)

        # Caso 1 (probe_atomic_json): falla desde la 2.ª escritura de report.json (primer archivo instalado).
        report_writes = 0
        def fail_report_after_initial(path, payload):
            nonlocal report_writes
            if path.name == 'report.json':
                report_writes += 1
                if report_writes >= 2:
                    raise PermissionError('simulated probe report failure')
            return real_atomic(path, payload)

        with patch.object(installer, 'atomic_json', side_effect=fail_report_after_initial):
            with self.assertRaisesRegex(PermissionError, 'simulated probe report failure') as first_exc:
                installer.install(workspace, next_plan, next_commit, commit)
        self.assertTrue(any('report.json' in note for note in getattr(first_exc.exception, '__notes__', ())))
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // approved new router\n')
        self.assertFalse((production / 'api/second-new.php').exists())

        # Caso 2: código modificado, archivo nuevo y comprobante ya escritos cuando report.json falla de forma persistente.
        def fail_after_receipt_written(path, payload):
            if path.name == 'report.json' and payload.get('status') in (
                'CODE_INSTALLED_DATA_UNCHANGED', 'ROLLING_BACK_CODE_ONLY', 'CODE_ROLLED_BACK', 'MANUAL_RECOVERY_REQUIRED'
            ):
                raise PermissionError('simulated persistent report write failure')
            return real_atomic(path, payload)

        with patch.object(installer, 'replace_bytes', side_effect=track_replace):
            with patch.object(installer, 'atomic_json', side_effect=fail_after_receipt_written):
                with self.assertRaisesRegex(PermissionError, 'simulated persistent report write failure') as second_exc:
                    installer.install(workspace, next_plan, next_commit, commit)

        self.assertTrue({
            production / 'server-router.php',
            production / 'api/second-new.php',
            production / identity.RELATIVE_PATH,
        }.issubset(written_targets))
        self.assertTrue(any('report.json' in note for note in getattr(second_exc.exception, '__notes__', ())))
        operations = sorted(next_plan.glob('deployment-*'))
        self.assertEqual(len(operations), 2)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // approved new router\n')
        self.assertFalse((production / 'api/second-new.php').exists())
        self.assertTrue((operations[-1] / 'added-files-retained/api/second-new.php').is_file())
        self.assertEqual((production / identity.RELATIVE_PATH).read_bytes(), previous_receipt)
        self.assertEqual((production / 'api/local.php').read_bytes(), b'<?php // unrelated local edit\n')

    def test_rollback_preserves_concurrent_external_change_even_when_report_fails(self):
        workspace, production, plan, commit = self.candidate()
        replace = installer.replace_bytes
        real_atomic = installer.atomic_json
        installed_paths = set()

        def fail_on_receipt_after_external_edit(path, payload):
            if path == production / identity.RELATIVE_PATH:
                (production / 'server-router.php').write_bytes(b'<?php // external hotfix\n')
                raise OSError('simulated receipt write failure')
            replace(path, payload)
            installed_paths.add(path)

        def fail_rollback_reports(path, payload):
            if path.name == 'report.json' and payload.get('status') in ('ROLLING_BACK_CODE_ONLY', 'MANUAL_RECOVERY_REQUIRED', 'CODE_ROLLED_BACK'):
                raise PermissionError('simulated report directory locked')
            return real_atomic(path, payload)

        with patch.object(installer, 'replace_bytes', side_effect=fail_on_receipt_after_external_edit):
            with patch.object(installer, 'atomic_json', side_effect=fail_rollback_reports):
                with self.assertRaises(RuntimeError) as context:
                    installer.install(workspace, plan, commit)

        self.assertIn(production / 'api/new.php', installed_paths)
        self.assertEqual((production / 'server-router.php').read_bytes(), b'<?php // external hotfix\n')
        self.assertFalse((production / 'api/new.php').exists())
        operation = next(plan.glob('deployment-*'))
        self.assertTrue((operation / 'added-files-retained/api/new.php').is_file())
        message = str(context.exception)
        self.assertIn('MANUAL_RECOVERY_REQUIRED', message)
        self.assertIn('simulated receipt write failure', message)
        self.assertIn('Cambio ajeno detectado', message)
        self.assertIn('simulated report directory locked', message)
        self.assertIsInstance(context.exception.__cause__, OSError)

    def test_restore_io_failure_reports_incomplete_recovery_with_both_errors(self):
        workspace, production, plan, commit = self.candidate()
        replace = installer.replace_bytes
        rolling_back = False

        def fail_install_and_restore(path, payload):
            nonlocal rolling_back
            if path == production / identity.RELATIVE_PATH and not rolling_back:
                rolling_back = True
                raise OSError('simulated primary install failure')
            if rolling_back and path == production / 'server-router.php':
                raise OSError('simulated secondary restore failure')
            replace(path, payload)

        with patch.object(installer, 'replace_bytes', side_effect=fail_install_and_restore):
            with self.assertRaises(RuntimeError) as context:
                installer.install(workspace, plan, commit)

        operation = next(plan.glob('deployment-*'))
        self.assertFalse((production / 'api/new.php').exists())
        self.assertTrue((operation / 'added-files-retained/api/new.php').is_file())
        persisted = json.loads((operation / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(persisted['status'], 'MANUAL_RECOVERY_REQUIRED')
        self.assertIn('simulated primary install failure', persisted['installError'])
        self.assertTrue(any('simulated secondary restore failure' in item for item in persisted['rollbackErrors']))
        message = str(context.exception)
        self.assertIn('MANUAL_RECOVERY_REQUIRED', message)
        self.assertIn('simulated primary install failure', message)
        self.assertIn('simulated secondary restore failure', message)
        self.assertIsInstance(context.exception.__cause__, OSError)


if __name__ == '__main__':
    unittest.main()
