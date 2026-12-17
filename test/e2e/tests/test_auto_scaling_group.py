# Copyright Amazon.com Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You may
# not use this file except in compliance with the License. A copy of the
# License is located at
#
#	 http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is distributed
# on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either
# express or implied. See the License for the specific language governing
# permissions and limitations under the License.

"""Integration tests for the AutoScalingGroup resource.
"""

import pytest
import time
import logging

from acktest.resources import random_suffix_name
from acktest.k8s import resource as k8s
from e2e import service_marker, CRD_GROUP, CRD_VERSION, load_autoscaling_resource
from e2e.replacement_values import REPLACEMENT_VALUES
from acktest import tags

RESOURCE_PLURAL = "autoscalinggroups"
INITIAL_METRICS = ["GroupDesiredCapacity", "GroupInServiceInstances"]


def _create_auto_scaling_group(enabled_metrics=None, *, spec_overrides=None):
    resource_name = random_suffix_name("ack-test-asg", 32)
    
    replacements = REPLACEMENT_VALUES.copy()
    replacements["ASG_NAME"] = resource_name
    
    resource_data = load_autoscaling_resource(
        "auto_scaling_group",
        additional_replacements=replacements,
    )
    if enabled_metrics is not None:
        resource_data["spec"]["enabledMetrics"] = enabled_metrics
    if spec_overrides:
        resource_data["spec"].update(spec_overrides)
    logging.debug(resource_data)

    # Create the k8s resource
    ref = k8s.CustomResourceReference(
        CRD_GROUP, CRD_VERSION, RESOURCE_PLURAL,
        resource_name, namespace="default",
    )
    k8s.create_custom_resource(ref, resource_data)
    try:
        cr = k8s.wait_resource_consumed_by_controller(ref)
        assert cr is not None
        yield ref, cr
    finally:
        if k8s.get_resource_exists(ref):
            _, deleted = k8s.delete_custom_resource(ref, 3, 10)
            assert deleted


@pytest.fixture(scope="module")
def simple_auto_scaling_group():
    yield from _create_auto_scaling_group()


@pytest.fixture
def auto_scaling_group_with_metrics():
    yield from _create_auto_scaling_group(INITIAL_METRICS)


@pytest.fixture
def auto_scaling_group_without_metrics():
    yield from _create_auto_scaling_group()


@pytest.fixture
def auto_scaling_group_with_termination_hook():
    yield from _create_auto_scaling_group(spec_overrides={
        "removeTerminationHooksOnDelete": True,
        "lifecycleHookSpecificationList": [
            {
                "lifecycleHookName": "ack-test-drain",
                "lifecycleTransition": "autoscaling:EC2_INSTANCE_TERMINATING",
                "heartbeatTimeout": 900,
                "defaultResult": "CONTINUE",
            }
        ],
    })


def _wait_for_aws_metrics(autoscaling_client, asg_name, expected):
    expected_metrics = {(name, "1Minute") for name in expected}
    for _ in range(60):
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        asg = response["AutoScalingGroups"][0]
        observed = {
            (metric["Metric"], metric["Granularity"])
            for metric in asg.get("EnabledMetrics", [])
        }
        if observed == expected_metrics:
            return asg
        time.sleep(2)
    pytest.fail(f"AWS metrics for {asg_name} are {observed}, expected {expected_metrics}")


def _wait_for_synced_metrics(ref, autoscaling_client, asg_name, expected, generation=0):
    expected_metrics = {(name, "1Minute") for name in expected}
    for _ in range(60):
        resource = k8s.get_resource(ref)
        status = resource.get("status", {})
        observed = {
            (metric["metric"], metric["granularity"])
            for metric in status.get("enabledMetrics", [])
        }
        # A previous generation can still show ResourceSynced=True after a patch.
        current_generation = resource["metadata"]["generation"]
        synced = any(
            condition["type"] == "ACK.ResourceSynced"
            and condition["status"] == "True"
            and condition.get("observedGeneration") == current_generation
            for condition in status.get("conditions", [])
        )
        if current_generation >= generation and synced and observed == expected_metrics:
            return resource, _wait_for_aws_metrics(autoscaling_client, asg_name, expected)
        time.sleep(2)
    pytest.fail(f"{asg_name} did not sync generation {generation} with metrics {expected_metrics}: {status}")

