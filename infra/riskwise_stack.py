"""RiskWise on AWS: the whole production topology in one CDK stack.

    AWS WAF (managed rules, per-IP rate limits)
        │
    CloudFront ─┬─ /*      → S3 (static Next.js dashboard, private via OAC)
                └─ /api/*  → ALB → ECS Fargate (FastAPI + LangGraph agents)  ──► Amazon Bedrock (LLM + Titan embeddings)
                                         │                                    ──► GDELT news (internet)
    Cognito user pool (invite-only, TOTP MFA) ◄── sign-in, handled by the API
    EventBridge (cron) → ECS Fargate task: python -m app.jobs.rescan ──► SNS alerts (email)
                                         │
           RDS PostgreSQL 17 + pgvector (isolated subnets) · DynamoDB sessions (TTL) · S3 reports
           CloudWatch: JSON logs, EMF agent metrics, dashboard, 5xx alarm → SNS

Cost notes: no NAT gateway (tasks run in public subnets with public IPs and
security groups that only admit the ALB; RDS sits in isolated subnets), a
db.t4g.micro instance, one 0.5 vCPU task, and PAY_PER_REQUEST DynamoDB.

The ALB is public because CloudFront's private "VPC origins" don't carry WebSockets.
It admits only CloudFront's address ranges, and only requests with a secret header.
"""

from __future__ import annotations

import re
from pathlib import Path

from aws_cdk import Annotations, CfnOutput, Duration, Fn, RemovalPolicy, Stack, Token
from aws_cdk import aws_applicationautoscaling as appscaling
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_wafv2 as wafv2
from aws_cdk import custom_resources as cr
from constructs import Construct

ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT / "backend"
FRONTEND_OUT = ROOT / "frontend" / "out"
ORIGIN_HEADER = "X-Origin-Verify"
EMBEDDING_MODEL = "amazon.titan-embed-text-v2:0"
APP_DB_USER = "riskwise_app"
SESSION_HOURS = 4
AGENTS = ("router", "assistant_agent", "scheduler_agent", "political_risk_agent", "reporting_agent")

# Static export writes /chat/index.html; S3 (via OAC) doesn't resolve directory indexes, so CloudFront does.
INDEX_REWRITE_JS = """
function handler(event) {
  var request = event.request;
  var uri = request.uri;
  if (uri.endsWith('/')) {
    request.uri += 'index.html';
  } else if (uri.split('/').pop().indexOf('.') === -1) {
    request.uri += '/index.html';
  }
  return request;
}
"""

# Everything comes from the site itself. Next.js static pages need inline scripts and styles.
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


def bedrock_model_arns(model_id: str, region: str, account: str) -> list[str]:
    """Exactly what InvokeModel needs for one model.

    "us.amazon.nova-pro-v1:0" is an inference profile that spreads calls over several regions, so it
    needs the profile itself plus the underlying model in any region. A plain id needs one ARN.
    """
    profile = re.match(r"^(?:us|us-gov|eu|apac|jp|au|ca|sa|global)\.(.+)$", model_id)
    if not profile:
        return [f"arn:aws:bedrock:{region}::foundation-model/{model_id}"]
    return [
        f"arn:aws:bedrock:{region}:{account}:inference-profile/{model_id}",
        f"arn:aws:bedrock:*::foundation-model/{profile.group(1)}",
    ]


class RiskWiseStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        ctx = lambda key, default="": self.node.try_get_context(key) or default  # noqa: E731
        if not Token.is_unresolved(self.region) and self.region != "us-east-1":
            raise ValueError(f"Deploy to us-east-1, not {self.region}: AWS only accepts WAF rules for CloudFront there.")
        origin_domain, origin_cert = ctx("originDomainName"), ctx("originCertificateArn")
        if bool(origin_domain) != bool(origin_cert):
            raise ValueError("Set originDomainName and originCertificateArn together, or neither.")

        # ---------------------------------------------------------------- network
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="data", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24),
            ],
        )
        app_sg = ec2.SecurityGroup(self, "AppSg", vpc=vpc, description="RiskWise API and rescan tasks")

        # ---------------------------------------------------------------- data
        db = rds.DatabaseInstance(
            self,
            "Db",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_17),
            instance_type=ec2.InstanceType.of(ec2.InstanceClass.BURSTABLE4_GRAVITON, ec2.InstanceSize.MICRO),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            credentials=rds.Credentials.from_generated_secret("riskwise"),
            database_name="riskwise",
            allocated_storage=20,
            max_allocated_storage=50,
            storage_encrypted=True,
            publicly_accessible=False,
            backup_retention=Duration.days(1),
            deletion_protection=False,
            removal_policy=RemovalPolicy.SNAPSHOT,
        )
        db.connections.allow_default_port_from(app_sg, "RiskWise tasks")

        sessions = dynamodb.Table(
            self,
            "Sessions",
            partition_key=dynamodb.Attribute(name="session_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="ts", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",
            removal_policy=RemovalPolicy.DESTROY,
        )

        reports = s3.Bucket(
            self,
            "Reports",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(365))],
        )

        # The master user only runs migrations. The app gets its own login, limited to reading and adding rows.
        app_db_secret = secretsmanager.Secret(
            self,
            "AppDbSecret",
            description="RiskWise application database user",
            generate_secret_string=secretsmanager.SecretStringGenerator(exclude_punctuation=True, password_length=40),
        )

        alerts = sns.Topic(self, "Alerts", display_name="RiskWise alerts", enforce_ssl=True)
        if email := ctx("alertEmail"):
            alerts.add_subscription(subs.EmailSubscription(email))

        # ---------------------------------------------------------------- sign-in
        users = cognito.UserPool(
            self,
            "Users",
            self_sign_up_enabled=False,  # an administrator invites each person
            sign_in_aliases=cognito.SignInAliases(email=True),
            sign_in_case_sensitive=False,
            mfa=cognito.Mfa.REQUIRED if str(ctx("requireMfa", "true")).lower() == "true" else cognito.Mfa.OPTIONAL,
            mfa_second_factor=cognito.MfaSecondFactor(otp=True, sms=False),
            password_policy=cognito.PasswordPolicy(min_length=12, temp_password_validity=Duration.days(3)),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            removal_policy=RemovalPolicy.DESTROY,
        )
        # The prefix must be unique in the region, so borrow a piece of the stack's random id.
        stack_uuid = Fn.select(2, Fn.split("/", self.stack_id))
        login_domain = users.add_domain(
            "Login",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=f"riskwise-{Fn.select(4, Fn.split('-', stack_uuid))}"),
        )
        if admin_email := ctx("adminEmail"):
            cognito.CfnUserPoolUser(
                self,
                "Admin",
                user_pool_id=users.user_pool_id,
                username=admin_email,
                desired_delivery_mediums=["EMAIL"],
                user_attributes=[
                    cognito.CfnUserPoolUser.AttributeTypeProperty(name="email", value=admin_email),
                    cognito.CfnUserPoolUser.AttributeTypeProperty(name="email_verified", value="true"),
                ],
            )

        # ---------------------------------------------------------------- compute
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.ENABLED)
        image = ecs.ContainerImage.from_asset(
            str(BACKEND_DIR),
            platform=ecr_assets.Platform.LINUX_AMD64,
            exclude=["var", "tests", "evals", ".env", "**/__pycache__", ".pytest_cache"],
        )
        model_id = ctx("bedrockModelId", "us.amazon.nova-pro-v1:0")
        environment = {
            "LLM_PROVIDER": ctx("llmProvider", "bedrock"),
            "BEDROCK_MODEL_ID": model_id,
            "EMBEDDING_MODEL_ID": EMBEDDING_MODEL,
            "EMBEDDINGS_PROVIDER": ctx("embeddingsProvider", "bedrock"),
            "NEWS_PROVIDER": ctx("newsProvider", "gdelt"),
            "AWS_REGION": self.region,
            "DB_NAME": "riskwise",
            "DB_SSLMODE": "verify-full",
            "DB_SSLROOTCERT": "/etc/ssl/rds-ca.pem",
            "SESSIONS_BACKEND": "dynamodb",
            "DYNAMODB_TABLE": sessions.table_name,
            "REPORTS_BACKEND": "s3",
            "S3_BUCKET": reports.bucket_name,
            "LOG_FORMAT": "json",
            "METRICS_ENABLED": "true",
            "CORS_ORIGINS": "",  # same origin behind CloudFront
        }
        assert db.secret is not None
        environment |= {"DB_HOST": db.db_instance_endpoint_address, "DB_PORT": db.db_instance_endpoint_port}
        app_environment = {**environment, "DB_USER": APP_DB_USER, "DB_MANAGE_SCHEMA": "false"}
        app_secrets = {"DB_PASSWORD": ecs.Secret.from_secrets_manager(app_db_secret)}

        api = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Api",
            cluster=cluster,
            cpu=512,
            memory_limit_mib=1024,
            desired_count=1,
            public_load_balancer=True,
            assign_public_ip=True,
            open_listener=False,  # CloudFront only, see below
            certificate=acm.Certificate.from_certificate_arn(self, "OriginCert", origin_cert) if origin_cert else None,
            task_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_groups=[app_sg],
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            min_healthy_percent=100,  # start the new task before stopping the old one: zero-downtime deploys
            health_check_grace_period=Duration.seconds(180),
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=image,
                container_port=8080,
                environment={
                    **app_environment,
                    "AUTH_PROVIDER": "cognito",
                    "COGNITO_USER_POOL_ID": users.user_pool_id,
                    "COGNITO_DOMAIN": login_domain.base_url(),
                    "API_DOCS": "false",
                },
                secrets=app_secrets,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="api", log_retention=logs.RetentionDays.ONE_MONTH),
            ),
        )
        api.target_group.configure_health_check(path="/api/health", healthy_http_codes="200")
        # Full scans with live news can take a while; keep WebSockets and long requests open.
        api.load_balancer.set_attribute("idle_timeout.timeout_seconds", "120")

        # The database owner's password reaches only this short-lived container, never the API's.
        migrate = api.task_definition.add_container(
            "migrate",
            image=image,
            essential=False,
            command=["python", "-m", "app.jobs.migrate"],
            environment={**environment, "APP_DB_USER": APP_DB_USER},
            secrets={
                "DB_USER": ecs.Secret.from_secrets_manager(db.secret, "username"),
                "DB_PASSWORD": ecs.Secret.from_secrets_manager(db.secret, "password"),
                "APP_DB_PASSWORD": ecs.Secret.from_secrets_manager(app_db_secret),
            },
            readonly_root_filesystem=True,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="migrate", log_retention=logs.RetentionDays.ONE_MONTH),
        )
        api_container = api.task_definition.default_container
        assert api_container is not None
        api_container.add_container_dependencies(
            ecs.ContainerDependency(container=migrate, condition=ecs.ContainerDependencyCondition.SUCCESS)
        )

        # Only CloudFront may reach the ALB. The security group admits its published address ranges, and since
        # other AWS customers' distributions share those, the listener also demands a secret header. Anything else gets a 403.
        cloudfront_ranges = cr.AwsCustomResource(
            self,
            "CloudFrontPrefixList",
            on_update=cr.AwsSdkCall(
                service="EC2",
                action="describeManagedPrefixLists",
                parameters={"Filters": [{"Name": "prefix-list-name", "Values": ["com.amazonaws.global.cloudfront.origin-facing"]}]},
                output_paths=["PrefixLists.0.PrefixListId"],
                physical_resource_id=cr.PhysicalResourceId.of("cloudfront-origin-facing"),
            ),
            # This read-only call doesn't support resource-level permissions.
            policy=cr.AwsCustomResourcePolicy.from_sdk_calls(resources=cr.AwsCustomResourcePolicy.ANY_RESOURCE),
            install_latest_aws_sdk=False,
        )
        api.load_balancer.connections.allow_from(
            ec2.Peer.prefix_list(cloudfront_ranges.get_response_field("PrefixLists.0.PrefixListId")),
            ec2.Port.tcp(443 if origin_cert else 80),
            "CloudFront only",
        )
        origin_header_secret = secretsmanager.Secret(
            self,
            "OriginHeader",
            description="Header value proving a request came through this CloudFront distribution",
            generate_secret_string=secretsmanager.SecretStringGenerator(exclude_punctuation=True, password_length=48),
        )
        # A CloudFormation dynamic reference: the template holds a pointer, never the value.
        origin_secret = origin_header_secret.secret_value.unsafe_unwrap()
        api.listener.add_action(
            "FromCloudFrontOnly",
            priority=1,
            conditions=[elbv2.ListenerCondition.http_header(ORIGIN_HEADER, [origin_secret])],
            action=elbv2.ListenerAction.forward([api.target_group]),
        )
        api.listener.node.default_child.add_property_override(  # type: ignore[union-attr]
            "DefaultActions",
            [{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "403", "ContentType": "text/plain", "MessageBody": "Forbidden"}}],
        )

        rescan = ecs_patterns.ScheduledFargateTask(
            self,
            "Rescan",
            cluster=cluster,
            schedule=appscaling.Schedule.expression(ctx("rescanSchedule", "cron(0 */6 * * ? *)")),
            subnet_selection=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),  # public IP assigned for egress
            security_groups=[app_sg],
            scheduled_fargate_task_image_options=ecs_patterns.ScheduledFargateTaskImageOptions(
                image=image,
                command=["python", "-m", "app.jobs.rescan"],
                cpu=512,
                memory_limit_mib=1024,
                environment={**app_environment, "SNS_TOPIC_ARN": alerts.topic_arn},
                secrets=app_secrets,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="rescan", log_retention=logs.RetentionDays.ONE_MONTH),
            ),
        )

        # A read-only filesystem leaves an intruder nowhere to drop files. The ECS patterns don't expose the setting.
        for definition in (api.task_definition, rescan.task_definition):
            definition.node.default_child.add_property_override(  # type: ignore[union-attr]
                "ContainerDefinitions.0.ReadonlyRootFilesystem", True
            )

        bedrock_policy = iam.PolicyStatement(
            actions=["bedrock:InvokeModel"],
            resources=[
                *bedrock_model_arns(model_id, self.region, self.account),
                *bedrock_model_arns(EMBEDDING_MODEL, self.region, self.account),
            ],
        )
        for role in (api.task_definition.task_role, rescan.task_definition.task_role):
            role.add_to_principal_policy(bedrock_policy)
            reports.grant_put(role)
        reports.grant_read(api.task_definition.task_role)
        sessions.grant(api.task_definition.task_role, "dynamodb:DescribeTable", "dynamodb:Query", "dynamodb:PutItem")
        alerts.grant_publish(rescan.task_definition.task_role)

        # ---------------------------------------------------------------- web
        site = s3.Bucket(
            self,
            "Site",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )
        index_rewrite = cloudfront.Function(
            self,
            "IndexRewrite",
            code=cloudfront.FunctionCode.from_inline(INDEX_REWRITE_JS),
            runtime=cloudfront.FunctionRuntime.JS_2_0,
        )
        security_headers = cloudfront.ResponseHeadersPolicy(
            self,
            "SecurityHeaders",
            security_headers_behavior=cloudfront.ResponseSecurityHeadersBehavior(
                content_security_policy=cloudfront.ResponseHeadersContentSecurityPolicy(
                    content_security_policy=CONTENT_SECURITY_POLICY, override=True
                ),
                strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=Duration.days(365), include_subdomains=True, override=True
                ),
                content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
                frame_options=cloudfront.ResponseHeadersFrameOptions(frame_option=cloudfront.HeadersFrameOption.DENY, override=True),
                referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
                    referrer_policy=cloudfront.HeadersReferrerPolicy.SAME_ORIGIN, override=True
                ),
            ),
        )
        # With a domain and certificate the CloudFront-to-ALB hop is HTTPS too. AWS can't issue a
        # certificate for the ALB's own name, so without a domain that hop is HTTP.
        api_origin: cloudfront.IOrigin
        if origin_domain:
            api_origin = origins.HttpOrigin(
                origin_domain,
                protocol_policy=cloudfront.OriginProtocolPolicy.HTTPS_ONLY,
                origin_ssl_protocols=[cloudfront.OriginSslPolicy.TLS_V1_2],
                read_timeout=Duration.seconds(60),
                custom_headers={ORIGIN_HEADER: origin_secret},
            )
        else:
            api_origin = origins.LoadBalancerV2Origin(
                api.load_balancer,
                protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
                read_timeout=Duration.seconds(60),
                custom_headers={ORIGIN_HEADER: origin_secret},
            )
        distribution = cloudfront.Distribution(
            self,
            "Web",
            web_acl_id=self._web_acl().attr_arn,
            default_root_object="index.html",
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=security_headers,
                function_associations=[
                    cloudfront.FunctionAssociation(function=index_rewrite, event_type=cloudfront.FunctionEventType.VIEWER_REQUEST)
                ],
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=api_origin,
                    response_headers_policy=security_headers,
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    # forwards query strings and the WebSocket upgrade headers
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                )
            },
        )

        site_url = f"https://{distribution.distribution_domain_name}"
        client = users.add_client(
            "Web",
            # The API redeems the code itself with PKCE, so there is no client secret to store.
            generate_secret=False,
            auth_flows=cognito.AuthFlow(),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL],
                callback_urls=[f"{site_url}/api/auth/callback"],
                logout_urls=[f"{site_url}/"],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            prevent_user_existence_errors=True,
            id_token_validity=Duration.hours(SESSION_HOURS),
            access_token_validity=Duration.hours(1),
            refresh_token_validity=Duration.hours(SESSION_HOURS),
        )
        api_container.add_environment("COGNITO_CLIENT_ID", client.user_pool_client_id)
        api_container.add_environment("PUBLIC_URL", site_url)

        if FRONTEND_OUT.is_dir():
            s3deploy.BucketDeployment(
                self,
                "DeploySite",
                sources=[s3deploy.Source.asset(str(FRONTEND_OUT))],
                destination_bucket=site,
                distribution=distribution,
                distribution_paths=["/*"],
            )
        else:
            Annotations.of(self).add_warning("frontend/out not found: run `npm run build` in frontend/ before `cdk deploy`.")

        # ---------------------------------------------------------------- observability
        api_5xx = api.load_balancer.metrics.http_code_target(
            elbv2.HttpCodeTarget.TARGET_5XX_COUNT, period=Duration.minutes(5), statistic="Sum"
        )
        alarm = cw.Alarm(
            self,
            "Api5xxAlarm",
            metric=api_5xx,
            threshold=5,
            evaluation_periods=1,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            alarm_description="RiskWise API returned 5 or more 5xx responses in 5 minutes",
        )
        alarm.add_alarm_action(cw_actions.SnsAction(alerts))

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="RiskWise")
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Agent latency p90 (ms)",
                width=12,
                left=[
                    cw.Metric(
                        namespace="RiskWise",
                        metric_name="AgentLatencyMs",
                        dimensions_map={"Agent": a},
                        statistic="p90",
                        period=Duration.minutes(5),
                        label=a,
                    )
                    for a in AGENTS
                ],
            ),
            cw.GraphWidget(
                title="Agent runs by intent / outcome",
                width=12,
                left=[
                    cw.MathExpression(
                        expression="SEARCH('{RiskWise,Intent,Outcome} MetricName=\"Runs\"', 'Sum', 300)",
                        label="runs",
                        period=Duration.minutes(5),
                    )
                ],
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Severe (High + Critical) items per full scan",
                width=12,
                left=[cw.Metric(namespace="RiskWise", metric_name="SevereItems", statistic="Maximum", period=Duration.hours(1))],
            ),
            cw.GraphWidget(
                title="API: 5xx and p90 response time",
                width=12,
                left=[api_5xx],
                right=[api.load_balancer.metrics.target_response_time(statistic="p90", period=Duration.minutes(5))],
            ),
        )

        # ---------------------------------------------------------------- outputs
        CfnOutput(self, "SiteUrl", value=site_url)
        CfnOutput(self, "UserPoolId", value=users.user_pool_id)
        CfnOutput(self, "LoadBalancerDns", value=api.load_balancer.load_balancer_dns_name)
        CfnOutput(self, "ReportsBucket", value=reports.bucket_name)
        CfnOutput(self, "AlertsTopicArn", value=alerts.topic_arn)
        CfnOutput(self, "DbSecretArn", value=db.secret.secret_arn)

    def _web_acl(self) -> wafv2.CfnWebACL:
        """Per-IP rate limits and AWS's managed rules, checked at the edge before anything else runs."""

        def visibility(name: str) -> wafv2.CfnWebACL.VisibilityConfigProperty:
            return wafv2.CfnWebACL.VisibilityConfigProperty(
                cloud_watch_metrics_enabled=True, metric_name=name, sampled_requests_enabled=True
            )

        def rate_limit(name: str, priority: int, limit: int, path: str | None = None) -> wafv2.CfnWebACL.RuleProperty:
            scope_down = None
            if path:
                scope_down = wafv2.CfnWebACL.StatementProperty(
                    byte_match_statement=wafv2.CfnWebACL.ByteMatchStatementProperty(
                        field_to_match=wafv2.CfnWebACL.FieldToMatchProperty(uri_path={}),
                        positional_constraint="STARTS_WITH",
                        search_string=path,
                        text_transformations=[wafv2.CfnWebACL.TextTransformationProperty(priority=0, type="URL_DECODE")],
                    )
                )
            return wafv2.CfnWebACL.RuleProperty(
                name=name,
                priority=priority,
                action=wafv2.CfnWebACL.RuleActionProperty(block={}),
                statement=wafv2.CfnWebACL.StatementProperty(
                    rate_based_statement=wafv2.CfnWebACL.RateBasedStatementProperty(
                        aggregate_key_type="IP", limit=limit, evaluation_window_sec=300, scope_down_statement=scope_down
                    )
                ),
                visibility_config=visibility(name),
            )

        def managed(name: str, priority: int) -> wafv2.CfnWebACL.RuleProperty:
            return wafv2.CfnWebACL.RuleProperty(
                name=name,
                priority=priority,
                override_action=wafv2.CfnWebACL.OverrideActionProperty(none={}),
                statement=wafv2.CfnWebACL.StatementProperty(
                    managed_rule_group_statement=wafv2.CfnWebACL.ManagedRuleGroupStatementProperty(vendor_name="AWS", name=name)
                ),
                visibility_config=visibility(name),
            )

        return wafv2.CfnWebACL(
            self,
            "WebAcl",
            scope="CLOUDFRONT",
            default_action=wafv2.CfnWebACL.DefaultActionProperty(allow={}),
            visibility_config=visibility("RiskWiseWebAcl"),
            rules=[
                rate_limit("SignInRateLimit", 0, 50, "/api/auth/log"),  # login and logout, not the /me check on page load
                rate_limit("RateLimit", 1, 1000),
                managed("AWSManagedRulesAmazonIpReputationList", 2),
                managed("AWSManagedRulesKnownBadInputsRuleSet", 3),
                managed("AWSManagedRulesCommonRuleSet", 4),
            ],
        )
