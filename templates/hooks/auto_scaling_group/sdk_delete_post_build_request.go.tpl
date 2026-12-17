	// Keep the group delete pending until the requested hook cleanup succeeds.
	// The returned error lets ACK report the failure and retry recoverable errors.
	if err := rm.removeTerminationHooksOnDelete(ctx, r.ko, input.AutoScalingGroupName); err != nil {
		return nil, err
	}
