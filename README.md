# ACK service controller for Amazon EC2 Auto Scaling

This repository contains source code for the AWS Controllers for Kubernetes
(ACK) service controller for Amazon EC2 Auto Scaling.

Please [log issues][ack-issues] and feedback on the main AWS Controllers for
Kubernetes Github project.

[ack-issues]: https://github.com/aws/aws-controllers-k8s/issues

## Remove termination hooks during group deletion

Set the following field on an `AutoScalingGroup` resource to remove its
termination hooks before ACK sends the group delete request.

```yaml
spec:
  removeTerminationHooksOnDelete: true
```

The field defaults to `false`. Omit the field or set it to `false` to use the
standard force-delete path.

ACK removes only live termination hooks whose names and transitions match
entries in `spec.lifecycleHookSpecificationList`. AWS releases pending
termination actions for each hook that ACK removes.

If cleanup fails on any attempt, ACK keeps the Kubernetes resource in deletion
and ends the attempt before it sends `DeleteAutoScalingGroup`. ACK retries
retryable errors and skips hooks that it already removed. A terminal error
stops automatic retries. A persistent error can block group deletion until an
operator corrects the cause.

Check the resource status for `ACK.Recoverable` or `ACK.Terminal` if cleanup
blocks deletion. If the controller uses a custom IAM policy, grant
`autoscaling:DescribeLifecycleHooks` and `autoscaling:DeleteLifecycleHook`.

## Contributing

We welcome community contributions and pull requests.

See our [contribution guide](/CONTRIBUTING.md) for more information on how to
report issues, set up a development environment, and submit code.

We adhere to the [Amazon Open Source Code of Conduct][coc].

You can also learn more about our [Governance](/GOVERNANCE.md) structure.

[coc]: https://aws.github.io/code-of-conduct

## License

This project is [licensed](/LICENSE) under the Apache-2.0 License.
