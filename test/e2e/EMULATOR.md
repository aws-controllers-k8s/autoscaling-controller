# AWS Emulator e2e tests

Tracking issue: [aws-controllers-k8s/community#3217](https://github.com/aws-controllers-k8s/community/issues/3217).

The `e2e-emulator` workflow (`.github/workflows/e2e-emulator.yaml`) runs the AutoScalingGroup
e2e tests against AWS Emulator **1.0.1036**. The emulator is a local stand-in for AWS, so the
suite runs without an AWS account. The existing Prow/AWS e2e jobs are unchanged.

CI runs: _links to recent runs to be added_

## How CI is wired

- The kind cluster hosts the CRDs. The controller runs **outside** the cluster, on the runner.
  The emulator serves a certificate valid only for `127.0.0.1`, which a pod cannot reach by that
  address.
- The controller gets the emulator CA through `SSL_CERT_FILE` and never sees `AWS_CA_BUNDLE`
  (see the known issue below). The test steps set `AWS_CA_BUNDLE` and `AWS_ENDPOINT_URL` at step
  level, so the controller process never inherits them.
- Test selection: `ACK_TEST_TARGET=emulator` makes `emulator_skip`-marked tests skip. Only the exact
  value `emulator` (case-insensitive) selects that behaviour.

## CI policy

- Triggers: every pull request, pushes to `main`, and manual `workflow_dispatch`. There are
  intentionally no `paths` filters, so every PR exercises the suite.
- `workflow_dispatch` with `run_all: true` runs `emulator_skip`-marked tests too. Use it to
  re-classify tests.
- All actions are GitHub-owned and pinned to full commit SHAs.
- Workflow runs from first-time contributors need maintainer approval before they start.

## Test classification

All 11 tests in `tests/test_auto_scaling_group.py` pass against the emulator with no skips.

| Test | Result | Local duration |
|---|---|---|
| `test_create_delete` | Passes | ≤16s |
| `test_no_reconciliation_churn` | Passes | 60s |
| `test_enabled_metrics` | Passes | 93s |
| `test_omitted_enabled_metrics_preserve_external_metrics` | Passes | ≤16s |
| `test_create_with_tags` | Passes | ≤16s |
| `test_update_capacity` | Passes | ≤16s |
| `test_update_min_max_size` | Passes | ≤16s |
| `test_create_delete_tags` | Passes | ≤16s |
| `test_tags_set_to_nil` | Passes | ≤16s |
| `test_validation_error_terminal` | Passes | ≤16s |
| `test_delete` | Passes | 30s |

### Marking a test as unsupported

```python
@pytest.mark.emulator_skip("needs real IAM policy evaluation")
def test_something(...):
```

The skip applies when `ACK_TEST_TARGET=emulator`. The reason is optional and defaults to
`not supported by AWS Emulator`. Marked tests still run against real AWS.

## Known divergences from AWS

These do not fail tests today. Tests that depend on them may pass for reasons that do not hold on AWS.

- Synthetic instances: InService instances appear at desired capacity immediately, with no real launch lifecycle.
- Force delete removes the ASG immediately.
- Default VPC, six default subnets, and Amazon AMIs are pre-seeded (`vpc-00000000000000001`, subnets in us-east-1a to us-east-1f).
- Single account (`000000000000`) and single Region (`us-east-1`).
- IAM permissions are not evaluated.

## AWS API operations used

Controller (`cmd/controller`):

- STS: `GetCallerIdentity` (at startup, for the account ID)
- AutoScalingGroup: `CreateAutoScalingGroup`, `UpdateAutoScalingGroup`, `DescribeAutoScalingGroups`, `DeleteAutoScalingGroup`
- Metrics: `EnableMetricsCollection`, `DisableMetricsCollection`
- Tags: `CreateOrUpdateTags`, `DeleteTags`

Test harness (`service_bootstrap.py`, `service_cleanup.py`, and the CI guard):

- STS: `GetCallerIdentity` (CI account guard, expects `000000000000`)
- EC2: `DescribeVpcs`, `DescribeSubnets`, `DescribeImages`, `CreateLaunchTemplate`, `DescribeLaunchTemplates` (only when the template already exists), `DeleteLaunchTemplate`
- AutoScaling: `DescribeAutoScalingGroups`, `EnableMetricsCollection` (called directly by tests)

## Known issue: runtime CA bundle

ACK runtime v0.68.0 fails every reconcile when `AWS_CA_BUNDLE` (or a `ca_bundle` entry in
`AWS_CONFIG_FILE`) is set, with `unable to add custom RootCAs HTTPClient, has no WithTransportOptions`.
Tracked in [community#2915](https://github.com/aws-controllers-k8s/community/issues/2915). The fix
[runtime#255](https://github.com/aws-controllers-k8s/runtime/pull/255) was closed without merging.

Workaround: start the controller with `AWS_CA_BUNDLE` unset, `AWS_CONFIG_FILE` pointing at an empty
file (so it cannot read a `ca_bundle` entry from `~/.aws/config`), and `SSL_CERT_FILE=<emulator ca.pem>`.
Go honours `SSL_CERT_FILE` on Linux.

## Running locally

### Linux

Follow the workflow steps: install the emulator `.deb`, start it, create a kind cluster, apply
`config/crd`, then build and run the controller with the environment from the "Start controller"
step. Then run the tests:

```sh
PYTHONPATH="$PWD/test" python -m pytest -p pytester test/emulator_selftest -q
cd test/e2e && PYTHONPATH=.. python service_bootstrap.py && PYTHONPATH=.. python -m pytest -rA .
```

Use Python 3.11 for acktest (it imports `distutils`). Set the `AWS_*` variables from the
workflow's test step, with `ACK_TEST_TARGET=emulator`. Use `127.0.0.1`, not `localhost`.

### macOS

Go on macOS ignores `SSL_CERT_FILE`, so the controller must run in a Linux container:

1. Build the emulator Docker image from the emulator user guide `Dockerfile`, using the aarch64 RPM.
2. Start the emulator container and attach kind to its network: `docker network connect kind <emulator>`.
3. Export the kind kubeconfig with the internal address: `kind get kubeconfig --internal`.
4. Run the controller in a Linux container with `--network container:<emulator>` so it shares the
   emulator's `127.0.0.1`, with `SSL_CERT_FILE` pointing at the emulator `ca.pem`.
5. Run the tests from the host with Python 3.11, as in the Linux steps.

## Re-classifying tests

Run the workflow manually with `run_all: true`. Remove the `emulator_skip` marker from any test
that passes, and keep it on any test that fails.
