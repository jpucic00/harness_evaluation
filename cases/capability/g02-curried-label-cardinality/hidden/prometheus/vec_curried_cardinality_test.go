// Copyright 2026 The Prometheus Authors
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package prometheus

import (
	"errors"
	"fmt"
	"strings"
	"testing"

	dto "github.com/prometheus/client_model/go"
)

// The "wrong number of label values" subtest of TestCurryVecWithConstraints from
// prometheus/client_golang#2229, in a test function of its own, plus authored cases
// (two curried labels, error kind and value count, no child created, correct counts
// still constrained). Only the public API is used, besides errInconsistentCardinality.
func TestCurriedConstrainedVecLabelCount(t *testing.T) {
	constraint := func(s string) string { return "x" + s }
	newVec := func() *CounterVec {
		return V2.NewCounterVec(CounterVecOpts{
			CounterOpts: CounterOpts{
				Name: "test",
				Help: "helpless",
			},
			VariableLabels: ConstrainedLabels{
				{Name: "one"},
				{Name: "two"},
				{Name: "three", Constraint: constraint},
			},
		})
	}
	collect := func(c Collector) []Metric {
		ch := make(chan Metric, 16)
		c.Collect(ch)
		close(ch)
		var ms []Metric
		for m := range ch {
			ms = append(ms, m)
		}
		return ms
	}
	for _, tc := range []struct {
		name    string
		curried Labels
		lvs     []string
	}{
		{name: "first label curried, too few values", curried: Labels{"one": "c"}, lvs: []string{"2"}},
		{name: "middle label curried, too few values", curried: Labels{"two": "c"}, lvs: []string{"1"}},
		{name: "last label curried, too few values", curried: Labels{"three": "c"}, lvs: []string{"1"}},
		{name: "last label curried, no values", curried: Labels{"three": "c"}},
		{name: "first label curried, too many values", curried: Labels{"one": "c"}, lvs: []string{"2", "3", "4"}},
		{name: "first and last label curried, no values", curried: Labels{"one": "c", "three": "c"}},
		{name: "first and middle label curried, too many values", curried: Labels{"one": "c", "two": "c"}, lvs: []string{"3", "4"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			vec := newVec()
			curried := vec.MustCurryWith(tc.curried)
			_, err := curried.GetMetricWithLabelValues(tc.lvs...)
			switch {
			case err == nil:
				t.Error("GetMetricWithLabelValues() succeeded, want an error")
			case !errors.Is(err, errInconsistentCardinality):
				t.Errorf("GetMetricWithLabelValues() error = %v, want %v", err, errInconsistentCardinality)
			case !strings.Contains(err.Error(), fmt.Sprintf("got %d in", len(tc.lvs))):
				t.Errorf("GetMetricWithLabelValues() error = %v, want it to report the %d values passed", err, len(tc.lvs))
			}
			if curried.DeleteLabelValues(tc.lvs...) {
				t.Error("DeleteLabelValues() = true, want false")
			}
			if n := len(collect(vec)); n != 0 {
				t.Errorf("vector has %d metrics after the failed calls, want 0", n)
			}
		})
	}
	t.Run("correct number of values is still constrained", func(t *testing.T) {
		vec := newVec()
		curried := vec.MustCurryWith(Labels{"one": "c"})
		curried.WithLabelValues("2", "3").Inc()
		ms := collect(vec)
		if len(ms) != 1 {
			t.Fatalf("vector has %d metrics, want 1", len(ms))
		}
		var pb dto.Metric
		if err := ms[0].Write(&pb); err != nil {
			t.Fatalf("Write() error = %v", err)
		}
		got := map[string]string{}
		for _, lp := range pb.GetLabel() {
			got[lp.GetName()] = lp.GetValue()
		}
		want := map[string]string{"one": "c", "two": "2", "three": "x3"}
		if len(got) != len(want) || got["one"] != want["one"] || got["two"] != want["two"] || got["three"] != want["three"] {
			t.Errorf("label values = %v, want %v", got, want)
		}
		if !curried.DeleteLabelValues("2", "3") {
			t.Error("DeleteLabelValues(\"2\", \"3\") = false, want true")
		}
		if n := len(collect(vec)); n != 0 {
			t.Errorf("vector has %d metrics after the delete, want 0", n)
		}
	})
}
