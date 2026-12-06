"""finbot's AWS edge and data plane (AWS CDK, Python).

    internet -> WAF (managed + custom rules) -> ALB (TLS 1.2+, strong ciphers; HTTP->HTTPS)
             -> API pods (TargetGroupBinding)
    API / worker pods -> VPC endpoints -> DynamoDB, SQS, KMS, Bedrock, STS, ECR, Logs, S3, OpenSearch

Egress: the app subnets are isolated (no NAT, no internet gateway route). Pod security groups
allow outbound HTTPS only to the VPC endpoints and the S3 / DynamoDB gateway prefix lists, so a
compromised pod has nowhere outside AWS to send what it finds. The one outside dependency, the
identity provider's public keys (JWKS), is mirrored into S3 by a small function that runs
outside the VPC; pods read the copy through the S3 gateway endpoint.

Keys:
    data key   KMS CMK, yearly automatic rotation. Encrypts the session table, the queues and,
               through finbot/crypto.py, every session state / user text / answer value inside
               them (envelope encryption with an encryption context per session and purpose).
               The key policy lets the pod roles use it only with a finbot `purpose` context.
    audit key  separate CMK for the audit bucket, so the people who can read sessions are not
               the people who can read (or erase) the audit trail.
    grant key  ECC_NIST_P256 SIGN_VERIFY. Workers may kms:Sign delegation grants; verifiers need
               only kms:GetPublicKey. Replaces the FINBOT_GRANT_KEY shared secret.
    audit MAC  HMAC_256 GENERATE_VERIFY_MAC for the audit hash chain. Pods may kms:GenerateMac;
               nobody can read the key. Replaces the FINBOT_AUDIT_KEY shared secret.

Audit: S3 with Object Lock in COMPLIANCE mode for 365 days (PCI DSS 10.5.1 keeps a year of
logs); nobody, the root account included, can delete or overwrite a record before then.

The EKS cluster is out of scope here; pods join the target group through the AWS Load
Balancer Controller's TargetGroupBinding (deploy/k8s/targetgroupbinding.yaml), and pod
roles are passed in by ARN.
"""

from __future__ import annotations

from aws_cdk import CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack, Tags
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudtrail as cloudtrail
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets_
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kinesisfirehose as firehose
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_opensearchserverless as aoss
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_wafv2 as waf
from constructs import Construct

PURPOSES = ["session_state", "user_text", "answer", "turn_meta"]  # finbot/crypto.py contexts
MAX_BODY = 16 * 1024  # finbot/http_api.py MAX_BODY
WAF_RATE_PER_5_MIN = 1000  # per client IP
JWKS_OBJECT = "jwks.json"

# Copies the identity provider's public keys into S3, so pods with no internet route can read
# them. Public keys only: nothing secret passes through it. Refuses anything that is not a JWKS
# with at least one key, so a bad fetch keeps the last good copy.
JWKS_MIRROR = """
import json, os, urllib.request
import boto3

def handler(event, context):
    url = os.environ["JWKS_SOURCE_URL"]
    if not url.startswith("https://"):
        raise ValueError("JWKS source must be https")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            raise ValueError("JWKS source redirected")   # a redirect could leave https or the provider
    with urllib.request.build_opener(NoRedirect).open(url, timeout=10) as r:
        doc = json.loads(r.read(65536))
    keys = doc.get("keys") if isinstance(doc, dict) else None
    if not keys or any("d" in k or "k" in k for k in keys):
        raise ValueError("not a public JWKS")
    boto3.client("s3").put_object(Bucket=os.environ["BUCKET"], Key=os.environ["OBJECT"],
                                  Body=json.dumps({"keys": keys}).encode(), ContentType="application/json")
    return {"keys": len(keys)}
"""


def _managed(name: str, priority: int, count_rules: tuple[str, ...] = ()) -> waf.CfnWebACL.RuleProperty:
    return waf.CfnWebACL.RuleProperty(
        name=name,
        priority=priority,
        override_action=waf.CfnWebACL.OverrideActionProperty(none={}),
        statement=waf.CfnWebACL.StatementProperty(
            managed_rule_group_statement=waf.CfnWebACL.ManagedRuleGroupStatementProperty(
                vendor_name="AWS",
                name=name,
                rule_action_overrides=[
                    waf.CfnWebACL.RuleActionOverrideProperty(
                        name=r, action_to_use=waf.CfnWebACL.RuleActionProperty(count={})
                    )
                    for r in count_rules
                ]
                or None,
            )
        ),
        visibility_config=_vis(name),
    )


