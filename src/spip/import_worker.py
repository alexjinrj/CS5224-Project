"""Separate AWS SQS worker for the local SQL import/statistics runtime.

Local processes share SPIP_LOCAL_DATABASE; ECS uses the PostgreSQL runtime.
Each datastore has its own SQS queue. Cloud workers never fall back to SQLite.
"""
import argparse
import json
import logging
import os
import signal
import threading
import time

from botocore.exceptions import BotoCoreError, ClientError

from .datastore import build_data_source
from .import_pipeline import process_import, UploadJobs, validate_envelope
from .jobs import JobQueue
from .local_store import LocalStore


def reconcile_dlq(client, url, jobs):
    """One bounded batch; never purge unknown records or fail a live owner."""
    response = client.receive_message(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=0)
    removed = 0
    for message in response.get('Messages', []):
        try:
            envelope = json.loads(message['Body'])
            validate_envelope(envelope)
        except (ValueError, KeyError):
            logging.error('Malformed import DLQ record retained: %s', message.get('MessageId'))
            continue
        if jobs.settle(envelope, dead_letter=True):
            client.delete_message(QueueUrl=url, ReceiptHandle=message['ReceiptHandle'])
            removed += 1
    return removed


def consume(queue, store, metrics, rules, once=False, stop=None, poll_seconds=20, dlq_url=None):
    client = queue.client
    store.prepare_statistics(metrics, rules)
    stop = stop or threading.Event()
    jobs = UploadJobs(store)
    next_reconcile = 0
    while not stop.is_set():
        try:
            if dlq_url and time.monotonic() >= next_reconcile:
                next_reconcile = time.monotonic() + 60
                reconcile_dlq(client, dlq_url, jobs)
            jobs.dispatch(queue)  # recover even while the API process is down
        except Exception:
            logging.exception('Import outbox/DLQ maintenance failed; SQL work is retained')
            if once:
                raise
            stop.wait(3)
        try:
            response = client.receive_message(QueueUrl=queue.queue_url, MaxNumberOfMessages=1,
                                              WaitTimeSeconds=poll_seconds, VisibilityTimeout=120)
        except (BotoCoreError, ClientError):
            logging.exception('SQS receive failed; retrying independently of the API')
            if once:
                raise
            stop.wait(3)
            continue
        for message in response.get('Messages', []):
            done = threading.Event()
            thread = None
            def heartbeat(envelope, token, receipt=message['ReceiptHandle'], stop=done):
                while not stop.wait(30):
                    try:
                        if not jobs.renew(envelope['tenant_id'], envelope['job_id'], token):
                            return
                        client.change_message_visibility(QueueUrl=queue.queue_url, ReceiptHandle=receipt, VisibilityTimeout=120)
                    except Exception:
                        logging.exception('Unable to extend import SQL lease / SQS visibility')
            try:
                envelope = json.loads(message['Body'])
                def on_claim(token):
                    nonlocal thread
                    thread = threading.Thread(target=heartbeat, args=(envelope, token), daemon=True)
                    thread.start()
                process_import(store, envelope, metrics, rules, on_claim=on_claim)
                # Includes durable parking of legacy out-of-order deliveries.
                # Never spend the SQS receive budget just waiting for a tenant.
                if jobs.settle(envelope):
                    client.delete_message(QueueUrl=queue.queue_url, ReceiptHandle=message['ReceiptHandle'])
            except Exception:
                logging.exception('SQS import delivery failed; leaving for redelivery')
            finally:
                done.set()
                if thread is not None:
                    thread.join(timeout=5)
        if once:
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--reconcile-dlq', action='store_true', help='Reconcile one batch from SPIP_IMPORT_DLQ_URL, then exit')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    url = os.environ.get('SPIP_IMPORT_QUEUE_URL')
    if not url:
        parser.error('SPIP_IMPORT_QUEUE_URL must name the AWS SQS import queue')
    store = build_data_source()
    if not isinstance(store, LocalStore):
        parser.error('An SQL runtime (local SQLite or cloud PostgreSQL) is required')
    dlq_url = os.environ.get('SPIP_IMPORT_DLQ_URL')
    if args.reconcile_dlq:
        if not dlq_url:
            parser.error('SPIP_IMPORT_DLQ_URL must name the dedicated import dead-letter queue')
        reconcile_dlq(JobQueue(url).client, dlq_url, UploadJobs(store))
        return
    poll = int(os.environ.get('SPIP_IMPORT_POLL_SECONDS', 20))
    if not 1 <= poll <= 20:
        parser.error('SPIP_IMPORT_POLL_SECONDS must be between 1 and 20')
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    consume(JobQueue(url), store, os.environ.get('SPIP_METRICS', 'config/metrics.yaml'),
            os.environ.get('SPIP_RULES', 'config/peer_rules.yaml'), args.once, stop, poll, dlq_url)


if __name__ == '__main__':
    main()
