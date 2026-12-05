"""Local stress tools: generate unique CSV observations, load API, or import a file.

Examples and interpretation: tests/README.md. Generated output is gitignored.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import math
from pathlib import Path
import time
from urllib.parse import urlsplit

OUTPUT = Path('tests/user/output')


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return number


def generate(rows, output):
    with Path('tests/user/data/tower_a.csv').open(newline='', encoding='utf-8') as source:
        reader = csv.DictReader(source)
        columns, template = reader.fieldnames, next(reader)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for index in range(rows):
            value = str(100 + index % 200)
            writer.writerow(dict(template, entity_id=f'USER_STRESS_{index:07d}',
                entity_name=f'User Stress Tower {index:07d}', postal_code='', reporting_year=2025,
                standardised_value=value, raw_value=value, canonical_unit='kWh/m2/yr', raw_unit='kWh/m2/yr',
                source_reference='SYNTHETIC_STRESS_TEST_NOT_REAL_DATA', source_location=f'{output}#row={index+2}',
                boundary_note='Fictional standalone unit for stress testing only.'))
    return {'file': str(output), 'rows': rows, 'unique_observation_keys': rows,
            'file_bytes': output.stat().st_size}


def run_load(args):
    import httpx

    count = args.requests if args.mode == 'api' else 1
    concurrency = args.concurrency if args.mode == 'api' else 1
    with httpx.Client(base_url=args.base_url.rstrip('/') + '/', timeout=args.timeout,
                      trust_env=False, limits=httpx.Limits(max_connections=concurrency)) as client:
        def request(index):
            started = time.monotonic()
            sample = {'index': index, 'success': False}
            try:
                if args.mode == 'api':
                    response = client.get(args.path.lstrip('/'))
                else:
                    with args.file.open('rb') as stream:
                        response = client.post('imports', files={'file': (args.file.name, stream, 'text/csv')})
                sample['http_status'] = response.status_code
                response.raise_for_status()
                body = response.json()
                if args.mode == 'import':
                    if response.status_code != 202 or 'job_id' not in body:
                        raise ValueError('unexpected import response')
                    sample['accepted_seconds'] = time.monotonic() - started
                    sample['job_id'] = body['job_id']
                    if not args.no_wait:
                        deadline = time.monotonic() + args.timeout
                        while time.monotonic() < deadline:
                            state = client.get('imports/' + body['job_id'])
                            state.raise_for_status()
                            state = state.json()
                            if state['status'] == 'FAILED':
                                raise ValueError('Asynchronous import failed: ' + (state.get('error') or 'unknown error'))
                            if state['status'] == 'SUCCEEDED':
                                summary = state['summary']
                                sample['import_summary'] = {key: summary[key] for key in ('inserted', 'updated', 'duplicates', 'target_count')}
                                sample['processing_seconds'] = time.monotonic() - started - sample['accepted_seconds']
                                break
                            time.sleep(.25)
                        else:
                            raise ValueError('Task is still pending; check job_id for its eventual result')
                sample['success'] = True
            except (httpx.HTTPError, OSError, ValueError) as error:
                sample['error'] = type(error).__name__
            sample['seconds'] = time.monotonic() - started
            return sample

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            samples = list(pool.map(request, range(count)))
        elapsed = time.monotonic() - started
    successful = sorted(item['seconds'] for item in samples if item['success'])
    p95 = successful[math.ceil(len(successful) * .95) - 1] if successful else None
    result = {'mode': args.mode, 'requests': count, 'concurrency': concurrency,
              'successful': len(successful), 'failed': count - len(successful),
              'error_rate': (count - len(successful)) / count,
              'elapsed_seconds': elapsed, 'successful_requests_per_second': len(successful) / elapsed,
              'p50_seconds': successful[math.ceil(len(successful) * .5) - 1] if successful else None,
              'p95_seconds': p95, 'latency_population': 'successful requests only',
              'max_p95_seconds': args.max_p95,
              'passed': len(successful) == count and (args.max_p95 is None or p95 <= args.max_p95),
              'samples': samples}
    if args.mode == 'import':
        result.update(file=str(args.file), file_bytes=args.file.stat().st_size, automatic_statistics_update=True,
                      waited_for_completion=not args.no_wait)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in result.items() if key != 'samples'}, indent=2))
    return 0 if result['passed'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    generator = commands.add_parser('generate', help='write a synthetic CSV with distinct entity IDs')
    generator.add_argument('--rows', type=positive, default=50000)
    generator.add_argument('--output', type=Path, default=OUTPUT / 'stress.csv')
    for mode in ('api', 'import'):
        command = commands.add_parser(mode)
        command.add_argument('--base-url', default='http://127.0.0.1:8000')
        command.add_argument('--timeout', type=positive, default=120)
        command.add_argument('--max-p95', type=float)
        command.add_argument('--output', type=Path, default=OUTPUT / f'{mode}.json')
        if mode == 'api':
            command.add_argument('--requests', type=positive, default=100)
            command.add_argument('--concurrency', type=positive, default=8)
            command.add_argument('--path', default='/entities?scope=asset')
        else:
            command.add_argument('--file', type=Path, required=True)
            command.add_argument('--no-wait', action='store_true', help='measure acceptance only, not worker completion')
    args = parser.parse_args()
    if args.mode == 'generate':
        print(json.dumps(generate(args.rows, args.output), indent=2))
        return 0
    url = urlsplit(args.base_url)
    if url.scheme not in {'http', 'https'} or url.hostname not in {'localhost', '127.0.0.1', '::1'}:
        parser.error('This tool targets the local runtime; use a localhost base URL')
    if url.query or url.fragment or url.username or url.password:
        parser.error('Use a plain local API base URL')
    if args.max_p95 is not None and (not math.isfinite(args.max_p95) or args.max_p95 <= 0):
        parser.error('--max-p95 must be finite and positive')
    if args.mode == 'api' and (not args.path.startswith('/') or args.path.startswith('//') or '://' in args.path):
        parser.error('--path must be relative to the API base, starting with /')
    if args.mode == 'import' and not args.file.is_file():
        parser.error('--file must exist')
    return run_load(args)


if __name__ == '__main__':
    raise SystemExit(main())
