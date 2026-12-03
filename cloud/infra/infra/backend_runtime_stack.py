"""Optional real-image API/worker runtime; JWT-protected routes only."""
from aws_cdk import (
    CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack, Fn,
    aws_apigatewayv2 as gateway, aws_apigatewayv2_authorizers as auth,
    aws_apigatewayv2_integrations as integrations, aws_ec2 as ec2,
    aws_ecs as ecs, aws_elasticloadbalancingv2 as elb, aws_logs as logs,
    aws_cloudwatch_actions as alarm_actions,
    aws_cloudwatch as cloudwatch, aws_applicationautoscaling as scaling,
    aws_kms as kms, aws_s3 as s3, aws_secretsmanager as sm, aws_sqs as sqs, aws_ecr as ecr,
)
from constructs import Construct
from .backend_config import BackendConfig
from .backend_data_stack import BackendDataStack


class BackendRuntimeStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, data: BackendDataStack,
                 config: BackendConfig, **kwargs):
        config.validate_runtime()
        super().__init__(scope, construct_id, **kwargs)
        image_digests = {
            name: CfnParameter(self, name.title() + "ImageDigest", type="String",
                default=image.split("@")[1], allowed_pattern=r"sha256:[a-f0-9]{64}",
                description="Immutable application image; retain the previous value on infrastructure updates.")
            for name, image in [("api", config.api_image), ("worker", config.worker_image)]
        }
        api_sg = ec2.SecurityGroup.from_security_group_id(
            self, "ApiIngressTarget", data.api_sg.security_group_id
        )
        # Import grant targets into this stack so IAM grants cannot create
        # reverse dependencies from retained data resources to runtime roles.
        key = kms.Key.from_key_arn(self, "DataKeyRef", data.key.key_arn)
        public_bucket = s3.Bucket.from_bucket_attributes(
            self, "PublicBucketRef", bucket_arn=data.public_bucket.bucket_arn, encryption_key=key)
        tenant_bucket = s3.Bucket.from_bucket_attributes(
            self, "TenantBucketRef", bucket_arn=data.tenant_bucket.bucket_arn, encryption_key=key)
        queue = sqs.Queue.from_queue_attributes(
            self, "QueueRef", queue_arn=data.queue.queue_arn, queue_url=data.queue.queue_url, key_arn=key.key_arn)
        public_secret = sm.Secret.from_secret_attributes(
            self, "PublicCredentialsRef", secret_complete_arn=data.credentials["public_reader"].secret_arn,
            encryption_key=key)
        tenant_secret = sm.Secret.from_secret_attributes(
            self, "TenantCredentialsRef", secret_complete_arn=data.credentials["tenant_app"].secret_arn,
            encryption_key=key)
        environment = {
            "AWS_REGION": self.region, "SPIP_DB_HOST": data.database.db_instance_endpoint_address,
            "SPIP_PUBLIC_DATA_BUCKET": data.public_bucket.bucket_name,
            "SPIP_TENANT_DATA_BUCKET": data.tenant_bucket.bucket_name,
            "SPIP_JOB_QUEUE_URL": data.queue.queue_url, "SPIP_JOB_DLQ_URL": data.dlq.queue_url,
            "SPIP_UPLOAD_URL_TTL_SECONDS": str(config.upload_url_ttl_seconds),
            "SPIP_ALLOWED_ORIGINS": ",".join(config.allowed_origins),
            "SPIP_JWT_ISSUER": config.jwt_issuer, "SPIP_JWT_AUDIENCE": ",".join(config.jwt_audience),
            "SPIP_AUTH_ENABLED": "true", "SPIP_AUTH_ISSUER": config.jwt_issuer,
            "SPIP_AUTH_CLIENT_ID": config.jwt_audience[0], "SPIP_AUTH_SCOPE": config.authorization_scopes[0],
            "SPIP_API_PREFIX": "", "SPIP_JOB_LEASE_SECONDS": str(config.job_lease_seconds),
            "PGSSLROOTCERT": "/opt/spip-cloud/rds-ca.pem",
        }
        secrets = {
            "SPIP_PUBLIC_DB_CREDENTIALS": ecs.Secret.from_secrets_manager(public_secret),
            "SPIP_TENANT_DB_CREDENTIALS": ecs.Secret.from_secrets_manager(tenant_secret),
        }
        self.api_task = ecs.FargateTaskDefinition(self, "ApiTask", cpu=256, memory_limit_mib=512)
        self.worker_task = ecs.FargateTaskDefinition(self, "WorkerTask", cpu=config.worker_cpu, memory_limit_mib=config.worker_memory_mib)
        import re
        for name, task, image, command in [
            ("api", self.api_task, config.api_image,
             ["python", "-m", "uvicorn", "spip.api:app", "--host", "0.0.0.0", "--port", "8000"]),
            ("worker", self.worker_task, config.worker_image, list(config.worker_command)),
        ]:
            group = logs.LogGroup(self, f"{name}Log", encryption_key=key,
                                  retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.RETAIN)
            account, region, repository, digest = re.fullmatch(
                r"(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com/(.+)@(sha256:[a-f0-9]{64})", image
            ).groups()
            image_repository = ecr.Repository.from_repository_attributes(
                self, f"{name}ImageRepository", repository_name=repository,
                repository_arn=f"arn:{self.partition}:ecr:{region}:{account}:repository/{repository}")
            container_environment = dict(environment)
            if name == "worker" and config.persist_uploads:
                container_environment["SPIP_PERSIST_UPLOADS"] = "1"
            container = task.add_container(
                name, image=ecs.ContainerImage.from_registry(
                    image_repository.repository_uri + "@" + image_digests[name].value_as_string),
                entry_point=["python", "/opt/spip-cloud/entrypoint.py"], command=command,
                environment=container_environment, secrets=secrets,
                logging=ecs.LogDrivers.aws_logs(stream_prefix=name, log_group=group),
            )
            image_repository.grant_pull(task.execution_role)
            if name == "api":
                container.add_port_mappings(ecs.PortMapping(container_port=8000))
        public_bucket.grant_read(self.api_task.task_role)
        key.grant_decrypt(self.api_task.execution_role)
        key.grant_decrypt(self.worker_task.execution_role)
        public_bucket.grant_read(self.worker_task.task_role)
        # Tenant-data access is granted explicitly rather than through
        # Bucket.grant_read/grant_put, because those always attach an
        # unscoped s3:ListBucket on the whole bucket. A shared task role
        # that can ListBucket without an s3:prefix condition can enumerate
        # every tenant's directory names under tenants/ (a cross-tenant
        # metadata leak), even though object reads are prefix-scoped and the
        # backend additionally enforces owns_upload_key + Postgres RLS.
        # Object Get/Put keep the exact prefixes used before; only the
        # ability to LIST across tenants is removed.
        self._grant_tenant_object_access(
            tenant_bucket, key,
            api_read=["tenants/*/uploads/*", "tenants/*/jobs/*"],
            api_write=["tenants/*/uploads/*"],
            worker_read=["tenants/*/uploads/*"],
            worker_write=["tenants/*/jobs/*"],
        )
        queue.grant_send_messages(self.api_task.task_role)
        queue.grant_consume_messages(self.worker_task.task_role)

        self.api_service = api_service = ecs.FargateService(
            self, "ApiService", cluster=data.cluster, task_definition=self.api_task,
            desired_count=None if config.autoscaling_enabled else 1, min_healthy_percent=100, max_healthy_percent=200, assign_public_ip=True, security_groups=[api_sg],
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            health_check_grace_period=Duration.seconds(60),
        )
        self.worker_service = ecs.FargateService(
            self, "WorkerService", cluster=data.cluster, task_definition=self.worker_task,
            desired_count=None if config.autoscaling_enabled else 1, min_healthy_percent=100, max_healthy_percent=200, assign_public_ip=True, security_groups=[data.worker_sg],
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
        )
        link_sg = ec2.SecurityGroup(self, "VpcLinkSecurityGroup", vpc=data.vpc)
        alb_sg = ec2.SecurityGroup(self, "AlbSecurityGroup", vpc=data.vpc)
        alb_sg.add_ingress_rule(link_sg, ec2.Port.tcp(80), "HTTP API VPC link only")
        api_sg.add_ingress_rule(alb_sg, ec2.Port.tcp(8000), "Internal ALB only")
        balancer = elb.ApplicationLoadBalancer(
            self, "InternalAlb", vpc=data.vpc, internet_facing=False, security_group=alb_sg,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
        )
        listener = balancer.add_listener("Http", port=80, open=False)
        target_group = listener.add_targets("Api", port=8000, targets=[api_service],
                             health_check=elb.HealthCheck(path="/health"))
        if config.autoscaling_enabled:
            api_capacity = api_service.auto_scale_task_count(min_capacity=1, max_capacity=config.api_max_tasks)
            api_capacity.scale_on_request_count("Requests", target_group=target_group,
                requests_per_target=config.api_requests_per_target,
                scale_out_cooldown=Duration.seconds(60), scale_in_cooldown=Duration.minutes(2))
            api_capacity.scale_on_cpu_utilization("Cpu", target_utilization_percent=config.api_cpu_target_percent,
                scale_out_cooldown=Duration.seconds(60), scale_in_cooldown=Duration.minutes(2))
            from pathlib import Path
            from aws_cdk import aws_lambda as lambda_, aws_iam as iam, aws_events as events, aws_events_targets as targets
            sampler = lambda_.Function(self, "QueueMetricSampler", runtime=lambda_.Runtime.PYTHON_3_12,
                handler="handler.handler", code=lambda_.Code.from_asset(str(Path(__file__).resolve().parents[2] / "runtime" / "scaling")),
                timeout=Duration.seconds(25), memory_size=128,
                environment={"QUEUE_URL": data.queue.queue_url})
            sampler.add_to_role_policy(iam.PolicyStatement(actions=["sqs:GetQueueAttributes"], resources=[data.queue.queue_arn]))
            sampler.add_to_role_policy(iam.PolicyStatement(actions=["cloudwatch:PutMetricData"], resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": "SPIP/Scaling"}}))
            events.Rule(self, "QueueMetricSchedule", schedule=events.Schedule.rate(Duration.minutes(1)),
                targets=[targets.LambdaFunction(sampler)])
            def queue_depth(name):
                return cloudwatch.Metric(namespace="SPIP/Scaling", metric_name=name,
                    dimensions_map={"Queue": "backend-jobs"}, statistic="Maximum", period=Duration.minutes(1))
            worker_capacity = self.worker_service.auto_scale_task_count(
                min_capacity=0, max_capacity=config.worker_max_tasks)
            # Positive changes only: a smaller backlog must never stop busy workers.
            worker_capacity.scale_on_metric("Backlog", metric=queue_depth("Visible"),
                scaling_steps=[scaling.ScalingInterval(upper=1, change=0), scaling.ScalingInterval(lower=1, upper=5, change=1), scaling.ScalingInterval(lower=5, change=3)],
                adjustment_type=scaling.AdjustmentType.CHANGE_IN_CAPACITY,
                evaluation_periods=1, datapoints_to_alarm=1, cooldown=Duration.minutes(1))
            # Conservative scale-in without touching backend code. Missing metrics do
            # not count as an empty queue; include leased and delayed work as well.
            outstanding = cloudwatch.MathExpression(expression="FILL(visible, 1) + FILL(inflight, 1) + FILL(delayed, 1)",
                period=Duration.minutes(1), using_metrics={
                    "visible": queue_depth("Visible"),
                    "inflight": queue_depth("InFlight"),
                    "delayed": queue_depth("Delayed"),
                })
            drained_action = scaling.StepScalingAction(self, "WorkerDrainedAction",
                scaling_target=worker_capacity.node.find_child("Target"),
                adjustment_type=scaling.AdjustmentType.EXACT_CAPACITY, cooldown=Duration.minutes(5))
            drained_action.add_adjustment(upper_bound=0, adjustment=0)
            drained_alarm = cloudwatch.Alarm(self, "WorkerDrainedAlarm", metric=outstanding,
                threshold=0, comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=5, datapoints_to_alarm=5,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
            drained_alarm.add_alarm_action(alarm_actions.ApplicationScalingAction(drained_action))
        link = gateway.VpcLink(self, "VpcLink", vpc=data.vpc, security_groups=[link_sg],
                               subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED))
        integration = integrations.HttpAlbIntegration(
            "ApiIntegration", listener, vpc_link=link,
            parameter_mapping=gateway.ParameterMapping().overwrite_path(gateway.MappingValue.request_path()),
        )
        authorizer = auth.HttpJwtAuthorizer("AccessToken", config.jwt_issuer, jwt_audience=list(config.jwt_audience))
        self.api = gateway.HttpApi(
            self, "HttpApi", cors_preflight=gateway.CorsPreflightOptions(
                allow_origins=list(config.allowed_origins),
                allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
                allow_methods=[gateway.CorsHttpMethod.GET, gateway.CorsHttpMethod.POST, gateway.CorsHttpMethod.OPTIONS],
            ),
        )
        self.api.add_routes(path="/health", methods=[gateway.HttpMethod.GET], integration=integration)
        for method, path in [(gateway.HttpMethod.GET, "/entities"),
                             (gateway.HttpMethod.POST, "/uploads"), (gateway.HttpMethod.POST, "/jobs"),
                             (gateway.HttpMethod.GET, "/jobs/{job_id}"),
                             (gateway.HttpMethod.GET, "/analysis/{entity_id}")]:
            self.api.add_routes(path=path, methods=[method], integration=integration,
                                authorizer=authorizer, authorization_scopes=list(config.authorization_scopes))
        # Operational visibility is independent of scaling policies.
        dashboard = cloudwatch.Dashboard(self, "OperationsDashboard", dashboard_name="spip-sandbox")
        CfnOutput(self, "DashboardUrl", value=f"https://{self.region}.console.aws.amazon.com/cloudwatch/home?region={self.region}#dashboards/dashboard/spip-sandbox")
        dashboard.add_widgets(
            cloudwatch.GraphWidget(title="API requests per minute", left=[cloudwatch.Metric(namespace="AWS/ApiGateway", metric_name="Count", dimensions_map={"ApiId": self.api.api_id}, statistic="Sum", period=Duration.minutes(1))]),
            cloudwatch.GraphWidget(title="API 4xx / 5xx", left=[cloudwatch.Metric(namespace="AWS/ApiGateway", metric_name=name, dimensions_map={"ApiId": self.api.api_id}, statistic="Sum", period=Duration.minutes(1)) for name in ("4xx", "5xx")]),
            cloudwatch.GraphWidget(title="API and worker memory percent", left=[api_service.metric_memory_utilization(), self.worker_service.metric_memory_utilization()]),
            cloudwatch.GraphWidget(title="API and worker CPU", left=[api_service.metric_cpu_utilization(), self.worker_service.metric_cpu_utilization()]),
            cloudwatch.GraphWidget(title="Queue backlog and age", left=[queue.metric_approximate_number_of_messages_visible()], right=[queue.metric_approximate_age_of_oldest_message()]),
            cloudwatch.GraphWidget(title="ALB response time", left=[balancer.metric_target_response_time(statistic="p95")]),
            cloudwatch.GraphWidget(title="Database connections", left=[cloudwatch.Metric(namespace="AWS/RDS", metric_name="DatabaseConnections", dimensions_map={"DBInstanceIdentifier": data.database_identifier})]),
        )
        from aws_cdk import aws_sns as sns
        alerts = sns.Topic(self, "OperationalAlerts", display_name="SPIP operational alerts")
        from aws_cdk import aws_sns_subscriptions as subscriptions
        for email in config.alert_emails:
            alerts.add_subscription(subscriptions.EmailSubscription(email))
        if config.autoscaling_enabled:
            # An empty queue still emits zeros. Missing samples indicate a broken
            # scheduler, invocation, or publishing path, not an idle workload.
            missing_samples = cloudwatch.MathExpression(
                expression="IF(FILL(visible, -1) < 0, 1, 0) + IF(FILL(inflight, -1) < 0, 1, 0) + IF(FILL(delayed, -1) < 0, 1, 0)",
                period=Duration.minutes(1), using_metrics={
                    "visible": queue_depth("Visible"),
                    "inflight": queue_depth("InFlight"),
                    "delayed": queue_depth("Delayed"),
                })
            for alarm_id, metric, periods, missing in [
                ("QueueSamplerErrors", sampler.metric_errors(period=Duration.minutes(1), statistic="Sum"), 1, cloudwatch.TreatMissingData.NOT_BREACHING),
                ("QueueSamplerThrottles", sampler.metric_throttles(period=Duration.minutes(1), statistic="Sum"), 1, cloudwatch.TreatMissingData.NOT_BREACHING),
                ("QueueSamplerMissing", missing_samples, 5, cloudwatch.TreatMissingData.BREACHING),
            ]:
                alarm = cloudwatch.Alarm(self, alarm_id, metric=metric, threshold=1,
                    comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                    evaluation_periods=periods, datapoints_to_alarm=periods,
                    treat_missing_data=missing)
                alarm.add_alarm_action(alarm_actions.SnsAction(alerts))
                alarm.add_ok_action(alarm_actions.SnsAction(alerts))
        for alarm_id, metric, threshold in [
            ("QueueAge", queue.metric_approximate_age_of_oldest_message(), 300),
            ("ApiErrors", balancer.metric_http_code_target(elb.HttpCodeTarget.TARGET_5XX_COUNT), 5),
            ("DeadLetters", cloudwatch.Metric(namespace="AWS/SQS", metric_name="ApproximateNumberOfMessagesVisible", dimensions_map={"QueueName": Fn.select(4, Fn.split("/", data.dlq.queue_url))}, statistic="Maximum"), 1),
        ]:
            alarm = cloudwatch.Alarm(self, alarm_id, metric=metric, threshold=threshold,
                evaluation_periods=2, treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
            alarm.add_alarm_action(alarm_actions.SnsAction(alerts))
        CfnOutput(self, "OperationalAlertsTopicArn", value=alerts.topic_arn)
        CfnOutput(self, "ApiEndpoint", value=self.api.api_endpoint)
        CfnOutput(self, "ApiTaskDefinitionArn", value=self.api_task.task_definition_arn)
        CfnOutput(self, "WorkerTaskDefinitionArn", value=self.worker_task.task_definition_arn)
        CfnOutput(self, "ApiServiceArn", value=self.api_service.service_arn)
        CfnOutput(self, "WorkerServiceArn", value=self.worker_service.service_arn)
        CfnOutput(self, "ClusterName", value=data.cluster.cluster_name)

    def _grant_tenant_object_access(self, tenant_bucket, key, *, api_read, api_write, worker_read, worker_write):
        """Grant object Get/Put on the given tenant prefixes and a single
        prefix-constrained ListBucket, restricting enumeration to application paths; tenant authorization remains application-enforced."""
        from aws_cdk import aws_iam as iam
        bucket_arn = tenant_bucket.bucket_arn

        def obj_arns(prefixes):
            return [f"{bucket_arn}/{p}" for p in prefixes]

        grants = [
            (self.api_task.task_role, api_read, api_write),
            (self.worker_task.task_role, worker_read, worker_write),
        ]
        for role, read_prefixes, write_prefixes in grants:
            all_prefixes = sorted(set(read_prefixes) | set(write_prefixes))
            if read_prefixes:
                role.add_to_principal_policy(iam.PolicyStatement(
                    actions=["s3:GetObject*"],
                    resources=obj_arns(read_prefixes),
                ))
            if write_prefixes:
                role.add_to_principal_policy(iam.PolicyStatement(
                    actions=[
                        "s3:PutObject", "s3:PutObjectLegalHold",
                        "s3:PutObjectRetention", "s3:PutObjectTagging",
                        "s3:PutObjectVersionTagging", "s3:Abort*",
                    ],
                    resources=obj_arns(write_prefixes),
                ))
            # One bucket-level List, constrained to the agreed prefixes only.
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["s3:ListBucket"],
                resources=[bucket_arn],
                conditions={"StringLike": {"s3:prefix": all_prefixes}},
            ))
            # Reading encrypted objects requires the data key.
            if write_prefixes:
                key.grant_encrypt_decrypt(role)
            else:
                key.grant_decrypt(role)
