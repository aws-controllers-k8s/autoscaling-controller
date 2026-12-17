// Copyright Amazon.com Inc. or its affiliates. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License").
// You may not use this file except in compliance with the License.
// A copy of the License is located at
//
//     http://aws.amazon.com/apache2.0/
//
// or in the "license" file accompanying this file. This file is distributed
// on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either
// express or implied. See the License for the specific language governing
// permissions and limitations under the License.

package auto_scaling_group

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	svcapitypes "github.com/aws-controllers-k8s/autoscaling-controller/apis/v1alpha1"
	ackcondition "github.com/aws-controllers-k8s/runtime/pkg/condition"
	ackerr "github.com/aws-controllers-k8s/runtime/pkg/errors"
	ackmetrics "github.com/aws-controllers-k8s/runtime/pkg/metrics"
	"github.com/aws/aws-sdk-go-v2/aws"
	svcsdk "github.com/aws/aws-sdk-go-v2/service/autoscaling"
)

const (
	deleteTestGroupName       = "test-asg"
	launchLifecycleTransition = "autoscaling:EC2_INSTANCE_LAUNCHING"
)

func TestDeleteAutoScalingGroupTerminationHooks(t *testing.T) {
	termination := lifecycleHookSpec("drain", terminationLifecycleTransition)
	launch := lifecycleHookSpec("init", launchLifecycleTransition)
	for _, tc := range []struct {
		name    string
		optIn   *bool
		hooks   []*svcapitypes.LifecycleHookSpecification
		cleanup []deleteTestRequest
	}{
		{name: "omitted", hooks: []*svcapitypes.LifecycleHookSpecification{termination}},
		{name: "false", optIn: aws.Bool(false), hooks: []*svcapitypes.LifecycleHookSpecification{termination}},
		{name: "only launch hook declared", optIn: aws.Bool(true), hooks: []*svcapitypes.LifecycleHookSpecification{launch}},
		{
			name:  "only matching live termination hooks",
			optIn: aws.Bool(true),
			hooks: []*svcapitypes.LifecycleHookSpecification{
				termination, termination, launch,
				lifecycleHookSpec("removed", terminationLifecycleTransition),
				lifecycleHookSpec("changed-transition", terminationLifecycleTransition),
			},
			cleanup: []deleteTestRequest{
				describeLifecycleHooksRequest(
					termination, launch,
					lifecycleHookSpec("changed-transition", launchLifecycleTransition),
					lifecycleHookSpec("outside-spec", terminationLifecycleTransition),
				),
				{action: "DeleteLifecycleHook", hookName: "drain"},
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			requests := []deleteTestRequest{{
				action: "DescribeAutoScalingGroups",
				body: "<DescribeAutoScalingGroupsResponse><DescribeAutoScalingGroupsResult><AutoScalingGroups><member>" +
					"<AutoScalingGroupName>" + deleteTestGroupName + "</AutoScalingGroupName>" +
					"</member></AutoScalingGroups></DescribeAutoScalingGroupsResult></DescribeAutoScalingGroupsResponse>",
			}}
			requests = append(requests, tc.cleanup...)
			requests = append(requests, deleteTestRequest{action: "DeleteAutoScalingGroup"})
			rm := newDeleteTestManager(t, requests...)
			res := deleteTestResource(tc.optIn, tc.hooks...)
			// Runtime reads the group before passing the observed resource to Delete.
			observed, err := rm.ReadOne(t.Context(), res)
			if err != nil {
				t.Fatalf("ReadOne returned %v", err)
			}
			if _, err := rm.Delete(t.Context(), observed); err != nil {
				t.Fatalf("Delete returned %v", err)
			}
		})
	}
}

func TestDeleteAutoScalingGroupRetriesTerminationHookCleanup(t *testing.T) {
	first := lifecycleHookSpec("drain-first", terminationLifecycleTransition)
	second := lifecycleHookSpec("drain-second", terminationLifecycleTransition)
	rm := newDeleteTestManager(t,
		describeLifecycleHooksRequest(first, second),
		deleteTestRequest{action: "DeleteLifecycleHook", hookName: "drain-first"},
		deleteTestRequest{
			action: "DeleteLifecycleHook", hookName: "drain-second", status: http.StatusForbidden,
			body: deleteTestError("AccessDenied", "cannot delete lifecycle hook"),
		},
		describeLifecycleHooksRequest(second),
		deleteTestRequest{action: "DeleteLifecycleHook", hookName: "drain-second"},
		deleteTestRequest{action: "DeleteAutoScalingGroup"},
	)
	res := deleteTestResource(aws.Bool(true), first, second)
	latest, err := rm.Delete(t.Context(), res)
	if apiErr, ok := ackerr.AWSError(err); !ok || apiErr.ErrorCode() != "AccessDenied" {
		t.Fatalf("first Delete error = %v, want AccessDenied", err)
	}
	if condition := ackcondition.Recoverable(latest); condition == nil {
		t.Fatal("first Delete did not expose the cleanup failure as recoverable")
	}
	if _, err := rm.Delete(t.Context(), res); err != nil {
		t.Fatalf("retry Delete returned %v", err)
	}
}

