"""Restore official split SQL dumps into new databases; retain image backups."""

import importlib.util
from contextlib import closing
import json
import os
import re
from pathlib import Path
import subprocess
import zipfile

import psycopg2
from psycopg2 import sql


ROOT = Path(__file__).resolve().parents[2]


def connect(database='postgres'):
    conn = psycopg2.connect(host='127.0.0.1', port=55432, user='root', password='123123', dbname=database)
    conn.autocommit = True
    return conn


def main():
    spec = importlib.util.spec_from_file_location('official_metadata', ROOT / 'external/BIRD-Interact/env/check_db_metadata.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    archive = ROOT / 'runs/bird_interact_20261027/public_download_audit_r1/official_database_bundle.zip'
    summary = []
    with zipfile.ZipFile(archive) as bundle, closing(connect()) as admin:
        for base, expected in module.EXPECTED_DATABASES_LITE.items():
            name = base + '_public_restore_20261027_v2'
            template = base + '_template'
            backup = base + '_image_backup_20261027'
            with admin.cursor() as cur:
                cur.execute('SELECT datname FROM pg_database WHERE datname IN (%s,%s,%s)', (name, template, backup))
                present = {row[0] for row in cur.fetchall()}
                if backup in present and template in present:
                    name = template
                    restored = True
                else:
                    restored = False
                    if name not in present:
                        cur.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0 OWNER root').format(sql.Identifier(name)))
            prefix = 'livesqlbench-base-lite-dumps/' + template + '/'
            names = [n for n in bundle.namelist() if n.startswith(prefix) and n.endswith('.sql')]
            full = prefix + base + '_full.sql'
            with closing(connect(name)) as existing, existing.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public'")
                populated = cur.fetchone()[0] > 0
            if not restored and not populated:
                if full in names:
                    selected = [full]
                else:
                    selected = sorted(names, key=lambda n: (not n.endswith('/enum_definitions.sql'), n))
                regular, foreign_keys, commented_types, actual_types = [], [], {}, {}
                for member in selected:
                    content = bundle.read(member).decode('utf-8').replace('\r\n', '\n')
                    for definition in re.findall(r'^[ \t]*CREATE TYPE [^;]+;', content, flags=re.MULTILINE):
                        actual_types[definition.split()[2]] = definition.strip()
                    content = re.sub(r'^[ \t]*CREATE TYPE [^;]+;', '', content, flags=re.MULTILINE)
                    content = re.sub(r'^[ \t]*DROP TYPE [^;]+;', '', content, flags=re.MULTILINE)
                    for definition in re.findall(r'^--\s+(CREATE TYPE public\.[^\n]+;)$', content, flags=re.MULTILINE):
                        commented_types[definition.split()[2]] = definition
                    for section in re.split(r'(?=^--\n-- Name:)', content, flags=re.MULTILINE):
                        destination = foreign_keys if '; Type: FK CONSTRAINT;' in '\n'.join(section.splitlines()[:3]) else regular
                        destination.append(section)
                definitions = list(actual_types.values()) + [value for key, value in commented_types.items() if key not in actual_types]
                combined = '\n'.join(definitions + regular + foreign_keys).encode()
                result = subprocess.run(['psql', '-h', '127.0.0.1', '-p', '55432', '-U', 'root', '-d', name,
                                         '-v', 'ON_ERROR_STOP=1', '--single-transaction', '-q'], input=combined,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env={**os.environ, 'PGPASSWORD': '123123'}, timeout=180)
                if result.returncode:
                    raise RuntimeError(template + ': ' + result.stderr.decode(errors='replace')[-1500:])
            with closing(connect(name)) as conn, conn.cursor() as cur:
                cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
                tables = {row[0] for row in cur.fetchall()}
                wanted = set(expected.split())
                if tables != wanted:
                    raise ValueError(f'{base}: expected {wanted}, actual {tables}')
                rows = {}
                for table in sorted(tables):
                    cur.execute(sql.SQL('SELECT count(*) FROM public.{}').format(sql.Identifier(table)))
                    rows[table] = cur.fetchone()[0]
            if not restored:
                with admin.cursor() as cur:
                    if template in present:
                        cur.execute(sql.SQL('ALTER DATABASE {} RENAME TO {}').format(sql.Identifier(template), sql.Identifier(backup)))
                    cur.execute(sql.SQL('ALTER DATABASE {} RENAME TO {}').format(sql.Identifier(name), sql.Identifier(template)))
            summary.append({'database': template, 'tables': len(tables), 'rows': rows, 'archive_members': names})
            print(json.dumps({'database': template, 'tables': len(tables), 'rows': sum(rows.values())}), flush=True)
    output = ROOT / 'runs/bird_interact_20261027/database_restoration.json'
    output.write_text(json.dumps(summary, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
