	if err := rm.removeTerminationHooksOnDelete(ctx, r.ko, input.AutoScalingGroupName); err != nil {
		return nil, err
	}
