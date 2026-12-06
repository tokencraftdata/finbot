"""The AWS stack (infra/cdk) synthesizes and keeps its security properties.
Skipped where aws-cdk-lib is not installed (pip install -r infra/cdk/requirements.txt)."""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "infra", "cdk"))

try:
    import aws_cdk as cdk
    from aws_cdk.assertions import Match, Template
except ImportError:  # pragma: no cover
    cdk = None


@unittest.skipIf(cdk is None, "aws-cdk-lib not installed")
class Stack(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from finbot_stack import FinbotStack

        cls.t = Template.from_stack(FinbotStack(cdk.App(), "Finbot", env=cdk.Environment(region="us-east-1")))
        cls.json = json.dumps(cls.t.to_json())

    def test_tls_policy_and_http_redirects(self):
        self.t.has_resource_properties(
            "AWS::ElasticLoadBalancingV2::Listener",
            {"Port": 443, "Protocol": "HTTPS", "SslPolicy": "ELBSecurityPolicy-TLS13-1-2-Res-2021-06"},
        )
        self.t.has_resource_properties(
            "AWS::ElasticLoadBalancingV2::Listener",
            {
                "Port": 80,
                "DefaultActions": [
                    Match.object_like({"Type": "redirect", "RedirectConfig": Match.object_like({"Protocol": "HTTPS"})})
                ],
            },
        )

    def test_alb_hardening(self):
        attrs = self.t.find_resources("AWS::ElasticLoadBalancingV2::LoadBalancer")
        (alb,) = attrs.values()
        kv = {a["Key"]: a["Value"] for a in alb["Properties"]["LoadBalancerAttributes"]}
        self.assertEqual(kv["routing.http.drop_invalid_header_fields.enabled"], "true")
        self.assertEqual(kv["routing.http.desync_mitigation_mode"], "strictest")
        self.assertEqual(kv["deletion_protection.enabled"], "true")
        self.assertEqual(kv["access_logs.s3.enabled"], "true")

    def test_waf_rules_attached(self):
        (acl,) = self.t.find_resources("AWS::WAFv2::WebACL").values()
        names = [r["Name"] for r in acl["Properties"]["Rules"]]
        for want in (
            "RatePerIp",
            "AWSManagedRulesCommonRuleSet",
            "AWSManagedRulesKnownBadInputsRuleSet",
            "AWSManagedRulesSQLiRuleSet",
            "AWSManagedRulesAmazonIpReputationList",
            "BodyTooLarge",
            "TokenInQueryString",
            "UnknownPath",
        ):
            self.assertIn(want, names)
        self.t.resource_count_is("AWS::WAFv2::WebACLAssociation", 1)
        self.t.has_resource_properties(
            "AWS::WAFv2::LoggingConfiguration", {"RedactedFields": [{"SingleHeader": {"Name": "authorization"}}]}
        )

    def test_keys_rotate_and_encrypt_everything(self):
        # Encryption keys rotate automatically. KMS cannot rotate signing or MAC keys; those are
        # replaced by a new key (a grant names its key by kid), so they are checked for usage.
        for key in self.t.find_resources("AWS::KMS::Key").values():
            props = key["Properties"]
            if props.get("KeySpec", "SYMMETRIC_DEFAULT") == "SYMMETRIC_DEFAULT":
                self.assertTrue(props.get("EnableKeyRotation"))
            else:
                self.assertIn(props["KeyUsage"], ("SIGN_VERIFY", "GENERATE_VERIFY_MAC"))
        self.t.has_resource_properties(
            "AWS::DynamoDB::GlobalTable",
            {"SSESpecification": Match.object_like({"SSEEnabled": True, "SSEType": "KMS"})},
        )
        self.t.all_resources_properties("AWS::SQS::Queue", {"KmsMasterKeyId": Match.any_value()})
        self.assertIn("kms:EncryptionContext:purpose", self.json)  # pod roles: only with a finbot context

    def test_pod_roles_get_table_access(self):
        # Grants to imported roles must land in a policy; an immutable import drops them silently.
        self.assertIn("dynamodb:PutItem", self.json)
        self.assertIn("ApiRolePolicy", self.json)

    def test_session_items_need_the_tenant_role(self):
        # Pod roles: shared items only. Session items: the tenant role, confined by session tag.
        self.assertIn('"S#${aws:PrincipalTag/tenant_id}.*"', self.json)
        self.assertIn('"H#*"', self.json)
        self.assertNotIn('"dynamodb:Scan"', self.json)
        self.t.has_resource_properties("AWS::IAM::Role", {"RoleName": "finbot-tenant-data"})
        self.assertIn("sts:TagSession", self.json)
        self.assertIn("aws:RequestTag/tenant_id", self.json)

    def test_ticket_store_operations_are_allowed_without_widening_session_access(self):
        from finbot.security import Authorizer, Principal
        from finbot.store_dynamo import InMemoryDynamo
        from finbot.tenancy import TenantScopedTable, tenant_scope
        from finbot.tickets import DONE, DynamoTickets, TicketDesk, open_ticket

        policies = self.t.find_resources("AWS::IAM::Policy")
        for role in ("ApiRolePolicy", "WorkerRolePolicy"):
            (policy,) = [p["Properties"] for name, p in policies.items() if name.startswith(role)]
            statements = policy["PolicyDocument"]["Statement"]
            ticket_statements = [s for s in statements if s.get("Condition", {}).get(
                "ForAllValues:StringEquals", {}).get("dynamodb:LeadingKeys") == ["TICKETS"]]
            self.assertEqual(len(ticket_statements), 1)
            statement = ticket_statements[0]
            self.assertEqual(set(statement["Action"]), {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"})
            self.assertEqual(statement["Effect"], "Allow")
            self.assertNotEqual(statement["Resource"], "*")

            class PolicyTable(InMemoryDynamo):
                # Execute the real ticket adapter against the synthesized exact-partition grant.
                def __init__(self, grant):
                    super().__init__()
                    self.grant = grant

                def allowed(self, pk, action):
                    if pk not in self.grant["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]:
                        raise PermissionError(pk)
                    if action not in self.grant["Action"]:
                        raise PermissionError(action)

                def get(self, pk, sk):
                    self.allowed(pk, "dynamodb:GetItem")
                    return super().get(pk, sk)

                def put(self, item, cond=None):
                    self.allowed(item["pk"], "dynamodb:PutItem")
                    return super().put(item, cond)

                def query(self, pk, sk_prefix):
                    self.allowed(pk, "dynamodb:Query")
                    return super().query(pk, sk_prefix)

            table = PolicyTable(statement)
            store = DynamoTickets(TenantScopedTable(table, lambda t: self.fail("tickets used tenant role")))
            with tenant_scope("m_100"):
                ticket, created = open_ticket(store, tenant_id="m_100", session_id="m_100.s1", role="customer",
                                              kind="refund", txn_id="txn_ABC123", text="refund please", facts={})
            self.assertTrue(created)
            desk = TicketDesk(store, Authorizer("internal"))   # operator staff work every tenant's tickets
            support = Principal("staff", "internal", "support")
            self.assertEqual([t.id for t in desk.list(support)], [ticket.id])
            desk.claim(support, ticket.id)
            self.assertEqual(desk.resolve(support, ticket.id, DONE, "completed").status, DONE)
            with self.assertRaises(PermissionError):
                table.get("S#m_200.s1", "META")

    def test_signing_keys_stay_in_kms(self):
        # The grant key signs ES256 and the audit key MACs; pods may use them, never read them.
        self.t.has_resource_properties("AWS::KMS::Key", {"KeySpec": "ECC_NIST_P256", "KeyUsage": "SIGN_VERIFY"})
        self.t.has_resource_properties("AWS::KMS::Key", {"KeySpec": "HMAC_256", "KeyUsage": "GENERATE_VERIFY_MAC"})
        for action in ("kms:Sign", "kms:GenerateMac"):
            self.assertIn(action, self.json)
        self.assertIn("ECDSA_SHA_256", self.json)    # kms:SigningAlgorithm condition
        self.assertIn("HMAC_SHA_256", self.json)     # kms:MacAlgorithm condition

    def test_pods_cannot_reach_the_internet(self):
        self.t.resource_count_is("AWS::EC2::NatGateway", 0)
        routes = self.t.find_resources("AWS::EC2::Route")
        to_igw = [r for r in routes.values() if "GatewayId" in r["Properties"]]
        public = [r for r in to_igw if "public" in json.dumps(r["Properties"]["RouteTableId"]).lower()]
        self.assertEqual(len(to_igw), len(public))    # only the ALB's public subnets route out
        for sg in self.t.find_resources("AWS::EC2::SecurityGroup").values():
            for rule in sg["Properties"].get("SecurityGroupEgress", []):
                self.assertNotEqual(rule.get("CidrIp"), "0.0.0.0/0", sg["Properties"]["GroupDescription"])
        for ep in self.t.find_resources("AWS::EC2::VPCEndpoint").values():
            if ep["Properties"].get("VpcEndpointType") == "Interface":
                self.assertIn("EndpointSg", json.dumps(ep["Properties"]["SecurityGroupIds"]))

    def test_identity_keys_are_mirrored_for_isolated_pods(self):
        outputs = self.t.to_json()["Outputs"]
        self.assertIn("s3://", json.dumps(outputs["JwksUrl"]["Value"]))
        self.t.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(15 minutes)"})
        fn = next(iter(self.t.find_resources("AWS::Lambda::Function").values()))["Properties"]
        self.assertNotIn("VpcConfig", fn)    # runs outside the VPC: the only code that reaches the IdP

    def test_tenant_role_is_exported_for_the_manifest(self):
        outputs = self.t.to_json()["Outputs"]
        self.assertIn("TenantDataRoleArn", outputs)
        self.assertIn("TenantDataRole", json.dumps(outputs["TenantDataRoleArn"]["Value"]))

    def test_endpoints_carry_only_this_accounts_requests(self):
        """Without a policy an endpoint carries any request: a breached pod could use an
        outsider's credentials to copy data to the outsider's bucket."""
        endpoints = self.t.find_resources("AWS::EC2::VPCEndpoint")
        self.assertGreaterEqual(len(endpoints), 9)
        for name, e in endpoints.items():
            doc = json.dumps(e["Properties"].get("PolicyDocument", {}))
            self.assertIn("aws:PrincipalAccount", doc, name)
        gateways = [e for e in endpoints.values() if e["Properties"].get("VpcEndpointType") == "Gateway"]
        self.assertEqual(len(gateways), 2)
        for e in gateways:
            self.assertIn("aws:ResourceAccount", json.dumps(e["Properties"]["PolicyDocument"]))

    def test_pods_cannot_write_or_read_the_audit_bucket(self):
        """Audit records leave a pod on stdout; a delivery stream owns the bucket."""
        self.t.resource_count_is("AWS::KinesisFirehose::DeliveryStream", 1)
        self.t.has_resource_properties("AWS::Logs::SubscriptionFilter", {"LogGroupName": Match.any_value()})
        self.t.has_resource_properties("AWS::Logs::LogGroup", {"LogGroupName": "/finbot/audit", "RetentionInDays": 400})
        audit_bucket = next(k for k in self.t.find_resources("AWS::S3::Bucket") if k.startswith("Audit"))
        checked = 0
        for name, pol in self.t.find_resources("AWS::IAM::Policy").items():
            roles = json.dumps(pol["Properties"]["Roles"])
            if any(who in roles for who in ("ApiRoleArn", "WorkerRoleArn", "IngestRoleArn", "TenantDataRole")):
                checked += 1
                for st in pol["Properties"]["PolicyDocument"]["Statement"]:
                    self.assertNotIn(audit_bucket, json.dumps(st.get("Resource")), name)
        self.assertGreaterEqual(checked, 2)

    def test_account_activity_is_recorded_and_alarms_reach_a_person(self):
        self.t.has_resource_properties("AWS::CloudTrail::Trail", {
            "IsMultiRegionTrail": True, "EnableLogFileValidation": True, "IsLogging": True})
        self.t.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email"})
        self.t.has_resource_properties("AWS::Logs::MetricFilter", {"FilterPattern": '{ $.class = "egress_leak" }'})
        alarms = self.t.find_resources("AWS::CloudWatch::Alarm")
        self.assertGreaterEqual(len(alarms), 5)
        for name, a in alarms.items():
            self.assertTrue(a["Properties"].get("AlarmActions"), name)

    def test_every_log_group_is_encrypted_and_kept_a_year(self):
        for name, g in self.t.find_resources("AWS::Logs::LogGroup").items():
            self.assertIn("KmsKeyId", g["Properties"], name)
            self.assertGreaterEqual(g["Properties"]["RetentionInDays"], 365, name)

    def test_queue_permissions_are_spelled_out(self):
        """No pod role may purge the queue or change its settings; a failed turn's text does not
        outlive a session in the dead-letter queue."""
        self.assertNotIn("sqs:PurgeQueue", self.json)
        self.t.has_resource_properties("AWS::SQS::Queue", {"MessageRetentionPeriod": 86400})

    def test_audit_bucket_is_write_once(self):
        self.t.has_resource_properties(
            "AWS::S3::Bucket",
            {
                "ObjectLockEnabled": True,
                "ObjectLockConfiguration": {
                    "ObjectLockEnabled": "Enabled",
                    "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 365}},
                },
            },
        )
        self.t.all_resources_properties(
            "AWS::S3::Bucket",
            {
                "PublicAccessBlockConfiguration": {
                    "BlockPublicAcls": True,
                    "BlockPublicPolicy": True,
                    "IgnorePublicAcls": True,
                    "RestrictPublicBuckets": True,
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
