// Copyright Amazon.com Inc. or its affiliates. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License"). You may
// not use this file except in compliance with the License. A copy of the
// License is located at
//
//     http://aws.amazon.com/apache2.0/
//
// or in the "license" file accompanying this file. This file is distributed
// on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either
// express or implied. See the License for the specific language governing
// permissions and limitations under the License.

package auto_scaling_group

import (
	"context"
	"fmt"
	"strings"

	ackcompare "github.com/aws-controllers-k8s/runtime/pkg/compare"
	ackcondition "github.com/aws-controllers-k8s/runtime/pkg/condition"
	ackerr "github.com/aws-controllers-k8s/runtime/pkg/errors"
	"github.com/aws/aws-sdk-go-v2/aws"
	svcsdk "github.com/aws/aws-sdk-go-v2/service/autoscaling"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/sets"

	svcapitypes "github.com/aws-controllers-k8s/autoscaling-controller/apis/v1alpha1"
	"github.com/aws-controllers-k8s/autoscaling-controller/pkg/tags"
)

var syncTags = tags.Tags

// IgnoreFieldDrift compares delta paths with annotation paths without regard to case.
// Spec.EnabledMetrics matches the manifest path spec.enabledMetrics. The Go field
// path Spec.EnabledMetricNames would leave the delta in place, so ACK could
// update metrics that the annotation tells it to ignore.
const enabledMetricsDeltaPath = "Spec.EnabledMetrics"

const terminationLifecycleTransition = "autoscaling:EC2_INSTANCE_TERMINATING"

func (rm *resourceManager) removeTerminationHooksOnDelete(
	ctx context.Context,
	ko *svcapitypes.AutoScalingGroup,
	groupName *string,
) error {
	if !aws.ToBool(ko.Spec.RemoveTerminationHooksOnDelete) {
		return nil
	}

	declared := sets.New[string]()
	for _, hook := range ko.Spec.LifecycleHookSpecificationList {
		if hook == nil || aws.ToString(hook.LifecycleTransition) != terminationLifecycleTransition {
			continue
		}
		if name := aws.ToString(hook.LifecycleHookName); name != "" {
			declared.Insert(name)
		}
	}
	if len(declared) == 0 {
		return nil
	}

	// Check the live transition because a hook with the same name may have
	// changed outside ACK. A fresh read also skips hooks removed on a prior retry.
	hooks, err := rm.sdkapi.DescribeLifecycleHooks(ctx, &svcsdk.DescribeLifecycleHooksInput{
		AutoScalingGroupName: groupName,
	})
	rm.metrics.RecordAPICall("READ_MANY", "DescribeLifecycleHooks", err)
	if err != nil {
		return fmt.Errorf("describe lifecycle hooks for Auto Scaling group %q: %w", aws.ToString(groupName), err)
	}

	for _, hook := range hooks.LifecycleHooks {
		name := aws.ToString(hook.LifecycleHookName)
		if !declared.Has(name) || aws.ToString(hook.LifecycleTransition) != terminationLifecycleTransition {
			continue
		}
		_, err := rm.sdkapi.DeleteLifecycleHook(ctx, &svcsdk.DeleteLifecycleHookInput{
			AutoScalingGroupName: groupName,
			LifecycleHookName:    hook.LifecycleHookName,
		})
		rm.metrics.RecordAPICall("DELETE", "DeleteLifecycleHook", err)
		if err == nil {
			continue
		}
		// AWS can return ValidationError when the hook disappears after the
		// describe. Other validation errors still need to reach reconciliation.
		apiErr, ok := ackerr.AWSError(err)
		if ok && apiErr.ErrorCode() == "ValidationError" &&
			strings.Contains(apiErr.ErrorMessage(), "No Lifecycle Hook found") {
			continue
		}
		return fmt.Errorf("delete termination hook %q from Auto Scaling group %q: %w", name, aws.ToString(groupName), err)
	}
	return nil
}

func requestedMetricNames(metrics []*string) sets.Set[string] {
	names := sets.New[string]()
	for _, metric := range metrics {
		if metric != nil {
			names.Insert(*metric)
		}
	}
	return names
}

func enabledMetricNames(metrics []*svcapitypes.EnabledMetric) sets.Set[string] {
	names := sets.New[string]()
	for _, metric := range metrics {
		if metric != nil && metric.Metric != nil {
			names.Insert(*metric.Metric)
		}
	}
	return names
}

func (rm *resourceManager) initializeMetricsCollection(ctx context.Context, ko *svcapitypes.AutoScalingGroup) error {
	metrics := requestedMetricNames(ko.Spec.EnabledMetricNames)
	if len(metrics) == 0 {
		return nil
	}

	// AWS applies the initial list through a separate call after group creation.
	if err := rm.enableMetricsCollection(ctx, ko.Spec.Name, sets.List(metrics), "CREATE"); err != nil {
		return fmt.Errorf("enable initial metrics after Auto Scaling group creation: %w", err)
	}
	return nil
}

func (rm *resourceManager) updateMetricsCollection(
	ctx context.Context,
	ko *svcapitypes.AutoScalingGroup,
	latest *resource,
	delta *ackcompare.Delta,
) error {
	if !delta.DifferentAt(enabledMetricsDeltaPath) {
		return nil
	}
	desired := requestedMetricNames(ko.Spec.EnabledMetricNames)
	current := enabledMetricNames(latest.ko.Status.EnabledMetrics)
	groupName := latest.ko.Spec.Name

	// Neither API may receive an empty list because AWS would apply it to all
	// metrics. Enable additions first so an invalid metric leaves existing
	// collection in place.
	if additions := desired.Difference(current); len(additions) > 0 {
		if err := rm.enableMetricsCollection(ctx, groupName, sets.List(additions), "UPDATE"); err != nil {
			return err
		}
	}

	if removals := current.Difference(desired); len(removals) > 0 {
		_, err := rm.sdkapi.DisableMetricsCollection(ctx, &svcsdk.DisableMetricsCollectionInput{
			AutoScalingGroupName: groupName,
			Metrics:              sets.List(removals),
		})
		rm.metrics.RecordAPICall("UPDATE", "DisableMetricsCollection", err)
		if err != nil {
			return err
		}
	}
	// Let the next reconciliation read the metrics after AWS processes the change.
	ackcondition.SetSynced(&resource{ko}, corev1.ConditionFalse, nil, nil)
	return nil
}

func (rm *resourceManager) enableMetricsCollection(ctx context.Context, groupName *string, metrics []string, operation string) error {
	_, err := rm.sdkapi.EnableMetricsCollection(ctx, &svcsdk.EnableMetricsCollectionInput{
		AutoScalingGroupName: groupName,
		Granularity:          aws.String("1Minute"),
		Metrics:              metrics,
	})
	rm.metrics.RecordAPICall(operation, "EnableMetricsCollection", err)
	return err
}