@pytest.fixture(scope="module")
def auto_scaling_group_with_tags():
    resource_name = random_suffix_name("ack-test-asg-tags", 32)

    replacements = REPLACEMENT_VALUES.copy()
    replacements["ASG_NAME"] = resource_name

    resource_data = load_autoscaling_resource(
        "auto_scaling_group_tags",
        additional_replacements=replacements,
    )
    logging.debug(resource_data)

    # Create the k8s resource
    ref = k8s.CustomResourceReference(
        CRD_GROUP, CRD_VERSION, RESOURCE_PLURAL,
        resource_name, namespace="default",
    )
    k8s.create_custom_resource(ref, resource_data)
    cr = k8s.wait_resource_consumed_by_controller(ref)

    assert cr is not None
    assert k8s.get_resource_exists(ref)

    yield (ref, cr)

    # Teardown
    try:
        _, deleted = k8s.delete_custom_resource(ref, 3, 10)
        assert deleted
    except:
        pass



@service_marker
@pytest.mark.canary
class TestAutoScalingGroup:
    def test_create_delete(self, autoscaling_client, simple_auto_scaling_group):
        (ref, cr) = simple_auto_scaling_group

        # Wait for the resource to be synced
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        # Verify the resource exists in AWS
        asg_name = cr["spec"]["name"]
        
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        
        assert len(response["AutoScalingGroups"]) == 1
        asg = response["AutoScalingGroups"][0]
        
        # Verify basic properties
        assert asg["AutoScalingGroupName"] == asg_name
        assert asg["MinSize"] == cr["spec"]["minSize"]
        assert asg["MaxSize"] == cr["spec"]["maxSize"]
        assert asg["DesiredCapacity"] == cr["spec"].get("desiredCapacity", cr["spec"]["minSize"])

    @pytest.mark.slow
    def test_delete_with_termination_hook(
        self, autoscaling_client, auto_scaling_group_with_termination_hook
    ):
        ref, cr = auto_scaling_group_with_termination_hook
        asg_name = cr["spec"]["name"]
        assert cr["spec"]["removeTerminationHooksOnDelete"] is True
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=5)
        autoscaling_client.get_waiter("group_in_service").wait(
            AutoScalingGroupNames=[asg_name],
        )
        hooks = autoscaling_client.describe_lifecycle_hooks(AutoScalingGroupName=asg_name)
        assert any(
            hook["LifecycleHookName"] == "ack-test-drain"
            and hook["LifecycleTransition"] == "autoscaling:EC2_INSTANCE_TERMINATING"
            for hook in hooks["LifecycleHooks"]
        )

        _, deleted = k8s.delete_custom_resource(ref, wait_periods=6, period_length=10)
        assert deleted
        # AWS may accept deletion before removing the group. Check its actual
        # disappearance within a window shorter than the hook heartbeat.
        autoscaling_client.get_waiter("group_not_exists").wait(
            AutoScalingGroupNames=[asg_name],
            WaiterConfig={"Delay": 10, "MaxAttempts": 24},
        )

    def test_no_reconciliation_churn(self, simple_auto_scaling_group):
        """Test that the controller does not perform unnecessary updates after sync.

        After a resource reaches ResourceSynced=True, the controller should not
        continuously re-reconcile due to server-side defaults causing spurious
        diffs. This verifies that metadata.generation remains stable, indicating
        no unwanted spec updates are being applied by the controller.
        """
        (ref, _) = simple_auto_scaling_group

        # Ensure the resource is synced first
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=5)

        # Record the generation after initial sync
        cr = k8s.get_resource(ref)
        assert cr is not None
        initial_generation = cr["metadata"]["generation"]

        # Wait two reconciliation cycles (~60s) and check generation is stable
        time.sleep(60)

        cr = k8s.get_resource(ref)
        assert cr is not None
        current_generation = cr["metadata"]["generation"]

        assert current_generation == initial_generation, (
            f"ASG generation changed from {initial_generation} to "
            f"{current_generation} without user changes, indicating the "
            f"controller is performing unnecessary updates (likely due to "
            f"server-side default fields causing delta churn)"
        )

        # Confirm the resource is still synced
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=1)

    def test_enabled_metrics(self, autoscaling_client, auto_scaling_group_with_metrics):
        ref, cr = auto_scaling_group_with_metrics
        asg_name = cr["spec"]["name"]

        resource, _ = _wait_for_synced_metrics(ref, autoscaling_client, asg_name, INITIAL_METRICS)
        assert resource["spec"]["enabledMetrics"] == INITIAL_METRICS

        # A capacity update must preserve the requested set and remove external drift.
        external_metric = "GroupMaxSize"
        autoscaling_client.enable_metrics_collection(
            AutoScalingGroupName=asg_name, Granularity="1Minute", Metrics=[external_metric]
        )
        _wait_for_aws_metrics(autoscaling_client, asg_name, INITIAL_METRICS + [external_metric])
        patched = k8s.patch_custom_resource(ref, {"spec": {"maxSize": 4}})
        resource, asg = _wait_for_synced_metrics(
            ref, autoscaling_client, asg_name, INITIAL_METRICS, patched["metadata"]["generation"]
        )
        assert resource["spec"]["enabledMetrics"] == INITIAL_METRICS
        assert asg["MaxSize"] == 4

        # Submit a metrics change and an ordinary ASG update together.
        updated_metrics = ["GroupDesiredCapacity", "GroupTotalInstances"]
        patched = k8s.patch_custom_resource(
            ref, {"spec": {"enabledMetrics": updated_metrics, "maxSize": 5}}
        )
        resource, asg = _wait_for_synced_metrics(
            ref, autoscaling_client, asg_name, updated_metrics, patched["metadata"]["generation"]
        )
        assert resource["spec"]["enabledMetrics"] == updated_metrics
        assert asg["MaxSize"] == 5

        patched = k8s.patch_custom_resource(ref, {"spec": {"enabledMetrics": []}})
        resource, _ = _wait_for_synced_metrics(
            ref, autoscaling_client, asg_name, [], patched["metadata"]["generation"]
        )
        assert resource["spec"]["enabledMetrics"] == []

    def test_omitted_enabled_metrics_preserve_external_metrics(
        self, autoscaling_client, auto_scaling_group_without_metrics
    ):
        ref, cr = auto_scaling_group_without_metrics
        asg_name = cr["spec"]["name"]
        resource, _ = _wait_for_synced_metrics(ref, autoscaling_client, asg_name, [])
        assert "enabledMetrics" not in resource["spec"]

        external_metrics = ["GroupMinSize"]
        autoscaling_client.enable_metrics_collection(
            AutoScalingGroupName=asg_name, Granularity="1Minute", Metrics=external_metrics
        )
        _wait_for_aws_metrics(autoscaling_client, asg_name, external_metrics)
        patched = k8s.patch_custom_resource(ref, {"spec": {"maxSize": 4}})
        resource, asg = _wait_for_synced_metrics(
            ref, autoscaling_client, asg_name, external_metrics, patched["metadata"]["generation"]
        )
        assert "enabledMetrics" not in resource["spec"]
        assert asg["MaxSize"] == 4

    def test_create_with_tags(self, autoscaling_client, auto_scaling_group_with_tags):
        """Test that tags specified at creation time are correctly applied to the ASG."""
        (ref, cr) = auto_scaling_group_with_tags

        # Wait for the resource to be synced
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=5)

        asg_name = cr["spec"]["name"]

        # Verify the resource exists in AWS
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )

        assert len(response["AutoScalingGroups"]) == 1
        asg = response["AutoScalingGroups"][0]

        # Verify basic properties
        assert asg["AutoScalingGroupName"] == asg_name
        assert asg["MinSize"] == 1
        assert asg["MaxSize"] == 2

        # Verify tags were applied during initial create
        latest_tags = asg["Tags"]
        expected_tags = {
            "environment": "testing",
            "team": "ack-dev",
        }

        tags.assert_ack_system_tags(
            tags=latest_tags,
        )
        tags.assert_equal_without_ack_tags(
            expected=expected_tags,
            actual=latest_tags,
        )

        # Verify k8s resource spec tags match (without system tags)
        cr = k8s.get_resource(ref)
        tags.assert_equal(
            expected=expected_tags,
            actual=cr["spec"]["tags"],
            key_member_name='key',
            value_member_name='value'
        )


    def test_update_capacity(self, autoscaling_client, simple_auto_scaling_group):
        (ref, cr) = simple_auto_scaling_group
        
        # Wait for initial sync
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        asg_name = cr["spec"]["name"]
        
        # Update desired capacity
        updates = {
            "spec": {
                "desiredCapacity": 2
            }
        }
        
        k8s.patch_custom_resource(ref, updates)
        time.sleep(5)
        
        # Wait for the update to sync
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        # Verify the update in AWS
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        
        asg = response["AutoScalingGroups"][0]
        assert asg["DesiredCapacity"] == 2

    def test_update_min_max_size(self, autoscaling_client, simple_auto_scaling_group):
        (ref, cr) = simple_auto_scaling_group
        
        # Wait for initial sync
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        asg_name = cr["spec"]["name"]
        
        # Update min and max size
        updates = {
            "spec": {
                "minSize": 1,
                "maxSize": 5
            }
        }
        
        k8s.patch_custom_resource(ref, updates)
        time.sleep(5)
        
        # Wait for the update to sync
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        # Verify the update in AWS
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        
        asg = response["AutoScalingGroups"][0]
        assert asg["MinSize"] == 1
        assert asg["MaxSize"] == 5

    def test_create_delete_tags(self, autoscaling_client, simple_auto_scaling_group):        
        (ref, cr) = simple_auto_scaling_group
        modify_wait_after_seconds = 5
        
        # Wait for initial sync
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        asg_name = cr["spec"]["name"]
        
        # Get initial state
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        assert len(response["AutoScalingGroups"]) == 1
        
        cr = k8s.get_resource(ref)
        assert cr is not None
        assert "status" in cr
        
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        # Test 1: Add new tag
        updates = {
            "spec": {
                "tags": [
                    {
                        "key": "new-tag-key",
                        "value": "new-tag-value-1",
                    }
                ]
            }
        }
        
        k8s.patch_custom_resource(ref, updates)
        time.sleep(modify_wait_after_seconds)
        
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        latest_tags = response["AutoScalingGroups"][0]["Tags"]
        updated_tags = {"new-tag-key": "new-tag-value-1"}
        
        tags.assert_ack_system_tags(
            tags=latest_tags,
        )
        tags.assert_equal_without_ack_tags(
            expected=updated_tags,
            actual=latest_tags,
        )
        
        # Verify k8s resource tags don't contain system tags
        cr = k8s.get_resource(ref)
        tags.assert_equal(
            expected=updated_tags,
            actual=cr["spec"]["tags"],
            key_member_name='key',
            value_member_name='value'
        )
        
        # Test 2: Update tag value
        updates = {
            "spec": {
                "tags": [
                    {
                        "key": "new-tag-key",
                        "value": "new-tag-value-2",
                    }
                ]
            }
        }
        
        k8s.patch_custom_resource(ref, updates)
        time.sleep(modify_wait_after_seconds)
        
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        latest_tags = response["AutoScalingGroups"][0]["Tags"]
        updated_tags = {"new-tag-key": "new-tag-value-2"}
        
        tags.assert_ack_system_tags(
            tags=latest_tags,
        )
        tags.assert_equal_without_ack_tags(
            expected=updated_tags,
            actual=latest_tags,
        )

        # Verify k8s resource tags don't contain system tags
        cr = k8s.get_resource(ref)
        tags.assert_equal(
            expected=updated_tags,
            actual=cr["spec"]["tags"],
            key_member_name='key',
            value_member_name='value'
        )

        # Test 3: Delete all tags
        updates = {
            "spec": {
                "tags": []
            }
        }
        
        k8s.patch_custom_resource(ref, updates)
        time.sleep(modify_wait_after_seconds)
        
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        latest_tags = response["AutoScalingGroups"][0]["Tags"]
        updated_tags = {}
        
        tags.assert_ack_system_tags(
            tags=latest_tags,
        )
        tags.assert_equal_without_ack_tags(
            expected=updated_tags,
            actual=latest_tags,
        )
        
        # Verify k8s resource tags are nil/empty
        cr = k8s.get_resource(ref)
        assert cr["spec"].get("tags") is None or cr["spec"].get("tags") == []

    def test_tags_set_to_nil(self, autoscaling_client, simple_auto_scaling_group):
        """Test that setting tags to nil (None) deletes all user tags from AWS."""
        (ref, cr) = simple_auto_scaling_group
        modify_wait_after_seconds = 5

        # Wait for initial sync
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)

        asg_name = cr["spec"]["name"]

        # First, add some tags
        updates = {
            "spec": {
                "tags": [
                    {
                        "key": "test-nil-tag-1",
                        "value": "value-1",
                    },
                    {
                        "key": "test-nil-tag-2",
                        "value": "value-2",
                    }
                ]
            }
        }

        k8s.patch_custom_resource(ref, updates)
        time.sleep(modify_wait_after_seconds)

        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)

        # Verify tags were added
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        latest_tags = response["AutoScalingGroups"][0]["Tags"]
        expected_tags = {
            "test-nil-tag-1": "value-1",
            "test-nil-tag-2": "value-2"
        }

        tags.assert_ack_system_tags(
            tags=latest_tags,
        )
        tags.assert_equal_without_ack_tags(
            expected=expected_tags,
            actual=latest_tags,
        )

        # Verify k8s resource tags don't contain system tags
        cr = k8s.get_resource(ref)
        tags.assert_equal(
            expected=expected_tags,
            actual=cr["spec"]["tags"],
            key_member_name='key',
            value_member_name='value'
        )

        # Now set tags to nil (None) - this should delete all user tags
        updates = {
            "spec": {
                "tags": None
            }
        }

        k8s.patch_custom_resource(ref, updates)
        time.sleep(modify_wait_after_seconds)

        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)

        # Verify all user tags were deleted (only ACK system tags should remain)
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        latest_tags = response["AutoScalingGroups"][0]["Tags"]

        tags.assert_ack_system_tags(
            tags=latest_tags,
        )
        tags.assert_equal_without_ack_tags(
            expected={},
            actual=latest_tags,
        )

        # Verify k8s resource tags are nil/empty
        cr = k8s.get_resource(ref)
        assert cr["spec"].get("tags") is None or cr["spec"].get("tags") == []

    def test_validation_error_terminal(self, autoscaling_client):
        """Test that a ValidationError from the AWS API results in a terminal condition.

        Creates an AutoScalingGroup with minSize > maxSize, which triggers a
        ValidationError from the AutoScaling API. The controller should mark
        the resource with a terminal condition rather than retrying.
        """
        resource_name = random_suffix_name("ack-test-asg-inv", 32)

        replacements = REPLACEMENT_VALUES.copy()
        replacements["ASG_NAME"] = resource_name

        resource_data = load_autoscaling_resource(
            "auto_scaling_group_invalid",
            additional_replacements=replacements,
        )

        # Create the k8s resource with invalid config (minSize > maxSize)
        ref = k8s.CustomResourceReference(
            CRD_GROUP, CRD_VERSION, RESOURCE_PLURAL,
            resource_name, namespace="default",
        )
        k8s.create_custom_resource(ref, resource_data)
        cr = k8s.wait_resource_consumed_by_controller(ref)

        assert cr is not None

        # The controller should set the Terminal condition to True
        assert k8s.wait_on_condition(ref, "ACK.Terminal", "True", wait_periods=5)

        # Verify the terminal condition message references ValidationError
        cr = k8s.get_resource(ref)
        terminal_condition = None
        for condition in cr["status"].get("conditions", []):
            if condition["type"] == "ACK.Terminal":
                terminal_condition = condition
                break

        assert terminal_condition is not None
        assert terminal_condition["status"] == "True"
        assert "ValidationError" in terminal_condition.get("message", "")

        # Verify the ASG was NOT created in AWS
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[resource_name]
        )
        assert len(response["AutoScalingGroups"]) == 0

        # Cleanup
        _, deleted = k8s.delete_custom_resource(ref, 3, 10)
        assert deleted

    def test_delete(self, autoscaling_client):
        """Test that deleting the K8s resource deletes the AWS AutoScalingGroup."""
        resource_name = random_suffix_name("ack-test-asg-del", 32)
        
        replacements = REPLACEMENT_VALUES.copy()
        replacements["ASG_NAME"] = resource_name
        
        resource_data = load_autoscaling_resource(
            "auto_scaling_group",
            additional_replacements=replacements,
        )
        
        # Create the k8s resource
        ref = k8s.CustomResourceReference(
            CRD_GROUP, CRD_VERSION, RESOURCE_PLURAL,
            resource_name, namespace="default",
        )
        k8s.create_custom_resource(ref, resource_data)
        cr = k8s.wait_resource_consumed_by_controller(ref)
        
        assert cr is not None
        assert k8s.wait_on_condition(ref, "ACK.ResourceSynced", "True", wait_periods=3)
        
        asg_name = cr["spec"]["name"]
        
        # Verify the ASG exists in AWS
        response = autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )
        assert len(response["AutoScalingGroups"]) == 1
        
        # Delete the K8s resource
        _, deleted = k8s.delete_custom_resource(ref, 3, 10)
        assert deleted
        
        # Poll for AWS deletion to complete (can take time with scaling activities)
        max_wait_periods = 60  # 30 * 10 seconds = 5 minutes max
        wait_period_length = 10
        
        for attempt in range(max_wait_periods):
            time.sleep(wait_period_length)
            
            response = autoscaling_client.describe_auto_scaling_groups(
                AutoScalingGroupNames=[asg_name]
            )
            
            if len(response["AutoScalingGroups"]) == 0:
                # Successfully deleted
                return
        
        # If we get here, deletion didn't complete in time
        assert False, f"AutoScalingGroup {asg_name} was not deleted from AWS after {max_wait_periods * wait_period_length} seconds"
