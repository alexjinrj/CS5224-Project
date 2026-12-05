"""Deploy an isolated local or cloud import queue; never starts ECS or RDS.

Local SQLite and cloud PostgreSQL must never share a consumer queue.
The legacy cloud worker must not consume SPIP_IMPORT_V1 messages.
"""
import os

import aws_cdk as cdk
from aws_cdk import aws_sqs as sqs
from cdk_nag import AwsSolutionsChecks, NagSuppressions


class ImportQueueStack(cdk.Stack):
    def __init__(self, scope, construct_id, *, cloud=False, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        name = 'spip-sandbox-cloud-imports' if cloud else 'spip-sandbox-imports'
        dead_letters = sqs.Queue(
            self, 'DeadLetters', queue_name=name+'-dlq',
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            retention_period=cdk.Duration.days(14),
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        queue = sqs.Queue(
            self, 'Imports', queue_name=name,
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            visibility_timeout=cdk.Duration.seconds(120),
            receive_message_wait_time=cdk.Duration.seconds(20),
            retention_period=cdk.Duration.days(14),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dead_letters, max_receive_count=5),
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        NagSuppressions.add_resource_suppressions(dead_letters, [{
            'id': 'AwsSolutions-SQS3',
            'reason': 'This queue is the terminal dead-letter destination for Imports.',
        }])
        cdk.Tags.of(self).add('project', 'SPIP')
        cdk.Tags.of(self).add('purpose', 'cloud-import-runtime' if cloud else 'local-import-development')
        cdk.CfnOutput(self, 'ImportQueueUrl', value=queue.queue_url)
        cdk.CfnOutput(self, 'ImportQueueArn', value=queue.queue_arn)
        cdk.CfnOutput(self, 'DeadLetterQueueUrl', value=dead_letters.queue_url)


if __name__ == '__main__':
    app = cdk.App()
    mode = app.node.try_get_context('import_scope') or 'local'
    if mode not in ('local','cloud'):
        raise ValueError('import_scope must be local or cloud')
    ImportQueueStack(app, 'SpipCloudImportQueueStack' if mode=='cloud' else 'SpipImportQueueStack', cloud=mode=='cloud', env=cdk.Environment(
        account=os.environ.get('CDK_DEFAULT_ACCOUNT'),
        region=os.environ.get('CDK_DEFAULT_REGION', 'ap-southeast-1'),
    ), termination_protection=True)
    cdk.Aspects.of(app).add(AwsSolutionsChecks())
    app.synth()
