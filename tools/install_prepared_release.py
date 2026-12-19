"""Install only a pinned, reviewed code package; never migrate data or run Sheets.

CLI requires production PHP stopped. Original files and a durable operation report
are kept below the private installation plan. No Git checkout/reset or deletions.
An interrupted operation is NOT safe to serve: inspect its report before restart.
"""
import argparse
import json
import os
import re
import socket
import tempfile
from datetime import datetime
from pathlib import Path

import prepare_code_release as release
import release_identity as identity
from storage_transaction import atomic_json


def replace_bytes(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.deploy-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install(workspace, plan, approved_commit, scope_from=None):
    workspace, plan = workspace.resolve(), plan.absolute()
    production = workspace / 'ProyectoFinal/Aplication'
    source = workspace / 'Desarrollo/Aplication'
    if (plan.resolve() != plan or plan.parent != workspace / 'work/installation-plans'):
        raise ValueError('Plan fuera de la zona privada esperada.')
    manifest = json.loads((plan / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('commit') != approved_commit or manifest.get('mode') != 'PREPARATION_ONLY_NO_DEPLOY':
        raise ValueError('El SHA aprobado no coincide con el plan.')
    previous_identity = identity.read(production)
    if identity.digest(previous_identity) != manifest.get('releaseIdentitySha256'):
        raise ValueError('Cambió el comprobante de publicación; regenerar el plan.')
    if manifest.get('deletionsPlanned'):
        raise ValueError('No se admiten eliminaciones.')
    pinned_paths = set(release.git(source, 'ls-tree', '-r', '--name-only', approved_commit).decode().splitlines())
    if {item['path'] for item in manifest['files']} != {name for name in pinned_paths if release.code_path(name)}:
        raise ValueError('El manifiesto no contiene todo el código permitido del commit.')
    if release.git(production, 'rev-parse', 'HEAD').decode().strip() != manifest['productionHead']:
        raise ValueError('Cambió la identidad Git de producción.')
    if release.protected_hashes(workspace, production) != manifest['protectedHashes']:
        raise ValueError('Cambió un dato protegido; regenerar el plan.')
    for directory in (production / 'data', workspace / 'datos/produccion/catalogo', workspace / 'datos/produccion/anime-sync'):
        if (directory / '.transaction.json').exists():
            raise ValueError('Hay una transacción pendiente.')
    payloads, originals, names = {}, {}, set()
    for item in manifest['files']:
        name = item['path']
        if not release.code_path(name) or name.casefold() in names:
            raise ValueError('Ruta no permitida o duplicada.')
        names.add(name.casefold())
        payload = release.read_inside(plan / 'code', name)
        if payload is None or release.digest(payload) != item['sha256']:
            raise ValueError('El paquete fue modificado.')
        if payload != release.git(source, 'show', approved_commit + ':' + name):
            raise ValueError('El contenido no pertenece al commit aprobado.')
        original = release.read_inside(production, name)
        if (release.digest(original) if original is not None else None) != item['expectedProductionSha256']:
            raise ValueError('Cambió un archivo de producción: ' + name)
        payloads[name], originals[name] = payload, original
    for item in manifest['localChanges']:
        current = release.read_inside(production, item['path'])
        if (release.digest(current) if current is not None else None) != item['productionSha256']:
            raise ValueError('Cambió una modificación local.')
    operation = plan / ('deployment-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    operation.mkdir(exist_ok=False)
    # Alcance por commits: conserva diferencias previas ajenas al PR. Ver docs/CI-CD.md.
    scope = set(payloads)
    if scope_from is not None:
        if not re.fullmatch(r'[0-9a-f]{40}', scope_from):
            raise ValueError('El alcance requiere SHA completo de base.')
        release.git(source, 'merge-base', '--is-ancestor', scope_from, approved_commit)
        entries = release.git(source, 'diff', '--name-only', '-z', scope_from, approved_commit).split(b'\0')
        scope = {name.decode('utf-8') for name in entries if name}
        if any(release.code_path(name) and name not in payloads for name in scope):
            raise ValueError('El alcance no admite eliminar codigo.')
        scope &= set(payloads)
    changed = [name for name in payloads if name in scope and payloads[name] != originals[name]]
    identity_path = production / identity.RELATIVE_PATH
    identity_payload = None
    if previous_identity is not None:
        replace_bytes(operation / 'release-identity.previous.json', previous_identity)
    for name in changed:
        if originals[name] is not None:
            replace_bytes(operation / 'originals' / name, originals[name])
            if release.read_inside(operation / 'originals', name) != originals[name]:
                raise RuntimeError('No se verificó el respaldo de código.')
    report = {'status': 'INSTALLING', 'commit': approved_commit,
              'productionGitHeadUnchanged': manifest['productionHead'], 'startedAt': datetime.now().astimezone().isoformat(),
              'changedPaths': changed, 'completedPaths': [], 'dataMigration': False,
              'sheetsStarted': False, 'operation': str(operation), 'scopeFromCommit': scope_from,
              'preservedOutsideScope': [name for name in payloads if name not in scope
                                        and payloads[name] != originals[name]]}
    atomic_json(operation / 'report.json', report)
    try:
        for name in changed:
            if release.read_inside(production, name) != originals[name]:
                raise RuntimeError('El destino cambió durante la instalación.')
            replace_bytes(production / name, payloads[name])
            if release.read_inside(production, name) != payloads[name]:
                raise RuntimeError('No se verificó el archivo instalado.')
            report['completedPaths'].append(name)
            atomic_json(operation / 'report.json', report)
        if release.protected_hashes(workspace, production) != manifest['protectedHashes']:
            raise RuntimeError('Cambió un dato protegido durante la instalación.')
        if release.git(production, 'rev-parse', 'HEAD').decode().strip() != manifest['productionHead']:
            raise RuntimeError('Cambió la identidad Git.')
        for name in payloads:
            expected = payloads[name] if name in scope else originals[name]
            if release.read_inside(production, name) != expected:
                raise RuntimeError('Cambió código durante la instalación: ' + name)
        if identity.read(production) != previous_identity:
            raise RuntimeError('Cambió el comprobante durante la instalación.')
        receipt = identity.create(approved_commit, scope_from, manifest['productionHead'], scope,
                                  payloads, originals, previous_identity, plan.name, operation.name)
        receipt['installedAt'] = datetime.now().astimezone().isoformat()
        identity.validate(receipt)
        identity_payload = (json.dumps(receipt, ensure_ascii=False, indent=2) + '\n').encode()
        report['status'] = 'WRITING_RELEASE_IDENTITY'
        atomic_json(operation / 'report.json', report)
        replace_bytes(identity_path, identity_payload)
        if identity.read(production) != identity_payload:
            raise RuntimeError('No se verificó el comprobante de publicación.')
        report['releaseIdentity'] = {'path': str(identity_path), 'sha256': identity.digest(identity_payload),
                                     'previousSha256': identity.digest(previous_identity)}
        report.update(status='CODE_INSTALLED_DATA_UNCHANGED', finishedAt=datetime.now().astimezone().isoformat(),
                      protectedFilesUnchanged=len(manifest['protectedHashes']), packageFiles=len(payloads))
        atomic_json(operation / 'report.json', report)
    except Exception as install_error:
        report['installError'] = f'{type(install_error).__name__}: {install_error}'
        rollback_errors, report_errors = [], []

        def save_report(status):
            report['status'] = status
            try:
                atomic_json(operation / 'report.json', report)
            except Exception as error:
                report_errors.append(f'{type(error).__name__}: {error}')

        save_report('ROLLING_BACK_CODE_ONLY')
        if identity_payload is not None:
            try:
                current_identity = identity.read(production)
                if current_identity != previous_identity:
                    if current_identity != identity_payload:
                        raise RuntimeError('Cambio ajeno del comprobante; rollback detenido.')
                    if previous_identity is None:
                        retained = operation / 'added-files-retained' / identity.RELATIVE_PATH
                        retained.parent.mkdir(parents=True, exist_ok=True)
                        if not identity_path.resolve().is_relative_to(production) or not retained.resolve().is_relative_to(operation):
                            raise RuntimeError('Frontera de recuperación del comprobante inválida.')
                        os.replace(identity_path, retained)
                    else:
                        replace_bytes(identity_path, previous_identity)
                    if identity.read(production) != previous_identity:
                        raise RuntimeError('No se verificó la restauración del comprobante.')
            except Exception as error:
                rollback_errors.append(f'{identity.RELATIVE_PATH}: {type(error).__name__}: {error}')
        for name in reversed(changed):
            try:
                current = release.read_inside(production, name)
                if current == originals[name]:
                    continue
                if current != payloads[name]:
                    raise RuntimeError('Cambio ajeno detectado; no se sobrescribe durante rollback.')
                if originals[name] is None:
                    retained = operation / 'added-files-retained' / name
                    retained.parent.mkdir(parents=True, exist_ok=True)
                    if not (production / name).resolve().is_relative_to(production) or not retained.resolve().is_relative_to(operation):
                        raise RuntimeError('Frontera de recuperación inválida.')
                    os.replace(production / name, retained)  # Recoverable move, not deletion.
                else:
                    replace_bytes(production / name, originals[name])
                if release.read_inside(production, name) != originals[name]:
                    raise RuntimeError('No se verificó la restauración de código.')
            except Exception as error:
                rollback_errors.append(f'{name}: {type(error).__name__}: {error}')
        if rollback_errors:
            report['rollbackErrors'] = rollback_errors
            if report_errors:
                report['reportErrors'] = report_errors
            save_report('MANUAL_RECOVERY_REQUIRED')
            details = (f'Rollback incompleto (MANUAL_RECOVERY_REQUIRED). '
                       f'Error original: {report["installError"]}. '
                       f'Errores de restauración: {"; ".join(rollback_errors)}')
            if report_errors:
                details += f'. Errores de informe: {"; ".join(report_errors)}'
            raise RuntimeError(details) from install_error
        if report_errors:
            report['reportErrors'] = report_errors
        save_report('CODE_ROLLED_BACK')
        if report_errors:
            install_error.add_note('Código revertido; falló escritura de report.json: ' + '; '.join(report_errors))
        raise
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--apply-approved-commit', required=True)
    parser.add_argument('--reviewed-local-changes', action='store_true', required=True)
    parser.add_argument('--scope-from', help='SHA base revisado: instalar solo archivos cambiados desde esa base.')
    args = parser.parse_args()
    workspace = Path(__file__).resolve().parents[3]
    if workspace != Path('C:/Users/Alvar/Projects/Altoids'):
        raise SystemExit('Solo instalación migrada en C:, nunca la copia G:.')
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(('127.0.0.1', 8091)) == 0:
            raise SystemExit('Detener y verificar el PHP de producción antes de instalar.')
    result = install(workspace, args.plan, args.apply_approved_commit, args.scope_from)
    print(json.dumps({key: result[key] for key in ('status', 'commit', 'operation', 'packageFiles', 'protectedFilesUnchanged')}))


if __name__ == '__main__':
    main()
