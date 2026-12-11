# Fleet clocks

Fleet lease elapsed time uses `CLOCK_BOOTTIME` when available, so time spent asleep counts toward the lease cut-off. On platforms without `CLOCK_BOOTTIME`, it falls back to `time.monotonic()`, which may not count time spent asleep. On those platforms, a sleeping runner may not cut itself off promptly after waking.
