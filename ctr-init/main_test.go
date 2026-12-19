package main

import "testing"

func TestRestartPolicy(t *testing.T) {
	cases := []struct {
		policy          string
		failed, stopped bool
		want            bool
	}{
		{"", true, false, false}, // the default: never
		{"no", true, false, false},
		{"on-failure", true, false, true},   // crashed
		{"on-failure", false, false, false}, // finished by itself with status 0
		{"always", false, false, true},      // even a clean exit
		{"always", true, false, true},
		{"on-failure", true, true, false}, // asked to stop (qm shutdown): never restarts
		{"always", false, true, false},
		{"always", true, true, false},
		{"nonsense", true, false, false}, // an unknown policy does nothing
	}
	for _, c := range cases {
		if got := restartPolicy(c.policy, c.failed, c.stopped); got != c.want {
			t.Errorf("restartPolicy(%q, failed=%v, stopped=%v) = %v, want %v", c.policy, c.failed, c.stopped, got, c.want)
		}
	}
}
