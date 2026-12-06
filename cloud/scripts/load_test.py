"""Bounded authenticated API/upload load test; JSON timings contain no credentials."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit, quote
from urllib.request import Request, urlopen
import uuid


def request(url, token=None, payload=None, method='GET', headers=None, timeout=60):
    h = dict(headers or {})
    if method != 'PUT':
        h.setdefault('Accept-Encoding', 'gzip')  # as browsers do; large catalogues need it
    if token:
        h['Authorization'] = 'Bearer ' + token
    if isinstance(payload, dict):
        payload = json.dumps(payload).encode()
        h['Content-Type'] = 'application/json'
    try:
        with urlopen(Request(url, data=payload, headers=h, method=method), timeout=timeout) as r:
            body = r.read()
            if r.headers.get('Content-Encoding') == 'gzip':
                body = gzip.decompress(body)
            return r.status, json.loads(body) if body and method != 'PUT' else {}, r.headers
    except HTTPError as e:
        # Never include response bodies or signed URLs in the report.
        raise RuntimeError(f'HTTP {e.code}') from None


def summary(rows):
    values = sorted(r['seconds'] for r in rows if r['success'])
    return {'total': len(rows), 'successful': len(values), 'failed': len(rows)-len(values),
            'p50_seconds': values[math.ceil(len(values)*.5)-1] if values else None,
            'p95_seconds': values[math.ceil(len(values)*.95)-1] if values else None,
            'max_seconds': max(values) if values else None}


def upload_file(base, token, a, row):
    """Current cloud flow: presign, versioned S3 PUT, confirm, then poll the import."""
    body = a.file.read_bytes()
    started = time.monotonic()
    _, reservation, _ = request(base + '/uploads', token, {'size': len(body)}, 'POST')
    signed = urlsplit(reservation['upload_url'])
    if signed.scheme != 'https' or not signed.hostname or not signed.hostname.endswith('.amazonaws.com'):
        raise RuntimeError('Unexpected upload destination')
    _, _, headers = request(reservation['upload_url'], payload=body, method='PUT', timeout=a.timeout,
                            headers={'Content-Type': 'text/csv', 'Content-Length': str(len(body))})
    version = headers.get('x-amz-version-id')
    if not version:
        raise RuntimeError('S3 did not return a VersionId')
    row['upload_seconds'] = round(time.monotonic() - started, 3)
    confirm = time.monotonic()
    source = {'key': reservation['key'], 'version_id': version, 'filename': a.file.name,
              'sha256': hashlib.sha256(body).hexdigest(), 'size': len(body)}
    _, job, _ = request(base + '/imports/s3', token, source, 'POST', {'Idempotency-Key': str(uuid.uuid4())})
    row['accepted_seconds'] = round(time.monotonic() - confirm, 3)
    row['job_id'] = job['job_id']
    deadline = time.monotonic() + a.timeout
    queued_until = None
    while time.monotonic() < deadline:
        _, state, _ = request(base + '/imports/' + quote(job['job_id'], safe=''), token)
        row['job_status'] = state['status']
        if state['status'] != 'QUEUED' and queued_until is None:
            queued_until = time.monotonic()
        if state['status'] == 'SUCCEEDED':
            summary_ = state.get('summary') or {}
            row['import_summary'] = {k: summary_.get(k) for k in ('inserted', 'updated', 'duplicates', 'target_count')}
            break
        if state['status'] == 'FAILED':
            raise RuntimeError('Import failed: ' + str(state.get('error') or 'unknown')[:200])
        time.sleep(1)
    else:
        raise RuntimeError('Polling deadline exceeded; job may still be running')
    finished = time.monotonic()
    row['queued_seconds'] = round((queued_until or finished) - confirm - row['accepted_seconds'], 3)
    row['processing_seconds'] = round(finished - confirm - row['accepted_seconds'], 3)
    row['end_to_end_seconds'] = round(finished - started, 3)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode', choices=['api', 'upload'])
    p.add_argument('--base-url', default=os.environ.get('SPIP_API_BASE_URL'), required=not os.environ.get('SPIP_API_BASE_URL'),
                   help='API base, e.g. https://<distribution>.cloudfront.net/api (default: $SPIP_API_BASE_URL)')
    p.add_argument('--requests', type=int, default=20)
    p.add_argument('--concurrency', type=int, default=4)
    p.add_argument('--path', default='/entities?scope=asset')
    p.add_argument('--file', type=Path)
    p.add_argument('--timeout', type=int, default=600)
    p.add_argument('--target-seconds', type=float, default=300)
    p.add_argument('--output', type=Path, default=Path('load-test-results.json'))
    a = p.parse_args()
    if not 1 <= a.requests <= 10000 or not 1 <= a.concurrency <= 100 or not 1 <= a.timeout <= 780:
        p.error('Use requests 1–10000, concurrency 1–100, timeout 1–780 seconds')
    if urlsplit(a.base_url).scheme != 'https' or not a.path.startswith('/') or a.path.startswith('//'):
        p.error('Use an HTTPS API base and relative API path')
    token = os.environ.get('SPIP_TEST_TOKEN', '').strip()
    if not token:
        p.error('Set SPIP_TEST_TOKEN to a test tenant access token; never pass it on the command line')
    if a.mode == 'upload' and (not a.file or not a.file.is_file()):
        p.error('Upload requires --file with a test-tenant CSV')
    base = a.base_url.rstrip('/')
    # Fail before generating traffic if authorization/membership is invalid.
    request(base + '/entities?scope=asset', token)

    def run(index):
        started = time.monotonic()
        row = {'index': index, 'success': False}
        try:
            if a.mode == 'api':
                request(base + a.path, token)
            else:
                upload_file(base, token, a, row)
            row['success'] = True
        except Exception as e:
            row['error'] = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        row['seconds'] = round(time.monotonic()-started, 3)
        return row

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=a.concurrency) as pool:
        rows = list(pool.map(run, range(a.requests)))
    result = summary(rows)
    result.update(mode=a.mode, concurrency=a.concurrency, elapsed_seconds=time.monotonic()-start,
                  file_bytes=a.file.stat().st_size if a.mode == 'upload' else None, samples=rows)
    result['passed'] = result['failed'] == 0 and result['p95_seconds'] <= a.target_seconds
    a.output.write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k != 'samples'}, indent=2))
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