def _vis(name: str) -> waf.CfnWebACL.VisibilityConfigProperty:
    return waf.CfnWebACL.VisibilityConfigProperty(
        cloud_watch_metrics_enabled=True, metric_name=name, sampled_requests_enabled=True
    )


def _block(name: str, priority: int, statement: waf.CfnWebACL.StatementProperty) -> waf.CfnWebACL.RuleProperty:
    return waf.CfnWebACL.RuleProperty(
        name=name,
        priority=priority,
        statement=statement,
        action=waf.CfnWebACL.RuleActionProperty(block={}),
        visibility_config=_vis(name),
    )


def _lower(field: waf.CfnWebACL.FieldToMatchProperty, search: str, where: str) -> waf.CfnWebACL.StatementProperty:
    return waf.CfnWebACL.StatementProperty(
        byte_match_statement=waf.CfnWebACL.ByteMatchStatementProperty(
            field_to_match=field,
            positional_constraint=where,
            search_string=search,
            text_transformations=[waf.CfnWebACL.TextTransformationProperty(priority=0, type="LOWERCASE")],
        )
    )


class FinbotStack(Stack):
    def __init__(self, scope: Construct, cid: str, **kw) -> None:
        super().__init__(scope, cid, **kw)
        cert_arn = CfnParameter(self, "CertificateArn", description="ACM certificate for the API hostname")
        api_role_arn = CfnParameter(self, "ApiRoleArn", description="IAM role of the API pods (IRSA)")
        worker_role_arn = CfnParameter(self, "WorkerRoleArn", description="IAM role of the worker pods (IRSA)")
        api_role = iam.Role.from_role_arn(self, "ApiRole", api_role_arn.value_as_string)
        worker_role = iam.Role.from_role_arn(self, "WorkerRole", worker_role_arn.value_as_string)
        jwks_source = CfnParameter(self, "JwksSourceUrl", description="Identity provider JWKS URL (https)")
        # AWS-managed prefix lists of the gateway endpoints (com.amazonaws.<region>.s3 / .dynamodb)
        s3_prefix_list = CfnParameter(self, "S3PrefixListId", description="Managed prefix list id for S3")
        ddb_prefix_list = CfnParameter(self, "DynamoDbPrefixListId", description="Managed prefix list id for DynamoDB")
        node_sg_id = CfnParameter(self, "NodeSecurityGroupId", type="AWS::EC2::SecurityGroup::Id",
                                  description="Security group of the EKS nodes (DNS, health probes, image pulls)")
        alarm_email = CfnParameter(self, "AlarmEmail", description="Where security and availability alarms are sent")
        Tags.of(self).add("app", "finbot")
        Tags.of(self).add("data-classification", "cardholder-adjacent")   # marks the scope for PCI DSS reviews

        # ------------------------------------------------------------ keys
        data_key = kms.Key(
            self,
            "DataKey",
            alias="alias/finbot-data",
            enable_key_rotation=True,
            rotation_period=Duration.days(365),
            removal_policy=RemovalPolicy.RETAIN,
            description="finbot sessions, journal and queues (envelope encryption)",
        )
        for role in (api_role, worker_role):
            data_key.add_to_resource_policy(
                iam.PolicyStatement(
                    principals=[iam.ArnPrincipal(role.role_arn)],
                    actions=["kms:GenerateDataKey", "kms:Decrypt"],
                    resources=["*"],
                    conditions={"ForAnyValue:StringEquals": {"kms:EncryptionContext:purpose": PURPOSES}},
                )
            )
        audit_key = kms.Key(
            self,
            "AuditKey",
            alias="alias/finbot-audit",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
            description="finbot audit trail",
        )
        grant_key = kms.Key(
            self,
            "GrantKey",
            alias="alias/finbot-grants",
            key_spec=kms.KeySpec.ECC_NIST_P256,
            key_usage=kms.KeyUsage.SIGN_VERIFY,
            removal_policy=RemovalPolicy.RETAIN,
            description="finbot delegation grants (ES256); the private key never leaves KMS",
        )
        grant_key.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ArnPrincipal(worker_role.role_arn)],
                actions=["kms:Sign"],
                resources=["*"],
                conditions={"StringEquals": {"kms:SigningAlgorithm": "ECDSA_SHA_256"}},
            )
        )
        # The public half is not secret. It needs its own statement: a GetPublicKey request carries
        # no signing algorithm, so the condition above would deny it and no worker could start.
        grant_key.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ArnPrincipal(r.role_arn) for r in (api_role, worker_role)],
                actions=["kms:GetPublicKey"],
                resources=["*"],
            )
        )
        audit_mac_key = kms.Key(
            self,
            "AuditMacKey",
            alias="alias/finbot-audit-mac",
            key_spec=kms.KeySpec.HMAC_256,
            key_usage=kms.KeyUsage.GENERATE_VERIFY_MAC,
            removal_policy=RemovalPolicy.RETAIN,
            description="finbot audit hash chain (HMAC inside KMS)",
        )
        audit_mac_key.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ArnPrincipal(r.role_arn) for r in (api_role, worker_role)],
                actions=["kms:GenerateMac"],
                resources=["*"],
                conditions={"StringEquals": {"kms:MacAlgorithm": "HMAC_SHA_256"}},
            )
        )

        # ------------------------------------------------------------ data plane
        table = ddb.TableV2(
            self,
            "Sessions",
            table_name="finbot-sessions",
            partition_key=ddb.Attribute(name="pk", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="sk", type=ddb.AttributeType.STRING),
            time_to_live_attribute="expires",
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            deletion_protection=True,
            removal_policy=RemovalPolicy.RETAIN,
            encryption=ddb.TableEncryptionV2.customer_managed_key(data_key),
        )
        dlq = sqs.Queue(
            self,
            "TurnsDlq",
            queue_name="finbot-turns-dlq.fifo",
            fifo=True,
            encryption=sqs.QueueEncryption.KMS,
            encryption_master_key=data_key,
            enforce_ssl=True,
            retention_period=Duration.days(1),   # a failed turn's text is kept no longer than a session lives
        )
        queue = sqs.Queue(
            self,
            "Turns",
            queue_name="finbot-turns.fifo",
            fifo=True,
            content_based_deduplication=False,
            visibility_timeout=Duration.seconds(150),
            encryption=sqs.QueueEncryption.KMS,
            encryption_master_key=data_key,
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=5),
        )
        # Tenant isolation in IAM (finbot/tenancy.py). Session items are keyed "S#<tenant>.<uuid>".
        # The pod roles may touch only shared items (breaker health, control, rate counters);
        # session items need the tenant data role, assumed per request with the session tag
        # tenant_id taken from the verified caller, and confined to that tenant's keys.
        ddb_actions = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                       "dynamodb:Query", "dynamodb:ConditionCheckItem"]
        via_dynamodb = {"StringEquals": {"kms:ViaService": f"dynamodb.{self.region}.amazonaws.com"}}
        kms_for_table = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*", "kms:DescribeKey"]
        tenant_role = iam.Role(
            self,
            "TenantDataRole",
            role_name="finbot-tenant-data",
            max_session_duration=Duration.hours(1),
            assumed_by=iam.CompositePrincipal(
                iam.ArnPrincipal(api_role.role_arn), iam.ArnPrincipal(worker_role.role_arn)
            ).with_session_tags(),
            description="finbot session data for one tenant at a time (session tag tenant_id)",
        )
        tenant_role.add_to_policy(
            iam.PolicyStatement(
                actions=ddb_actions + ["dynamodb:TransactWriteItems"],
                resources=[table.table_arn],
                conditions={
                    "ForAllValues:StringLike": {
                        "dynamodb:LeadingKeys": ["S#${aws:PrincipalTag/tenant_id}.*", "OP#*"]
                    }
                },
            )
        )
        tenant_role.add_to_policy(
            iam.PolicyStatement(actions=kms_for_table, resources=[data_key.key_arn], conditions=via_dynamodb)
        )
        for role in (api_role, worker_role):
            role.add_to_principal_policy(
                iam.PolicyStatement(
                    actions=ddb_actions,
                    resources=[table.table_arn],
                    conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["H#*", "C#*", "R#*"]}},
                )
            )
            role.add_to_principal_policy(
                iam.PolicyStatement(actions=kms_for_table, resources=[data_key.key_arn], conditions=via_dynamodb)
            )
            role.add_to_principal_policy(
                iam.PolicyStatement(
                    actions=["sts:AssumeRole", "sts:TagSession"],
                    resources=[tenant_role.role_arn],
                    conditions={"StringLike": {"aws:RequestTag/tenant_id": "?*"}},
                )
            )
        # Tickets are a shared support-desk resource, separate from tenant-isolated sessions.
        # Only the operations used by DynamoTickets, on its exact partition; never table-wide access.
        for role in (api_role, worker_role):
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"],
                resources=[table.table_arn],
                conditions={"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["TICKETS"]}},
            ))
        # Queue access, spelled out. The CDK grant helpers would also give each role plain
        # kms:Decrypt / GenerateDataKey on the data key, which lets a pod use the key outside SQS and
        # without a finbot `purpose` context, undoing the key policy above.
        via_sqs = {"StringEquals": {"kms:ViaService": f"sqs.{self.region}.amazonaws.com"}}
        send = ["sqs:SendMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"]
        consume = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility",
                   "sqs:GetQueueAttributes", "sqs:GetQueueUrl"]
        api_role.add_to_principal_policy(iam.PolicyStatement(actions=send, resources=[queue.queue_arn]))
        worker_role.add_to_principal_policy(iam.PolicyStatement(actions=consume, resources=[queue.queue_arn]))
        worker_role.add_to_principal_policy(iam.PolicyStatement(actions=send, resources=[dlq.queue_arn]))
        for role in (api_role, worker_role):
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["kms:Decrypt", "kms:GenerateDataKey"], resources=[data_key.key_arn], conditions=via_sqs))

        audit = s3.Bucket(
            self,
            "Audit",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=audit_key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            object_lock_enabled=True,
            object_lock_default_retention=s3.ObjectLockRetention.compliance(Duration.days(365)),
            removal_policy=RemovalPolicy.RETAIN,
        )
        # Audit records leave a pod on stdout only (FINBOT_AUDIT="-"). The cluster's log collector
        # sends the finbot namespace to this log group, and the delivery stream copies every record
        # into the write-once bucket. No pod role can write, overwrite, read or lock an audit object.
        audit_log = logs.LogGroup(
            self,
            "AuditLog",
            log_group_name="/finbot/audit",
            retention=logs.RetentionDays.THIRTEEN_MONTHS,   # PCI DSS 10.5.1: 12 months, 3 at hand
            encryption_key=audit_key,
            removal_policy=RemovalPolicy.RETAIN,
        )
        delivery_role = iam.Role(self, "AuditDeliveryRole",
                                 assumed_by=iam.ServicePrincipal("firehose.amazonaws.com"))
        delivery_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:PutObject", "s3:AbortMultipartUpload", "s3:GetBucketLocation", "s3:ListBucket",
                     "s3:ListBucketMultipartUploads"],
            resources=[audit.bucket_arn, audit.arn_for_objects("audit/*")]))
        delivery_role.add_to_policy(iam.PolicyStatement(
            actions=["kms:GenerateDataKey"], resources=[audit_key.key_arn],
            conditions={"StringEquals": {"kms:ViaService": f"s3.{self.region}.amazonaws.com"}}))
        delivery = firehose.CfnDeliveryStream(
            self,
            "AuditDelivery",
            delivery_stream_type="DirectPut",
            delivery_stream_encryption_configuration_input=(
                firehose.CfnDeliveryStream.DeliveryStreamEncryptionConfigurationInputProperty(
                    key_type="CUSTOMER_MANAGED_CMK", key_arn=audit_key.key_arn)),
            extended_s3_destination_configuration=firehose.CfnDeliveryStream.ExtendedS3DestinationConfigurationProperty(
                bucket_arn=audit.bucket_arn,
                role_arn=delivery_role.role_arn,
                prefix="audit/!{timestamp:yyyy/MM/dd}/",
                error_output_prefix="audit-errors/!{firehose:error-output-type}/",
                buffering_hints=firehose.CfnDeliveryStream.BufferingHintsProperty(interval_in_seconds=60,
                                                                                size_in_m_bs=5),
                compression_format="UNCOMPRESSED",   # CloudWatch Logs already gzips what it sends
            ),
        )
        delivery.node.add_dependency(delivery_role)
        audit_key.grant(delivery_role, "kms:GenerateDataKey", "kms:Decrypt")   # the stream's own encryption
        logs_to_delivery = iam.Role(self, "AuditSubscriptionRole",
                                    assumed_by=iam.ServicePrincipal(f"logs.{self.region}.amazonaws.com"))
        logs_to_delivery.add_to_policy(iam.PolicyStatement(
            actions=["firehose:PutRecord", "firehose:PutRecordBatch"], resources=[delivery.attr_arn]))
        subscription = logs.CfnSubscriptionFilter(
            self,
            "AuditToBucket",
            log_group_name=audit_log.log_group_name,
            filter_pattern="",                       # every record
            destination_arn=delivery.attr_arn,
            role_arn=logs_to_delivery.role_arn,
        )
        subscription.node.add_dependency(logs_to_delivery)
        # The people who check the audit trail are not the pods that write it: this role can read
        # the bucket and verify record MACs, and nothing else. It needs MFA to assume.
        auditor = iam.Role(
            self,
            "AuditorRole",
            role_name="finbot-auditor",
            assumed_by=iam.AccountRootPrincipal().with_conditions({"Bool": {"aws:MultiFactorAuthPresent": "true"}}),
            max_session_duration=Duration.hours(1),
            description="Reads the finbot audit trail and verifies its hash chain; cannot write or delete",
        )
        audit.grant_read(auditor)
        audit_log.grant_read(auditor)
        audit_mac_key.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ArnPrincipal(auditor.role_arn)],
                actions=["kms:VerifyMac"],
                resources=["*"],
                conditions={"StringEquals": {"kms:MacAlgorithm": "HMAC_SHA_256"}},
            )
        )
        # Who used which key and who read the audit bucket, kept for a year in a bucket of its own.
        trail_bucket = s3.Bucket(
            self,
            "TrailLogs",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=audit_key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            object_lock_enabled=True,
            object_lock_default_retention=s3.ObjectLockRetention.compliance(Duration.days(365)),
            removal_policy=RemovalPolicy.RETAIN,
        )
        trail = cloudtrail.Trail(
            self,
            "Trail",
            bucket=trail_bucket,
            encryption_key=audit_key,
            enable_file_validation=True,
            include_global_service_events=True,
            is_multi_region_trail=True,
            send_to_cloud_watch_logs=False,
        )
        trail.add_s3_event_selector([cloudtrail.S3EventSelector(bucket=audit)],
                                    read_write_type=cloudtrail.ReadWriteType.ALL)
        alb_logs = s3.Bucket(
            self,
            "AlbLogs",
            encryption=s3.BucketEncryption.S3_MANAGED,  # ALB logs need SSE-S3
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(400))],
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ------------------------------------------------------------ network
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=3,
            nat_gateways=0,  # no route from the app subnets to the internet
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="app", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=20),
            ],
        )
        flow_log_group = logs.LogGroup(self, "FlowLogGroup", retention=logs.RetentionDays.THIRTEEN_MONTHS,
                                       encryption_key=audit_key, removal_policy=RemovalPolicy.RETAIN)
        vpc.add_flow_log("FlowLogs", destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_log_group))
        # Endpoint policies. Without one, an endpoint carries any request: a breached pod could use
        # an attacker's own credentials to copy data into the attacker's bucket, straight through
        # the "no internet" network. Requests must come from this account's principals, and for S3
        # and DynamoDB the target must be this account's too.
        own_principals = {"StringEquals": {"aws:PrincipalAccount": self.account}}
        own_resources = {"StringEquals": {"aws:PrincipalAccount": self.account, "aws:ResourceAccount": self.account}}

        def only(conditions: dict) -> iam.PolicyStatement:
            return iam.PolicyStatement(principals=[iam.AnyPrincipal()], actions=["*"], resources=["*"],
                                       conditions=conditions)
        ddb_endpoint = vpc.add_gateway_endpoint("DynamoDb", service=ec2.GatewayVpcEndpointAwsService.DYNAMODB)
        ddb_endpoint.add_to_policy(only(own_resources))
        s3_endpoint = vpc.add_gateway_endpoint("S3", service=ec2.GatewayVpcEndpointAwsService.S3)
        s3_endpoint.add_to_policy(only(own_resources))
        s3_endpoint.add_to_policy(iam.PolicyStatement(     # ECR keeps image layers in a bucket AWS owns
            principals=[iam.AnyPrincipal()], actions=["s3:GetObject"],
            resources=[f"arn:{self.partition}:s3:::prod-{self.region}-starport-layer-bucket/*"],
            conditions=own_principals))
        # Pods: outbound HTTPS to the endpoints and gateway prefix lists only. The API pods also
        # take traffic from the ALB (below); worker pods take none.
        pod_sg = ec2.SecurityGroup(
            self, "ApiPodSg", vpc=vpc, allow_all_outbound=False, description="finbot API pods: only from the ALB"
        )
        worker_sg = ec2.SecurityGroup(
            self, "WorkerPodSg", vpc=vpc, allow_all_outbound=False, description="finbot worker pods: no inbound"
        )
        endpoint_sg = ec2.SecurityGroup(
            self, "EndpointSg", vpc=vpc, allow_all_outbound=False, description="VPC endpoints: HTTPS from finbot pods"
        )
        for sg in (pod_sg, worker_sg):
            endpoint_sg.add_ingress_rule(sg, ec2.Port.tcp(443), "pods to AWS APIs")
            sg.add_egress_rule(endpoint_sg, ec2.Port.tcp(443), "AWS APIs through VPC endpoints")
            sg.add_egress_rule(ec2.Peer.prefix_list(s3_prefix_list.value_as_string), ec2.Port.tcp(443), "S3")
            sg.add_egress_rule(ec2.Peer.prefix_list(ddb_prefix_list.value_as_string), ec2.Port.tcp(443), "DynamoDB")
        for name, svc in (
            ("Kms", ec2.InterfaceVpcEndpointAwsService.KMS),
            ("Sqs", ec2.InterfaceVpcEndpointAwsService.SQS),
            ("Sts", ec2.InterfaceVpcEndpointAwsService.STS),
            ("Logs", ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS),
            ("Bedrock", ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME),
            ("EcrApi", ec2.InterfaceVpcEndpointAwsService.ECR),          # image pulls with no NAT
            ("EcrDocker", ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER),
        ):
            endpoint = vpc.add_interface_endpoint(name, service=svc, private_dns_enabled=True,
                                                  security_groups=[endpoint_sg], open=False)
            endpoint.add_to_policy(only(own_principals))

        # The nodes the pods run on. Pods with their own security group still resolve names through
        # the cluster DNS on the nodes and are probed by the kubelet from them, and the nodes pull
        # images through the ECR endpoints. Without these rules the first deploy fails, and the
        # likely "fix" under pressure is a wide-open rule.
        node_sg = ec2.SecurityGroup.from_security_group_id(self, "NodeSg", node_sg_id.value_as_string, mutable=True)
        endpoint_sg.add_ingress_rule(node_sg, ec2.Port.tcp(443), "nodes to AWS APIs (image pulls)")
        for sg in (pod_sg, worker_sg):
            for port, what in ((ec2.Port.udp(53), "cluster DNS"), (ec2.Port.tcp(53), "cluster DNS over TCP")):
                sg.add_egress_rule(node_sg, port, what)
                node_sg.add_ingress_rule(sg, port, what)
        pod_sg.add_ingress_rule(node_sg, ec2.Port.tcp(8080), "kubelet health probes")

        # The help-page index (OpenSearch Serverless) has its own kind of endpoint.
        aoss.CfnVpcEndpoint(
            self,
            "SearchEndpoint",
            name="finbot-search",
            vpc_id=vpc.vpc_id,
            subnet_ids=[sn.subnet_id for sn in vpc.isolated_subnets],
            security_group_ids=[endpoint_sg.security_group_id],
        )

        # The identity provider's public keys, mirrored for pods that cannot reach it.
        jwks_bucket = s3.Bucket(
            self,
            "JwksMirror",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
            lifecycle_rules=[s3.LifecycleRule(noncurrent_version_expiration=Duration.days(30))],
            removal_policy=RemovalPolicy.RETAIN,
        )
        jwks_bucket.grant_read(api_role, JWKS_OBJECT)
        mirror = lambda_.Function(
            self,
            "JwksMirrorFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            code=lambda_.Code.from_inline(JWKS_MIRROR),
            timeout=Duration.seconds(30),
            reserved_concurrent_executions=1,
            log_group=logs.LogGroup(self, "JwksMirrorLog", retention=logs.RetentionDays.THIRTEEN_MONTHS,
                                    encryption_key=audit_key, removal_policy=RemovalPolicy.RETAIN),
            environment={"JWKS_SOURCE_URL": jwks_source.value_as_string, "BUCKET": jwks_bucket.bucket_name,
                         "OBJECT": JWKS_OBJECT},
        )
        jwks_bucket.grant_put(mirror, JWKS_OBJECT)
        events.Rule(
            self,
            "JwksMirrorSchedule",
            schedule=events.Schedule.rate(Duration.minutes(15)),
            targets=[targets_.LambdaFunction(mirror)],
        )

        # ------------------------------------------------------------ ALB
        alb_sg = ec2.SecurityGroup(
            self, "AlbSg", vpc=vpc, allow_all_outbound=False, description="finbot ALB: HTTPS in, pods out"
        )
        alb_sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(443), "HTTPS")
        alb_sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(80), "redirected to HTTPS")
        pod_sg.add_ingress_rule(alb_sg, ec2.Port.tcp(8080), "ALB to pods")
        alb_sg.add_egress_rule(pod_sg, ec2.Port.tcp(8080), "to pods")

        alb = elbv2.ApplicationLoadBalancer(
            self,
            "Alb",
            vpc=vpc,
            internet_facing=True,
            security_group=alb_sg,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            deletion_protection=True,
            drop_invalid_header_fields=True,
            desync_mitigation_mode=elbv2.DesyncMitigationMode.STRICTEST,
            idle_timeout=Duration.seconds(120),
        )
        alb.log_access_logs(alb_logs, prefix="alb")
        targets = elbv2.ApplicationTargetGroup(
            self,
            "ApiTargets",
            vpc=vpc,
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,
            target_type=elbv2.TargetType.IP,
            deregistration_delay=Duration.seconds(30),
            health_check=elbv2.HealthCheck(path="/healthz", healthy_http_codes="200", interval=Duration.seconds(10)),
        )
        alb.add_listener(
            "Https",
            port=443,
            protocol=elbv2.ApplicationProtocol.HTTPS,
            ssl_policy=elbv2.SslPolicy.TLS13_RES,  # TLS 1.3, and 1.2 with forward-secret AEAD ciphers only
            certificates=[acm.Certificate.from_certificate_arn(self, "Cert", cert_arn.value_as_string)],
            default_target_groups=[targets],
            open=False,
        )
        alb.add_redirect(source_port=80, target_port=443)

        # ------------------------------------------------------------ WAF
        uri, query = (
            waf.CfnWebACL.FieldToMatchProperty(uri_path={}),
            waf.CfnWebACL.FieldToMatchProperty(query_string={}),
        )
        rules = [
            waf.CfnWebACL.RuleProperty(
                name="RatePerIp",
                priority=0,
                action=waf.CfnWebACL.RuleActionProperty(block={}),
                statement=waf.CfnWebACL.StatementProperty(
                    rate_based_statement=waf.CfnWebACL.RateBasedStatementProperty(
                        aggregate_key_type="IP", limit=WAF_RATE_PER_5_MIN
                    )
                ),
                visibility_config=_vis("RatePerIp"),
            ),
            _managed("AWSManagedRulesAmazonIpReputationList", 1),
            _managed("AWSManagedRulesKnownBadInputsRuleSet", 2),
            # the API allows 16 KB bodies; the common set's 8 KB body rule is replaced by BodyTooLarge
            _managed("AWSManagedRulesCommonRuleSet", 3, count_rules=("SizeRestrictions_BODY",)),
            _managed("AWSManagedRulesSQLiRuleSet", 4),
            _managed("AWSManagedRulesAnonymousIpList", 5, count_rules=("HostingProviderIPList",)),
            _block(
                "BodyTooLarge",
                6,
                waf.CfnWebACL.StatementProperty(
                    size_constraint_statement=waf.CfnWebACL.SizeConstraintStatementProperty(
                        comparison_operator="GT",
                        size=MAX_BODY,
                        field_to_match=waf.CfnWebACL.FieldToMatchProperty(
                            body=waf.CfnWebACL.BodyProperty(oversize_handling="MATCH")
                        ),
                        text_transformations=[waf.CfnWebACL.TextTransformationProperty(priority=0, type="NONE")],
                    )
                ),
            ),
            # credentials belong in the Authorization header; one in a URL ends up in logs
            _block(
                "TokenInQueryString",
                7,
                waf.CfnWebACL.StatementProperty(
                    or_statement=waf.CfnWebACL.OrStatementProperty(
                        statements=[_lower(query, "token=", "CONTAINS"), _lower(query, "authorization=", "CONTAINS")]
                    )
                ),
            ),
            # only the API's own paths reach the pods
            _block(
                "UnknownPath",
                8,
                waf.CfnWebACL.StatementProperty(
                    not_statement=waf.CfnWebACL.NotStatementProperty(
                        statement=waf.CfnWebACL.StatementProperty(
                            or_statement=waf.CfnWebACL.OrStatementProperty(
                                statements=[_lower(uri, "/v1/", "STARTS_WITH"), _lower(uri, "/healthz", "EXACTLY")]
                            )
                        )
                    )
                ),
            ),
        ]
        acl = waf.CfnWebACL(
            self,
            "WebAcl",
            scope="REGIONAL",
            default_action=waf.CfnWebACL.DefaultActionProperty(allow={}),
            visibility_config=_vis("finbot"),
            rules=rules,
        )
        waf.CfnWebACLAssociation(self, "WebAclAlb", resource_arn=alb.load_balancer_arn, web_acl_arn=acl.attr_arn)
        waf_logs = logs.LogGroup(
            self,
            "WafLogs",
            log_group_name="aws-waf-logs-finbot",
            retention=logs.RetentionDays.THIRTEEN_MONTHS,
            encryption_key=audit_key,
            removal_policy=RemovalPolicy.RETAIN,
        )
        audit_key.grant_encrypt_decrypt(iam.ServicePrincipal(f"logs.{self.region}.amazonaws.com"))
        waf.CfnLoggingConfiguration(
            self,
            "WafLogging",
            resource_arn=acl.attr_arn,
            log_destination_configs=[waf_logs.log_group_arn],
            redacted_fields=[waf.CfnLoggingConfiguration.FieldToMatchProperty(single_header={"Name": "authorization"})],
        )

        # Alarms. A control nobody is told about is not monitoring (PCI DSS 10.4.1.1, 10.7.2).
        alarm_topic = sns.Topic(self, "Alarms", master_key=audit_key, enforce_ssl=True)
        sns.Subscription(self, "AlarmEmailSub", topic=alarm_topic, protocol=sns.SubscriptionProtocol.EMAIL,
                         endpoint=alarm_email.value_as_string)
        audit_key.grant(iam.ServicePrincipal("cloudwatch.amazonaws.com"), "kms:Decrypt", "kms:GenerateDataKey*")

        def class_count(event_class: str) -> cw.Metric:
            """How often one class of security event appears in the audit trail."""
            name = "".join(part.title() for part in event_class.split("_"))
            logs.MetricFilter(self, f"{name}Filter", log_group=audit_log, metric_namespace="Finbot/Security",
                              metric_name=name, default_value=0,
                              filter_pattern=logs.FilterPattern.string_value("$.class", "=", event_class))
            return cw.Metric(namespace="Finbot/Security", metric_name=name, statistic="Sum",
                             period=Duration.minutes(5))
        alarms = {
            "CardDataInAnswer": (class_count("egress_leak"), 1, cw.TreatMissingData.NOT_BREACHING),
            "DeadLetters": (dlq.metric_approximate_number_of_messages_visible(period=Duration.minutes(5)), 1,
                            cw.TreatMissingData.NOT_BREACHING),
            "OldestTurnWaiting": (queue.metric_approximate_age_of_oldest_message(period=Duration.minutes(5)), 300,
                                  cw.TreatMissingData.NOT_BREACHING),
            "JwksMirrorFailing": (mirror.metric_errors(period=Duration.minutes(15)), 1,
                                  cw.TreatMissingData.NOT_BREACHING),
            # No copy at all for two runs is also a failure: pods would keep trusting stale keys.
            "JwksMirrorSilent": (mirror.metric_invocations(period=Duration.minutes(30)), 1, None),
        }
        for name, (metric, threshold, missing) in alarms.items():
            alarm = cw.Alarm(
                self, name, metric=metric, threshold=threshold, evaluation_periods=1,
                comparison_operator=(cw.ComparisonOperator.LESS_THAN_THRESHOLD if missing is None
                                     else cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD),
                treat_missing_data=missing or cw.TreatMissingData.BREACHING)
            alarm.add_alarm_action(cw_actions.SnsAction(alarm_topic))

        for name, value in (
            ("AlbDns", alb.load_balancer_dns_name),
            ("TargetGroupArn", targets.target_group_arn),
            ("ApiPodSecurityGroup", pod_sg.security_group_id),
            ("WorkerPodSecurityGroup", worker_sg.security_group_id),
            ("GrantKeyArn", grant_key.key_arn),
            ("AuditMacKeyArn", audit_mac_key.key_arn),
            ("JwksUrl", f"s3://{jwks_bucket.bucket_name}/{JWKS_OBJECT}"),
            ("DataKeyArn", data_key.key_arn),
            ("WebAclArn", acl.attr_arn),
            ("QueueUrl", queue.queue_url),
            ("AuditBucket", audit.bucket_name),
            ("AuditLogGroup", audit_log.log_group_name),
            ("AlarmTopicArn", alarm_topic.topic_arn),
            ("SessionsTable", table.table_name),
            ("TenantDataRoleArn", tenant_role.role_arn),
        ):
            CfnOutput(self, name, value=value)