func TestDeleteAutoScalingGroupTerminationHookErrors(t *testing.T) {
	termination := lifecycleHookSpec("drain", terminationLifecycleTransition)
	for _, tc := range []struct {
		name     string
		requests []deleteTestRequest
		wantErr  string
	}{
		{
			name: "hook disappears after describe",
			requests: []deleteTestRequest{
				describeLifecycleHooksRequest(termination),
				{
					action: "DeleteLifecycleHook", hookName: "drain", status: http.StatusBadRequest,
					body: deleteTestError("ValidationError", "No Lifecycle Hook found named drain"),
				},
				{action: "DeleteAutoScalingGroup"},
			},
		},
		{
			name: "unexpected validation error",
			requests: []deleteTestRequest{
				describeLifecycleHooksRequest(termination),
				{
					action: "DeleteLifecycleHook", hookName: "drain", status: http.StatusBadRequest,
					body: deleteTestError("ValidationError", "invalid hook name"),
				},
			},
			wantErr: "invalid hook name",
		},
		{
			name: "describe denied",
			requests: []deleteTestRequest{
				{
					action: "DescribeLifecycleHooks", status: http.StatusForbidden,
					body: deleteTestError("AccessDenied", "cannot describe lifecycle hooks"),
				},
			},
			wantErr: "cannot describe lifecycle hooks",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rm := newDeleteTestManager(t, tc.requests...)
			latest, err := rm.Delete(t.Context(), deleteTestResource(aws.Bool(true), termination))
			switch {
			case tc.wantErr == "":
				if err != nil {
					t.Fatalf("Delete returned %v", err)
				}
			case errors.Is(err, ackerr.Terminal):
				condition := ackcondition.Terminal(latest)
				if condition == nil || !strings.Contains(aws.ToString(condition.Message), tc.wantErr) {
					t.Fatalf("terminal condition = %v, want %q", condition, tc.wantErr)
				}
			default:
				if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
					t.Fatalf("Delete error = %v, want %q", err, tc.wantErr)
				}
			}
		})
	}
}

func lifecycleHookSpec(name, transition string) *svcapitypes.LifecycleHookSpecification {
	return &svcapitypes.LifecycleHookSpecification{
		LifecycleHookName:   aws.String(name),
		LifecycleTransition: aws.String(transition),
	}
}

func deleteTestResource(optIn *bool, hooks ...*svcapitypes.LifecycleHookSpecification) *resource {
	return &resource{ko: &svcapitypes.AutoScalingGroup{
		Spec: svcapitypes.AutoScalingGroupSpec{
			Name:                           aws.String(deleteTestGroupName),
			RemoveTerminationHooksOnDelete: optIn,
			LifecycleHookSpecificationList: hooks,
		},
	}}
}

type deleteTestRequest struct {
	action   string
	hookName string
	status   int
	body     string
}

func describeLifecycleHooksRequest(hooks ...*svcapitypes.LifecycleHookSpecification) deleteTestRequest {
	var body strings.Builder
	body.WriteString("<DescribeLifecycleHooksResponse><DescribeLifecycleHooksResult><LifecycleHooks>")
	for _, hook := range hooks {
		fmt.Fprintf(&body, "<member><LifecycleHookName>%s</LifecycleHookName><LifecycleTransition>%s</LifecycleTransition></member>",
			aws.ToString(hook.LifecycleHookName), aws.ToString(hook.LifecycleTransition))
	}
	body.WriteString("</LifecycleHooks></DescribeLifecycleHooksResult></DescribeLifecycleHooksResponse>")
	return deleteTestRequest{action: "DescribeLifecycleHooks", body: body.String()}
}

func deleteTestError(code, message string) string {
	return fmt.Sprintf("<ErrorResponse><Error><Code>%s</Code><Message>%s</Message></Error></ErrorResponse>", code, message)
}

func newDeleteTestManager(t *testing.T, requests ...deleteTestRequest) *resourceManager {
	t.Helper()
	t.Cleanup(func() {
		if len(requests) != 0 {
			t.Errorf("expected more AWS calls: %+v", requests)
		}
	})
	return &resourceManager{
		metrics: ackmetrics.NewMetrics("autoscaling"),
		sdkapi: svcsdk.New(svcsdk.Options{
			Region:      "us-west-2",
			Credentials: aws.AnonymousCredentials{},
			HTTPClient: testSDKHTTPClient(func(req *http.Request) (*http.Response, error) {
				if err := req.ParseForm(); err != nil {
					return nil, err
				}
				action, hookName := req.Form.Get("Action"), req.Form.Get("LifecycleHookName")
				if len(requests) == 0 {
					t.Fatalf("unexpected AWS call %s %s", action, hookName)
				}
				want := requests[0]
				requests = requests[1:]
				if action != want.action || hookName != want.hookName {
					t.Fatalf("AWS call = %s %q, want %s %q", action, hookName, want.action, want.hookName)
				}
				group := req.Form.Get("AutoScalingGroupName")
				if action == "DescribeAutoScalingGroups" {
					group = req.Form.Get("AutoScalingGroupNames.member.1")
				}
				if group != deleteTestGroupName {
					t.Errorf("%s group = %q, want %q", action, group, deleteTestGroupName)
				}
				if action == "DeleteAutoScalingGroup" && req.Form.Get("ForceDelete") != "true" {
					t.Error("DeleteAutoScalingGroup must use ForceDelete=true")
				}
				if want.status == 0 {
					want.status = http.StatusOK
				}
				if action == "DeleteLifecycleHook" && want.body == "" {
					want.body = "<DeleteLifecycleHookResponse><DeleteLifecycleHookResult/></DeleteLifecycleHookResponse>"
				}
				if want.body == "" {
					want.body = "<" + action + "Response/>"
				}
				return &http.Response{
					StatusCode: want.status,
					Header:     make(http.Header),
					Body:       io.NopCloser(strings.NewReader(want.body)),
				}, nil
			}),
		}),
	}
}
