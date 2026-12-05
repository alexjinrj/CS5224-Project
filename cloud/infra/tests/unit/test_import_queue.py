import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template
from cdk_nag import AwsSolutionsChecks

from import_queue import ImportQueueStack


@pytest.mark.parametrize('cloud', [False,True])
def test_import_stack_has_isolated_names_and_cannot_start_cloud_compute(cloud):
    app = cdk.App()
    stack = ImportQueueStack(app, 'QueueTest', cloud=cloud)
    cdk.Aspects.of(app).add(AwsSolutionsChecks())
    template = Template.from_stack(stack)
    resources = template.to_json()['Resources']
    assert {r['Type'] for r in resources.values()} <= {
        'AWS::SQS::Queue', 'AWS::SQS::QueuePolicy', 'AWS::CDK::Metadata',
    }
    template.resource_count_is('AWS::SQS::Queue', 2)
    template.has_resource_properties('AWS::SQS::Queue', {
        'QueueName': 'spip-sandbox-cloud-imports' if cloud else 'spip-sandbox-imports', 'SqsManagedSseEnabled': True,
        'ReceiveMessageWaitTimeSeconds': 20, 'VisibilityTimeout': 120,
        'MessageRetentionPeriod': 1209600,
    })
    for resource in resources.values():
        if resource['Type'] == 'AWS::SQS::Queue':
            assert resource['DeletionPolicy'] == 'Retain'
        if resource['Type'] == 'AWS::SQS::QueuePolicy':
            assert resource['Properties']['PolicyDocument']['Statement'][0]['Condition'] == {
                'Bool': {'aws:SecureTransport': 'false'},
            }
