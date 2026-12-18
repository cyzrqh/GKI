"""Expand only selected managers; bound each GitHub matrix to 256 jobs."""
from __future__ import annotations

import argparse
import json
import os

from manager_variants import selected_managers

MATRIX_LIMIT = 256
# Six managers across the full GKI catalog (including LTS) need three batches.
KERNEL_BATCHES = ('kernel_primary', 'kernel_overflow', 'kernel_extra')


def expand(matrix: dict, selection: str, resolution: dict | None = None) -> list[dict]:
    if resolution is None:
        variants = selected_managers(selection)
    else:
        from resolve_manager_selection import active_managers
        variants = active_managers(selection, resolution)
    if not isinstance(matrix, dict) or set(matrix) != {'include'} or not isinstance(matrix['include'], list):
        raise ValueError('Expected a verified include-only build matrix')
    rows = matrix['include']
    if any(not isinstance(row, dict) or 'variant' in row for row in rows):
        raise ValueError('A native matrix must not supply a manager routing field')
    return [{**row, 'variant': variant} for variant in variants for row in rows]


def layout(kernel: dict, ddk: dict, selection: str, resolution: dict | None = None) -> dict:
    targets = expand(kernel, selection, resolution)
    modules = expand(ddk, selection, resolution)
    if (not modules or len(modules) > MATRIX_LIMIT or len(kernel['include']) > MATRIX_LIMIT
            or len(targets) > MATRIX_LIMIT * len(KERNEL_BATCHES)):
        raise ValueError('Selected build matrix exceeds the reviewed job limits')
    # Empty fallback matrices are never executed: their job-level gates run
    # before matrix evaluation. They still must be syntactically valid.
    result = {'ddk_build_matrix': {'include': modules}}
    for index, name in enumerate(KERNEL_BATCHES):
        start = index * MATRIX_LIMIT
        batch = targets[start:start + MATRIX_LIMIT]
        result[name] = {'include': batch or [{}]}
        if index:
            result[name.removeprefix('kernel_') + '_count'] = str(len(batch))
    return result


def native_work(matrix: dict, routing: str, adopted: set[str]) -> dict:
    if (not isinstance(matrix, dict) or set(matrix) != {'include'}
            or not isinstance(rows := matrix['include'], list) or len(rows) > 256
            or any(not isinstance(row, dict) or not isinstance(row.get(routing), str)
                   or not row[routing] for row in rows)):
        raise ValueError('Expected a complete routed native build matrix')
    required = [row for row in rows if row[routing] not in adopted]
    return {'native_count': str(len(required)), 'native_matrix': {'include': required or [{}]}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-only', choices=('variant', 'slot'))
    args = parser.parse_args()
    if args.native_only:
        result = native_work(json.loads(os.environ['NATIVE_MATRIX']), args.native_only,
                             set(os.environ['ADOPTED'].split()))
    else:
        result = layout(json.loads(os.environ['KERNEL_MATRIX'] or '{"include":[]}'),
                        json.loads(os.environ['DDK_MATRIX']), os.environ['MANAGER_SELECTION'],
                        json.loads(os.environ['MANAGER_RESOLUTION']) if os.environ.get('MANAGER_RESOLUTION') else None)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        for key, value in result.items():
            output.write(key + '=' + (value if isinstance(value, str) else json.dumps(value, separators=(',', ':'))) + '\n')


if __name__ == '__main__':
    main()
